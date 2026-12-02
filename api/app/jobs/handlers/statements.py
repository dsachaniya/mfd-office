"""Scheduled statements by email (P43).

- `statements.run`  daily for each active firm (schedule "statements-daily"): every report schedule whose
  date has come sends its latest period, then moves to its next date.
- `statements.send` one schedule now ("Send now" in the office): the latest period that has ended, to
  anyone who has not had it yet.

Both are safe to repeat: services/pdf/schedules writes one report_runs row per schedule, investor and
period and commits after each investor, so an investor never gets the same period twice.
"""

from __future__ import annotations

from datetime import date

from ...model_parts.report_schedules import ReportSchedule
from ...models import Firm
from ...services.pdf import schedules
from ..registry import Fatal, JobContext, handler


def _day(ctx: JobContext) -> date | None:
    raw = ctx.payload.get("date")
    try:
        return date.fromisoformat(raw) if raw else None
    except ValueError:
        raise Fatal("payload.date looks like 2026-12-01") from None


@handler("statements.run", timeout=3600)
def run_statements(ctx: JobContext) -> dict:
    if ctx.firm_id is None:
        raise Fatal("Statements need a firm")
    firm = ctx.db.get(Firm, ctx.firm_id)
    if firm is None:
        raise Fatal("The firm no longer exists")
    if not firm.is_active:
        return {"skipped": "The firm is switched off"}
    return schedules.run_due(ctx.db, firm.id, _day(ctx), ctx.check)


@handler("statements.send", timeout=3600)
def send_statements(ctx: JobContext) -> dict:
    schedule = ctx.db.get(ReportSchedule, int(ctx.payload.get("schedule_id") or 0))
    if schedule is None or (ctx.firm_id is not None and schedule.firm_id != ctx.firm_id):
        raise Fatal("The schedule no longer exists")
    firm = ctx.db.get(Firm, schedule.firm_id)
    if firm is None or not firm.is_active:
        return {"skipped": "The firm is switched off"}
    return schedules.run_schedule_now(ctx.db, schedule, _day(ctx), ctx.check)
