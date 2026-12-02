"""Other holdings (package P38): the daily snapshot.

- `other_holdings.snapshot`, per firm: works out every insurance policy, deposit, small savings
  scheme and hand-valued holding and writes its value into the linked `other_assets` row, so /wealth,
  net worth and reports show today's accrued interest without any change there
  (app/services/other_holdings.py `sync_firm`, under the firm's lock so API saves wait for it; a
  holding that fails is logged and skipped). Safe to repeat: rows are updated in place.
  Its schedule (ScheduleSpec "other-holdings-snapshot", 06:00 IST, per firm) is listed for
  app/jobs/scheduler.py BUILTIN. Without a firm it runs for every firm that has holdings.

payload: {"date": "YYYY-MM-DD"} to work values out as on another day.
"""

from __future__ import annotations

from datetime import date

from sqlalchemy import select

from ...model_parts.other_holdings import OtherHolding
from ...models import Firm
from ...services import other_holdings as oh
from ..registry import JobContext, handler


@handler("other_holdings.snapshot", timeout=1200)
def snapshot(ctx: JobContext) -> dict:
    day = date.fromisoformat(ctx.payload["date"]) if ctx.payload.get("date") else oh.today_ist()
    firm_id = ctx.firm_id or ctx.payload.get("firm_id")
    if firm_id:
        firm = ctx.db.get(Firm, int(firm_id))
        if firm is None:
            return {"skipped": "The firm no longer exists"}
        return oh.sync_firm(ctx.db, firm.id, day)
    firms = list(ctx.db.scalars(select(OtherHolding.firm_id).distinct().order_by(OtherHolding.firm_id)))
    totals = {"firms": 0, "written": 0, "removed": 0, "none": 0, "failed": 0, "date": day.isoformat()}
    for fid in firms:
        ctx.check()
        done = oh.sync_firm(ctx.db, fid, day)
        ctx.db.commit()  # one firm at a time: releases that firm's lock before the next
        totals["firms"] += 1
        for k in ("written", "removed", "none", "failed"):
            totals[k] += done[k]
    return totals
