"""Inbound registrar mail: read a received mail, and poll firms' IMAP mailboxes.

- inbound.process        one received mail (payload message_id), for the job's firm
- inbound.imap_poll      one firm's IMAP mailbox
- inbound.imap_poll_all  every 15 minutes (schedule "inbound-imap"): an inbound.imap_poll job for each
                         active firm that switched IMAP polling on
"""

from __future__ import annotations

from sqlalchemy import select

from ...model_parts.inbound_mail import InboundSettings
from ...models import Firm
from ...services.inbound import imap_poll, service
from ..queue import enqueue
from ..registry import Fatal, JobContext, Stopped, handler

PROCESS_ATTEMPTS = 3
POLL_KIND = "inbound.imap_poll"
POLL_ALL_KIND = "inbound.imap_poll_all"


@handler(service.PROCESS_KIND, timeout=1800, max_attempts=PROCESS_ATTEMPTS)
def process_message(ctx: JobContext) -> dict:
    if ctx.firm_id is None:
        raise Fatal("An inbound mail belongs to a firm")
    try:
        message_id = int(ctx.payload["message_id"])
    except (KeyError, TypeError, ValueError):
        raise Fatal("The job does not say which mail to read") from None
    try:
        return service.process(ctx.db, ctx.firm_id, message_id, check=ctx.check)
    except service.InboundError as e:
        raise Fatal(str(e)) from None
    except Stopped:
        raise
    except Exception as e:
        # retried while attempts are left; after the last one the mail says it failed, never 'reading'
        ctx.db.rollback()
        if ctx.attempt >= PROCESS_ATTEMPTS:
            service.mark_failed(ctx.db, ctx.firm_id, message_id,
                                f"Could not read the mail ({type(e).__name__}). Use Read again to try once more.")
        raise


@handler(POLL_KIND, timeout=1800, max_attempts=1)
def poll_mailbox(ctx: JobContext) -> dict:
    """A failed poll is not retried: the next scheduled run tries again, and the error is shown
    (imap_last_error). One mail that cannot be read never stops the mail after it."""
    if ctx.firm_id is None:
        raise Fatal("A mailbox belongs to a firm")
    return imap_poll.poll(ctx.db, ctx.firm_id, check=ctx.check)


@handler(POLL_ALL_KIND, timeout=300, max_attempts=1)
def poll_all(ctx: JobContext) -> dict:
    firm_ids = ctx.db.scalars(
        select(InboundSettings.firm_id).join(Firm, Firm.id == InboundSettings.firm_id)
        .where(InboundSettings.imap_enabled.is_(True), Firm.is_active.is_(True)).order_by(InboundSettings.firm_id)
    ).all()
    jobs = [enqueue(ctx.db, POLL_KIND, {}, firm_id=firm_id, dedupe_key=f"inbound-imap:{firm_id}").id for firm_id in firm_ids]
    return {"firms": len(firm_ids), "jobs": jobs}
