"""Planning tables (package P27).

- goal_asset_mappings: part of an asset outside mutual funds (an `other_assets` row: a fixed
  deposit, PPF, gold, shares …) earmarked for a goal, by percent, like goal_mappings does for a
  fund holding. Each asset may grow at its own expected return; NULL means the goal's.
- retirement_plans: a saved retirement cash-flow plan for one client. `inputs` holds the
  calculator's inputs (services/planning.RetirementInputs); the cash flow is worked out again
  on every read, so a change of the maths never leaves a stale table behind.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from sqlalchemy import JSON, DateTime, ForeignKey, Integer, Numeric, String, Text, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base


class GoalAssetMapping(Base):
    __tablename__ = "goal_asset_mappings"
    __table_args__ = (UniqueConstraint("goal_id", "other_asset_id", name="uq_goal_asset_mappings_goal_asset"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), index=True)
    goal_id: Mapped[int] = mapped_column(ForeignKey("goals.id", ondelete="CASCADE"), index=True)
    other_asset_id: Mapped[int] = mapped_column(ForeignKey("other_assets.id", ondelete="CASCADE"), index=True)
    allocation_pct: Mapped[Decimal] = mapped_column(Numeric(5, 2), default=100)
    expected_return: Mapped[Decimal | None] = mapped_column(Numeric(5, 2))  # % a year; NULL = the goal's
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class RetirementPlan(Base):
    __tablename__ = "retirement_plans"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), index=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("clients.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(160))
    inputs: Mapped[dict] = mapped_column(JSON)
    notes: Mapped[str | None] = mapped_column(Text)
    created_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())
