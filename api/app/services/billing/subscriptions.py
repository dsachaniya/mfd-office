"""A firm's subscription: what it may do, how it pays, and keeping in step with Razorpay.

Access (`access(sub)`):
    no row          not billed (firms from before billing): full access, no banner
    unbilled        the same, for such a firm that has opened a checkout but not paid yet
    trial           full access until trial_ends_at, then BILLING_GRACE_DAYS of grace, then read-only
    authenticated   full access (the mandate is set up; the first charge comes at the trial's end)
    active          full access
    pending         full access with a banner: a charge failed and Razorpay is retrying it
    halted          Razorpay gave up retrying: read-only after BILLING_HALT_GRACE_DAYS (0)
    cancelled, completed, expired, paused
                    read-only once the paid period and BILLING_GRACE_DAYS are over
Read-only blocks POST, PUT, PATCH and DELETE except sign-in, billing and exports, and removing
things and switching logins off so the firm can fit a smaller plan or Free
(app/middleware/plan_state.py). Nothing is ever deleted for not paying.

Plans are priced by client count, so a firm must fit the plan it moves to (`access_with_limits`):
choosing a plan the firm is already over is refused (409, listing each resource used against
allowed). When a plan takes effect later (a scheduled downgrade or move to Free, a confirmed
checkout, a change made at Razorpay) and the firm is over it by then, `grace_until` is set on the
otherwise ungraced active/authenticated/pending subscription: BILLING_GRACE_DAYS with a banner,
then read-only until it fits again, except removing clients and switching logins off.
The episode ends when the firm fits again (`clear_spent_grace`): removing or switching off what took
it over clears grace_until in the same flush (the after_flush listener in limits.py), and so does the
firm's next write after anything else that makes it fit (an owner raising the plan's limits). A Free
firm gets no Razorpay events, so without this a past grace_until would stay, and lowering Free's
limits later would lock the firm at once with no warning. A firm with no grace running that a plan's
lowered limits leave over is never locked: it gets an over-limit grace only from its next Razorpay
event (none for Free), and meanwhile cannot add more (402).

Opening Checkout changes nothing about access. The new Razorpay subscription waits in the
`checkout_*` columns, and status, plan and grace stay as they were until Razorpay reports the
mandate set up (authenticated, activated or charged, from a webhook, the hourly reconcile or
Checkout's signed handler). Only then is it promoted to `razorpay_subscription_id`. Abandoning
Checkout leaves the firm exactly where it was. Opening it again for the same plan and cycle reuses
the waiting subscription; another plan or cycle cancels it at Razorpay first, so there is never
more than one subscription Razorpay could charge.

Razorpay is the source of truth. Its webhooks (`process_webhook`) and the hourly reconcile
(`reconcile`, which fetches each open subscription) both go through `apply_subscription`, which
ignores anything older than the newest event already applied. Every captured charge is stored in
`payments` and hands an `invoice.create` job to the GST invoice package, once per payment.
"""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import and_, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import set_committed_value

from ...integrations.razorpay import (
    CHECKOUT_JS,
    MockRazorpay,
    Razorpay,
    RazorpayError,
    billing_settings,
    get_razorpay,
    sign,
)
from ...jobs import queue
from ...model_parts.billing import (
    RAZORPAY_STATES,
    UNBILLED,
    FirmBillingProfile,
    Payment,
    Plan,
    Subscription,
    WebhookEvent,
)
from ...models import Firm, User
from . import limits
from . import plans as plan_svc

log = logging.getLogger("app.billing")

OPEN_STATES = ("trial", "created", "authenticated", "active", "pending", "halted", "paused")  # reconcile these
PAYING_STATES = ("authenticated", "active", "pending")  # a working Razorpay subscription to change
ENDED_STATES = ("cancelled", "completed", "expired")
LOCKING_STATES = ("halted", "paused", *ENDED_STATES)
MANDATE_STATES = ("authenticated", "active", "pending")  # Razorpay holds a mandate: a checkout is confirmed
FULL_STATES = ("authenticated", "active", "pending")  # no grace of their own: grace_until here is the over-limit grace
INVOICE_JOB = "invoice.create"


class BillingError(Exception):
    """Something the caller asked for that cannot be done; the message is safe to show (HTTP 400/409)."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


class BadSignature(Exception):
    pass


def now_utc() -> datetime:
    return datetime.now(UTC)


def _aware(when: datetime | None) -> datetime | None:
    if when is not None and when.tzinfo is None:
        return when.replace(tzinfo=UTC)
    return when


def _ts(value: Any) -> datetime | None:
    if value in (None, "", 0):
        return None
    try:
        return datetime.fromtimestamp(int(value), UTC)
    except (TypeError, ValueError, OverflowError):
        return None


def _date(d: datetime | None) -> str:
    return d.astimezone(UTC).strftime("%d %b %Y") if d else "soon"


# ---------------------------------------------------------------- access

def access(sub: Subscription | None, now: datetime | None = None) -> dict:
    """{"state": full | warning | read_only, "reason": …, "read_only": bool, "banner": str | None}."""
    now = now or now_utc()
    if sub is None or sub.status == UNBILLED:
        return {"state": "full", "reason": "unbilled", "read_only": False, "banner": None}
    status = sub.status
    trial_end = _aware(sub.trial_ends_at)
    grace = _aware(sub.grace_until)

    def out(state: str, reason: str, banner: str | None = None) -> dict:
        return {"state": state, "reason": reason, "read_only": state == "read_only", "banner": banner}

    if status == "active":
        if sub.cancel_at_period_end:
            return out("warning", "cancelling", f"Your plan is cancelled and ends on {_date(_aware(sub.current_end))}. "
                       "Choose a plan in Billing to keep adding and changing data after that.")
        return out("full", "active")
    if status == "authenticated":
        return out("full", "authenticated")
    if status == "pending":
        return out("warning", "pending", "Your last payment did not go through. Razorpay will try again; "
                   "check the payment method in Billing so your account stays fully usable.")
    if status in ("trial", "created"):
        if trial_end and now < trial_end:
            days = max((trial_end - now).days, 0)
            banner = (f"Your free trial ends on {_date(trial_end)}. Choose a plan in Billing to keep going."
                      if days <= 3 else None)
            return out("full", "trial", banner)
        if grace and now < grace:
            return out("warning", "trial_ended", f"Your free trial has ended. Choose a plan in Billing by "
                       f"{_date(grace)}, or the account becomes read-only. Nothing will be deleted.")
        return out("read_only", "trial_ended", "Your free trial has ended, so the account is read-only. "
                   "Your data is safe. Choose a plan in Billing to add and change data again.")
    if status in LOCKING_STATES:
        if grace and now < grace:
            return out("warning", status, f"Your subscription is {status}. Pay in Billing by {_date(grace)}, "
                       "or the account becomes read-only. Nothing will be deleted.")
        what = "payments stopped" if status in ("halted", "paused") else "subscription ended"
        return out("read_only", status, f"Your {what}, so the account is read-only. Your data is safe: "
                   "you can still see and export it. Choose a plan in Billing to add and change data again.")
    return out("full", status)


def is_billed(sub: Subscription | None) -> bool:
    return sub is not None and sub.status != UNBILLED


def subscription_of(db: Session, firm_id: int) -> Subscription | None:
    return db.scalar(select(Subscription).where(Subscription.firm_id == firm_id))


def over_limit_access(db: Session, sub: Subscription | None, now: datetime | None = None) -> dict | None:
    """The over-limit state of a firm a plan move left over its plan, or None. Usage is read live, so
    removing the extra (or upgrading) lifts it at once."""
    if (sub is None or not billing_settings.billing_enforce or sub.status not in FULL_STATES
            or sub.grace_until is None):
        return None
    plan = db.get(Plan, sub.plan_id)
    over = limits.over_limits(db, sub.firm_id, plan)
    if not over:
        return None
    now = now or now_utc()
    grace = _aware(sub.grace_until)
    what = f"You use more than your {plan.name} plan allows: {limits.over_text(over)}."
    out = {"reason": "over_limit", "over": over}
    if now < grace:
        return {**out, "state": "warning", "read_only": False,
                "banner": f"{what} Remove what you no longer need, or choose a bigger plan in Billing, by "
                          f"{_date(grace)}, or the account becomes read-only. Nothing will be deleted."}
    return {**out, "state": "read_only", "read_only": True,
            "banner": f"{what} The account is read-only until it fits: remove clients or switch off logins you "
                      "no longer need, or choose a bigger plan in Billing. Nothing is deleted."}


def access_with_limits(db: Session, sub: Subscription | None, now: datetime | None = None) -> dict:
    """`access(sub)`, or the over-limit state when the firm is over the plan a move put it on."""
    state = access(sub, now)
    if state["read_only"]:
        return state
    return over_limit_access(db, sub, now) or state


def firm_access(db: Session, firm_id: int | None) -> dict:
    if firm_id is None:
        return access(None)
    return access_with_limits(db, subscription_of(db, firm_id))


def read_only_state(db: Session, firm_id: int | None) -> dict | None:
    """The firm's access when it is read-only (any reason), else None. Off with BILLING_ENFORCE=false
    and before the billing tables exist, like app/middleware/plan_state.py."""
    if firm_id is None or not billing_settings.billing_enforce or not limits.tables_ready(db):
        return None
    state = firm_access(db, firm_id)
    return state if state["read_only"] else None


def spent_grace(sub: Subscription | None) -> bool:
    """True when `sub` carries an over-limit grace (grace_until on a FULL_STATES subscription) that may
    have ended: check with clear_spent_grace."""
    return sub is not None and sub.status in FULL_STATES and sub.grace_until is not None


def clear_spent_grace(db: Session, firm_id: int) -> bool:
    """End an over-limit episode once the firm fits its plan again: clear grace_until on its
    active/authenticated/pending subscription. Safe inside a flush (it writes through the connection,
    and only when grace_until is still the value it read, so a grace set meanwhile is kept). The caller
    commits. Returns True when it cleared one."""
    if not billing_settings.billing_enforce:
        return False
    table = Subscription.__table__
    with db.no_autoflush:
        row = db.execute(select(table.c.id, table.c.plan_id, table.c.grace_until).where(
            table.c.firm_id == firm_id, table.c.status.in_(FULL_STATES), table.c.grace_until.is_not(None))).first()
        if row is None:
            return False
        plan = db.scalar(select(Plan).where(Plan.id == row.plan_id))
        if limits.over_limits(db, firm_id, plan):
            return False
        done = db.connection().execute(table.update().where(table.c.id == row.id, table.c.grace_until == row.grace_until)
                                       .values(grace_until=None)).rowcount
    if done:
        loaded = db.identity_map.get(db.identity_key(Subscription, row.id))
        if loaded is not None:
            set_committed_value(loaded, "grace_until", None)
    return bool(done)


def _limit_grace(db: Session, sub: Subscription, now: datetime, keep: datetime | None) -> datetime | None:
    """grace_until for a subscription now on its plan with full access: None when the firm fits the plan,
    else the over-limit grace already running (`keep`) or a new one."""
    if not billing_settings.billing_enforce or not limits.over_limits(db, sub.firm_id, db.get(Plan, sub.plan_id)):
        return None
    return keep or _grace(billing_settings.billing_grace_days, now)


def _check_fits(db: Session, firm: Firm, plan: Plan) -> None:
    """Refuse a plan the firm is already over (409), listing each resource used against allowed."""
    if not billing_settings.billing_enforce:
        return
    over = limits.over_limits(db, firm.id, plan)
    if over:
        raise BillingError(f"The {plan.name} plan allows less than you use now: {limits.over_text(over)}. "
                           "Remove what you no longer need first, or choose a bigger plan.", 409)


# ---------------------------------------------------------------- JSON

def subscription_json(db: Session, sub: Subscription | None) -> dict | None:
    if sub is None:
        return None
    plan = db.get(Plan, sub.plan_id) if is_billed(sub) else None
    nxt = db.get(Plan, sub.next_plan_id) if sub.next_plan_id else None
    checkout = None
    if sub.checkout_subscription_id:
        cplan = db.get(Plan, sub.checkout_plan_id) if sub.checkout_plan_id else None
        checkout = {"plan": plan_svc.plan_json(cplan) if cplan else None, "cycle": sub.checkout_cycle,
                    "subscription_id": sub.checkout_subscription_id, "short_url": sub.checkout_short_url,
                    "start_at": sub.checkout_start_at}
    return {
        "status": sub.status, "billed": is_billed(sub), "cycle": sub.cycle,
        "plan": plan_svc.plan_json(plan) if plan else None, "checkout": checkout,
        "next_plan": plan_svc.plan_json(nxt) if nxt else None, "next_cycle": sub.next_cycle,
        "trial_ends_at": sub.trial_ends_at, "current_start": sub.current_start, "current_end": sub.current_end,
        "grace_until": sub.grace_until, "cancel_at_period_end": sub.cancel_at_period_end, "paid_count": sub.paid_count,
        "razorpay_subscription_id": sub.razorpay_subscription_id, "short_url": sub.short_url,
        "reconciled_at": sub.reconciled_at,
    }


def payment_json(p: Payment) -> dict:
    return {
        "id": p.id, "razorpay_payment_id": p.razorpay_payment_id, "amount": plan_svc.rupees(p.amount_paise),
        "currency": p.currency, "status": p.status, "method": p.method, "error": p.error,
        "period_start": p.period_start, "period_end": p.period_end, "paid_at": p.paid_at or p.created_at,
        "invoice_status": p.invoice_status,
    }


# ---------------------------------------------------------------- notices by email

NOTICES = {
    "pending": ("Your payment did not go through",
                "We could not charge your plan this time. Razorpay will try again over the next few days.\n\n"
                "Check the payment method in Settings, Billing so your account stays fully usable."),
    "halted": ("Your account is now read-only",
               "Razorpay could not charge your plan after several tries, so your account is read-only. "
               "Your data is safe and you can still see and export it.\n\n"
               "Choose a plan in Settings, Billing to add and change data again."),
    "cancelled": ("Your subscription has ended",
                  "Your subscription has ended. Your data is safe and you can still see and export it.\n\n"
                  "Choose a plan in Settings, Billing to add and change data again."),
    "restored": ("Thank you: your account is fully usable again",
                 "Your payment went through and your account is fully usable again."),
}


def notify(db: Session, firm_id: int, notice: str) -> None:
    """Queue an email to the firm's partners (sent by the billing.notify job)."""
    if notice not in NOTICES:
        return
    queue.enqueue(db, "billing.notify", {"notice": notice}, firm_id=firm_id,
                  dedupe_key=f"billing.notify:{firm_id}:{notice}:{now_utc():%Y%m%d}")


def notice_recipients(db: Session, firm_id: int) -> list[str]:
    emails = list(db.scalars(select(User.email).where(User.firm_id == firm_id, User.role == "partner", User.is_active.is_(True))))
    profile = db.get(FirmBillingProfile, firm_id)
    if profile and profile.billing_email:
        emails.append(profile.billing_email)
    if not emails:
        firm = db.get(Firm, firm_id)
        if firm and firm.contact_email:
            emails.append(firm.contact_email)
    seen: list[str] = []
    for e in emails:
        if e and e.lower() not in seen:
            seen.append(e.lower())
    return seen


# ---------------------------------------------------------------- applying Razorpay's view

def _grace(days: int, base: datetime) -> datetime:
    return base + timedelta(days=days)


def apply_subscription(db: Session, sub: Subscription, entity: dict, event_at: datetime | None = None) -> bool:
    """Bring `sub` in line with a Razorpay subscription entity. Returns False when the entity is
    older than what was already applied (an event that arrived late) and nothing changed."""
    now = now_utc()
    # Razorpay's event times are whole seconds: compare in seconds, and let same-second events through.
    # Without `event_at` (a plan change's own answer from the API) the newest-event mark is left alone.
    event_at = _aware(event_at).replace(microsecond=0) if event_at else None
    last = _aware(sub.last_event_at)
    if event_at and last and event_at < last:
        return False
    status = entity.get("status")
    if status not in RAZORPAY_STATES:
        return False
    before = access(sub, now)
    old_status = sub.status
    # an over-limit grace already running carries over (FULL_STATES have no other grace)
    running = _aware(sub.grace_until) if old_status in FULL_STATES else None

    found = plan_svc.for_razorpay(db, entity.get("plan_id"))
    if found and status not in ENDED_STATES:
        plan, cycle = found
        sub.plan_id, sub.cycle = plan.id, cycle
        if sub.next_plan_id == plan.id and (sub.next_cycle or cycle) == cycle:
            sub.next_plan_id, sub.next_cycle = None, None
    sub.status = status
    sub.current_start = _ts(entity.get("current_start")) or sub.current_start
    sub.current_end = _ts(entity.get("current_end")) or sub.current_end
    sub.paid_count = int(entity.get("paid_count") or sub.paid_count or 0)
    if entity.get("customer_id"):
        sub.razorpay_customer_id = entity["customer_id"]
    if entity.get("short_url"):
        sub.short_url = entity["short_url"]

    if status in FULL_STATES:
        sub.ended_at = None
        sub.grace_until = _limit_grace(db, sub, now, running)  # the plan Razorpay is on now must fit
    elif status == "halted":
        sub.grace_until = _grace(billing_settings.billing_halt_grace_days, now)
    elif status == "paused":
        sub.grace_until = now
    elif status in ENDED_STATES:
        sub.ended_at = _ts(entity.get("ended_at")) or now
        nxt = db.get(Plan, sub.next_plan_id) if sub.next_plan_id else None
        if nxt is not None and plan_svc.is_free(nxt):
            # the agent chose Free: it starts as the paid period ends, with no Razorpay subscription
            sub.plan_id, sub.cycle, sub.status = nxt.id, "monthly", "active"
            sub.next_plan_id = sub.next_cycle = None
            sub.razorpay_subscription_id = None
            sub.cancel_at_period_end = False
            sub.grace_until = _limit_grace(db, sub, now, running)  # over Free's limits by now: grace, then read-only
        else:
            base = max(now, _aware(sub.current_end) or now)
            sub.grace_until = _grace(billing_settings.billing_grace_days, base)
    if event_at:
        sub.last_event_at = event_at

    after = access(sub, now)
    if sub.status != old_status:
        if sub.status == "pending":
            notify(db, sub.firm_id, "pending")
        elif sub.status == "halted":
            notify(db, sub.firm_id, "halted")
        elif sub.status in ENDED_STATES:
            notify(db, sub.firm_id, "cancelled")
        elif before["state"] != "full" and after["state"] == "full" and old_status in ("pending", *LOCKING_STATES):
            notify(db, sub.firm_id, "restored")
    return True


def record_payment(db: Session, firm_id: int, sub: Subscription | None, entity: dict,
                   *, invoice: dict | None = None) -> Payment | None:
    """Store a Razorpay payment (insert or update by its id). A captured one hands an
    invoice.create job to the GST package once."""
    pay_id = entity.get("id")
    if not pay_id:
        return None
    payment = db.scalar(select(Payment).where(Payment.razorpay_payment_id == pay_id))
    if payment is None:
        payment = Payment(firm_id=firm_id, razorpay_payment_id=pay_id, amount_paise=int(entity.get("amount") or 0),
                          status=entity.get("status") or "created")
        db.add(payment)
    payment.subscription_id = sub.id if sub else payment.subscription_id
    payment.razorpay_subscription_id = (sub.razorpay_subscription_id if sub else None) or payment.razorpay_subscription_id
    payment.plan_id = sub.plan_id if sub else payment.plan_id
    payment.amount_paise = int(entity.get("amount") or payment.amount_paise or 0)
    payment.currency = entity.get("currency") or "INR"
    status = entity.get("status") or payment.status
    if payment.status == "captured" and status in ("authorized", "created", "failed"):
        status = "captured"  # a late event never undoes a capture
    if payment.status == "refunded" and status != "refunded":
        status = "refunded"  # nor a refund (the hourly reconcile sees the payment as captured)
    payment.status = status
    payment.method = entity.get("method") or payment.method
    payment.error = (entity.get("error_description") or None) if status == "failed" else None
    payment.razorpay_invoice_id = entity.get("invoice_id") or (invoice or {}).get("id") or payment.razorpay_invoice_id
    if invoice:
        payment.period_start = _ts(invoice.get("billing_start")) or payment.period_start
        payment.period_end = _ts(invoice.get("billing_end")) or payment.period_end
    elif sub is not None and status == "captured" and payment.period_start is None:
        payment.period_start, payment.period_end = sub.current_start, sub.current_end
    if status == "captured" and payment.paid_at is None:
        payment.paid_at = _ts((invoice or {}).get("paid_at")) or _ts(entity.get("created_at")) or now_utc()
    if "amount_refunded" not in entity and isinstance(payment.raw, dict) and "amount_refunded" in payment.raw:
        entity = {**entity, "amount_refunded": payment.raw["amount_refunded"]}  # keep a refund we already know of
    payment.raw = entity
    db.flush()
    if status == "captured" and payment.invoice_status == "none":
        job = queue.enqueue(db, INVOICE_JOB, {"payment_id": payment.id, "razorpay_payment_id": pay_id},
                            firm_id=firm_id, dedupe_key=f"invoice.create:{pay_id}")
        payment.invoice_status = "queued"
        payment.invoice_job_id = job.id
    return payment


# ---------------------------------------------------------------- webhooks

def _find_subscription(db: Session, entity: dict) -> tuple[Subscription | None, bool]:
    """(the firm's row, whether the id is its checkout still waiting for confirmation). Only our own
    stored ids count: notes in an event never bind it to a firm."""
    rp_id = entity.get("id") if entity.get("entity") == "subscription" else entity.get("subscription_id")
    if not rp_id:
        return None, False
    sub = db.scalar(select(Subscription).where(Subscription.razorpay_subscription_id == rp_id))
    if sub is not None:
        return sub, False
    sub = db.scalar(select(Subscription).where(Subscription.checkout_subscription_id == rp_id))
    return sub, sub is not None


def _clear_checkout(sub: Subscription) -> None:
    sub.checkout_subscription_id = sub.checkout_plan_id = sub.checkout_cycle = None
    sub.checkout_short_url = sub.checkout_start_at = None


def _drop_checkout(rp: Razorpay, sub: Subscription) -> None:
    """Cancel the waiting checkout at Razorpay at once (nothing was charged) and forget it."""
    if sub.checkout_subscription_id:
        try:
            rp.cancel_subscription(sub.checkout_subscription_id, at_cycle_end=False)
        except RazorpayError as exc:
            log.warning("could not cancel checkout %s: %s", sub.checkout_subscription_id, exc)
    _clear_checkout(sub)


def promote_checkout(db: Session, sub: Subscription, rp: Razorpay | None = None) -> None:
    """Razorpay confirmed the waiting checkout: it becomes the firm's subscription, on its plan and
    cycle. A subscription it replaces (halted, paused) is cancelled at Razorpay so it is never charged."""
    rp_id = sub.checkout_subscription_id
    if not rp_id:
        return
    old = sub.razorpay_subscription_id
    if old and old != rp_id and sub.status not in ENDED_STATES:
        try:
            (rp or get_razorpay()).cancel_subscription(old, at_cycle_end=False)
        except RazorpayError as exc:
            log.warning("could not cancel replaced subscription %s: %s", old, exc)
    sub.razorpay_subscription_id = rp_id
    sub.short_url = sub.checkout_short_url
    if sub.checkout_plan_id:
        sub.plan_id = sub.checkout_plan_id
        sub.cycle = sub.checkout_cycle or sub.cycle
    sub.next_plan_id = sub.next_cycle = None
    sub.cancel_at_period_end = False
    sub.current_start = sub.current_end = sub.ended_at = None
    sub.paid_count = 0
    sub.last_event_at = None
    _clear_checkout(sub)
    db.flush()


def _apply_checkout_event(db: Session, sub: Subscription, entity: dict, event_at: datetime | None,
                          rp: Razorpay | None = None) -> tuple[bool, str | None]:
    """An event about the firm's waiting checkout. Returns (applied, note)."""
    status = entity.get("status")
    if status in MANDATE_STATES:
        promote_checkout(db, sub, rp)
        return apply_subscription(db, sub, entity, event_at), None
    if status in ENDED_STATES:
        _clear_checkout(sub)
        return True, "The checkout was closed without a payment"
    return False, "The checkout is still waiting for a payment"


def _entity(payload: dict, name: str) -> dict | None:
    item = (payload or {}).get(name)
    return item.get("entity") if isinstance(item, dict) else None


def process_webhook(db: Session, body: bytes, signature: str | None, event_id: str | None) -> dict:
    """Verify, store once and apply one Razorpay webhook. Raises BadSignature. The caller commits."""
    from ...integrations.razorpay import verify_webhook

    if not verify_webhook(body, signature):
        raise BadSignature()
    try:
        data = json.loads(body)
    except ValueError as exc:
        raise BillingError("The body is not JSON") from exc
    event = str(data.get("event") or "")
    event_id = (event_id or "").strip() or "body:" + hashlib.sha256(body).hexdigest()
    row_id = db.scalar(
        pg_insert(WebhookEvent).values(provider="razorpay", event_id=event_id[:80], event=event[:60],
                                       raw_body=body.decode("utf-8", "replace"), status="applied")
        .on_conflict_do_nothing(index_elements=["event_id"]).returning(WebhookEvent.id)
    )
    if row_id is None:
        return {"status": "duplicate", "event": event}
    row = db.get(WebhookEvent, row_id)
    payload = data.get("payload") or {}
    event_at = _ts(data.get("created_at"))
    sub_entity = _entity(payload, "subscription")
    pay_entity = _entity(payload, "payment")
    inv_entity = _entity(payload, "invoice")
    result = "ignored"
    note = None
    sub = None
    if sub_entity:
        sub, waiting = _find_subscription(db, sub_entity)
        if sub is None:
            note = "No firm has this subscription"
        elif waiting:
            applied, note = _apply_checkout_event(db, sub, sub_entity, event_at)
            result = "applied" if applied else "ignored"
        else:
            applied = apply_subscription(db, sub, sub_entity, event_at)
            result = "applied" if applied else "ignored"
            note = None if applied else "Older than the last event applied"
    elif inv_entity and inv_entity.get("subscription_id"):
        sub, _ = _find_subscription(db, inv_entity)
        result = "applied" if sub else "ignored"
    if pay_entity:
        firm_id = sub.firm_id if sub else None
        if firm_id is None:
            known = db.scalar(select(Payment).where(Payment.razorpay_payment_id == pay_entity.get("id")))
            firm_id = known.firm_id if known else None
            if known and known.subscription_id:
                sub = db.get(Subscription, known.subscription_id)
        if firm_id is None:
            notes = pay_entity.get("notes") if isinstance(pay_entity.get("notes"), dict) else {}
            try:
                firm_id = int(notes.get("firm_id")) if notes.get("firm_id") else None
            except (TypeError, ValueError):
                firm_id = None
            if firm_id is not None and db.get(Firm, firm_id) is None:
                firm_id = None
        if firm_id is not None:
            record_payment(db, firm_id, sub, pay_entity, invoice=inv_entity)
            result = "applied"
    row.status = result
    row.note = note
    row.firm_id = sub.firm_id if sub else None
    return {"status": result, "event": event, **({"note": note} if note else {})}


def signed_event(event: str, sub_entity: dict | None, pay_entity: dict | None = None,
                 secret: str | None = None) -> tuple[bytes, str, str]:
    """A webhook as Razorpay would send it: (body, signature, event id). For practice payments and tests."""
    import secrets as _secrets

    payload: dict[str, Any] = {}
    contains = []
    if sub_entity is not None:
        payload["subscription"] = {"entity": sub_entity}
        contains.append("subscription")
    if pay_entity is not None:
        payload["payment"] = {"entity": pay_entity}
        contains.append("payment")
    body = json.dumps({"entity": "event", "account_id": "acc_mock", "event": event, "contains": contains,
                       "payload": payload, "created_at": int(now_utc().timestamp())}).encode()
    keys = [secret] if secret else billing_settings.webhook_secrets()
    if not keys:
        raise BillingError("No webhook secret is set (RAZORPAY_WEBHOOK_SECRET)", 409)
    key = keys[0]
    return body, sign(body, key), f"evt_{_secrets.token_hex(8)}"


# ---------------------------------------------------------------- checkout and plan changes

def _ensure_razorpay_plan(db: Session, rp: Razorpay, plan: Plan, cycle: str) -> str:
    rp_plan = plan_svc.razorpay_id(plan, cycle)
    if rp_plan:
        return rp_plan
    if not rp.simulated:
        raise BillingError(f"The {plan.name} plan is not set up in Razorpay yet. Ask the platform owner.", 409)
    made = rp.create_plan(name=f"{plan.name} ({cycle})", amount_paise=plan_svc.with_gst(plan_svc.price_for(plan, cycle)),
                          period="yearly" if cycle == "yearly" else "monthly", notes={"plan": plan.code})
    if cycle == "yearly":
        plan.razorpay_plan_yearly = made["id"]
    else:
        plan.razorpay_plan_monthly = made["id"]
    return made["id"]


def _customer(db: Session, rp: Razorpay, firm: Firm, sub: Subscription, user: User | None) -> str | None:
    if sub.razorpay_customer_id:
        return sub.razorpay_customer_id
    profile = db.get(FirmBillingProfile, firm.id)
    made = rp.create_customer(name=(profile.legal_name if profile else firm.name),
                              email=(profile.billing_email if profile and profile.billing_email else
                                     (user.email if user else firm.contact_email)),
                              contact=firm.phone, gstin=profile.gstin if profile else None,
                              notes={"firm_id": str(firm.id)})
    sub.razorpay_customer_id = made["id"]
    return made["id"]


def ensure_subscription(db: Session, firm: Firm, plan: Plan) -> Subscription:
    """The firm's row. A firm from before billing gets an `unbilled` one (still full access and no
    limits) only to hold the checkout it opens; it is billed once Razorpay confirms the payment."""
    sub = subscription_of(db, firm.id)
    if sub is None:
        sub = Subscription(firm_id=firm.id, plan_id=plan.id, cycle="monthly", status=UNBILLED)
        db.add(sub)
        db.flush()
    return sub


def _usable_plan(db: Session, code: str, cycle: str) -> Plan:
    if cycle not in ("monthly", "yearly"):
        raise BillingError("Choose monthly or yearly")
    plan = plan_svc.by_code(db, code)
    if plan is None or not plan.is_active:
        raise BillingError("There is no such plan", 404)
    if plan.contact_only:
        raise BillingError(f"For the {plan.name} plan, contact us and we will set it up for you.")
    if not plan_svc.is_free(plan) and not plan_svc.cycle_available(plan, cycle):
        other = "monthly" if cycle == "yearly" else "yearly"
        if plan_svc.cycle_available(plan, other):
            raise BillingError(f"The {plan.name} plan is paid {other} only.")
        raise BillingError(f"The {plan.name} plan cannot be paid for online. Ask the platform owner.")
    return plan


def checkout_json(firm: Firm, sub: Subscription, user: User | None, plan: Plan, cycle: str) -> dict:
    return {
        "simulated": billing_settings.is_mock, "practice": billing_settings.practice_allowed, "mode": billing_settings.mode,
        "key_id": billing_settings.razorpay_key_id or ("rzp_test_mock" if billing_settings.is_mock else ""),
        "subscription_id": sub.checkout_subscription_id, "short_url": sub.checkout_short_url, "script": CHECKOUT_JS,
        "name": "MFD Office", "description": f"{plan.name} plan, {cycle}", "plan_code": plan.code, "cycle": cycle,
        "amount": plan_svc.rupees(plan_svc.with_gst(plan_svc.price_for(plan, cycle))),
        "prefill": {"name": user.name if user else firm.name, "email": user.email if user else firm.contact_email,
                    "contact": firm.phone},
        "notes": {"firm_id": str(firm.id)},
    }


def subscribe(db: Session, firm: Firm, user: User | None, plan_code: str, cycle: str, rp: Razorpay | None = None) -> dict:
    """Open Razorpay Checkout for a paid plan, or move to Free. Status, plan and grace are left as
    they are: the checkout waits in the checkout_* columns until Razorpay confirms it. Flushes;
    the caller commits."""
    rp = rp or get_razorpay()
    plan = _usable_plan(db, plan_code, cycle)
    _check_fits(db, firm, plan)
    sub = ensure_subscription(db, firm, plan)
    if plan_svc.is_free(plan):
        return change_plan(db, firm, user, plan_code, cycle, rp)
    if sub.razorpay_subscription_id and sub.status in PAYING_STATES:
        raise BillingError("You already pay for a plan. Change it instead of starting another.", 409)
    trial_end = _aware(sub.trial_ends_at)
    start_at = trial_end if sub.status == "trial" and trial_end and trial_end > now_utc() + timedelta(minutes=5) else None
    if sub.checkout_subscription_id:
        same = (sub.checkout_plan_id == plan.id and sub.checkout_cycle == cycle
                and _aware(sub.checkout_start_at) == start_at)
        if same:  # "Pay now" again, or the same plan chosen twice: reopen the waiting checkout
            return checkout_json(firm, sub, user, plan, cycle)
        _drop_checkout(rp, sub)  # another plan or cycle: never leave two subscriptions Razorpay could charge
    rp_plan = _ensure_razorpay_plan(db, rp, plan, cycle)
    customer = _customer(db, rp, firm, sub, user)
    made = rp.create_subscription(rp_plan, total_count=billing_settings.billing_total_count, customer_id=customer,
                                  start_at=int(start_at.timestamp()) if start_at else None,
                                  notes={"firm_id": str(firm.id), "plan": plan.code, "cycle": cycle})
    sub.checkout_subscription_id = made["id"]
    sub.checkout_short_url = made.get("short_url")
    sub.checkout_plan_id, sub.checkout_cycle = plan.id, cycle
    sub.checkout_start_at = start_at
    db.flush()
    return checkout_json(firm, sub, user, plan, cycle)


def _stay_within() -> str:
    return (f"Stay within its limits by then: over them, the account becomes read-only after "
            f"{billing_settings.billing_grace_days} days until it fits.")


def change_plan(db: Session, firm: Firm, user: User | None, plan_code: str, cycle: str, rp: Razorpay | None = None) -> dict:
    """Upgrade at once, downgrade at the end of the paid period, or move to Free.
    Returns {"done": …, "checkout": …} (checkout when a new payment is needed)."""
    rp = rp or get_razorpay()
    plan = _usable_plan(db, plan_code, cycle)
    _check_fits(db, firm, plan)
    sub = ensure_subscription(db, firm, plan)
    current = db.get(Plan, sub.plan_id) if is_billed(sub) else None
    paying = bool(sub.razorpay_subscription_id) and sub.status in PAYING_STATES

    if plan_svc.is_free(plan):
        _drop_checkout(rp, sub)
        if paying and sub.status != "authenticated":
            rp.cancel_subscription(sub.razorpay_subscription_id, at_cycle_end=True)
            sub.cancel_at_period_end = True
            sub.next_plan_id, sub.next_cycle = plan.id, "monthly"
            db.flush()
            return {"done": "scheduled", "message": f"You move to {plan.name} on {_date(_aware(sub.current_end))}, "
                    f"when the period you paid for ends. {_stay_within()}"}
        if sub.razorpay_subscription_id and sub.status in ("created", "authenticated"):
            try:
                rp.cancel_subscription(sub.razorpay_subscription_id, at_cycle_end=False)
            except RazorpayError as exc:
                log.warning("could not cancel %s: %s", sub.razorpay_subscription_id, exc)
        sub.plan_id, sub.cycle, sub.status = plan.id, "monthly", "active"
        sub.razorpay_subscription_id = None
        sub.next_plan_id = sub.next_cycle = None
        sub.trial_ends_at = None
        sub.grace_until = None
        sub.cancel_at_period_end = False
        db.flush()
        return {"done": "now", "message": f"You are on the {plan.name} plan."}

    if not paying:
        return {"done": "checkout", "checkout": subscribe(db, firm, user, plan_code, cycle, rp)}
    if sub.cancel_at_period_end:
        raise BillingError("This subscription is cancelled. Choose a plan again once the paid period ends.", 409)
    if current is not None and current.id == plan.id and sub.cycle == cycle:
        raise BillingError(f"You are already on {plan.name}, {cycle}.", 409)
    _drop_checkout(rp, sub)
    rp_plan = _ensure_razorpay_plan(db, rp, plan, cycle)
    upgrade = current is None or plan_svc.monthly_equivalent(plan, cycle) > plan_svc.monthly_equivalent(current, sub.cycle)
    when = "now" if upgrade else "cycle_end"
    entity = rp.update_subscription(sub.razorpay_subscription_id, plan_id=rp_plan, schedule_change_at=when)
    if upgrade:
        sub.plan_id, sub.cycle = plan.id, cycle
        sub.next_plan_id = sub.next_cycle = None
        apply_subscription(db, sub, {**entity, "status": entity.get("status") or sub.status})
        db.flush()
        return {"done": "now", "message": f"You are on the {plan.name} plan now."}
    sub.next_plan_id, sub.next_cycle = plan.id, cycle
    db.flush()
    return {"done": "scheduled", "message": f"You move to {plan.name} on {_date(_aware(sub.current_end))}, "
            f"when the period you paid for ends. {_stay_within()}"}


def cancel(db: Session, firm: Firm, rp: Razorpay | None = None) -> dict:
    """Cancel at the end of the paid period. Nothing is deleted; the account becomes read-only after it.
    A checkout that was opened but never paid is simply stopped."""
    rp = rp or get_razorpay()
    sub = subscription_of(db, firm.id)
    paying = sub is not None and bool(sub.razorpay_subscription_id) and sub.status in PAYING_STATES
    if sub is not None and sub.checkout_subscription_id and not paying:
        _drop_checkout(rp, sub)
        db.flush()
        return {"done": "now", "message": "The payment you started was stopped. Nothing was charged."}
    if sub is None or not sub.razorpay_subscription_id:
        raise BillingError("There is no paid subscription to cancel.", 409)
    if sub.status in ("created", "authenticated"):  # not charged yet: stop it now and go back to the trial
        rp.cancel_subscription(sub.razorpay_subscription_id, at_cycle_end=False)
        sub.razorpay_subscription_id = None
        sub.next_plan_id = sub.next_cycle = None
        trial_end = _aware(sub.trial_ends_at)
        if trial_end and trial_end > now_utc():
            sub.status = "trial"
            sub.grace_until = trial_end + timedelta(days=billing_settings.billing_grace_days)
        else:
            sub.status = "cancelled"
            sub.grace_until = now_utc()
        db.flush()
        return {"done": "now", "message": "The subscription was stopped before its first charge."}
    if sub.status not in PAYING_STATES:
        raise BillingError("This subscription has already stopped.", 409)
    if sub.cancel_at_period_end:
        raise BillingError("This subscription is already cancelled.", 409)
    rp.cancel_subscription(sub.razorpay_subscription_id, at_cycle_end=True)
    sub.cancel_at_period_end = True
    db.flush()
    return {"done": "scheduled", "message": f"Your plan ends on {_date(_aware(sub.current_end))}. "
            "After that the account is read-only until you choose a plan again. Nothing is deleted."}


def verify_checkout(db: Session, firm: Firm, payment_id: str, subscription_id: str, signature: str) -> dict:
    """Checkout's handler result, signed with the key secret: the mandate is set up. The webhooks
    that follow fill in the period."""
    from ...integrations.razorpay import verify_checkout as _verify

    sub = subscription_of(db, firm.id)
    if sub is None or subscription_id not in (sub.checkout_subscription_id, sub.razorpay_subscription_id):
        raise BillingError("This payment is for another subscription.", 409)
    if not _verify(payment_id, subscription_id, signature):
        raise BillingError("The payment could not be verified.", 400)
    if sub.checkout_subscription_id == subscription_id:
        promote_checkout(db, sub)
        sub.status = "authenticated"
        sub.grace_until = _limit_grace(db, sub, now_utc(), None)
    elif sub.status in ("trial", "created", "halted", "cancelled", "expired", "paused"):
        sub.status = "authenticated"
        sub.grace_until = _limit_grace(db, sub, now_utc(), None)
    db.flush()
    return {"status": sub.status}


# ---------------------------------------------------------------- practice payments (mock, dev only)

def simulate(db: Session, firm: Firm, outcome: str) -> dict:
    """BILLING_MODE=mock with ENV=dev: play the webhooks Razorpay would send. outcome: pay | fail | halt | end."""
    rp = get_razorpay()
    if not isinstance(rp, MockRazorpay) or not billing_settings.practice_allowed:
        raise BillingError("Practice payments are only for BILLING_MODE=mock on a developer's machine.", 409)
    sub = subscription_of(db, firm.id)
    if sub is None or not (sub.checkout_subscription_id or sub.razorpay_subscription_id):
        raise BillingError("Choose a plan first.", 409)
    waiting = bool(sub.checkout_subscription_id)
    if waiting:
        plan, cycle = db.get(Plan, sub.checkout_plan_id), sub.checkout_cycle or "monthly"
    else:
        plan, cycle = db.get(Plan, sub.next_plan_id or sub.plan_id), sub.next_cycle or sub.cycle
    rp_plan = _ensure_razorpay_plan(db, rp, plan, cycle)
    amount = plan_svc.with_gst(plan_svc.price_for(plan, cycle))
    rp_id = sub.checkout_subscription_id or sub.razorpay_subscription_id
    known = rp.subscriptions.get(rp_id)
    if known is None or not known.get("plan_id"):
        rp.subscriptions.setdefault(rp_id, {"id": rp_id, "entity": "subscription", "status": "created", "paid_count": 0,
                                            "notes": {"firm_id": str(firm.id)}, "created_at": int(now_utc().timestamp())})
        rp.subscriptions[rp_id]["plan_id"] = rp_plan
    events: list[tuple[str, dict, dict | None]] = []
    if outcome == "pay":
        if waiting or sub.status in ("trial", "created"):
            entity, _ = rp.simulate(rp_id, "authenticated")
            events.append(("subscription.authenticated", entity, None))
        was = rp.subscriptions[rp_id]["status"]
        entity, payment = rp.simulate(rp_id, "active", amount_paise=amount)
        if was not in ("active",):
            events.append(("subscription.activated", entity, None))
        events.append(("subscription.charged", entity, payment))
    elif outcome == "fail":
        entity, payment = rp.simulate(rp_id, "pending", amount_paise=amount)
        events.append(("subscription.pending", entity, payment))
    elif outcome == "halt":
        entity, payment = rp.simulate(rp_id, "halted", amount_paise=amount)
        events.append(("subscription.halted", entity, payment))
    elif outcome == "end":
        entity, _ = rp.simulate(rp_id, "cancelled")
        events.append(("subscription.cancelled", entity, None))
    else:
        raise BillingError("Choose pay, fail, halt or end")
    results = []
    for name, entity, payment in events:
        body, signature, event_id = signed_event(name, entity, payment)
        results.append(process_webhook(db, body, signature, event_id))
    return {"simulated": True, "events": [n for n, _, _ in events], "results": results}


# ---------------------------------------------------------------- reconcile

def _record_invoices(db: Session, sub: Subscription, invoices: list[dict]) -> int:
    added = 0
    for inv in invoices:
        pay_id = inv.get("payment_id")
        if inv.get("status") != "paid" or not pay_id:
            continue
        known = db.scalar(select(Payment).where(Payment.razorpay_payment_id == pay_id))
        if known is not None and known.status in ("captured", "refunded"):
            continue
        record_payment(db, sub.firm_id, sub, {
            "id": pay_id, "entity": "payment", "amount": inv.get("amount_paid") or inv.get("amount"),
            "currency": inv.get("currency") or "INR", "status": "captured", "invoice_id": inv.get("id"),
            "created_at": inv.get("paid_at"),
        }, invoice=inv)
        added += 1
    return added


def reconcile(db: Session, rp: Razorpay | None = None, firm_id: int | None = None, check=lambda: None) -> dict:
    """Fetch every open subscription, and every checkout still waiting, from Razorpay and apply
    what the webhooks missed, including charges (from the subscription's invoices). A waiting
    checkout Razorpay reports authenticated or active is promoted. Commits per firm."""
    rp = rp or get_razorpay()
    q = select(Subscription.id).where(or_(
        and_(Subscription.razorpay_subscription_id.is_not(None), Subscription.status.in_(OPEN_STATES)),
        Subscription.checkout_subscription_id.is_not(None),
    ))
    if firm_id is not None:
        q = q.where(Subscription.firm_id == firm_id)
    out = {"checked": 0, "changed": 0, "payments": 0, "errors": 0}
    for sub_id in list(db.scalars(q.order_by(Subscription.id))):
        check()
        sub = db.get(Subscription, sub_id)
        before = (sub.status, sub.plan_id, sub.current_end, sub.razorpay_subscription_id, sub.checkout_subscription_id)
        try:
            if sub.checkout_subscription_id:
                waiting = rp.fetch_subscription(sub.checkout_subscription_id)
                if waiting.get("status") in MANDATE_STATES or waiting.get("status") in ENDED_STATES:
                    _apply_checkout_event(db, sub, waiting, now_utc(), rp)
            rp_id = sub.razorpay_subscription_id
            if rp_id and sub.status in OPEN_STATES:
                entity = rp.fetch_subscription(rp_id)
                invoices = rp.subscription_invoices(rp_id)
                if entity.get("status") != sub.status or _ts(entity.get("current_end")) != _aware(sub.current_end):
                    apply_subscription(db, sub, entity, now_utc())
                out["payments"] += _record_invoices(db, sub, invoices)
        except RazorpayError as exc:
            # a practice subscription made in another process is unknown to this one's mock
            (log.info if rp.simulated else log.warning)("reconcile firm %s: %s", sub.firm_id, exc)
            out["errors"] += 1
            db.rollback()
            continue
        out["checked"] += 1
        if (sub.status, sub.plan_id, sub.current_end, sub.razorpay_subscription_id, sub.checkout_subscription_id) != before:
            out["changed"] += 1
        sub.reconciled_at = now_utc()
        db.commit()
    return out
