"""Support access and suspensions (package P31, the platform owner's console).

- `support_grants`: an agent (a firm's partner) lets the platform owner look at the firm's office for
  a while (24 hours by default). View-only unless the partner also allowed changes. One open grant
  per firm: a new one replaces the old; revoking it ends every support session under it.
- `support_sessions`: one row per time the owner signed in as someone of the firm under a grant.
  It names the `user_sessions` row made for it (whose cookie carries the `imp` claim), the owner's
  own session to go back to, and whether it is read-only.
- `firm_suspensions`: why and when the owner suspended a firm, and when it was lifted. The open row
  (lifted_at NULL) holds the reason shown at sign-in.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, Index, Integer, String, func, text
from sqlalchemy.orm import Mapped, mapped_column

from ..db import Base


class SupportGrant(Base):
    __tablename__ = "support_grants"
    __table_args__ = (
        Index("ix_support_grants_firm_open", "firm_id", postgresql_where=text("revoked_at IS NULL")),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), index=True)
    granted_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    # False: the owner may only look. True: the owner may also make changes (still audited).
    allow_write: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    note: Mapped[str | None] = mapped_column(String(300))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))


class SupportSession(Base):
    __tablename__ = "support_sessions"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    grant_id: Mapped[int] = mapped_column(ForeignKey("support_grants.id", ondelete="CASCADE"), index=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), index=True)
    # the session the owner acts in (a session of the target user, flagged by this row). SET NULL, so
    # the record of who looked outlives sessions.purge clearing ended sign-ins after 30 days
    session_id: Mapped[int | None] = mapped_column(ForeignKey("user_sessions.id", ondelete="SET NULL"), unique=True)
    impersonator_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), index=True)
    target_user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    # the owner's own session, given back when support ends
    owner_session_id: Mapped[int | None] = mapped_column(ForeignKey("user_sessions.id", ondelete="SET NULL"))
    read_only: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    reason: Mapped[str | None] = mapped_column(String(300))
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # ended | revoked | expired | logout
    end_reason: Mapped[str | None] = mapped_column(String(20))


class FirmSuspension(Base):
    __tablename__ = "firm_suspensions"
    __table_args__ = (
        Index("ix_firm_suspensions_open", "firm_id", postgresql_where=text("lifted_at IS NULL")),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), index=True)
    reason: Mapped[str] = mapped_column(String(500))
    suspended_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    suspended_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    lifted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    lifted_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
