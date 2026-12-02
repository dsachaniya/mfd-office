"""NAV refresh from AMFI (scheduled at 23:30 IST, with a 07:00 catch-up)."""

from __future__ import annotations

from ...services import amfi
from ..registry import JobContext, handler


@handler("nav.refresh", timeout=900, max_attempts=4)
def refresh_navs(ctx: JobContext) -> dict:
    """Calls the existing AMFI refresh: new schemes added, every latest NAV updated,
    and today's NAV added to the history of the schemes being tracked."""
    ctx.check()  # one call into the AMFI refresh, which has no steps to stop between
    count = amfi.sync_schemes(ctx.db)
    return {"schemes": count, "catch_up": bool(ctx.payload.get("catch_up"))}
