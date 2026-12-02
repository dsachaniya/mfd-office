"""The audit log: automatic records, redaction, firm walls, append-only, retention, CSV.

Runs against the seeded dev database. Audit rows cannot be deleted (that is the
point), so every request here carries an X-Request-ID starting "test-audit-" and
the rows it leaves are easy to tell apart."""

import csv
import io
import random
import secrets
import string
import uuid
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from fastapi import Request
from fastapi.testclient import TestClient
from sqlalchemy import delete, select, text
from sqlalchemy.exc import DBAPIError

from app import audit
from app.config import settings
from app.db import SessionLocal
from app.jobs.handlers.audit import purge, purge_audit
from app.jobs.registry import JobContext
from app.main import app
from app.model_parts.audit import AuditEvent
from app.model_parts.sessions import UserMfa
from app.models import Arn, Firm, User
from app.security import hash_password
from app.services import totp

PROXY = ("127.0.0.1", 41000)  # the web app's /api proxy, a trusted hop by default


def rid() -> str:
    return f"test-audit-{uuid.uuid4().hex[:12]}"


def sign_in(email: str, password: str, client=PROXY) -> TestClient:
    c = TestClient(app, client=client)
    r = c.post("/api/auth/login", json={"email": email, "password": password}, headers={"X-Request-ID": rid()})
    assert r.status_code == 200, r.text
    return c


def events(request_id: str) -> list[AuditEvent]:
    with SessionLocal() as db:
        return list(db.scalars(select(AuditEvent).where(AuditEvent.request_id == request_id).order_by(AuditEvent.id)))


def one(request_id: str) -> AuditEvent:
    found = events(request_id)
    assert len(found) == 1, [e.action for e in found]
    return found[0]


def random_pan() -> str:
    letters = "".join(random.choices(string.ascii_uppercase, k=5))
    return f"{letters}{random.randint(1000, 9999)}{random.choice(string.ascii_uppercase)}"


@pytest.fixture(scope="module")
def office() -> TestClient:
    """The demo partner, signed in through the trusted proxy address."""
    return sign_in(settings.seed_partner_email, settings.seed_password)


@pytest.fixture(scope="module")
def demo_partner() -> User:
    with SessionLocal() as db:
        return db.scalar(select(User).where(User.email == settings.seed_partner_email))


@pytest.fixture(scope="module")
def other_firm():
    """A second firm with its own partner, deleted afterwards (its audit rows stay)."""
    password = secrets.token_urlsafe(12)
    email = f"audit-{secrets.token_hex(4)}@other.test"
    with SessionLocal() as db:
        firm = Firm(name="Audit Test Firm")
        db.add(firm)
        db.flush()
        db.add(Arn(firm_id=firm.id, code="ARN-778", holder_name="Audit Test", is_primary=True))
        db.add(User(firm_id=firm.id, email=email, name="Other Partner", role="partner", password_hash=hash_password(password)))
        db.commit()
        firm_id = firm.id
    yield sign_in(email, password), firm_id
    with SessionLocal() as db:
        db.execute(delete(Firm).where(Firm.id == firm_id))
        db.commit()


@pytest.fixture(scope="module")
def staff(demo_partner):
    password = secrets.token_urlsafe(12)
    email = f"audit-staff-{secrets.token_hex(4)}@demo.test"
    with SessionLocal() as db:
        user = User(firm_id=demo_partner.firm_id, email=email, name="Audit Staff", role="staff", password_hash=hash_password(password))
        db.add(user)
        db.commit()
        user_id = user.id
    yield sign_in(email, password)
    with SessionLocal() as db:
        db.execute(delete(User).where(User.id == user_id))
        db.commit()


@pytest.fixture(scope="module")
def owner() -> TestClient:
    return sign_in(settings.seed_owner_email, settings.seed_password)


@pytest.fixture(scope="module")
def deleted_client(office):
    """A client made, given a portal login, then deleted, as a browser behind the proxy would."""
    secret = f"Sup3r-{secrets.token_hex(8)}"
    pan = random_pan()
    made = office.post("/api/clients", json={"name": "Audit Probe Client", "pan": pan}, headers={"X-Request-ID": (create_rid := rid())})
    assert made.status_code == 201, made.text
    client_id = made.json()["id"]
    login = office.post(
        f"/api/clients/{client_id}/portal-login",
        json={"email": f"probe-{secrets.token_hex(4)}@demo.test", "password": secret},
        headers={"X-Request-ID": (login_rid := rid())},
    )
    assert login.status_code == 200, login.text
    gone = office.delete(
        f"/api/clients/{client_id}",
        headers={"X-Request-ID": (delete_rid := rid()), "X-Forwarded-For": "198.51.100.9, 203.0.113.7", "User-Agent": "audit-test"},
    )
    assert gone.status_code == 204, gone.text
    assert gone.headers["x-request-id"] == delete_rid
    return {"id": client_id, "pan": pan, "secret": secret, "create": create_rid, "login": login_rid, "delete": delete_rid}


# ---------------------------------------------------------------- the acceptance cases

def test_deleting_a_client_records_actor_ip_and_id(deleted_client, demo_partner):
    e = one(deleted_client["delete"])
    assert e.action == "client.delete" and e.entity == "client" and e.entity_id == str(deleted_client["id"])
    assert e.actor_user_id == demo_partner.id and e.actor_role == "partner" and e.firm_id == demo_partner.firm_id
    # the rightmost address the trusted proxy did not add; the one to its left could be typed by anyone
    assert e.ip == "203.0.113.7"
    assert e.method == "DELETE" and e.route == "/api/clients/{client_id}" and e.params == {"client_id": str(deleted_client["id"])}
    assert e.path == f"/api/clients/{deleted_client['id']}" and e.status_code == 204 and e.user_agent == "audit-test"

    made = one(deleted_client["create"])
    assert made.action == "client.create" and made.entity_id == str(deleted_client["id"])
    assert made.body["pan"] == f"XXXXX{deleted_client['pan'][5:9]}X"


def test_a_password_in_a_body_is_never_stored(deleted_client):
    e = one(deleted_client["login"])
    assert e.action == "client.portal_login" and e.entity_id == str(deleted_client["id"])
    assert e.body["password"] == "[removed]" and e.body["email"].startswith("probe-")
    with SessionLocal() as db:
        leaked = db.scalar(
            text("SELECT count(*) FROM audit_events WHERE CAST(audit_events.* AS text) LIKE :s"),
            {"s": f"%{deleted_client['secret']}%"},
        )
        assert leaked == 0
        leaked_pan = db.scalar(
            text("SELECT count(*) FROM audit_events WHERE CAST(audit_events.* AS text) LIKE :s"),
            {"s": f"%{deleted_client['pan']}%"},
        )
        assert leaked_pan == 0


def test_partner_cannot_read_another_firms_events(office, other_firm, deleted_client, demo_partner):
    theirs, their_firm = other_firm
    mine = office.get("/api/audit", params={"entity": "client", "entity_id": deleted_client["id"]}).json()["events"]
    assert {e["action"] for e in mine} >= {"client.create", "client.delete"}

    # the other firm sees none of it, and only its own rows
    seen = theirs.get("/api/audit", params={"entity": "client", "entity_id": deleted_client["id"]})
    assert seen.status_code == 200 and seen.json()["events"] == []
    everything = theirs.get("/api/audit", params={"limit": 500}).json()["events"]
    assert everything and all(e["firm_id"] == their_firm for e in everything)
    assert any(e["action"] == "auth.login" for e in everything)
    exported = list(csv.reader(io.StringIO(theirs.get("/api/audit/export").text.lstrip("\ufeff"))))[1:]
    assert exported and all(row[2] == str(their_firm) for row in exported)
    facets = theirs.get("/api/audit/facets").json()
    assert demo_partner.id not in {a["id"] for a in facets["actors"]}
    # nor the owner's view
    assert theirs.get("/api/admin/audit").status_code == 403


def test_staff_and_investors_cannot_read_the_audit_page(staff, investor):
    for who in (staff, investor):
        for path in ("/api/audit", "/api/audit/export", "/api/audit/facets", "/api/admin/audit"):
            assert who.get(path).status_code == 403, path
    assert TestClient(app).get("/api/audit").status_code == 401


def test_running_segment_rules_is_not_logged_as_a_change(office):
    """POST /api/segments/run only reads (access.READ_POSTS): opening the Segments page writes no 'Added run'."""
    r = office.post("/api/segments/run", json={"rules": {"match": "all", "rules": []}}, headers={"X-Request-ID": (req := rid())})
    assert r.status_code == 200, r.text
    assert audit.audit_settings.enabled and events(req) == []


def test_the_owner_sees_every_firm(owner, deleted_client, other_firm, demo_partner):
    _, their_firm = other_firm
    r = owner.get("/api/admin/audit", params={"firm_id": demo_partner.firm_id, "entity": "client", "entity_id": deleted_client["id"]})
    assert r.status_code == 200
    rows = r.json()["events"]
    assert {e["action"] for e in rows} >= {"client.delete"} and rows[0]["firm"]
    theirs = owner.get("/api/admin/audit", params={"firm_id": their_firm, "limit": 500}).json()["events"]
    assert theirs and all(e["firm_id"] == their_firm for e in theirs)
    platform = owner.get("/api/admin/audit", params={"platform": "true", "action": "auth.login", "limit": 50}).json()["events"]
    assert platform and all(e["firm_id"] is None for e in platform)
    facets = owner.get("/api/admin/audit/facets").json()
    assert {f["id"] for f in facets["firms"]} >= {demo_partner.firm_id, their_firm}
    assert owner.get("/api/audit").status_code == 403  # the firm page is for a firm's partner


def test_update_through_the_app_connection_fails():
    with SessionLocal() as db:
        db.add(AuditEvent(action="test.probe", request_id=(r := rid())))
        db.commit()
        event_id = db.scalar(select(AuditEvent.id).where(AuditEvent.request_id == r))
        for sql in (
            "UPDATE audit_events SET action = 'tampered' WHERE id = :id",
            "DELETE FROM audit_events WHERE id = :id",
        ):
            with pytest.raises(DBAPIError, match="append-only"):
                db.execute(text(sql), {"id": event_id})
            db.rollback()
        # the purge switch does not reach a row younger than a year
        db.execute(text("SET LOCAL audit.purge = 'on'"))
        with pytest.raises(DBAPIError, match="append-only"):
            db.execute(text("DELETE FROM audit_events WHERE id = :id"), {"id": event_id})
        db.rollback()
        with pytest.raises(DBAPIError, match="append-only"):
            db.execute(text("TRUNCATE audit_events"))
        db.rollback()
        # nor does the ORM
        row = db.get(AuditEvent, event_id)
        row.action = "tampered"
        with pytest.raises(DBAPIError, match="append-only"):
            db.commit()
        db.rollback()
        assert db.get(AuditEvent, event_id).action == "test.probe"


def test_csv_export_matches_the_filters(office, deleted_client):
    today = datetime.now(ZoneInfo("Asia/Kolkata")).date().isoformat()
    filters = {"from": today, "to": today, "action": "client"}
    listed = office.get("/api/audit", params={**filters, "limit": 500}).json()["events"]
    assert listed and all(e["action"].startswith("client.") for e in listed)
    r = office.get("/api/audit/export", params=filters)
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/csv")
    assert "attachment" in r.headers["content-disposition"]
    rows = list(csv.reader(io.StringIO(r.text.lstrip("﻿"))))
    assert rows[0] == audit.CSV_HEADER
    assert [int(row[0]) for row in rows[1:]][:len(listed)] == [e["id"] for e in listed]
    assert len(listed) == 500 or len(rows) - 1 == len(listed)
    assert all(row[8].startswith("client.") for row in rows[1:])
    assert deleted_client["secret"] not in r.text

    failed = office.get("/api/audit", params={"outcome": "failed", "limit": 500}).json()["events"]
    exported = list(csv.reader(io.StringIO(office.get("/api/audit/export", params={"outcome": "failed"}).text.lstrip("﻿"))))[1:]
    # the list stops at 500 rows and the export does not; the shared dev database keeps every run's events
    assert [int(row[0]) for row in exported][:len(failed)] == [e["id"] for e in failed]
    assert len(failed) == 500 or len(exported) == len(failed)
    assert all(int(row[14]) >= 400 for row in exported)

    # the export is itself on the record, with the filters it used
    latest = office.get("/api/audit", params={"action": "audit.export", "limit": 1}).json()["events"][0]
    assert latest["after"]["filters"] == {"outcome": "failed"}
    assert office.get("/api/audit/export", params={"from": "2026-02-01", "to": "2026-01-01"}).status_code == 400


# ---------------------------------------------------------------- sign-ins

def test_logins_failed_logins_and_logouts_are_recorded(demo_partner):
    c = TestClient(app, client=("192.0.2.44", 5000))
    bad = c.post("/api/auth/login", json={"email": settings.seed_partner_email.upper(), "password": "wrong-password-123"},
                 headers={"X-Request-ID": (bad_rid := rid())})
    assert bad.status_code in (401, 429)
    e = one(bad_rid)
    assert e.action == "auth.login.failed" and e.actor_user_id is None and e.firm_id == demo_partner.firm_id
    assert e.entity == "user" and e.entity_id == str(demo_partner.id) and e.ip == "192.0.2.44"
    assert e.body["password"] == "[removed]" and e.note

    nobody = c.post("/api/auth/login", json={"email": "nobody-here@nowhere.test", "password": "x" * 12}, headers={"X-Request-ID": (n_rid := rid())})
    assert nobody.status_code in (401, 429)
    assert one(n_rid).firm_id is None and one(n_rid).action == "auth.login.failed"

    good = c.post("/api/auth/login", json={"email": settings.seed_partner_email, "password": settings.seed_password},
                  headers={"X-Request-ID": (good_rid := rid())})
    assert good.status_code == 200
    e = one(good_rid)
    assert e.action in ("auth.login", "auth.login.second_step") and e.firm_id == demo_partner.firm_id
    if e.action == "auth.login":
        assert e.actor_user_id == demo_partner.id and e.actor_role == "partner"
    assert settings.seed_password not in str(e.body)

    out = c.post("/api/auth/logout", headers={"X-Request-ID": (out_rid := rid())})
    assert out.status_code == 200
    e = one(out_rid)
    assert e.action == "auth.logout" and e.actor_user_id == demo_partner.id and e.entity_id == str(demo_partner.id)


def test_a_failure_is_recorded_with_the_error_shown(office, demo_partner):
    r = office.delete("/api/clients/987654321", headers={"X-Request-ID": (r_id := rid())})
    assert r.status_code == 404
    e = one(r_id)
    assert e.action == "client.delete" and e.status_code == 404 and e.note == "Client not found"
    assert e.actor_user_id == demo_partner.id

    r = office.post("/api/clients", json={"name": "x"}, headers={"X-Request-ID": (v_id := rid())})
    assert r.status_code == 422
    e = one(v_id)
    assert e.action == "client.create" and e.status_code == 422 and "name" in e.note


def test_reads_are_not_recorded_and_a_bad_request_id_is_replaced(office):
    r = office.get("/api/clients", headers={"X-Request-ID": (g := rid())})
    assert r.status_code == 200 and r.headers["x-request-id"] == g
    assert events(g) == []
    r = office.get("/api/auth/me", headers={"X-Request-ID": "bad id\nwith spaces"})
    assert r.headers["x-request-id"] != "bad id\nwith spaces" and len(r.headers["x-request-id"]) == 32


# ---------------------------------------------------------------- passwords and two-step codes

def stored(value: str) -> int:
    """How many audit rows hold `value` anywhere (body, params, note, before, after …)."""
    with SessionLocal() as db:
        return db.scalar(text("SELECT count(*) FROM audit_events WHERE CAST(audit_events.* AS text) ILIKE :s"),
                         {"s": f"%{value}%"})


@pytest.fixture
def two_step_user(demo_partner):
    """A team member of the demo firm with two-step sign-in on and ten recovery codes."""
    password = f"Pw-{secrets.token_hex(8)}"
    email = f"audit-2fa-{secrets.token_hex(4)}@demo.test"
    secret = totp.new_secret()
    with SessionLocal() as db:
        user = User(firm_id=demo_partner.firm_id, email=email, name="Audit Two Step", role="staff", password_hash=hash_password(password))
        db.add(user)
        db.flush()
        db.add(UserMfa(user_id=user.id, secret=secret, enabled_at=datetime.now(UTC)))
        db.flush()
        codes = totp.new_recovery_codes(db, user.id)
        db.commit()
        user_id = user.id
    yield {"id": user_id, "email": email, "password": password, "codes": codes, "firm_id": demo_partner.firm_id}
    with SessionLocal() as db:
        db.execute(delete(User).where(User.id == user_id))
        db.commit()


def first_step(c: TestClient, who: dict) -> str:
    r = c.post("/api/auth/login", json={"email": who["email"], "password": who["password"]}, headers={"X-Request-ID": (r_id := rid())})
    assert r.status_code == 200 and r.json()["mfa"] == "verify", r.text
    assert one(r_id).action == "auth.login.second_step" and one(r_id).firm_id == who["firm_id"]
    return r.json()["challenge"]


def test_second_step_sign_ins_belong_to_the_firm_and_are_never_hidden(two_step_user):
    who = two_step_user
    c = TestClient(app, client=(f"198.18.{random.randint(0, 255)}.{random.randint(1, 254)}", 5000))
    challenge = first_step(c, who)

    # a wrong code: filed under the user's firm and the user, though no email was sent
    bad = c.post("/api/auth/login/mfa", json={"challenge": challenge, "code": "000000"}, headers={"X-Request-ID": (bad_rid := rid())})
    assert bad.status_code == 400
    e = one(bad_rid)
    assert e.action == "auth.login.mfa_failed" and e.firm_id == who["firm_id"] and e.entity_id == str(who["id"])
    assert e.actor_user_id is None and e.body == {"challenge": "[removed]", "code": "[removed]"}

    # finished with a recovery code: the 2FA event the endpoint writes and the sign-in itself
    good = c.post("/api/auth/login/mfa", json={"challenge": challenge, "code": who["codes"][0]}, headers={"X-Request-ID": (ok_rid := rid())})
    assert good.status_code == 200, good.text
    actions = {ev.action: ev for ev in events(ok_rid)}
    assert set(actions) == {"auth.mfa.recovery_code_used", "auth.login.mfa"}
    signed_in = actions["auth.login.mfa"]
    assert signed_in.actor_user_id == who["id"] and signed_in.firm_id == who["firm_id"] and signed_in.entity_id == str(who["id"])
    assert stored(challenge) == 0 and stored(who["codes"][0]) == 0

    # the partner's filter for sign-ins finds every step of it
    with SessionLocal() as db:
        found = set(db.scalars(select(AuditEvent.action).where(AuditEvent.request_id.in_([bad_rid, ok_rid]))))
    assert all(a.startswith("auth.login") for a in found - {"auth.mfa.recovery_code_used"})
    office = sign_in(settings.seed_partner_email, settings.seed_password)
    listed = office.get("/api/audit", params={"action": "auth.login", "entity_id": who["id"], "limit": 50}).json()["events"]
    assert {"auth.login.second_step", "auth.login.mfa_failed", "auth.login.mfa"} <= {ev["action"] for ev in listed}


def test_failed_password_changes_and_codes_are_never_stored(two_step_user):
    who = two_step_user
    c = TestClient(app, client=(f"198.18.{random.randint(0, 255)}.{random.randint(1, 254)}", 5000))
    challenge = first_step(c, who)
    assert c.post("/api/auth/login/mfa", json={"challenge": challenge, "code": who["codes"][1]}).status_code == 200

    # a wrong current password: both what was typed and the password meant for the retry
    near_miss, meant = f"Near-{secrets.token_hex(6)}", f"Meant-{secrets.token_hex(6)}"
    r = c.post("/api/auth/password", json={"current": near_miss, "new": meant}, headers={"X-Request-ID": (r1 := rid())})
    assert r.status_code == 400
    e = one(r1)
    assert e.action == "auth.password" and e.status_code == 400 and e.body == {"current": "[removed]", "new": "[removed]"}
    # the right current password, refused because the new one is the same
    r = c.post("/api/auth/password", json={"current": who["password"], "new": who["password"]}, headers={"X-Request-ID": rid()})
    assert r.status_code == 400

    # a wrong password with a valid recovery code: the code is not used up, so it must not be kept
    r = c.post("/api/auth/mfa/disable", json={"password": f"Wrong-{secrets.token_hex(6)}", "code": who["codes"][2]},
               headers={"X-Request-ID": (r3 := rid())})
    assert r.status_code >= 400
    assert one(r3).body == {"password": "[removed]", "code": "[removed]"}

    # an expired or made-up challenge with a still-valid recovery code
    made_up = secrets.token_urlsafe(32)
    r = TestClient(app).post("/api/auth/login/mfa", json={"challenge": made_up, "code": who["codes"][3]}, headers={"X-Request-ID": rid()})
    assert r.status_code == 401

    for value in (near_miss, meant, who["password"], who["codes"][2], who["codes"][3], made_up):
        assert stored(value) == 0, value


# ---------------------------------------------------------------- the helper

def test_record_writes_one_detailed_event_instead_of_the_automatic_one(office, demo_partner):
    async def probe(thing_id: int, request: Request):
        with SessionLocal() as db:
            audit.record(db, request, "probe.rename", "probe", thing_id,
                         before={"name": "Old", "pan": "ABCDE1234F"}, after={"name": "New", "account_no": "123456789012"})
            db.commit()
        return {"ok": True}

    async def labelled(request: Request):
        audit.label(request, "probe.special", entity="probe", entity_id=99)
        return {"ok": True}

    app.add_api_route("/api/_audit_probe/{thing_id}", probe, methods=["POST"])
    app.add_api_route("/api/_audit_label", labelled, methods=["POST"])
    try:
        r = office.post("/api/_audit_probe/5", json={"token": "abc"}, headers={"X-Request-ID": (p := rid())})
        assert r.status_code == 200
        e = one(p)  # the explicit one only
        assert e.action == "probe.rename" and e.entity_id == "5" and e.route == "/api/_audit_probe/{thing_id}"
        assert e.actor_user_id == demo_partner.id and e.firm_id == demo_partner.firm_id and e.ip == "127.0.0.1"
        assert e.before == {"name": "Old", "pan": "XXXXX1234X"} and e.after == {"name": "New", "account_no": "XXXXXXXX9012"}

        r = office.post("/api/_audit_label", headers={"X-Request-ID": (lbl := rid())})
        e = one(lbl)
        assert e.action == "probe.special" and e.entity == "probe" and e.entity_id == "99"
    finally:
        app.router.routes[:] = [rt for rt in app.router.routes if "_audit_" not in getattr(rt, "path", "")]

    # from a job: no request, the firm given
    with SessionLocal() as db:
        e = audit.record(db, None, "job.thing", "client", 1, after={"otp": "123456"}, firm_id=demo_partner.firm_id)
        db.commit()
        assert e.id and e.after == {"otp": "[removed]"} and e.actor_user_id is None


def test_redaction():
    out = audit.redact({
        "email": "a@b.test", "password": "p", "new_password": "p", "current": "x", "new": "y", "confirm": "y",
        "challenge": "c", "mfa_code": "1", "code": "ARN-1", "otp": "123456", "code_otp": 1,
        "client_secret": "s", "refresh_token": "t", "api_key": "k", "pan": "abcde1234f", "pan_no": "junk",
        "account_no": "000123456789", "bank": {"account_number": 1234567890}, "notes": "PAN ABCDE1234F on file",
        "recovery_codes": ["a", "b"], "items": [{"Password": "x"}], "footprint": "kept", "mobile": "9876543210",
    })
    assert out["password"] == out["new_password"] == out["otp"] == out["code_otp"] == "[removed]"
    assert out["client_secret"] == out["refresh_token"] == out["api_key"] == out["recovery_codes"] == "[removed]"
    assert out["pan"] == "XXXXX1234X" and out["pan_no"] == "[removed]"
    assert out["account_no"] == "XXXXXXXX6789" and out["bank"]["account_number"] == "XXXXXX7890"
    assert out["notes"] == "PAN XXXXX1234X on file" and out["items"] == [{"Password": "[removed]"}]
    assert out["current"] == out["new"] == out["confirm"] == out["challenge"] == out["mfa_code"] == "[removed]"
    assert out["footprint"] == "kept" and out["email"] == "a@b.test"
    assert out["code"] == "ARN-1"  # a bare "code" is usually an ARN or scheme code; /api/auth/* removes it (below)

    # a body sent to /api/auth/*: only who was signing in is kept, whatever the other fields are called
    assert audit.auth_body({"email": "a@b.test", "firm_slug": "acme", "current": "x", "code": "123456", "challenge": "t",
                            "anything_else": {"deep": "v"}, "none": None}) == {
        "email": "a@b.test", "firm_slug": "acme", "current": "[removed]", "code": "[removed]", "challenge": "[removed]",
        "anything_else": "[removed]", "none": None,
    }
    assert audit.auth_body(["a"]) == "[removed]" and audit.auth_body(None) is None


def test_client_ip_believes_only_trusted_proxies():
    trusted = "127.0.0.1/32,10.0.0.0/8"
    # straight from the internet: the header is whatever the caller typed, so it is ignored
    assert audit.client_ip("203.0.113.5", "1.2.3.4", trusted=trusted) == "203.0.113.5"
    # through the proxy chain: the rightmost address that is not a proxy
    assert audit.client_ip("10.0.0.2", "6.6.6.6, 198.51.100.20, 10.0.0.9", trusted=trusted) == "198.51.100.20"
    assert audit.client_ip("127.0.0.1", None, "198.51.100.30", trusted=trusted) == "198.51.100.30"
    assert audit.client_ip("127.0.0.1", "[2001:db8::1]:443", trusted=trusted) == "2001:db8::1"
    assert audit.client_ip("127.0.0.1", "garbage", trusted=trusted) == "127.0.0.1"
    assert audit.client_ip("::ffff:127.0.0.1", "198.51.100.40", trusted=trusted) == "198.51.100.40"
    assert audit.client_ip("testclient", None, trusted=trusted) == "testclient"


def test_actions_follow_the_route_template():
    d = audit.describe
    assert d("DELETE", "/api/clients/{client_id}", {"client_id": 4}, 204) == ("client.delete", "client", "4")
    assert d("PATCH", "/api/settings/team/{user_id}", {"user_id": 7}, 200) == ("user.update", "user", "7")
    assert d("POST", "/api/clients", {}, 201, 12) == ("client.create", "client", "12")
    assert d("POST", "/api/clients/{client_id}/banks", {"client_id": 4}, 201, 9) == ("bank.create", "bank", "9")
    assert d("POST", "/api/admin/jobs/{job_id}/retry", {"job_id": 3}, 200) == ("job.retry", "job", "3")
    assert d("PUT", "/api/branding", {}, 200) == ("branding.update", "branding", None)
    assert d("DELETE", "/api/clients/{client_id}/assets/{asset_id}", {"client_id": 1, "asset_id": 2}, 204) == ("asset.delete", "asset", "2")
    assert d("POST", "/api/auth/login", {}, 401)[0] == "auth.login.failed"
    assert d("POST", "/api/auth/login/mfa", {}, 200)[0] == "auth.login.mfa"
    assert d("POST", "/api/auth/login/mfa", {}, 400)[0] == "auth.login.mfa_failed"
    assert d("POST", "/api/auth/logout", {}, 200)[0] == "auth.logout"
    assert d("POST", None, None, 404)[0] == "request.create"


# ---------------------------------------------------------------- retention

def test_retention_keeps_a_year_at_least():
    now = datetime.now(UTC)
    tag = rid()
    with SessionLocal() as db:
        for years in (4, 2, 0):
            db.add(AuditEvent(action="test.retention", request_id=f"{tag}-{years}", at=now - timedelta(days=365 * years + 1)))
        db.commit()

    def left() -> set[str]:
        with SessionLocal() as db:
            return set(db.scalars(select(AuditEvent.request_id).where(AuditEvent.request_id.like(f"{tag}-%"))))

    with SessionLocal() as db:
        result = purge_audit(JobContext(job_id=0, kind="audit.purge", firm_id=None, payload={}, attempt=1, db=db))
    assert result["kept_days"] == 3 * 365 and result["deleted"] >= 1
    assert left() == {f"{tag}-2", f"{tag}-0"}

    with SessionLocal() as db:
        purge(db, days=30)  # asks for a month, gets a year
    assert left() == {f"{tag}-0"}
