"""Data lifecycle jobs (package P23).

- `data.export`        {"export_id"}: build one export ZIP, keep it for a day and email the link.
- `data.retention`     daily, platform-wide: raw files after 90 days, files past their retention,
                       expired exports, old sessions and finished jobs (app/services/data_erasure.py).
- `data.firm_closures` daily, platform-wide: hard-delete every firm whose grace period is over.
- `data.requests_due`  daily, per firm: remind the office of overdue and nearly due data requests.
"""

from __future__ import annotations

import logging

from sqlalchemy import select

from ...db import SessionLocal
from ...services import data_erasure, data_export, data_requests
from ..registry import Fatal, JobContext, Stopped, handler

log = logging.getLogger("app.data")

EXPORT_ATTEMPTS = 3


@handler("data.export", timeout=3600, max_attempts=EXPORT_ATTEMPTS)
def export(ctx: JobContext) -> dict:
    export_id = int(ctx.payload.get("export_id") or 0)
    if not export_id:
        raise Fatal("No export to make")
    try:
        return data_export.run_export(ctx.db, export_id, ctx.check)
    except Exception as exc:
        # cancelled, unrecoverable (Fatal) or the last try: the export will not come, so say so
        if isinstance(exc, Fatal) or ctx.attempt >= EXPORT_ATTEMPTS or (isinstance(exc, Stopped) and _cancelled(ctx.job_id)):
            ctx.db.rollback()
            with SessionLocal() as db:  # the job's own session is rolled back on failure
                data_export.mark_failed(db, export_id, "The export could not be made. Try again, or ask support.")
                db.commit()
        else:
            ctx.db.rollback()
            with SessionLocal() as db:  # back to queued for the next try
                row = db.get(data_export.DataExport, export_id)
                if row is not None and row.status == "running":
                    row.status = "queued"
                    db.commit()
        raise


def _cancelled(job_id: int) -> bool:
    """Stopped means cancelled, timed out or lease lost; only a cancel ends the export for good."""
    from ...model_parts.jobs import Job

    with SessionLocal() as db:
        return db.scalar(select(Job.status).where(Job.id == job_id)) in ("cancelled", None)


@handler("data.retention", timeout=3600)
def retention(ctx: JobContext) -> dict:
    return data_erasure.retention_purge(ctx.db, check=ctx.check)


@handler("data.firm_closures", timeout=3600, max_attempts=3)
def firm_closures(ctx: JobContext) -> dict:
    """Each firm in its own transaction, so one that fails does not hold back the rest."""
    done, failed = [], []
    for firm_id in data_erasure.due_closures(ctx.db):
        ctx.check()
        try:
            result = data_erasure.hard_delete_firm(ctx.db, firm_id)
            ctx.db.commit()
            done.append(result)
        except Exception as exc:
            ctx.db.rollback()
            if isinstance(exc, data_erasure.DeleteBlocked):
                log.warning("hard delete of firm %s waits: %s", firm_id, exc)
            else:
                log.exception("hard delete of firm %s failed", firm_id)
            failed.append(firm_id)
    if failed:
        raise RuntimeError(f"Could not delete firm(s) {failed}; will try again")
    return {"deleted": [d["firm_id"] for d in done if "skipped" not in d]}


@handler("data.requests_due", timeout=600)
def requests_due(ctx: JobContext) -> dict:
    firm_id = ctx.firm_id or ctx.payload.get("firm_id")
    if not firm_id:
        return {"skipped": "no firm"}
    return data_requests.due_reminders(ctx.db, int(firm_id))
