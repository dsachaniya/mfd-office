"""RTA level 3 (package P18): mailback credentials, schedules, requests behind an adapter.

Every test runs inside one database transaction that is rolled back at the end (files go to a
temporary folder), so nothing made here is committed: firms, users, credentials, schedules,
requests, uploads and transactions all disappear. Jobs are run by calling their handlers with the
test's session. The only rows left behind are the audit log's automatic events for refused requests
(written on their own connection; the audit log cannot be deleted from).
"""

from __future__ import annotations

import json
import logging
import random
import sys
import uuid
from datetime import UTC, date, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.db import SessionLocal, engine, get_db
from app.integrations import mailback as mb_adapters
from app.integrations.mailback import (
    CamsLive,
    KfintechLive,
    LiveAdapterNotEnabled,
    MockMailback,
    Period,
    get_adapter,
    mailback_settings,
)
from app.integrations.storage import LocalDisk, use_storage
from app.jobs import registry
from app.jobs.registry import JobContext
from app.main import app
from app.model_parts.audit import AuditEvent
from app.model_parts.files import StoredFile
from app.model_parts.jobs import Job
from app.model_parts.rta_credentials import MailbackRequest, MailbackSchedule, RtaCredential
from app.model_parts.rta_intake import RtaPassword, RtaUploadFile
from app.model_parts.sessions import UserMfa, UserSession
from app.models import Arn, Firm, RtaUpload, User
from app.security import hash_password
from app.services import mailback_schedule as mb

PASSWORD = "p18-correct-horse-42"
SECRETS = {
    "registered_email": "p18.secret.mailbox@example.test",
    "mailback_password": "CamsMailbackPw-9x7Q",
    "zip_password": "ZipSelfExtract-4kT2",
}
KFIN_SECRETS = {
    "registered_email": "p18.kfin.mailbox@example.test",
    "dss_user_id": "DSSUSER-P18-771",
    "dss_password": "DssPassword-3mZ8",
    "zip_password": "KfinZip-8pL1",
}


@pytest.fixture
def sandbox(tmp_path, monkeypatch):
    connection = engine.connect()
    outer = connection.begin()
    session = Session(bind=connection, join_transaction_mode="create_savepoint", expire_on_commit=False)

    def override():
        yield session

    app.dependency_overrides[get_db] = override
    use_storage(LocalDisk(tmp_path / "files"))
    monkeypatch.setattr(mailback_settings, "mode", "mock")
    monkeypatch.setattr(mailback_settings, "live_permission", "")
    yield session
    use_storage(None)
    app.dependency_overrides.pop(get_db, None)
    session.close()
    outer.rollback()
    connection.close()


# ---------------------------------------------------------------- helpers

def demo_firm(db: Session) -> int:
    partner = db.scalars(select(User).where(User.email == settings.seed_partner_email)).one()
    return partner.firm_id


def new_firm(db: Session) -> Firm:
    tag = uuid.uuid4().hex[:8]
    firm = Firm(name=f"P18 Test {tag}", slug=f"p18-{tag}", is_active=True)
    db.add(firm)
    db.flush()
    db.add(Arn(firm_id=firm.id, code=f"ARN-{random.randint(800000, 899999)}", holder_name="P18", is_primary=True))
    db.commit()
    return firm


def new_user(db: Session, firm: Firm, role: str = "partner", two_step: bool = True) -> User:
    user = User(firm_id=firm.id, email=f"p18-{uuid.uuid4().hex[:10]}@demo.test", name="P18 Tester", role=role,
                password_hash=hash_password(PASSWORD), is_active=True)
    user.two_step = two_step  # turned on once signed in (sign_in), so the sign-in needs no code
    db.add(user)
    db.commit()
    return user


def sign_in(user: User) -> TestClient:
    c = TestClient(app, client=(f"203.0.113.{random.randint(1, 254)}", 50000))
    r = c.post("/api/auth/login", json={"email": user.email, "password": PASSWORD})
    assert r.status_code == 200 and "mfa" not in r.json(), r.text
    if getattr(user, "two_step", False):
        from app.db import get_db as _get_db

        db = next(app.dependency_overrides[_get_db]())
        db.add(UserMfa(user_id=user.id, secret="JBSWY3DPEHPK3PXP", enabled_at=datetime.now(UTC)))
        db.commit()
    return c


def confirm_two_step(db: Session, user: User, when: datetime | None) -> None:
    for row in db.scalars(select(UserSession).where(UserSession.user_id == user.id)):
        row.mfa_at = when
    db.commit()


def run_job(db: Session, job: Job) -> dict:
    h = registry.get(job.kind)
    return h.fn(JobContext(job_id=job.id, kind=job.kind, firm_id=job.firm_id, payload=job.payload, attempt=1, db=db))


def jobs_of(db: Session, kind: str, firm_id: int) -> list[Job]:
    return list(db.scalars(select(Job).where(Job.kind == kind, Job.firm_id == firm_id).order_by(Job.id)))


def save_cams(db: Session, firm_id: int, user_id: int | None = None, **values) -> RtaCredential:
    row = mb.save_credentials(db, firm_id, user_id, "CAMS", {**SECRETS, **values}, consent=True)
    db.commit()
    return row


# ---------------------------------------------------------------- the whole mock path

def test_a_daily_schedule_in_mock_mode_makes_a_simulated_request_file_and_imported_upload(partner, sandbox):
    db = sandbox
    firm_id = demo_firm(db)
    save_cams(db, firm_id)

    made = partner.post("/api/mailback/schedules", json={"rta": "CAMS", "reports": ["WBR2"], "frequency": "daily",
                                                          "time_of_day": "21:30", "window_days": 3})
    assert made.status_code == 201, made.text
    s = made.json()
    assert s["description"].startswith("Every weekday at 21:30 IST") and s["next_run_at"]

    # the schedule is due: the tick enqueues one request job for this firm
    schedule = db.get(MailbackSchedule, s["id"])
    schedule.next_run_at = datetime.now(UTC) - timedelta(minutes=1)
    db.commit()
    tick = registry.get(mb.TICK_KIND).fn(JobContext(job_id=0, kind=mb.TICK_KIND, firm_id=None, payload={}, attempt=1, db=db))
    assert tick["enqueued"] >= 1
    assert db.get(MailbackSchedule, s["id"]).next_run_at > datetime.now(UTC)
    [request_job] = jobs_of(db, mb.REQUEST_KIND, firm_id)

    out = run_job(db, request_job)
    [req_brief] = out["requests"]
    req = db.get(MailbackRequest, req_brief["id"])
    assert req.status == "requested" and req.simulated and req.mode == "mock"
    assert req.reference.startswith("SIM-CAMS-WBR2-")
    assert req.expected_by > req.requested_at
    assert req.details["options"] == {"exclude_ticob": True}
    assert (req.period_to - req.period_from).days >= 2 and req.period_to.weekday() < 5

    # the zip password is now in the firm's RTA password list
    pw = db.get(RtaPassword, req.password_id)
    assert pw.firm_id == firm_id and pw.secret == SECRETS["zip_password"] and "mailback" in pw.label

    # the same run again asks nothing new
    assert [r.id for r in mb.run_schedule(db, firm_id, s["id"], request_job.payload["slot"])] == [req.id]

    [deliver_job] = jobs_of(db, mb.DELIVER_KIND, firm_id)
    assert deliver_job.run_after > req.requested_at  # the simulated registrar answers a little later
    done = run_job(db, deliver_job)
    assert done["simulated"] is True and done["status"] == "arrived"

    req = db.get(MailbackRequest, req.id)
    assert req.status == "arrived" and req.upload_id and req.arrived_at
    upload = db.get(RtaUpload, req.upload_id)
    link = db.get(RtaUploadFile, upload.id)
    stored = db.get(StoredFile, req.stored_file_id)
    assert "SIMULATED" in stored.original_name and stored.source == "mailback" and stored.kind == "rta_raw"
    assert upload.source == "mailback" and "SIMULATED" in upload.filename
    assert upload.status == "processed", upload.log
    assert upload.imported > 0 and link.feed_kind == "cams_wbr2"
    assert upload.log[0]["message"].startswith("SIMULATED")
    assert link.result["simulated"] is True and link.result["mailback_request_id"] == req.id
    assert link.result["passwords_used"] == [pw.label]  # opened with the request's zip password

    # delivering again changes nothing
    assert run_job(db, deliver_job)["upload_id"] == upload.id

    log = partner.get("/api/mailback/requests").json()
    row = next(r for r in log if r["id"] == req.id)
    assert row["simulated"] and row["status"] == "arrived" and row["reference"] == req.reference
    assert row["upload"]["status"] == "processed" and row["expected_by"]


def test_other_reports_arrive_as_empty_simulated_layouts(partner, sandbox):
    """The mock never invents investor master, SIP or brokerage rows: those come as the layout alone."""
    db = sandbox
    firm_id = demo_firm(db)
    mb.save_credentials(db, firm_id, None, "KFINTECH", dict(KFIN_SECRETS), consent=True)
    db.commit()
    s = partner.post("/api/mailback/schedules", json={"rta": "KFINTECH", "reports": ["MFSD201", "MFSD211"],
                                                      "frequency": "weekly", "weekday": 4, "time_of_day": "07:05"}).json()
    assert s["description"].startswith("Every Friday at 07:05 IST")
    reqs = partner.post(f"/api/mailback/schedules/{s['id']}/run").json()
    assert {r["report"] for r in reqs} == {"MFSD201", "MFSD211"} and all(r["status"] == "requested" for r in reqs)
    for job in jobs_of(db, mb.DELIVER_KIND, firm_id):
        run_job(db, job)
    by_report = {r.report: r for r in db.scalars(select(MailbackRequest).where(MailbackRequest.firm_id == firm_id))}
    txn = db.get(RtaUpload, by_report["MFSD201"].upload_id)
    master = db.get(RtaUpload, by_report["MFSD211"].upload_id)
    assert txn.status == "processed" and txn.imported > 0
    assert master.total_rows == 0 and master.imported == 0 and master.new_clients == 0
    assert by_report["MFSD211"].status == "arrived"


# ---------------------------------------------------------------- live mode

def test_live_mode_raises_live_adapter_not_enabled_and_the_status_says_so(partner, sandbox, monkeypatch):
    db = sandbox
    firm_id = demo_firm(db)
    save_cams(db, firm_id)
    monkeypatch.setattr(mailback_settings, "mode", "live")

    period = Period(date(2026, 11, 24), date(2026, 11, 26))
    for rta, cls in (("CAMS", CamsLive), ("KFINTECH", KfintechLive)):
        adapter = get_adapter(rta)
        assert isinstance(adapter, cls)
        with pytest.raises(LiveAdapterNotEnabled):
            adapter.request("WBR2", period, "zip", "a@b.test")
    # recorded permission does not make a stub work
    monkeypatch.setattr(mailback_settings, "live_permission", "CAMS letter 1, 2027-01-10")
    with pytest.raises(LiveAdapterNotEnabled):
        get_adapter("CAMS").request("WBR2", period, "zip", "a@b.test")
    for cls in (CamsLive, KfintechLive):
        doc = sys.modules[cls.__module__].__doc__.lower()
        assert "no official api" in doc and "captcha" in doc and "written permission" in doc

    s = partner.post("/api/mailback/schedules", json={"rta": "CAMS", "reports": ["WBR2", "WBR9"]}).json()
    reqs = partner.post(f"/api/mailback/schedules/{s['id']}/run").json()
    assert [r["status"] for r in reqs] == ["not_enabled", "not_enabled"]
    assert all("not enabled" in r["message"] and not r["simulated"] and r["mode"] == "live" for r in reqs)
    assert jobs_of(db, mb.DELIVER_KIND, firm_id) == []

    status = partner.get("/api/mailback/status").json()
    assert status["mode"] == "live" and status["live_enabled"] is False and status["simulated"] is False
    assert "not enabled" in status["live_message"]["CAMS"] and "not enabled" in status["live_message"]["KFINTECH"]


def test_mock_mode_is_refused_in_production(sandbox, monkeypatch):
    monkeypatch.setattr(mb_adapters, "_env", lambda: "prod")
    assert mb_adapters.effective_mode() == "off"
    with pytest.raises(LiveAdapterNotEnabled):
        get_adapter("CAMS").request("WBR2", Period(date(2026, 11, 24), date(2026, 11, 26)), "zip", "a@b.test")


# ---------------------------------------------------------------- credentials: two-step, write-only

def test_saving_credentials_needs_a_partner_with_recent_two_step(sandbox):
    db = sandbox
    firm = new_firm(db)
    partner, staff, no_mfa = new_user(db, firm), new_user(db, firm, role="staff"), new_user(db, firm, two_step=False)
    body = {"consent": True, "credentials": SECRETS}

    p = sign_in(partner)
    confirm_two_step(db, partner, None)
    r = p.put("/api/mailback/credentials/CAMS", json=body)
    assert r.status_code == 403 and r.headers["X-MFA-Required"] == "recent"
    confirm_two_step(db, partner, datetime.now(UTC) - timedelta(hours=1))
    r = p.put("/api/mailback/credentials/CAMS", json=body)
    assert r.status_code == 403 and r.headers["X-MFA-Required"] == "recent"
    assert p.delete("/api/mailback/credentials/CAMS").status_code == 403

    r = sign_in(no_mfa).put("/api/mailback/credentials/CAMS", json=body)
    assert r.status_code == 403 and r.headers["X-MFA-Required"] == "enrol"

    s = sign_in(staff)
    confirm_two_step(db, staff, datetime.now(UTC))
    assert s.put("/api/mailback/credentials/CAMS", json=body).status_code == 403
    assert db.scalars(select(RtaCredential).where(RtaCredential.firm_id == firm.id)).first() is None

    confirm_two_step(db, partner, datetime.now(UTC))
    assert p.put("/api/mailback/credentials/CAMS", json={**body, "consent": False}).status_code == 400
    ok = p.put("/api/mailback/credentials/CAMS", json=body)
    assert ok.status_code == 200, ok.text
    assert ok.json()["ready"] and ok.json()["consent_at"] and ok.json()["consent_by"] == "P18 Tester"
    row = db.scalars(select(RtaCredential).where(RtaCredential.firm_id == firm.id)).one()
    assert row.consent_at is not None and row.consent_by == partner.id and row.consent_version == mb.CONSENT_VERSION
    assert p.delete("/api/mailback/credentials/CAMS").status_code == 200


def test_credentials_never_appear_in_responses_logs_or_audit(sandbox, caplog):
    db = sandbox
    caplog.set_level(logging.DEBUG)
    started = datetime.now(UTC) - timedelta(seconds=5)
    firm = new_firm(db)
    partner = new_user(db, firm)
    p = sign_in(partner)
    confirm_two_step(db, partner, datetime.now(UTC))
    answers = []

    answers.append(p.put("/api/mailback/credentials/CAMS", json={"consent": False, "credentials": SECRETS}))  # refused
    answers.append(p.put("/api/mailback/credentials/CAMS", json={"consent": True, "credentials": SECRETS}))
    # a partial update keeps what is saved
    answers.append(p.put("/api/mailback/credentials/CAMS", json={"consent": True, "credentials": {"mailback_password": "Another-Pw-55"}}))
    answers.append(p.put("/api/mailback/credentials/KFINTECH", json={"consent": True, "credentials": KFIN_SECRETS}))
    answers.append(p.get("/api/mailback/status"))
    s = p.post("/api/mailback/schedules", json={"rta": "CAMS", "reports": ["WBR2"]})
    answers.append(p.post(f"/api/mailback/schedules/{s.json()['id']}/run"))
    for job in jobs_of(db, mb.DELIVER_KIND, firm.id):
        run_job(db, job)
    answers.append(p.get("/api/mailback/requests"))
    answers.append(p.delete("/api/mailback/credentials/KFINTECH"))
    assert [a.status_code for a in answers] == [400, 200, 200, 200, 200, 200, 200, 200]

    row = db.scalars(select(RtaCredential).where(RtaCredential.firm_id == firm.id)).one()
    assert row.mailback_password == "Another-Pw-55" and row.zip_password == SECRETS["zip_password"]
    view = answers[4].json()["credentials"][0]
    assert view["registered_email"] == "p•••@example.test" and view["fields"]["zip_password"] is True

    secrets = [*SECRETS.values(), *KFIN_SECRETS.values(), "Another-Pw-55"]
    for a in answers:
        for secret in secrets:
            assert secret not in a.text, (a.request.url, secret)
    for record in caplog.records:
        line = record.getMessage() + repr(record.args)
        assert not any(secret in line for secret in secrets), line

    # explicit events (this transaction) and automatic ones (written on their own connection)
    explicit = list(db.scalars(select(AuditEvent).where(AuditEvent.firm_id == firm.id)))
    with SessionLocal() as other:
        # (the user exists only in this test's transaction, so those name neither the user nor the firm)
        automatic = list(other.scalars(select(AuditEvent).where(AuditEvent.path.like("/api/mailback/%"),
                                                               AuditEvent.at >= started)))
    events = explicit + automatic
    actions = {e.action for e in events}
    assert {"mailback.credentials.save", "mailback.credentials.delete"} <= actions
    saved = next(e for e in explicit if e.action == "mailback.credentials.save" and e.before is None)
    assert saved.after["saved_fields"] == ["mailback_password", "registered_email", "zip_password"]
    refused = [e for e in automatic if e.status_code == 400]
    assert refused and refused[0].body["credentials"] == "[removed]"
    for e in events:
        dumped = json.dumps([e.body, e.before, e.after, e.params, e.note], default=str)
        assert not any(secret in dumped for secret in secrets), (e.action, dumped)


# ---------------------------------------------------------------- arrivals and overdue requests

def make_request(db: Session, firm_id: int, report: str, hours_ago: float, period: Period | None = None) -> MailbackRequest:
    now = datetime.now(UTC)
    period = period or Period(date(2026, 11, 24), date(2026, 11, 26))
    req = MailbackRequest(firm_id=firm_id, rta=mb.REPORTS[report].rta, report=report, period_from=period.start,
                          period_to=period.end, mode="mock", simulated=False, status="requested",
                          reference=f"T-{uuid.uuid4().hex[:6]}", dedupe_key=f"test:{uuid.uuid4().hex}",
                          requested_at=now - timedelta(hours=hours_ago),
                          expected_by=now - timedelta(hours=hours_ago) + timedelta(hours=2))
    db.add(req)
    db.commit()
    return req


def inbound_upload(db: Session, firm_id: int, filename: str, feed_kind: str | None, at: datetime) -> RtaUpload:
    upload = RtaUpload(firm_id=firm_id, rta="CAMS", file_type="transactions", filename=filename, source="inbound",
                       status="processed", uploaded_at=at, log=[])
    db.add(upload)
    db.flush()
    db.add(RtaUploadFile(upload_id=upload.id, firm_id=firm_id, feed_kind=feed_kind,
                         result={"tables": [{"kind": feed_kind}]} if feed_kind else None))
    db.commit()
    return upload


def test_a_missing_arrival_after_36_hours_marks_the_request_overdue(sandbox):
    db = sandbox
    firm = new_firm(db)
    late = make_request(db, firm.id, "WBR2", hours_ago=37)
    recent = make_request(db, firm.id, "WBR9", hours_ago=10)
    got = mb.check_requests(db, firm.id)
    assert got == {"matched": 0, "overdue": 1}
    assert db.get(MailbackRequest, late.id).status == "overdue" and db.get(MailbackRequest, late.id).overdue_at
    assert "36 hours" in db.get(MailbackRequest, late.id).message
    assert db.get(MailbackRequest, recent.id).status == "requested"

    # still overdue on the next check, then a matching file arrives late
    assert mb.check_requests(db, firm.id) == {"matched": 0, "overdue": 0}
    upload = inbound_upload(db, firm.id, "CAMS_WBR2_24112026_26112026.zip", "cams_wbr2", datetime.now(UTC))
    assert mb.check_requests(db, firm.id)["matched"] == 1
    req = db.get(MailbackRequest, late.id)
    assert req.status == "arrived" and req.upload_id == upload.id and mb.request_view(req)["arrived_late"] is True


def test_arrivals_match_by_report_code_and_period(sandbox):
    db = sandbox
    firm, other = new_firm(db), new_firm(db)
    wbr2 = make_request(db, firm.id, "WBR2", hours_ago=3)
    wbr9 = make_request(db, firm.id, "WBR9", hours_ago=3)
    kfin = make_request(db, firm.id, "MFSD201", hours_ago=3)
    now = datetime.now(UTC)
    # another firm's file, a file from before the request, and a file for another period never match
    inbound_upload(db, other.id, "WBR2.zip", "cams_wbr2", now)
    inbound_upload(db, firm.id, "WBR2_old.zip", "cams_wbr2", now - timedelta(hours=5))
    inbound_upload(db, firm.id, "WBR2_01102026_03102026.zip", "cams_wbr2", now)
    assert mb.match_arrivals(db, firm.id) == 0
    # the feed the reader found counts; so does the code in the name when the reader found nothing
    by_feed = inbound_upload(db, firm.id, "mailback.zip", "cams_wbr2", now)
    by_name = inbound_upload(db, firm.id, "MFSD307_report.zip", None, now)
    assert mb.match_arrivals(db, firm.id) == 2
    assert db.get(MailbackRequest, wbr2.id).upload_id == by_feed.id
    assert db.get(MailbackRequest, kfin.id).upload_id == by_name.id
    assert db.get(MailbackRequest, wbr9.id).status == "requested"


# ---------------------------------------------------------------- the rest

def test_rolling_window_of_business_days_in_ist():
    assert mb.rolling_period(3, date(2026, 11, 30)) == Period(date(2026, 11, 26), date(2026, 11, 30))  # Mon
    assert mb.rolling_period(3, date(2026, 11, 29)) == Period(date(2026, 11, 25), date(2026, 11, 27))  # Sun
    assert mb.rolling_period(1, date(2026, 11, 27)) == Period(date(2026, 11, 27), date(2026, 11, 27))
    # 20:00 UTC on Sunday is already Monday in India
    assert mb.ist_today(datetime(2026, 11, 29, 20, 0, tzinfo=UTC)) == date(2026, 11, 30)
    s = MailbackSchedule(frequency="weekly", weekday=6, time_of_day="06:15", window_days=5, enabled=True)
    assert mb.schedule_cron(s) == "15 6 * * 0"
    s.frequency = "daily"
    assert mb.schedule_cron(s) == "15 6 * * 1-5"
    assert MockMailback("CAMS").request("WBR2", Period(date(2026, 11, 24), date(2026, 11, 26)), "z", "a@b.test").simulated


def test_schedules_are_checked_and_kept_to_the_firm(partner, sandbox):
    db = sandbox
    bad = [
        {"rta": "CAMS", "reports": ["MFSD201"]},
        {"rta": "CAMS", "reports": ["WBR2"], "frequency": "weekly"},
        {"rta": "CAMS", "reports": ["WBR2"], "time_of_day": "25:00"},
        {"rta": "CAMS", "reports": ["WBR2"], "window_days": 0},
        {"rta": "NSDL", "reports": ["WBR2"]},
    ]
    for body in bad:
        assert partner.post("/api/mailback/schedules", json=body).status_code == 400, body
    s = partner.post("/api/mailback/schedules", json={"rta": "CAMS", "reports": ["wbr2", "WBR77"]}).json()
    assert s["reports"] == ["WBR2", "WBR77"]
    off = partner.patch(f"/api/mailback/schedules/{s['id']}", json={"enabled": False}).json()
    assert off["enabled"] is False and off["next_run_at"] is None

    firm = new_firm(db)
    outsider = sign_in(new_user(db, firm))
    assert outsider.patch(f"/api/mailback/schedules/{s['id']}", json={"enabled": True}).status_code == 404
    assert outsider.post(f"/api/mailback/schedules/{s['id']}/run").status_code == 404
    assert outsider.delete(f"/api/mailback/schedules/{s['id']}").status_code == 404
    assert outsider.get("/api/mailback/schedules").json() == []
    assert partner.delete(f"/api/mailback/schedules/{s['id']}").status_code == 200

    # without credentials a run is logged as failed, saying what is missing
    s2 = outsider.post("/api/mailback/schedules", json={"rta": "KFINTECH", "reports": ["MFSD205"]}).json()
    [r] = outsider.post(f"/api/mailback/schedules/{s2['id']}/run").json()
    assert r["status"] == "failed" and "KFintech DSS user id" in r["message"]


def test_only_the_office_may_use_mailback(investor):
    assert investor.get("/api/mailback/status").status_code == 403
    assert investor.get("/api/mailback/requests").status_code == 403


# ---------------------------------------------------------------- review fixes: matching, failed files, retries, mock rows

def test_a_missed_file_does_not_shift_later_files_onto_older_requests(sandbox):
    """Newest first: r1 (overdue, its file never came) must not take r2's or r3's file."""
    db = sandbox
    firm = new_firm(db)
    r1 = make_request(db, firm.id, "WBR2", hours_ago=72)
    r2 = make_request(db, firm.id, "WBR2", hours_ago=48)
    assert mb.check_requests(db, firm.id)["overdue"] == 2
    day2 = inbound_upload(db, firm.id, "WBR2_mailback.zip", None, datetime.now(UTC) - timedelta(hours=47))
    r3 = make_request(db, firm.id, "WBR2", hours_ago=24)
    day3 = inbound_upload(db, firm.id, "WBR2_mailback.zip", None, datetime.now(UTC) - timedelta(hours=23))
    assert mb.check_requests(db, firm.id)["matched"] == 2
    assert db.get(MailbackRequest, r2.id).upload_id == day2.id and db.get(MailbackRequest, r2.id).status == "arrived"
    assert db.get(MailbackRequest, r3.id).upload_id == day3.id
    assert db.get(MailbackRequest, r1.id).status == "overdue" and db.get(MailbackRequest, r1.id).upload_id is None

    # a request older than MAILBACK_MATCH_DAYS takes no more files
    old = make_request(db, firm.id, "WBR9", hours_ago=24 * (mailback_settings.match_days + 1))
    inbound_upload(db, firm.id, "WBR9_master.zip", None, datetime.now(UTC))
    assert mb.match_arrivals(db, firm.id) == 0 and db.get(MailbackRequest, old.id).upload_id is None


def test_trade_dates_the_import_saved_pick_the_request_whose_period_holds_them(sandbox):
    db = sandbox
    firm_id = demo_firm(db)
    early = make_request(db, firm_id, "WBR2", hours_ago=30, period=Period(date(2026, 11, 2), date(2026, 11, 4)))
    late = make_request(db, firm_id, "WBR2", hours_ago=6, period=Period(date(2026, 11, 23), date(2026, 11, 25)))
    upload = inbound_upload(db, firm_id, "WBR2_mailback.zip", "cams_wbr2", datetime.now(UTC))
    from app.models import Transaction

    txn = db.scalars(select(Transaction).where(Transaction.firm_id == firm_id).limit(1)).one()
    saved_upload, saved_date = txn.upload_id, txn.date
    txn.upload_id, txn.date = upload.id, date(2026, 11, 3)
    db.commit()
    assert mb.file_dates(db, upload) == mb.FileDates(date(2026, 11, 3), date(2026, 11, 3), False)
    assert mb.match_arrivals(db, firm_id) == 1
    assert db.get(MailbackRequest, early.id).upload_id == upload.id  # its trade dates, not the newest request
    assert db.get(MailbackRequest, late.id).upload_id is None
    txn.upload_id, txn.date = saved_upload, saved_date
    db.commit()


def test_a_file_that_could_not_be_read_does_not_close_the_request(sandbox):
    db = sandbox
    firm = new_firm(db)
    req = make_request(db, firm.id, "WBR2", hours_ago=10)
    bad = inbound_upload(db, firm.id, "WBR2_x.zip", None, datetime.now(UTC))
    bad.status = "failed"
    db.commit()
    assert mb.check_requests(db, firm.id) == {"matched": 0, "overdue": 0}
    req = db.get(MailbackRequest, req.id)
    assert req.status == "requested" and req.upload_id is None
    assert "could not be read" in req.message and req.details["unreadable_uploads"] == [bad.id]
    # it still goes overdue, saying a file came but was not readable
    req.requested_at = datetime.now(UTC) - timedelta(hours=40)
    db.commit()
    assert mb.check_requests(db, firm.id)["overdue"] == 1
    assert "could not be read" in db.get(MailbackRequest, req.id).message
    # the reprocessed file, read this time, answers it
    good = inbound_upload(db, firm.id, "WBR2_x.zip", "cams_wbr2", datetime.now(UTC))
    assert mb.check_requests(db, firm.id)["matched"] == 1
    req = db.get(MailbackRequest, req.id)
    assert req.status == "arrived" and req.upload_id == good.id and not req.message


def test_a_simulated_delivery_for_a_firm_without_an_arn_leaves_the_request_open(sandbox):
    db = sandbox
    firm = new_firm(db)
    for arn in db.scalars(select(Arn).where(Arn.firm_id == firm.id)):
        db.delete(arn)
    db.commit()
    save_cams(db, firm.id)
    period = Period(date(2026, 11, 24), date(2026, 11, 26))
    req = mb.request_report(db, firm.id, "CAMS", "WBR9", period, dedupe_key="noarn")
    out = mb.deliver_mock(db, firm.id, req.id)
    assert out.status == "requested" and out.upload_id is None and "could not be read" in out.message
    upload = db.get(RtaUpload, out.details["simulated_upload_id"])
    assert upload.status == "failed" and upload.log[0]["message"].startswith("SIMULATED")
    assert db.get(RtaUploadFile, upload.id).result["mailback_request_id"] == req.id


def test_a_retried_simulated_delivery_reuses_its_file_and_upload_and_is_never_matched_elsewhere(sandbox, monkeypatch):
    db = sandbox
    firm_id = demo_firm(db)
    save_cams(db, firm_id)
    period = Period(date(2026, 11, 24), date(2026, 11, 26))
    req = mb.request_report(db, firm_id, "CAMS", "WBR2", period, dedupe_key=f"retry-{uuid.uuid4().hex}")
    other = make_request(db, firm_id, "WBR2", hours_ago=1)  # a real request open at the same time

    real_run = mb.pipeline.run_upload
    calls = []

    def crash(db_, firm_id_, upload_id, **kw):
        calls.append(upload_id)
        u = db_.get(RtaUpload, upload_id)
        u.status = "processing"  # the worker died mid-import
        db_.commit()
        raise RuntimeError("worker died")

    monkeypatch.setattr(mb.pipeline, "run_upload", crash)
    with pytest.raises(RuntimeError):
        mb.deliver_mock(db, firm_id, req.id)
    first = db.get(MailbackRequest, req.id)
    upload_id, stored_id = first.details["simulated_upload_id"], first.stored_file_id
    assert calls == [upload_id] and first.upload_id is None
    stuck = db.get(RtaUpload, upload_id)
    assert stuck.log[0]["message"].startswith("SIMULATED")
    assert db.get(RtaUploadFile, upload_id).result["mailback_request_id"] == req.id
    # a tick in the gap does not hand the simulated upload to the other request
    stuck.status = "processed"
    db.get(RtaUploadFile, upload_id).result = None  # as the import's finish() leaves it, before the label returns
    db.commit()
    assert mb.match_arrivals(db, firm_id) == 0 and db.get(MailbackRequest, other.id).upload_id is None
    stuck.status = "processing"
    db.commit()

    monkeypatch.setattr(mb.pipeline, "run_upload", real_run)
    files_before = db.scalars(select(StoredFile).where(StoredFile.firm_id == firm_id)).all()
    done = mb.deliver_mock(db, firm_id, req.id)
    assert done.status == "arrived" and done.upload_id == upload_id and done.stored_file_id == stored_id
    assert db.scalars(select(StoredFile).where(StoredFile.firm_id == firm_id)).all() == files_before
    assert db.scalars(select(RtaUploadFile).where(RtaUploadFile.stored_file_id == stored_id)).all() == [db.get(RtaUploadFile, upload_id)]
    upload = db.get(RtaUpload, upload_id)
    assert upload.status == "processed" and upload.log[0]["message"].startswith("SIMULATED")
    assert sum(str(e.get("message", "")).startswith("SIMULATED") for e in upload.log) == 1
    assert db.get(RtaUploadFile, upload_id).result["mailback_request_id"] == req.id
    assert mb.match_arrivals(db, firm_id) == 0 and db.get(MailbackRequest, other.id).upload_id is None


def test_mock_rows_are_per_day_so_an_overlapping_window_resends_the_same_transactions(sandbox):
    import csv as _csv
    import io as _io

    from app.integrations.mailback.mock import MOCK_ROWS_PER_DAY

    db = sandbox
    firm_id = demo_firm(db)
    mock = MockMailback("CAMS")

    def rows(period: Period) -> dict[str, str]:
        _, data = mock.synthetic_table(db, firm_id, "WBR2", period)
        return {r["USRTRXNO"]: r["TRADDATE"] for r in _csv.DictReader(_io.StringIO(data.decode()))}

    monday = rows(Period(date(2026, 11, 24), date(2026, 11, 26)))  # Tue-Thu
    tuesday = rows(Period(date(2026, 11, 25), date(2026, 11, 27)))  # Wed-Fri
    assert 0 < len(monday) <= 3 * MOCK_ROWS_PER_DAY
    shared = {n for n, d in monday.items() if d in ("25-NOV-2026", "26-NOV-2026")}
    assert shared and shared <= set(tuesday)  # the overlapping days come again with the same numbers
    assert {n for n in tuesday if n not in monday} == {n for n, d in tuesday.items() if d == "27-NOV-2026"}
