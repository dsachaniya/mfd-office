"""Audit log retention (scheduled daily as "purge-audit").

Deletes events older than AUDIT_RETENTION_DAYS (three years by default, never
less than one). The table's trigger refuses every other delete, so this is the
only way rows leave it: the transaction says `SET LOCAL audit.purge = 'on'`,
and the trigger still refuses any row younger than a year.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import text

from ...audit import audit_settings
from ...model_parts.audit import MIN_RETENTION_DAYS
from ..registry import JobContext, handler

BATCH = 5000


def purge(db, days: int | None = None, batch: int = BATCH, check=lambda: None) -> int:
    """Delete events older than `days` (at least a year), a batch per transaction."""
    keep = max(int(days if days is not None else audit_settings.keep_days), MIN_RETENTION_DAYS)
    cutoff = datetime.now(UTC) - timedelta(days=keep)
    deleted = 0
    while True:
        check()
        db.execute(text("SET LOCAL audit.purge = 'on'"))
        n = db.execute(
            text("DELETE FROM audit_events WHERE id IN (SELECT id FROM audit_events WHERE at < :cutoff ORDER BY id LIMIT :n)"),
            {"cutoff": cutoff, "n": batch},
        ).rowcount
        db.commit()  # also ends SET LOCAL
        deleted += n
        if n < batch:
            return deleted


@handler("audit.purge", timeout=1800)
def purge_audit(ctx: JobContext) -> dict:
    """Safe to repeat: a second run finds nothing old enough left."""
    days = ctx.payload.get("days")
    keep = max(int(days if days is not None else audit_settings.keep_days), MIN_RETENTION_DAYS)
    return {"deleted": purge(ctx.db, keep, check=ctx.check), "kept_days": keep}
