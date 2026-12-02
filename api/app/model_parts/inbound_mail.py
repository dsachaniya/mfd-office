"""RTA level 2: registrar mail a firm forwards to its own inbound address, or that we fetch from its mailbox.

- `inbound_addresses`: the firm's address `<slug>-<token>@INBOUND_DOMAIN` (the local part is stored).
  One row has `retired_at` NULL and is the current one; rotating retires it and adds a new one. A
  retired address keeps accepting mail until `accept_until` (a short grace while forwarding rules move).
- `inbound_settings`: per firm, extra allowed senders and the IMAP mailbox to poll. The IMAP password is
  encrypted at rest and the API never sends it back. `imap_uidvalidity` / `imap_last_uid` say which mail
  in the folder was already looked at.
- `inbound_messages`: one row per mail per firm, unique on (firm_id, message_key), where message_key is a
  hash of the Message-ID (or of the raw bytes when there is none): the same mail posted twice, or seen
  through both the webhook and IMAP, is processed once. The raw MIME is kept in stored_files.
- `inbound_attachments`: what each attachment became: a stored registrar file, the upload that read
  it and its status.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from ..crypto import EncryptedString
from ..db import Base

MESSAGE_STATUSES = (
    "received",  # waiting for the inbound.process job
    "processing",
    "imported",  # every registrar attachment imported (or was all duplicates)
    "partial",  # some attachments imported, some failed
    "failed",
    "held",  # sender not allowed or not verified: kept, nothing imported until someone releases it
    "no_files",  # nothing in it that a registrar sends
    "confirm_forwarding",  # a Gmail / Outlook forwarding confirmation: shown with its link, never clicked
    "dismissed",
    "tested",  # a 'send test' mail: read up to the import, which is skipped
)
ATTACHMENT_STATUSES = ("queued", "imported", "duplicate", "partial", "failed", "skipped", "tested")
CHANNELS = ("webhook", "imap", "test")
PROCESSED_ACTIONS = ("label", "move", "none")


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


class InboundAddress(Base):
    __tablename__ = "inbound_addresses"
    __table_args__ = (
        Index("ix_inbound_addresses_current", "firm_id", unique=True, postgresql_where="retired_at IS NULL"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), index=True)
    local_part: Mapped[str] = mapped_column(String(80), unique=True)  # "<slug>-<token>", lower case
    created_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    retired_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    accept_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))  # grace after retiring


class InboundSettings(Base):
    __tablename__ = "inbound_settings"
    __table_args__ = (
        CheckConstraint(_in("imap_processed_action", PROCESSED_ACTIONS), name="ck_inbound_settings_action"),
        CheckConstraint("imap_port BETWEEN 1 AND 65535", name="ck_inbound_settings_port"),
    )

    firm_id: Mapped[int] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), primary_key=True)
    extra_senders: Mapped[list] = mapped_column(JSON, default=list)  # domains or full addresses
    imap_enabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    imap_host: Mapped[str | None] = mapped_column(String(200))
    imap_port: Mapped[int] = mapped_column(Integer, default=993, server_default="993")
    imap_user: Mapped[str | None] = mapped_column(String(200))
    imap_password: Mapped[str | None] = mapped_column(EncryptedString(300))
    imap_folder: Mapped[str] = mapped_column(String(200), default="INBOX", server_default="INBOX")
    imap_sender_filter: Mapped[str | None] = mapped_column(String(300))  # extra FROM filter; empty: the allowlist
    imap_processed_action: Mapped[str] = mapped_column(String(8), default="label", server_default="label")
    imap_processed_folder: Mapped[str] = mapped_column(String(200), default="MFD Office/Imported",
                                                       server_default="MFD Office/Imported")
    imap_uidvalidity: Mapped[int | None] = mapped_column(BigInteger)
    imap_last_uid: Mapped[int] = mapped_column(BigInteger, default=0, server_default="0")
    imap_last_polled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    imap_last_error: Mapped[str | None] = mapped_column(Text)
    updated_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class InboundMessage(Base):
    __tablename__ = "inbound_messages"
    __table_args__ = (
        UniqueConstraint("firm_id", "message_key", name="uq_inbound_messages_firm_key"),
        CheckConstraint(_in("status", MESSAGE_STATUSES), name="ck_inbound_messages_status"),
        CheckConstraint(_in("channel", CHANNELS), name="ck_inbound_messages_channel"),
        Index("ix_inbound_messages_firm_received", "firm_id", "received_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), index=True)
    message_key: Mapped[str] = mapped_column(String(64))  # sha256 of the Message-ID (or of the raw mail)
    message_id: Mapped[str | None] = mapped_column(String(300))  # as sent, for display
    channel: Mapped[str] = mapped_column(String(8))  # webhook | imap | test
    provider: Mapped[str | None] = mapped_column(String(12))  # postmark | mailgun | ses | resend | generic | imap
    recipient: Mapped[str | None] = mapped_column(String(200))
    from_address: Mapped[str | None] = mapped_column(String(300))
    from_domain: Mapped[str | None] = mapped_column(String(200))
    subject: Mapped[str | None] = mapped_column(String(500))
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    spf: Mapped[str | None] = mapped_column(String(12))
    dkim: Mapped[str | None] = mapped_column(String(12))
    dmarc: Mapped[str | None] = mapped_column(String(12))
    # the verdict as judged: {spf, dkim, dmarc, spf_domain, dkim_domains, source, hold}
    verdict: Mapped[dict | None] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(String(20), default="received")
    reason: Mapped[str | None] = mapped_column(Text)  # why held, failed or left alone, in plain words
    raw_file_id: Mapped[int | None] = mapped_column(ForeignKey("stored_files.id", ondelete="SET NULL"))
    confirm_link: Mapped[str | None] = mapped_column(Text)  # forwarding confirmation: shown, never opened by us
    confirm_code: Mapped[str | None] = mapped_column(String(40))
    imap_uid: Mapped[int | None] = mapped_column(BigInteger)
    released_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    released_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    job_id: Mapped[int | None] = mapped_column(ForeignKey("jobs.id", ondelete="SET NULL"))
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class InboundAttachment(Base):
    __tablename__ = "inbound_attachments"
    __table_args__ = (
        CheckConstraint(_in("status", ATTACHMENT_STATUSES), name="ck_inbound_attachments_status"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    message_id: Mapped[int] = mapped_column(ForeignKey("inbound_messages.id", ondelete="CASCADE"), index=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), index=True)
    position: Mapped[int] = mapped_column(Integer)  # order in the mail, so a repeat run matches its rows
    filename: Mapped[str] = mapped_column(String(255))
    content_type: Mapped[str | None] = mapped_column(String(120))
    size: Mapped[int] = mapped_column(BigInteger, default=0)
    status: Mapped[str] = mapped_column(String(10), default="queued")
    detail: Mapped[str | None] = mapped_column(Text)
    stored_file_id: Mapped[int | None] = mapped_column(ForeignKey("stored_files.id", ondelete="SET NULL"))
    upload_id: Mapped[int | None] = mapped_column(ForeignKey("rta_uploads.id", ondelete="SET NULL"))
    result: Mapped[dict | None] = mapped_column(JSON)
