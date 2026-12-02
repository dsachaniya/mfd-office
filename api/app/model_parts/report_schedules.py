"""Branded PDF statements: the firm's statement settings, report schedules and what each run sent (P43).

- `statement_settings`: one row per firm, the disclaimer printed on every statement (the name, logo,
  colour and ARN come from the firm itself).
- `report_schedules`: a set of statements (valuation, transactions, capital gains ...) sent by email to a
  client, every member of a family, or every client a saved segment picks, monthly, quarterly, yearly or
  after the financial year ends. A schedule that names a client, family or segment goes with it
  (ON DELETE CASCADE).
- `report_runs`: one row per schedule, investor and period, so a period is never emailed twice
  (unique on schedule, client and period). A run row goes with its client (ON DELETE CASCADE), so an
  erased investor leaves nothing behind here. It outlives its schedule: deleting a schedule sets
  schedule_id to NULL and keeps the row (with the schedule's name), so what was sent stays on record and
  the investor can still download it again.
"""

from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import JSON, Boolean, Date, DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from ..db import Base


class StatementSettings(Base):
    __tablename__ = "statement_settings"
    firm_id: Mapped[int] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), primary_key=True)
    disclaimer: Mapped[str | None] = mapped_column(Text)  # None: the platform's standard wording
    updated_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class ReportSchedule(Base):
    __tablename__ = "report_schedules"
    __table_args__ = (Index("ix_report_schedules_due", "enabled", "next_run_on"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(120))
    target: Mapped[str] = mapped_column(String(10))  # client | family | segment
    client_id: Mapped[int | None] = mapped_column(ForeignKey("clients.id", ondelete="CASCADE"), index=True)
    family_id: Mapped[int | None] = mapped_column(ForeignKey("families.id", ondelete="CASCADE"), index=True)
    segment_id: Mapped[int | None] = mapped_column(ForeignKey("client_segments.id", ondelete="CASCADE"), index=True)
    reports: Mapped[list] = mapped_column(JSON)  # statement kinds, see services/pdf/statements.KINDS
    frequency: Mapped[str] = mapped_column(String(12))  # monthly | quarterly | yearly | fy_end
    day: Mapped[int] = mapped_column(Integer, default=5, server_default="5")  # day of the month it runs, 1 to 28
    held: Mapped[str] = mapped_column(String(10), default="all", server_default="all")  # all | agent
    protect: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")  # PDF password = the PAN
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    next_run_on: Mapped[date | None] = mapped_column(Date)
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_period: Mapped[str | None] = mapped_column(String(60))
    last_result: Mapped[dict | None] = mapped_column(JSON)  # {"sent": 3, "skipped": 1, "failed": 0, "already": 0}
    created_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class ReportRun(Base):
    __tablename__ = "report_runs"
    __table_args__ = (UniqueConstraint("schedule_id", "client_id", "period", name="uq_report_runs_schedule_client_period"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), index=True)
    # NULL once the schedule is deleted; the history stays
    schedule_id: Mapped[int | None] = mapped_column(ForeignKey("report_schedules.id", ondelete="SET NULL"), index=True)
    schedule_name: Mapped[str | None] = mapped_column(String(120))  # the schedule's name when it sent this
    client_id: Mapped[int] = mapped_column(ForeignKey("clients.id", ondelete="CASCADE"), index=True)
    period: Mapped[str] = mapped_column(String(40))  # "2026-11-01..2026-11-30"
    period_label: Mapped[str] = mapped_column(String(60))  # "November 2026"
    status: Mapped[str] = mapped_column(String(12))  # sent | skipped | failed
    reports: Mapped[list | None] = mapped_column(JSON)  # the kinds attached
    outbox_id: Mapped[int | None] = mapped_column(ForeignKey("mail_outbox.id", ondelete="SET NULL"))
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
