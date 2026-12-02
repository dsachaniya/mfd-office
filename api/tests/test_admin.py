"""The platform owner's console (package P31): agents by invite, the list in SQL, detail, edits,
suspension with a reason, invites, two-step reset, closure, metrics, logos as files, and support
access: a grant from the agent, a read-only support session, every request audited."""

from __future__ import annotations

import inspect
import secrets
import struct
import time
import zlib
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Annotated

import pytest
from fastapi import Cookie, Request
from fastapi.testclient import TestClient
from sqlalchemy import delete, func, insert, select

from app import deps
from app.config import settings
from app.db import SessionLocal, engine
from app.main import app
from app.model_parts.audit import AuditEvent
from app.model_parts.files import StoredFile
from app.model_parts.mail import MailOutbox
from app.model_parts.sessions import UserMfa, UserSession
from app.model_parts.signup import SignupApplication
from app.model_parts.support_access import SupportGrant, SupportSession
from app.models import Arn, Client, Firm, User
from app.routers import auth as auth_router
from app.security import COOKIE
from app.services import agent_admin, impersonation
from app.services.portfolio import build_book

from tests.account_helpers import accept_invite

PASSWORD = "pytest-admin-pass-123"


# ---------------------------------------------------------------- the two integrator hooks

def _guarded_current_user(request: Request, db: deps.Db,
                          token: Annotated[str | None, Cookie(alias=COOKIE)] = None) -> User:
    """app/deps.current_user with the one line the integrator adds (impersonation.enforce)."""
    user = deps.current_user(request, db, token)
    impersonation.enforce(db, request, user)
    return user


def _can_sign_in_with_reason(db, user: User) -> None:
    """routers/auth._can_sign_in with the integrator's change: a suspended firm's reason is shown."""
    from fastapi import HTTPException

    if not user.is_active or (user.firm_id is None and user.role != "owner"):
        raise HTTPException(401, auth_router.WRONG)
    if user.firm_id:
        firm = db.get(Firm, user.firm_id)
        if not firm or not firm.is_active:
            raise HTTPException(403, agent_admin.sign_in_refusal(db, firm))


@pytest.fixture(scope="module", autouse=True)
def integrated(database):
    """Until the integrator wires the guard into deps.current_user and the reason into
    auth._can_sign_in, apply the same lines here so the behaviour is tested as it will run."""
    overridden = "impersonation" not in inspect.getsource(deps.current_user)
    if overridden:
        app.dependency_overrides[deps.current_user] = _guarded_current_user
    patched = "sign_in_refusal" not in inspect.getsource(auth_router._can_sign_in)
    original = auth_router._can_sign_in
    if patched:
        auth_router._can_sign_in = _can_sign_in_with_reason
    yield
    if overridden:
        app.dependency_overrides.pop(deps.current_user, None)
    if patched:
        auth_router._can_sign_in = original


# ---------------------------------------------------------------- helpers

def login(email: str, password: str | None = None) -> TestClient:
    c = TestClient(app)
    r = c.post("/api/auth/login", json={"email": email, "password": password or settings.seed_password})
    assert r.status_code == 200, r.text
    return c


@pytest.fixture()
def owner() -> TestClient:
    """A fresh owner sign-in: support sessions swap this client's cookie, so it is not shared."""
    return login(settings.seed_owner_email)


def owner_id() -> int:
    with SessionLocal() as db:
        return db.scalar(select(User.id).where(User.email == settings.seed_owner_email))


def last_mail_id() -> int:
    with SessionLocal() as db:
        return db.scalar(select(func.coalesce(func.max(MailOutbox.id), 0)))


def last_audit_id() -> int:
    with SessionLocal() as db:
        return db.scalar(select(func.coalesce(func.max(AuditEvent.id), 0)))


def events_after(after: int, **where) -> list[AuditEvent]:
    with SessionLocal() as db:
        q = select(AuditEvent).where(AuditEvent.id > after)
        for k, v in where.items():
            q = q.where(getattr(AuditEvent, k) == v)
        return list(db.scalars(q.order_by(AuditEvent.id)))


def drop_firm(firm_id: int) -> None:
    from app.integrations.storage import get_storage

    with SessionLocal() as db:
        for f in db.scalars(select(StoredFile).where(StoredFile.firm_id == firm_id)):
            try:
                get_storage(f.backend).delete(f.storage_key)
            except Exception:
                pass
        firm = db.get(Firm, firm_id)
        if firm is not None:
            db.delete(firm)
            db.commit()


class Agent:
    def __init__(self, firm_id: int, email: str, slug: str, name: str):
        self.firm_id, self.email, self.slug, self.name = firm_id, email, slug, name
        self._partner: TestClient | None = None

    @property
    def partner(self) -> TestClient:
        """The partner, signed in after choosing a password from the invite."""
        if self._partner is None:
            self._partner = accept_invite(self.email, PASSWORD)
        return self._partner


@pytest.fixture()
def agent(owner):
    tag = secrets.token_hex(3)
    body = {"firm_name": f"Pytest Console {tag}", "slug": f"pyt-console-{tag}", "arn_code": f"ARN-7{int(tag, 16) % 999999:06d}",
            "partner_name": "Console Partner", "partner_email": f"pyt-console-{tag}@demo.test"}
    r = owner.post("/api/admin/agents", json=body)
    assert r.status_code == 201, r.text
    a = Agent(r.json()["id"], body["partner_email"], body["slug"], body["firm_name"])
    yield a
    drop_firm(a.firm_id)


def png(width: int = 1, height: int = 1, colour: bytes = b"\x0f\x76\x6e") -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    raw = b"".join(b"\x00" + colour * width for _ in range(height))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


# ---------------------------------------------------------------- agents by invite

def test_only_the_owner_reaches_the_console(partner, investor):
    for path in ("/api/admin/agents", "/api/admin/metrics", "/api/admin/agents/1"):
        assert partner.get(path).status_code == 403
        assert investor.get(path).status_code == 403
    assert partner.post("/api/admin/agents/1/suspend", json={"reason": "nope"}).status_code == 403
    assert partner.post("/api/admin/agents/1/impersonate", json={"reason": "nope"}).status_code == 403


def test_a_new_agent_gets_an_invite_and_nobody_types_their_password(owner):
    tag = secrets.token_hex(3)
    email = f"pyt-invite-{tag}@demo.test"
    since = last_mail_id()
    body = {"firm_name": f"Pytest Invite {tag}", "slug": f"pyt-invite-{tag}", "arn_code": "ARN-777001",
            "partner_name": "Invited Partner", "partner_email": email}
    r = owner.post("/api/admin/agents", json={**body, "initial_password": "typed-by-the-owner-123"})
    assert r.status_code == 201, r.text
    firm_id = r.json()["id"]
    try:
        assert r.json()["partner_invite"] == "invited"
        # the typed password is not used for anything
        assert TestClient(app).post("/api/auth/login", json={"email": email, "password": "typed-by-the-owner-123"}).status_code == 401
        partner = accept_invite(email, PASSWORD, since)
        assert partner.get("/api/auth/me").json()["role"] == "partner"
        assert partner.get("/api/clients").json() == []
        # the invite is used: it cannot be sent again
        assert owner.post(f"/api/admin/agents/{firm_id}/invite", json={}).status_code == 409
    finally:
        drop_firm(firm_id)


def test_resend_invite_replaces_the_old_link(owner, agent):
    first = last_mail_id()
    with SessionLocal() as db:
        # let the resend through the one-a-minute rule
        from app.model_parts.auth_tokens import EmailToken

        db.execute(EmailToken.__table__.update().where(EmailToken.firm_id == agent.firm_id)
                   .values(created_at=datetime(2020, 1, 1, tzinfo=UTC)))
        db.commit()
    r = owner.post(f"/api/admin/agents/{agent.firm_id}/invite", json={})
    assert r.status_code == 200, r.text and r.json()["email"] == agent.email
    assert r.json()["email"] == agent.email
    assert owner.post(f"/api/admin/agents/{agent.firm_id}/invite", json={}).status_code == 429
    accept_invite(agent.email, PASSWORD, first)


# ---------------------------------------------------------------- the list

def test_agent_list_aum_matches_the_portfolio_maths(owner):
    agents = owner.get("/api/admin/agents").json()
    demo = next(a for a in agents if a["slug"] == "demo-wealth")
    assert demo["aum"] > 0 and demo["clients"] > 0 and demo["arns"] and demo["partner_email"] == settings.seed_partner_email
    with SessionLocal() as db:
        book = build_book(db, deps.Scope(demo["id"], None, None))
        exact = float(sum((h.value for h in book.open), Decimal(0)))
    assert abs(demo["aum"] - exact) <= 1.0, (demo["aum"], exact)


def test_the_list_of_200_agents_loads_in_under_a_second(owner):
    tag = secrets.token_hex(3)
    with engine.begin() as conn:
        ids = list(conn.execute(insert(Firm).returning(Firm.id), [
            {"name": f"Pytest Scale {tag} {i:03d}", "slug": f"pyt-scale-{tag}-{i:03d}", "brand_color": "#0f766e", "is_active": True}
            for i in range(200)]).scalars())
        conn.execute(insert(Arn), [{"firm_id": f, "code": f"ARN-{900000 + i}", "holder_name": "Scale", "is_primary": True}
                                   for i, f in enumerate(ids)])
        conn.execute(insert(User), [{"firm_id": f, "email": f"pyt-scale-{tag}-{i}@demo.test", "name": f"Scale {i}",
                                     "password_hash": "x", "role": "partner", "is_active": True} for i, f in enumerate(ids)])
        conn.execute(insert(Client), [{"firm_id": f, "name": f"Scale client {i}-{k}", "tax_status": "Individual",
                                       "kyc_status": "pending", "bse_status": "none", "nse_status": "none", "is_family_head": False}
                                      for i, f in enumerate(ids) for k in range(5)])
    try:
        owner.get("/api/admin/agents")  # warm up
        started = time.perf_counter()
        r = owner.get("/api/admin/agents")
        took = time.perf_counter() - started
        assert r.status_code == 200
        rows = [a for a in r.json() if a["id"] in set(ids)]
        assert len(rows) == 200 and all(a["clients"] == 5 and len(a["arns"]) == 1 and a["partner"] for a in rows)
        assert took < 1.0, f"the agent list took {took:.2f}s"
    finally:
        with engine.begin() as conn:
            conn.execute(delete(Firm).where(Firm.id.in_(ids)))


def test_metrics_count_firms_trials_mrr_and_aum(owner):
    m = owner.get("/api/admin/metrics").json()
    for key in ("firms", "active", "suspended", "closing", "trials", "paying", "mrr", "arr", "aum", "clients", "buckets"):
        assert key in m, key
    agents = owner.get("/api/admin/agents").json()
    assert m["firms"] == len(agents) and m["aum"] > 0
    assert abs(m["aum"] - sum(a["aum"] for a in agents)) < 1


# ---------------------------------------------------------------- detail and edits

def test_detail_shows_the_agent_and_edits_are_audited(owner, agent):
    d = owner.get(f"/api/admin/agents/{agent.firm_id}").json()
    for key in ("profile", "arn_list", "subscription", "usage", "last_ingest", "failed_jobs", "audit", "team_logins",
                "support", "closure", "suspension"):
        assert key in d, key
    assert d["arn_list"][0]["is_primary"] and d["team_logins"][0]["invite"] == "invited"
    assert any(e["action"] == "firm.create" for e in d["audit"])
    assert d["usage"]["clients"]["used"] == 0

    since = last_audit_id()
    r = owner.patch(f"/api/admin/agents/{agent.firm_id}", json={"name": "Renamed Console Firm", "brand_color": "#123456",
                                                                "slug": agent.slug + "-x"})
    assert r.status_code == 200, r.text
    assert (r.json()["name"], r.json()["brand_color"], r.json()["slug"]) == ("Renamed Console Firm", "#123456", agent.slug + "-x")
    ev = events_after(since, action="firm.update")
    assert ev and ev[-1].before["name"] == agent.name and ev[-1].after["name"] == "Renamed Console Firm"
    assert owner.patch(f"/api/admin/agents/{agent.firm_id}", json={"slug": "demo-wealth"}).status_code == 409
    # a taken link name with other changes that flush first is a 409 too, and nothing is changed
    new = agent.email.replace("@", "-slug@")
    r = owner.patch(f"/api/admin/agents/{agent.firm_id}", json={"slug": "demo-wealth", "partner_email": new, "name": "Not Saved"})
    assert r.status_code == 409, r.text
    r = owner.patch(f"/api/admin/agents/{agent.firm_id}", json={"slug": "demo-wealth", "is_active": False})
    assert r.status_code == 409, r.text
    d = owner.get(f"/api/admin/agents/{agent.firm_id}").json()
    assert d["name"] == "Renamed Console Firm" and d["partner_email"] == agent.email and d["is_active"]
    assert owner.patch(f"/api/admin/agents/{agent.firm_id}", json={"brand_color": "red"}).status_code == 422
    assert owner.get("/api/admin/agents/999999999").status_code == 404


def test_partner_email_change_invites_a_new_partner_and_asks_a_signed_in_one_to_confirm(owner, agent):
    new = agent.email.replace("@", "-new@")
    since = last_mail_id()
    r = owner.patch(f"/api/admin/agents/{agent.firm_id}", json={"partner_email": new})
    assert r.status_code == 200, r.text
    assert r.json()["partner_email"] == new and r.json()["partner_email_change"] == "invited"
    accept_invite(new, PASSWORD, since)  # the invite went to the new address
    # now the login is in use: it moves only when the newer address confirms
    newer = agent.email.replace("@", "-newer@")
    r = owner.patch(f"/api/admin/agents/{agent.firm_id}", json={"partner_email": newer})
    assert r.json()["partner_email_change"] == "confirm" and r.json()["partner_email"] == new
    assert owner.patch(f"/api/admin/agents/{agent.firm_id}", json={"partner_email": settings.seed_partner_email}).status_code == 409


# ---------------------------------------------------------------- suspension

def test_a_suspended_firm_sees_the_reason_and_cannot_sign_in(owner, agent):
    partner = agent.partner
    assert partner.get("/api/auth/me").status_code == 200
    since = last_audit_id()
    r = owner.post(f"/api/admin/agents/{agent.firm_id}/suspend", json={"reason": "Unpaid invoice for March"})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "suspended" and r.json()["suspended_reason"] == "Unpaid invoice for March"
    assert events_after(since, action="firm.suspend")
    # signed out at once, and the sign-in names the reason
    assert partner.get("/api/auth/me").status_code == 401
    r = TestClient(app).post("/api/auth/login", json={"email": agent.email, "password": PASSWORD})
    assert r.status_code == 403 and "Unpaid invoice for March" in r.json()["detail"]
    assert TestClient(app).get(f"/api/public/brand/{agent.slug}").status_code == 404
    assert owner.get(f"/api/admin/agents/{agent.firm_id}").json()["suspension"]["reason"] == "Unpaid invoice for March"
    assert owner.post(f"/api/admin/agents/{agent.firm_id}/suspend", json={"reason": ""}).status_code == 422

    r = owner.post(f"/api/admin/agents/{agent.firm_id}/reactivate")
    assert r.status_code == 200 and r.json()["status"] == "active" and r.json()["suspended_reason"] is None
    assert TestClient(app).post("/api/auth/login", json={"email": agent.email, "password": PASSWORD}).status_code == 200


def test_switching_off_without_a_reason_still_blocks_sign_in(owner, agent):
    agent.partner  # noqa: B018 - sets the password
    assert owner.patch(f"/api/admin/agents/{agent.firm_id}", json={"is_active": False}).status_code == 200
    r = TestClient(app).post("/api/auth/login", json={"email": agent.email, "password": PASSWORD})
    assert r.status_code == 403
    assert owner.patch(f"/api/admin/agents/{agent.firm_id}", json={"is_active": True}).status_code == 200


# ---------------------------------------------------------------- two-step reset, closure

def test_owner_resets_a_partners_two_step_and_it_is_audited(owner, agent):
    partner = agent.partner
    with SessionLocal() as db:
        uid = db.scalar(select(User.id).where(User.email == agent.email))
        db.add(UserMfa(user_id=uid, secret="JBSWY3DPEHPK3PXP", enabled_at=datetime.now(UTC)))
        db.commit()
    since = last_audit_id()
    r = owner.post(f"/api/admin/agents/{agent.firm_id}/reset-2fa", json={})
    assert r.status_code == 200 and r.json()["had_two_step"] is True
    with SessionLocal() as db:
        assert db.get(UserMfa, uid) is None
    ev = events_after(since, action="auth.mfa.reset")
    assert ev and ev[-1].entity_id == str(uid) and ev[-1].firm_id == agent.firm_id
    assert partner.get("/api/auth/me").status_code == 401  # their sessions ended
    # a login of another firm is not this firm's
    with SessionLocal() as db:
        other = db.scalar(select(User.id).where(User.email == settings.seed_partner_email))
    assert owner.post(f"/api/admin/agents/{agent.firm_id}/reset-2fa", json={"user_id": other}).status_code == 404


def test_owner_starts_and_cancels_a_firm_closure(owner, agent):
    assert owner.post(f"/api/admin/agents/{agent.firm_id}/closure", json={"firm_name": "wrong"}).status_code == 400
    r = owner.post(f"/api/admin/agents/{agent.firm_id}/closure", json={"firm_name": agent.name})
    assert r.status_code == 200 and r.json()["closing"] is True
    assert owner.get(f"/api/admin/agents/{agent.firm_id}").json()["status"] == "closing"
    r = owner.delete(f"/api/admin/agents/{agent.firm_id}/closure")
    assert r.status_code == 200 and r.json()["closing"] is False
    assert owner.get(f"/api/admin/agents/{agent.firm_id}").json()["status"] == "active"


# ---------------------------------------------------------------- logos

def test_logos_are_kept_as_files_and_served_by_url(agent):
    partner = agent.partner
    import base64

    first = "data:image/png;base64," + base64.b64encode(png()).decode()
    r = partner.put("/api/branding", json={"logo": first})
    assert r.status_code == 200, r.text
    url = r.json()["logo"]
    assert url.startswith("/api/public/logos/")
    got = TestClient(app).get(url)
    assert got.status_code == 200 and got.headers["content-type"] == "image/png" and got.content == png()
    assert TestClient(app).get(f"/api/public/brand/{agent.slug}").json()["logo"] == url
    # an upload replaces it; the old one is no longer served
    r = partner.post("/api/branding/logo", files={"file": ("logo.png", png(2, 2), "image/png")})
    assert r.status_code == 200, r.text
    assert r.json()["logo"] != url and TestClient(app).get(url).status_code == 404
    assert TestClient(app).get(r.json()["logo"]).status_code == 200
    assert partner.post("/api/branding/logo", files={"file": ("x.svg", b"<svg></svg>", "image/svg+xml")}).status_code == 415
    assert partner.put("/api/branding", json={"logo": "data:image/svg+xml;base64,AAAA"}).status_code == 400
    assert partner.put("/api/branding", json={"logo": ""}).json()["logo"] is None
    assert TestClient(app).get(r.json()["logo"]).status_code == 404


def test_old_data_url_logos_move_to_storage(owner, agent):
    import base64

    with SessionLocal() as db:
        db.get(Firm, agent.firm_id).logo = "data:image/png;base64," + base64.b64encode(png(3, 1)).decode()
        db.commit()
    r = owner.post("/api/admin/logos/move")
    assert r.status_code == 200 and r.json()["moved"] >= 1
    with SessionLocal() as db:
        url = db.get(Firm, agent.firm_id).logo
    assert url.startswith("/api/public/logos/") and TestClient(app).get(url).content == png(3, 1)


# ---------------------------------------------------------------- support access

def test_impersonation_needs_a_grant_is_read_only_and_every_request_is_audited(owner, agent):
    partner = agent.partner
    me = owner_id()
    pick = {"reason": "Helping with a registrar upload"}
    # no grant: refused
    assert owner.post(f"/api/admin/agents/{agent.firm_id}/impersonate", json=pick).status_code == 403
    # staff and investors cannot grant; the partner can
    r = partner.post("/api/support-access", json={})
    assert r.status_code == 201, r.text
    grant = r.json()
    assert grant["open"] and grant["allow_write"] is False
    hours = (datetime.fromisoformat(grant["expires_at"]) - datetime.fromisoformat(grant["created_at"])).total_seconds() / 3600
    assert round(hours) == 24
    # a view-only grant does not allow changes
    assert owner.post(f"/api/admin/agents/{agent.firm_id}/impersonate", json={**pick, "write": True}).status_code == 403

    since = last_audit_id()
    r = owner.post(f"/api/admin/agents/{agent.firm_id}/impersonate", json=pick)
    assert r.status_code == 200, r.text and r.json()["read_only"] is True
    assert r.json()["read_only"] is True and r.json()["as_user"]["role"] == "partner"
    support_id = r.json()["support_session_id"]
    status = owner.get("/api/impersonation/status").json()
    assert status["active"] and status["read_only"] and status["firm"] == agent.name

    # reads work and are recorded with the impersonator
    assert owner.get("/api/auth/me").json()["email"] == agent.email
    assert owner.get("/api/clients").status_code == 200
    views = events_after(since, action="support.view", impersonator_user_id=me)
    assert {e.route for e in views} >= {"/api/auth/me", "/api/clients"}
    assert all(e.firm_id == agent.firm_id and e.actor_role == "partner" for e in views)

    # writes are refused, and the refusals are recorded with the impersonator
    assert owner.post("/api/research/news", json={"title": "Written by support"}).status_code == 403
    assert owner.put("/api/branding", json={"slug": agent.slug + "-y"}).status_code == 403
    refused = events_after(since, action="support.write_refused", impersonator_user_id=me)
    assert len(refused) == 2 and all(e.status_code == 403 for e in refused)
    assert partner.get("/api/research/news").json()["rows"] == [] or all(
        n["title"] != "Written by support" for n in partner.get("/api/research/news").json()["rows"])
    # the console itself is out of reach while acting as the partner
    assert owner.get("/api/admin/agents").status_code == 403

    # the partner sees who looked
    seen = partner.get("/api/support-access").json()
    assert seen["sessions"][0]["id"] == support_id and seen["sessions"][0]["impersonator"]

    # ending gives the owner their own session back
    r = owner.post("/api/impersonation/end")
    assert r.status_code == 200 and r.json()["back_to_console"] is True
    assert owner.get("/api/admin/agents").status_code == 200
    assert owner.get("/api/impersonation/status").json()["active"] is False
    with SessionLocal() as db:
        assert db.get(SupportSession, support_id).ended_at is not None


def test_revoking_the_grant_ends_a_support_session_at_once(owner, agent):
    partner = agent.partner
    grant = partner.post("/api/support-access", json={"hours": 2}).json()
    assert owner.post(f"/api/admin/agents/{agent.firm_id}/impersonate", json={"reason": "Checking a report"}).status_code == 200
    assert owner.get("/api/clients").status_code == 200
    r = partner.delete(f"/api/support-access/{grant['id']}")
    assert r.status_code == 200 and r.json()["sessions_ended"] == 1
    assert owner.get("/api/clients").status_code == 401
    assert owner.post(f"/api/admin/agents/{agent.firm_id}/impersonate", json={"reason": "again"}).status_code == 401
    # an expired grant also stops the session
    owner2 = login(settings.seed_owner_email)
    partner.post("/api/support-access", json={"hours": 1})
    assert owner2.post(f"/api/admin/agents/{agent.firm_id}/impersonate", json={"reason": "Expiry check"}).status_code == 200
    with SessionLocal() as db:
        db.execute(SupportGrant.__table__.update().where(SupportGrant.firm_id == agent.firm_id, SupportGrant.revoked_at.is_(None))
                   .values(expires_at=datetime(2020, 1, 1, tzinfo=UTC)))
        db.commit()
    assert owner2.get("/api/clients").status_code == 401


def test_a_grant_that_allows_changes_still_keeps_account_and_billing_out_of_reach(owner, agent):
    partner = agent.partner
    assert partner.post("/api/support-access", json={"allow_write": True, "note": "Please fix my ARN"}).status_code == 201
    me = owner_id()
    since = last_audit_id()
    r = owner.post(f"/api/admin/agents/{agent.firm_id}/impersonate", json={"reason": "Fixing data", "write": True})
    assert r.status_code == 200 and r.json()["read_only"] is False
    made = owner.post("/api/research/news", json={"title": "Added by support"})
    assert made.status_code in (200, 201), made.text
    assert owner.delete(f"/api/research/news/{made.json()['id']}").status_code in (200, 204)
    writes = [e for e in events_after(since, impersonator_user_id=me) if e.method in ("POST", "DELETE") and "news" in (e.route or "")]
    assert len(writes) == 2 and all(e.actor_role == "partner" for e in writes)
    for path, body in (("/api/auth/password", {"current_password": PASSWORD, "new_password": "something-else-123"}),
                       ("/api/support-access", {"hours": 100})):
        assert owner.post(path, json=body).status_code == 403, path
    assert owner.post("/api/impersonation/end").json()["back_to_console"] is True


def test_only_a_partner_gives_support_access(owner, agent, investor):
    assert investor.post("/api/support-access", json={}).status_code == 403
    assert agent.partner.post("/api/support-access", json={"hours": 24 * 30}).status_code == 400
    assert agent.partner.delete("/api/support-access/999999999").status_code == 404
    assert TestClient(app).post("/api/impersonation/end").status_code == 400


def test_support_with_changes_allowed_cannot_make_logins_or_touch_secrets(owner, agent):
    """A login made during support would outlive the grant: logins, secrets, exports and messages stay refused."""
    partner = agent.partner
    assert partner.post("/api/support-access", json={"allow_write": True}).status_code == 201
    client_id = partner.post("/api/clients", json={"name": "Support Check Client"}).json().get("id")
    r = owner.post(f"/api/admin/agents/{agent.firm_id}/impersonate", json={"reason": "Fixing data", "write": True})
    assert r.status_code == 200 and r.json()["read_only"] is False
    me = owner_id()
    since = last_audit_id()
    refused = [
        ("post", "/api/settings/team", {"name": "Back Door", "email": f"backdoor-{agent.slug}@demo.test", "role": "staff"}),
        ("post", "/api/settings/team/1/password", {"password": "x" * 12}),
        ("post", "/api/settings/investor-logins/1/invite", {}),
        ("post", "/api/rta/passwords", {"rta": "CAMS", "password": "secret"}),
        ("put", "/api/mailback/credentials/CAMS", {}),
        ("post", "/api/domains", {"domain": "support.example.com"}),
        ("post", "/api/data/exports", {}),
        ("post", "/api/hierarchy/people", {}),
        ("post", "/api/risk/requests", {"client_ids": [client_id or 1]}),
        ("post", "/api/segments/export", {}),
        ("post", f"/api/clients/{client_id or 1}/portal-login", {"email": f"portal-{agent.slug}@demo.test"}),
        ("post", f"/api/clients/{client_id or 1}/portal-login/reset", {}),
        ("post", "/api/hierarchy/roles", {}),  # not on the allow-list: refused
    ]
    for method, path, body in refused:
        assert getattr(owner, method)(path, json=body).status_code == 403, path
    assert len(events_after(since, action="support.write_refused", impersonator_user_id=me)) == len(refused)
    with SessionLocal() as db:
        assert db.scalar(select(User.id).where(User.email == f"backdoor-{agent.slug}@demo.test")) is None
        # the support sign-in never counts as a recent two-step check
        ss = db.get(SupportSession, r.json()["support_session_id"])
        row = db.get(UserSession, ss.session_id)
        assert row.mfa_at < datetime.now(UTC) - timedelta(days=365)
    # client records can still be put right
    if client_id:
        assert owner.patch(f"/api/clients/{client_id}", json={"name": "Support Check Client Fixed"}).status_code == 200
    assert owner.post("/api/impersonation/end").json()["back_to_console"] is True


def test_the_write_allow_list_fails_closed():
    w = impersonation.write_allowed
    assert w("/api/clients/5", "/api/clients/{client_id}") and w("/api/research/news")
    for path in ("/api/settings/team", "/api/settings/team/3/password", "/api/clients/5/portal-login/invite",
                 "/api//clients/5/portal-login/", "/api/rta/passwords", "/api/data/requests/2/erase", "/api/brand-new"):
        assert not w(path), path


def test_a_support_session_that_ends_by_sign_out_shows_as_ended(owner, agent):
    partner = agent.partner
    assert partner.post("/api/support-access", json={}).status_code == 201
    r = owner.post(f"/api/admin/agents/{agent.firm_id}/impersonate", json={"reason": "Sign-out check"})
    support_id = r.json()["support_session_id"]
    assert owner.post("/api/auth/logout").status_code in (200, 204)
    seen = partner.get("/api/support-access").json()["sessions"]
    mine = next(s for s in seen if s["id"] == support_id)
    assert mine["open"] is False and mine["end_reason"] == "logout" and mine["ended_at"]
    detail = login(settings.seed_owner_email).get(f"/api/admin/agents/{agent.firm_id}").json()
    assert next(s for s in detail["support"]["sessions"] if s["id"] == support_id)["open"] is False


def test_a_support_session_that_ran_out_still_hands_the_owner_back(owner, agent):
    partner = agent.partner
    assert partner.post("/api/support-access", json={}).status_code == 201
    r = owner.post(f"/api/admin/agents/{agent.firm_id}/impersonate", json={"reason": "Expiry check"})
    support_id = r.json()["support_session_id"]
    with SessionLocal() as db:
        ss = db.get(SupportSession, support_id)
        row = db.get(UserSession, ss.session_id)
        row.expires_at = datetime.now(UTC) - timedelta(minutes=1)
        db.commit()
        token = impersonation.make_token(row, db.get(User, ss.target_user_id), db.get(User, ss.impersonator_id))
    owner.cookies.set(COOKIE, token, domain="testserver.local")
    assert owner.get("/api/clients").status_code == 401
    assert owner.get("/api/impersonation/status").json() == {"active": False, "ended": True}
    r = owner.post("/api/impersonation/end")
    assert r.status_code == 200 and r.json()["back_to_console"] is True
    assert owner.get("/api/admin/agents").status_code == 200
    with SessionLocal() as db:
        assert db.get(SupportSession, support_id).ended_at is not None


def test_support_sessions_are_refused_until_the_guard_is_wired(owner, agent):
    if "impersonation" in inspect.getsource(deps.current_user):
        pytest.skip("app/deps.current_user runs the guard")
    assert agent.partner.post("/api/support-access", json={}).status_code == 201
    app.dependency_overrides.pop(deps.current_user, None)
    try:
        r = owner.post(f"/api/admin/agents/{agent.firm_id}/impersonate", json={"reason": "Unwired check"})
    finally:
        app.dependency_overrides[deps.current_user] = _guarded_current_user
    assert r.status_code == 503 and r.json()["detail"] == impersonation.NOT_WIRED


@pytest.fixture()
def applicant():
    """A firm that signed itself up and waits for the owner's review: off, but not suspended."""
    tag = secrets.token_hex(3)
    digits = f"{int(tag, 16) % 999999:06d}"
    with SessionLocal() as db:
        firm = Firm(name=f"Pytest Applicant {tag}", slug=f"pyt-applicant-{tag}", is_active=False, status="pending_review")
        db.add(firm)
        db.flush()
        user = User(firm_id=firm.id, email=f"pyt-applicant-{tag}@demo.test", name="Applicant", role="partner",
                    password_hash="x", is_active=False)
        db.add(user)
        db.flush()
        db.add(SignupApplication(firm_id=firm.id, user_id=user.id, status="pending_review", mobile="9999999999",
                                 state_code="27", arn_code=f"ARN-8{digits}", arn_key=f"8{digits}",
                                 arn_valid_till=date(2030, 1, 1)))
        db.commit()
        firm_id = firm.id
    yield firm_id
    drop_firm(firm_id)


def test_a_firm_waiting_for_review_is_not_suspended_and_cannot_be_reactivated(owner, applicant):
    row = next(a for a in owner.get("/api/admin/agents").json() if a["id"] == applicant)
    assert row["status"] == "pending_review"
    assert owner.post(f"/api/admin/agents/{applicant}/reactivate").status_code == 409
    assert owner.patch(f"/api/admin/agents/{applicant}", json={"is_active": True}).status_code == 409
    assert owner.post(f"/api/admin/agents/{applicant}/suspend", json={"reason": "Not yet"}).status_code == 409
    with SessionLocal() as db:
        firm = db.get(Firm, applicant)
        assert firm.is_active is False and firm.status == "pending_review"
        assert "waiting" in agent_admin.sign_in_refusal(db, firm)
        rows = agent_admin.agent_rows(db, [applicant])
        assert agent_admin.firm_status(firm, "pending_review") == "pending_review" and rows[0]["status"] == "pending_review"
        slug = firm.slug
        counted = agent_admin.metrics(db)
    assert counted["pending_review"] >= 1 and counted["suspended"] == sum(
        1 for a in counted["agents"] if a["status"] == "suspended")
    assert TestClient(app).get(f"/api/public/brand/{slug}").status_code == 404


def test_aum_tracked_counts_units_the_way_build_book_does():
    """Partial history: a redemption before any purchase on file is a gap, not negative units that
    later purchases cancel. The owner's AUM tracked equals build_book's open value, row for row."""
    from sqlalchemy.orm import Session

    from app.models import Folio, Scheme, Transaction

    connection = engine.connect()
    outer = connection.begin()
    db = Session(bind=connection, join_transaction_mode="create_savepoint")
    try:
        a, b = db.scalars(select(Scheme).where(Scheme.nav.is_not(None), Scheme.nav > 0).order_by(Scheme.id).limit(2))
        firm = Firm(name="AUM rule test", slug=f"aum-{secrets.token_hex(3)}")
        db.add(firm)
        db.flush()
        client = Client(firm_id=firm.id, name="Partial History")
        db.add(client)
        db.flush()
        mine = Folio(client_id=client.id, amc_id=a.amc_id, folio_no="P1", held_via="agent")
        outside = Folio(client_id=client.id, amc_id=b.amc_id, folio_no="X1", held_via="external")
        db.add_all([mine, outside])
        db.flush()

        def txn(folio, scheme, day, kind, units, **kw):
            db.add(Transaction(firm_id=firm.id, client_id=client.id, folio_id=folio.id, scheme_id=scheme.id,
                               date=day, type=kind, units=Decimal(units), nav=Decimal(10),
                               amount=Decimal(units) * 10, **kw))

        txn(mine, a, date(2024, 1, 5), "redemption", "370.23")  # sold before any purchase on file
        txn(mine, a, date(2024, 2, 5), "sip", "400")
        txn(mine, a, date(2024, 3, 5), "sip", "340.47")
        txn(mine, a, date(2024, 4, 5), "redemption", "100")
        txn(mine, b, date(2024, 1, 5), "purchase", "50")
        txn(mine, b, date(2024, 2, 5), "redemption", "80")  # oversold: the holding ends at zero
        txn(mine, b, date(2024, 3, 5), "purchase", "20")
        txn(mine, b, date(2024, 3, 6), "purchase", "999", rta_status="reversed")  # never counts
        txn(outside, b, date(2024, 1, 5), "purchase", "1000")  # held elsewhere: not the agent's AUM
        db.flush()

        exact = sum((h.value for h in build_book(db, deps.Scope(firm.id, None, None)).open), Decimal(0))
        assert exact == Decimal("640.47") * a.nav + Decimal(20) * b.nav
        assert agent_admin.aum_by_firm(db, [firm.id])[firm.id] == pytest.approx(exact, abs=Decimal("0.01"))
    finally:
        db.close()
        outer.rollback()
        connection.close()


def test_a_support_session_may_run_segment_rules_and_every_run_is_recorded(owner, agent):
    """POST /api/segments/run only reads (access.READ_POSTS): a read-only support session may run it, and
    every run is written down once as support.view with the impersonator, with or without changes allowed."""
    partner = agent.partner
    me = owner_id()
    rules = {"rules": {"match": "all", "rules": []}}
    for allow_write in (False, True):
        assert partner.post("/api/support-access", json={"allow_write": allow_write}).status_code == 201
        since = last_audit_id()
        r = owner.post(f"/api/admin/agents/{agent.firm_id}/impersonate",
                       json={"reason": "Checking a segment", "write": allow_write})
        assert r.status_code == 200 and r.json()["read_only"] is (not allow_write), r.text
        ran = owner.post("/api/segments/run", json=rules)
        assert ran.status_code == 200, ran.text
        runs = [e for e in events_after(since, impersonator_user_id=me) if e.route == "/api/segments/run"]
        assert [e.action for e in runs] == ["support.view"], [(e.action, e.status_code) for e in runs]
        assert runs[0].firm_id == agent.firm_id and runs[0].actor_role == "partner"
        assert events_after(since, action="support.write_refused", impersonator_user_id=me) == []
        assert owner.post("/api/impersonation/end").json()["back_to_console"] is True
