"""Fund research: NAV history downloads asked for by pages, category figures, TER and AUM loads."""

from __future__ import annotations

from sqlalchemy import select

from ...model_parts.jobs import Job
from ...services import factsheet
from ..registry import Fatal, JobContext, handler


@handler(factsheet.HISTORY_KIND, timeout=1800, max_attempts=3)
def nav_history(ctx: JobContext) -> dict:
    """Downloads the NAV history of pending requests, RESEARCH_HISTORY_BATCH at most, throttled
    by AMFI_MFAPI_THROTTLE_SECONDS. Page views queue it under the key research-history. When
    requests are still pending at the end, a follow-up job is queued under the other key
    (research-history-next): the running job holds its own key, so queueing under that one
    would only hand back this job. Two jobs never fetch the same scheme (rows are locked
    while they download). Safe to repeat."""
    own = ctx.db.scalar(select(Job.dedupe_key).where(Job.id == ctx.job_id))
    follow_up = factsheet.HISTORY_NEXT if own == factsheet.HISTORY_DEDUPE else factsheet.HISTORY_DEDUPE
    return factsheet.drain_history(ctx.db, check=ctx.check, follow_up_key=follow_up)


@handler("research.stats", timeout=1800, max_attempts=3)
def category_stats(ctx: JobContext) -> dict:
    """Category averages, monthly averages and quartile ranks for every peer group (nightly,
    after the NAV refresh). Pages also work them out when they are stale, so this only warms them."""
    return factsheet.refresh_all_groups(ctx.db, check=ctx.check)


@handler("research.facts_load", timeout=900, max_attempts=3)
def facts_load(ctx: JobContext) -> dict:
    """TER and AUM from the source RESEARCH_FACTS_SOURCE names: off (nothing), sample (marked
    sample figures for a demo) or amfi (live download, unverified)."""
    source = (ctx.payload.get("source") or factsheet.research_settings.facts_source or "off").lower()
    if source == "off":
        return {"source": "off", "note": "RESEARCH_FACTS_SOURCE is off; TER and AUM come from uploaded files"}
    ctx.check()
    if source == "sample":
        return factsheet.load_sample(ctx.db)
    if source == "amfi":
        return factsheet.load_from_amfi(ctx.db)
    raise Fatal(f"Unknown RESEARCH_FACTS_SOURCE {source!r}: use off, sample or amfi")
