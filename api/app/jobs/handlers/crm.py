"""CRM jobs (package P29).

- `crm.task_digest` daily, per firm: email each person in the office the tasks due today or
  overdue and the leads to follow up (app/services/crm.py `task_digest`). Its schedule
  (ScheduleSpec "crm-task-digest", 07:45 IST, per firm) is listed for app/jobs/scheduler.py BUILTIN.
"""

from __future__ import annotations

from ...services import crm
from ..registry import JobContext, handler


@handler("crm.task_digest", timeout=600)
def task_digest(ctx: JobContext) -> dict:
    firm_id = ctx.firm_id or ctx.payload.get("firm_id")
    if not firm_id:
        return {"skipped": "no firm"}
    return crm.task_digest(ctx.db, int(firm_id))
