"""RTA level 3 jobs: fire due mailback schedules, make the requests, deliver simulated files.

- `mailback.tick` (built-in schedule, every 5 minutes): enqueue a `mailback.request` job for each
  firm schedule that is due, match files that arrived to open requests and mark requests with no
  file after 36 hours overdue.
- `mailback.request` (per firm): one schedule run; every report of it asked for once.
- `mailback.mock_deliver` (per firm): the simulated registrar's synthetic file, imported.
"""

from __future__ import annotations

from ...services import mailback_schedule as mb
from ..registry import Fatal, JobContext, handler


@handler(mb.TICK_KIND, timeout=300, max_attempts=1)
def tick(ctx: JobContext) -> dict:
    jobs = mb.fire_due(ctx.db)
    ctx.check()
    checked = mb.check_requests(ctx.db)
    return {"enqueued": len(jobs), **checked}


@handler(mb.REQUEST_KIND, timeout=600, max_attempts=3)
def request(ctx: JobContext) -> dict:
    if ctx.firm_id is None:
        raise Fatal("A mailback request belongs to a firm")
    try:
        schedule_id, slot = int(ctx.payload["schedule_id"]), str(ctx.payload["slot"])
    except (KeyError, TypeError, ValueError):
        raise Fatal("The job does not say which schedule to run") from None
    try:
        rows = mb.run_schedule(ctx.db, ctx.firm_id, schedule_id, slot, user_id=ctx.payload.get("user_id"))
    except mb.MailbackRefused as e:
        raise Fatal(str(e)) from None
    return {"requests": [{"id": r.id, "report": r.report, "status": r.status} for r in rows]}


@handler(mb.DELIVER_KIND, timeout=1800, max_attempts=3)
def mock_deliver(ctx: JobContext) -> dict:
    if ctx.firm_id is None:
        raise Fatal("A mailback delivery belongs to a firm")
    try:
        request_id = int(ctx.payload["request_id"])
    except (KeyError, TypeError, ValueError):
        raise Fatal("The job does not say which request to deliver") from None
    try:
        req = mb.deliver_mock(ctx.db, ctx.firm_id, request_id)
    except mb.MailbackRefused as e:
        raise Fatal(str(e)) from None
    return {"request_id": req.id, "status": req.status, "upload_id": req.upload_id, "simulated": True}
