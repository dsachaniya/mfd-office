"""Alerts: each firm's morning run (alerts.run, per firm, then the morning email) and the platform
owner's watchdog (alerts.platform). Both are safe to repeat: alerts are kept one per dedupe key,
the morning email goes once a day per person and an investor is mailed once per alert."""

from __future__ import annotations

from datetime import date

from ...config import settings
from ...models import Firm
from ...services.alerts import engine
from ..registry import Fatal, JobContext, handler


@handler("alerts.run", timeout=1800)
def run_alerts(ctx: JobContext) -> dict:
    """payload: {"date": "YYYY-MM-DD"} to run as of another Indian date, {"digest": false} to skip the
    morning email (a run from the Alerts page)."""
    if ctx.firm_id is None:
        raise Fatal("An alert run needs a firm")
    firm = ctx.db.get(Firm, ctx.firm_id)
    if firm is None:
        raise Fatal("The firm no longer exists")
    if not firm.is_active:
        return {"skipped": "The firm is switched off"}
    ctx.check()
    day = date.fromisoformat(ctx.payload["date"]) if ctx.payload.get("date") else engine.today_ist()
    summary = engine.run_firm(ctx.db, firm.id, today=day)
    summary.pop("new_ids", None)
    ctx.check()
    summary["investor_mail"] = engine.mail_investors(ctx.db, firm.id)
    if ctx.payload.get("digest", True):
        summary["digest"] = engine.send_digests(ctx.db, firm.id, today=day)
    summary["simulated_mail"] = settings.mail_mode == "mock"
    return summary


@handler("alerts.platform", timeout=600)
def run_platform_alerts(ctx: JobContext) -> dict:
    ctx.check()
    summary = engine.run_platform(ctx.db)
    summary.pop("new_ids", None)
    return summary
