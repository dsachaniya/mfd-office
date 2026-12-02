"""P35 white label: firms' own web addresses, DNS verification, Caddy's TLS ask, brand by host,
CORS origins and sign-in on a firm's domain."""

from __future__ import annotations

import base64
import secrets
import struct
import zlib
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, select

from app import public_tls
from app.config import settings
from app.db import SessionLocal
from app.jobs import registry
from app.jobs.registry import JobContext
from app.main import app
from app.integrations.storage import get_storage
from app.model_parts.domains import FirmDomain
from app.model_parts.files import StoredFile
from app.model_parts.jobs import Job
from app.models import Firm, User
from app.security import hash_password
from app.services import agent_admin
from app.services import domains as svc

PNG = "data:image/png;base64," + base64.b64encode(b"\x89PNG\r\n\x1a\nfake-icon").decode()


def _host(suffix: str = "example.com") -> str:
    return f"p35-{secrets.token_hex(4)}.{suffix}"


def _seed_firm_id() -> int:
    with SessionLocal() as db:
        return db.scalar(select(User.firm_id).where(User.email == settings.seed_partner_email))


@pytest.fixture(autouse=True)
def clean():
    """Remove every address and queued check these tests made, and the mock DNS records."""
    yield
    svc.MOCK_RECORDS.clear()
    svc.forget_origins()
    with SessionLocal() as db:
        ids = list(db.scalars(select(FirmDomain.id).where(FirmDomain.hostname.like("p35-%"))))
        if ids:
            db.execute(delete(Job).where(Job.kind == "domains.verify", Job.status == "queued",
                                         Job.dedupe_key.in_([f"domains.verify:{i}" for i in ids])))
            db.execute(delete(FirmDomain).where(FirmDomain.id.in_(ids)))
        db.commit()


@pytest.fixture
def other_firm():
    """A second firm with an active partner login; deleted afterwards."""
    slug = f"p35-other-{secrets.token_hex(3)}"
    email = f"{slug}@other.test"
    password = "Other-firm-" + secrets.token_urlsafe(10)
    with SessionLocal() as db:
        firm = Firm(name="Other Wealth", slug=slug, brand_color="#1d4ed8")
        db.add(firm)
        db.flush()
        db.add(User(firm_id=firm.id, email=email, name="Other Partner", password_hash=hash_password(password),
                    role="partner", is_active=True))
        db.commit()
        firm_id = firm.id
    yield SimpleNamespace(id=firm_id, slug=slug, email=email, password=password)
    with SessionLocal() as db:
        db.execute(delete(FirmDomain).where(FirmDomain.firm_id == firm_id))
        db.execute(delete(User).where(User.firm_id == firm_id))
        db.execute(delete(Firm).where(Firm.id == firm_id))
        db.commit()


def _add(partner: TestClient, host: str) -> dict:
    r = partner.post("/api/domains", json={"hostname": host})
    assert r.status_code == 201, r.text
    return r.json()


def _publish_txt(row: dict) -> None:
    txt = next(rec for rec in row["records"] if rec["type"] == "TXT")
    svc.MOCK_RECORDS[(txt["name"], "TXT")] = [txt["value"]]


def _verify(partner: TestClient, row: dict) -> dict:
    _publish_txt(row)
    r = partner.post(f"/api/domains/{row['id']}/check")
    assert r.status_code == 200, r.text
    assert r.json()["verified"] is True, r.json()
    return r.json()


# ---------------------------------------------------------------- host names

def test_normalise_host():
    assert svc.normalise_host("https://Wealth.Agent.IN/login?x=1") == "wealth.agent.in"
    assert svc.normalise_host("wealth.agent.in.") == "wealth.agent.in"
    assert svc.normalise_host("wealth.agent.in:443") == "wealth.agent.in"
    assert svc.normalise_host("धन.भारत") == "धन.भारत".encode("idna").decode()
    for bad in ["", "localhost", "10.0.0.1", "[::1]", "a..b", "-x.in", "user@x.in", "x.123", "under_score.in"]:
        with pytest.raises(svc.BadHost):
            svc.normalise_host(bad)


def test_platform_names_cannot_be_claimed(monkeypatch):
    monkeypatch.setattr(public_tls, "tls_settings", public_tls.TlsSettings(tls_allowed_hosts="app.mfd.in",
                                                                           tls_firm_domain="mfd.in"))
    assert svc.claim_problem("app.mfd.in")
    assert svc.claim_problem("someone.mfd.in")
    assert svc.claim_problem("mfd.in")
    assert svc.claim_problem("printer.local")
    assert svc.claim_problem("wealth.agent.in") is None


# ---------------------------------------------------------------- acceptance

def test_unverified_domain_is_refused_by_tls_allowed(partner):
    host = _host()
    row = _add(partner, host)
    assert row["verified"] is False and row["tls_status"] == "waiting"
    anonymous = TestClient(app)
    assert anonymous.get("/api/public/tls-allowed", params={"domain": host}).status_code == 404
    assert anonymous.get("/api/public/brand-by-host", params={"host": host}).status_code == 404
    # a wrong TXT value does not verify it
    svc.MOCK_RECORDS[(svc.txt_name(host), "TXT")] = ["mfd-office-verify=not-the-token"]
    checked = partner.post(f"/api/domains/{row['id']}/check").json()
    assert checked["verified"] is False and "does not match" in checked["last_error"]
    assert anonymous.get("/api/public/tls-allowed", params={"domain": host}).status_code == 404
    # nor is a name nobody added
    assert anonymous.get("/api/public/tls-allowed", params={"domain": _host()}).status_code == 404


def test_verified_domain_serves_the_firm_sign_in_and_manifest_name(partner):
    host = _host()
    row = _verify(partner, _add(partner, host))
    assert row["tls_status"] == "ready" and row["last_error"] is None
    anonymous = TestClient(app)
    assert anonymous.get("/api/public/tls-allowed", params={"domain": host.upper() + "."}).status_code == 200
    with SessionLocal() as db:
        assert db.scalar(select(FirmDomain.tls_status).where(FirmDomain.hostname == host)) == "issued"
        firm = db.get(Firm, _seed_firm_id())
        name, slug = firm.name, firm.slug
    brand = anonymous.get("/api/public/brand-by-host", params={"host": host})
    assert brand.status_code == 200, brand.text
    assert brand.json()["name"] == name and brand.json()["slug"] == slug
    # the web proxy forwards the browser's host; the API works it out without ?host
    by_header = anonymous.get("/api/public/brand-by-host", headers={"X-Forwarded-Host": host})
    assert by_header.status_code == 200 and by_header.json()["slug"] == slug


def test_user_of_another_firm_cannot_sign_in_on_that_domain(partner, other_firm):
    host = _host()
    _verify(partner, _add(partner, host))
    slug = TestClient(app).get("/api/public/brand-by-host", params={"host": host}).json()["slug"]
    # the branded sign-in on that domain sends the firm's link name with the login
    r = TestClient(app).post("/api/auth/login", json={"email": other_firm.email, "password": other_firm.password,
                                                     "firm_slug": slug})
    assert r.status_code == 403 and "another firm" in r.json()["detail"]
    ok = TestClient(app).post("/api/auth/login", json={"email": settings.seed_partner_email,
                                                      "password": settings.seed_password, "firm_slug": slug})
    assert ok.status_code == 200, ok.text
    # the host check the sign-in route uses (shared change in routers/auth.py)
    with SessionLocal() as db:
        request = SimpleNamespace(headers={"host": host})
        assert svc.login_refusal(db, request, other_firm.id)
        assert svc.login_refusal(db, request, _seed_firm_id()) is None
        assert svc.login_refusal(db, SimpleNamespace(headers={"host": "localhost:8020"}), other_firm.id) is None


def test_sign_in_on_firm_domain_is_refused_without_slug(partner, other_firm):
    """The API checks the host itself (FirmHostLogin), so leaving firm_slug out, or naming another
    firm, does not get another firm's user in on this firm's domain."""
    host = _host()
    _verify(partner, _add(partner, host))
    for headers in ({"X-Forwarded-Host": host}, {"Host": host}, {"Host": host, "X-Forwarded-Host": "localhost"}):
        r = TestClient(app).post("/api/auth/login", headers=headers,
                                 json={"email": other_firm.email, "password": other_firm.password})
        assert r.status_code == 403 and "another firm" in r.json()["detail"], (headers, r.text)
    r = TestClient(app).post("/api/auth/login", headers={"X-Forwarded-Host": host},
                             json={"email": other_firm.email, "password": other_firm.password,
                                   "firm_slug": other_firm.slug})
    assert r.status_code == 403
    # a wrong password is still just a wrong password: nothing said about which firm the email is with
    wrong = TestClient(app).post("/api/auth/login", headers={"X-Forwarded-Host": host},
                                 json={"email": other_firm.email, "password": "not-the-password"})
    assert wrong.status_code == 401
    # the firm's own people sign in there, and the other firm's partner still signs in on the platform's host
    own = TestClient(app).post("/api/auth/login", headers={"X-Forwarded-Host": host},
                               json={"email": settings.seed_partner_email, "password": settings.seed_password})
    assert own.status_code == 200, own.text
    assert TestClient(app).post("/api/auth/login", json={"email": other_firm.email,
                                                         "password": other_firm.password}).status_code == 200


# ---------------------------------------------------------------- the rest

def test_mock_dns_verifies_test_names(partner):
    """In mock mode a .test name behaves as if the firm added the records (nothing on the network)."""
    host = _host("test")
    row = _add(partner, host)
    r = partner.post(f"/api/domains/{row['id']}/check")
    assert r.json()["verified"] is True


def test_list_shows_steps_and_is_firm_scoped(partner, other_firm):
    row = _add(partner, _host())
    listing = partner.get("/api/domains").json()
    mine = next(d for d in listing["domains"] if d["id"] == row["id"])
    assert any(rec["type"] == "TXT" and rec["value"].startswith("mfd-office-verify=") for rec in mine["records"])
    assert listing["simulated"] is True
    other = TestClient(app)
    assert other.post("/api/auth/login", json={"email": other_firm.email, "password": other_firm.password}).status_code == 200
    assert all(d["id"] != row["id"] for d in other.get("/api/domains").json()["domains"])
    assert other.post(f"/api/domains/{row['id']}/check").status_code == 404
    assert other.delete(f"/api/domains/{row['id']}").status_code == 404
    # nor may it take the same name while the claim is fresh
    assert other.post("/api/domains", json={"hostname": mine["hostname"]}).status_code == 409


def test_stale_unverified_claim_gives_way(partner, other_firm):
    host = _host()
    row = _add(partner, host)
    with SessionLocal() as db:
        db.get(FirmDomain, row["id"]).created_at = datetime.now(UTC) - timedelta(days=30)
        db.commit()
    other = TestClient(app)
    other.post("/api/auth/login", json={"email": other_firm.email, "password": other_firm.password})
    r = other.post("/api/domains", json={"hostname": host})
    assert r.status_code == 201, r.text
    with SessionLocal() as db:
        assert db.scalar(select(FirmDomain.firm_id).where(FirmDomain.hostname == host)) == other_firm.id


def test_investor_cannot_manage_domains(investor):
    assert investor.get("/api/domains").status_code == 403
    assert investor.post("/api/domains", json={"hostname": _host()}).status_code == 403


def test_bad_and_duplicate_names(partner):
    assert partner.post("/api/domains", json={"hostname": "10.1.2.3"}).status_code == 400
    assert partner.post("/api/domains", json={"hostname": "printer.local"}).status_code == 400
    host = _host()
    _add(partner, host)
    assert partner.post("/api/domains", json={"hostname": host}).status_code == 409


def test_remove(partner):
    host = _host()
    row = _verify(partner, _add(partner, host))
    assert partner.delete(f"/api/domains/{row['id']}").status_code == 200
    assert TestClient(app).get("/api/public/tls-allowed", params={"domain": host}).status_code == 404


def test_inactive_firm_domain_is_refused(partner, other_firm):
    host = _host()
    with SessionLocal() as db:
        db.add(FirmDomain(firm_id=other_firm.id, hostname=host, token="t" * 32, verified_at=datetime.now(UTC),
                          tls_status="ready"))
        db.get(Firm, other_firm.id).is_active = False
        db.commit()
    anonymous = TestClient(app)
    assert anonymous.get("/api/public/tls-allowed", params={"domain": host}).status_code == 404
    assert anonymous.get("/api/public/brand-by-host", params={"host": host}).status_code == 404


def test_tls_keeps_platform_hosts_and_firm_subdomains(monkeypatch, other_firm):
    monkeypatch.setattr(public_tls, "tls_settings", public_tls.TlsSettings(tls_allowed_hosts="app.mfd.in",
                                                                           tls_firm_domain="mfd.in"))
    anonymous = TestClient(app)
    assert anonymous.get("/api/public/tls-allowed", params={"domain": "app.mfd.in"}).status_code == 200
    assert anonymous.get("/api/public/tls-allowed", params={"domain": f"{other_firm.slug}.mfd.in"}).status_code == 200
    assert anonymous.get("/api/public/tls-allowed", params={"domain": "nobody-here.mfd.in"}).status_code == 404
    brand = anonymous.get("/api/public/brand-by-host", params={"host": f"{other_firm.slug}.mfd.in"})
    assert brand.status_code == 200 and brand.json()["slug"] == other_firm.slug
    # the platform's own name is never a firm
    assert anonymous.get("/api/public/brand-by-host", params={"host": "app.mfd.in"}).status_code == 404


def test_brand_icon(other_firm):
    """A logo not yet moved out of the database (a data: URL) still serves."""
    with SessionLocal() as db:
        db.get(Firm, other_firm.id).logo = PNG
        db.commit()
    r = TestClient(app).get("/api/public/brand-icon", params={"slug": other_firm.slug})
    assert r.status_code == 200 and r.headers["content-type"] == "image/png"
    assert r.content.startswith(b"\x89PNG")
    assert TestClient(app).get("/api/public/brand-icon", params={"host": _host()}).status_code == 404


def _tiny_png() -> bytes:
    """A real 1x1 PNG (file storage checks the bytes, not just the name)."""
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(b"\x00\x0f\x76\x6e")) + chunk(b"IEND", b""))


def test_brand_icon_for_a_logo_saved_on_the_branding_page(partner):
    """The branding page keeps the logo as a file (/api/public/logos/<id>); the app icon serves it,
    by link name and on the firm's own domain."""
    png = _tiny_png()
    with SessionLocal() as db:
        firm = db.get(Firm, _seed_firm_id())
        before, slug = firm.logo, firm.slug
    try:
        r = partner.put("/api/branding", json={"logo": "data:image/png;base64," + base64.b64encode(png).decode()})
        assert r.status_code == 200, r.text
        assert agent_admin.LOGO_PATH.match(r.json()["logo"])
        icon = TestClient(app).get("/api/public/brand-icon", params={"slug": slug})
        assert icon.status_code == 200, icon.text
        assert icon.headers["content-type"] == "image/png" and icon.content == png
        host = _host()
        _verify(partner, _add(partner, host))
        by_host = TestClient(app).get("/api/public/brand-icon", headers={"X-Forwarded-Host": host})
        assert by_host.status_code == 200 and by_host.content == png
    finally:
        with SessionLocal() as db:
            firm = db.get(Firm, _seed_firm_id())
            new_id = agent_admin.logo_file_id(firm.logo)
            old_id = agent_admin.logo_file_id(before)
            if new_id is not None and new_id != old_id:
                f = db.get(StoredFile, new_id)
                try:
                    get_storage(f.backend).delete(f.storage_key)
                except Exception:
                    pass
                db.delete(f)
            if old_id is not None:  # store_logo let the old logo go; bring it back
                old = db.get(StoredFile, old_id)
                if old is not None:
                    old.deleted_at = old.retention_until = None
            firm.logo = before
            db.commit()


def test_same_name_added_at_the_same_moment_is_a_409(partner, other_firm, monkeypatch):
    """Two firms adding one name at once: the second insert hits the unique index and gets a 409, not a 500."""
    host = _host()
    real_token = svc.new_token

    def other_firm_wins():
        with SessionLocal() as db:
            db.add(FirmDomain(firm_id=other_firm.id, hostname=host, token=real_token(), tls_status="waiting"))
            db.commit()
        return real_token()

    monkeypatch.setattr(svc, "new_token", other_firm_wins)
    r = partner.post("/api/domains", json={"hostname": host})
    assert r.status_code == 409 and "Another firm" in r.json()["detail"]
    monkeypatch.setattr(svc, "new_token", real_token)
    assert partner.get("/api/domains").status_code == 200  # the session is still usable


def test_allowed_origins_and_cors(partner):
    host = _host()
    svc.forget_origins()
    assert f"https://{host}" not in svc.allowed_origins()
    _verify(partner, _add(partner, host))
    origins = svc.allowed_origins()
    assert f"https://{host}" in origins and settings.web_origin.rstrip("/") in origins
    cors = svc.DomainCORS(app=lambda *a: None, allow_origins=[settings.web_origin], allow_credentials=True)
    assert cors.is_allowed_origin(f"https://{host}")
    assert cors.is_allowed_origin(settings.web_origin)
    assert not cors.is_allowed_origin("https://evil.example")


def test_verify_job(partner):
    a, b = _add(partner, _host()), _add(partner, _host())
    _publish_txt(a)
    with SessionLocal() as db:
        ctx = JobContext(job_id=0, kind="domains.verify", firm_id=None, payload={}, attempt=1, db=db)
        result = registry.get("domains.verify").fn(ctx)
        db.commit()
        assert result["verified"] >= 1
        assert db.get(FirmDomain, a["id"]).verified_at is not None
        row_b = db.get(FirmDomain, b["id"])
        assert row_b.verified_at is None and row_b.last_checked_at is not None
        # checked just now, so the next run leaves it alone
        assert b["id"] not in [r.id for r in svc.due_rows(db)]


def test_points_here_and_production_settings(monkeypatch):
    monkeypatch.setattr(svc, "domain_settings", svc.DomainSettings(cname_target="clients.mfd.in", dns_mode="mock"))
    svc.MOCK_RECORDS[("_mfd-office.p35-x.in", "TXT")] = ["mfd-office-verify=abc"]
    svc.MOCK_RECORDS[("p35-x.in", "CNAME")] = ["clients.mfd.in"]
    assert svc.look_up("p35-x.in", "abc", svc.MockDns()) == svc.CheckResult(True, True, None)
    svc.MOCK_RECORDS[("p35-x.in", "CNAME")] = ["elsewhere.in"]
    svc.MOCK_RECORDS[("p35-x.in", "A")] = ["203.0.113.9"]
    result = svc.look_up("p35-x.in", "abc", svc.MockDns())
    assert result.verified and result.points_here is False and "does not point here" in result.error
    assert svc.DomainSettings(dns_mode="mock").problems("prod")
    assert svc.DomainSettings(dns_mode="live", cname_target="clients.mfd.in").problems("prod") == []
    assert svc.DomainSettings().problems("dev") == []
