"""WhatsApp (package P39): opt-ins, approved templates, sends and shared links.

- `whatsapp_opt_ins`: each time an investor agreed to get WhatsApp messages from the firm's business
  number, for one mobile number. A business API provider may only message people who opted in, so a
  message to a client with no open opt-in (or an opt-in for another number) is not sent. Rows are
  kept: a withdrawal sets `withdrawn_at`, and opting in again is a new row. At most one open row per
  client (uq_whatsapp_opt_ins_open_client).
- `whatsapp_templates`: the firm's register of Meta-approved message templates (name and language
  exactly as approved), what kind of message each may carry, and which merge fields fill its
  numbered placeholders. A business-initiated WhatsApp message must use an approved template.
- `text_sends`: what the WhatsApp or SMS channel did with one Message: the provider, the provider's
  message id (the delivery-status webhook finds the message by it), the template used and the raw
  provider status. Goes with its message.
- `whatsapp_share_links`: a link to a client's portfolio statement or a document from their vault,
  sent by the office from its own WhatsApp (click-to-chat). Only a hash of the secret token is kept;
  links expire and can be revoked. Goes with the client.

`user_id`-like columns (`given_by`, `created_by`) are plain integers, so the record outlives the login.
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

OPT_IN_SOURCES = ("office", "investor", "reply", "form", "import")
TEMPLATE_CATEGORIES = ("marketing", "utility", "authentication")
TEMPLATE_STATUSES = ("approved", "pending", "rejected", "paused")
SHARE_KINDS = ("portfolio", "document")
SEND_CHANNELS = ("whatsapp", "sms")


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


class WhatsAppOptIn(Base):
    __tablename__ = "whatsapp_opt_ins"
    __table_args__ = (
        CheckConstraint(_in("source", OPT_IN_SOURCES), name="ck_whatsapp_opt_ins_source"),
        Index("uq_whatsapp_opt_ins_open_client", "client_id", unique=True, postgresql_where=text("withdrawn_at IS NULL")),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), index=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("clients.id", ondelete="CASCADE"), index=True)
    mobile: Mapped[str] = mapped_column(String(20))  # as WhatsApp wants it: country code and number, digits only
    source: Mapped[str] = mapped_column(String(12))
    note: Mapped[str | None] = mapped_column(String(300))  # how it was given: "said yes on a call on 2 Dec"
    given_by: Mapped[int | None] = mapped_column(Integer)
    given_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    withdrawn_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    withdrawn_reason: Mapped[str | None] = mapped_column(String(120))


class WhatsAppTemplate(Base):
    __tablename__ = "whatsapp_templates"
    __table_args__ = (
        UniqueConstraint("firm_id", "name", "language", name="uq_whatsapp_templates_firm_name_language"),
        CheckConstraint(_in("category", TEMPLATE_CATEGORIES), name="ck_whatsapp_templates_category"),
        CheckConstraint(_in("status", TEMPLATE_STATUSES), name="ck_whatsapp_templates_status"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(120))  # the template's name at Meta, e.g. festival_greeting
    language: Mapped[str] = mapped_column(String(10), default="en")
    category: Mapped[str] = mapped_column(String(16), default="marketing")
    body: Mapped[str] = mapped_column(Text)  # the approved text with {{1}}, {{2}} …
    params: Mapped[list] = mapped_column(JSON, default=list)  # merge field for each placeholder, in order
    uses: Mapped[list] = mapped_column(JSON, default=list)  # message kinds it carries: campaign, greeting, reminder, report
    status: Mapped[str] = mapped_column(String(10), default="approved")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class TextSend(Base):
    __tablename__ = "text_sends"
    __table_args__ = (CheckConstraint(_in("channel", SEND_CHANNELS), name="ck_text_sends_channel"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), index=True)
    message_id: Mapped[int] = mapped_column(ForeignKey("messages.id", ondelete="CASCADE"), unique=True)
    channel: Mapped[str] = mapped_column(String(10))
    provider: Mapped[str] = mapped_column(String(12))  # mock | meta | gupshup | aisensy | msg91
    provider_message_id: Mapped[str | None] = mapped_column(String(128), unique=True)
    template_name: Mapped[str | None] = mapped_column(String(160))
    status: Mapped[str] = mapped_column(String(12))  # the provider's word: simulated, queued, sent, delivered, read, failed
    error: Mapped[str | None] = mapped_column(String(300))
    note: Mapped[str | None] = mapped_column(String(300))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class WhatsAppShareLink(Base):
    __tablename__ = "whatsapp_share_links"
    __table_args__ = (CheckConstraint(_in("kind", SHARE_KINDS), name="ck_whatsapp_share_links_kind"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), index=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("clients.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(String(10))
    document_id: Mapped[int | None] = mapped_column(ForeignKey("documents.id", ondelete="CASCADE"), index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    created_by: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    open_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    last_opened_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


# The channels registry (app/integrations/channels.py) starts with mock SMS and WhatsApp channels; these
# imports replace them with the real adapters in every process that loads the models (API, worker, jobs,
# scripts). Kept at the end so the classes above exist when the adapters import them.
from ..integrations import sms as _sms_channel  # noqa: E402,F401
from ..integrations import whatsapp as _whatsapp_channel  # noqa: E402,F401
