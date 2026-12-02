"""Data lifecycle (P23): exports, data requests, investor erasure, firm closure and retention.

Every test builds its own firm inside one transaction that is rolled back at the end (the API is
pointed at the same session), and files go to a temporary folder, so nothing here is kept. Audit
events the request middleware writes on its own connection stay (they are append-only), tagged by
firm ids that no longer exist.
"""

from __future__ import annotations

import csv
import io
import json
import secrets
import zipfile
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from urllib.parse import urlparse

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text, update
from sqlalchemy.orm import Session
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Route

from app import crypto
from app.db import engine, get_db
from app.integrations import storage
from app.integrations.filestore import save_file
from app.integrations.razorpay import RazorpayError
from app.integrations.storage import LocalDisk
from app.jobs.handlers import data_lifecycle
from app.jobs.registry import JobContext
from app.main import app
from app.model_parts.audit import AuditEvent
from app.model_parts.billing import Payment, Subscription, WebhookEvent
from app.model_parts.brokerage_files import BrokerageBatch, BrokerageLine
from app.model_parts.crm import Lead
from app.model_parts.data_requests import DataExport, DataRequest, ErasedSubject, RetainedBillingRecord
from app.model_parts.files import StoredFile
from app.model_parts.inbound_mail import InboundMessage
from app.model_parts.investor_master import FolioNominee
from app.model_parts.jobs import Job
from app.model_parts.mail import MailOutbox
from app.model_parts.sessions import UserMfa, UserSession
from app.models import (
    Arn,
    BankAccount,
    Brokerage,
    Client,
    Family,
    Firm,
    Folio,
    Goal,
    GoalMapping,
    Mandate,
    OtherAsset,
    RtaUpload,
    Scheme,
    Sip,
    Transaction,
    User,
)
from app.security import COOKIE, hash_password
from app.services import data_erasure, data_requests
from app.services.data_export import lifecycle_settings

PDF = b"%PDF-1.7\n1 0 obj << /Type /Catalog >> endobj\ntrailer\n%%EOF\n"
RTA_CSV = b"FOLIO,AMOUNT\n123,1000\n"
LOOKUP = "test-lookup-key-" + "y" * 32


# ---------------------------------------------------------------- fixtures

@pytest.fixture
def sandbox():
    connection = engine.connect()
    outer = connection.begin()
    session = Session(bind=connection, join_transaction_mode="create_savepoint", expire_on_commit=False)

    def override():
        yield session

    app.dependency_overrides[get_db] = override
    yield session
    app.dependency_overrides.pop(get_db, None)
    session.close()
    outer.rollback()
    connection.close()


@pytest.fixture
def disk(tmp_path):
    store = LocalDisk(tmp_path / "files")
    storage.use_storage(store)
    yield store
    storage.use_storage(None)


def sign_in(email: str, password: str) -> TestClient:
    c = TestClient(app)
    r = c.post("/api/auth/login", json={"email": email, "password": password})
    assert r.status_code == 200, r.text
    return c


class World:
    """A firm with two families' worth of data, signed-in partner and investor."""

    def __init__(self, db: Session, disk: LocalDisk):
        tag = secrets.token_hex(4)
        self.password = secrets.token_urlsafe(12)
        self.firm = Firm(name=f"Lifecycle Test {tag}", contact_email=f"office-{tag}@lifecycle.test")
        db.add(self.firm)
        db.flush()
        f = self.firm.id
        self.partner = User(firm_id=f, email=f"partner-{tag}@lifecycle.test", name="Pat Partner", role="partner",
                            password_hash=hash_password(self.password))
        self.staff = User(firm_id=f, email=f"staff-{tag}@lifecycle.test", name="Sam Staff", role="staff",
                          password_hash=hash_password(self.password))
        self.family = Family(firm_id=f, name="Mehta family")
        self.other_family = Family(firm_id=f, name="Rao family")
        db.add_all([self.partner, self.staff, self.family, self.other_family])
        db.flush()
        def pan() -> str:
            return "".join(secrets.choice("ABCDEFGHJK") for _ in range(5)) + "1234" + "Z"

        self.head = Client(firm_id=f, family_id=self.family.id, name="Asha Mehta", pan=pan(), email=f"asha-{tag}@lifecycle.test",
                           mobile="9800000001", dob=date(1980, 1, 2), address="1 Main Road", city="Pune", is_family_head=True)
        self.spouse = Client(firm_id=f, family_id=self.family.id, name="Ravi Mehta", pan=pan(), email=f"ravi-{tag}@lifecycle.test")
        self.stranger = Client(firm_id=f, family_id=self.other_family.id, name="Kiran Rao", pan=pan(), is_family_head=True)
        db.add_all([self.head, self.spouse, self.stranger])
        db.flush()
        self.investor = User(firm_id=f, email=f"login-{tag}@lifecycle.test", name="Asha Mehta", role="client",
                             client_id=self.head.id, password_hash=hash_password(self.password))
        db.add(self.investor)
        scheme = db.scalars(select(Scheme).order_by(Scheme.id).limit(1)).first()
        assert scheme is not None, "the seeded database has schemes"
        self.scheme = scheme
        today = date.today()
        for c in (self.head, self.spouse, self.stranger):
            folio = Folio(client_id=c.id, amc_id=scheme.amc_id, folio_no=f"F{c.id}", held_via="agent")
            db.add(folio)
            db.flush()
            for i in range(3):
                db.add(Transaction(firm_id=f, client_id=c.id, folio_id=folio.id, scheme_id=scheme.id,
                                   date=today - timedelta(days=30 * (i + 1)), type="purchase", amount=Decimal("1000.50"),
                                   units=Decimal("10.1234"), nav=Decimal("98.8312"), source="manual"))
            db.add(Sip(firm_id=f, client_id=c.id, folio_id=folio.id, scheme_id=scheme.id, amount=Decimal(500),
                       start_date=today - timedelta(days=400), bank_last4="4321"))
            db.add(BankAccount(client_id=c.id, bank_name="Test Bank", account_no=f"00{c.id}99", ifsc="TEST0000001"))
            db.add(OtherAsset(client_id=c.id, kind="asset", category="Fixed deposit", name="=SUM(A1)", value=Decimal(25000), as_on=today))
            db.add(FolioNominee(firm_id=f, client_id=c.id, folio_id=folio.id, folio_no=folio.folio_no, position=1, name="Nominee Person"))
            goal = Goal(client_id=c.id, kind="retirement", name="Retire", present_cost=Decimal(1000000), target_date=today + timedelta(days=3650))
            db.add(goal)
            db.flush()
            db.add(GoalMapping(goal_id=goal.id, folio_id=folio.id, scheme_id=scheme.id))
            db.add(Brokerage(firm_id=f, amc_id=scheme.amc_id, client_id=c.id, month=today.replace(day=1), amount=Decimal("12.34")))
        db.add(RtaUpload(firm_id=f, rta="CAMS", filename="wbr2.csv"))
        db.add(Arn(firm_id=f, code=f"ARN-{secrets.randbelow(10**6)}", holder_name="Pat Partner", is_primary=True))
        db.flush()
        head_bank = db.scalars(select(BankAccount.id).where(BankAccount.client_id == self.head.id)).first()
        self.mandate = Mandate(client_id=self.head.id, bank_account_id=head_bank, platform="BSE", mandate_type="ENACH",
                               amount_limit=Decimal(50000), umrn="UMRN0001")
        db.add(self.mandate)
        # what the registrar's brokerage file and the CRM hold about the head of the family
        batch = BrokerageBatch(firm_id=f, filename="brokerage.csv", rta="CAMS", status="processed")
        db.add(batch)
        db.flush()
        head_folio = db.scalars(select(Folio).where(Folio.client_id == self.head.id)).one()
        self.line = BrokerageLine(firm_id=f, batch_id=batch.id, rta="CAMS", folio=head_folio.folio_no, amc_id=scheme.amc_id,
                                  investor_name="ASHA MEHTA", client_id=self.head.id, type="trail", gross=Decimal("10.00"),
                                  net=Decimal("9.00"), month=today.replace(day=1), dedupe_key=secrets.token_hex(16),
                                  raw={"INV_NAME": "ASHA MEHTA", "PAN": self.head.pan})
        self.lead = Lead(firm_id=f, name="Asha Mehta", email=self.head.email, mobile="9800000001", client_id=self.head.id,
                         notes="Met at the Pune seminar")
        self.mail_in = InboundMessage(firm_id=f, message_key=secrets.token_hex(32), channel="test",
                                      from_address=f"Asha Mehta <{self.head.email}>", subject="My new address")
        db.add_all([self.line, self.lead, self.mail_in])
        db.flush()
        self.rta_file = save_file(db, firm_id=f, kind="rta_raw", data=RTA_CSV, original_name="wbr2.csv", created_by=self.partner.id).file
        self.cas_file = save_file(db, firm_id=f, kind="cas_pdf", data=PDF, original_name="asha-cas.pdf", client_id=self.head.id).file
        db.flush()
        self.db = db
        self.disk = disk

    def office(self) -> TestClient:
        return sign_in(self.partner.email, self.password)

    def me(self) -> TestClient:
        return sign_in(self.investor.email, self.password)


@pytest.fixture
def world(sandbox, disk) -> World:
    return World(sandbox, disk)


def run_job(db: Session, kind: str, payload: dict, firm_id: int | None = None):
    fn = {"data.export": data_lifecycle.export, "data.retention": data_lifecycle.retention,
          "data.firm_closures": data_lifecycle.firm_closures, "data.requests_due": data_lifecycle.requests_due}[kind]
    return fn(JobContext(job_id=0, kind=kind, firm_id=firm_id, payload=payload, attempt=1, db=db))


def outbox(db: Session, address: str) -> list[MailOutbox]:
    return list(db.scalars(select(MailOutbox).where(func.lower(MailOutbox.to_address) == address.lower()).order_by(MailOutbox.id)))


def download_zip(client: TestClient, export_id: int) -> zipfile.ZipFile:
    link = client.get(f"/api/data/exports/{export_id}/link")
    assert link.status_code == 200, link.text
    u = urlparse(link.json()["url"])
    r = client.get(f"{u.path}?{u.query}")
    assert r.status_code == 200, r.text
    assert r.headers["content-type"] == "application/zip"
    return zipfile.ZipFile(io.BytesIO(r.content))


def scalar(db: Session, sql: str, **params) -> int:
    return db.execute(text(sql), params).scalar_one()


def firm_db_counts(db: Session, firm_id: int) -> dict[str, int]:
    """Row counts worked out straight from the database, independently of the export code."""
    by_client = "(SELECT id FROM clients WHERE firm_id = :f)"
    return {
        "clients": scalar(db, "SELECT count(*) FROM clients WHERE firm_id = :f", f=firm_id),
        "families": scalar(db, "SELECT count(*) FROM families WHERE firm_id = :f", f=firm_id),
        "bank_accounts": scalar(db, f"SELECT count(*) FROM bank_accounts WHERE client_id IN {by_client}", f=firm_id),
        "folios": scalar(db, f"SELECT count(*) FROM folios WHERE client_id IN {by_client}", f=firm_id),
        "folio_nominees": scalar(db, "SELECT count(*) FROM folio_nominees WHERE firm_id = :f", f=firm_id),
        "folio_joint_holders": scalar(db, "SELECT count(*) FROM folio_joint_holders WHERE firm_id = :f", f=firm_id),
        "transactions": scalar(db, "SELECT count(*) FROM transactions WHERE firm_id = :f", f=firm_id),
        "sips": scalar(db, "SELECT count(*) FROM sips WHERE firm_id = :f", f=firm_id),
        "goals": scalar(db, f"SELECT count(*) FROM goals WHERE client_id IN {by_client}", f=firm_id),
        "goal_mappings": scalar(db, f"SELECT count(*) FROM goal_mappings WHERE goal_id IN (SELECT id FROM goals WHERE client_id IN {by_client})", f=firm_id),
        "other_assets": scalar(db, f"SELECT count(*) FROM other_assets WHERE client_id IN {by_client}", f=firm_id),
        "mandates": scalar(db, f"SELECT count(*) FROM mandates WHERE client_id IN {by_client}", f=firm_id),
        "orders": scalar(db, "SELECT count(*) FROM orders WHERE firm_id = :f", f=firm_id),
        "consents": scalar(db, "SELECT count(*) FROM consents WHERE firm_id = :f", f=firm_id),
        "service_requests": scalar(db, "SELECT count(*) FROM service_requests WHERE firm_id = :f", f=firm_id),
        "documents": scalar(db, "SELECT count(*) FROM documents WHERE firm_id = :f", f=firm_id),
        "retirement_plans": scalar(db, "SELECT count(*) FROM retirement_plans WHERE firm_id = :f", f=firm_id),
        "other_holdings": scalar(db, f"SELECT count(*) FROM other_holdings WHERE client_id IN {by_client}", f=firm_id),
        "risk_assessments": scalar(db, "SELECT count(*) FROM risk_assessments WHERE firm_id = :f", f=firm_id),
        "folio_details": scalar(db, "SELECT count(*) FROM folio_details WHERE firm_id = :f", f=firm_id),
        "whatsapp_opt_ins": scalar(db, "SELECT count(*) FROM whatsapp_opt_ins WHERE firm_id = :f", f=firm_id),
        "consent_notices": scalar(db, "SELECT count(*) FROM consent_notices WHERE firm_id = :f", f=firm_id),
        "crm_leads": scalar(db, "SELECT count(*) FROM crm_leads WHERE firm_id = :f", f=firm_id),
        "client_tags": scalar(db, "SELECT count(*) FROM client_tags WHERE firm_id = :f", f=firm_id),
        "client_segments": scalar(db, "SELECT count(*) FROM client_segments WHERE firm_id = :f", f=firm_id),
        "gst_invoices": scalar(db, "SELECT count(*) FROM gst_invoices WHERE buyer_firm_id = :f", f=firm_id),
        "statement_settings": scalar(db, "SELECT count(*) FROM statement_settings WHERE firm_id = :f", f=firm_id),
        "report_schedules": scalar(db, "SELECT count(*) FROM report_schedules WHERE firm_id = :f", f=firm_id),
        "report_runs": scalar(db, "SELECT count(*) FROM report_runs WHERE firm_id = :f", f=firm_id),
        "crm_notes": scalar(db, "SELECT count(*) FROM crm_notes WHERE firm_id = :f", f=firm_id),
        "crm_tasks": scalar(db, "SELECT count(*) FROM crm_tasks WHERE firm_id = :f", f=firm_id),
        "brokerage": scalar(db, "SELECT count(*) FROM brokerage WHERE firm_id = :f", f=firm_id),
        "brokerage_lines": scalar(db, "SELECT count(*) FROM brokerage_lines WHERE firm_id = :f", f=firm_id),
        "arns": scalar(db, "SELECT count(*) FROM arns WHERE firm_id = :f", f=firm_id),
        "team": scalar(db, "SELECT count(*) FROM users WHERE firm_id = :f AND role <> 'client'", f=firm_id),
        "rta_uploads": scalar(db, "SELECT count(*) FROM rta_uploads WHERE firm_id = :f", f=firm_id),
        "files": scalar(db, "SELECT count(*) FROM stored_files WHERE firm_id = :f AND kind <> 'export'", f=firm_id),
    }


def check_zip_matches(zf: zipfile.ZipFile, expected: dict[str, int]) -> dict:
    manifest = json.loads(zf.read("manifest.json"))
    assert manifest["tables"] == expected
    for name, n in expected.items():
        rows = list(csv.reader(io.StringIO(zf.read(f"csv/{name}.csv").decode("utf-8"))))
        assert len(rows) - 1 == n, name  # a header, then one line per row
        assert len(json.loads(zf.read(f"json/{name}.json"))) == n, name
    return manifest


# ---------------------------------------------------------------- exports

def test_firm_export_zip_opens_and_counts_match_the_database(world: World):
    db = world.db
    office = world.office()
    r = office.post("/api/data/exports", json={"scope": "firm", "include_raw": True})
    assert r.status_code == 202, r.text
    export_id = r.json()["id"]
    assert r.json()["status"] == "queued"
    # asking again while it is being made hands back the same export
    again = office.post("/api/data/exports", json={"scope": "firm", "include_raw": True})
    assert again.json()["id"] == export_id and again.json()["created"] is False

    result = run_job(db, "data.export", {"export_id": export_id}, world.firm.id)
    assert result["tables"]["transactions"] == 9

    zf = download_zip(office, export_id)
    assert zf.testzip() is None
    manifest = check_zip_matches(zf, firm_db_counts(db, world.firm.id))
    assert manifest["scope"] == "firm"
    # money stays exact, and a cell that looks like a formula cannot run
    txns = list(csv.DictReader(io.StringIO(zf.read("csv/transactions.csv").decode())))
    assert txns[0]["amount"] == "1000.50" and txns[0]["units"] == "10.1234"
    assets = list(csv.DictReader(io.StringIO(zf.read("csv/other_assets.csv").decode())))
    assert assets[0]["name"] == "'=SUM(A1)"
    assert "storage_key" not in zf.read("csv/files.csv").decode()
    # the raw files, byte for byte
    raw = {e["file_id"]: e for e in manifest["raw_files"]}
    assert zf.read(raw[world.rta_file.id]["path"]) == RTA_CSV
    assert zf.read(raw[world.cas_file.id]["path"]) == PDF

    # kept for a day, and the partner got the signed link by email
    row = db.get(DataExport, export_id)
    assert row.status == "ready"
    assert timedelta(hours=23) < row.expires_at - datetime.now(UTC) <= timedelta(hours=24)
    stored = db.get(StoredFile, row.stored_file_id)
    assert stored.kind == "export" and stored.retention_until == row.expires_at
    mails = outbox(db, world.partner.email)
    assert mails and f"/api/data/exports/{export_id}/download?token=" in mails[-1].text


def test_export_link_needs_the_right_person_signed_in(world: World):
    db = world.db
    office = world.office()
    export_id = office.post("/api/data/exports", json={"scope": "firm"}).json()["id"]
    run_job(db, "data.export", {"export_id": export_id}, world.firm.id)
    url = urlparse(office.get(f"/api/data/exports/{export_id}/link").json()["url"])
    path = f"{url.path}?{url.query}"

    signed_out = TestClient(app).get(path, follow_redirects=False)
    assert signed_out.status_code == 303 and signed_out.headers["location"] == "/login"
    assert world.me().get(path).status_code == 404  # an investor never sees the firm's export
    staff = sign_in(world.staff.email, world.password)
    assert staff.get(path).status_code == 404  # only partners, for an office export
    assert office.get(f"/api/data/exports/{export_id}/download?token=not-a-real-token").status_code == 403
    # staff cannot export the whole firm
    assert staff.post("/api/data/exports", json={"scope": "firm"}).status_code == 403
    # after the day is up the link is gone
    db.execute(update(DataExport).where(DataExport.id == export_id).values(expires_at=datetime.now(UTC) - timedelta(minutes=1)))
    db.flush()
    assert office.get(path).status_code == 410


def test_export_needs_recent_two_step_verification(world: World):
    db = world.db
    crypto.use_keys([Fernet.generate_key().decode()], LOOKUP)
    try:
        office = world.office()
        db.add(UserMfa(user_id=world.partner.id, secret="JBSWY3DPEHPK3PXP", enabled_at=datetime.now(UTC)))
        db.flush()
        r = office.post("/api/data/exports", json={"scope": "firm"})
        assert r.status_code == 403 and r.headers["x-mfa-required"] == "recent"
        db.execute(update(UserSession).where(UserSession.user_id == world.partner.id).values(mfa_at=datetime.now(UTC)))
        db.flush()
        assert office.post("/api/data/exports", json={"scope": "firm"}).status_code == 202
    finally:
        crypto.use_keys(None)


def test_investor_downloads_only_their_own_family(world: World):
    db = world.db
    me = world.me()
    r = me.post("/api/data/exports", json={"scope": "firm", "include_raw": True})  # scope is forced to their own
    assert r.status_code == 202, r.text
    export_id = r.json()["id"]
    assert db.get(DataExport, export_id).scope == "client"
    run_job(db, "data.export", {"export_id": export_id}, world.firm.id)

    zf = download_zip(me, export_id)
    manifest = json.loads(zf.read("manifest.json"))
    assert "brokerage" not in manifest["tables"] and "rta_uploads" not in manifest["tables"]
    names = {c["name"] for c in json.loads(zf.read("json/clients.json"))}
    assert names == {"Asha Mehta", "Ravi Mehta"}  # the head sees the family, never another
    family_ids = [world.head.id, world.spouse.id]
    assert manifest["tables"]["transactions"] == db.scalar(
        select(func.count()).select_from(Transaction).where(Transaction.client_id.in_(family_ids)))
    assert manifest["tables"]["files"] == 1  # their CAS statement, not the registrar file
    assert [e["file_id"] for e in manifest["raw_files"]] == [world.cas_file.id]
    assert world.office().get(f"/api/data/exports/{export_id}/link").status_code == 404
    mine = me.get("/api/data/mine").json()
    assert mine["exports"][0]["id"] == export_id and mine["exports"][0]["can_download"] is True


# ---------------------------------------------------------------- requests

def test_requests_have_due_dates_and_overdue_ones_are_flagged(world: World):
    db = world.db
    me, office = world.me(), world.office()
    r = me.post("/api/data/requests", json={"kind": "correction", "details": "My mobile number changed"})
    assert r.status_code == 201, r.text
    req = r.json()
    due = datetime.fromisoformat(req["due_at"])
    assert abs((due - datetime.now(UTC)) - timedelta(days=lifecycle_settings().request_due_days)) < timedelta(minutes=5)
    assert req["overdue"] is False and req["days_left"] == lifecycle_settings().request_due_days
    assert me.post("/api/data/requests", json={"kind": "correction"}).status_code == 409
    # the office hears of it
    assert any("New data request" in m.subject for m in outbox(db, world.partner.email))
    # another family's investor cannot be named by this investor
    assert me.post("/api/data/requests", json={"kind": "access", "client_id": world.stranger.id}).status_code == 404

    logged = office.post("/api/data/requests", json={"kind": "grievance", "client_id": world.stranger.id, "details": "Called"})
    assert logged.status_code == 201 and logged.json()["channel"] == "office"
    db.execute(update(DataRequest).where(DataRequest.id == logged.json()["id"]).values(due_at=datetime.now(UTC) - timedelta(days=2)))
    db.flush()

    queue = office.get("/api/data/requests").json()
    assert [q["id"] for q in queue][:1] == [logged.json()["id"]]  # overdue first
    assert queue[0]["overdue"] is True and queue[0]["days_left"] < 0
    assert next(q for q in queue if q["id"] == req["id"])["overdue"] is False
    overview = office.get("/api/data/overview").json()
    assert overview["requests"]["overdue"] == 1 and overview["requests"]["open"] == 2

    # the daily reminder lists the overdue one once a day
    first = run_job(db, "data.requests_due", {}, world.firm.id)
    assert first["overdue"] == 1 and first["emails"] >= 1
    assert run_job(db, "data.requests_due", {}, world.firm.id)["emails"] == 0

    # answering closes it and tells the investor
    done = office.patch(f"/api/data/requests/{req['id']}", json={"status": "completed", "response": "Updated it."})
    assert done.status_code == 200 and done.json()["status"] == "completed" and done.json()["overdue"] is False
    assert any("dealt with" in m.subject for m in outbox(db, world.head.email))
    assert me.get("/api/data/mine").json()["requests"][0]["response"] == "Updated it."
    assert me.get("/api/data/requests").status_code == 403  # the queue is the office's


def test_investor_can_withdraw_and_erasure_needs_erase(world: World):
    me, office = world.me(), world.office()
    access = me.post("/api/data/requests", json={"kind": "access"}).json()
    assert me.post(f"/api/data/requests/{access['id']}/withdraw").json()["status"] == "withdrawn"
    erasure = me.post("/api/data/requests", json={"kind": "erasure"}).json()
    r = office.patch(f"/api/data/requests/{erasure['id']}", json={"status": "completed"})
    assert r.status_code == 400
    staff = sign_in(world.staff.email, world.password)
    assert staff.post(f"/api/data/requests/{erasure['id']}/erase", json={}).status_code == 403


# ---------------------------------------------------------------- erasure

def test_investor_erasure_removes_pii_and_the_login(world: World):
    db = world.db
    me = world.me()
    head_id, pan, email, head_email = world.head.id, world.head.pan, world.investor.email, world.head.email
    req = me.post("/api/data/requests", json={"kind": "erasure", "details": "Please delete me"}).json()
    cas_key = world.cas_file.storage_key
    assert world.disk.exists(cas_key)

    r = world.office().post(f"/api/data/requests/{req['id']}/erase", json={})  # automatic: recent purchases → hold
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["status"] == "completed" and out["result"]["mode"] == "anonymised" and out["result"]["hold"] is True
    assert out["details"] is None

    db.expire_all()
    client = db.get(Client, head_id)
    assert client.name == f"Erased investor {head_id}"
    for field in ("pan", "email", "mobile", "dob", "address", "city", "family_id", "notes"):
        assert getattr(client, field) is None, field
    assert db.scalar(select(func.count()).select_from(BankAccount).where(BankAccount.client_id == head_id)) == 0
    assert db.scalar(select(func.count()).select_from(FolioNominee).where(FolioNominee.client_id == head_id)) == 0
    assert db.scalar(select(func.count()).select_from(Goal).where(Goal.client_id == head_id)) == 0
    assert db.scalar(select(func.count()).select_from(OtherAsset).where(OtherAsset.client_id == head_id)) == 0
    # the ledger stays, tied to the blank record
    assert db.scalar(select(func.count()).select_from(Transaction).where(Transaction.client_id == head_id)) == 3
    assert db.scalar(select(Sip.bank_last4).where(Sip.client_id == head_id)) is None
    # files and the sign-in are gone
    assert db.scalar(select(func.count()).select_from(StoredFile).where(StoredFile.client_id == head_id)) == 0
    assert not world.disk.exists(cas_key)
    assert db.scalar(select(func.count()).select_from(User).where(User.email == email)) == 0
    assert me.get("/api/auth/me").status_code == 401
    assert TestClient(app).post("/api/auth/login", json={"email": email, "password": world.password}).status_code == 401
    # the PAN is nowhere in the erasure record
    event = db.scalars(select(AuditEvent).where(AuditEvent.action == "client.erased", AuditEvent.entity_id == str(head_id))).one()
    assert pan not in json.dumps(event.after) and event.firm_id == world.firm.id
    # the investor heard back at the address they had
    assert any("dealt with" in m.subject for m in outbox(db, head_email))
    # nothing outside the client row names them any more
    line = db.get(BrokerageLine, world.line.id)
    assert line.investor_name is None and line.raw is None and line.client_id == head_id
    assert db.get(Lead, world.lead.id) is None
    mail_in = db.get(InboundMessage, world.mail_in.id)
    assert mail_in.from_address is None and mail_in.subject is None
    # the kept record cannot be refilled by an import, and the registrar feeds are told to leave them out
    assert set(data_erasure.all_profile_locks()) <= set(client.locked_fields)
    kinds = {r.kind for r in db.scalars(select(ErasedSubject).where(ErasedSubject.firm_id == world.firm.id))}
    assert kinds == {"pan", "folio", "email"}
    assert data_erasure.suppressed(db, world.firm.id, pan=pan.lower()).client_id == head_id
    assert data_erasure.suppressed(db, world.firm.id, folio_no=f"0F{head_id} / 12", amc_id=world.scheme.amc_id) is not None
    assert data_erasure.suppressed(db, world.firm.id, pan=world.spouse.pan) is None
    assert not any(pan in str(r.lookup) for r in db.scalars(select(ErasedSubject)))


def test_erasure_without_a_hold_clears_brokerage_leads_and_mail(world: World):
    db = world.db
    head_id, pan = world.head.id, world.head.pan
    result = data_erasure.erase_client(db, world.head, hold=False)
    assert result["mode"] == "deleted"
    db.expire_all()
    assert db.get(Client, head_id) is None
    line = db.get(BrokerageLine, world.line.id)
    assert line is not None and line.client_id is None and line.investor_name is None and line.raw is None
    assert db.get(Lead, world.lead.id) is None
    assert db.get(InboundMessage, world.mail_in.id).from_address is None
    # no record is left to file them under, so the feeds must skip them
    entry = data_erasure.suppressed(db, world.firm.id, pan=pan)
    assert entry is not None and entry.client_id is None


# ---------------------------------------------------------------- registrar feeds after erasure

MASTER_HEADER = ["FOLIOCHK", "INV_NAME", "PAN_NO", "PRODUCT", "ADDRESS1", "CITY", "PINCODE", "INV_DOB", "EMAIL",
                 "MOBILE_NO", "TAX_STATUS", "BANK_NAME", "AC_NO", "AC_TYPE", "IFSC_CODE", "NOM_NAME", "RELATION",
                 "NOM_PERCEN"]


class MasterTable:
    def __init__(self, rows: list[list], layout: str = "WBR9"):
        self.header, self.rows, self.layout, self.extra = MASTER_HEADER, rows, layout, {}


def master_row(folio: str, pan: str) -> list:
    return [folio, "ASHA MEHTA", pan, "P1", "1 Main Road", "Pune", "411001", "02-Jan-1980", "asha@example.test",
            "9800000001", "Individual", "Test Bank", "001234599", "SB", "TEST0000001", "NEW NOMINEE", "Son", "100"]


def run_master(world: World, row: list):
    from app.services.rta.investor_master import import_master

    return import_master(world.db, world.firm.id, "CAMS", MasterTable([row]),
                         resolve_scheme=lambda key: world.scheme.id if key.product_code == "P1" else None)


def test_investor_master_row_found_by_folio_does_not_refill_an_erased_investor(world: World):
    db = world.db
    head_id, folio_no = world.head.id, f"F{world.head.id}"
    data_erasure.erase_client(db, world.head, hold=True)
    result = run_master(world, master_row(folio_no, ""))  # the registrar row without a PAN finds the record by its folio
    assert not result.errors and result.counts.get("clients_created", 0) == 0, result
    db.expire_all()
    client = db.get(Client, head_id)
    assert client.name == f"Erased investor {head_id}"
    for field in ("pan", "email", "mobile", "dob", "address", "city", "pincode"):
        assert getattr(client, field) is None, field
    assert db.scalar(select(func.count()).select_from(BankAccount).where(BankAccount.client_id == head_id)) == 0
    assert db.scalar(select(func.count()).select_from(FolioNominee).where(FolioNominee.client_id == head_id)) == 0


def test_investor_master_row_with_an_erased_pan_does_not_bring_the_investor_back(world: World):
    db = world.db
    pan, folio_no = world.head.pan, f"F{world.head.id}"
    data_erasure.erase_client(db, world.head, hold=True)
    run_master(world, master_row(folio_no, pan))
    db.expire_all()
    assert db.scalar(select(func.count()).select_from(Client).where(Client.firm_id == world.firm.id, Client.pan == pan)) == 0
    assert db.scalar(select(func.count()).select_from(Client).where(
        Client.firm_id == world.firm.id, func.lower(Client.email) == "asha@example.test")) == 0


def assert_still_anonymised(db: Session, client_id: int) -> None:
    client = db.get(Client, client_id)
    assert client.name == f"Erased investor {client_id}"
    for field in ("pan", "email", "mobile", "dob", "address", "city", "pincode"):
        assert getattr(client, field) is None, field
    assert db.scalar(select(func.count()).select_from(BankAccount).where(BankAccount.client_id == client_id)) == 0
    assert db.scalar(select(func.count()).select_from(FolioNominee).where(FolioNominee.client_id == client_id)) == 0


def clients_named_asha(db: Session, firm_id: int, pan: str) -> int:
    return db.scalar(select(func.count()).select_from(Client).where(
        Client.firm_id == firm_id, (Client.pan == pan) | Client.name.ilike("%asha%") | Client.email.ilike("asha@%")))


def test_investor_master_row_with_an_erased_pan_is_skipped_when_no_record_was_kept(world: World):
    db = world.db
    pan, folio_no = world.head.pan, f"F{world.head.id}"
    data_erasure.erase_client(db, world.head, hold=False)
    result = run_master(world, master_row(folio_no, pan))
    assert not result.errors and result.counts.get("clients_created", 0) == 0, result
    assert result.counts["erased_skipped"] == 1
    assert [w["message"] for w in result.warnings] == ["investor erased at their request; row not imported"]
    db.expire_all()
    assert clients_named_asha(db, world.firm.id, pan) == 0


TXN_HEADER = ["FOLIO_NO", "PRODCODE", "TRXNNO", "TRADDATE", "TRXNTYPE", "UNITS", "AMOUNT", "PURPRICE", "BROKCODE",
              "PAN", "INV_NAME", "EMAIL", "MOBILE"]


class TxnTable:
    def __init__(self, rows: list[list]):
        self.header, self.rows = TXN_HEADER, rows


def run_transactions(world: World, folio_no: str, pan: str):
    from app.services.rta.transactions import apply_transactions

    arn = world.db.scalar(select(Arn.code).where(Arn.firm_id == world.firm.id))
    row = [folio_no, "P1", f"T{secrets.randbelow(10**8)}", date.today() - timedelta(days=5), "P", "10.0000", "1000.00",
           "100.0000", arn, pan, "ASHA MEHTA", "asha@example.test", "9800000001"]
    return apply_transactions(world.db, world.firm.id, "CAMS", TxnTable([row]),
                              resolve_scheme=lambda ref: world.scheme if ref.product_code == "P1" else None)


def test_transaction_row_with_an_erased_pan_is_skipped_when_no_record_was_kept(world: World):
    db = world.db
    pan, folio_no = world.head.pan, f"NEW{world.head.id}"
    data_erasure.erase_client(db, world.head, hold=False)
    result = run_transactions(world, folio_no, pan)
    assert (result.imported, result.skipped, result.errors, result.new_clients, result.new_folios) == (0, 1, 0, 0, 0), result
    assert {"row": 1, "level": "warning", "message": "investor erased at their request; row not imported"} in result.log
    db.expire_all()
    assert clients_named_asha(db, world.firm.id, pan) == 0
    assert db.scalar(select(func.count()).select_from(Folio).where(Folio.folio_no == folio_no)) == 0


def test_transaction_row_with_an_erased_pan_is_filed_under_the_anonymised_record(world: World):
    db = world.db
    head_id, pan, folio_no = world.head.id, world.head.pan, f"NEW{world.head.id}"
    data_erasure.erase_client(db, world.head, hold=True)
    result = run_transactions(world, folio_no, pan)
    assert (result.imported, result.errors, result.new_clients, result.new_folios) == (1, 0, 0, 1), result
    db.expire_all()
    folio = db.scalars(select(Folio).where(Folio.folio_no == folio_no)).one()
    assert folio.client_id == head_id
    assert db.scalars(select(Transaction).where(Transaction.folio_id == folio.id)).one().client_id == head_id
    assert clients_named_asha(db, world.firm.id, pan) == 0
    assert_still_anonymised(db, head_id)


SIP_HEADER = ["Product Code", "Folio Number", "Investor Name", "PAN Number", "SIP Reg No", "Transaction Type",
              "Registration Date", "Start Date", "End Date", "Frequency", "SIP Day", "Amount", "Status",
              "Bank Account Number"]


class SipTable:
    def __init__(self, rows: list[list], layout: str = "MFSD243"):
        self.header, self.rows, self.layout, self.extra = SIP_HEADER, rows, layout, {}


def run_sip_register(world: World, folio_no: str, pan: str, reg_no: str):
    from app.services.rta.sip_register import import_sips

    row = ["P1", folio_no, "ASHA MEHTA", pan, reg_no, "SIP", "20-Dec-2023", "05-Jan-2024", "05-Dec-2099", "Monthly", "5",
           "5000.00", "Active", "50100012345678"]
    return import_sips(world.db, world.firm.id, "KFINTECH", SipTable([row]),
                       resolve_scheme=lambda key: world.scheme.id if key.product_code == "P1" else None)


def test_sip_register_row_with_an_erased_pan_is_skipped_when_no_record_was_kept(world: World):
    db = world.db
    pan, folio_no = world.head.pan, f"NEW{world.head.id}"
    data_erasure.erase_client(db, world.head, hold=False)
    result = run_sip_register(world, folio_no, pan, "R-ERASED-1")
    assert (result.created, result.errors) == (0, []), result
    assert result.counts.get("clients_created", 0) == 0 and result.counts["erased_skipped"] == 1
    assert [w["message"] for w in result.warnings] == ["investor erased at their request; row not imported"]
    db.expire_all()
    assert clients_named_asha(db, world.firm.id, pan) == 0
    assert db.scalar(select(func.count()).select_from(Sip).where(Sip.rta_ref == "KFINTECH:R-ERASED-1")) == 0
    assert db.scalar(select(func.count()).select_from(Folio).where(Folio.folio_no == folio_no)) == 0


def test_sip_register_row_with_an_erased_pan_is_filed_under_the_anonymised_record(world: World):
    db = world.db
    head_id, pan, folio_no = world.head.id, world.head.pan, f"NEW{world.head.id}"
    data_erasure.erase_client(db, world.head, hold=True)
    result = run_sip_register(world, folio_no, pan, "R-ERASED-2")
    assert (result.created, result.errors) == (1, []), result
    assert result.counts.get("clients_created", 0) == 0
    db.expire_all()
    sip = db.scalars(select(Sip).where(Sip.rta_ref == "KFINTECH:R-ERASED-2")).one()
    assert sip.client_id == head_id and sip.bank_last4 is None
    assert db.get(Folio, sip.folio_id).client_id == head_id
    # the same registration again (now in the SIP book) still writes no bank digits
    run_sip_register(world, folio_no, pan, "R-ERASED-2")
    db.expire_all()
    assert db.get(Sip, sip.id).bank_last4 is None
    assert clients_named_asha(db, world.firm.id, pan) == 0
    assert_still_anonymised(db, head_id)


def test_erasure_without_a_hold_deletes_the_client_outright(world: World):
    db = world.db
    stranger_id = world.stranger.id
    family_id = world.other_family.id
    req = world.office().post("/api/data/requests", json={"kind": "erasure", "client_id": stranger_id}).json()
    r = world.office().post(f"/api/data/requests/{req['id']}/erase", json={"hold": False})
    assert r.status_code == 200, r.text
    assert r.json()["result"]["mode"] == "deleted" and r.json()["client_id"] is None
    db.expire_all()
    assert db.get(Client, stranger_id) is None
    assert db.get(Family, family_id) is None  # it had no one else
    assert db.scalar(select(func.count()).select_from(Transaction).where(Transaction.client_id == stranger_id)) == 0
    # the firm's commission record stays, no longer tied to anyone
    assert db.scalar(select(func.count()).select_from(Brokerage).where(Brokerage.firm_id == world.firm.id, Brokerage.client_id.is_(None))) == 1


def test_ledger_hold_follows_the_setting(world: World, monkeypatch):
    assert data_erasure.ledger_hold(world.db, world.head) is True
    monkeypatch.setattr(lifecycle_settings(), "ledger_hold_years", 0)
    assert data_erasure.ledger_hold(world.db, world.head) is False


# ---------------------------------------------------------------- firm closure

def test_closing_a_firm_then_hard_delete_leaves_nothing(world: World):
    db = world.db
    firm_id, partner_email = world.firm.id, world.partner.email
    office = world.office()
    assert office.post("/api/data/closure", json={"firm_name": "Some other name"}).status_code == 400
    assert sign_in(world.staff.email, world.password).post("/api/data/closure", json={"firm_name": world.firm.name}).status_code == 403
    r = office.post("/api/data/closure", json={"firm_name": world.firm.name.upper()})
    assert r.status_code == 200, r.text
    state = r.json()
    assert state["closing"] is True and state["days_left"] in (29, 30)
    assert any("is closing" in m.subject for m in outbox(db, world.partner.email))

    # not yet: the grace period is still running
    assert data_erasure.hard_delete_firm(db, firm_id)["skipped"] == "not due"
    export_id = office.post("/api/data/exports", json={"scope": "firm", "include_raw": True}).json()["id"]
    run_job(db, "data.export", {"export_id": export_id}, firm_id)  # still free to take the data out
    folder = world.disk.root / str(firm_id)
    assert any(p.is_file() for p in folder.rglob("*"))
    (folder / "orphan").write_bytes(b"left by a rolled-back save")  # bytes no row points at go too

    db.execute(update(Firm).where(Firm.id == firm_id).values(delete_after=datetime.now(UTC) - timedelta(minutes=1)))
    db.flush()
    result = run_job(db, "data.firm_closures", {})
    assert firm_id in result["deleted"]

    db.expire_all()
    assert db.get(Firm, firm_id) is None
    leftovers = {t: n for t, n in data_erasure.firm_row_counts(db, firm_id).items() if n}
    assert leftovers == {}
    assert not folder.exists() or not any(folder.rglob("*"))
    assert office.get("/api/auth/me").status_code == 401  # every session went with the firm
    kept = list(db.scalars(select(AuditEvent).where(AuditEvent.firm_id == firm_id, AuditEvent.action == "firm.deleted")))
    assert len(kept) == 1 and kept[0].after["rows"]["clients"] == 3
    goodbye = [m for m in outbox(db, partner_email) if "has been deleted" in m.subject]
    assert len(goodbye) == 1 and goodbye[0].firm_id is None  # sent by the platform: the firm is gone


def test_closure_can_be_cancelled_in_the_grace_period(world: World):
    office = world.office()
    office.post("/api/data/closure", json={"firm_name": world.firm.name})
    r = office.delete("/api/data/closure")
    assert r.status_code == 200 and r.json()["closing"] is False
    world.db.expire_all()
    assert world.db.get(Firm, world.firm.id).delete_after is None


def test_a_closing_firm_is_read_only(monkeypatch):
    async def ok(request):
        return PlainTextResponse("ok")

    inner = Starlette(routes=[Route("/api/{rest:path}", ok, methods=["GET", "POST", "PATCH", "DELETE"])])
    inner.add_middleware(data_erasure.FirmClosingMiddleware, cookie_name=COOKIE)
    from app.security import make_token

    closing = {"delete_after": datetime.now(UTC) + timedelta(days=10)}
    monkeypatch.setattr(data_erasure, "closing_lock_for_user", lambda uid: closing if uid == 7 else None)
    c = TestClient(inner)
    c.cookies.set(COOKIE, make_token(7, "jti-test", 0))
    blocked = c.post("/api/clients", json={})
    assert blocked.status_code == 423 and blocked.json()["code"] == "firm_closing"
    assert c.get("/api/clients").status_code == 200
    assert c.delete("/api/data/closure").status_code == 200  # changing its mind
    assert c.post("/api/data/exports").status_code == 200
    assert c.post("/api/auth/logout").status_code == 200
    other = TestClient(inner)
    other.cookies.set(COOKIE, make_token(8, "jti-test-2", 0))
    assert other.post("/api/clients").status_code == 200


# ---------------------------------------------------------------- retention

def test_retention_purges_old_raw_files_and_expired_exports(world: World):
    db = world.db
    old = world.rta_file
    db.execute(update(StoredFile).where(StoredFile.id == old.id).values(
        created_at=datetime.now(UTC) - timedelta(days=lifecycle_settings().raw_file_days + 1)))
    fresh = save_file(db, firm_id=world.firm.id, kind="rta_raw", data=RTA_CSV + b"9,9\n", original_name="new.csv").file
    office = world.office()
    export_id = office.post("/api/data/exports", json={"scope": "firm"}).json()["id"]
    run_job(db, "data.export", {"export_id": export_id}, world.firm.id)
    db.execute(update(DataExport).where(DataExport.id == export_id).values(expires_at=datetime.now(UTC) - timedelta(minutes=5)))
    db.flush()

    out = run_job(db, "data.retention", {})
    assert out["raw_files"] >= 1 and out["exports"] >= 1
    db.expire_all()
    assert db.get(StoredFile, old.id).purged_at is not None and not world.disk.exists(old.storage_key)
    assert db.get(StoredFile, fresh.id).purged_at is None and world.disk.exists(fresh.storage_key)
    export = db.get(DataExport, export_id)
    assert export.status == "expired" and db.get(StoredFile, export.stored_file_id).purged_at is not None


def test_timeline_is_documented(world: World):
    t = world.office().get("/api/data/overview").json()["timeline"]
    assert t["request_due_days"] == 90 and t["export_link_hours"] == 24 and t["closure_grace_days"] == 30
    assert t["raw_file_days"] == 90 and t["backup_retention_days"] >= 1
    assert data_requests.KIND_LABELS.keys() == {"access", "correction", "erasure", "grievance"}


# ---------------------------------------------------------------- billing on closure

class FakeRazorpay:
    """Records cancellations; `refuse` makes every cancel fail while the subscription stays active."""

    def __init__(self, refuse: bool = False):
        self.refuse = refuse
        self.cancelled: list[tuple[str, bool]] = []

    def cancel_subscription(self, subscription_id, *, at_cycle_end=True):
        if self.refuse:
            raise RazorpayError("Razorpay is down", 502)
        self.cancelled.append((subscription_id, at_cycle_end))
        return {"id": subscription_id, "status": "active" if at_cycle_end else "cancelled"}

    def fetch_subscription(self, subscription_id):
        return {"id": subscription_id, "status": "active"}


def on_trial(db: Session, firm: Firm) -> Subscription:
    """The trial subscription a new firm gets (tests run with BILLING_AUTO_TRIAL=false, so start it here)."""
    sub = db.scalars(select(Subscription).where(Subscription.firm_id == firm.id)).first()
    if sub is None:
        from app.services.billing.limits import trial_plan_id, trial_values

        sub = Subscription(firm_id=firm.id, **trial_values(trial_plan_id(db)))
        db.add(sub)
        db.flush()
    return sub


def paying(db: Session, firm: Firm) -> Subscription:
    sub = on_trial(db, firm)
    rp_id = f"sub_{secrets.token_hex(6)}"
    sub.status, sub.razorpay_subscription_id = "active", rp_id
    sub.current_end = datetime.now(UTC) + timedelta(days=20)
    db.flush()
    return sub


def test_closing_cancels_the_subscription_and_the_hard_delete_stops_it_at_once(world: World):
    db = world.db
    sub = paying(db, world.firm)
    rp_id = sub.razorpay_subscription_id
    rp = FakeRazorpay()
    data_erasure.request_closure(db, world.firm, world.partner, rp=rp)
    assert rp.cancelled == [(rp_id, True)] and sub.cancel_at_period_end is True
    assert any("subscription was cancelled" in m.text for m in outbox(db, world.partner.email) if "is closing" in m.subject)
    # a firm with nothing paid closes just the same
    other = Firm(name="No plan office")
    db.add(other)
    db.flush()
    assert data_erasure.stop_billing(db, other, rp=FakeRazorpay()) == "none"

    result = data_erasure.hard_delete_firm(db, world.firm.id, force=True, rp=rp)
    assert rp.cancelled[-1] == (rp_id, False) and result["razorpay_cancelled"] == 1


def test_hard_delete_waits_while_razorpay_cannot_stop_the_subscription(world: World):
    db = world.db
    paying(db, world.firm)
    folder = world.disk.root / str(world.firm.id)
    with pytest.raises(data_erasure.DeleteBlocked):
        data_erasure.hard_delete_firm(db, world.firm.id, force=True, rp=FakeRazorpay(refuse=True))
    db.expire_all()
    assert db.get(Firm, world.firm.id) is not None and any(folder.rglob("*"))  # nothing was touched


def test_hard_delete_keeps_the_platforms_invoices_and_drops_webhook_bodies(world: World):
    db = world.db
    firm_id = world.firm.id
    on_trial(db, world.firm)
    invoice_pdf = PDF + b"% GST invoice\n"
    invoice_id = save_file(db, firm_id=firm_id, kind="invoice", data=invoice_pdf, original_name="INV-0001.pdf").file.id
    pay_id = f"pay_{secrets.token_hex(6)}"
    db.add(Payment(firm_id=firm_id, razorpay_payment_id=pay_id, amount_paise=35400, status="captured",
                   paid_at=datetime.now(UTC), raw={"email": "owner@example.test"}))
    event_id = f"evt_{secrets.token_hex(6)}"
    db.add(WebhookEvent(event_id=event_id, event="payment.captured", firm_id=firm_id,
                        raw_body='{"contact": "+919800000001", "email": "owner@example.test"}'))
    db.flush()

    result = data_erasure.hard_delete_firm(db, firm_id, force=True)
    assert result["billing_kept"]["payment"] == 1 and result["billing_kept"]["invoice"] == 1
    db.expire_all()
    assert data_erasure.firm_row_counts(db, firm_id) == {}
    assert db.scalar(select(func.count()).select_from(WebhookEvent).where(WebhookEvent.event_id == event_id)) == 0
    kept = {r.kind: r for r in db.scalars(select(RetainedBillingRecord).where(RetainedBillingRecord.former_firm_id == firm_id))}
    assert {"payment", "invoice", "subscription"} <= kept.keys()
    assert kept["payment"].record["razorpay_payment_id"] == pay_id and "raw" not in kept["payment"].record
    assert kept["invoice"].record["id"] == invoice_id and kept["invoice"].storage_key.startswith("0/")
    assert world.disk.get(kept["invoice"].storage_key) == invoice_pdf  # the bytes outlive the firm's folder
    folder = world.disk.root / str(firm_id)
    assert not folder.exists() or not any(folder.rglob("*"))
    years = lifecycle_settings().billing_retention_years
    assert kept["invoice"].retain_until - datetime.now(UTC) > timedelta(days=365 * years - 2)

    # and they leave once their retention is over
    db.execute(update(RetainedBillingRecord).where(RetainedBillingRecord.former_firm_id == firm_id)
               .values(retain_until=datetime.now(UTC) - timedelta(days=1)))
    db.flush()
    key = kept["invoice"].storage_key
    assert run_job(db, "data.retention", {})["billing_records"] >= 3
    assert not world.disk.exists(key)


# ---------------------------------------------------------------- exports that never finish

def test_an_export_whose_job_ended_does_not_block_a_new_one(world: World):
    db = world.db
    office = world.office()
    first = office.post("/api/data/exports", json={"scope": "firm"}).json()["id"]
    job_id = db.get(DataExport, first).job_id
    db.execute(update(Job).where(Job.id == job_id).values(status="dead"))  # the worker died on the last try
    db.flush()
    second = office.post("/api/data/exports", json={"scope": "firm"})
    assert second.status_code == 202 and second.json()["id"] != first and second.json()["created"] is True
    db.expire_all()
    assert db.get(DataExport, first).status == "failed"


def test_a_cancelled_export_is_marked_failed(world: World, monkeypatch):
    from contextlib import nullcontext

    from app.jobs.registry import Stopped

    db = world.db
    export_id = world.office().post("/api/data/exports", json={"scope": "firm"}).json()["id"]
    # the handler marks it on a session of its own; here that is the test's session
    monkeypatch.setattr(data_lifecycle, "SessionLocal", lambda: nullcontext(db))
    ctx = JobContext(job_id=0, kind="data.export", firm_id=world.firm.id, payload={"export_id": export_id}, attempt=1, db=db)
    ctx.stop.set()  # cancelled: on the first try, not the last
    with pytest.raises(Stopped):
        data_lifecycle.export(ctx)
    db.expire_all()
    assert db.get(DataExport, export_id).status == "failed"


def test_a_failed_build_leaves_no_temporary_file(world: World, tmp_path, monkeypatch):
    from app.jobs.registry import Stopped
    from app.services import data_export

    monkeypatch.setattr(data_export.tempfile, "tempdir", str(tmp_path))
    calls = {"n": 0}

    def check():
        calls["n"] += 1
        if calls["n"] == 3:
            raise Stopped("cancelled")

    with pytest.raises(Stopped):
        data_export.build_zip(world.db, world.firm, "firm", None, True, check)
    assert not list(tmp_path.glob("data-export-*"))


def test_the_zip_is_stored_without_reading_it_into_memory(tmp_path):
    from app.services import data_export

    path = tmp_path / "big.zip"
    path.write_bytes(b"PK" + b"x" * (3 * data_export.CHUNK + 5))
    disk = LocalDisk(tmp_path / "store")
    key = storage.make_key(1, "export")
    data_export.put_file(disk, key, str(path), "application/zip")
    assert disk.get(key) == path.read_bytes()
    assert data_export.sha256_file(str(path)) == __import__("hashlib").sha256(path.read_bytes()).hexdigest()

    class FakeS3Client:
        def __init__(self):
            self.uploaded = None

        def upload_file(self, filename, bucket, key, ExtraArgs=None):
            self.uploaded = (filename, bucket, key, ExtraArgs)

    s3 = storage.S3Storage("bucket", prefix="p/", client=FakeS3Client(), sse="AES256")
    data_export.put_file(s3, key, str(path), "application/zip")
    assert s3.client.uploaded == (str(path), "bucket", f"p/{key}", {"ContentType": "application/zip", "ServerSideEncryption": "AES256"})
