"""Outgoing mail jobs.

- mail.send      {"ids": [outbox ids]}: sends the queued emails among them, throttled per
                 provider. Emails that hit a passing failure stay queued and the job fails,
                 so the queue tries again after its back-off; sent ones are never sent twice.
- mail.campaign  {"campaign_id": n}: writes the campaign's messages and queues their email
                 in mail.send batches.
"""

from __future__ import annotations

from ...model_parts.jobs import Job
from ...models import User
from ...services import access, engage, mailer
from ..registry import Fatal, JobContext, handler


@handler("mail.send", timeout=1800, max_attempts=6)
def send(ctx: JobContext) -> dict:
    ids = [int(i) for i in ctx.payload.get("ids") or []]
    if not ids:
        raise Fatal("No emails named in the job")
    counts = mailer.deliver(ctx.db, ids, check=ctx.check)
    if counts["retry"]:
        raise RuntimeError(f"{counts['retry']} of {len(ids)} emails could not be sent yet and will be tried again")
    return {**counts, "simulated": mailer.simulated()}


@handler("mail.campaign", timeout=3600, max_attempts=5)
def campaign(ctx: JobContext) -> dict:
    if ctx.firm_id is None or not ctx.payload.get("campaign_id"):
        raise Fatal("A campaign job needs a firm and a campaign")
    # The audience is worked out here, outside the request: limit it to the clients the person who
    # started the campaign may see (nothing changes for a partner or whole-firm staff).
    job = ctx.db.get(Job, ctx.job_id)
    creator = ctx.db.get(User, job.created_by) if job and job.created_by else None
    if creator is not None and creator.firm_id == ctx.firm_id:
        access.scope_session(ctx.db, creator)
    return engage.fan_out_campaign(ctx.db, ctx.firm_id, int(ctx.payload["campaign_id"]), check=ctx.check)
