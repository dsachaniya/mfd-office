"""Email links for accounts, and who switched a login off (package P19).

- `email_tokens`: one row per link emailed to a person: verify an email address, reset a password,
  accept an invite, or confirm a new email address. Only the SHA-256 of the token is kept; the
  token itself lives only in the email. A link works once (`used_at`), until `expires_at`, and stops
  working when a newer link of the same kind is sent or the password is set another way
  (`revoked_at`). `email` is the address it was sent to (the new address for `change_email`);
  a link sent to an address the login no longer uses does not work.
- `login_switch_offs`: one row while a login is switched off, naming who did it. Staff may switch
  an investor login back on only when staff switched it off.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Integer, String, func, text
from sqlalchemy.orm import Mapped, mapped_column

from ..db import Base

TOKEN_PURPOSES = ("verify", "reset", "invite", "change_email")


class EmailToken(Base):
    __tablename__ = "email_tokens"
    __table_args__ = (
        CheckConstraint("purpose IN ('verify', 'reset', 'invite', 'change_email')", name="ck_email_tokens_purpose"),
        Index("ix_email_tokens_user_open", "user_id", "purpose", postgresql_where=text("used_at IS NULL AND revoked_at IS NULL")),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    purpose: Mapped[str] = mapped_column(String(14))
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    # NULL for the platform owner, who belongs to no firm
    firm_id: Mapped[int | None] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), index=True)
    email: Mapped[str] = mapped_column(String(200))
    # who sent it (an invite or a partner's reset); NULL when the person asked for it themselves
    created_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    outbox_id: Mapped[int | None] = mapped_column(ForeignKey("mail_outbox.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class LoginSwitchOff(Base):
    __tablename__ = "login_switch_offs"

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    firm_id: Mapped[int | None] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), index=True)
    by_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    by_role: Mapped[str] = mapped_column(String(12))  # partner | staff | owner
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
