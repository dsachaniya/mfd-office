"""Brokerage rate cards: what each fund house has agreed to pay the firm.

One row is one rate from an AMC's rate letter (or typed in by hand): a trail rate (per cent a year
of the AUM, accrued daily) or an upfront rate (per cent of the money put in), for a scheme, for a
category of an AMC's schemes, for all of an AMC's schemes, or for a category across AMCs, from
`effective_from` until `effective_to` (open when empty). `arn_id` narrows a rate to one of the
firm's ARNs; empty means every ARN.

When several cards fit a scheme on a day, the most specific wins (scheme, then AMC and
sub-category, AMC and category, AMC, sub-category, category; one naming an ARN beats one that does
not), and among equally specific cards the one that took effect last. So loading a new rate letter
supersedes the old one from its date without editing the old one. The reconciliation that reads
these cards is app/services/brokerage_recon.py.
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import CheckConstraint, Date, DateTime, ForeignKey, Index, Integer, Numeric, String, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base

RATE_KINDS = ("trail", "upfront")
RATE_SOURCES = ("manual", "csv")


class RateCard(Base):
    __tablename__ = "rate_cards"
    __table_args__ = (
        CheckConstraint("kind IN ('trail', 'upfront')", name="ck_rate_cards_kind"),
        CheckConstraint("source IN ('manual', 'csv')", name="ck_rate_cards_source"),
        CheckConstraint("rate >= 0", name="ck_rate_cards_rate"),
        CheckConstraint("effective_to IS NULL OR effective_to >= effective_from", name="ck_rate_cards_dates"),
        Index("ix_rate_cards_firm_kind", "firm_id", "kind"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), index=True)
    arn_id: Mapped[int | None] = mapped_column(ForeignKey("arns.id", ondelete="CASCADE"), index=True)
    amc_id: Mapped[int | None] = mapped_column(ForeignKey("amcs.id", ondelete="CASCADE"), index=True)
    scheme_id: Mapped[int | None] = mapped_column(ForeignKey("schemes.id", ondelete="CASCADE"), index=True)
    # a scheme category (Equity | Debt | Hybrid | Other) or sub-category ("Large Cap Fund"), as in schemes
    category: Mapped[str | None] = mapped_column(String(80))
    kind: Mapped[str] = mapped_column(String(8), default="trail")  # trail | upfront
    rate: Mapped[Decimal] = mapped_column(Numeric(8, 4))  # per cent: a year for trail, of the amount for upfront
    effective_from: Mapped[date] = mapped_column(Date)
    effective_to: Mapped[date | None] = mapped_column(Date)
    source: Mapped[str] = mapped_column(String(8), default="manual")  # manual | csv
    note: Mapped[str | None] = mapped_column(String(200))  # e.g. the rate letter's reference
    created_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())
