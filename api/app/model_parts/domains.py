"""A firm's own web addresses (white label): clients open e.g. wealth.agentfirm.in and see the firm's
sign-in, name and icon, over TLS.

A row starts unverified. The firm puts a TXT record at `_mfd-office.<hostname>` holding
`mfd-office-verify=<token>`; the DNS check (app/services/domains.py, job `domains.verify`) sets
`verified_at` once it finds it. Only verified addresses get a certificate (Caddy asks
/api/public/tls-allowed) or resolve to the firm (/api/public/brand-by-host).

`<slug>.<TLS_FIRM_DOMAIN>` subdomains need no row: they follow the firm's link name.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Integer, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from ..db import Base

TLS_STATES = ("waiting", "ready", "issued", "failed")


class FirmDomain(Base):
    __tablename__ = "firm_domains"
    __table_args__ = (
        CheckConstraint("tls_status IN ('waiting', 'ready', 'issued', 'failed')", name="ck_firm_domains_tls_status"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), index=True)
    # lower case, IDNA (punycode) form, no trailing dot
    hostname: Mapped[str] = mapped_column(String(253), unique=True)
    # the value the firm puts in its TXT record (not a secret: it proves control of the DNS zone)
    token: Mapped[str] = mapped_column(String(64))
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # waiting: not verified yet · ready: verified, a certificate is fetched on the first visit ·
    # issued: Caddy has asked for (and been allowed) a certificate · failed: verified but not pointing here
    tls_status: Mapped[str] = mapped_column(String(10), default="waiting", server_default="waiting")
    tls_asked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # the last DNS check, for the settings page
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(Text)
    points_here: Mapped[bool | None] = mapped_column()  # CNAME/A seen pointing at the platform
    checks: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    created_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
