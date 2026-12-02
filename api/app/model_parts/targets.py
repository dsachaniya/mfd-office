"""Monthly business targets (package P25): what a firm, or one of its ARNs, aims for each month.

One row per firm, ARN (NULL = the whole firm), month and metric. `month` is the first day of
the month. The business MIS sets the achievement beside each target:

- aum        AUM at the month's end (today for the current month), agent-held funds only;
- net_sales  purchases and SIP instalments less redemptions and SWP in the month;
- sip_book   the monthly instalments of the SIPs running at the month's end.
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import Date, DateTime, ForeignKey, Integer, Numeric, String, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base

TARGET_METRICS = ("aum", "net_sales", "sip_book")


class BusinessTarget(Base):
    __tablename__ = "business_targets"
    __table_args__ = (
        # a firm-wide target has arn_id NULL; NULLS NOT DISTINCT keeps one such row per month and metric
        UniqueConstraint("firm_id", "arn_id", "month", "metric", name="uq_business_targets_firm_arn_month_metric",
                         postgresql_nulls_not_distinct=True),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), index=True)
    arn_id: Mapped[int | None] = mapped_column(ForeignKey("arns.id", ondelete="CASCADE"), index=True)
    month: Mapped[date] = mapped_column(Date)  # first of the month
    metric: Mapped[str] = mapped_column(String(12))  # aum | net_sales | sip_book
    amount: Mapped[Decimal] = mapped_column(Numeric(18, 2))
    updated_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())
