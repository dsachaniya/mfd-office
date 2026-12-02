"""Scheme master tables (package P06): every ISIN of a scheme, the registrars' own scheme
codes, the codes and names we could not match yet, and which schemes had their NAV
history backfilled.

`scheme_isins` and `rta_scheme_codes` are shared by every firm, like `schemes`: a
registrar's product code means the same scheme whoever's file it came in. A mapping an
office confirms by hand is marked `manual`, remembers which firm confirmed it, and is
never overwritten by one learned from a file. The unmatched queue belongs to a firm,
because it lists what came in that firm's files.
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    JSON,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from ..db import Base


class SchemeIsin(Base):
    """AMFI lists two ISINs per scheme row: growth or IDCW payout, and IDCW reinvestment."""

    __tablename__ = "scheme_isins"
    isin: Mapped[str] = mapped_column(String(12), primary_key=True)
    scheme_id: Mapped[int] = mapped_column(ForeignKey("schemes.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(String(10), default="main")  # main (growth / payout) | reinvest
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class RtaSchemeCode(Base):
    """A registrar's code for a scheme. `product_code` is CAMS PRODCODE or KFintech's scheme
    code; `name_key` is used instead when a mapping was confirmed for a row with no code: the
    normalised scheme name, or "isin:<ISIN>" / "amfi:<code>" for an ISIN or AMFI code that AMFI
    does not list (yet), and is "" otherwise. `plan` and `option` hold canonical tokens
    (REGULAR / DIRECT; GROWTH / IDCW / IDCW-PAYOUT / IDCW-REINVEST / IDCW-BONUS) or "".
    Empty parts are "" so the unique key works."""

    __tablename__ = "rta_scheme_codes"
    __table_args__ = (UniqueConstraint("rta", "amc_code", "product_code", "plan", "option", "name_key"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    rta: Mapped[str] = mapped_column(String(10))  # CAMS | KFINTECH
    amc_code: Mapped[str] = mapped_column(String(20), default="", server_default="")
    product_code: Mapped[str] = mapped_column(String(30), default="", server_default="")
    plan: Mapped[str] = mapped_column(String(20), default="", server_default="")
    option: Mapped[str] = mapped_column(String(20), default="", server_default="")
    name_key: Mapped[str] = mapped_column(String(200), default="", server_default="")
    scheme_id: Mapped[int] = mapped_column(ForeignKey("schemes.id", ondelete="CASCADE"), index=True)
    source: Mapped[str] = mapped_column(String(8), default="learned")  # learned | manual
    confidence: Mapped[Decimal] = mapped_column(Numeric(4, 3), default=Decimal(1))
    seen_count: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    first_seen: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    last_seen: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    # who confirmed a manual mapping (NULL for learned ones)
    firm_id: Mapped[int | None] = mapped_column(ForeignKey("firms.id", ondelete="SET NULL"), index=True)
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))


class UnmatchedSchemeCode(Base):
    """A scheme code or name from a firm's file that did not resolve, kept until someone maps it."""

    __tablename__ = "unmatched_scheme_codes"
    # the key alone is indexed too: a learned or confirmed mapping closes every firm's items for it
    __table_args__ = (UniqueConstraint("firm_id", "key"), Index("ix_unmatched_scheme_codes_key", "key"))
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), index=True)
    key: Mapped[str] = mapped_column(String(300))  # rta|amc|product|plan|option|name_key (see scheme_match.code_key)
    rta: Mapped[str] = mapped_column(String(10))
    amc_code: Mapped[str] = mapped_column(String(20), default="", server_default="")
    product_code: Mapped[str] = mapped_column(String(30), default="", server_default="")
    plan: Mapped[str] = mapped_column(String(20), default="", server_default="")
    option: Mapped[str] = mapped_column(String(20), default="", server_default="")
    name: Mapped[str | None] = mapped_column(String(300))
    isin: Mapped[str | None] = mapped_column(String(12))
    amfi_code: Mapped[str | None] = mapped_column(String(12))
    reason: Mapped[str] = mapped_column(String(20))  # ambiguous | no_candidate | weak
    candidates: Mapped[list | None] = mapped_column(JSON)  # [{scheme_id, score}] when last seen
    seen_count: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    first_seen: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    last_seen: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    resolved_scheme_id: Mapped[int | None] = mapped_column(ForeignKey("schemes.id", ondelete="SET NULL"))
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    resolved_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))


class NavBackfill(Base):
    """When a scheme's full NAV history was last downloaded, and what it covered. A scheme
    launched after the date we wanted starts later; this row says we already hold all there is."""

    __tablename__ = "nav_backfills"
    scheme_id: Mapped[int] = mapped_column(ForeignKey("schemes.id", ondelete="CASCADE"), primary_key=True)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    wanted_from: Mapped[date] = mapped_column(Date)
    first_date: Mapped[date | None] = mapped_column(Date)
    last_date: Mapped[date | None] = mapped_column(Date)
    rows: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str | None] = mapped_column(String(300))
