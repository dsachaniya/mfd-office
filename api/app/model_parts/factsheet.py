"""Fund research data (package P28): fact-sheet figures, where holdings came from, NAV history
requests and the worked-out category figures.

- `scheme_facts`: TER, fund size (AUM) and the other fact-sheet fields. A row with no firm
  came from a loaded AMFI disclosure (shared by every firm, like `schemes`); a firm's own row
  holds what that office typed in or uploaded, and wins for that firm only. Empty fields fall
  through to the shared row.
- `fact_loads`: one row per TER or AUM file read, with what matched and what did not.
- `holding_sources`: per firm and scheme, where its holdings came from (CSV or an AMC's
  monthly portfolio file) and the portfolio date. `holding_isins` keeps each holding's ISIN
  when the file had one, so overlap can match the same stock named two ways.
- `nav_history_requests`: schemes whose NAV history a page asked for. A page view never
  downloads; the throttled `research.history` job does.
- `category_stats`: per peer group (sub-category and plan, growth options), the category
  averages, monthly average returns (for beta) and every member's quartile ranks. Worked
  out from NAVs we hold; refreshed nightly and whenever the group's NAVs move on.
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import JSON, Date, DateTime, ForeignKey, Integer, Numeric, String, Text, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from ..db import Base

FACT_SOURCES = ("amfi", "sample", "upload", "manual")


class SchemeFacts(Base):
    __tablename__ = "scheme_facts"
    __table_args__ = (
        UniqueConstraint("scheme_id", "firm_id", name="uq_scheme_facts_scheme_firm", postgresql_nulls_not_distinct=True),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    scheme_id: Mapped[int] = mapped_column(ForeignKey("schemes.id", ondelete="CASCADE"), index=True)
    # NULL: loaded from a public disclosure, shared by every firm
    firm_id: Mapped[int | None] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), index=True)
    expense_ratio: Mapped[Decimal | None] = mapped_column(Numeric(5, 2))  # total expense ratio, % a year
    ter_date: Mapped[date | None] = mapped_column(Date)
    ter_source: Mapped[str | None] = mapped_column(String(10))  # amfi | sample | upload | manual
    aum_cr: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))  # average AUM of this plan and option, ₹ crore
    aum_period: Mapped[str | None] = mapped_column(String(40))  # e.g. "Jul - Sep 2026"
    aum_source: Mapped[str | None] = mapped_column(String(10))
    benchmark: Mapped[str | None] = mapped_column(String(120))
    fund_manager: Mapped[str | None] = mapped_column(String(160))
    riskometer: Mapped[str | None] = mapped_column(String(30))
    min_purchase: Mapped[Decimal | None] = mapped_column(Numeric(18, 2))
    min_sip: Mapped[Decimal | None] = mapped_column(Numeric(18, 2))
    exit_load: Mapped[str | None] = mapped_column(String(200))
    launch_date: Mapped[date | None] = mapped_column(Date)
    updated_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class FactLoad(Base):
    __tablename__ = "fact_loads"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    firm_id: Mapped[int | None] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(String(4))  # ter | aum
    source: Mapped[str] = mapped_column(String(10))  # upload | amfi | sample
    file_name: Mapped[str | None] = mapped_column(String(200))
    period: Mapped[str | None] = mapped_column(String(40))
    rows: Mapped[int] = mapped_column(Integer, default=0)
    matched: Mapped[int] = mapped_column(Integer, default=0)  # schemes updated
    unmatched: Mapped[list | None] = mapped_column(JSON)  # names or codes we could not place (first 50)
    error: Mapped[str | None] = mapped_column(Text)
    created_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class HoldingSource(Base):
    __tablename__ = "holding_sources"
    __table_args__ = (UniqueConstraint("firm_id", "scheme_id", name="uq_holding_sources_firm_scheme"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), index=True)
    scheme_id: Mapped[int] = mapped_column(ForeignKey("schemes.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(String(10))  # csv | amc_file
    file_name: Mapped[str | None] = mapped_column(String(200))
    sheet: Mapped[str | None] = mapped_column(String(100))
    as_of: Mapped[date | None] = mapped_column(Date)
    uploaded_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    uploaded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class HoldingIsin(Base):
    __tablename__ = "holding_isins"
    holding_id: Mapped[int] = mapped_column(ForeignKey("scheme_holdings.id", ondelete="CASCADE"), primary_key=True)
    isin: Mapped[str] = mapped_column(String(12), index=True)


class NavHistoryRequest(Base):
    __tablename__ = "nav_history_requests"
    scheme_id: Mapped[int] = mapped_column(ForeignKey("schemes.id", ondelete="CASCADE"), primary_key=True)
    status: Mapped[str] = mapped_column(String(8), default="pending")  # pending | done | failed
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    rows: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str | None] = mapped_column(String(300))
    requested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    tried_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    done_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class CategoryStats(Base):
    __tablename__ = "category_stats"
    group_key: Mapped[str] = mapped_column(String(120), primary_key=True)  # "<sub-category>|<plan>"
    as_of: Mapped[date | None] = mapped_column(Date)  # latest NAV date among the members
    members: Mapped[int] = mapped_column(Integer, default=0)
    member_ids: Mapped[list] = mapped_column(JSON, default=list)
    data: Mapped[dict] = mapped_column(JSON, default=dict)
    computed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
