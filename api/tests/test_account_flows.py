"""Forgot password, reset, invites, email verification and change (package P19).

Every person here is made for the test and removed afterwards, with the emails, jobs and links
the test queued; the seeded logins are never reset (other tests share their sessions)."""

from __future__ import annotations

import secrets
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, func, select

from app.db import SessionLocal
from app.main import app
from app.model_parts.auth_tokens import EmailToken, LoginSwitchOff
from app.model_parts.jobs import Job
from app.model_parts.sessions import LoginThrottle
from app.models import Client, User
from app.security import hash_password
from app.services import auth_tokens, ratelimit
from app.services.email_templates import auth as templates
from tests.account_helpers import FORGOT, accept_invite, emails_to, link, run_forgot_jobs, sign_in
from tests.mail_helpers import marks, remove_after

anon = TestClient(app)


def new_password() -> str:
    return "pw-" + secrets.token_urlsafe(14)


@pytest.fixture(autouse=True)
def clean_mail():
    """Remove the emails, mail jobs and links a test queued."""
    m = marks()
    with SessionLocal() as db:
        top = db.scalar(select(func.max(EmailToken.id))) or 0
    yield m
    run_forgot_jobs()  # none left behind for a worker to pick up later
    with SessionLocal() as db:
        db.execute(delete(EmailToken).where(EmailToken.id > top))
        db.execute(delete(Job).where(Job.id > m["job"], Job.kind == FORGOT))
        db.commit()
    remove_after(m)


@pytest.fixture
def firm_id(partner) -> int:
    return partner.get("/api/auth/me").json()["firm"]["id"]


@pytest.fixture
def make_login(firm_id):
    """make_login(role) -> (user id, email, password), signed-in-able, removed afterwards."""
    made: list[int] = []

    def make(role: str = "staff", client_id: int | None = None) -> tuple[int, str, str]:
        password = new_password()
        email = f"{role}-{secrets.token_hex(5)}@flows.test"
        with SessionLocal() as db:
            u = User(firm_id=firm_id, email=email, name=f"Test {role.title()}", role=role, client_id=client_id,
                     password_hash=hash_password(password))
            db.add(u)
            db.commit()
            made.append(u.id)
            return u.id, email, password

    yield make
    with SessionLocal() as db:
        db.execute(delete(User).where(User.id.in_(made)))
        db.commit()


@pytest.fixture
def new_client(firm_id):
    """A client of the demo firm with no login, removed (with any login made for it) afterwards."""
    with SessionLocal() as db:
        c = Client(firm_id=firm_id, name="Invite Test Investor", email=f"investor-{secrets.token_hex(5)}@flows.test")
        db.add(c)
        db.commit()
        cid, email = c.id, c.email
    yield cid, email
    with SessionLocal() as db:
        db.execute(delete(User).where(User.client_id == cid))
        db.execute(delete(Client).where(Client.id == cid))
        db.commit()


def token_row(raw: str) -> EmailToken:
    with SessionLocal() as db:
        return db.scalar(select(EmailToken).where(EmailToken.token_hash == auth_tokens.hash_token(raw)))


# ---------------------------------------------------------------- forgot and reset

def jobs_since(mark: int) -> list[str]:
    with SessionLocal() as db:
        return list(db.scalars(select(Job.kind).where(Job.id > mark).order_by(Job.id)))


def test_forgot_unknown_email_returns_200_and_sends_nothing(clean_mail):
    for email in (f"nobody-{secrets.token_hex(4)}@flows.test", "not-an-email", "  "):
        r = anon.post("/api/account/forgot", json={"email": email})
        assert r.status_code == 200 and r.json() == {"ok": True}
    # the request never looks the address up: a well-formed one is handed to a job either way
    assert jobs_since(clean_mail["job"]) == [FORGOT]
    assert run_forgot_jobs() == 1
    after = marks()
    assert after["outbox"] == clean_mail["outbox"], "no email was queued"
    assert jobs_since(clean_mail["job"]) == [FORGOT], "no mail job was queued"


def test_forgot_takes_the_same_steps_for_known_and_unknown(make_login, clean_mail):
    """The request queues one job and nothing else, whether or not the address has a login."""
    uid, email, _ = make_login("staff")
    known = anon.post("/api/account/forgot", json={"email": email})
    unknown = anon.post("/api/account/forgot", json={"email": f"nobody-{secrets.token_hex(4)}@flows.test"})
    assert known.json() == unknown.json() == {"ok": True}
    assert jobs_since(clean_mail["job"]) == [FORGOT, FORGOT]
    assert marks()["outbox"] == clean_mail["outbox"], "nothing is emailed in the request itself"
    with SessionLocal() as db:
        assert db.scalar(select(func.count()).select_from(EmailToken).where(EmailToken.user_id == uid)) == 0
    run_forgot_jobs()
    assert len(emails_to(email)) == 1


def test_forgot_is_limited_per_address(monkeypatch, clean_mail):
    monkeypatch.setattr(ratelimit, "counts_per_ip", lambda ip: True)  # the test client's address counts
    rule = ratelimit.RULES["forgot"]
    try:
        for _ in range(rule.limit):
            assert anon.post("/api/account/forgot", json={"email": f"n-{secrets.token_hex(3)}@flows.test"}).status_code == 200
        r = anon.post("/api/account/forgot", json={"email": f"n-{secrets.token_hex(3)}@flows.test"})
        assert r.status_code == 429 and int(r.headers["Retry-After"]) > 0
        assert len(jobs_since(clean_mail["job"])) == rule.limit, "a refused request queues nothing"
    finally:
        with SessionLocal() as db:
            db.execute(delete(LoginThrottle).where(LoginThrottle.key.like("forgot:%")))
            db.commit()


def test_reset_flow_revokes_sessions_and_link_works_once(make_login):
    uid, email, old = make_login("staff")
    browser_one, browser_two = sign_in(email, old), sign_in(email, old)
    assert browser_one.get("/api/auth/me").status_code == 200

    r = anon.post("/api/account/forgot", json={"email": email.upper()})
    assert r.status_code == 200 and r.json() == {"ok": True}, "a known email gets the same answer"
    run_forgot_jobs()
    sent = emails_to(email)
    assert len(sent) == 1 and sent[0].category == "transactional" and sent[0].status in ("queued", "simulated", "sent")
    token = link(email, "reset")
    row = token_row(token)
    assert row.purpose == "reset" and row.user_id == uid and row.used_at is None
    lasts = row.expires_at - row.created_at
    assert timedelta(minutes=29) < lasts <= timedelta(minutes=30, seconds=5), "a reset link lasts 30 minutes"
    assert token not in (row.token_hash or ""), "only the hash is stored"

    # asking again at once sends nothing more (no mail bombing)
    assert anon.post("/api/account/forgot", json={"email": email}).status_code == 200
    run_forgot_jobs()
    assert len(emails_to(email)) == 1

    peek = anon.post("/api/account/token", json={"token": token}).json()
    assert peek["purpose"] == "reset" and peek["email"] == email and peek["firm"]["name"]

    assert anon.post("/api/account/reset", json={"token": token, "password": "short"}).status_code == 400
    assert token_row(token).used_at is None, "a refused password does not spend the link"
    new = new_password()
    r = anon.post("/api/account/reset", json={"token": token, "password": new})
    assert r.status_code == 200 and r.json()["signed_out"] >= 2

    # every old session is gone, the old password is dead, the new one works
    assert browser_one.get("/api/auth/me").status_code == 401
    assert browser_two.get("/api/auth/me").status_code == 401
    assert TestClient(app).post("/api/auth/login", json={"email": email, "password": old}).status_code == 401
    assert sign_in(email, new).get("/api/auth/me").json()["id"] == uid
    with SessionLocal() as db:
        assert db.get(User, uid).email_verified_at is not None, "a used reset link proves the email"
    assert any("password was changed" in (m.subject or "") for m in emails_to(email)), "a heads-up follows"

    # used: refused
    used = anon.post("/api/account/reset", json={"token": token, "password": new_password()})
    assert used.status_code == 400 and "already been used" in used.json()["detail"]
    assert anon.post("/api/account/token", json={"token": token}).status_code == 400


def test_expired_unknown_and_wrong_kind_links_get_400(make_login):
    uid, _email, _ = make_login("staff")
    with SessionLocal() as db:
        user = db.get(User, uid)
        _row, raw = auth_tokens.issue(db, user, "reset")
        _vrow, verify_raw = auth_tokens.issue(db, user, "verify")
        db.commit()
    # a verify link cannot reset a password, nor accept an invite
    assert anon.post("/api/account/reset", json={"token": verify_raw, "password": new_password()}).status_code == 400
    assert anon.post("/api/account/invite/accept", json={"token": raw, "password": new_password()}).status_code == 400
    with SessionLocal() as db:
        db.execute(EmailToken.__table__.update().where(EmailToken.token_hash == auth_tokens.hash_token(raw))
                   .values(expires_at=datetime.now(UTC) - timedelta(seconds=1)))
        db.commit()
    r = anon.post("/api/account/reset", json={"token": raw, "password": new_password()})
    assert r.status_code == 400 and "expired" in r.json()["detail"]
    for junk in ("", "x", "a" * 64, secrets.token_urlsafe(32)):
        assert anon.post("/api/account/reset", json={"token": junk, "password": new_password()}).status_code == 400
        assert anon.post("/api/account/verify", json={"token": junk}).status_code == 400
    # a newer reset link cancels the older one
    with SessionLocal() as db:
        user = db.get(User, uid)
        _a, first = auth_tokens.issue(db, user, "reset")
        _b, second = auth_tokens.issue(db, user, "reset")
        db.commit()
    assert anon.post("/api/account/token", json={"token": first}).status_code == 400
    assert anon.post("/api/account/token", json={"token": second}).json()["purpose"] == "reset"


def test_forgot_sends_nothing_to_a_switched_off_login(make_login, clean_mail):
    uid, email, _ = make_login("staff")
    with SessionLocal() as db:
        db.get(User, uid).is_active = False
        db.commit()
    assert anon.post("/api/account/forgot", json={"email": email}).status_code == 200
    run_forgot_jobs()
    assert emails_to(email) == []


def test_reset_keeps_the_two_step_counter(make_login):
    """A reset proves only the inbox: wrong two-step codes stay counted (and blocked)."""
    uid, _email, _ = make_login("staff")
    mfa = ratelimit.user_key("mfa", uid)
    with SessionLocal() as db:
        for _ in range(ratelimit.RULES["mfa"].limit):
            ratelimit.record_failure(db, mfa)
        db.commit()
        assert ratelimit.retry_after(db, [mfa]) > 0
        _row, raw = auth_tokens.issue(db, db.get(User, uid), "reset")
        db.commit()
    try:
        assert anon.post("/api/account/reset", json={"token": raw, "password": new_password()}).status_code == 200
        with SessionLocal() as db:
            assert ratelimit.retry_after(db, [mfa]) > 0, "the block on two-step codes outlives the reset"
    finally:
        with SessionLocal() as db:
            ratelimit.clear(db, mfa)
            db.commit()


def ask_to_move(me: TestClient, password: str) -> tuple[str, str]:
    """Ask for an email change with the password; returns (new address, change link token)."""
    new = f"taken-over-{secrets.token_hex(5)}@flows.test"
    assert me.post("/api/account/email", json={"new_email": new, "password": password}).status_code == 200
    return new, link(new, "verify")


def test_password_reset_cancels_a_waiting_email_change(make_login):
    """Someone who knew the password asks to move the login; the owner resets from /forgot. The
    change link must stop working, or it would hand the login to that person afterwards."""
    uid, email, password = make_login("staff")
    _new, change = ask_to_move(sign_in(email, password), password)
    assert anon.post("/api/account/forgot", json={"email": email}).status_code == 200
    run_forgot_jobs()
    assert anon.post("/api/account/reset", json={"token": link(email, "reset"), "password": new_password()}).status_code == 200
    r = anon.post("/api/account/verify", json={"token": change})
    assert r.status_code == 400
    with SessionLocal() as db:
        assert db.get(User, uid).email == email


def test_partner_reset_cancels_a_waiting_email_change(partner, make_login):
    uid, email, password = make_login("staff")
    _new, change = ask_to_move(sign_in(email, password), password)
    assert partner.post(f"/api/settings/team/{uid}/password").status_code == 200
    assert anon.post("/api/account/verify", json={"token": change}).status_code == 400
    with SessionLocal() as db:
        assert db.get(User, uid).email == email


# ---------------------------------------------------------------- invites

def test_investor_invited_from_settings_sets_password_and_signs_in(partner, new_client):
    client_id, email = new_client
    candidates = partner.get("/api/settings/investor-logins/candidates").json()
    assert any(c["client_id"] == client_id and c["email"] == email for c in candidates)

    r = partner.post("/api/settings/investor-logins", json={"client_id": client_id})
    assert r.status_code == 201, r.text
    made = r.json()
    assert made["email"] == email and made["invite"] == "invited" and made["email_status"] in ("queued", "simulated", "sent")
    assert "password" not in str(made).lower().replace("can_invite", "")
    assert partner.post("/api/settings/investor-logins", json={"client_id": client_id}).status_code == 409
    listed = next(u for u in partner.get("/api/settings/investor-logins").json() if u["id"] == made["id"])
    assert listed["invite"] == "invited" and listed["can_invite"] and listed["client_id"] == client_id

    # the login cannot be used before the invite: no password anyone knows
    assert TestClient(app).post("/api/auth/login", json={"email": email, "password": ""}).status_code in (401, 422)

    token = link(email, "invite")
    row = token_row(token)
    assert timedelta(days=6, hours=23) < row.expires_at - row.created_at <= timedelta(days=7, seconds=5), "an invite lasts 7 days"
    peek = anon.post("/api/account/token", json={"token": token}).json()
    assert peek["purpose"] == "invite" and peek["role"] == "client" and peek["name"] == "Invite Test Investor"
    assert set(peek["two_step"]) == {"required", "on"}

    password = new_password()
    accepted = anon.post("/api/account/invite/accept", json={"token": token, "password": password})
    assert accepted.status_code == 200 and accepted.json()["email"] == email
    me = sign_in(email, password).get("/api/auth/me").json()
    assert me["role"] == "client" and me["client_id"] == client_id

    again = anon.post("/api/account/invite/accept", json={"token": token, "password": new_password()})
    assert again.status_code == 400
    listed = next(u for u in partner.get("/api/settings/investor-logins").json() if u["id"] == made["id"])
    assert listed["invite"] is None and listed["email_verified"] and not listed["can_invite"]
    r = partner.post(f"/api/settings/investor-logins/{made['id']}/invite")
    assert r.status_code == 400 and "already has a password" in r.json()["detail"]


def test_resend_invite_cancels_the_old_link(partner, firm_id):
    email = f"member-{secrets.token_hex(5)}@flows.test"
    r = partner.post("/api/settings/team", json={"name": "Invited Staff", "email": email, "role": "staff", "password": "ignored-typed-pass"})
    assert r.status_code == 201, r.text
    member = r.json()
    try:
        assert member["invite"] == "invited" and member["role"] == "staff"
        first = link(email, "invite")
        # a typed password is not used for anything
        assert TestClient(app).post("/api/auth/login", json={"email": email, "password": "ignored-typed-pass"}).status_code == 401
        with SessionLocal() as db:  # step past the one-a-minute guard
            db.execute(EmailToken.__table__.update().where(EmailToken.user_id == member["id"])
                       .values(created_at=datetime.now(UTC) - timedelta(minutes=5)))
            db.commit()
        resent = partner.post(f"/api/settings/team/{member['id']}/invite")
        assert resent.status_code == 200 and resent.json()["email_status"] in ("queued", "simulated", "sent")
        assert partner.post(f"/api/settings/team/{member['id']}/invite").status_code == 429, "not twice a minute"
        second = link(email, "invite")
        assert second != first
        assert anon.post("/api/account/invite/accept", json={"token": first, "password": new_password()}).status_code == 400
        # an invite that ran out shows as expired and can be sent again
        with SessionLocal() as db:
            db.execute(EmailToken.__table__.update().where(EmailToken.token_hash == auth_tokens.hash_token(second))
                       .values(expires_at=datetime.now(UTC) - timedelta(minutes=1)))
            db.commit()
        row = next(u for u in partner.get("/api/settings/team").json() if u["id"] == member["id"])
        assert row["invite"] == "expired" and row["can_invite"]
        assert anon.post("/api/account/invite/accept", json={"token": second, "password": new_password()}).status_code == 400
    finally:
        with SessionLocal() as db:
            db.execute(delete(User).where(User.id == member["id"]))
            db.commit()


def test_create_invite_is_public_for_other_packages(firm_id):
    """The admin and client packages call create_invite(db, user, inviter) themselves."""
    email = f"partner-{secrets.token_hex(5)}@flows.test"
    with SessionLocal() as db:
        user = User(firm_id=firm_id, email=email, name="New Partner", role="partner", password_hash=auth_tokens.unusable_password_hash())
        db.add(user)
        db.flush()
        row = auth_tokens.create_invite(db, user, None)
        db.commit()
        uid = user.id
        assert row.purpose == "invite" and row.outbox_id
    try:
        me = accept_invite(email, password := new_password()).get("/api/auth/me").json()
        assert me["id"] == uid and me["role"] == "partner"
        assert sign_in(email, password)
    finally:
        with SessionLocal() as db:
            db.execute(delete(User).where(User.id == uid))
            db.commit()


# ---------------------------------------------------------------- who may do what

def test_staff_cannot_reset_and_cannot_undo_a_partner_switch_off(partner, make_login, new_client):
    _sid, staff_email, staff_pw = make_login("staff")
    staff = sign_in(staff_email, staff_pw)
    client_id, _email = new_client
    inv_id, _inv_email, _inv_pw = make_login("client", client_id=client_id)
    team_member, _, _ = make_login("staff")

    # Reset password is partner only
    for path in (f"/api/settings/investor-logins/{inv_id}/password", f"/api/settings/team/{team_member}/password"):
        assert staff.post(path).status_code == 403, path
        assert staff.post(path, json={"password": "a-long-enough-pass"}).status_code == 403, path

    # a partner switches it off: staff cannot switch it back on
    assert partner.patch(f"/api/settings/investor-logins/{inv_id}", json={"is_active": False}).status_code == 200
    row = next(u for u in staff.get("/api/settings/investor-logins").json() if u["id"] == inv_id)
    assert row["switched_off_by"] == "partner" and row["can_reactivate"] is False
    r = staff.patch(f"/api/settings/investor-logins/{inv_id}", json={"is_active": True})
    assert r.status_code == 403 and "partner" in r.json()["detail"]
    assert partner.patch(f"/api/settings/investor-logins/{inv_id}", json={"is_active": True}).json()["is_active"] is True

    # staff switch it off: staff may switch it back on
    assert staff.patch(f"/api/settings/investor-logins/{inv_id}", json={"is_active": False}).json()["is_active"] is False
    row = next(u for u in staff.get("/api/settings/investor-logins").json() if u["id"] == inv_id)
    assert row["switched_off_by"] == "staff" and row["can_reactivate"] is True
    assert staff.patch(f"/api/settings/investor-logins/{inv_id}", json={"is_active": True}).json()["is_active"] is True
    with SessionLocal() as db:
        assert db.get(LoginSwitchOff, inv_id) is None

    # staff see who could get a login, but inviting investors (and sending an invite again) is partner
    # only, like the team
    assert staff.get("/api/settings/investor-logins/candidates").status_code == 200
    assert staff.post("/api/settings/investor-logins", json={"client_id": client_id}).status_code == 403
    assert staff.post(f"/api/settings/investor-logins/{inv_id}/invite").status_code == 403
    assert staff.post(f"/api/settings/team/{team_member}/invite").status_code == 403


def test_partner_reset_signs_out_kills_old_password_and_emails_a_link(partner, make_login, new_client):
    client_id, _ = new_client
    inv_id, inv_email, inv_pw = make_login("client", client_id=client_id)
    investor = sign_in(inv_email, inv_pw)
    r = partner.post(f"/api/settings/investor-logins/{inv_id}/password", json={"password": "typed-by-partner-1"})
    assert r.status_code == 200 and r.json()["signed_out"] >= 1
    assert investor.get("/api/auth/me").status_code == 401
    for pw in (inv_pw, "typed-by-partner-1"):
        assert TestClient(app).post("/api/auth/login", json={"email": inv_email, "password": pw}).status_code == 401
    token = link(inv_email, "reset")
    assert "reset your password" in emails_to(inv_email)[-1].text
    new = new_password()
    assert anon.post("/api/account/reset", json={"token": token, "password": new}).status_code == 200
    assert sign_in(inv_email, new).get("/api/auth/me").json()["id"] == inv_id
    me_id = partner.get("/api/auth/me").json()["id"]
    assert partner.post(f"/api/settings/team/{me_id}/password").status_code == 400, "not your own"


# ---------------------------------------------------------------- email verification and change

def test_verify_email_and_change_email(make_login):
    uid, email, password = make_login("staff")
    me = sign_in(email, password)
    state = me.get("/api/account/email").json()
    assert state == {"email": email, "verified": False, "verified_at": None, "pending_email": None, "pending_expires_at": None}

    assert me.post("/api/account/email/verify").status_code == 200
    assert me.post("/api/account/email/verify").status_code == 429, "not twice a minute"
    token = link(email, "verify")
    row = token_row(token)
    assert timedelta(hours=23, minutes=59) < row.expires_at - row.created_at <= timedelta(hours=24, seconds=5), "24 hours"
    assert anon.post("/api/account/token", json={"token": token}).json()["purpose"] == "verify"
    r = anon.post("/api/account/verify", json={"token": token})
    assert r.status_code == 200 and r.json()["changed"] is False
    assert me.get("/api/account/email").json()["verified"] is True
    assert anon.post("/api/account/verify", json={"token": token}).status_code == 400
    assert me.post("/api/account/email/verify").status_code == 400, "already confirmed"

    new = f"moved-{secrets.token_hex(5)}@flows.test"
    assert me.post("/api/account/email", json={"new_email": new, "password": "wrong-password-1"}).status_code == 400
    assert me.post("/api/account/email", json={"new_email": "nope", "password": password}).status_code == 400
    assert me.post("/api/account/email", json={"new_email": email, "password": password}).status_code == 400
    r = me.post("/api/account/email", json={"new_email": new.upper(), "password": password})
    assert r.status_code == 200 and r.json()["pending_email"] == new
    assert me.get("/api/account/email").json()["pending_email"] == new
    assert any("being changed" in (m.subject or "") for m in emails_to(email)), "the old address is told"
    token = link(new, "verify")
    assert token_row(token).purpose == "change_email"
    with SessionLocal() as db:
        assert db.get(User, uid).email == email, "nothing moves until the link is opened"
    r = anon.post("/api/account/verify", json={"token": token})
    assert r.status_code == 200 and r.json() == {**r.json(), "changed": True, "email": new, "purpose": "change_email"}
    assert sign_in(new, password).get("/api/auth/me").json()["email"] == new
    assert TestClient(app).post("/api/auth/login", json={"email": email, "password": password}).status_code == 401


def test_link_to_an_old_address_stops_working(make_login):
    uid, _email, _ = make_login("staff")
    with SessionLocal() as db:
        user = db.get(User, uid)
        _row, raw = auth_tokens.issue(db, user, "reset")
        user.email = f"elsewhere-{secrets.token_hex(4)}@flows.test"
        db.commit()
    assert anon.post("/api/account/reset", json={"token": raw, "password": new_password()}).status_code == 400


def test_account_emails_escape_names():
    class U:
        name = "<b>Eve</b>"
        role = "staff"

    class F:
        name = "A & B <Investments>"
        brand_color = "#123456"
        tagline = address = phone = contact_email = None

    subject, html, text = templates.invite(F(), U(), None, "https://example.test/invite/abc", datetime.now(UTC) + timedelta(days=7))
    assert "<b>Eve</b>" not in html and "&lt;b&gt;Eve" in html and "A &amp; B &lt;Investments&gt;" in html
    assert "https://example.test/invite/abc" in text and "7 days" in text and subject.startswith("You are invited")
