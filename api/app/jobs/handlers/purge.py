"""Housekeeping for the queue itself (scheduled daily)."""

from __future__ import annotations

from .. import queue
from ..registry import JobContext, handler


@handler("jobs.purge", timeout=600)
def purge_jobs(ctx: JobContext) -> dict:
    """Delete succeeded jobs older than `payload["days"]` (30 by default)."""
    days = int(ctx.payload.get("days", 30))
    return {"deleted": queue.purge(ctx.db, days), "days": days}
