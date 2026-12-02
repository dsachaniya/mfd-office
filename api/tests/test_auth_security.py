"""Sessions, sign-in throttling, two-step verification, CSRF and branded sign-in (package P11).

Every test signs in as throwaway firms and users made here (deleted afterwards), each from its own
made-up IP address, so the seeded logins other tests use are never throttled or changed.
"""

from __future__ import annotations

import random
import statistics
import time
import uuid
from datetime import UTC, datetime, timedelta

import pyotp
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, select, text

from app.config import settings
from app.db import SessionLocal
from app.main import app
from app.model_parts.sessions import LoginThrottle, MfaChallenge, UserSession
from app.models import Firm, User
from app.security import COOKIE, auth_settings, hash_password
from app.services import ratelimit

PASSWORD = "p11-correct-horse-42"


class World:
    def __init__(self):
        self.firm_ids: list[int] = []
        self.user_ids: list[int] = []
        self.ips: list[str] = []
        self.emails: list[str] = []

    def firm(self, active: bool = True) -> Firm:
        tag = uuid.uuid4().hex[:8]
        with SessionLocal() as db:
            firm = Firm(name=f"P11 Test {tag}", slug=f"p11-{tag}", is_active=active)
            db.add(firm)
            db.commit()
            self.firm_ids.append(firm.id)
            return firm

    def user(self, firm: Firm | None, role: str = "partner", password: str = PASSWORD) -> User:
        email = f"p11-{uuid.uuid4().hex[:10]}@demo.test"
        with SessionLocal() as db:
            user = User(firm_id=firm.id if firm else None, email=email, name="P11 Tester", role=role,
                        password_hash=hash_password(password), is_active=True)
            db.add(user)
            db.commit()
            self.user_ids.append(user.id)
            self.emails.append(email)
            return user

    def ip(self) -> str:
        """A public-looking address nobody else uses (the documentation ranges), new for this run."""
        while True:
            ip = f"{random.choice(('192.0.2', '198.51.100', '203.0.113'))}.{random.randint(1, 254)}"
            if ip not in self.ips:
                self.ips.append(ip)
                return ip

    def client(self, ip: str | None = None) -> TestClient:
        return TestClient(app, client=(ip or self.ip(), 50000))

    def email(self) -> str:
        email = f"p11-nobody-{uuid.uuid4().hex[:10]}@demo.test"
        self.emails.append(email)
        return email

    def cleanup(self):
        keys = [ratelimit.ip_key(ip) for ip in self.ips]
        keys += [ratelimit.email_ip_key(e, ip) for e in self.emails for ip in self.ips]
        keys += [ratelimit.user_key(k, u) for k in ("mfa", "pw") for u in self.user_ids]
        with SessionLocal() as db:
            for i in range(0, len(keys), 500):
                db.execute(delete(LoginThrottle).where(LoginThrottle.key.in_(keys[i : i + 500])))
            if self.user_ids:
                db.execute(delete(User).where(User.id.in_(self.user_ids)))
            if self.firm_ids:
                db.execute(delete(Firm).where(Firm.id.in_(self.firm_ids)))
            db.commit()


@pytest.fixture
def world():
    w = World()
    try:
        yield w
    finally:
        w.cleanup()


def sign_in(w: World, user: User, ip: str | None = None, password: str = PASSWORD, **extra) -> TestClient:
    c = w.client(ip)
    r = c.post("/api/auth/login", json={"email": user.email, "password": password, **extra})
    assert r.status_code == 200, r.text
    assert "mfa" not in r.json(), r.json()
    return c


def with_cookie(token: str) -> TestClient:
    c = TestClient(app)
    c.cookies.set(COOKIE, token)
    return c


def session_rows(user_id: int) -> list[UserSession]:
    with SessionLocal() as db:
        return list(db.scalars(select(UserSession).where(UserSession.user_id == user_id).order_by(UserSession.id)))


# ---------------------------------------------------------------- sessions

def test_logout_ends_the_session_for_the_old_cookie(world):
    user = world.user(world.firm())
    c = sign_in(world, user)
    token = c.cookies.get(COOKIE)
    assert c.get("/api/auth/me").json()["email"] == user.email
    assert c.post("/api/auth/logout").status_code == 200
    assert with_cookie(token).get("/api/auth/me").status_code == 401
    row = session_rows(user.id)[-1]
    assert row.revoked_reason == "logout" and row.ip and row.firm_id == user.firm_id


def test_password_change_ends_other_sessions_and_old_cookies(world):
    user = world.user(world.firm())
    here, there = sign_in(world, user), sign_in(world, user)
    old_here = here.cookies.get(COOKIE)
    r = here.post("/api/auth/password", json={"current_password": PASSWORD, "new_password": "a-brand-new-pass-99"})
    assert r.status_code == 200, r.text
    assert r.json()["signed_out"] == 1
    assert here.get("/api/auth/me").status_code == 200  # this browser got a fresh cookie
    assert there.get("/api/auth/me").status_code == 401
    assert with_cookie(old_here).get("/api/auth/me").status_code == 401  # the version moved on
    # the new password signs in, the old one does not
    assert world.client().post("/api/auth/login", json={"email": user.email, "password": PASSWORD}).status_code == 401
    sign_in(world, user, password="a-brand-new-pass-99")


def test_password_rules(world, monkeypatch):
    user = world.user(world.firm())
    c = sign_in(world, user)
    assert c.post("/api/auth/password", json={"current_password": "nope-nope-nope", "new_password": "another-pass-123"}).status_code == 400
    assert c.post("/api/auth/password", json={"current_password": PASSWORD, "new_password": "short"}).status_code == 400
    assert c.post("/api/auth/password", json={"current_password": PASSWORD, "new_password": "x" * 201}).status_code == 400
    monkeypatch.setattr(auth_settings, "password_breach_check", "mock")
    r = c.post("/api/auth/password", json={"current_password": PASSWORD, "new_password": "password123"})
    assert r.status_code == 400 and "breach" in r.json()["detail"]


def test_switching_a_firm_off_ends_its_sessions(world):
    firm = world.firm()
    user = world.user(firm)
    c = sign_in(world, user)
    with SessionLocal() as db:
        db.get(Firm, firm.id).is_active = False
        db.commit()
    r = c.get("/api/auth/me")
    assert r.status_code == 401 and "switched off" in r.json()["detail"]
    assert session_rows(user.id)[-1].revoked_reason == "firm_off"
    with SessionLocal() as db:
        db.get(Firm, firm.id).is_active = True
        db.commit()
    assert c.get("/api/auth/me").status_code == 401  # ended, not paused
    assert world.client().post("/api/auth/login", json={"email": user.email, "password": PASSWORD}).status_code == 200


def test_inactive_user_and_idle_session_are_refused(world):
    user = world.user(world.firm())
    c = sign_in(world, user)
    with SessionLocal() as db:
        db.get(User, user.id).is_active = False
        db.commit()
    assert c.get("/api/auth/me").status_code == 401
    with SessionLocal() as db:
        db.get(User, user.id).is_active = True
        db.commit()
    assert c.get("/api/auth/me").status_code == 200
    with SessionLocal() as db:
        row = db.scalars(select(UserSession).where(UserSession.user_id == user.id)).first()
        row.last_seen_at = datetime.now(UTC) - timedelta(minutes=auth_settings.session_idle_minutes + 1)
        db.commit()
    r = c.get("/api/auth/me")
    assert r.status_code == 401 and "no activity" in r.json()["detail"]


def test_token_without_a_session_is_refused(world):
    from app.security import make_token

    user = world.user(world.firm())
    assert with_cookie(make_token(user.id, "made-up-jti", 0)).get("/api/auth/me").status_code == 401
    import jwt

    legacy = jwt.encode({"sub": str(user.id), "exp": datetime.now(UTC) + timedelta(hours=1)}, settings.jwt_secret, algorithm="HS256")
    assert with_cookie(legacy).get("/api/auth/me").status_code == 401


def test_session_list_remove_and_sign_out_everywhere(world):
    user = world.user(world.firm())
    a, b, c = (sign_in(world, user) for _ in range(3))
    listed = a.get("/api/auth/sessions").json()
    assert len(listed) == 3 and sum(s["current"] for s in listed) == 1
    assert {"device", "ip", "last_seen_at", "two_step"} <= set(listed[0])
    other = next(s for s in listed if not s["current"])
    assert a.delete(f"/api/auth/sessions/{other['id']}").status_code == 200
    assert len(a.get("/api/auth/sessions").json()) == 2
    # someone else's session cannot be touched
    stranger = sign_in(world, world.user(world.firm()))
    assert stranger.delete(f"/api/auth/sessions/{listed[0]['id']}").status_code == 404
    assert a.post("/api/auth/sessions/sign-out-others").json()["signed_out"] == 1
    assert [x.get("/api/auth/me").status_code for x in (a, b, c)].count(200) == 1
    assert a.post("/api/auth/sign-out-everywhere").status_code == 200
    assert a.get("/api/auth/me").status_code == 401


# ---------------------------------------------------------------- throttling

def test_ninth_failure_from_one_ip_is_refused(world):
    user = world.user(world.firm())
    ip = world.ip()
    c = world.client(ip)
    for _ in range(8):  # different emails, so only the per-address counter is in play
        assert c.post("/api/auth/login", json={"email": world.email(), "password": "wrong-wrong"}).status_code == 401
    r = c.post("/api/auth/login", json={"email": user.email, "password": PASSWORD})
    assert r.status_code == 429 and int(r.headers["Retry-After"]) > 500
    # another address is not affected
    sign_in(world, user)


def test_one_account_from_one_ip_backs_off(world):
    user = world.user(world.firm())
    ip = world.ip()
    c = world.client(ip)
    for _ in range(5):
        assert c.post("/api/auth/login", json={"email": user.email, "password": "wrong-wrong"}).status_code == 401
    r = c.post("/api/auth/login", json={"email": user.email, "password": PASSWORD})
    assert r.status_code == 429 and 0 < int(r.headers["Retry-After"]) <= 60
    sign_in(world, user)  # from elsewhere


def test_internal_addresses_skip_the_per_address_rule(world):
    """Behind a proxy that is not in AUDIT_TRUSTED_PROXIES every visitor looks like one private
    address; that must not let a few wrong passwords lock everybody out."""
    user = world.user(world.firm())
    for ip in ("10.20.30.40", "127.0.0.1", "testclient"):
        assert not ratelimit.counts_per_ip(ip)
        world.ips.append(ip)
        c = TestClient(app, client=(ip, 50000))
        for _ in range(9):
            assert c.post("/api/auth/login", json={"email": world.email(), "password": "wrong-wrong"}).status_code == 401
        assert c.post("/api/auth/login", json={"email": user.email, "password": PASSWORD}).status_code == 200
    assert ratelimit.counts_per_ip("203.0.113.7") and ratelimit.counts_per_ip("2001:4860::8888")
    assert ratelimit.login_keys("a@b.test", "10.0.0.1") == [ratelimit.email_ip_key("a@b.test", "10.0.0.1")]


def test_blocks_double_each_time():
    key = ratelimit.email_ip_key(f"p11-backoff-{uuid.uuid4().hex}@demo.test", "10.0.0.1")
    t0 = datetime.now(UTC)
    with SessionLocal() as db:
        try:
            spans = []
            now = t0
            for _ in range(3):
                for i in range(5):
                    blocked = ratelimit.record_failure(db, key, now=now)
                    assert blocked == (i == 4)
                spans.append(ratelimit.retry_after(db, [key], now=now))
                now = now + timedelta(seconds=spans[-1] + 1)
            assert spans == [60, 120, 240]
        finally:
            ratelimit.clear(db, key)
            db.commit()


def test_unknown_and_known_emails_take_the_same_time(world):
    user = world.user(world.firm())

    def timed(email: str) -> float:
        c = world.client()  # a fresh address each time, so nothing is throttled
        start = time.perf_counter()
        assert c.post("/api/auth/login", json={"email": email, "password": "wrong-password-1"}).status_code == 401
        return time.perf_counter() - start

    timed(user.email), timed(world.email())  # warm up
    known = statistics.median(timed(user.email) for _ in range(5))
    unknown = statistics.median(timed(world.email()) for _ in range(5))
    assert abs(known - unknown) < max(0.03, 0.35 * max(known, unknown)), (known, unknown)
    assert unknown > 0.005  # the dummy hash really ran


def test_overlong_password_is_just_wrong(world):
    user = world.user(world.firm())
    r = world.client().post("/api/auth/login", json={"email": user.email, "password": "x" * 3000})
    assert r.status_code == 401 and r.json()["detail"] == "Email or password is wrong"


# ---------------------------------------------------------------- branded sign-in

def test_branded_sign_in_only_for_its_own_firm(world):
    firm_a, firm_b = world.firm(), world.firm()
    user = world.user(firm_a, role="client")
    r = world.client().post("/api/auth/login", json={"email": user.email, "password": PASSWORD, "firm_slug": firm_b.slug})
    assert r.status_code == 403
    sign_in(world, user, firm_slug=firm_a.slug.upper())
    sign_in(world, user)  # the main sign-in page takes everyone
    owner = world.user(None, role="owner")
    assert world.client().post("/api/auth/login", json={"email": owner.email, "password": PASSWORD, "firm_slug": firm_a.slug}).status_code == 403


# ---------------------------------------------------------------- two-step verification

def code_for(secret: str, ahead: int = 0) -> str:
    return pyotp.TOTP(secret.replace(" ", "")).at(time.time() + 30 * ahead)


def test_required_role_must_enrol_and_recovery_codes_work_once(world, monkeypatch):
    monkeypatch.setattr(auth_settings, "mfa_required_roles", "owner,partner")
    owner = world.user(None, role="owner")
    c = world.client()
    r = c.post("/api/auth/login", json={"email": owner.email, "password": PASSWORD})
    assert r.status_code == 200, r.text
    step = r.json()
    assert step["mfa"] == "enrol" and step["qr_svg"].startswith("<svg") and step["otpauth_uri"].startswith("otpauth://")
    assert COOKIE not in c.cookies  # no session before the second step
    secret = step["secret"]
    bad = c.post("/api/auth/login/mfa", json={"challenge_token": step["challenge"], "otp": "000000"})
    assert bad.status_code == 400
    done = c.post("/api/auth/login/mfa", json={"challenge_token": step["challenge"], "otp": code_for(secret)})
    assert done.status_code == 200, done.text
    codes = done.json()["recovery_codes"]
    assert len(codes) == 10 and len(set(codes)) == 10
    assert c.get("/api/auth/me").json()["two_step"] == {"on": True, "required": True}
    # a used challenge cannot be used again
    assert c.post("/api/auth/login/mfa", json={"challenge_token": step["challenge"], "otp": code_for(secret, 1)}).status_code == 401
    with SessionLocal() as db:  # the secret is stored encrypted
        raw = db.execute(text("SELECT secret FROM user_mfa WHERE user_id = :u"), {"u": owner.id}).scalar_one()
        assert secret.replace(" ", "") not in raw

    def second_step(code: str):
        cl = world.client()
        first = cl.post("/api/auth/login", json={"email": owner.email, "password": PASSWORD}).json()
        assert first["mfa"] == "verify"
        return cl, cl.post("/api/auth/login/mfa", json={"challenge_token": first["challenge"], "otp": code})

    # the code already used at enrolment is refused (no replay); the next one works
    assert second_step(code_for(secret))[1].status_code == 400
    cl, ok = second_step(code_for(secret, 1))
    assert ok.status_code == 200 and cl.get("/api/auth/me").status_code == 200
    # a recovery code works once
    _, first_use = second_step(codes[0])
    assert first_use.status_code == 200 and first_use.json()["recovery_codes_left"] == 9
    _, again = second_step(codes[0])
    assert again.status_code == 400
    _, upper = second_step(codes[1].upper().replace("-", " "))
    assert upper.status_code == 200


def test_two_step_is_required_for_owners_and_partners_by_default_in_production():
    from app.security import AuthSettings

    def roles(env: str, value: str | None = None) -> set[str]:
        return AuthSettings(_env_file=None, env=env, mfa_required_roles=value).required_roles()

    assert roles("prod") == roles("production") == roles("staging") == {"owner", "partner", "rm", "subbroker"}
    assert roles("dev") == set()  # local development and tests: the seeded logins stay one-step
    assert roles("prod", "owner,partner,staff") == {"owner", "partner", "staff"}
    assert roles("prod", "") == set()  # an explicit empty value switches it off on purpose


def test_session_without_two_step_ends_once_the_role_requires_it(world, monkeypatch):
    user = world.user(world.firm())
    c = sign_in(world, user)
    monkeypatch.setattr(auth_settings, "mfa_required_roles", "partner")
    r = c.get("/api/auth/me")
    assert r.status_code == 401 and "two-step" in r.json()["detail"]


def test_challenge_dies_after_five_wrong_codes(world, monkeypatch):
    monkeypatch.setattr(auth_settings, "mfa_required_roles", "partner")
    user = world.user(world.firm())
    c = world.client()
    step = c.post("/api/auth/login", json={"email": user.email, "password": PASSWORD}).json()
    statuses = [c.post("/api/auth/login/mfa", json={"challenge_token": step["challenge"], "otp": "123456"}).status_code for _ in range(5)]
    assert statuses[-1] in (401, 429)
    r = c.post("/api/auth/login/mfa", json={"challenge_token": step["challenge"], "otp": code_for(step["secret"])})
    assert r.status_code in (401, 429)
    with SessionLocal() as db:
        assert db.scalars(select(MfaChallenge).where(MfaChallenge.user_id == user.id)).one().used_at is None


def test_turn_two_step_on_and_off_from_the_account_page(world):
    user = world.user(world.firm(), role="client")
    c = sign_in(world, user)
    assert c.get("/api/auth/mfa").json() == {"on": False, "required": False, "enabled_at": None, "recovery_codes_left": 0}
    assert c.post("/api/auth/mfa/setup", json={"password": "wrong-one-here"}).status_code == 400
    setup = c.post("/api/auth/mfa/setup", json={"password": PASSWORD}).json()
    assert c.post("/api/auth/mfa/enable", json={"otp": "000000"}).status_code == 400
    on = c.post("/api/auth/mfa/enable", json={"otp": code_for(setup["secret"])})
    assert on.status_code == 200 and len(on.json()["recovery_codes"]) == 10
    status = c.get("/api/auth/mfa").json()
    assert status["on"] and status["recovery_codes_left"] == 10
    assert c.post("/api/auth/mfa/setup", json={"password": PASSWORD}).status_code == 409
    fresh = c.post("/api/auth/mfa/recovery-codes", json={"otp": code_for(setup["secret"], 1)}).json()["recovery_codes"]
    assert set(fresh).isdisjoint(on.json()["recovery_codes"])
    assert c.post("/api/auth/mfa/disable", json={"password": PASSWORD, "otp": on.json()["recovery_codes"][0]}).status_code == 400
    assert c.post("/api/auth/mfa/disable", json={"password": PASSWORD, "otp": fresh[0]}).status_code == 200
    assert c.get("/api/auth/mfa").json()["on"] is False


def test_required_role_cannot_turn_it_off(world, monkeypatch):
    user = world.user(world.firm())
    c = sign_in(world, user)
    setup = c.post("/api/auth/mfa/setup", json={"password": PASSWORD}).json()
    codes = c.post("/api/auth/mfa/enable", json={"otp": code_for(setup["secret"])}).json()["recovery_codes"]
    monkeypatch.setattr(auth_settings, "mfa_required_roles", "partner")
    r = c.post("/api/auth/mfa/disable", json={"password": PASSWORD, "otp": codes[0]})
    assert r.status_code == 400 and "must stay on" in r.json()["detail"]


def test_reset_needs_a_recent_code_and_ends_the_users_sessions(world):
    firm = world.firm()
    partner, staff = world.user(firm), world.user(firm, role="staff")
    outsider = world.user(world.firm())
    staff_client = sign_in(world, staff)
    s_setup = staff_client.post("/api/auth/mfa/setup", json={"password": PASSWORD}).json()
    assert staff_client.post("/api/auth/mfa/enable", json={"otp": code_for(s_setup["secret"])}).status_code == 200

    p = sign_in(world, partner)
    p_setup = p.post("/api/auth/mfa/setup", json={"password": PASSWORD}).json()
    assert p.post("/api/auth/mfa/enable", json={"otp": code_for(p_setup["secret"])}).status_code == 200
    # enabling counts as a fresh check; make it old
    with SessionLocal() as db:
        for row in db.scalars(select(UserSession).where(UserSession.user_id == partner.id)):
            row.mfa_at = datetime.now(UTC) - timedelta(hours=1)
        db.commit()
    r = p.post(f"/api/auth/users/{staff.id}/mfa/reset")
    assert r.status_code == 403 and r.headers["X-MFA-Required"] == "recent"
    assert p.post("/api/auth/mfa/confirm", json={"otp": code_for(p_setup["secret"], 1)}).status_code == 200
    assert p.post(f"/api/auth/users/{outsider.id}/mfa/reset").status_code == 404
    assert p.post(f"/api/auth/users/{partner.id}/mfa/reset").status_code == 400
    assert staff_client.post(f"/api/auth/users/{partner.id}/mfa/reset").status_code == 403
    done = p.post(f"/api/auth/users/{staff.id}/mfa/reset")
    assert done.status_code == 200 and done.json()["had_two_step"] is True
    assert staff_client.get("/api/auth/me").status_code == 401
    sign_in(world, staff)  # no second step any more
    try:
        from app.model_parts.audit import AuditEvent  # P10's audit log, when present
    except ImportError:
        return
    with SessionLocal() as db:
        event = db.scalars(select(AuditEvent).where(AuditEvent.action == "auth.mfa.reset", AuditEvent.entity_id == str(staff.id))).first()
        assert event is not None and event.actor_user_id == partner.id and event.firm_id == firm.id


def test_refused_passwords_and_codes_never_reach_the_audit_log(world):
    """A refused request is recorded with what was sent; passwords, codes and challenges must not be."""
    try:
        from app.model_parts.audit import AuditEvent  # P10's audit log, when present
    except ImportError:
        pytest.skip("no audit log")
    user = world.user(world.firm())
    c = sign_in(world, user)
    meant, recovery = f"Meant-{uuid.uuid4().hex}", f"abcd-{uuid.uuid4().hex[:4]}"
    challenge = f"made-up-{uuid.uuid4().hex}"
    sent = [
        ("/api/auth/password", {"current_password": PASSWORD, "new_password": "short1"}, 400),
        ("/api/auth/password", {"current_password": PASSWORD, "new_password": PASSWORD}, 400),
        ("/api/auth/password", {"current": PASSWORD, "new": meant[:8]}, 400),  # the older field names
        ("/api/auth/mfa/disable", {"password": PASSWORD, "otp": recovery}, 400),
        ("/api/auth/login/mfa", {"challenge_token": challenge, "otp": recovery}, 401),
        ("/api/auth/login/mfa", {"challenge": challenge, "code": "123456"}, 401),
    ]
    ids = []
    for path, body, status in sent:
        rid = uuid.uuid4().hex
        ids.append(rid)
        assert c.post(path, json=body, headers={"X-Request-ID": rid}).status_code == status
    with SessionLocal() as db:
        events = list(db.scalars(select(AuditEvent).where(AuditEvent.request_id.in_(ids))))
    assert {e.request_id for e in events} == set(ids)  # every refusal was recorded
    for e in events:
        stored = repr((e.body, e.note, e.params, e.before, e.after, e.path))
        for secret in (PASSWORD, meant[:8], recovery, challenge, "123456", "short1"):
            assert secret not in stored, (e.action, stored)


# ---------------------------------------------------------------- CSRF

def test_cross_origin_writes_are_refused(world):
    user = world.user(world.firm())
    c = sign_in(world, user)
    evil = c.post("/api/auth/sessions/sign-out-others", headers={"Origin": "https://evil.example"})
    assert evil.status_code == 403 and "another website" in evil.json()["detail"]
    assert c.post("/api/auth/sessions/sign-out-others", headers={"Referer": "https://evil.example/page"}).status_code == 403
    assert c.post("/api/auth/sessions/sign-out-others", headers={"Origin": "null"}).status_code == 403
    assert c.post("/api/auth/sessions/sign-out-others", headers={"Origin": settings.web_origin}).status_code == 200
    assert c.post("/api/auth/sessions/sign-out-others", headers={"Origin": "http://testserver"}).status_code == 200
    assert c.post("/api/auth/sessions/sign-out-others").status_code == 200  # no browser, no origin
    assert c.get("/api/auth/me", headers={"Origin": "https://evil.example"}).status_code == 200  # reads are not writes
    assert world.client().post("/api/auth/login", headers={"Origin": "https://evil.example"},
                               json={"email": user.email, "password": PASSWORD}).status_code == 403


def test_csrf_rules_directly():
    from app.middleware.csrf import CSRFMiddleware

    m = CSRFMiddleware(None, trusted={"https://app.example.in"}, exempt=("/api/hooks",), require_origin=True, cookie_name="s")
    assert m.allowed("POST", "/api/x", {"origin": "https://app.example.in"})
    assert m.allowed("POST", "/api/x", {"origin": "https://firm.example.com", "host": "firm.example.com"})
    assert m.allowed("POST", "/api/x", {"origin": "https://firm.example.com:443", "x-forwarded-host": "firm.example.com"})
    assert not m.allowed("POST", "/api/x", {"origin": "https://evil.example", "host": "app.example.in"})
    assert m.allowed("POST", "/api/hooks/mail", {"origin": "https://evil.example"})
    assert m.allowed("POST", "/api/x", {})  # no cookie, no origin
    assert not m.allowed("POST", "/api/x", {"cookie": "s=abc"})  # strict mode: a cookie needs an origin
    assert m.allowed("GET", "/api/x", {"origin": "https://evil.example"})


# ---------------------------------------------------------------- housekeeping

def test_purge_job_removes_old_sessions(world):
    from app.jobs import registry
    from app.jobs.registry import JobContext

    user = world.user(world.firm())
    sign_in(world, user)
    with SessionLocal() as db:
        row = db.scalars(select(UserSession).where(UserSession.user_id == user.id)).one()
        row.revoked_at = datetime.now(UTC) - timedelta(days=40)
        db.commit()
        out = registry.get("auth.purge").fn(JobContext(job_id=0, kind="auth.purge", firm_id=None, payload={"days": 30}, attempt=1, db=db))
        db.commit()
        assert out["sessions"] >= 1
        assert db.scalars(select(UserSession).where(UserSession.user_id == user.id)).first() is None
