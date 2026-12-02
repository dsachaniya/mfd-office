"""What the WhatsApp and SMS channels share: mobile numbers, the send record, the live send queue
and delivery statuses.

A message on either channel is written by `services.engage.queue_message` and handed to the channel's
`dispatch`. With a mock provider it is recorded as "simulated" on the spot. With a live provider it is
left "queued" and a `whatsapp.send` / `sms.send` job hands the firm's queued messages to the provider,
so nothing is sent inside a request. `text_sends` keeps the provider's message id, which the
delivery-status webhook uses to move `Message.status` on.

How the send job and the writers of messages stay out of each other's way (`enqueue_send`,
`run_send_job`):
- A firm has at most one waiting send job: it is deduplicated on `<kind>:<firm id>`. The job gives that
  key up as soon as it starts, so a message written while it runs queues a fresh job instead of being
  attached to one that may already have looked for messages.
- The writer locks the waiting job until its own transaction commits. The worker skips locked jobs, so
  the job cannot start, look, and miss messages that are not yet visible.
- A campaign is only marked sent once its fan-out job (`mail.campaign`) has ended. While the fan-out is
  still writing recipients (it commits every 500), the send job sends what is there but leaves the
  campaign "sending"; the fan-out marks it sent at its end, or a short follow-up job does.
- The `text-sweep-*` schedules (every five minutes) pick up anything left over, such as the messages
  of a job that gave up.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from ..model_parts.jobs import OPEN_STATUSES, Job
from ..model_parts.whatsapp import TextSend

if TYPE_CHECKING:
    from ..jobs.registry import JobContext
    from ..models import Message

MESSAGE_KINDS = ("campaign", "greeting", "reminder", "report")
MARKETING_KINDS = ("campaign", "greeting")
# how far a message has got; a status only ever moves forward
RANK = {"queued": 0, "sent": 1, "delivered": 2, "opened": 3}
# provider words → Message.status (None: noted on the send record only)
PROVIDER_STATUS = {
    "sent": "sent", "delivered": "delivered", "read": "opened", "failed": "failed", "undelivered": "failed",
    "enqueued": None, "accepted": None, "queued": None, "deleted": None,
}


class LiveNotConnected(RuntimeError):
    """The provider's live adapter is a stub: nothing was sent."""


def normalise_mobile(raw: str | None, country: str = "91") -> str | None:
    """A mobile number the way WhatsApp and SMS gateways want it: country code and number, digits only.
    A ten-digit Indian mobile (starting 6 to 9) gets the country code; anything that cannot be a mobile
    number is None."""
    if not raw:
        return None
    s = raw.strip()
    plus = s.startswith("+") or s.startswith("00")
    digits = re.sub(r"\D", "", s)
    if s.startswith("00"):
        digits = digits[2:]
    if not plus:
        if len(digits) == 11 and digits.startswith("0"):
            digits = digits[1:]
        if len(digits) == 10:
            if country == "91" and digits[0] not in "6789":
                return None
            return country + digits
    if country == "91" and digits.startswith("91") and len(digits) != 12:
        return None
    if digits.startswith("91") and len(digits) == 12 and digits[2] not in "6789":
        return None
    return digits if 8 <= len(digits) <= 15 else None


def masked(number: str | None) -> str | None:
    """+91 ••••• 43210, for screens and logs."""
    if not number:
        return None
    return f"+{number[:-10] or ''} ••••• {number[-5:]}" if len(number) > 10 else f"••••• {number[-5:]}"


def send_record(db: Session, message: Message) -> TextSend | None:
    return db.scalar(select(TextSend).where(TextSend.message_id == message.id))


def record_send(db: Session, message: Message, *, channel: str, provider: str, status: str,
                template_name: str | None = None, provider_message_id: str | None = None,
                note: str | None = None, error: str | None = None) -> TextSend:
    """Write (or update) the send record of a message. The message must have been flushed (it has an id)."""
    row = send_record(db, message)
    if row is None:
        row = TextSend(firm_id=message.firm_id, message_id=message.id, channel=channel, provider=provider, status=status)
        db.add(row)
    row.provider, row.status = provider, status
    row.template_name = template_name[:160] if template_name else None
    row.provider_message_id = provider_message_id
    row.note = note[:300] if note else None
    row.error = error[:300] if error else None
    return row


SEND_DELAY = timedelta(seconds=5)
FINISH_DELAY = timedelta(seconds=60)
FINISH_ROUNDS = 10  # follow-up jobs that wait for a campaign's fan-out to end, at most


def send_key(job_kind: str, firm_id: int) -> str:
    return f"{job_kind}:{firm_id}"


def enqueue_send(db: Session, job_kind: str, firm_id: int) -> None:
    """Make sure a send job will look at the firm's queued messages after this transaction commits.

    The waiting job (deduplicated per firm) is locked until the caller commits, so the worker cannot
    start it before this transaction's messages are visible. A job that is already running (or waiting
    for a retry) may have looked already, so another one is added. Done once per transaction."""
    from ..jobs import enqueue

    tx = db.get_transaction()
    held = db.info.get("text_send_jobs")
    if held is None or held[0] is not tx:
        held = (tx, set())
        db.info["text_send_jobs"] = held
    if (job_kind, firm_id) in held[1]:
        return
    job = enqueue(db, job_kind, {}, firm_id=firm_id, dedupe_key=send_key(job_kind, firm_id),
                  run_after=datetime.now(UTC) + SEND_DELAY)
    waiting = db.scalar(select(Job.id).where(Job.id == job.id, Job.status == "queued").with_for_update())
    if waiting is None:
        enqueue(db, job_kind, {}, firm_id=firm_id, run_after=datetime.now(UTC) + SEND_DELAY)
    held[1].add((job_kind, firm_id))


def queue_live(db: Session, message: Message, job_kind: str) -> None:
    """Leave the message queued for the firm's send job (see `enqueue_send`). Safe inside a campaign's
    fan-out: the job does not mark the campaign sent while the fan-out is still writing recipients."""
    message.status, message.error = "queued", None
    enqueue_send(db, job_kind, message.firm_id)


def fail(message: Message, why: str, send: TextSend | None = None) -> None:
    message.status, message.error = "failed", why[:300]
    if send is not None:
        send.status, send.error = "failed", why[:300]


SendOne = Callable[[Session, "Message", TextSend], None]


def fanning_out(db: Session, campaign_ids: set[int]) -> set[int]:
    """The campaigns whose fan-out job (`mail.campaign`) has not ended: recipients may still be written."""
    if not campaign_ids:
        return set()
    keys = {f"mail.campaign:{c}": c for c in campaign_ids}
    return {keys[k] for k in db.scalars(select(Job.dedupe_key).where(Job.dedupe_key.in_(keys), Job.status.in_(OPEN_STATUSES)))}


def send_queued(db: Session, channel: str, send_one: SendOne, firm_id: int | None = None,
                check: Callable[[], None] | None = None, batch: int = 100, finish: list[int] | None = None) -> dict:
    """Hand every queued message of the channel (of one firm, or of all) to `send_one`, which must move
    each off "queued" (sent, failed or suppressed) or raise to have the job tried again. Commits after
    each batch, then marks campaigns sent once nothing of theirs is waiting, except those still fanning
    out: they are returned under "waiting_campaigns" (also campaigns passed in `finish`)."""
    from ..models import Message
    from ..services import mailer

    counts: dict = {"sent": 0, "failed": 0, "suppressed": 0}
    campaigns: set[int] = set(finish or [])
    seen: set[int] = set()
    while True:
        q = (select(Message).join(TextSend, TextSend.message_id == Message.id)
             .where(Message.channel == channel, Message.status == "queued", TextSend.status == "queued"))
        if firm_id is not None:
            q = q.where(Message.firm_id == firm_id)
        if seen:
            q = q.where(Message.id.not_in(seen))
        rows = list(db.scalars(q.order_by(Message.id).limit(batch).with_for_update(skip_locked=True, of=Message)))
        if not rows:
            break
        for m in rows:
            if check:
                check()
            seen.add(m.id)
            send_one(db, m, send_record(db, m))
            if m.status == "queued":
                raise RuntimeError(f"Message {m.id} was left waiting by the {channel} sender")
            counts[m.status if m.status in counts else "failed"] += 1
            if m.campaign_id:
                campaigns.add(m.campaign_id)
        db.commit()
    waiting = fanning_out(db, campaigns)
    if campaigns - waiting:
        mailer.finish_campaigns(db, campaigns - waiting)
        db.commit()
    counts["waiting_campaigns"] = sorted(waiting)
    return counts


def run_send_job(ctx: JobContext, channel: str, send_one: SendOne) -> dict:
    """The body of the `whatsapp.send` / `sms.send` jobs. Gives up the firm's dedupe key first (so a
    message written from now on queues a new job), sends, and comes back later for campaigns whose
    fan-out had not ended."""
    db = ctx.db
    if ctx.firm_id is not None:
        db.execute(update(Job).where(Job.id == ctx.job_id, Job.dedupe_key == send_key(ctx.kind, ctx.firm_id))
                   .values(dedupe_key=None))
        db.commit()
    payload = ctx.payload or {}
    finish = [int(c) for c in payload.get("finish") or []]
    out = send_queued(db, channel, send_one, firm_id=ctx.firm_id, check=ctx.check, finish=finish)
    rounds = int(payload.get("round") or 0)
    if out["waiting_campaigns"] and rounds < FINISH_ROUNDS:
        from ..jobs import enqueue

        enqueue(db, ctx.kind, {"finish": out["waiting_campaigns"], "round": rounds + 1}, firm_id=ctx.firm_id,
                run_after=datetime.now(UTC) + FINISH_DELAY)
        db.commit()
    return out


def apply_status(db: Session, provider: str, provider_message_id: str, status: str, error: str | None = None) -> str:
    """One delivery status from a provider: "applied", "duplicate" (already that far), "ignored"
    (a word that changes nothing, or a simulated message) or "unmatched" (no message has that id)."""
    from ..models import Message
    from ..services import mailer

    send = db.scalar(select(TextSend).where(TextSend.provider == provider, TextSend.provider_message_id == provider_message_id)
                     .with_for_update())
    if send is None:
        return "unmatched"
    msg = db.get(Message, send.message_id, with_for_update=True, populate_existing=True)
    word = (status or "").strip().lower()
    target = PROVIDER_STATUS.get(word)
    if msg is None or target is None or msg.status in ("simulated", "suppressed"):
        return "ignored"
    if target == "failed":
        if RANK.get(msg.status, -1) >= RANK["delivered"] or msg.status == "failed":
            return "duplicate"
        msg.status, msg.error = "failed", (error or "The provider could not deliver it")[:300]
        send.status, send.error = word, msg.error
    else:
        if msg.status == "failed" or RANK.get(target, 0) <= RANK.get(msg.status, 0):
            return "duplicate"
        msg.status, msg.error = target, None
        msg.sent_at = msg.sent_at or datetime.now(UTC)
        send.status = word
    if msg.campaign_id:
        mailer.finish_campaigns(db, [msg.campaign_id])
    return "applied"
