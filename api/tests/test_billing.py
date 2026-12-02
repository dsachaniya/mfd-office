"""Billing (P21): plans, trial, Razorpay webhooks, read-only, plan limits, reconcile, practice payments.

Every test makes its own firm (which starts on a trial as it is inserted) and partner login, and
deletes them afterwards; payments, subscriptions and jobs go with the firm. Razorpay is never
called: BILLING_MODE=mock, or a fake adapter handed to the code."""

from __future__ import annotations

import json
import secrets
import time
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, func, select

from app.db import SessionLocal
from app.integrations import razorpay as rzp
from app.integrations.razorpay import billing_settings, sign
from app.main import app
from app.model_parts.billing import FirmBillingProfile, Payment, Plan, Subscription, WebhookEvent
from app.model_parts.jobs import Job
from app.model_parts.mail import MailOutbox
from app.models import Arn, Client, Firm, User
from app.security import hash_password
from app.services.billing import gstin, limits
from app.services.billing import plans as plan_svc
from app.services.billing import subscriptions as billing

PASSWORD = "p21-billing-horse-42"


class World:
    def __init__(self):
        self.firm_ids: list[int] = []
        self.emails: list[str] = []
        self.plan_codes: list[str] = []
        self.event_ids: list[str] = []

    def firm(self) -> Firm:
        tag = uuid.uuid4().hex[:8]
        with SessionLocal() as db:
            firm = Firm(name=f"P21 Test {tag}", slug=f"p21-{tag}", contact_email=f"p21-{tag}@demo.test")
            db.add(firm)
            db.commit()
            self.firm_ids.append(firm.id)
            return firm

    def user(self, firm: Firm, role: str = "partner") -> User:
        email = f"p21-{uuid.uuid4().hex[:10]}@demo.test"
        with SessionLocal() as db:
            user = User(firm_id=firm.id, email=email, name="P21 Tester", role=role, password_hash=hash_password(PASSWORD),
                        is_active=True, email_verified_at=datetime.now(UTC))
            db.add(user)
            db.commit()
            self.emails.append(email)
            return user

    def login(self, user: User) -> TestClient:
        c = TestClient(app)
        r = c.post("/api/auth/login", json={"email": user.email, "password": PASSWORD})
        assert r.status_code == 200, r.text
        return c

    def office(self) -> tuple[Firm, TestClient]:
        firm = self.firm()
        return firm, self.login(self.user(firm))

    def plan(self, **limits_) -> Plan:
        code = f"t-{secrets.token_hex(4)}"
        with SessionLocal() as db:
            plan = Plan(code=code, name=f"Test {code}", price_monthly_paise=50_000, price_yearly_paise=500_000,
                        is_public=False, sort_order=999, features={}, **limits_)
            db.add(plan)
            db.commit()
            self.plan_codes.append(code)
            return plan

    def set_sub(self, firm_id: int, **values) -> None:
        with SessionLocal() as db:
            sub = db.scalar(select(Subscription).where(Subscription.firm_id == firm_id))
            for k, v in values.items():
                setattr(sub, k, v)
            db.commit()

    def sub(self, firm_id: int) -> Subscription:
        with SessionLocal() as db:
            return db.scalar(select(Subscription).where(Subscription.firm_id == firm_id))

    def cleanup(self):
        with SessionLocal() as db:
            if self.emails:
                db.execute(delete(MailOutbox).where(MailOutbox.to_address.in_(self.emails)))
                db.execute(delete(User).where(User.email.in_(self.emails)))
            if self.firm_ids:
                db.execute(delete(WebhookEvent).where(WebhookEvent.firm_id.in_(self.firm_ids)))
                db.execute(delete(Firm).where(Firm.id.in_(self.firm_ids)))
            if self.event_ids:
                db.execute(delete(WebhookEvent).where(WebhookEvent.event_id.in_(self.event_ids)))
            if self.plan_codes:
                db.execute(delete(Plan).where(Plan.code.in_(self.plan_codes)))
            db.commit()


@pytest.fixture
def world(monkeypatch):
    """Also puts back the Razorpay plan ids of the shared plans (practice checkouts fill them in).
    New firms start on a trial here even when the suite turns the automatic trial off."""
    monkeypatch.setattr(billing_settings, "billing_auto_trial", True)
    with SessionLocal() as db:
        plan_svc.ensure_default_plans(db)
        db.commit()
        kept = {p.id: (p.razorpay_plan_monthly, p.razorpay_plan_yearly) for p in db.scalars(select(Plan))}
    w = World()
    try:
        yield w
    finally:
        w.cleanup()
        with SessionLocal() as db:
            for plan in db.scalars(select(Plan).where(Plan.id.in_(kept))):
                plan.razorpay_plan_monthly, plan.razorpay_plan_yearly = kept[plan.id]
            db.commit()


def hook(w: World, event: str, sub: dict | None = None, payment: dict | None = None, *, event_id: str | None = None,
         secret: str | None = None, created_at: int | None = None, signature: str | None = None):
    payload = {}
    if sub is not None:
        payload["subscription"] = {"entity": sub}
    if payment is not None:
        payload["payment"] = {"entity": payment}
    body = json.dumps({"entity": "event", "event": event, "payload": payload,
                       "created_at": created_at or int(time.time())}).encode()
    event_id = event_id or f"evt_t{secrets.token_hex(6)}"
    w.event_ids.append(event_id)
    sig = signature if signature is not None else sign(body, secret or billing_settings.webhook_secrets()[0])
    return TestClient(app).post("/api/billing/webhook/razorpay", content=body, headers={
        "x-razorpay-signature": sig, "x-razorpay-event-id": event_id, "content-type": "application/json"})


def rp_sub(rp_id: str, status: str, firm_id: int, **kw) -> dict:
    now = int(time.time())
    return {"id": rp_id, "entity": "subscription", "status": status, "plan_id": kw.pop("plan_id", None),
            "current_start": now, "current_end": now + 30 * 86400, "paid_count": 1, "notes": {"firm_id": str(firm_id)}, **kw}


def paying(w: World, firm_id: int) -> str:
    rp_id = f"sub_t{secrets.token_hex(6)}"
    w.set_sub(firm_id, razorpay_subscription_id=rp_id, status="active", trial_ends_at=None, grace_until=None,
              current_end=datetime.now(UTC) + timedelta(days=20))
    return rp_id


def new_client(c: TestClient, name: str = "P21 Client"):
    return c.post("/api/clients", json={"name": name})


# ---------------------------------------------------------------- trial and plans

def test_new_firm_starts_on_a_trial(world):
    firm = world.firm()
    sub = world.sub(firm.id)
    assert sub is not None and sub.status == "trial"
    with SessionLocal() as db:
        assert db.get(Plan, sub.plan_id).code == billing_settings.billing_trial_plan
    days = (sub.trial_ends_at - datetime.now(UTC)).total_seconds() / 86400
    assert abs(days - billing_settings.billing_trial_days) < 0.1
    assert billing.access(sub)["state"] == "full"


def test_default_plans_and_price_cap(world, owner):
    r = TestClient(app).get("/api/billing/plans")
    assert r.status_code == 200
    codes = [p["code"] for p in r.json()["plans"]]
    for code in ("free", "starter", "growth", "pro", "enterprise"):
        assert code in codes
    by = {p["code"]: p for p in r.json()["plans"]}
    assert by["free"]["limits"]["clients"] == 25 and by["enterprise"]["contact_only"]
    for p in r.json()["plans"]:
        assert p["price_monthly_with_gst"] <= 15_000
    code = f"t-{secrets.token_hex(4)}"
    world.plan_codes.append(code)
    too_dear = owner.post("/api/billing/admin/plans", json={"code": code, "name": "Too dear", "price_monthly": 14_000, "price_yearly": 0})
    assert too_dear.status_code == 400 and "15,000" in too_dear.json()["detail"]
    # the cap is per charge, so a yearly charge over it is refused too
    year_too_dear = owner.post("/api/billing/admin/plans", json={"code": code, "name": "Year too dear", "price_monthly": 1_000,
                                                                 "price_yearly": 120_000})
    assert year_too_dear.status_code == 400 and "yearly" in year_too_dear.json()["detail"]
    ok = owner.post("/api/billing/admin/plans", json={"code": code, "name": "Fine", "price_monthly": 12_000, "price_yearly": 12_000,
                                                      "max_clients": 3000, "is_public": False})
    assert ok.status_code == 201, ok.text
    for p in r.json()["plans"]:
        if p["yearly_available"]:
            assert p["price_yearly_with_gst"] <= 15_000
    assert by["starter"]["yearly_available"] and not by["growth"]["yearly_available"]


# ---------------------------------------------------------------- webhooks

def test_bad_signature_is_400_and_a_replayed_event_is_ignored(world):
    firm = world.firm()
    rp_id = paying(world, firm.id)
    bad = hook(world, "subscription.halted", rp_sub(rp_id, "halted", firm.id), signature="0" * 64)
    assert bad.status_code == 400
    assert world.sub(firm.id).status == "active"

    event_id = f"evt_t{secrets.token_hex(6)}"
    first = hook(world, "subscription.pending", rp_sub(rp_id, "pending", firm.id), event_id=event_id)
    assert first.status_code == 200 and first.json()["status"] == "applied"
    world.set_sub(firm.id, status="active", last_event_at=None)
    again = hook(world, "subscription.pending", rp_sub(rp_id, "pending", firm.id), event_id=event_id)
    assert again.status_code == 200 and again.json()["status"] == "duplicate"
    assert world.sub(firm.id).status == "active"  # the replay changed nothing
    with SessionLocal() as db:
        assert db.scalar(select(func.count()).select_from(WebhookEvent).where(WebhookEvent.event_id == event_id)) == 1


def test_previous_webhook_secret_is_accepted_during_rotation(world, monkeypatch):
    monkeypatch.setattr(billing_settings, "razorpay_webhook_secret", "new-secret-0123456789")
    monkeypatch.setattr(billing_settings, "razorpay_webhook_secret_previous", "old-secret-0123456789")
    firm = world.firm()
    rp_id = paying(world, firm.id)
    assert hook(world, "subscription.activated", rp_sub(rp_id, "active", firm.id), secret="old-secret-0123456789").status_code == 200
    assert hook(world, "subscription.activated", rp_sub(rp_id, "active", firm.id), secret="new-secret-0123456789").status_code == 200
    assert hook(world, "subscription.activated", rp_sub(rp_id, "active", firm.id), secret="someone-else").status_code == 400


def test_an_older_event_does_not_undo_a_newer_one(world):
    firm = world.firm()
    rp_id = paying(world, firm.id)
    now = int(time.time())
    assert hook(world, "subscription.activated", rp_sub(rp_id, "active", firm.id), created_at=now).json()["status"] == "applied"
    late = hook(world, "subscription.pending", rp_sub(rp_id, "pending", firm.id), created_at=now - 3600)
    assert late.json()["status"] == "ignored"
    assert world.sub(firm.id).status == "active"


def test_halted_makes_the_firm_read_only_and_activated_restores_it(world):
    firm, c = world.office()
    rp_id = paying(world, firm.id)
    assert new_client(c, "Before halt").status_code == 201

    assert hook(world, "subscription.halted", rp_sub(rp_id, "halted", firm.id)).status_code == 200
    blocked = new_client(c, "During halt")
    assert blocked.status_code in (402, 423), blocked.text
    assert blocked.json()["code"] == "billing_read_only"
    assert c.get("/api/clients").status_code == 200  # reading still works
    assert c.get("/api/billing").status_code == 200
    status = c.get("/api/billing/status").json()
    assert status["read_only"] and status["banner"]
    with SessionLocal() as db:  # the partners are told by email (queued as a job)
        assert db.scalar(select(func.count()).select_from(Job).where(Job.firm_id == firm.id, Job.kind == "billing.notify")) >= 1

    assert hook(world, "subscription.activated", rp_sub(rp_id, "active", firm.id)).status_code == 200
    assert new_client(c, "After restore").status_code == 201
    assert c.get("/api/billing/status").json()["read_only"] is False


def test_pending_keeps_full_access_with_a_banner(world):
    firm, c = world.office()
    rp_id = paying(world, firm.id)
    hook(world, "subscription.pending", rp_sub(rp_id, "pending", firm.id))
    status = c.get("/api/billing/status").json()
    assert status["state"] == "warning" and not status["read_only"] and "did not go through" in status["banner"]
    assert new_client(c).status_code == 201


def test_trial_that_ran_out_is_read_only_but_billing_and_sign_out_work(world):
    firm, c = world.office()
    past = datetime.now(UTC) - timedelta(days=1)
    world.set_sub(firm.id, trial_ends_at=past - timedelta(days=5), grace_until=past)
    r = new_client(c)
    assert r.status_code == 423 and "trial" in r.json()["detail"]
    assert c.get("/api/clients").status_code == 200
    # billing (to pay) is never blocked
    assert c.put("/api/billing/profile", json={"legal_name": "P21 Test LLP", "address": "1 MG Road, Pune",
                                               "state_code": "27"}).status_code == 200
    assert c.post("/api/auth/logout").status_code in (200, 204)


def test_an_unbilled_firm_is_never_blocked(world):
    firm, c = world.office()
    with SessionLocal() as db:
        db.execute(delete(Subscription).where(Subscription.firm_id == firm.id))
        db.commit()
    assert c.get("/api/billing/status").json()["billed"] is False
    assert new_client(c).status_code == 201


# ---------------------------------------------------------------- charges and invoices

def test_a_charged_event_enqueues_invoice_create_once(world):
    firm = world.firm()
    rp_id = paying(world, firm.id)
    pay_id = f"pay_t{secrets.token_hex(6)}"
    payment = {"id": pay_id, "entity": "payment", "amount": 294_800, "currency": "INR", "status": "captured",
               "method": "upi", "invoice_id": "inv_t1", "created_at": int(time.time())}
    r = hook(world, "subscription.charged", rp_sub(rp_id, "active", firm.id), payment)
    assert r.status_code == 200 and r.json()["status"] == "applied"
    hook(world, "payment.captured", None, payment)  # the same charge reported again
    with SessionLocal() as db:
        row = db.scalar(select(Payment).where(Payment.razorpay_payment_id == pay_id))
        assert row.status == "captured" and row.amount_paise == 294_800 and row.invoice_status == "queued"
        jobs = list(db.scalars(select(Job).where(Job.kind == "invoice.create", Job.firm_id == firm.id)))
        assert len(jobs) == 1
        assert jobs[0].payload["razorpay_payment_id"] == pay_id and jobs[0].id == row.invoice_job_id


def test_a_failed_charge_is_recorded_without_an_invoice(world):
    firm = world.firm()
    rp_id = paying(world, firm.id)
    pay_id = f"pay_t{secrets.token_hex(6)}"
    hook(world, "subscription.pending", rp_sub(rp_id, "pending", firm.id),
         {"id": pay_id, "entity": "payment", "amount": 100, "status": "failed", "error_description": "Declined"})
    with SessionLocal() as db:
        row = db.scalar(select(Payment).where(Payment.razorpay_payment_id == pay_id))
        assert row.status == "failed" and row.error == "Declined" and row.invoice_status == "none"
        assert not db.scalar(select(func.count()).select_from(Job).where(Job.kind == "invoice.create", Job.firm_id == firm.id))


# ---------------------------------------------------------------- reconcile

class FakeRazorpay:
    simulated = False

    def __init__(self, subs: dict, invoices: dict):
        self.subs, self.invoices = subs, invoices

    def fetch_subscription(self, rp_id):
        return self.subs[rp_id]

    def subscription_invoices(self, rp_id):
        return self.invoices.get(rp_id, [])


def test_reconcile_fixes_a_missed_webhook(world):
    firm = world.firm()
    rp_id = paying(world, firm.id)
    pay_id = f"pay_t{secrets.token_hex(6)}"
    now = int(time.time())
    fake = FakeRazorpay(
        {rp_id: rp_sub(rp_id, "halted", firm.id, current_end=now + 5 * 86400)},
        {rp_id: [{"id": "inv_t2", "subscription_id": rp_id, "payment_id": pay_id, "status": "paid", "amount": 117_900,
                  "amount_paid": 117_900, "billing_start": now - 30 * 86400, "billing_end": now, "paid_at": now - 86400}]},
    )
    with SessionLocal() as db:
        out = billing.reconcile(db, rp=fake, firm_id=firm.id)
    assert out["checked"] == 1 and out["changed"] == 1 and out["payments"] == 1
    sub = world.sub(firm.id)
    assert sub.status == "halted" and sub.reconciled_at is not None
    assert billing.access(sub)["read_only"]
    with SessionLocal() as db:
        row = db.scalar(select(Payment).where(Payment.razorpay_payment_id == pay_id))
        assert row.status == "captured" and row.invoice_status == "queued"
        assert db.scalar(select(func.count()).select_from(Job).where(Job.kind == "invoice.create", Job.firm_id == firm.id)) == 1
        again = billing.reconcile(db, rp=fake, firm_id=firm.id)  # nothing left to fix
    assert again["changed"] == 0 and again["payments"] == 0


# ---------------------------------------------------------------- limits

def test_adding_a_client_over_the_plan_limit_gets_402(world):
    firm, c = world.office()
    plan = world.plan(max_clients=2, max_arns=1, max_staff=1)
    world.set_sub(firm.id, plan_id=plan.id)
    assert new_client(c, "One").status_code == 201
    assert new_client(c, "Two").status_code == 201
    third = new_client(c, "Three")
    assert third.status_code == 402, third.text
    assert third.headers["x-plan-limit"] == "clients" and "allows 2 clients" in third.json()["detail"]
    assert c.get("/api/clients").status_code == 200  # viewing is never blocked
    with SessionLocal() as db:
        assert db.scalar(select(func.count()).select_from(Client).where(Client.firm_id == firm.id)) == 2
        with pytest.raises(limits.PlanLimitReached):
            limits.check_limit(db, firm.id, "clients")
        # the same rule holds for rows added outside a router (an import, the admin)
        db.add(Arn(firm_id=firm.id, code="ARN-21001", holder_name="P21"))
        db.commit()
        db.add(Arn(firm_id=firm.id, code="ARN-21002", holder_name="P21"))
        with pytest.raises(limits.PlanLimitReached):
            db.flush()
        db.rollback()
        db.add(User(firm_id=firm.id, email=f"p21-{uuid.uuid4().hex[:8]}@demo.test", name="Extra", role="staff",
                    password_hash="x"))
        with pytest.raises(limits.PlanLimitReached):
            db.flush()  # the partner already fills the one team login
        db.rollback()
    usage = c.get("/api/billing").json()["usage"]
    assert usage["clients"] == {"used": 2, "limit": 2, "label": "clients"}


# ---------------------------------------------------------------- the mock flow end to end

def test_mock_checkout_practice_payment_change_and_cancel(world):
    assert billing_settings.is_mock
    firm, c = world.office()
    r = c.post("/api/billing/subscribe", json={"plan_code": "starter", "cycle": "monthly"})
    assert r.status_code == 200, r.text
    checkout = r.json()["checkout"]
    assert checkout["simulated"] and checkout["subscription_id"].startswith("sub_mock")
    assert c.post("/api/billing/subscribe", json={"plan_code": "enterprise", "cycle": "monthly"}).status_code == 400

    paid = c.post("/api/billing/practice", json={"outcome": "pay"})
    assert paid.status_code == 200, paid.text
    assert "subscription.charged" in paid.json()["events"]
    view = c.get("/api/billing").json()
    assert view["subscription"]["status"] == "active" and view["subscription"]["plan"]["code"] == "starter"
    assert view["payments"][0]["status"] == "captured" and view["payments"][0]["invoice_status"] == "queued"

    up = c.post("/api/billing/change", json={"plan_code": "pro", "cycle": "monthly"})
    assert up.status_code == 200 and up.json()["done"] == "now", up.text
    assert c.get("/api/billing").json()["subscription"]["plan"]["code"] == "pro"
    down = c.post("/api/billing/change", json={"plan_code": "growth", "cycle": "monthly"})
    assert down.json()["done"] == "scheduled"
    sub = c.get("/api/billing").json()["subscription"]
    assert sub["plan"]["code"] == "pro" and sub["next_plan"]["code"] == "growth"

    cancelled = c.post("/api/billing/cancel")
    assert cancelled.status_code == 200 and cancelled.json()["done"] == "scheduled"
    assert c.get("/api/billing/status").json()["reason"] == "cancelling"

    c.post("/api/billing/practice", json={"outcome": "halt"})
    assert c.get("/api/billing/status").json()["read_only"] is True
    assert new_client(c).status_code == 423


def test_moving_to_free_during_the_trial(world):
    firm, c = world.office()
    r = c.post("/api/billing/change", json={"plan_code": "free", "cycle": "monthly"})
    assert r.status_code == 200 and r.json()["done"] == "now"
    sub = world.sub(firm.id)
    with SessionLocal() as db:
        assert db.get(Plan, sub.plan_id).code == "free"
    assert sub.status == "active" and billing.access(sub)["state"] == "full"


def test_staff_can_see_billing_but_not_change_it(world):
    firm = world.firm()
    world.user(firm, "partner")
    staff = world.login(world.user(firm, "staff"))
    assert staff.get("/api/billing").status_code == 200
    assert staff.post("/api/billing/change", json={"plan_code": "pro", "cycle": "monthly"}).status_code == 403


def test_checkout_signature_is_checked(world):
    firm, c = world.office()
    refused = c.post("/api/billing/subscribe", json={"plan_code": "growth", "cycle": "yearly"})
    assert refused.status_code == 400 and "monthly only" in refused.json()["detail"]
    checkout = c.post("/api/billing/subscribe", json={"plan_code": "starter", "cycle": "yearly"}).json()["checkout"]
    rp_id = checkout["subscription_id"]
    bad = c.post("/api/billing/checkout/verify", json={"razorpay_payment_id": "pay_x", "razorpay_subscription_id": rp_id,
                                                       "razorpay_signature": "nope"})
    assert bad.status_code == 400
    good_sig = sign(f"pay_x|{rp_id}", billing_settings.razorpay_key_secret or rzp.MOCK_WEBHOOK_SECRET)
    good = c.post("/api/billing/checkout/verify", json={"razorpay_payment_id": "pay_x", "razorpay_subscription_id": rp_id,
                                                        "razorpay_signature": good_sig})
    assert good.status_code == 200 and good.json()["status"] == "authenticated"
    sub = world.sub(firm.id)
    with SessionLocal() as db:
        assert db.get(Plan, sub.plan_id).code == "starter" and sub.cycle == "yearly"
    assert sub.razorpay_subscription_id == rp_id and sub.checkout_subscription_id is None


# ---------------------------------------------------------------- GST details

def test_gstin_format_and_checksum():
    assert gstin.is_valid("27AAPFU0939F1ZV")
    assert gstin.problem("27AAPFU0939F1ZX")  # wrong check character
    assert gstin.problem("27AAPFU0939F1Z")  # too short
    assert "Maharashtra" in gstin.problem("27AAPFU0939F1ZV", "29")


def test_billing_profile_checks_the_gstin(world):
    firm, c = world.office()
    base = {"legal_name": "P21 Wealth LLP", "address": "1 MG Road", "city": "Pune", "pincode": "411001", "state_code": "27"}
    assert c.put("/api/billing/profile", json={**base, "gstin": "27AAPFU0939F1ZX"}).status_code == 400
    assert c.put("/api/billing/profile", json={**base, "gstin": "29AAGCB7383J1Z4"}).status_code == 400  # another state
    ok = c.put("/api/billing/profile", json={**base, "gstin": "27aapfu0939f1zv"})
    assert ok.status_code == 200 and ok.json()["gstin"] == "27AAPFU0939F1ZV"
    with SessionLocal() as db:
        assert db.get(FirmBillingProfile, firm.id).state_code == "27"


# ---------------------------------------------------------------- the owner

def test_owner_overview_shows_mrr_and_partners_cannot_see_it(world, owner, partner):
    firm = world.firm()
    rp_id = paying(world, firm.id)
    with SessionLocal() as db:
        pro = plan_svc.by_code(db, "pro")
        expected = plan_svc.monthly_equivalent(pro, "monthly")
    world.set_sub(firm.id, plan_id=pro.id, cycle="monthly")
    r = owner.get("/api/billing/admin/overview")
    assert r.status_code == 200, r.text
    row = next(f for f in r.json()["firms"] if f["firm_id"] == firm.id)
    assert row["bucket"] == "paying" and row["mrr"] == expected / 100
    assert r.json()["mrr"] >= expected / 100
    assert partner.get("/api/billing/admin/overview").status_code == 403
    assert rp_id


def test_owner_can_lengthen_a_trial(world, owner):
    firm, c = world.office()
    past = datetime.now(UTC) - timedelta(days=1)
    world.set_sub(firm.id, trial_ends_at=past - timedelta(days=5), grace_until=past)
    assert new_client(c).status_code == 423
    r = owner.patch(f"/api/billing/admin/firms/{firm.id}", json={"extend_trial_days": 7})
    assert r.status_code == 200, r.text
    assert new_client(c).status_code == 201


# ---------------------------------------------------------------- opening checkout changes nothing until Razorpay confirms

def test_a_free_firm_that_abandons_checkout_keeps_full_access(world):
    firm, c = world.office()
    assert c.post("/api/billing/change", json={"plan_code": "free", "cycle": "monthly"}).json()["done"] == "now"
    checkout = c.post("/api/billing/change", json={"plan_code": "starter", "cycle": "monthly"}).json()["checkout"]
    sub = world.sub(firm.id)
    assert sub.status == "active" and sub.razorpay_subscription_id is None
    assert sub.checkout_subscription_id == checkout["subscription_id"]
    assert billing.access(sub)["state"] == "full"
    assert new_client(c).status_code == 201
    view = c.get("/api/billing").json()["subscription"]
    assert view["plan"]["code"] == "free" and view["checkout"]["plan"]["code"] == "starter"
    stopped = c.post("/api/billing/cancel")  # the agent closes the payment they started
    assert stopped.status_code == 200 and stopped.json()["done"] == "now"
    assert rzp._mock.subscriptions[checkout["subscription_id"]]["status"] == "cancelled"
    assert world.sub(firm.id).checkout_subscription_id is None and world.sub(firm.id).status == "active"


def test_an_unbilled_firm_that_abandons_checkout_stays_unbilled(world):
    firm, c = world.office()
    with SessionLocal() as db:
        limits.remove_trial(db, firm.id)
        db.commit()
    r = c.post("/api/billing/subscribe", json={"plan_code": "growth", "cycle": "monthly"})
    assert r.status_code == 200, r.text
    status = c.get("/api/billing/status").json()
    assert status["billed"] is False and status["read_only"] is False
    assert new_client(c).status_code == 201
    with SessionLocal() as db:
        assert limits.plan_of(db, firm.id) is None  # still no limits
    assert c.get("/api/billing").json()["billed"] is False
    paid = c.post("/api/billing/practice", json={"outcome": "pay"})
    assert paid.status_code == 200, paid.text
    sub = world.sub(firm.id)
    assert sub.status == "active" and sub.razorpay_subscription_id == r.json()["checkout"]["subscription_id"]
    assert c.get("/api/billing/status").json()["billed"] is True


def test_opening_checkout_again_reuses_or_replaces_the_waiting_one(world):
    firm, c = world.office()
    first = c.post("/api/billing/subscribe", json={"plan_code": "starter", "cycle": "monthly"}).json()["checkout"]
    again = c.post("/api/billing/change", json={"plan_code": "starter", "cycle": "monthly"}).json()["checkout"]  # "Pay now"
    assert again["subscription_id"] == first["subscription_id"]
    other = c.post("/api/billing/subscribe", json={"plan_code": "starter", "cycle": "yearly"}).json()["checkout"]
    assert other["subscription_id"] != first["subscription_id"]
    assert rzp._mock.subscriptions[first["subscription_id"]]["status"] == "cancelled"
    sub = world.sub(firm.id)
    assert sub.status == "trial" and sub.checkout_subscription_id == other["subscription_id"] and sub.checkout_cycle == "yearly"
    # an event about the replaced checkout binds to no firm, whatever its notes say
    late = hook(world, "subscription.activated", rp_sub(first["subscription_id"], "active", firm.id))
    assert late.json()["status"] == "ignored"
    assert world.sub(firm.id).status == "trial"


def test_a_halted_firm_stays_read_only_until_the_new_checkout_is_paid(world):
    firm, c = world.office()
    rp_id = paying(world, firm.id)
    hook(world, "subscription.halted", rp_sub(rp_id, "halted", firm.id))
    checkout = c.post("/api/billing/subscribe", json={"plan_code": "starter", "cycle": "monthly"}).json()["checkout"]
    sub = world.sub(firm.id)
    assert sub.status == "halted" and sub.razorpay_subscription_id == rp_id
    assert new_client(c).status_code == 423
    assert hook(world, "subscription.authenticated", rp_sub(checkout["subscription_id"], "authenticated", firm.id)).status_code == 200
    sub = world.sub(firm.id)
    assert sub.status == "authenticated" and sub.razorpay_subscription_id == checkout["subscription_id"]
    assert sub.checkout_subscription_id is None
    assert new_client(c).status_code == 201


class FakeRazorpayWithCancel(FakeRazorpay):
    def __init__(self, subs, invoices):
        super().__init__(subs, invoices)
        self.cancelled = []

    def cancel_subscription(self, rp_id, at_cycle_end=True):
        self.cancelled.append(rp_id)
        return {}


def test_reconcile_promotes_a_checkout_the_webhooks_missed(world):
    firm = world.firm()
    with SessionLocal() as db:
        starter = plan_svc.by_code(db, "starter")
    rp_id = f"sub_t{secrets.token_hex(6)}"
    world.set_sub(firm.id, checkout_subscription_id=rp_id, checkout_plan_id=starter.id, checkout_cycle="monthly")
    fake = FakeRazorpayWithCancel({rp_id: rp_sub(rp_id, "authenticated", firm.id, plan_id=None, current_start=None,
                                                 current_end=None, paid_count=0)}, {})
    with SessionLocal() as db:
        out = billing.reconcile(db, rp=fake, firm_id=firm.id)
    assert out["changed"] == 1 and out["errors"] == 0
    sub = world.sub(firm.id)
    assert sub.status == "authenticated" and sub.razorpay_subscription_id == rp_id and sub.plan_id == starter.id
    assert sub.checkout_subscription_id is None and fake.cancelled == []
    # a trial with a Razorpay subscription is reconciled too: the first charge the webhooks missed
    world.set_sub(firm.id, status="trial", trial_ends_at=datetime.now(UTC) - timedelta(days=10),
                  grace_until=datetime.now(UTC) - timedelta(days=7))
    fake.subs[rp_id] = rp_sub(rp_id, "active", firm.id)
    with SessionLocal() as db:
        billing.reconcile(db, rp=fake, firm_id=firm.id)
    sub = world.sub(firm.id)
    assert sub.status == "active" and not billing.access(sub)["read_only"]


def test_a_closed_checkout_is_forgotten(world):
    firm = world.firm()
    rp_id = f"sub_t{secrets.token_hex(6)}"
    world.set_sub(firm.id, checkout_subscription_id=rp_id, checkout_cycle="monthly")
    r = hook(world, "subscription.cancelled", rp_sub(rp_id, "cancelled", firm.id))
    assert r.json()["status"] == "applied"
    sub = world.sub(firm.id)
    assert sub.checkout_subscription_id is None and sub.status == "trial"


# ---------------------------------------------------------------- limits inside a registrar import

def test_a_plan_limit_in_an_import_fails_only_that_row(world):
    from app.services.rta.feed_common import ImportResult, Row, RowError, run_rows

    firm = world.firm()
    plan = world.plan(max_clients=1)
    world.set_sub(firm.id, plan_id=plan.id)
    assert issubclass(limits.PlanLimitReached, RowError)
    result = ImportResult()
    with SessionLocal() as db:
        def handle(row: Row) -> str:
            if row.cells.get("new"):
                db.add(Client(firm_id=firm.id, name=f"Import {row.number}"))
                db.flush()
                return "created"
            return "unchanged"

        run_rows(db, [Row(1, {"new": True}), Row(2, {"new": True}), Row(3, {"new": False})], handle, result)
        db.commit()
        assert db.scalar(select(func.count()).select_from(Client).where(Client.firm_id == firm.id)) == 1
    assert result.created == 1 and result.unchanged == 1
    assert len(result.errors) == 1 and "allows 1 clients" in str(result.errors[0])


def test_a_plan_limit_in_the_transaction_feed_refuses_only_that_investor(world):
    """The registrar transaction feed creates clients itself (not through run_rows): one new PAN over the
    plan's client limit refuses that investor's rows, and every other row of the file still imports."""
    import importlib.util
    import sys
    from pathlib import Path

    from sqlalchemy.orm import Session

    from app.db import engine
    from app.model_parts.broker_changes import BrokerChange
    from app.models import Scheme, Transaction
    from app.services.rta.transactions import apply_transactions

    spec = importlib.util.spec_from_file_location("rta_txn_build_billing", Path(__file__).parent / "fixtures" / "rta_txn" / "build.py")
    build = sys.modules[spec.name] = importlib.util.module_from_spec(spec)  # its dataclasses look themselves up
    spec.loader.exec_module(build)
    firm = world.firm()
    plan = world.plan(max_clients=1)
    world.set_sub(firm.id, plan_id=plan.id)
    connection = engine.connect()
    outer = connection.begin()  # the import's rows are rolled back; the firm, plan and subscription go in cleanup
    db = Session(bind=connection, join_transaction_mode="create_savepoint", expire_on_commit=False)
    try:
        db.add(Arn(firm_id=firm.id, code=build.ARN, holder_name="Test", is_primary=True))
        db.flush()
        scheme = db.scalar(select(Scheme).where(Scheme.amc_id.is_not(None)).order_by(Scheme.id).limit(1))

        def run(*rows):
            return apply_transactions(db, firm.id, "CAMS", build.cams(*rows), lambda ref: scheme, (build.ARN,),
                                      today=datetime(2026, 11, 30).date())

        def investor_b(**kw):  # a second investor, in a folio of their own
            return dict(folio="7777777/11", pan=build.PAN_B, name="Test Investor B", **kw)

        day1 = run(build.cams_row("A1", "301", "02-JAN-2026", "P", "Purchase", "10.0000", "100.00", "10.0000"))
        assert (day1.imported, day1.errors, day1.new_clients) == (1, 0, 1)
        day2_rows = (
            build.cams_row("A2", "302", "02-FEB-2026", "SIN", "Systematic Investment", "5.0000", "50.00", "10.0000"),
            build.cams_row("B1", "303", "03-FEB-2026", "P", "Purchase", "5.0000", "50.00", "10.0000", **investor_b()),
            build.cams_row("B2", "304", "04-FEB-2026", "SIN", "Systematic Investment", "5.0000", "50.00", "10.0000",
                           **investor_b(balance="10.0000")),
            build.cams_row("B3", "305", "05-FEB-2026", "TICOB", "Transfer In - Change of Broker", "3.0000", "30.00",
                           "10.0000", **investor_b(other="ARN-555555")),
            # an outgoing change of broker looks the investor up without creating one: still refused, with the plan's word
            build.cams_row("B4", "306", "06-FEB-2026", "TOCOB", "Transfer Out - Change of Broker", "2.0000", "20.00",
                           "10.0000", **investor_b(other="ARN-555555")),
        )
        day2 = run(*day2_rows)  # no PlanLimitReached: the upload is not failed as a whole
        assert (day2.imported, day2.errors, day2.new_clients, day2.broker_changes) == (1, 4, 0, 0)
        refused = [e["message"] for e in day2.log if e["level"] == "error"]
        assert len(refused) == 4 and all(m and "allows 1 clients" in m for m in refused), refused
        assert db.scalar(select(func.count()).select_from(Client).where(Client.firm_id == firm.id)) == 1
        assert db.scalar(select(func.count()).select_from(Transaction).where(Transaction.firm_id == firm.id)) == 2  # A1, A2
        assert db.scalar(select(func.count()).select_from(BrokerChange).where(BrokerChange.firm_id == firm.id)) == 0
        # after an upgrade the same cumulative file brings the investor in, broker change included
        db.execute(Plan.__table__.update().where(Plan.id == plan.id).values(max_clients=5))
        again = run(*day2_rows)
        assert (again.duplicates, again.imported, again.errors, again.new_clients, again.broker_changes) == (1, 2, 0, 1, 2)
    finally:
        db.close()
        outer.rollback()
        connection.close()


# ---------------------------------------------------------------- the built-in secret is for a developer's machine only

def test_mock_signing_and_practice_are_off_outside_dev(world, monkeypatch):
    firm, c = world.office()
    checkout = c.post("/api/billing/subscribe", json={"plan_code": "starter", "cycle": "monthly"}).json()["checkout"]
    monkeypatch.setattr(billing_settings, "env", "staging")
    monkeypatch.setattr(billing_settings, "razorpay_webhook_secret", "")
    monkeypatch.setattr(billing_settings, "razorpay_key_secret", "")
    assert billing_settings.is_mock and billing_settings.webhook_secrets() == []
    forged = hook(world, "subscription.activated", rp_sub(checkout["subscription_id"], "active", firm.id),
                  secret=rzp.MOCK_WEBHOOK_SECRET)
    assert forged.status_code == 400
    assert c.post("/api/billing/practice", json={"outcome": "pay"}).status_code == 404
    sig = sign(f"pay_x|{checkout['subscription_id']}", rzp.MOCK_WEBHOOK_SECRET)
    assert c.post("/api/billing/checkout/verify", json={"razorpay_payment_id": "pay_x", "razorpay_signature": sig,
                                                        "razorpay_subscription_id": checkout["subscription_id"]}).status_code == 400
    assert world.sub(firm.id).status == "trial"
    assert any("mock" in p for p in billing_settings.problems("prod"))
    assert any("RAZORPAY_WEBHOOK_SECRET" in p for p in billing_settings.problems("staging"))
    monkeypatch.setattr(billing_settings, "razorpay_webhook_secret", "s" * 8 + secrets.token_hex(8))
    assert billing_settings.problems("staging") == []


def test_the_automatic_trial_can_be_turned_off_and_removed(world, monkeypatch):
    monkeypatch.setattr(billing_settings, "billing_auto_trial", False)
    assert world.sub(world.firm().id) is None
    monkeypatch.setattr(billing_settings, "billing_auto_trial", True)
    firm = world.firm()
    assert world.sub(firm.id) is not None
    with SessionLocal() as db:
        limits.remove_trial(db, firm.id)
        db.commit()
    assert world.sub(firm.id) is None


def test_a_late_captured_payment_never_undoes_a_refund():
    """The hourly reconcile reads a payment as 'captured' again; the refund we know of stays."""
    with SessionLocal() as db:
        firm = Firm(name=f"Refund Keep {secrets.token_hex(3)}")
        db.add(firm)
        db.flush()
        pay_id = f"pay_{secrets.token_hex(6)}"
        billing.record_payment(db, firm.id, None, {"id": pay_id, "amount": 35400, "currency": "INR",
                                                   "status": "refunded", "amount_refunded": 35400})
        db.flush()
        billing.record_payment(db, firm.id, None, {"id": pay_id, "amount": 35400, "currency": "INR", "status": "captured"})
        db.flush()
        row = db.scalar(select(Payment).where(Payment.razorpay_payment_id == pay_id))
        assert row.status == "refunded" and row.raw["amount_refunded"] == 35400
        db.rollback()


# ---------------------------------------------------------------- plan moves must fit the firm (C-billing)

def _set_plan(plan_id: int, **values) -> None:
    with SessionLocal() as db:
        plan = db.get(Plan, plan_id)
        for k, v in values.items():
            setattr(plan, k, v)
        db.commit()


def _free_plan(w: World, **limits_) -> Plan:
    plan = w.plan(**limits_)
    _set_plan(plan.id, price_monthly_paise=0, price_yearly_paise=0)
    return plan


def test_a_plan_the_firm_is_already_over_is_refused(world):
    """Priced by clients: a firm on a 500-client trial with 3 clients cannot choose a 2-client plan,
    paid or free, nor schedule a downgrade to one while paying."""
    firm, c = world.office()
    ids = [new_client(c, f"Fit {i}").json()["id"] for i in range(3)]
    small = world.plan(max_clients=2)
    free = _free_plan(world, max_clients=2)
    before = world.sub(firm.id)

    r = c.post("/api/billing/subscribe", json={"plan_code": small.code, "cycle": "monthly"})
    assert r.status_code == 409 and "3 clients (2 allowed)" in r.json()["detail"], r.text
    r = c.post("/api/billing/change", json={"plan_code": free.code, "cycle": "monthly"})
    assert r.status_code == 409 and "3 clients (2 allowed)" in r.json()["detail"], r.text
    after = world.sub(firm.id)
    assert (after.status, after.plan_id, after.checkout_subscription_id) == (before.status, before.plan_id, None)

    paying(world, firm.id)
    r = c.post("/api/billing/change", json={"plan_code": small.code, "cycle": "monthly"})
    assert r.status_code == 409, r.text
    assert world.sub(firm.id).next_plan_id is None

    world.set_sub(firm.id, razorpay_subscription_id=None, status="trial",
                  trial_ends_at=datetime.now(UTC) + timedelta(days=5))
    assert c.delete(f"/api/clients/{ids[0]}").status_code == 204
    r = c.post("/api/billing/change", json={"plan_code": free.code, "cycle": "monthly"})
    assert r.status_code == 200 and r.json()["done"] == "now", r.text


def test_a_scheduled_move_to_free_over_its_limits_gets_grace_then_read_only(world):
    firm, c = world.office()
    free = _free_plan(world, max_clients=1)
    rp_id = paying(world, firm.id)
    world.set_sub(firm.id, next_plan_id=free.id, next_cycle="monthly", cancel_at_period_end=True)
    ids = [new_client(c, f"Grew {i}").json()["id"] for i in range(2)]  # grew after scheduling the move

    assert hook(world, "subscription.cancelled", rp_sub(rp_id, "cancelled", firm.id)).json()["status"] == "applied"
    sub = world.sub(firm.id)
    assert sub.plan_id == free.id and sub.status == "active" and sub.razorpay_subscription_id is None
    days = (sub.grace_until - datetime.now(UTC)).total_seconds() / 86400
    assert abs(days - billing_settings.billing_grace_days) < 0.1
    status = c.get("/api/billing/status").json()
    assert status["state"] == "warning" and status["reason"] == "over_limit" and not status["read_only"]
    assert "2 clients (1 allowed)" in status["banner"]
    assert new_client(c, "Over").status_code == 402

    world.set_sub(firm.id, grace_until=datetime.now(UTC) - timedelta(minutes=1))
    blocked = c.post("/api/billing/profile", json={})  # billing stays open (405/422, never 423)
    assert blocked.status_code != 423
    r = c.patch(f"/api/clients/{ids[1]}", json={"name": "Renamed"})
    assert r.status_code == 423 and r.json()["code"] == "billing_read_only" and r.json()["reason"] == "over_limit"
    assert c.get("/api/clients").status_code == 200
    assert c.get("/api/billing/status").json()["read_only"] is True
    assert c.get("/api/billing").json()["access"]["reason"] == "over_limit"

    assert c.delete(f"/api/clients/{ids[0]}").status_code == 204  # removing the extra is allowed, and lifts it
    status = c.get("/api/billing/status").json()
    assert status["read_only"] is False and status["reason"] != "over_limit"
    assert c.patch(f"/api/clients/{ids[1]}", json={"name": "Renamed"}).status_code == 200


def test_a_paid_downgrade_taking_effect_over_its_limits_gets_grace(world):
    firm, c = world.office()
    small = world.plan(max_clients=1)
    rp_plan = f"plan_t{secrets.token_hex(5)}"
    _set_plan(small.id, razorpay_plan_monthly=rp_plan)
    rp_id = paying(world, firm.id)
    world.set_sub(firm.id, next_plan_id=small.id, next_cycle="monthly")
    ids = [new_client(c, f"Paid {i}").json()["id"] for i in range(2)]

    assert hook(world, "subscription.charged", rp_sub(rp_id, "active", firm.id, plan_id=rp_plan)).status_code == 200
    sub = world.sub(firm.id)
    assert sub.plan_id == small.id and sub.next_plan_id is None and sub.grace_until is not None
    first_grace = sub.grace_until
    assert c.get("/api/billing/status").json()["reason"] == "over_limit"

    hook(world, "subscription.charged", rp_sub(rp_id, "active", firm.id, plan_id=rp_plan))
    assert world.sub(firm.id).grace_until == first_grace  # the next event does not restart the grace

    assert c.delete(f"/api/clients/{ids[0]}").status_code == 204
    hook(world, "subscription.charged", rp_sub(rp_id, "active", firm.id, plan_id=rp_plan))
    assert world.sub(firm.id).grace_until is None
    assert c.get("/api/billing/status").json()["state"] == "full"


def test_switching_a_login_back_on_counts_against_the_plan(world):
    """Switching logins off to fit a smaller plan and on again afterwards does not get round the limit."""
    firm = world.firm()
    world.user(firm)  # the partner fills the one team login
    plan = world.plan(max_staff=1)
    world.set_sub(firm.id, plan_id=plan.id)
    email = f"p21-{uuid.uuid4().hex[:10]}@demo.test"
    world.emails.append(email)
    with SessionLocal() as db:
        db.add(User(firm_id=firm.id, email=email, name="Off", role="staff", password_hash="x", is_active=False))
        db.commit()  # a login that is off takes no room
        staff = db.scalar(select(User).where(User.email == email))
        staff.is_active = True
        with pytest.raises(limits.PlanLimitReached):
            db.flush()
        db.rollback()
    with SessionLocal() as db:
        assert db.scalar(select(User.is_active).where(User.email == email)) is False


def test_an_over_limit_firm_may_still_remove_and_switch_logins_off():
    from app.middleware.plan_state import may_trim

    assert may_trim("DELETE", "/api/clients/5")
    assert may_trim("PATCH", "/api/settings/team/9") and may_trim("PATCH", "/api/settings/investor-logins/9")
    assert not may_trim("POST", "/api/clients") and not may_trim("PATCH", "/api/clients/5")


# ---------------------------------------------------------------- shrinking to fit, and the end of an over-limit episode (R3)

def test_a_read_only_firm_may_shrink_to_fit_free(world):
    """A trial that ended a month ago, with 2 clients and a 1-client Free plan: it may remove a client
    and switch logins off (nothing else), then move to Free."""
    firm, c = world.office()
    free = _free_plan(world, max_clients=1)
    ids = [new_client(c, f"Ended {i}").json()["id"] for i in range(2)]
    staff = world.user(firm, "staff")
    long_ago = datetime.now(UTC) - timedelta(days=30)
    world.set_sub(firm.id, trial_ends_at=long_ago, grace_until=long_ago + timedelta(days=billing_settings.billing_grace_days))
    assert c.get("/api/billing/status").json()["reason"] == "trial_ended"

    r = c.post("/api/billing/change", json={"plan_code": free.code, "cycle": "monthly"})
    assert r.status_code == 409 and "2 clients (1 allowed)" in r.json()["detail"], r.text
    r = c.patch(f"/api/clients/{ids[1]}", json={"name": "Renamed"})
    assert r.status_code == 423 and r.json()["reason"] == "trial_ended"
    assert new_client(c, "More").status_code == 423

    # logins: switching off goes through, anything else about them is still read-only
    assert c.patch(f"/api/settings/team/{staff.id}", json={"role": "partner"}).status_code == 423
    assert c.patch(f"/api/settings/team/{staff.id}", json={"is_active": False}).status_code == 200
    assert c.patch(f"/api/settings/team/{staff.id}", json={"is_active": True}).status_code == 423

    assert c.delete(f"/api/clients/{ids[0]}").status_code == 204
    r = c.post("/api/billing/change", json={"plan_code": free.code, "cycle": "monthly"})
    assert r.status_code == 200 and r.json()["done"] == "now", r.text
    assert c.get("/api/billing/status").json()["state"] == "full"
    assert c.patch(f"/api/clients/{ids[1]}", json={"name": "Renamed"}).status_code == 200


def test_a_spent_over_limit_grace_is_cleared_once_the_firm_fits(world):
    """A Free firm gets no Razorpay events: the grace of an episode that ended must not stay, or a later
    cut to Free's limits would lock the firm at once."""
    firm, c = world.office()
    free = _free_plan(world, max_clients=3, max_staff=1)
    staff = world.user(firm, "staff")  # the partner and this one: 2 team logins on a 1-login plan
    ids = [new_client(c, f"Free {i}").json()["id"] for i in range(2)]
    past = datetime.now(UTC) - timedelta(minutes=1)
    world.set_sub(firm.id, plan_id=free.id, status="active", trial_ends_at=None, grace_until=past)
    state = c.get("/api/billing/status").json()
    assert state["read_only"] and state["reason"] == "over_limit"
    assert state["over"] == [{"resource": "staff", "noun": "team logins", "used": 2, "limit": 1}]

    # switching the extra login off ends the episode in the same request
    assert c.patch(f"/api/settings/team/{staff.id}", json={"is_active": False}).status_code == 200
    assert world.sub(firm.id).grace_until is None

    # over again on clients; removing one clears the grace (the flush listener)
    _set_plan(free.id, max_clients=1)
    world.set_sub(firm.id, grace_until=past)
    assert c.get("/api/billing/status").json()["reason"] == "over_limit"
    assert c.delete(f"/api/clients/{ids[0]}").status_code == 204
    assert world.sub(firm.id).grace_until is None

    # the owner raises the limits instead: the firm's next write clears the spent grace
    _set_plan(free.id, max_clients=5)
    assert new_client(c, "Free 3").status_code in (200, 201)
    _set_plan(free.id, max_clients=1)
    world.set_sub(firm.id, grace_until=past)
    assert c.get("/api/billing/status").json()["read_only"] is True
    _set_plan(free.id, max_clients=5)
    assert c.patch(f"/api/clients/{ids[1]}", json={"name": "Renamed"}).status_code == 200
    assert world.sub(firm.id).grace_until is None

    # a later cut to Free's limits then does not lock the firm: it only cannot add more
    _set_plan(free.id, max_clients=1)
    status = c.get("/api/billing/status").json()
    assert status["state"] == "full" and not status["read_only"]
    assert c.patch(f"/api/clients/{ids[1]}", json={"name": "Again"}).status_code == 200
    assert new_client(c, "Over").status_code == 402


def _grown_checkout(w: World) -> tuple[Firm, TestClient, Plan, str]:
    """Checkout opened for a 1-client plan while the firm had none; it grew to 2 before paying."""
    firm, c = w.office()
    small = w.plan(max_clients=1)
    checkout = c.post("/api/billing/subscribe", json={"plan_code": small.code, "cycle": "monthly"})
    assert checkout.status_code == 200, checkout.text
    for i in range(2):
        assert new_client(c, f"Grew {i}").status_code in (200, 201)
    return firm, c, small, checkout.json()["checkout"]["subscription_id"]


def _assert_over_limit_grace(w: World, firm: Firm, c: TestClient, plan: Plan, rp_id: str) -> None:
    sub = w.sub(firm.id)
    assert sub.plan_id == plan.id and sub.razorpay_subscription_id == rp_id and sub.checkout_subscription_id is None
    days = (sub.grace_until - datetime.now(UTC)).total_seconds() / 86400
    assert abs(days - billing_settings.billing_grace_days) < 0.1
    status = c.get("/api/billing/status").json()
    assert status["reason"] == "over_limit" and status["state"] == "warning" and not status["read_only"]
    assert status["over"] == [{"resource": "clients", "noun": "clients", "used": 2, "limit": 1}]


def test_a_checkout_confirmed_by_webhook_over_the_limits_gets_grace(world):
    firm, c, small, rp_id = _grown_checkout(world)
    r = hook(world, "subscription.authenticated", rp_sub(rp_id, "authenticated", firm.id))
    assert r.status_code == 200 and r.json()["status"] == "applied", r.text
    _assert_over_limit_grace(world, firm, c, small, rp_id)


def test_a_checkout_confirmed_by_its_signed_handler_over_the_limits_gets_grace(world):
    firm, c, small, rp_id = _grown_checkout(world)
    sig = sign(f"pay_x|{rp_id}", billing_settings.razorpay_key_secret or rzp.MOCK_WEBHOOK_SECRET)
    r = c.post("/api/billing/checkout/verify", json={"razorpay_payment_id": "pay_x", "razorpay_subscription_id": rp_id,
                                                     "razorpay_signature": sig})
    assert r.status_code == 200 and r.json()["status"] == "authenticated", r.text
    _assert_over_limit_grace(world, firm, c, small, rp_id)


def test_only_switching_off_is_let_through_for_logins_of_a_read_only_firm(world):
    firm, c = world.office()
    staff = world.user(firm, "staff")
    world.set_sub(firm.id, status="cancelled", grace_until=datetime.now(UTC) - timedelta(minutes=1))
    assert c.patch(f"/api/settings/team/{staff.id}", json={"name": "New name"}).status_code == 423
    assert c.patch(f"/api/settings/team/{staff.id}", json={"is_active": False, "role": "partner"}).status_code == 423
    assert c.patch(f"/api/settings/team/{staff.id}", json={"is_active": False}).status_code == 200
    investor = world.user(firm, "client")
    assert c.patch(f"/api/settings/investor-logins/{investor.id}", json={"is_active": False}).status_code == 200
    assert c.patch(f"/api/settings/investor-logins/{investor.id}", json={"is_active": True}).status_code == 423
    world.set_sub(firm.id, status="active", grace_until=None)
    assert c.patch(f"/api/settings/investor-logins/{investor.id}", json={"is_active": True}).status_code == 200
