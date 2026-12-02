"""Outgoing email: the outbox, the per-firm suppression list, provider events and the send throttle.

- `mail_outbox` holds every email handed to `services.mailer.send_email`, one row per recipient.
  A row is sent by the `mail.send` job; its status then follows the provider's webhooks.
  When the email is a client message (`messages`), `message_id` points at it and the
  message's status is kept in step.
- `mail_suppressions` is the firm's list of addresses that must not get mail: a hard bounce
  or a spam complaint stops all mail, an unsubscribe stops marketing mail only.
- `mail_events` records each provider event once (provider + event id), so a webhook
  delivered twice changes nothing the second time.
- `mail_throttle` spaces sends per provider across every worker process.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    JSON,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from ..db import Base

MAIL_CATEGORIES = ("transactional", "marketing")
OUTBOX_STATUSES = (
    "queued", "sent", "delivered", "opened", "bounced", "complained", "failed", "suppressed", "simulated",
)
SUPPRESSION_REASONS = ("bounce", "complaint", "unsubscribe", "manual")


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


class MailOutbox(Base):
    __tablename__ = "mail_outbox"
    __table_args__ = (
        CheckConstraint(_in("category", MAIL_CATEGORIES), name="ck_mail_outbox_category"),
        CheckConstraint(_in("status", OUTBOX_STATUSES), name="ck_mail_outbox_status"),
        Index("ix_mail_outbox_provider_id", "provider", "provider_message_id"),
        Index("ix_mail_outbox_queued", "id", postgresql_where=text("status = 'queued'")),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    # NULL for platform mail that belongs to no firm (the owner's own notices)
    firm_id: Mapped[int | None] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), index=True)
    message_id: Mapped[int | None] = mapped_column(ForeignKey("messages.id", ondelete="SET NULL"), index=True)
    category: Mapped[str] = mapped_column(String(14))
    to_address: Mapped[str] = mapped_column(String(200))
    from_address: Mapped[str] = mapped_column(String(300))
    reply_to: Mapped[str | None] = mapped_column(String(200))
    subject: Mapped[str] = mapped_column(String(300))
    html: Mapped[str | None] = mapped_column(Text)
    text: Mapped[str | None] = mapped_column(Text)
    # [{"filename", "content_type", "stored_file_id"} | {"filename", "content_type", "content_b64"}]
    attachments: Mapped[list | None] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(String(12), default="queued", server_default="queued")
    provider: Mapped[str | None] = mapped_column(String(12))  # mock | smtp | resend | postmark | ses
    provider_message_id: Mapped[str | None] = mapped_column(String(250))
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    error: Mapped[str | None] = mapped_column(String(500))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    opened_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    bounced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    complained_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class MailSuppression(Base):
    __tablename__ = "mail_suppressions"
    __table_args__ = (
        UniqueConstraint("firm_id", "address", "reason", name="uq_mail_suppressions_firm_address_reason"),
        CheckConstraint(_in("reason", SUPPRESSION_REASONS), name="ck_mail_suppressions_reason"),
        CheckConstraint("scope IN ('all', 'marketing')", name="ck_mail_suppressions_scope"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), index=True)
    address: Mapped[str] = mapped_column(String(200))  # lower case
    reason: Mapped[str] = mapped_column(String(12))
    scope: Mapped[str] = mapped_column(String(10))  # all | marketing
    outbox_id: Mapped[int | None] = mapped_column(ForeignKey("mail_outbox.id", ondelete="SET NULL"))
    detail: Mapped[str | None] = mapped_column(String(300))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class MailEvent(Base):
    __tablename__ = "mail_events"
    __table_args__ = (UniqueConstraint("provider", "event_id", name="uq_mail_events_provider_event"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    provider: Mapped[str] = mapped_column(String(12))
    event_id: Mapped[str] = mapped_column(String(250))
    type: Mapped[str] = mapped_column(String(20))  # sent | delivered | opened | bounced | soft_bounce | complained | …
    outbox_id: Mapped[int | None] = mapped_column(ForeignKey("mail_outbox.id", ondelete="SET NULL"), index=True)
    provider_message_id: Mapped[str | None] = mapped_column(String(250))
    detail: Mapped[str | None] = mapped_column(String(500))
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class MailThrottle(Base):
    __tablename__ = "mail_throttle"

    provider: Mapped[str] = mapped_column(String(12), primary_key=True)
    next_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
