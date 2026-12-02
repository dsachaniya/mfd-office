"""The platform owner's watchdog: jobs that gave up, the NAV refresh falling behind, and email
failing or bouncing. These alerts belong to no firm (firm_id NULL) and only the owner sees them.
The figures come from the same checks as /api/health/deep; the thresholds are ALERTS_PLATFORM_*."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime

from sqlalchemy import func, select

from ....models import Scheme
from ..engine import Found, Param, Rule, RunContext

GROUP = "Platform"
PLATFORM_RULES = [
    Rule("platform_dead_jobs", "Jobs that gave up", "Background jobs used every try in the last 24 hours.", GROUP,
         auto_resolve=True, platform=True),
    Rule("platform_nav_stale", "NAV refresh behind", "The latest NAV on the platform is too many business days old.",
         GROUP, {"business_days": Param("Business days", 2, min=1, max=30, unit="business days")},
         auto_resolve=True, platform=True),
    Rule("platform_mail_failures", "Email failing", "Too much of the last day's email failed or bounced.", GROUP,
         {"rate_pct": Param("Failure rate", 10, min=1, max=100, unit="%"),
          "min_count": Param("At least this many emails", 10, min=1, max=100000, unit="emails")},
         auto_resolve=True, platform=True),
]


def check_platform(ctx: RunContext) -> Iterator[Found]:
    from ....routers import health

    now = datetime.now(UTC)
    if ctx.on("platform_dead_jobs"):
        dead = health.dead_jobs_check(ctx.db, now)
        count = dead["data"]["count"]
        if count:
            kinds = ", ".join(f"{k['kind']} ({k['count']})" for k in dead["data"]["by_kind"][:5])
            yield Found("platform_dead_jobs", "last-24h", f"{count} job{'s' if count != 1 else ''} gave up in the last 24 hours",
                        severity="critical" if count >= 10 else "warning",
                        detail=f"{kinds}. Open Jobs to see the errors and retry them.",
                        payload={"count": count, "by_kind": dead["data"]["by_kind"],
                                 "latest": [{k: j[k] for k in ("id", "kind", "firm_id")} for j in dead["data"]["latest"]]})
    if ctx.on("platform_nav_stale"):
        allowed = ctx.param("platform_nav_stale", "business_days")
        latest = ctx.db.scalar(select(func.max(Scheme.nav_date)))
        if latest is None:
            yield Found("platform_nav_stale", "latest", "No scheme has a NAV yet", severity="critical",
                        detail="Run the NAV refresh.", payload={"latest_nav_date": None})
        else:
            behind = health.business_days_behind(latest, ctx.today)
            if behind > allowed:
                yield Found("platform_nav_stale", "latest", f"Latest NAV is {behind} business days old",
                            severity="critical" if behind > allowed + 2 else "warning",
                            detail=f"The newest NAV is for {latest:%d %b %Y}. The daily NAV refresh may have stopped: "
                                   "check the nav.refresh jobs.",
                            payload={"latest_nav_date": latest.isoformat(), "business_days_behind": behind})
    if ctx.on("platform_mail_failures"):
        mail = health.mail_check(ctx.db, now)["data"]
        attempted, failed = mail["attempted"], mail["failed"]
        rate = failed / attempted if attempted else 0.0
        if attempted >= ctx.param("platform_mail_failures", "min_count") and rate * 100 > ctx.param("platform_mail_failures", "rate_pct"):
            yield Found("platform_mail_failures", "last-24h", f"{rate:.0%} of email failed or bounced in the last 24 hours",
                        severity="critical" if rate >= 0.25 else "warning",
                        detail=f"{failed} of {attempted} emails. Check the mail provider's settings and the bounce list.",
                        payload={"attempted": attempted, "failed": failed, "rate": round(rate, 4)})
