"""Billing: the firm's plan and payments (Razorpay), and the owner's plans and MRR.

Firm (office):
- GET  /billing/status            any signed-in user: read-only or not, and the banner to show
- GET  /billing                   partner/staff: plan, usage against limits, plans, payments, GST details
- POST /billing/subscribe         partner: start Razorpay Checkout for a plan {plan_code, cycle}
- POST /billing/change            partner: upgrade now, downgrade at the period's end, or move to Free
                                  (subscribe and change answer 409 when the firm uses more than the plan allows)
- POST /billing/cancel            partner: cancel at the end of the paid period
- POST /billing/checkout/verify   partner: Checkout's handler result (signature checked)
- POST /billing/practice          partner, BILLING_MODE=mock with ENV=dev only: play a payment {outcome: pay|fail|halt|end}
- GET/PUT /billing/profile        GST details for invoices (GSTIN checked by format and checksum)
Public:
- GET  /billing/plans             the public plans, for the pricing page
- POST /billing/webhook/razorpay  Razorpay webhooks: signature checked (400 if wrong), each event id once
Owner:
- GET/POST /billing/admin/plans, PATCH /billing/admin/plans/{id}, POST /billing/admin/plans/{id}/razorpay
- GET  /billing/admin/overview    MRR, firms by plan and state, recent payments and webhooks
- PATCH /billing/admin/firms/{firm_id}   put a firm on a plan or lengthen its trial
- POST /billing/admin/reconcile   queue the reconcile job now

Changing, cancelling and paying need a recent two-step check when the partner uses it.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from starlette.concurrency import run_in_threadpool

from .. import audit
from ..db import SessionLocal
from ..deps import CurrentUser, Db, Partner, require_recent_mfa
from ..integrations.razorpay import RazorpayError, billing_settings
from ..jobs import queue
from ..model_parts.billing import UNBILLED, FirmBillingProfile, Payment, Plan, Subscription, WebhookEvent
from ..models import Client, Firm, User
from ..services.billing import gstin as gst
from ..services.billing import limits
from ..services.billing import plans as plan_svc
from ..services.billing import subscriptions as billing
from .admin import Owner

router = APIRouter(prefix="/billing", tags=["billing"])

MAX_WEBHOOK_BODY = 256 * 1024


def billing_partner(user: Annotated[User, Depends(require_recent_mfa())]) -> User:
    if user.role != "partner":
        raise HTTPException(403, "Only a partner can change the plan or pay")
    return user


BillingPartner = Annotated[User, Depends(billing_partner)]


def _firm(db, user: User) -> Firm:
    firm = db.get(Firm, user.firm_id) if user.firm_id else None
    if firm is None:
        raise HTTPException(404, "No firm")
    return firm


def _run(fn, *args, **kw):
    try:
        return fn(*args, **kw)
    except billing.BillingError as exc:
        raise HTTPException(exc.status, str(exc)) from None
    except RazorpayError as exc:
        raise HTTPException(502, f"Razorpay: {exc}") from None


# ---------------------------------------------------------------- the firm

@router.get("/status")
def status(db: Db, user: CurrentUser):
    if user.firm_id is None:
        return {"billed": False, "state": "full", "reason": "owner", "read_only": False, "banner": None, "plan": None}
    sub = billing.subscription_of(db, user.firm_id)
    state = billing.access_with_limits(db, sub)
    billed = billing.is_billed(sub)
    plan = db.get(Plan, sub.plan_id) if billed else None
    out = {"billed": billed, **state, "plan": plan.name if plan else None, "status": sub.status if billed else None}
    if user.role == "client":  # an investor sees no billing details, only that changes are paused
        out.pop("over", None)
        out["banner"] = ("Your adviser's account is read-only for now. You can see everything, "
                         "but changes are paused.") if state["read_only"] else None
    return out


@router.get("")
def overview(db: Db, user: Partner):
    firm = _firm(db, user)
    sub = billing.subscription_of(db, firm.id)
    payments = db.scalars(select(Payment).where(Payment.firm_id == firm.id).order_by(Payment.created_at.desc()).limit(24))
    profile = db.get(FirmBillingProfile, firm.id)
    return {
        "mode": billing_settings.mode, "simulated": billing_settings.is_mock, "practice": billing_settings.practice_allowed,
        "billed": billing.is_billed(sub), "access": billing.access_with_limits(db, sub), "subscription": billing.subscription_json(db, sub),
        "usage": limits.room(db, firm.id),
        "plans": [plan_svc.plan_json(p) for p in plan_svc.public_plans(db)],
        "payments": [billing.payment_json(p) for p in payments],
        "profile": _profile_json(profile, firm),
        "can_manage": user.role == "partner",
        "trial_days": billing_settings.billing_trial_days,
    }


class PlanChoice(BaseModel):
    plan_code: str = Field(min_length=2, max_length=30)
    cycle: str = Field(default="monthly", pattern="^(monthly|yearly)$")


@router.post("/subscribe")
def subscribe(body: PlanChoice, request: Request, db: Db, user: BillingPartner):
    firm = _firm(db, user)
    out = _run(billing.subscribe, db, firm, user, body.plan_code, body.cycle)
    audit.label(request, "billing.subscribe", entity="firm", entity_id=firm.id)
    db.commit()
    return out if "done" in out else {"done": "checkout", "checkout": out}


@router.post("/change")
def change(body: PlanChoice, request: Request, db: Db, user: BillingPartner):
    firm = _firm(db, user)
    out = _run(billing.change_plan, db, firm, user, body.plan_code, body.cycle)
    audit.label(request, "billing.change_plan", entity="firm", entity_id=firm.id)
    db.commit()
    return out


@router.post("/cancel")
def cancel(request: Request, db: Db, user: BillingPartner):
    firm = _firm(db, user)
    out = _run(billing.cancel, db, firm)
    audit.label(request, "billing.cancel", entity="firm", entity_id=firm.id)
    db.commit()
    return out


class CheckoutResult(BaseModel):
    razorpay_payment_id: str = Field(max_length=40)
    razorpay_subscription_id: str = Field(max_length=40)
    razorpay_signature: str = Field(max_length=128)


@router.post("/checkout/verify")
def checkout_verify(body: CheckoutResult, db: Db, user: BillingPartner):
    firm = _firm(db, user)
    out = _run(billing.verify_checkout, db, firm, body.razorpay_payment_id, body.razorpay_subscription_id, body.razorpay_signature)
    db.commit()
    return out


class Practice(BaseModel):
    outcome: str = Field(pattern="^(pay|fail|halt|end)$")


@router.post("/practice")
def practice(body: Practice, db: Db, user: BillingPartner):
    if not billing_settings.practice_allowed:
        raise HTTPException(404, "Not found")
    firm = _firm(db, user)
    out = _run(billing.simulate, db, firm, body.outcome)
    db.commit()
    return out


# ---------------------------------------------------------------- GST details

class ProfileIn(BaseModel):
    legal_name: str = Field(min_length=2, max_length=160)
    address: str = Field(min_length=5, max_length=500)
    city: str | None = Field(default=None, max_length=80)
    pincode: str | None = Field(default=None, pattern=r"^[1-9][0-9]{5}$")
    state_code: str = Field(pattern=r"^[0-9]{2}$")
    gstin: str | None = Field(default=None, max_length=15)
    billing_email: str | None = Field(default=None, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _profile_json(profile: FirmBillingProfile | None, firm: Firm) -> dict:
    if profile is None:
        return {"saved": False, "legal_name": firm.name, "address": firm.address or "", "city": None, "pincode": None,
                "state_code": None, "gstin": None, "billing_email": firm.contact_email, "states": gst.STATES}
    return {"saved": True, "legal_name": profile.legal_name, "address": profile.address, "city": profile.city,
            "pincode": profile.pincode, "state_code": profile.state_code, "gstin": profile.gstin,
            "billing_email": profile.billing_email, "states": gst.STATES}


@router.get("/profile")
def get_profile(db: Db, user: Partner):
    firm = _firm(db, user)
    return _profile_json(db.get(FirmBillingProfile, firm.id), firm)


@router.put("/profile")
def put_profile(body: ProfileIn, db: Db, user: Partner):
    if user.role != "partner":
        raise HTTPException(403, "Only a partner can change the billing details")
    firm = _firm(db, user)
    if body.state_code not in gst.STATES:
        raise HTTPException(400, "Choose the state from the list")
    number = (body.gstin or "").strip().upper() or None
    if number:
        problem = gst.problem(number, body.state_code)
        if problem:
            raise HTTPException(400, problem)
    profile = db.get(FirmBillingProfile, firm.id) or FirmBillingProfile(firm_id=firm.id)
    profile.legal_name = body.legal_name.strip()
    profile.address = body.address.strip()
    profile.city = (body.city or "").strip() or None
    profile.pincode = body.pincode
    profile.state_code = body.state_code
    profile.gstin = number
    profile.billing_email = (body.billing_email or "").strip().lower() or None
    db.add(profile)
    db.commit()
    return _profile_json(profile, firm)


# ---------------------------------------------------------------- public

@router.get("/plans")
def public_plans(db: Db):
    plans = plan_svc.public_plans(db)
    db.commit()  # the defaults, the first time
    return {"plans": [plan_svc.plan_json(p) for p in plans], "trial_days": billing_settings.billing_trial_days,
            "trial_plan": billing_settings.billing_trial_plan}


@router.post("/webhook/razorpay")
async def razorpay_webhook(request: Request):
    body = await request.body()
    if len(body) > MAX_WEBHOOK_BODY:
        raise HTTPException(413, "Too large")
    signature = request.headers.get("x-razorpay-signature")
    event_id = request.headers.get("x-razorpay-event-id")
    return await run_in_threadpool(_webhook, body, signature, event_id)


def _webhook(body: bytes, signature: str | None, event_id: str | None) -> dict:
    with SessionLocal() as db:
        try:
            out = billing.process_webhook(db, body, signature, event_id)
        except billing.BadSignature:
            raise HTTPException(400, "The signature does not match") from None
        except billing.BillingError as exc:
            raise HTTPException(400, str(exc)) from None
        db.commit()
        return out


# ---------------------------------------------------------------- the owner

class PlanIn(BaseModel):
    code: str = Field(pattern=r"^[a-z][a-z0-9-]{1,29}$")
    name: str = Field(min_length=2, max_length=60)
    description: str | None = Field(default=None, max_length=300)
    price_monthly: float = Field(ge=0)
    price_yearly: float = Field(ge=0)
    max_clients: int | None = Field(default=None, ge=0)
    max_staff: int | None = Field(default=None, ge=0)
    max_investor_logins: int | None = Field(default=None, ge=0)
    max_arns: int | None = Field(default=None, ge=0)
    max_storage_mb: int | None = Field(default=None, ge=0)
    features: dict[str, bool] = Field(default_factory=dict)
    contact_only: bool = False
    is_public: bool = True
    is_active: bool = True
    sort_order: int = 0


class PlanPatch(BaseModel):
    name: str | None = Field(default=None, min_length=2, max_length=60)
    description: str | None = Field(default=None, max_length=300)
    price_monthly: float | None = Field(default=None, ge=0)
    price_yearly: float | None = Field(default=None, ge=0)
    max_clients: int | None = Field(default=None, ge=0)
    max_staff: int | None = Field(default=None, ge=0)
    max_investor_logins: int | None = Field(default=None, ge=0)
    max_arns: int | None = Field(default=None, ge=0)
    max_storage_mb: int | None = Field(default=None, ge=0)
    features: dict[str, bool] | None = None
    contact_only: bool | None = None
    is_public: bool | None = None
    is_active: bool | None = None
    sort_order: int | None = None


def _paise(rupees: float) -> int:
    return int(round(rupees * 100))


def _check_prices(monthly: int, yearly: int) -> None:
    problem = plan_svc.price_problem(monthly, yearly)
    if problem:
        raise HTTPException(400, problem)


@router.get("/admin/plans")
def admin_plans(db: Db, user: Owner):
    plan_svc.ensure_default_plans(db)
    db.commit()
    rows = db.scalars(select(Plan).order_by(Plan.sort_order, Plan.id))
    counts = dict(db.execute(select(Subscription.plan_id, func.count()).where(Subscription.status != UNBILLED)
                             .group_by(Subscription.plan_id)).all())
    return {"plans": [{**plan_svc.plan_json(p, admin=True), "firms": counts.get(p.id, 0)} for p in rows],
            "features": plan_svc.FEATURES, "mode": billing_settings.mode, "gst_percent": billing_settings.billing_gst_percent}


@router.post("/admin/plans", status_code=201)
def create_plan(body: PlanIn, db: Db, user: Owner):
    monthly, yearly = _paise(body.price_monthly), _paise(body.price_yearly)
    _check_prices(monthly, yearly)
    if plan_svc.by_code(db, body.code):
        raise HTTPException(409, "A plan with this code already exists")
    data = body.model_dump(exclude={"price_monthly", "price_yearly"})
    plan = Plan(**data, price_monthly_paise=monthly, price_yearly_paise=yearly)
    db.add(plan)
    db.commit()
    return plan_svc.plan_json(plan, admin=True)


@router.patch("/admin/plans/{plan_id}")
def update_plan(plan_id: int, body: PlanPatch, db: Db, user: Owner):
    plan = db.get(Plan, plan_id)
    if plan is None:
        raise HTTPException(404, "Plan not found")
    data = body.model_dump(exclude_unset=True)
    monthly = _paise(data.pop("price_monthly")) if data.get("price_monthly") is not None else plan.price_monthly_paise
    yearly = _paise(data.pop("price_yearly")) if data.get("price_yearly") is not None else plan.price_yearly_paise
    data.pop("price_monthly", None)
    data.pop("price_yearly", None)
    _check_prices(monthly, yearly)
    # Razorpay plans cannot change price: a new price needs new Razorpay plans (made from this page).
    # Firms already subscribed keep paying the old one until they change plan.
    if monthly != plan.price_monthly_paise:
        plan.razorpay_plan_monthly = None
    if yearly != plan.price_yearly_paise:
        plan.razorpay_plan_yearly = None
    plan.price_monthly_paise, plan.price_yearly_paise = monthly, yearly
    for key, value in data.items():
        setattr(plan, key, value)
    if plan.code == billing_settings.billing_trial_plan and plan.is_active is False:
        raise HTTPException(400, "This is the trial plan (BILLING_TRIAL_PLAN). Keep it active or change the setting first.")
    db.commit()
    return plan_svc.plan_json(plan, admin=True)


@router.post("/admin/plans/{plan_id}/razorpay")
def plan_to_razorpay(plan_id: int, db: Db, user: Owner):
    """Make the plan's monthly and yearly plans in Razorpay (prices with GST) and keep their ids."""
    from ..integrations.razorpay import get_razorpay

    plan = db.get(Plan, plan_id)
    if plan is None:
        raise HTTPException(404, "Plan not found")
    if plan.contact_only or plan_svc.is_free(plan):
        raise HTTPException(400, "Free and contact-us plans are not charged through Razorpay")
    rp = get_razorpay()
    try:
        for cycle in ("monthly", "yearly"):
            if plan_svc.razorpay_id(plan, cycle) or not plan_svc.cycle_available(plan, cycle):
                continue
            made = rp.create_plan(name=f"{plan.name} ({cycle})", amount_paise=plan_svc.with_gst(plan_svc.price_for(plan, cycle)),
                                  period="yearly" if cycle == "yearly" else "monthly", description=plan.description,
                                  notes={"plan": plan.code})
            setattr(plan, "razorpay_plan_yearly" if cycle == "yearly" else "razorpay_plan_monthly", made["id"])
    except RazorpayError as exc:
        db.rollback()
        raise HTTPException(502, f"Razorpay: {exc}") from None
    db.commit()
    return plan_svc.plan_json(plan, admin=True)


@router.get("/admin/overview")
def admin_overview(db: Db, user: Owner):
    now = datetime.now(UTC)
    plans = {p.id: p for p in db.scalars(select(Plan))}
    subs = {s.firm_id: s for s in db.scalars(select(Subscription))}
    clients = dict(db.execute(select(Client.firm_id, func.count()).group_by(Client.firm_id)).all())
    firms = []
    mrr = 0
    by_plan: dict[int, dict] = {}
    buckets = {"paying": 0, "trial": 0, "free": 0, "warning": 0, "read_only": 0, "unbilled": 0}
    for firm in db.scalars(select(Firm).order_by(Firm.name)):
        sub = subs.get(firm.id)
        if not billing.is_billed(sub):
            sub = None  # an unbilled firm with a checkout open counts as unbilled until it pays
        state = billing.access_with_limits(db, sub, now)
        plan = plans.get(sub.plan_id) if sub else None
        firm_mrr = 0
        if sub is None:
            bucket = "unbilled"
        elif state["read_only"]:
            bucket = "read_only"
        elif sub.status in ("active", "pending") and plan and not plan_svc.is_free(plan):
            bucket = "paying"
            firm_mrr = plan_svc.monthly_equivalent(plan, sub.cycle)
        elif plan and plan_svc.is_free(plan) and sub.status == "active":
            bucket = "free"
        elif sub.status in ("trial", "created", "authenticated"):
            bucket = "trial"
        else:
            bucket = "warning"
        buckets[bucket] += 1
        mrr += firm_mrr
        if plan is not None:
            row = by_plan.setdefault(plan.id, {"plan": plan.name, "code": plan.code, "firms": 0, "paying": 0, "mrr": 0})
            row["firms"] += 1
            row["paying"] += 1 if bucket == "paying" else 0
            row["mrr"] += firm_mrr
        firms.append({
            "firm_id": firm.id, "name": firm.name, "is_active": firm.is_active, "clients": clients.get(firm.id, 0),
            "plan": plan.name if plan else None, "plan_code": plan.code if plan else None,
            "cycle": sub.cycle if sub else None, "status": sub.status if sub else None, "bucket": bucket,
            "state": state["state"], "read_only": state["read_only"], "mrr": plan_svc.rupees(firm_mrr),
            "trial_ends_at": sub.trial_ends_at if sub else None, "current_end": sub.current_end if sub else None,
            "grace_until": sub.grace_until if sub else None, "cancel_at_period_end": sub.cancel_at_period_end if sub else False,
        })
    since = now - timedelta(days=30)
    collected = db.scalar(select(func.coalesce(func.sum(Payment.amount_paise), 0)).where(
        Payment.status == "captured", Payment.paid_at >= since)) or 0
    failed = db.scalar(select(func.count()).select_from(Payment).where(Payment.status == "failed", Payment.created_at >= since)) or 0
    recent = db.execute(select(Payment, Firm.name).join(Firm, Firm.id == Payment.firm_id)
                        .order_by(Payment.created_at.desc()).limit(20)).all()
    hooks = db.scalars(select(WebhookEvent).order_by(WebhookEvent.received_at.desc()).limit(20))
    return {
        "mode": billing_settings.mode, "simulated": billing_settings.is_mock,
        "mrr": plan_svc.rupees(mrr), "arr": plan_svc.rupees(mrr * 12), "buckets": buckets,
        "collected_30d": plan_svc.rupees(int(collected)), "failed_30d": failed,
        "by_plan": [{**r, "mrr": plan_svc.rupees(r["mrr"])} for r in sorted(by_plan.values(), key=lambda r: -r["mrr"])],
        "firms": firms,
        "payments": [{**billing.payment_json(p), "firm": name} for p, name in recent],
        "webhooks": [{"id": h.id, "event": h.event, "status": h.status, "note": h.note, "firm_id": h.firm_id,
                      "received_at": h.received_at} for h in hooks],
    }


class FirmPlanIn(BaseModel):
    plan_code: str | None = Field(default=None, max_length=30)
    extend_trial_days: int | None = Field(default=None, ge=1, le=365)


@router.patch("/admin/firms/{firm_id}")
def admin_firm(firm_id: int, body: FirmPlanIn, request: Request, db: Db, user: Owner):
    """Put a firm on a plan by hand (Enterprise, or a firm from before billing), or lengthen its trial."""
    firm = db.get(Firm, firm_id)
    if firm is None:
        raise HTTPException(404, "Agent not found")
    sub = billing.subscription_of(db, firm.id)
    now = datetime.now(UTC)
    if sub is None:
        sub = Subscription(firm_id=firm.id, **limits.trial_values(limits.trial_plan_id(db), now))
        db.add(sub)
    elif sub.status == UNBILLED:  # from before billing, with only a checkout open: starts like a new firm
        for key, value in limits.trial_values(limits.trial_plan_id(db), now).items():
            setattr(sub, key, value)
    if body.plan_code:
        plan = plan_svc.by_code(db, body.plan_code)
        if plan is None:
            raise HTTPException(404, "There is no such plan")
        if sub.razorpay_subscription_id and sub.status in billing.PAYING_STATES:
            raise HTTPException(409, "This agent pays through Razorpay. Ask them to change the plan in Billing.")
        sub.plan_id = plan.id
        if plan.contact_only or plan_svc.is_free(plan):
            # set up by hand (an Enterprise contract, or Free): no Razorpay subscription, full access
            sub.status, sub.razorpay_subscription_id = "active", None
            sub.trial_ends_at = sub.grace_until = None
            sub.cancel_at_period_end = False
    if body.extend_trial_days:
        if sub.status not in ("trial", "created") and sub.status not in billing.LOCKING_STATES:
            raise HTTPException(409, "Only a trial, or an account that stopped paying, can be given more days")
        base = max(now, billing._aware(sub.trial_ends_at) or now)
        sub.status = "trial" if not sub.razorpay_subscription_id or sub.status in billing.LOCKING_STATES else sub.status
        if sub.status == "trial":
            sub.razorpay_subscription_id = None
        sub.trial_ends_at = base + timedelta(days=body.extend_trial_days)
        sub.grace_until = sub.trial_ends_at + timedelta(days=billing_settings.billing_grace_days)
    audit.label(request, "billing.admin_firm", entity="firm", entity_id=firm.id)
    db.commit()
    return billing.subscription_json(db, sub)


@router.post("/admin/reconcile")
def admin_reconcile(db: Db, user: Owner):
    job = queue.enqueue(db, "billing.reconcile", {}, dedupe_key="billing.reconcile:manual", created_by=user.id)
    db.commit()
    return {"job_id": job.id}
