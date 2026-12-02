"""DPDP notice and consent: the gate, per-purpose consent, marketing suppression, Terms for the office,
immutability, receipts and the firm's export.

Everything runs in a firm made for the test (partner, staff, an investor with a login) and deleted at
the end, which also proves the records cascade away with their firm. The API is wrapped in the
consent gate here, whatever CONSENT_ENFORCE says, so the enforcement is tested on its own.
"""

from __future__ import annotations

import csv
import io
import secrets
import threading
from contextlib import contextmanager

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, select, text
from sqlalchemy.exc import DBAPIError

from app.db import SessionLocal
from app.main import app
from app.model_parts.audit import AuditEvent
from app.model_parts.consent import Consent, ConsentNotice
from app.model_parts.mail import MailOutbox, MailSuppression
from app.models import Client, Firm, User
from app.security import COOKIE, hash_password
from app.services import consent as svc
from app.services import engage, mailer

GATED = svc.ConsentGate(app, enforce=True)


@pytest.fixture(scope="module", autouse=True)
def enforce():
    """The office routes under /api/consent read CONSENT_ENFORCE themselves; keep it on here even
    when the suite turns it off for every other test file."""
    before = svc.consent_settings.enforce
    svc.consent_settings.enforce = True
    svc._ok.clear()
    yield
    svc.consent_settings.enforce = before
    svc._ok.clear()


def sign_in(email: str, password: str) -> TestClient:
    c = TestClient(GATED)
    r = c.post("/api/auth/login", json={"email": email, "password": password})
    assert r.status_code == 200, r.text
    return c


@pytest.fixture(scope="module")
def firm():
    """A firm with a partner, a staff member and one investor with a login; deleted afterwards."""
    tag = secrets.token_hex(4)
    password = secrets.token_urlsafe(14)
    with SessionLocal() as db:
        f = Firm(name=f"Consent Test Firm {tag}", contact_email=f"office-{tag}@consent.test", phone="+91 98000 00000")
        db.add(f)
        db.flush()
        client = Client(firm_id=f.id, name="Consent Investor", email=f"Investor-{tag}@consent.test")
        db.add(client)
        db.flush()
        users = {
            "partner": User(firm_id=f.id, email=f"partner-{tag}@consent.test", name="Consent Partner", role="partner",
                            password_hash=hash_password(password)),
            "staff": User(firm_id=f.id, email=f"staff-{tag}@consent.test", name="Consent Staff", role="staff",
                          password_hash=hash_password(password)),
            "client": User(firm_id=f.id, email=f"login-{tag}@consent.test", name="Consent Investor", role="client",
                           client_id=client.id, password_hash=hash_password(password)),
        }
        db.add_all(users.values())
        db.commit()
        info = {"id": f.id, "client_id": client.id, "investor_email": client.email.lower(),
                **{f"{k}_user_id": u.id for k, u in users.items()}, **{f"{k}_email": u.email for k, u in users.items()}}
    info["sessions"] = {k: sign_in(info[f"{k}_email"], password) for k in ("partner", "staff", "client")}
    yield info
    with SessionLocal() as db:
        db.execute(delete(Firm).where(Firm.id == info["id"]))
        db.commit()
    with SessionLocal() as db:
        assert db.scalar(select(Consent.id).where(Consent.firm_id == info["id"])) is None
        assert db.scalar(select(ConsentNotice.id).where(ConsentNotice.firm_id == info["id"])) is None


def outbox(firm_id: int, to: str) -> list[MailOutbox]:
    with SessionLocal() as db:
        return list(db.scalars(select(MailOutbox).where(
            MailOutbox.to_address == to).order_by(MailOutbox.id)))


# ---------------------------------------------------------------- the office: Terms and DPA

def test_office_is_closed_until_a_partner_accepts_the_terms(firm):
    partner, staff = firm["sessions"]["partner"], firm["sessions"]["staff"]
    for c in (partner, staff):
        r = c.get("/api/clients")
        assert r.status_code == 403, r.text
        assert r.headers["X-Consent-Required"] == "terms"
        assert c.get("/api/auth/me").status_code == 200  # the shell still loads
    st = partner.get("/api/consent/status").json()
    assert st["required"] == "terms" and st["terms"]["can_accept"] is True
    assert staff.get("/api/consent/status").json()["terms"]["can_accept"] is False
    # the office's own consent pages check the Terms too
    assert partner.get("/api/consent/summary").status_code == 403
    assert partner.get("/api/consent/export.csv").status_code == 403

    # staff cannot accept for the firm; an old version is refused
    s = svc.consent_settings
    assert staff.post("/api/consent/terms/accept", json={"terms_version": s.terms_version,
                                                          "dpa_version": s.dpa_version}).status_code == 403
    assert partner.post("/api/consent/terms/accept", json={"terms_version": "2001-01-01",
                                                            "dpa_version": s.dpa_version}).status_code == 409

    r = partner.post("/api/consent/terms/accept", json={"terms_version": s.terms_version, "dpa_version": s.dpa_version},
                     headers={"User-Agent": "consent-test"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["accepted"] and body["accepted_by"] == "Consent Partner"
    assert {h["purpose"] for h in body["history"]} == {"terms", "dpa"}

    for c in (partner, staff):
        assert c.get("/api/clients").status_code == 200
        assert c.get("/api/consent/status").json()["required"] is None
    with SessionLocal() as db:
        rows = db.scalars(select(Consent).where(Consent.firm_id == firm["id"], Consent.subject_type == "user")).all()
        assert {(r.purpose, r.notice_version) for r in rows} == {("terms", s.terms_version), ("dpa", s.dpa_version)}
        assert all(r.user_id == firm["partner_user_id"] and r.user_agent == "consent-test" for r in rows)
        assert db.scalar(select(AuditEvent.id).where(AuditEvent.firm_id == firm["id"],
                                                     AuditEvent.action == "consent.terms.accept")) is not None
    # a receipt went to the partner
    assert any("terms" in m.subject.lower() for m in outbox(firm["id"], firm["partner_email"]))
    # accepting again records nothing new
    partner.post("/api/consent/terms/accept", json={"terms_version": s.terms_version, "dpa_version": s.dpa_version})
    with SessionLocal() as db:
        assert len(db.scalars(select(Consent).where(Consent.firm_id == firm["id"], Consent.subject_type == "user")).all()) == 2


def test_new_terms_version_closes_the_office_again(firm, monkeypatch):
    partner = firm["sessions"]["partner"]
    assert partner.get("/api/clients").status_code == 200
    monkeypatch.setattr(svc.consent_settings, "terms_version", "2099-01-01")
    svc._ok.clear()
    r = partner.get("/api/clients")
    assert r.status_code == 403 and r.headers["X-Consent-Required"] == "terms"
    monkeypatch.undo()
    svc._ok.clear()
    assert partner.get("/api/clients").status_code == 200


# ---------------------------------------------------------------- investors: notice and gate

def test_investor_gate_and_choices(firm):
    me = firm["sessions"]["client"]
    r = me.get("/api/portfolio/summary")
    assert r.status_code == 403 and r.headers["X-Consent-Required"] == "notice"

    # an odd cookie before the session one (a JSON value, a space) does not hide it from the gate
    token = me.cookies.get(COOKIE)
    for jar in ('a={"x":1}; ', "theme=dark mode; ", 'q="; '):
        raw = TestClient(GATED)
        r = raw.get("/api/portfolio/summary", headers={"Cookie": f"{jar}{COOKIE}={token}"})
        assert r.status_code == 403 and r.headers["X-Consent-Required"] == "notice", (jar, r.status_code)

    # the investor's rights stay open before any consent: data requests, their own requests, their account
    assert me.get("/api/data/mine").status_code == 200
    r = me.post("/api/data/requests", json={"kind": "grievance", "details": "Consent test grievance"})
    assert r.status_code == 201, r.text
    assert me.get("/api/crm/my/requests").status_code == 200
    st = me.get("/api/consent/status").json()
    assert st["required"] == "notice"
    notice = st["notice"]
    assert notice["version"] == 1 and notice["firm_name"].startswith("Consent Test Firm")
    assert [p["code"] for p in notice["purposes"]] == ["portfolio", "communications", "cas", "marketing"]
    assert notice["grievance_email"].startswith("office-")  # the firm's contact by default
    assert any(s["id"] == "contact" for s in notice["content"])

    # the app's purpose is required; a stale notice id is refused
    assert me.post("/api/consent/me/decide", json={"notice_id": notice["id"], "purposes": ["marketing"]}).status_code == 422
    assert me.post("/api/consent/me/decide", json={"notice_id": notice["id"] + 999, "purposes": ["portfolio"]}).status_code == 409

    r = me.post("/api/consent/me/decide", json={"notice_id": notice["id"], "purposes": ["portfolio", "marketing"]})
    assert r.status_code == 200, r.text
    assert sorted(r.json()["given"]) == ["marketing", "portfolio"]
    assert me.get("/api/portfolio/summary").status_code == 200
    assert me.get("/api/consent/status").json()["required"] is None

    view = me.get("/api/consent/me").json()
    state = {p["code"]: p["given"] for p in view["purposes"]}
    assert state == {"portfolio": True, "communications": False, "cas": False, "marketing": True}
    assert view["needs_consent"] is False
    # a receipt to the investor's login address
    assert any(m.subject == "Your privacy choices" for m in outbox(firm["id"], firm["client_email"]))

    # giving and withdrawing one purpose is one click each way
    assert me.post("/api/consent/me/cas/give").json()["changed"] is True
    assert me.post("/api/consent/me/cas/give").json()["changed"] is False
    with SessionLocal() as db:
        assert svc.has_consent(db, firm["client_id"], "cas")
    assert me.post("/api/consent/me/cas/withdraw").json()["changed"] is True
    with SessionLocal() as db:
        assert not svc.has_consent(db, firm["client_id"], "cas")
        assert svc.has_withdrawn(db, firm["client_id"], "cas")
        # left unticked at the gate: recorded as a no
        assert svc.has_withdrawn(db, firm["client_id"], "communications")
        declined = db.scalars(select(Consent).where(Consent.client_id == firm["client_id"],
                                                    Consent.purpose == "communications")).all()
        assert len(declined) == 1 and svc.is_declined(declined[0])
        assert not svc.has_withdrawn(db, firm["client_id"] + 10**9, "communications")  # never asked is not a no
    assert me.post("/api/consent/me/unknown/give").status_code == 404

    # office routes stay closed to an investor
    assert me.get("/api/consent/summary").status_code == 403
    assert me.post("/api/consent/terms/accept", json={"terms_version": "x", "dpa_version": "y"}).status_code == 403


def test_withdrawing_marketing_stops_campaign_mail(firm):
    me = firm["sessions"]["client"]
    with SessionLocal() as db:
        f, client = db.get(Firm, firm["id"]), db.get(Client, firm["client_id"])
        assert svc.has_consent(db, client.id, "marketing")
        _, kept = engage.queue_message(db, f, client, kind="campaign", channel="email", subject="Hello",
                                       body="News", fields={}, enqueue_job=False)
        assert kept.status == "queued"
        db.rollback()

    assert me.post("/api/consent/me/marketing/withdraw").json()["changed"] is True
    with SessionLocal() as db:
        f, client = db.get(Firm, firm["id"]), db.get(Client, firm["client_id"])
        sup = db.scalars(select(MailSuppression).where(MailSuppression.firm_id == f.id)).all()
        assert {s.address for s in sup} >= {firm["investor_email"], firm["client_email"]}
        assert all(s.scope == "marketing" for s in sup)
        _msg, kept = engage.queue_message(db, f, client, kind="campaign", channel="email", subject="Hello",
                                         body="News", fields={}, enqueue_job=False)
        assert kept.status == "suppressed"
        # account mail still goes
        assert mailer.send_email(db, f.id, client.email, "Statement", None, "x", "transactional",
                                 enqueue_job=False).status == "queued"
        db.rollback()

    # agreeing again lifts the stop
    assert me.post("/api/consent/me/marketing/give").json()["changed"] is True
    with SessionLocal() as db:
        f, client = db.get(Firm, firm["id"]), db.get(Client, firm["client_id"])
        assert mailer.suppression_for(db, f.id, client.email, "marketing") is None

    # an unsubscribe elsewhere (a mail link) can end the consent by address
    with SessionLocal() as db:
        assert svc.withdraw_marketing_by_address(db, firm["id"], firm["investor_email"].upper()) == 1
        db.commit()
        assert not svc.has_consent(db, firm["client_id"], "marketing")
        assert mailer.suppression_for(db, firm["id"], firm["investor_email"], "marketing") is not None


def test_new_notice_version_forces_the_gate_again(firm):
    me, partner, staff = (firm["sessions"][k] for k in ("client", "partner", "staff"))
    assert me.get("/api/consent/status").json()["required"] is None

    page = partner.get("/api/consent/notice").json()
    assert page["current"]["version"] == 1 and page["can_publish"] is True
    assert staff.get("/api/consent/notice").json()["can_publish"] is False
    assert staff.post("/api/consent/notice", json={"grievance_email": "a@b.test"}).status_code == 403
    assert partner.post("/api/consent/notice", json={"grievance_name": "X"}).status_code == 422
    assert partner.post("/api/consent/notice", json={"grievance_email": "not an email"}).status_code == 422

    r = partner.post("/api/consent/notice", json={"grievance_name": "Priya Rao", "grievance_email": "privacy@consent.test",
                                                  "grievance_phone": "+91 90000 11111"})
    assert r.status_code == 200, r.text
    v2 = r.json()
    assert v2["version"] == 2 and v2["grievance_name"] == "Priya Rao"
    assert any("Priya Rao" in str(s["body"]) for s in v2["content"])

    r = me.get("/api/portfolio/summary")
    assert r.status_code == 403 and r.headers["X-Consent-Required"] == "notice"
    st = me.get("/api/consent/status").json()
    assert st["required"] == "notice" and st["notice"]["version"] == 2
    view = me.get("/api/consent/me").json()
    portfolio = next(p for p in view["purposes"] if p["code"] == "portfolio")
    assert portfolio["given"] is True and portfolio["current"] is False

    r = me.post("/api/consent/me/decide", json={"notice_id": v2["id"], "purposes": ["portfolio", "communications"]})
    assert r.status_code == 200
    assert me.get("/api/portfolio/summary").status_code == 200
    with SessionLocal() as db:
        rows = db.scalars(select(Consent).where(Consent.client_id == firm["client_id"], Consent.purpose == "portfolio")
                          .order_by(Consent.id)).all()
        assert [r.notice_version for r in rows] == ["1", "2"]
        assert rows[0].withdrawn_at is not None and rows[1].replaces_id == rows[0].id and rows[1].withdrawn_at is None

    # old versions stay readable as published
    assert partner.get("/api/consent/notice/1").json()["grievance_name"] is None
    assert partner.get("/api/consent/notice/9").status_code == 404


def test_withdrawing_the_apps_purpose_closes_my_pages(firm):
    me = firm["sessions"]["client"]
    assert me.post("/api/consent/me/portfolio/withdraw").json()["changed"] is True
    assert me.get("/api/portfolio/summary").status_code == 403
    assert me.get("/api/consent/me").status_code == 200  # the privacy page keeps working
    assert me.post("/api/consent/me/portfolio/give").json()["changed"] is True
    assert me.get("/api/portfolio/summary").status_code == 200


# ---------------------------------------------------------------- records

def test_records_are_immutable_apart_from_withdrawn_at(firm):
    with SessionLocal() as db:
        row = db.scalars(select(Consent).where(Consent.client_id == firm["client_id"], Consent.withdrawn_at.is_(None))
                         .order_by(Consent.id).limit(1)).first()
        notice_id = db.scalar(select(ConsentNotice.id).where(ConsentNotice.firm_id == firm["id"]).limit(1))
        assert row is not None
        rid = row.id

    def refused(sql: str, **params) -> None:
        with SessionLocal() as db:
            with pytest.raises(DBAPIError) as e:
                db.execute(text(sql), params)
                db.flush()
            assert "not allowed" in str(e.value)
            db.rollback()

    refused("UPDATE consents SET purpose = 'cas' WHERE id = :i", i=rid)
    refused("UPDATE consents SET given_at = now() - interval '1 day' WHERE id = :i", i=rid)
    refused("UPDATE consents SET ip = '1.2.3.4', withdrawn_at = now() WHERE id = :i", i=rid)
    refused("DELETE FROM consents WHERE id = :i", i=rid)
    refused("UPDATE consent_notices SET firm_name = 'Other' WHERE id = :i", i=notice_id)
    refused("DELETE FROM consent_notices WHERE id = :i", i=notice_id)

    with SessionLocal() as db:  # withdrawing is the one change allowed, and only once
        db.execute(text("UPDATE consents SET withdrawn_at = now() WHERE id = :i"), {"i": rid})
        db.flush()
        db.rollback()
    with SessionLocal() as db:
        closed = db.scalar(select(Consent.id).where(Consent.client_id == firm["client_id"],
                                                    Consent.withdrawn_at.is_not(None)).limit(1))
    refused("UPDATE consents SET withdrawn_at = now() WHERE id = :i", i=closed)


def test_export_and_summary(firm):
    partner, staff = firm["sessions"]["partner"], firm["sessions"]["staff"]
    assert staff.get("/api/consent/export.csv").status_code == 403
    r = partner.get("/api/consent/export.csv")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/csv")
    rows = list(csv.DictReader(io.StringIO(r.text)))
    assert set(rows[0]) == set(svc.EXPORT_HEADER)
    mine = [x for x in rows if x["client_id"] == str(firm["client_id"])]
    assert {x["purpose"] for x in mine} >= {"Show your investments", "News and offers", "Messages about your account"}
    assert any(x["ended"] == "replaced" for x in mine) and any(x["ended"] == "withdrawn" for x in mine)
    assert {x["purpose"] for x in rows if x["subject"] == "user"} == {"Terms of Service", "Data Processing Agreement"}

    s = partner.get("/api/consent/summary").json()
    assert s["notice_version"] == 2 and s["investor_logins"] == 1 and s["on_current"] == 1
    by = {p["code"]: p for p in s["purposes"]}
    assert by["portfolio"]["active"] == 1 and by["marketing"]["withdrawn"] == 1
    assert partner.get(f"/api/consent/clients/{firm['client_id']}").json()["records"]
    # another firm's client is not found
    with SessionLocal() as db:
        other = db.scalar(select(Client.id).where(Client.firm_id != firm["id"]).limit(1))
    if other:
        assert partner.get(f"/api/consent/clients/{other}").status_code == 404
    with SessionLocal() as db:
        assert db.scalar(select(AuditEvent.id).where(AuditEvent.firm_id == firm["id"],
                                                     AuditEvent.action == "consent.export")) is not None


def test_consents_go_with_their_client(firm):
    """Deleting a client (an erasure) cascades past the guard; a direct delete does not."""
    with SessionLocal() as db:
        c = Client(firm_id=firm["id"], name="Gone Soon")
        db.add(c)
        db.flush()
        notice = svc.current_notice(db, db.get(Firm, firm["id"]))
        db.add(Consent(firm_id=firm["id"], subject_type="client", client_id=c.id, notice_id=notice.id,
                       notice_version=str(notice.version), purpose="portfolio", channel="office"))
        db.commit()
        cid = c.id
    with SessionLocal() as db:
        db.execute(delete(Client).where(Client.id == cid))
        db.commit()
        assert db.scalar(select(Consent.id).where(Consent.client_id == cid)) is None


def test_gate_fails_closed_when_it_cannot_check(firm, monkeypatch):
    def broken(db, user_id):
        raise RuntimeError("database away")

    monkeypatch.setattr(svc, "blocked_for", broken)
    svc._ok.clear()
    r = firm["sessions"]["partner"].get("/api/clients")
    assert r.status_code == 503 and "Try again" in r.json()["detail"]
    monkeypatch.undo()
    svc._ok.clear()


# ---------------------------------------------------------------- races and refusals (their own firms)

@contextmanager
def throwaway_firm(clients: list[dict]):
    """A firm with the given investors ({"email", "login"}); yields ids and logins, deletes it all after."""
    tag = secrets.token_hex(4)
    with SessionLocal() as db:
        f = Firm(name=f"Consent Race Firm {tag}", contact_email=f"race-{tag}@consent.test")
        db.add(f)
        db.flush()
        out = {"id": f.id, "clients": []}
        for i, c in enumerate(clients):
            client = Client(firm_id=f.id, name=f"Race Investor {i}", email=c["email"].format(tag=tag))
            db.add(client)
            db.flush()
            user_id = None
            if c.get("login"):
                u = User(firm_id=f.id, email=f"race-login-{i}-{tag}@consent.test", name=f"Race Investor {i}",
                         role="client", client_id=client.id, password_hash="x")
                db.add(u)
                db.flush()
                user_id = u.id
            out["clients"].append({"id": client.id, "user_id": user_id, "email": client.email.lower()})
        db.commit()
    try:
        yield out
    finally:
        with SessionLocal() as db:
            db.execute(delete(Firm).where(Firm.id == out["id"]))
            db.commit()


def run_parallel(n: int, fn) -> list:
    """Run fn() in n threads released together; returns results and exceptions."""
    barrier, results = threading.Barrier(n), [None] * n

    def worker(i):
        barrier.wait()
        try:
            results[i] = fn()
        except Exception as e:  # noqa: BLE001
            results[i] = e

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    return results


def test_parallel_first_loads_build_one_notice_version():
    with throwaway_firm([]) as f:
        def load():
            with SessionLocal() as db:
                n = svc.current_notice(db, db.get(Firm, f["id"]))
                nid = n.id
                db.commit()
                return nid

        ids = run_parallel(6, load)
        assert not [x for x in ids if isinstance(x, Exception)], ids
        assert len(set(ids)) == 1
        with SessionLocal() as db:
            versions = db.scalars(select(ConsentNotice.version).where(ConsentNotice.firm_id == f["id"])).all()
        assert versions == [1]


def test_parallel_gives_and_withdraws_leave_one_record():
    with throwaway_firm([{"email": "race-{tag}@consent.test", "login": True}]) as f:
        c = f["clients"][0]

        def act(what):
            def run():
                with SessionLocal() as db:
                    row = getattr(svc, what)(db, None, db.get(User, c["user_id"]), "marketing")
                    db.commit()
                    return row is not None
            return run

        gives = run_parallel(4, act("give"))
        assert not [x for x in gives if isinstance(x, Exception)], gives
        assert gives.count(True) == 1
        with SessionLocal() as db:
            opened = db.scalars(select(Consent).where(Consent.client_id == c["id"], Consent.purpose == "marketing",
                                                      Consent.withdrawn_at.is_(None))).all()
            assert len(opened) == 1

        withdraws = run_parallel(3, act("withdraw"))
        assert not [x for x in withdraws if isinstance(x, Exception)], withdraws
        assert withdraws.count(True) == 1
        with SessionLocal() as db:
            assert not svc.has_consent(db, c["id"], "marketing")
            assert svc.has_withdrawn(db, c["id"], "marketing")

        # the database refuses a second open row whoever writes it
        with SessionLocal() as db:
            notice = svc.current_notice(db, db.get(Firm, f["id"]))
            for _ in range(2):
                db.add(Consent(firm_id=f["id"], subject_type="client", client_id=c["id"], notice_id=notice.id,
                               notice_version=str(notice.version), purpose="cas", channel="office"))
            with pytest.raises(DBAPIError):
                db.flush()
            db.rollback()


def test_a_no_at_the_gate_stops_campaign_mail_and_a_shared_address_stays_stopped():
    shared = "family-{tag}@consent.test"
    with throwaway_firm([{"email": shared, "login": True}, {"email": shared, "login": True}]) as f:
        a, b = f["clients"]
        # A agrees only to what the app needs: marketing is a no, recorded and suppressed
        with SessionLocal() as db:
            user = db.get(User, a["user_id"])
            notice = svc.current_notice(db, db.get(Firm, f["id"]))
            out = svc.decide(db, None, user, notice.id, ["portfolio"])
            db.commit()
        assert out["given"] == ["portfolio"] and set(out["declined"]) == {"communications", "cas", "marketing"}
        with SessionLocal() as db:
            assert svc.has_withdrawn(db, a["id"], "marketing")
            firm_row, client = db.get(Firm, f["id"]), db.get(Client, a["id"])
            _msg, kept = engage.queue_message(db, firm_row, client, kind="campaign", channel="email", subject="Hello",
                                              body="News", fields={}, enqueue_job=False)
            assert kept.status == "suppressed"
            db.rollback()
            # deciding the same again adds no second refusal
            svc.decide(db, None, db.get(User, a["user_id"]), notice.id, ["portfolio"])
            db.commit()
            assert len(db.scalars(select(Consent).where(Consent.client_id == a["id"],
                                                        Consent.purpose == "marketing")).all()) == 1

        # B shares the address and turns marketing on: A's no keeps the shared address stopped
        with SessionLocal() as db:
            assert svc.give(db, None, db.get(User, b["user_id"]), "marketing") is not None
            db.commit()
            assert mailer.suppression_for(db, f["id"], a["email"], "marketing") is not None
            firm_row = db.get(Firm, f["id"])
            _msg, kept = engage.queue_message(db, firm_row, db.get(Client, a["id"]), kind="campaign", channel="email",
                                              subject="Hello", body="News", fields={}, enqueue_job=False)
            assert kept.status == "suppressed"
            db.rollback()

        # once A says yes too, the address is free again
        with SessionLocal() as db:
            assert svc.give(db, None, db.get(User, a["user_id"]), "marketing") is not None
            db.commit()
            assert mailer.suppression_for(db, f["id"], a["email"], "marketing") is None

        # an unsubscribe link at the address ends both, and records it
        with SessionLocal() as db:
            assert svc.withdraw_marketing_by_address(db, f["id"], a["email"]) == 2
            db.commit()
            assert svc.has_withdrawn(db, a["id"], "marketing") and svc.has_withdrawn(db, b["id"], "marketing")


def test_an_investor_with_a_login_never_asked_gets_no_marketing(firm):
    """Marketing goes only with consent: a login never shown the notice gets none; a client with no login
    (an office record only) is still reached, by the firm's own lawful basis and the address rules."""
    tag = secrets.token_hex(3)
    with SessionLocal() as db:
        f = db.get(Firm, firm["id"])
        asked_never = Client(firm_id=f.id, name="Never Asked", email=f"never-{tag}@consent.test")
        no_login = Client(firm_id=f.id, name="Office Only", email=f"office-only-{tag}@consent.test")
        db.add_all([asked_never, no_login])
        db.flush()
        db.add(User(firm_id=f.id, email=f"never-login-{tag}@consent.test", name="Never Asked", role="client",
                    client_id=asked_never.id, password_hash=hash_password(secrets.token_urlsafe(14))))
        db.flush()
        msg, kept = engage.queue_message(db, f, asked_never, kind="campaign", channel="email", subject="Hi",
                                         body="News", fields={}, enqueue_job=False)
        assert kept is None and msg.status == "suppressed" and msg.error == "No marketing consent"
        _msg, kept = engage.queue_message(db, f, no_login, kind="campaign", channel="email", subject="Hi",
                                          body="News", fields={}, enqueue_job=False)
        assert kept.status == "queued"
        db.rollback()
