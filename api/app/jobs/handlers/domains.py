"""DNS checks for firms' own web addresses (schedule every 10 minutes as "domains-verify")."""

from __future__ import annotations

from ...model_parts.domains import FirmDomain
from ...services import domains
from ..registry import JobContext, handler


@handler("domains.verify", timeout=300)
def verify(ctx: JobContext) -> dict:
    """With payload {"domain_id": n}: check that one address. Without: every address that is due
    (unverified and under 30 days old, or verified but not pointing here yet). Safe to repeat."""
    domain_id = ctx.payload.get("domain_id")
    if domain_id is not None:
        row = ctx.db.get(FirmDomain, int(domain_id))
        rows = [row] if row is not None else []
    else:
        rows = domains.due_rows(ctx.db)
    dns = domains.resolver_for(rows)
    verified = 0
    for row in rows:
        ctx.check()
        was = row.verified_at
        domains.check(ctx.db, row, dns)
        if was is None and row.verified_at is not None:
            verified += 1
        ctx.db.flush()
    return {"checked": len(rows), "verified": verified}
