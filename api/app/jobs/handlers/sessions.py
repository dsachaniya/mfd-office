"""Housekeeping for sign-in data (schedule it daily, e.g. 03:15 IST as "purge-auth")."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import delete

from ...model_parts.sessions import MfaChallenge
from ...services import ratelimit
from ...services import sessions as session_service
from ..registry import JobContext, handler


@handler("auth.purge", timeout=600)
def purge_auth(ctx: JobContext) -> dict:
    """Delete sessions that ended more than `payload["days"]` (30) days ago, sign-in second steps
    over a day old, and failed sign-in counters that are neither blocking nor recent."""
    days = int(ctx.payload.get("days", 30))
    sessions = session_service.purge(ctx.db, days)
    ctx.check()
    challenges = ctx.db.execute(
        delete(MfaChallenge).where(MfaChallenge.expires_at < datetime.now(UTC) - timedelta(days=1))
    ).rowcount or 0
    counters = ratelimit.purge(ctx.db)
    return {"sessions": sessions, "challenges": challenges, "counters": counters, "days": days}
