"""Sending email: queue, suppress, throttle, retry, record, and follow the provider's events.

    from app.services.mailer import send_email
    send_email(db, firm_id, "a@example.com", "Your statement", html, text, "transactional")
    db.commit()   # the outbox row and its `mail.send` job join your transaction

Nothing is sent inside a request: `send_email` writes a `mail_outbox` row and enqueues a
`mail.send` job, whose handler calls `deliver`. Each email is committed as soon as the
provider has it, so a retried job never sends it twice.

- From is the platform's sending domain with the firm's name ("Sharma Investments
  <no-reply@MAIL_FROM_DOMAIN>"); Reply-To is the firm's contact email.
- Categories: "transactional" (statements, reminders, account mail) and "marketing"
  (campaigns, greetings). Marketing mail carries List-Unsubscribe and
  List-Unsubscribe-Post (RFC 8058 one-click) and an unsubscribe link in its footer.
- The firm's suppression list: a hard bounce or a complaint stops all mail to the address,
  an unsubscribe stops marketing mail only.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import re
import time
from collections.abc import Callable, Iterable
from datetime import UTC, datetime

from sqlalchemy import or_, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session, object_session

from ..config import settings
from ..db import engine
from ..integrations.mail import (
    Attachment,
    MailAdapter,
    OutgoingEmail,
    ProviderEvent,
    SendResult,
    get_mailer,
    is_simulated,
    mail_settings,
    provider_rate,
)
from ..model_parts.mail import MAIL_CATEGORIES, MailEvent, MailOutbox, MailSuppression
from ..models import Campaign, Firm, Message
from .email_templates import UNSUBSCRIBE_MARK

log = logging.getLogger("app.mail")

EMAIL = re.compile(r"^[^@\s<>\"',;]+@[^@\s<>\"',;]+\.[^@\s<>\"',;]+$")
MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024
# how far each status has come; a webhook only ever moves a row forward
RANK = {"failed": -1, "suppressed": -1, "queued": 0, "simulated": 1, "sent": 1, "delivered": 2, "opened": 3,
        "bounced": 4, "complained": 5}
# statuses only a connected provider can report: on a message with no outbox row they are sample data
PROVIDER_STATUSES = ("delivered", "opened", "bounced", "complained")


class MailInputError(ValueError):
    """The email cannot be queued as asked (bad address, unknown category, attachment too big)."""


def now() -> datetime:
    return datetime.now(UTC)


def normal_address(address: str | None) -> str:
    return (address or "").strip().lower()


def valid_address(address: str | None) -> bool:
    return bool(address) and len(address) <= 200 and bool(EMAIL.match(address.strip()))


def from_address(firm: Firm | None) -> str:
    """'Firm Name <no-reply@sending-domain>' – always the platform's domain, so SPF and DKIM pass."""
    from email.utils import formataddr

    s = mail_settings()
    name = (firm.name if firm else None) or s.platform_name
    return formataddr((name.replace("\n", " ")[:120], f"{s.from_local}@{s.from_domain}"))


def reply_to_for(firm: Firm | None) -> str | None:
    address = (firm.contact_email or "").strip() if firm else ""
    return address if valid_address(address) else None


def category_for(kind: str) -> str:
    """Campaigns and greetings are marketing; reminders, reports and the rest are transactional."""
    return "marketing" if kind in ("campaign", "greeting") else "transactional"


# ---------------------------------------------------------------- suppression list

def suppression_for(db: Session, firm_id: int | None, address: str, category: str) -> MailSuppression | None:
    """The entry that stops this email, if any."""
    if firm_id is None:
        return None
    scopes = ("all", "marketing") if category == "marketing" else ("all",)
    return db.scalars(
        select(MailSuppression).where(
            MailSuppression.firm_id == firm_id, MailSuppression.address == normal_address(address),
            MailSuppression.scope.in_(scopes),
        ).order_by(MailSuppression.scope, MailSuppression.id).limit(1)
    ).first()


def suppress(db: Session, firm_id: int, address: str, reason: str, outbox_id: int | None = None,
             detail: str | None = None) -> None:
    """Add the address to the firm's list (once per reason). The caller commits."""
    scope = "marketing" if reason == "unsubscribe" else "all"
    db.execute(
        pg_insert(MailSuppression).values(
            firm_id=firm_id, address=normal_address(address), reason=reason, scope=scope, outbox_id=outbox_id,
            detail=(detail or None) and detail[:300],
        ).on_conflict_do_nothing(constraint="uq_mail_suppressions_firm_address_reason")
    )


def unsuppress(db: Session, firm_id: int, address: str, reason: str) -> int:
    rows = db.scalars(select(MailSuppression).where(
        MailSuppression.firm_id == firm_id, MailSuppression.address == normal_address(address),
        MailSuppression.reason == reason,
    )).all()
    for row in rows:
        db.delete(row)
    return len(rows)


def suppression_reason_text(row: MailSuppression) -> str:
    return {
        "bounce": "This address bounced earlier, so mail to it is stopped",
        "complaint": "This person marked an earlier email as spam, so mail to them is stopped",
        "unsubscribe": "This person unsubscribed from marketing email",
        "manual": "This address is on the firm's do-not-mail list",
    }.get(row.reason, "This address is on the suppression list")


# ---------------------------------------------------------------- queueing

def _attachments(items: Iterable[dict] | None) -> list[dict] | None:
    if not items:
        return None
    out, total = [], 0
    for a in items:
        name = str(a.get("filename") or "attachment")[:150]
        ctype = str(a.get("content_type") or "application/octet-stream")[:100]
        if a.get("stored_file_id"):
            out.append({"filename": name, "content_type": ctype, "stored_file_id": int(a["stored_file_id"])})
            continue
        content = a.get("content")
        if not isinstance(content, (bytes, bytearray)):
            raise MailInputError("An attachment needs bytes in `content` or a `stored_file_id`")
        total += len(content)
        out.append({"filename": name, "content_type": ctype, "content_b64": base64.b64encode(content).decode()})
    if total > MAX_ATTACHMENT_BYTES:
        raise MailInputError("Attachments come to more than 10 MB")
    return out


def send_email(
    db: Session, firm_id: int | None, to: str, subject: str, html: str | None, text: str | None, category: str,
    reply_to: str | None = None, attachments: list[dict] | None = None, *, message_id: int | None = None,
    enqueue_job: bool = True,
) -> MailOutbox:
    """Queue one email and return its outbox row (status "queued", or "suppressed" when the firm's
    list stops it). Joins the caller's transaction: commit to send.

    `attachments`: [{"filename", "content_type", "content": bytes}] or [{"filename", "content_type",
    "stored_file_id"}]. With enqueue_job=False the caller queues the ids itself (`enqueue_batches`)."""
    if category not in MAIL_CATEGORIES:
        raise MailInputError(f"Category must be one of: {', '.join(MAIL_CATEGORIES)}")
    to = (to or "").strip()
    if not valid_address(to):
        raise MailInputError(f"{to or 'An empty address'} is not an email address")
    firm = db.get(Firm, firm_id) if firm_id is not None else None
    if firm_id is not None and firm is None:
        raise MailInputError("The firm no longer exists")
    row = MailOutbox(
        firm_id=firm_id, message_id=message_id, category=category, to_address=to, from_address=from_address(firm),
        reply_to=(reply_to or reply_to_for(firm)), subject=(subject or "").replace("\n", " ")[:300], html=html,
        text=text, attachments=_attachments(attachments), status="queued",
    )
    stop = suppression_for(db, firm_id, to, category)
    if stop:
        row.status, row.error = "suppressed", suppression_reason_text(stop)
    db.add(row)
    db.flush()
    if row.status == "queued" and enqueue_job:
        from ..jobs import enqueue

        enqueue(db, "mail.send", {"ids": [row.id]}, firm_id=firm_id)
    return row


def enqueue_batches(db: Session, firm_id: int | None, ids: list[int], size: int | None = None) -> list[int]:
    """One `mail.send` job per `size` outbox ids. Returns the job ids; the caller commits."""
    from ..jobs import enqueue

    size = size or mail_settings().batch_size
    jobs = []
    for i in range(0, len(ids), size):
        chunk = ids[i:i + size]
        jobs.append(enqueue(db, "mail.send", {"ids": chunk}, firm_id=firm_id, dedupe_key=f"mail.send:{chunk[0]}").id)
    return jobs


# ---------------------------------------------------------------- unsubscribe links

def _unsubscribe_key() -> bytes:
    secret = mail_settings().unsubscribe_secret
    if secret:
        return secret.encode()
    return hmac.new(settings.jwt_secret.encode(), b"mail-unsubscribe", hashlib.sha256).digest()


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def unsubscribe_token(outbox_id: int) -> str:
    sig = hmac.new(_unsubscribe_key(), f"unsub:{outbox_id}".encode(), hashlib.sha256).digest()[:18]
    return f"{_b64(str(outbox_id).encode())}.{_b64(sig)}"


def read_unsubscribe_token(token: str) -> int | None:
    try:
        head, _, sig = (token or "").partition(".")
        outbox_id = int(base64.urlsafe_b64decode(head + "=" * (-len(head) % 4)).decode())
    except (ValueError, UnicodeDecodeError):
        return None
    return outbox_id if hmac.compare_digest(unsubscribe_token(outbox_id), token) else None


def _public_url() -> str:
    return (mail_settings().public_url or settings.web_origin).rstrip("/")


def unsubscribe_page_url(outbox_id: int) -> str:
    """The page a person opens from the footer link."""
    return f"{_public_url()}/unsubscribe/{unsubscribe_token(outbox_id)}"


def one_click_url(outbox_id: int) -> str:
    """The RFC 8058 endpoint mail apps POST "List-Unsubscribe=One-Click" to."""
    return f"{_public_url()}/api/mail/unsubscribe/{unsubscribe_token(outbox_id)}"


# ---------------------------------------------------------------- throttle

def reserve_slot(provider: str, rate: float) -> float:
    """Seconds to wait before this send, shared by every worker through one row per provider."""
    if rate <= 0:
        return 0.0
    gap = 1.0 / rate
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO mail_throttle (provider, next_at) VALUES (:p, clock_timestamp()) "
                          "ON CONFLICT (provider) DO NOTHING"), {"p": provider})
        wait = conn.execute(
            text("UPDATE mail_throttle SET next_at = greatest(next_at, clock_timestamp()) + make_interval(secs => :gap) "
                 "WHERE provider = :p "
                 "RETURNING extract(epoch FROM next_at - make_interval(secs => :gap) - clock_timestamp())"),
            {"p": provider, "gap": gap},
        ).scalar()
    return max(0.0, float(wait or 0))


def _sleep(seconds: float, check: Callable[[], None] | None) -> None:
    end = time.monotonic() + seconds
    while (left := end - time.monotonic()) > 0:
        if check:
            check()
        time.sleep(min(left, 0.5))


# ---------------------------------------------------------------- delivering

def _load_attachments(row: MailOutbox) -> list[Attachment]:
    out = []
    for a in row.attachments or []:
        if a.get("stored_file_id"):
            from ..integrations.filestore import read_bytes
            from ..model_parts.files import StoredFile

            db = object_session(row)
            stored = db.get(StoredFile, a["stored_file_id"]) if db is not None else None
            if stored is None or stored.firm_id != row.firm_id or stored.deleted_at is not None:
                raise MailInputError(f"The attachment {a.get('filename')} is no longer stored")
            content = read_bytes(stored)
        else:
            content = base64.b64decode(a.get("content_b64") or "")
        out.append(Attachment(a.get("filename") or "attachment", content, a.get("content_type") or "application/octet-stream"))
    return out


def outgoing(row: MailOutbox) -> OutgoingEmail:
    """The outbox row as the adapter takes it, with this recipient's unsubscribe link filled in."""
    headers: dict[str, str] = {}
    html, body = row.html, row.text
    if row.category == "marketing":
        page = unsubscribe_page_url(row.id)
        headers["List-Unsubscribe"] = f"<{one_click_url(row.id)}>"
        headers["List-Unsubscribe-Post"] = "List-Unsubscribe=One-Click"
        if html is not None:
            html = html.replace(UNSUBSCRIBE_MARK, page) if UNSUBSCRIBE_MARK in html else (
                html + f'<p style="font-size:12px;color:#6b7280;"><a href="{page}">Unsubscribe</a></p>')
        if body is not None:
            body = body.replace(UNSUBSCRIBE_MARK, page) if UNSUBSCRIBE_MARK in body else f"{body}\n\nUnsubscribe: {page}\n"
    else:
        html = html.replace(UNSUBSCRIBE_MARK, "") if html else html
        body = body.replace(UNSUBSCRIBE_MARK, "") if body else body
    return OutgoingEmail(
        to=row.to_address, from_=row.from_address, subject=row.subject, html=html, text=body, reply_to=row.reply_to,
        headers=headers, attachments=_load_attachments(row), category=row.category, idempotency_key=f"outbox-{row.id}",
    )


def sync_message(db: Session, row: MailOutbox) -> None:
    """Keep the client message (the delivery report's row) in step with its email."""
    if row.message_id is None:
        return
    msg = db.get(Message, row.message_id)
    if msg is None:
        return
    msg.status = row.status
    msg.error = (row.error or None) and row.error[:300]
    if row.sent_at and not msg.sent_at:
        msg.sent_at = row.sent_at


def finish_campaigns(db: Session, campaign_ids: Iterable[int]) -> None:
    """A campaign is sent once none of its messages is still queued. Safe to call from `deliver`:
    the fan-out queues a campaign's `mail.send` batches only after every recipient is written."""
    for cid in set(campaign_ids):
        c = db.get(Campaign, cid)
        if c is None or c.status != "sending":
            continue
        waiting = db.scalar(select(Message.id).where(Message.campaign_id == cid, Message.status == "queued").limit(1))
        if waiting is None:
            c.status = "sent"


def deliver(db: Session, ids: list[int], check: Callable[[], None] | None = None,
            mailer: MailAdapter | None = None) -> dict:
    """Send the queued outbox rows among `ids`, one at a time, committing after each.
    Rows already sent (a retried job) are skipped. Returns counts; "retry" is how many hit a
    passing failure and are still queued for the job's next try."""
    counts = {"sent": 0, "simulated": 0, "failed": 0, "suppressed": 0, "skipped": 0, "retry": 0}
    adapter = mailer or get_mailer()
    rate = provider_rate(adapter.name)
    max_attempts = mail_settings().max_attempts
    campaigns: set[int] = set()
    for outbox_id in ids:
        if check:
            check()
        row = db.get(MailOutbox, outbox_id, with_for_update={"skip_locked": True}, populate_existing=True)
        if row is None or row.status != "queued":
            counts["skipped"] += 1
            db.commit()
            continue
        if row.message_id:
            cid = db.scalar(select(Message.campaign_id).where(Message.id == row.message_id))
            if cid:
                campaigns.add(cid)
        stop = suppression_for(db, row.firm_id, row.to_address, row.category)
        if stop:  # unsubscribed or bounced since it was queued
            row.status, row.error = "suppressed", suppression_reason_text(stop)
            counts["suppressed"] += 1
            sync_message(db, row)
            db.commit()
            continue
        try:
            email = outgoing(row)
        except Exception as exc:  # e.g. an attachment that is gone
            row.status, row.error, row.attempts = "failed", str(exc)[:500], row.attempts + 1
            counts["failed"] += 1
            sync_message(db, row)
            db.commit()
            continue
        wait = reserve_slot(adapter.name, rate)
        if wait:
            _sleep(wait, check)
        try:
            result = adapter.send(email)
        except Exception as exc:  # an adapter bug must not stop the batch; try again later
            log.exception("mail: adapter %s raised on outbox %d", adapter.name, row.id)
            result = SendResult("failed", error=str(exc)[:300], transient=True)
        row.attempts += 1
        row.provider = adapter.name
        if result.status in ("sent", "simulated"):
            row.status, row.error, row.sent_at = result.status, None, now()
            row.provider_message_id = result.provider_id
            counts[result.status] += 1
        elif result.transient and row.attempts < max_attempts:
            row.error = f"Will try again: {result.error}"[:500]
            counts["retry"] += 1
        else:
            row.status, row.error = "failed", (result.error or "The provider refused it")[:500]
            counts["failed"] += 1
        sync_message(db, row)
        db.commit()
    if campaigns:
        finish_campaigns(db, campaigns)
        db.commit()
    return counts


# ---------------------------------------------------------------- provider events

def apply_event(db: Session, provider: str, ev: ProviderEvent) -> str:
    """Record one provider event and move its email (and client message) forward.
    Returns "applied", "duplicate", "unmatched" or "ignored" (names no email at all). The caller commits.

    An event is recorded only once it matches an email of ours. An unmatched one (it may have
    arrived before the send was committed) is not recorded, so the provider's next try of it
    can still apply; the webhook answers it with a retry status."""
    if not ev.provider_message_id:
        return "ignored"  # nothing to match, now or later
    row = db.scalars(
        select(MailOutbox).where(
            MailOutbox.provider == provider,
            or_(MailOutbox.provider_message_id == ev.provider_message_id,
                MailOutbox.provider_message_id == f"<{ev.provider_message_id}>"),
        ).with_for_update().limit(1)
    ).first()
    if row is None:
        return "unmatched"
    new_id = db.scalar(
        pg_insert(MailEvent).values(
            provider=provider, event_id=ev.event_id[:250], type=ev.type[:20], outbox_id=row.id,
            provider_message_id=(ev.provider_message_id or None) and ev.provider_message_id[:250],
            detail=(ev.detail or None) and str(ev.detail)[:500],
        ).on_conflict_do_nothing(constraint="uq_mail_events_provider_event").returning(MailEvent.id)
    )
    if new_id is None:
        return "duplicate"
    # the address is always the one we sent to; an event naming another address is not trusted
    if ev.recipient and normal_address(ev.recipient) != normal_address(row.to_address):
        log.warning("mail: %s event %s names another address than outbox %d went to; ignored",
                    provider, ev.event_id, row.id)
        return "ignored"
    when = now()
    address = row.to_address
    if ev.type == "unsubscribed":
        if row.firm_id is not None:
            suppress(db, row.firm_id, address, "unsubscribe", row.id, ev.detail)
        return "applied"
    if ev.type not in RANK:  # soft bounces and the like are kept as events only
        return "applied"
    stamp = {"delivered": "delivered_at", "opened": "opened_at", "bounced": "bounced_at", "complained": "complained_at"}
    if ev.type in stamp and getattr(row, stamp[ev.type]) is None:
        setattr(row, stamp[ev.type], when)
    if ev.type == "bounced" and row.firm_id is not None:
        suppress(db, row.firm_id, address, "bounce", row.id, ev.detail)
    if ev.type == "complained" and row.firm_id is not None:
        suppress(db, row.firm_id, address, "complaint", row.id, ev.detail)
    if RANK.get(ev.type, 0) > RANK.get(row.status, 0):
        row.status = ev.type
        if ev.type == "bounced":
            row.error = (f"Bounced: {ev.detail}" if ev.detail else "Bounced")[:500]
        elif ev.type == "complained":
            row.error = "Marked as spam by the recipient"
        sync_message(db, row)
    return "applied"


def simulated() -> bool:
    return is_simulated()
