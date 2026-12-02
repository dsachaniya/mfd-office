"""Settings: firm profile, ARNs, team, investor logins. The demo firm is left as found;
the destructive cases run inside a throwaway firm that is deleted afterwards. New logins come by
invite (the person chooses their own password from the emailed link), as on the real pages."""

import secrets
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, func, select

from app.config import settings
from app.db import SessionLocal
from app.main import app
from app.model_parts.auth_tokens import EmailToken
from app.models import Arn, Firm, User
from app.security import hash_password
from tests.account_helpers import accept_invite, link, sign_in
from tests.mail_helpers import marks, remove_after


@pytest.fixture(autouse=True)
def clean_mail():
    """Remove the invite and reset emails (and their jobs and links) a test queued."""
    m = marks()
    with SessionLocal() as db:
        top = db.scalar(select(func.max(EmailToken.id))) or 0
    yield
    with SessionLocal() as db:
        db.execute(delete(EmailToken).where(EmailToken.id > top))
        db.commit()
    remove_after(m)


@pytest.fixture
def other_firm():
    """A second firm with one ARN and one partner, signed in."""
    password = secrets.token_urlsafe(12)
    email = f"owner-{secrets.token_hex(4)}@other.test"
    with SessionLocal() as db:
        firm = Firm(name="Throwaway Test Firm")
        db.add(firm)
        db.flush()
        db.add(Arn(firm_id=firm.id, code="ARN-777", holder_name="Throwaway", is_primary=True))
        db.add(User(firm_id=firm.id, email=email, name="Other Owner", role="partner", password_hash=hash_password(password)))
        db.commit()
        firm_id = firm.id
    yield sign_in(email, password)
    with SessionLocal() as db:
        db.execute(delete(Firm).where(Firm.id == firm_id))
        db.commit()


@pytest.fixture
def staff(partner):
    """A staff login in the demo firm, removed afterwards."""
    password = secrets.token_urlsafe(12)
    email = f"staff-{secrets.token_hex(4)}@demo.test"
    made = partner.post("/api/settings/team", json={"name": "Test Staff", "email": email.upper(), "role": "staff"})
    assert made.status_code == 201 and made.json()["email"] == email and "password" not in str(made.json())
    assert made.json()["invite"] == "invited" and made.json()["can_invite"]
    try:
        yield accept_invite(email, password), made.json()["id"]
    finally:
        with SessionLocal() as db:
            db.execute(delete(User).where(User.id == made.json()["id"]))
            db.commit()


def test_investor_is_kept_out(investor):
    for path in ("/api/settings/firm", "/api/settings/arns", "/api/settings/team", "/api/settings/investor-logins"):
        assert investor.get(path).status_code == 403, path
    assert investor.patch("/api/settings/firm", json={"name": "Mine now"}).status_code == 403
    assert investor.post("/api/settings/arns", json={"code": "ARN-1", "holder_name": "x"}).status_code == 403


def test_firm_profile_and_brand_colour(partner):
    before = partner.get("/api/settings/firm").json()
    for bad in ("teal", "#12345", "#12345g", "#1234567", "0f766e", "", None, "#fff; background:url(x)"):
        r = partner.patch("/api/settings/firm", json={"brand_color": bad})
        assert r.status_code == 400 and "hex colour" in r.json()["detail"], bad
    assert partner.patch("/api/settings/firm", json={"name": "  "}).status_code == 400
    assert partner.patch("/api/settings/firm", json={"contact_email": "not-an-email"}).status_code == 400
    assert partner.get("/api/settings/firm").json() == before
    try:
        after = partner.patch("/api/settings/firm", json={"brand_color": "#1D4ED8", "tagline": "Test tagline", "address": "1 Test Road"}).json()
        assert after["brand_color"] == "#1d4ed8" and after["tagline"] == "Test tagline" and after["name"] == before["name"]
        assert partner.get("/api/auth/me").json()["firm"]["brand_color"] == "#1d4ed8"
    finally:
        keys = ("name", "tagline", "contact_email", "phone", "address", "brand_color")
        assert partner.patch("/api/settings/firm", json={k: before[k] for k in keys}).status_code == 200
    assert partner.get("/api/settings/firm").json() == before


def test_staff_can_read_but_not_write_settings(partner, staff):
    client, staff_id = staff
    assert client.get("/api/auth/me").json()["role"] == "staff"
    assert client.get("/api/settings/firm").status_code == 200
    assert client.get("/api/settings/arns").status_code == 200
    assert client.get("/api/settings/investor-logins").status_code == 200
    assert client.get("/api/engage/articles").status_code == 200  # the rest of the office is open to staff
    arn_id = partner.get("/api/arns").json()[0]["id"]
    refused = [
        client.patch("/api/settings/firm", json={"name": "Staff Firm"}),
        client.post("/api/settings/arns", json={"code": "ARN-4242", "holder_name": "x"}),
        client.patch(f"/api/settings/arns/{arn_id}", json={"holder_name": "x"}),
        client.delete(f"/api/settings/arns/{arn_id}"),
        client.get("/api/settings/team"),
        client.post("/api/settings/team", json={"name": "x", "email": "x@demo.test", "role": "partner"}),
        client.patch(f"/api/settings/team/{staff_id}", json={"role": "partner"}),
        client.post(f"/api/settings/team/{staff_id}/password"),
        client.post(f"/api/settings/team/{staff_id}/invite"),
    ]
    assert [r.status_code for r in refused] == [403] * len(refused)
    # deactivated by a partner: the session stops working at once
    assert partner.patch(f"/api/settings/team/{staff_id}", json={"is_active": False}).json()["is_active"] is False
    assert client.get("/api/settings/firm").status_code == 401
    assert partner.patch(f"/api/settings/team/{staff_id}", json={"is_active": True, "role": "staff"}).json()["is_active"] is True


def test_team_rules(partner, staff):
    _, staff_id = staff
    team = partner.get("/api/settings/team").json()
    me = next(u for u in team if u["is_me"])
    assert me["role"] == "partner" and all("password" not in k for u in team for k in u)
    assert {u["role"] for u in team} <= {"partner", "staff"}
    # the only partner cannot switch themselves off or step down
    for change in ({"is_active": False}, {"role": "staff"}):
        r = partner.patch(f"/api/settings/team/{me['id']}", json=change)
        assert r.status_code == 400, change
    assert partner.get("/api/auth/me").status_code == 200
    assert partner.post("/api/settings/team", json={"name": "x", "email": "new@demo.test", "role": "client"}).status_code == 400
    assert partner.post("/api/settings/team", json={"name": "x", "email": settings.seed_partner_email, "role": "staff"}).status_code == 400
    assert partner.post("/api/settings/team", json={"name": " ", "email": "new@demo.test", "role": "staff"}).status_code == 400
    # the member has a password now: no more invites, but a partner can reset it
    assert partner.post(f"/api/settings/team/{staff_id}/invite").status_code == 400
    email = next(u["email"] for u in partner.get("/api/settings/team").json() if u["id"] == staff_id)
    r = partner.post(f"/api/settings/team/{staff_id}/password")
    assert r.status_code == 200 and r.json()["email_status"] in ("queued", "simulated", "sent")
    new = secrets.token_urlsafe(12)
    assert TestClient(app).post("/api/account/reset", json={"token": link(email, "reset"), "password": new}).status_code == 200
    assert sign_in(email, new).get("/api/auth/me").json()["id"] == staff_id
    # an investor login is not a team member
    investor_login = partner.get("/api/settings/investor-logins").json()[0]["id"]
    assert partner.patch(f"/api/settings/team/{investor_login}", json={"role": "partner"}).status_code == 404


def test_last_partner_and_last_arn(other_firm, partner):
    me = other_firm.get("/api/settings/team").json()[0]
    assert other_firm.patch(f"/api/settings/team/{me['id']}", json={"is_active": False}).status_code == 400
    # with a second partner, the first still cannot remove themselves, but can be removed by the other
    pw = secrets.token_urlsafe(12)
    second = other_firm.post("/api/settings/team", json={"name": "Second", "email": f"p2-{secrets.token_hex(4)}@other.test",
                                                         "role": "partner"}).json()
    accept_invite(second["email"], pw)
    assert other_firm.patch(f"/api/settings/team/{me['id']}", json={"is_active": False}).status_code == 400
    assert other_firm.patch(f"/api/settings/team/{second['id']}", json={"is_active": False}).json()["is_active"] is False
    assert other_firm.patch(f"/api/settings/team/{second['id']}", json={"is_active": True}).status_code == 200
    assert sign_in(second["email"], pw).patch(f"/api/settings/team/{me['id']}", json={"role": "staff"}).json()["role"] == "staff"
    assert other_firm.get("/api/settings/team").status_code == 403  # now staff
    as_second = sign_in(second["email"], pw)
    assert as_second.patch(f"/api/settings/team/{second['id']}", json={"is_active": False}).status_code == 400  # last partner

    report = as_second.get("/api/settings/arns").json()
    only = report["rows"][0]
    assert len(report["rows"]) == 1 and only["is_primary"] and report["total"]["aum"] == 0
    r = as_second.delete(f"/api/settings/arns/{only['id']}")
    assert r.status_code == 400 and "only ARN" in r.json()["detail"]
    assert as_second.patch(f"/api/settings/arns/{only['id']}", json={"is_primary": False}).status_code == 400
    # a second ARN made primary takes the flag; deleting the primary hands it back
    soon = (date.today() + timedelta(days=30)).isoformat()
    added = as_second.post("/api/settings/arns", json={"code": "arn-778", "holder_name": "Second", "euin": "e123456",
                                                       "valid_till": soon, "is_primary": True})
    assert added.status_code == 201
    rows = {a["code"]: a for a in as_second.get("/api/settings/arns").json()["rows"]}
    assert rows["ARN-778"]["is_primary"] and not rows["ARN-777"]["is_primary"]
    assert rows["ARN-778"]["expiry"] == "expiring" and rows["ARN-778"]["euin"] == "E123456" and rows["ARN-777"]["expiry"] is None
    assert as_second.post("/api/settings/arns", json={"code": "ARN-778", "holder_name": "Dup"}).status_code == 400
    assert as_second.post("/api/settings/arns", json={"code": "12345", "holder_name": "Bad"}).status_code == 400
    assert as_second.delete(f"/api/settings/arns/{added.json()['id']}").status_code == 204
    left = as_second.get("/api/settings/arns").json()["rows"]
    assert [a["code"] for a in left] == ["ARN-777"] and left[0]["is_primary"]
    # one firm cannot touch another's ARNs or people
    demo_arn = partner.get("/api/arns").json()[0]["id"]
    assert as_second.patch(f"/api/settings/arns/{demo_arn}", json={"holder_name": "Stolen"}).status_code == 404
    assert as_second.delete(f"/api/settings/arns/{demo_arn}").status_code == 404
    demo_partner = partner.get("/api/auth/me").json()["id"]
    assert as_second.patch(f"/api/settings/team/{demo_partner}", json={"is_active": False}).status_code == 404
    assert partner.patch(f"/api/settings/team/{second['id']}", json={"is_active": False}).status_code == 404


def test_arn_report_adds_up(partner):
    report = partner.get("/api/settings/arns").json()
    clients = partner.get("/api/clients").json()
    assert len(report["rows"]) == 2 and sum(a["is_primary"] for a in report["rows"]) == 1
    assert report["total"]["clients"] == len(clients)
    assert sum(a["clients"] for a in report["rows"]) + report["unassigned"]["clients"] == len(clients)
    parts = sum(a["aum"] for a in report["rows"]) + report["unassigned"]["aum"]
    assert parts == pytest.approx(report["total"]["aum"], abs=1) and report["total"]["aum"] == pytest.approx(partner.get("/api/dashboard").json()["aum"], rel=1e-6)
    for a in report["rows"]:  # the same number the ARN switch gives everywhere else
        assert a["aum"] == pytest.approx(partner.get(f"/api/portfolio/summary?arn_id={a['id']}").json()["value"], abs=1)
    # add, edit and remove one on the demo firm without touching the two that clients use
    made = partner.post("/api/settings/arns", json={"code": "ARN-99999", "holder_name": "Temp"})
    assert made.status_code == 201
    try:
        assert partner.patch(f"/api/settings/arns/{made.json()['id']}", json={"holder_name": "Temp LLP", "euin": "bad"}).status_code == 400
        assert partner.patch(f"/api/settings/arns/{made.json()['id']}", json={"holder_name": "Temp LLP"}).status_code == 200
        rows = {a["code"]: a for a in partner.get("/api/settings/arns").json()["rows"]}
        assert rows["ARN-99999"]["holder_name"] == "Temp LLP" and rows["ARN-99999"]["clients"] == 0 and not rows["ARN-99999"]["is_primary"]
    finally:
        assert partner.delete(f"/api/settings/arns/{made.json()['id']}").status_code == 204
    assert partner.get("/api/settings/arns").json() == report


def test_investor_logins(partner, investor):
    logins = partner.get("/api/settings/investor-logins").json()
    mine = next(u for u in logins if u["email"] == settings.seed_client_email)
    assert mine["client"] and mine["is_active"] and mine["last_login"] and "password_hash" not in mine
    try:
        assert partner.patch(f"/api/settings/investor-logins/{mine['id']}", json={"is_active": False}).json()["is_active"] is False
        assert investor.get("/api/auth/me").status_code == 401
        assert TestClient(app).post("/api/auth/login", json={"email": mine["email"], "password": settings.seed_password}).status_code == 401
    finally:
        assert partner.patch(f"/api/settings/investor-logins/{mine['id']}", json={"is_active": True}).status_code == 200
    assert investor.get("/api/auth/me").status_code == 200
    # Reset password: the person is signed out and emailed a link; nobody types a password for them.
    # The shared seeded investor is put back on SEED_PASSWORD through that link.
    r = partner.post(f"/api/settings/investor-logins/{mine['id']}/password")
    assert r.status_code == 200 and r.json()["signed_out"] >= 1
    assert investor.get("/api/auth/me").status_code == 401
    token = link(mine["email"], "reset")
    assert TestClient(app).post("/api/account/reset", json={"token": token, "password": settings.seed_password}).status_code == 200
    assert investor.post("/api/auth/login", json={"email": mine["email"], "password": settings.seed_password}).status_code == 200
    assert investor.get("/api/auth/me").status_code == 200
    team_id = partner.get("/api/auth/me").json()["id"]
    assert partner.patch(f"/api/settings/investor-logins/{team_id}", json={"is_active": False}).status_code == 404
