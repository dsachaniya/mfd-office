"""Self-serve agent signup (P32): apply, verify, upload the ARN card, the owner approves or rejects,
first sign-in with a trial; duplicate ARNs, the per-IP throttle and the onboarding checklist."""

from __future__ import annotations

import contextlib
import re
import secrets
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, select

from app.db import SessionLocal
from app.integrations import filestore
from app.integrations.storage import StorageError
from app.main import app
from app.model_parts.billing import Subscription
from app.model_parts.consent import Consent
from app.model_parts.files import StoredFile
from app.model_parts.jobs import Job
from app.model_parts.mail import MailOutbox
from app.model_parts.signup import SignupApplication, SignupAttempt
from app.models import Arn, Firm, User
from app.services import signup as svc

PASSWORD = "Quiet-harbour-lamp-91"
PDF = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n" + secrets.token_bytes(16)
VERIFY_LINK = re.compile(r"/signup/verify\?token=([A-Za-z0-9_-]{20,})")


class World:
    def __init__(self):
        self.tag = secrets.token_hex(4)
        self.emails: list[str] = []
        with SessionLocal() as db:
            self.mark = db.scalar(select(MailOutbox.id).order_by(MailOutbox.id.desc()).limit(1)) or 0
            self.job_mark = db.scalar(select(Job.id).order_by(Job.id.desc()).limit(1)) or 0

    def email(self, who: str = "a") -> str:
        e = f"signup-{who}-{self.tag}@signup.test"
        self.emails.append(e)
        return e

    def form(self, **over) -> dict:
        body = {
            "firm_name": f"Signup Test Wealth {self.tag}", "name": "Asha Rao", "email": self.email(secrets.token_hex(2)),
            "mobile": "+91 98200 12345", "state_code": "27", "gstin": None,
            "arn": f"ARN-9{secrets.randbelow(10 ** 6):06d}", "arn_valid_till": (date.today() + timedelta(days=700)).isoformat(),
            "euin": "E123456", "password": PASSWORD, "accept_terms": True,
        }
        body.update(over)
        if "email" in over:
            self.emails.append(over["email"].strip().lower())
        return body

    def outbox(self, to: str) -> list[MailOutbox]:
        with SessionLocal() as db:
            return list(db.scalars(select(MailOutbox).where(MailOutbox.to_address == to.lower(), MailOutbox.id > self.mark)
                                   .order_by(MailOutbox.id)))

    def verify_token(self, to: str) -> str:
        for row in reversed(self.outbox(to)):
            if m := VERIFY_LINK.search(row.text or ""):
                assert m.group(1) in (row.html or "")
                return m.group(1)
        raise AssertionError(f"no verify link emailed to {to}")

    def cleanup(self):
        with SessionLocal() as db:
            firm_ids = list(db.scalars(select(User.firm_id).where(User.email.in_(self.emails))))
            files = list(db.scalars(select(StoredFile).where(StoredFile.firm_id.in_(firm_ids)))) if firm_ids else []
            outbox = list(db.scalars(select(MailOutbox.id).where(MailOutbox.id > self.mark, (
                MailOutbox.to_address.in_(self.emails) | MailOutbox.subject.contains(self.tag)))))
            if outbox:
                for job in db.scalars(select(Job).where(Job.id > self.job_mark, Job.kind == "mail.send")):
                    if set((job.payload or {}).get("ids") or []) & set(outbox):
                        db.delete(job)
                db.execute(delete(MailOutbox).where(MailOutbox.id.in_(outbox)))
            if firm_ids:
                db.execute(delete(Firm).where(Firm.id.in_(firm_ids)))
            db.execute(delete(SignupAttempt).where(SignupAttempt.ip_hash == svc.ip_hash("testclient")))
            db.commit()
        for f in files:
            with contextlib.suppress(StorageError, OSError):
                filestore.get_storage(f.backend).delete(f.storage_key)


@pytest.fixture
def world(monkeypatch):
    monkeypatch.setattr(svc.signup_settings, "per_ip_hour", 1000)
    monkeypatch.setattr(svc.signup_settings, "per_ip_day", 1000)
    monkeypatch.setattr(svc.signup_settings, "turnstile_mode", "off")
    w = World()
    with SessionLocal() as db:
        db.execute(delete(SignupAttempt).where(SignupAttempt.ip_hash == svc.ip_hash("testclient")))
        db.commit()
    yield w
    w.cleanup()


def apply(form: dict) -> TestClient:
    c = TestClient(app)
    r = c.post("/api/signup", json=form)
    assert r.status_code == 201, r.text
    assert r.json()["status"] == "email_sent"
    return c


def verify_and_upload(w: World, form: dict) -> dict:
    c = TestClient(app)
    r = c.post("/api/signup/verify", json={"token": w.verify_token(form["email"])})
    assert r.status_code == 200, r.text
    token = r.json()["upload_token"]
    assert r.json()["status"] == "verified"
    r = c.post("/api/signup/arn-card", headers={"X-Signup-Token": token},
               files={"file": ("arn-card.pdf", PDF, "application/pdf")})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "pending_review"
    return {"token": token}


def app_id_for(email: str) -> int:
    with SessionLocal() as db:
        user = db.scalar(select(User).where(User.email == email.lower()))
        return db.scalar(select(SignupApplication.id).where(SignupApplication.user_id == user.id))


def login(email: str) -> TestClient:
    c = TestClient(app)
    c.post("/api/auth/login", json={"email": email, "password": PASSWORD})
    return c


# ---------------------------------------------------------------- the whole way through

def test_signup_verify_upload_approve_and_first_sign_in(world, owner):
    form = world.form(gstin=None)
    apply(form)

    with SessionLocal() as db:
        user = db.scalar(select(User).where(User.email == form["email"]))
        firm = db.get(Firm, user.firm_id)
        assert (firm.status, firm.is_active, user.role) == ("pending_review", False, "partner")
        assert user.email_verified_at is None
        arn = db.scalar(select(Arn).where(Arn.firm_id == firm.id))
        assert (arn.code, arn.euin, arn.is_primary) == (form["arn"], "E123456", True)
        terms = {c.purpose for c in db.scalars(select(Consent).where(Consent.firm_id == firm.id, Consent.subject_type == "user"))}
        assert terms == {"terms", "dpa"}  # the Terms and DPA are recorded through consent
        assert db.scalar(select(SignupApplication.mobile).where(SignupApplication.firm_id == firm.id)) == "9820012345"

    # no sign-in before approval
    r = TestClient(app).post("/api/auth/login", json={"email": form["email"], "password": PASSWORD})
    assert r.status_code in (401, 403)

    # verify, then the ARN card
    verify_and_upload(world, form)
    with SessionLocal() as db:
        user = db.scalar(select(User).where(User.email == form["email"]))
        assert user.email_verified_at is not None
    owner_mail = [m for m in world.outbox(next(iter(_owner_emails())))
                  if world.tag in m.subject]
    assert owner_mail, "the owners hear about a new application"

    # the owner's queue
    r = owner.get("/api/admin/approvals")
    assert r.status_code == 200, r.text
    mine = [a for a in r.json()["applications"] if a["email"] == form["email"]]
    assert len(mine) == 1 and mine[0]["status"] == "pending_review" and mine[0]["card"]["content_type"] == "application/pdf"
    app_id = mine[0]["id"]
    detail = owner.get(f"/api/admin/approvals/{app_id}").json()
    assert detail["arn"] == form["arn"] and detail["amfi_search_url"].startswith("https://")
    assert detail["state"] == "Maharashtra" and detail["email_verified"] is True
    card = owner.get(f"/api/admin/approvals/{app_id}/arn-card")
    assert card.status_code == 200 and card.content == PDF and card.headers["content-type"] == "application/pdf"

    r = owner.post(f"/api/admin/approvals/{app_id}/approve")
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "approved"
    assert any("open" in m.subject for m in world.outbox(form["email"]))

    # first sign-in, with an active trial
    c = TestClient(app)
    r = c.post("/api/auth/login", json={"email": form["email"], "password": PASSWORD})
    assert r.status_code == 200, r.text
    assert r.json()["role"] == "partner"
    status = c.get("/api/billing/status").json()
    assert status["billed"] is True and status["status"] == "trial" and status["read_only"] is False
    with SessionLocal() as db:
        firm = db.get(Firm, r.json()["firm"]["id"])
        assert (firm.status, firm.is_active) == ("active", True)
        sub = db.scalar(select(Subscription).where(Subscription.firm_id == firm.id))
        assert sub.status == "trial" and sub.trial_ends_at.date() > date.today()

    # the onboarding checklist
    r = c.get("/api/onboarding")
    assert r.status_code == 200, r.text
    items = {i["key"]: i for i in r.json()["items"]}
    assert set(items) == set(svc.ONBOARDING)
    assert items["arns"]["done"] is True and items["first_upload"]["done"] is False
    assert r.json()["trial_ends_at"]
    r = c.put("/api/onboarding/invite_staff/skip")
    assert {i["key"]: i for i in r.json()["items"]}["invite_staff"]["skipped"] is True
    r = c.delete("/api/onboarding/invite_staff/skip")
    assert {i["key"]: i for i in r.json()["items"]}["invite_staff"]["skipped"] is False

    # a decided application cannot be decided again
    assert owner.post(f"/api/admin/approvals/{app_id}/reject", json={"reason": "Changed my mind"}).status_code == 409


def _owner_emails() -> list[str]:
    with SessionLocal() as db:
        return list(db.scalars(select(User.email).where(User.role == "owner", User.is_active.is_(True))))


# ---------------------------------------------------------------- the ARN is on the platform once

def test_duplicate_arn_is_refused(world):
    form = world.form()
    apply(form)
    again = world.form(arn=form["arn"].replace("ARN-", "arn "))  # the same ARN, written differently
    r = TestClient(app).post("/api/signup", json=again)
    assert r.status_code == 409 and "already registered" in r.json()["detail"]

    # an ARN another firm already holds
    with SessionLocal() as db:
        taken = db.scalar(select(Arn.code).where(Arn.code.like("ARN-%")).order_by(Arn.id).limit(1))
    if taken:
        r = TestClient(app).post("/api/signup", json=world.form(arn=taken))
        assert r.status_code == 409

    # the same email twice
    r = TestClient(app).post("/api/signup", json=world.form(email=form["email"]))
    assert r.status_code == 409 and "already exists" in r.json()["detail"]


# ---------------------------------------------------------------- rejection

def test_rejected_applicant_is_emailed_and_cannot_sign_in(world, owner):
    form = world.form()
    apply(form)
    verify_and_upload(world, form)
    app_id = app_id_for(form["email"])

    assert owner.post(f"/api/admin/approvals/{app_id}/reject", json={"reason": "x"}).status_code == 400
    r = owner.post(f"/api/admin/approvals/{app_id}/reject", json={"reason": "The ARN card is not readable."})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "rejected"

    mail = [m for m in world.outbox(form["email"]) if "not approved" in m.subject]
    assert len(mail) == 1 and "The ARN card is not readable." in mail[0].text

    r = TestClient(app).post("/api/auth/login", json={"email": form["email"], "password": PASSWORD})
    assert r.status_code in (401, 403)
    r = TestClient(app).post("/api/signup/resume", json={"email": form["email"], "password": PASSWORD})
    assert r.status_code == 200 and r.json()["status"] == "rejected" and r.json()["upload_token"] is None
    assert r.json()["reject_reason"] == "The ARN card is not readable."
    assert owner.post(f"/api/admin/approvals/{app_id}/approve").status_code == 409

    # the ARN is freed for its real holder; the rejected email cannot apply again on its own
    r = TestClient(app).post("/api/signup", json=world.form(arn=form["arn"]))
    assert r.status_code == 201, r.text
    r = TestClient(app).post("/api/signup", json=world.form(email=form["email"]))
    assert r.status_code == 409 and "not approved" in r.json()["detail"]


# ---------------------------------------------------------------- throttle and checks

def test_signup_is_throttled_per_ip(world, monkeypatch):
    monkeypatch.setattr(svc.signup_settings, "per_ip_hour", 2)
    for _ in range(2):
        apply(world.form())
    r = TestClient(app).post("/api/signup", json=world.form())
    assert r.status_code == 429 and r.headers.get("retry-after")

    # resume: wrong passwords from one address are limited too
    monkeypatch.setattr(svc.signup_settings, "resume_per_ip_hour", 2)
    for _ in range(2):
        r = TestClient(app).post("/api/signup/resume", json={"email": "nobody@signup.test", "password": "wrong-password-1"})
        assert r.status_code == 400
    r = TestClient(app).post("/api/signup/resume", json={"email": "nobody@signup.test", "password": "wrong-password-1"})
    assert r.status_code == 429


def test_form_checks(world):
    c = TestClient(app)
    cases = [
        ({"arn": "12-345"}, "ARN"),
        ({"accept_terms": False}, "Terms"),
        ({"arn_valid_till": (date.today() - timedelta(days=1)).isoformat()}, "expired"),
        ({"mobile": "12345"}, "mobile"),
        ({"euin": "X1"}, "EUIN"),
        ({"state_code": "99"}, "state"),
        ({"gstin": "27AAAAA0000A1Z0"}, "GSTIN"),
        ({"password": "short"}, "characters"),
    ]
    for over, word in cases:
        r = c.post("/api/signup", json=world.form(**over))
        assert r.status_code == 400, (over, r.text)
        assert word.lower() in r.json()["detail"].lower(), (over, r.json())
    # nothing was counted against the address for forms that were not well formed
    with SessionLocal() as db:
        assert not db.scalar(select(SignupAttempt.id).where(SignupAttempt.ip_hash == svc.ip_hash("testclient")).limit(1))


def test_turnstile_mock(world, monkeypatch):
    monkeypatch.setattr(svc.signup_settings, "turnstile_mode", "mock")
    assert TestClient(app).get("/api/signup/config").json()["turnstile"]["simulated"] is True
    r = TestClient(app).post("/api/signup", json={**world.form(), "turnstile_token": "fail"})
    assert r.status_code == 400
    r = TestClient(app).post("/api/signup", json={**world.form(), "turnstile_token": None})
    assert r.status_code == 400
    r = TestClient(app).post("/api/signup", json={**world.form(), "turnstile_token": "simulated-pass"})
    assert r.status_code == 201, r.text


def test_upload_needs_the_token_and_a_card(world):
    form = world.form()
    apply(form)
    c = TestClient(app)
    r = c.post("/api/signup/arn-card", files={"file": ("card.pdf", PDF, "application/pdf")})
    assert r.status_code == 403
    r = c.post("/api/signup/arn-card", headers={"X-Signup-Token": "nope"}, files={"file": ("card.pdf", PDF, "application/pdf")})
    assert r.status_code == 403

    token = c.post("/api/signup/verify", json={"token": world.verify_token(form["email"])}).json()["upload_token"]
    # the link works once
    r = c.post("/api/signup/verify", json={"token": world.verify_token(form["email"])})
    assert r.status_code == 400 and "already been used" in r.json()["detail"]
    r = c.post("/api/signup/arn-card", headers={"X-Signup-Token": token}, files={"file": ("card.txt", b"hello there", "text/plain")})
    assert r.status_code == 415
    assert c.get("/api/signup/application", headers={"X-Signup-Token": token}).json()["status"] == "verified"

    # coming back later with the email and password gives a new token
    r = c.post("/api/signup/resume", json={"email": form["email"], "password": PASSWORD})
    assert r.status_code == 200 and r.json()["status"] == "verified" and r.json()["upload_token"]
    assert c.get("/api/signup/application", headers={"X-Signup-Token": token}).status_code == 403  # the old one stops
    r = c.post("/api/signup/arn-card", headers={"X-Signup-Token": r.json()["upload_token"]},
               files={"file": ("card.pdf", PDF, "application/pdf")})
    assert r.status_code == 200 and r.json()["status"] == "pending_review" and r.json()["card_name"] == "card.pdf"


def test_only_the_owner_reviews(world, partner):
    assert partner.get("/api/admin/approvals").status_code == 403
    assert TestClient(app).get("/api/admin/approvals").status_code == 401
    form = world.form()
    apply(form)
    app_id = app_id_for(form["email"])
    assert partner.post(f"/api/admin/approvals/{app_id}/approve").status_code == 403


def test_cannot_approve_before_the_card(world, owner):
    form = world.form()
    apply(form)
    app_id = app_id_for(form["email"])
    r = owner.post(f"/api/admin/approvals/{app_id}/approve")
    assert r.status_code == 409
    listed = owner.get("/api/admin/approvals", params={"status": "unfinished"}).json()
    assert any(a["id"] == app_id for a in listed["applications"])


def test_stale_unverified_application_gives_way(world):
    form = world.form()
    apply(form)
    with SessionLocal() as db:
        row = db.scalar(select(SignupApplication).where(SignupApplication.arn_code == form["arn"]))
        row.created_at = row.created_at - timedelta(days=svc.signup_settings.unverified_days + 1)
        db.commit()
    r = TestClient(app).post("/api/signup", json=world.form(arn=form["arn"]))
    assert r.status_code == 201, r.text
    with SessionLocal() as db:
        assert db.scalar(select(User.id).where(User.email == form["email"])) is None


# ---------------------------------------------------------------- review fixes

def test_arn_is_compared_without_padding(world):
    # the seed holds ARN-000001 (registrar files and brokerage match it as "1")
    with SessionLocal() as db:
        seeded = db.scalar(select(Arn.code).where(Arn.code == "ARN-000001"))
        if seeded:
            assert svc.arn_taken(db, "ARN-1") and svc.arn_taken(db, "1") and svc.arn_taken(db, "ARN-0001")
    if seeded:
        r = TestClient(app).post("/api/signup", json=world.form(arn="ARN-1"))
        assert r.status_code == 409 and "already registered" in r.json()["detail"], r.text

    # two applications for the same ARN, one written with leading zeros
    digits = f"9{secrets.randbelow(10 ** 5):05d}"
    apply(world.form(arn=f"ARN-0{digits}"))
    r = TestClient(app).post("/api/signup", json=world.form(arn=f"ARN-{digits}"))
    assert r.status_code == 409 and "already registered" in r.json()["detail"], r.text
    assert svc.arn_key("ARN-0012345") == svc.arn_key("arn 12345") == "12345"
    # an ARN of only zeros is not an ARN
    r = TestClient(app).post("/api/signup", json=world.form(arn="ARN-000"))
    assert r.status_code == 400


def test_email_length_matches_the_columns(world):
    domain = "@signup.test"
    too_long = "a" + world.tag + "x" * (svc.EMAIL_MAX - len(domain) - len(world.tag)) + domain
    assert len(too_long) == svc.EMAIL_MAX + 1
    r = TestClient(app).post("/api/signup", json=world.form(email=too_long))
    assert r.status_code == 400 and "valid email" in r.json()["detail"], r.text
    longest = too_long[1:]
    assert len(longest) == svc.EMAIL_MAX
    apply(world.form(email=longest))
    with SessionLocal() as db:
        user = db.scalar(select(User).where(User.email == longest))
        assert db.get(Firm, user.firm_id).contact_email == longest


def test_agents_page_cannot_open_an_unapproved_signup(world, owner):
    form = world.form()
    apply(form)
    app_id = app_id_for(form["email"])
    with SessionLocal() as db:
        firm_id = db.scalar(select(SignupApplication.firm_id).where(SignupApplication.id == app_id))
        assert svc.blocks_reactivation(db, firm_id)
        assert svc.signup_states(db, [firm_id]) == {firm_id: "applying"}

    def still_off():
        with SessionLocal() as db:
            firm = db.get(Firm, firm_id)
            return firm.is_active is False and firm.status != "active"

    r = owner.post(f"/api/admin/agents/{firm_id}/reactivate")
    assert r.status_code == 409 and "Approvals" in r.json()["detail"], r.text
    r = owner.patch(f"/api/admin/agents/{firm_id}", json={"is_active": True})
    assert r.status_code == 409, r.text
    assert still_off()

    verify_and_upload(world, form)
    assert owner.post(f"/api/admin/approvals/{app_id}/reject", json={"reason": "The ARN belongs to someone else."}).status_code == 200
    assert owner.post(f"/api/admin/agents/{firm_id}/reactivate").status_code == 409
    assert still_off()
    with SessionLocal() as db:
        assert svc.signup_states(db, [firm_id]) == {firm_id: "rejected"}


def test_no_trial_runs_while_applying(world, owner, monkeypatch):
    from app.integrations.razorpay import billing_settings

    monkeypatch.setattr(billing_settings, "billing_auto_trial", True)
    form = world.form()
    apply(form)
    with SessionLocal() as db:
        user = db.scalar(select(User).where(User.email == form["email"]))
        assert db.scalar(select(Subscription.id).where(Subscription.firm_id == user.firm_id)) is None


def test_a_bad_form_is_refused_before_the_bot_check(world, monkeypatch):
    # a one-time Turnstile answer is not spent on a form that is going to be refused anyway
    monkeypatch.setattr(svc.signup_settings, "turnstile_mode", "mock")
    called = []
    real = svc.turnstile_ok
    monkeypatch.setattr(svc, "turnstile_ok", lambda token, ip: called.append(token) or real(token, ip))
    r = TestClient(app).post("/api/signup", json={**world.form(mobile="12345"), "turnstile_token": "simulated-pass"})
    assert r.status_code == 400 and "mobile" in r.json()["detail"].lower()
    assert called == []
