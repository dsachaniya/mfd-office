"""Health checks, the status page, structured logs, the slow-query log and Sentry scrubbing."""

from __future__ import annotations

import json
import logging
import secrets
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, delete, func, select, text
from sqlalchemy.pool import NullPool

from app import observability
from app.config import settings
from app.db import SessionLocal
from app.main import app
from app.models import Firm, RtaUpload, Scheme
from app.routers import health, status


@pytest.fixture()
def anon(database) -> TestClient:
    return TestClient(app)


@pytest.fixture()
def dead_database(monkeypatch):
    """Point the health checks at a database that refuses connections."""
    dead = create_engine("postgresql+psycopg://nobody:nothing@127.0.0.1:1/none", connect_args={"connect_timeout": 1})
    monkeypatch.setattr(health, "health_engine", lambda: dead)
    status.clear_cache()
    yield dead
    dead.dispose()
    status.clear_cache()


# ---------------------------------------------------------------- live and ready

def test_live_needs_nothing(anon):
    r = anon.get("/api/health/live")
    assert r.status_code == 200 and r.json()["ok"] is True


def test_ready_checks_database_migrations_and_storage(anon):
    r = anon.get("/api/health/ready")
    body = r.json()
    names = [c["name"] for c in body["checks"]]
    assert names == ["database", "migrations", "storage"]
    assert body["checks"][0]["ok"] and body["checks"][2]["ok"]
    assert r.status_code == (200 if all(c["ok"] for c in body["checks"]) else 503)


def test_ready_is_503_when_the_database_is_down(anon, dead_database):
    r = anon.get("/api/health/ready")
    assert r.status_code == 503
    body = r.json()
    assert body["ok"] is False and body["status"] == "not_ready"
    checks = {c["name"]: c for c in body["checks"]}
    assert not checks["database"]["ok"] and not checks["migrations"]["ok"]
    assert checks["storage"]["ok"]
    assert "nobody" not in r.text  # no connection details leak


def test_migrations_mismatch_is_not_ready(anon, monkeypatch):
    monkeypatch.setattr(health, "code_heads", lambda: frozenset({"not_a_real_revision"}))
    r = anon.get("/api/health/ready")
    assert r.status_code == 503
    assert "not_a_real_revision" in {c["name"]: c for c in r.json()["checks"]}["migrations"]["detail"]


def test_database_ahead_of_the_code_is_ready_with_a_note(anon, monkeypatch):
    """Deploys migrate first: old code meeting a newer database must stay in service."""
    script = health.script_directory()
    (head,) = health.code_heads()
    parent = script.get_revision(head).down_revision
    assert isinstance(parent, str), "the test needs a head with one parent"
    monkeypatch.setattr(health, "code_heads", lambda: frozenset({parent}))  # this code is one migration older
    r = anon.get("/api/health/ready")
    assert r.status_code == 200, r.text
    migrations = {c["name"]: c for c in r.json()["checks"]}["migrations"]
    assert migrations["ok"] and migrations["warn"] and "ahead" in migrations["detail"]
    # a revision this code has never heard of is a newer migration too; one the code is past is behind
    assert isinstance(health.migration_state(frozenset({"f00dfeedbeef"}), frozenset({head}), script), health.Warn)
    with pytest.raises(health.CheckFailed, match="Run the migrations"):
        health.migration_state(frozenset({parent}), frozenset({head}), script)
    assert health.migration_state(frozenset({head}), frozenset({head}), script) == head


def test_health_checks_use_their_own_engine_and_threads():
    engine = health.health_engine()
    assert isinstance(engine.pool, NullPool)
    from app.db import engine as request_engine

    assert engine is not request_engine and health.deep_engine() is not request_engine
    assert health._ready_pool is not health.side_pool


def test_ready_answers_while_the_status_threads_are_busy(anon):
    """A flood of /status or /deep fills side_pool; /ready keeps its own threads."""
    release = threading.Event()
    jammed = [health.side_pool.submit(release.wait, 10) for _ in range(8)]
    try:
        started = time.perf_counter()
        r = anon.get("/api/health/ready")
        assert time.perf_counter() - started < 2.5
        assert {c["name"]: c for c in r.json()["checks"]}["database"]["ok"]
    finally:
        release.set()
        for f in jammed:
            f.result(timeout=5)


# ---------------------------------------------------------------- deep

def test_deep_is_owner_only(anon, partner, investor, owner):
    assert anon.get("/api/health/deep").status_code == 401
    assert partner.get("/api/health/deep").status_code == 403
    assert investor.get("/api/health/deep").status_code == 403
    body = owner.get("/api/health/deep").json()
    assert {c["key"] for c in body["checks"]} == {"nav", "queue", "dead_jobs", "mail", "rta"}
    assert body["status"] in ("ok", "warn", "fail")
    queue = next(c for c in body["checks"] if c["key"] == "queue")["data"]
    assert {"waiting", "oldest_wait_seconds", "oldest_job"} <= set(queue)
    mail = next(c for c in body["checks"] if c["key"] == "mail")["data"]
    assert 0 <= mail["rate"] <= 1
    rta = next(c for c in body["checks"] if c["key"] == "rta")["data"]
    assert rta["quiet_days"] == 7 and isinstance(rta["firms"], list)


def test_business_days():
    wed, thu, fri, mon = date(2026, 11, 25), date(2026, 11, 26), date(2026, 11, 27), date(2026, 11, 30)
    assert health.business_days_behind(fri, mon) == 1  # Friday's NAV on Monday is on time
    assert health.business_days_behind(thu, mon) == 2
    assert health.business_days_behind(wed, mon) == 3
    assert health.business_days_behind(mon, mon) == 0
    assert health.oldest_on_time(mon, 2) == thu
    assert health.business_days_behind(health.oldest_on_time(mon, 2), mon) <= 2
    assert health.business_days_behind(health.oldest_on_time(mon, 2) - timedelta(days=1), mon) > 2


def _latest_nav() -> date:
    with SessionLocal() as db:
        latest = db.scalar(select(func.max(Scheme.nav_date)))
    assert latest is not None, "the seeded database has NAVs"
    return latest


def _weekdays_after(d: date, n: int) -> date:
    while n:
        d += timedelta(days=1)
        if d.weekday() < 5:
            n -= 1
    return d


def test_deep_flags_a_nav_older_than_two_business_days(owner, monkeypatch):
    latest = _latest_nav()
    monkeypatch.setattr(health, "today_ist", lambda: _weekdays_after(latest, 3))
    nav = next(c for c in owner.get("/api/health/deep").json()["checks"] if c["key"] == "nav")
    assert nav["stale"] is True and nav["status"] == "warn"
    assert nav["data"]["business_days_behind"] == 3
    assert "refresh" in nav["summary"]

    monkeypatch.setattr(health, "today_ist", lambda: _weekdays_after(latest, 2))
    nav = next(c for c in owner.get("/api/health/deep").json()["checks"] if c["key"] == "nav")
    assert nav["stale"] is False and nav["status"] == "ok"


def test_rta_counts_only_uploads_that_loaded(database):
    """A firm whose files all failed (or are stuck) in the window is quiet, with its last failure shown."""
    now = datetime.now(UTC)
    with SessionLocal() as db:
        firm = Firm(name="Quiet Failing Firm", slug=f"quiet-{secrets.token_hex(4)}")
        db.add(firm)
        db.flush()
        db.add_all([
            RtaUpload(firm_id=firm.id, rta="CAMS", filename="bad.dbf", status="failed", uploaded_at=now - timedelta(days=1)),
            RtaUpload(firm_id=firm.id, rta="KFINTECH", filename="stuck.dbf", status="processing", uploaded_at=now - timedelta(days=2)),
            RtaUpload(firm_id=firm.id, rta="CAMS", filename="old.dbf", status="processed", uploaded_at=now - timedelta(days=30)),
        ])
        db.commit()
        try:
            check = health.rta_check(db, now)
            row = next(f for f in check["data"]["firms"] if f["id"] == firm.id)
            assert row["days_since"] == 30 and row["last_failed_at"] is not None
            assert "only files that failed" in check["summary"]

            db.add(RtaUpload(firm_id=firm.id, rta="CAMS", filename="ok.dbf", status="partial", uploaded_at=now - timedelta(days=1)))
            db.commit()
            assert all(f["id"] != firm.id for f in health.rta_check(db, now)["data"]["firms"])
        finally:
            db.rollback()
            db.execute(delete(RtaUpload).where(RtaUpload.firm_id == firm.id))
            db.execute(delete(Firm).where(Firm.id == firm.id))
            db.commit()


def test_deep_reports_the_database_down(owner, dead_database):
    body = owner.get("/api/health/deep").json()
    assert body["status"] == "fail" and body["checks"] == []


# ---------------------------------------------------------------- status page

def test_status_needs_no_sign_in(anon):
    status.clear_cache()
    r = anon.get("/api/status")
    assert r.status_code == 200
    body = r.json()
    assert body["state"] in ("up", "degraded", "down") and body["headline"]
    keys = [c["key"] for c in body["components"]]
    assert keys[:3] == ["app", "database", "storage"] and "nav" in keys
    assert all(c["state"] in ("up", "degraded", "down") for c in body["components"])


def test_status_is_built_by_one_request_at_a_time(monkeypatch):
    """When the cache runs out, one request builds; the rest get the last answer and run no checks."""
    calls = []
    gate = threading.Event()

    def slow_build():
        calls.append(1)
        gate.wait(5)
        return {"state": "up", "n": len(calls)}

    status.clear_cache()
    monkeypatch.setattr(status, "build_status", lambda: {"state": "up", "n": 0})
    assert status.public_status()["n"] == 0
    with status._lock:
        status._cache["at"] = 0.0  # expired
    monkeypatch.setattr(status, "build_status", slow_build)
    with ThreadPoolExecutor(max_workers=8) as pool:
        first = pool.submit(status.public_status)
        while not calls:
            time.sleep(0.01)
        others = [pool.submit(status.public_status) for _ in range(7)]
        stale = [f.result(timeout=5) for f in others]
        gate.set()
        assert first.result(timeout=5)["n"] == 1
    assert len(calls) == 1 and all(b["n"] == 0 for b in stale)
    assert status.public_status()["n"] == 1  # now fresh, served from the cache
    status.clear_cache()


def test_status_shows_the_database_down(anon, dead_database):
    body = anon.get("/api/status").json()
    assert body["state"] == "down"
    assert next(c for c in body["components"] if c["key"] == "database")["state"] == "down"


def test_status_shows_late_nav_as_degraded(anon, monkeypatch):
    monkeypatch.setattr(health, "today_ist", lambda: _weekdays_after(_latest_nav(), 5))
    status.clear_cache()
    body = anon.get("/api/status").json()
    nav = next(c for c in body["components"] if c["key"] == "nav")
    assert nav["state"] == "degraded" and "late" in nav["note"]
    assert body["state"] in ("degraded", "down")
    status.clear_cache()


def test_owner_posts_and_resolves_an_incident_note(anon, owner, partner):
    assert partner.post("/api/admin/status-notes", json={"title": "Nope"}).status_code == 403
    assert anon.get("/api/admin/status-notes").status_code == 401
    r = owner.post("/api/admin/status-notes", json={"title": "CAMS files are late today", "body": "We are on it.", "impact": "outage"})
    assert r.status_code == 201, r.text
    note = r.json()
    try:
        body = anon.get("/api/status").json()
        shown = next(n for n in body["notes"] if n["id"] == note["id"])
        assert shown["title"] == "CAMS files are late today" and "created_by" not in shown
        assert body["state"] == "down"  # an open outage note sets the page

        r = owner.patch(f"/api/admin/status-notes/{note['id']}", json={"resolved": True})
        assert r.status_code == 200 and r.json()["resolved"]
        body = anon.get("/api/status").json()
        assert next(n for n in body["notes"] if n["id"] == note["id"])["resolved"] is True
        assert any(n["id"] == note["id"] for n in owner.get("/api/admin/status-notes").json())
        assert owner.post("/api/admin/status-notes", json={"title": "x", "impact": "fine"}).status_code == 422
    finally:
        assert owner.delete(f"/api/admin/status-notes/{note['id']}").status_code == 204
    assert owner.patch(f"/api/admin/status-notes/{note['id']}", json={"resolved": False}).status_code == 404


# ---------------------------------------------------------------- logs

def test_request_lines_carry_request_user_and_firm(partner, caplog):
    with caplog.at_level(logging.INFO, logger="app.request"):
        r = partner.get("/api/dashboard", headers={"X-Request-ID": "trace-abc-123"})
    assert r.headers["x-request-id"] == "trace-abc-123"
    line = next(rec for rec in caplog.records if rec.name == "app.request" and getattr(rec, "request_id", None) == "trace-abc-123")
    assert line.user_id is not None and line.firm_id is not None
    assert line.path == "/api/dashboard" and isinstance(line.duration_ms, float)


def test_json_formatter_writes_one_scrubbed_object():
    record = logging.LogRecord("app.test", logging.WARNING, __file__, 1, "Import failed for %s", ("ABCDE1234F a@b.in",), None)
    record.request_id, record.user_id, record.firm_id, record.duration_ms = "r1", 7, 3, 12.5
    out = json.loads(observability.JsonFormatter().format(record))
    assert out["level"] == "WARNING" and out["logger"] == "app.test"
    assert out["request_id"] == "r1" and out["user_id"] == 7 and out["firm_id"] == 3 and out["duration_ms"] == 12.5
    assert "ABCDE1234F" not in out["message"] and "a@b.in" not in out["message"]


def test_log_context_reaches_records_outside_a_request():
    f = observability.ContextFilter()
    with observability.log_context(request_id="job-9", firm_id=4, job_id=9):
        rec = logging.LogRecord("app.jobs", logging.INFO, __file__, 1, "hi", (), None)
        f.filter(rec)
    assert rec.request_id == "job-9" and rec.firm_id == 4 and rec.context == {"job_id": 9}


def test_slow_queries_are_logged(caplog):
    engine = create_engine(settings.database_url)
    observability.install_slow_query_log(engine, threshold_ms=100)
    try:
        with caplog.at_level(logging.WARNING, logger="app.slow_query"):
            with engine.connect() as conn:
                conn.execute(text("SELECT 1"))
                conn.execute(text("SELECT pg_sleep(0.15), :pan"), {"pan": "ABCDE1234F"})
        slow = [r for r in caplog.records if r.name == "app.slow_query"]
        assert len(slow) == 1
        assert slow[0].duration_ms >= 100 and "pg_sleep" in slow[0].statement
        assert "ABCDE1234F" not in slow[0].getMessage()  # parameters are never logged
    finally:
        engine.dispose()


# ---------------------------------------------------------------- Sentry

def test_scrubber_removes_pan_accounts_emails_and_cookies():
    event = {
        "event_id": "1234567890abcdef1234567890abcdef",
        "exception": {"values": [{"type": "ValueError", "value": "PAN abcde1234f / ABCDE1234F, acct 123456789012, x@y.co"}]},
        "request": {"url": "https://app.example/api/x?email=a@b.in", "cookies": {"mfd_session": "s3cret"},
                    "headers": {"Cookie": "mfd_session=s3cret", "Authorization": "Bearer t", "User-Agent": "UA"},
                    "query_string": "pan=ABCDE1234F", "data": {"pan": "ABCDE1234F", "account_number": "1234567890"}},
        "user": {"id": 5, "email": "a@b.in", "ip_address": "1.2.3.4"},
        "extra": {"aadhaar": "1234 5678 9012", "note": "call 9876543210",
                  "files": ["CAMS_QWERT5678Z_2024.pdf", "LMNOP4321K_CAS.pdf", "acct_222233334444"],
                  "said": ["No folio for account 555566667777.", "phone 9123456780.", "ring +91 98765 43210"],
                  "kept": "NAV 0.314159265358 on 1234567890.55, folio 12345678"},
    }
    out = observability.scrub_event(event)
    blob = json.dumps(out)
    for secret in ("ABCDE1234F", "abcde1234f", "123456789012", "x@y.co", "a@b.in", "s3cret", "Bearer", "1.2.3.4", "9876543210",
                   "1234 5678 9012", "QWERT5678Z", "LMNOP4321K", "222233334444", "555566667777", "9123456780", "98765 43210"):
        assert secret not in blob, secret
    assert out["extra"]["said"][0] == "No folio for account [number]."
    assert out["extra"]["files"][0] == "CAMS_[PAN]_2024.pdf"
    assert out["extra"]["kept"] == "NAV 0.314159265358 on 1234567890.55, folio 12345678"  # decimals and short numbers stay
    assert "cookies" not in out["request"] and out["user"] == {"id": "5"}
    assert out["request"]["headers"] == {"User-Agent": "UA"}
    assert out["event_id"] == event["event_id"]


@pytest.fixture()
def sentry_capture():
    pytest.importorskip("sentry_sdk")
    from sentry_sdk.transport import Transport

    sent: list = []

    class Capture(Transport):
        def capture_envelope(self, envelope):
            sent.append(envelope)

    assert observability.init_sentry("https://public@o0.ingest.example.invalid/1", transport=Capture, environment="test")
    try:
        yield sent
    finally:
        observability.stop_sentry()


def _events(envelopes) -> list[dict]:
    out = []
    for env in envelopes:
        for item in env.items:
            if item.type == "event":
                out.append(item.payload.json)
    return out


def test_a_raised_exception_reaches_sentry_with_the_pan_scrubbed(sentry_capture):
    from fastapi import FastAPI

    crashing = FastAPI()

    @crashing.get("/api/boom")
    def boom():
        # a registrar row in a local variable; its values are joined at run time so the source lines Sentry sends do not hold them
        investor_row = {"INV_NAME": " ".join(("Ravi", "Kumar")), "ADDRESS1": " ".join(("12 MG", "Road"))}  # noqa: F841
        raise RuntimeError("Could not read folio for PAN ABCDE1234F, account 123456789012, ravi@example.com")

    cookie = secrets.token_hex(12)  # made at run time, so the test's own source lines in the event cannot hold it
    client = TestClient(crashing, raise_server_exceptions=False)
    client.cookies.set("mfd_session", cookie)
    assert client.get("/api/boom").status_code == 500
    import sentry_sdk

    sentry_sdk.flush(timeout=2)
    events = _events(sentry_capture)
    assert events, "the exception reached Sentry"
    blob = json.dumps(events)
    assert "Could not read folio" in blob and "[PAN]" in blob
    for secret in ("ABCDE1234F", "123456789012", "ravi@example.com", cookie, "Ravi Kumar", "12 MG Road"):
        assert secret not in blob, secret
    frames = [f for e in events for v in e["exception"]["values"] for f in (v.get("stacktrace") or {}).get("frames", [])]
    assert frames and not any("vars" in f for f in frames), "no local variables leave with the event"


def test_logged_errors_become_sentry_events(sentry_capture):
    import sentry_sdk

    log = logging.getLogger("app.jobs.worker")
    log.error("job 7 (nav_refresh) failed: no NAV file for ABCDE1234F")
    try:
        raise ValueError("bad row for account 123456789012")
    except ValueError:
        log.exception("Health check storage failed")
    logging.getLogger("app.request").error("GET /api/boom 500 3 ms")  # the exception is its own event
    logging.getLogger("app.jobs.worker").warning("only a breadcrumb")
    sentry_sdk.flush(timeout=2)
    events = _events(sentry_capture)
    blob = json.dumps(events)
    messages = [(e.get("logentry") or {}).get("formatted") or (e.get("logentry") or {}).get("message") for e in events]
    assert messages == ["job 7 (nav_refresh) failed: no NAV file for [PAN]", "Health check storage failed"], messages
    assert "ABCDE1234F" not in blob and "123456789012" not in blob


def test_report_exception_tags_the_job(sentry_capture):
    import sentry_sdk

    with observability.log_context(request_id="job-41", job_id=41, firm_id=3):
        try:
            raise RuntimeError("import failed for folio 99/123")
        except RuntimeError as exc:
            assert observability.report_exception(exc)
    sentry_sdk.flush(timeout=2)
    (event,) = _events(sentry_capture)
    assert event["tags"]["job_id"] == "41" and event["tags"]["firm_id"] == "3" and event["tags"]["request_id"] == "job-41"


def test_setup_process_installs_the_slow_query_log_on_a_worker_engine(monkeypatch):
    engine = create_engine(settings.database_url)
    monkeypatch.setattr(observability, "init_sentry", lambda: False)
    try:
        observability.setup_process(engine)
        assert getattr(engine, "_mfd_slow_log", False)
        assert any(getattr(h, "_mfd", False) for h in logging.getLogger().handlers)
    finally:
        engine.dispose()


def test_owner_sentry_test_sends_a_scrubbed_event(owner, partner, sentry_capture):
    assert partner.post("/api/health/sentry-test").status_code == 403
    r = owner.post("/api/health/sentry-test")
    assert r.status_code == 200 and r.json()["sent"] is True
    blob = json.dumps(_events(sentry_capture))
    assert "SentryTestError" in blob and "ABCDE1234F" not in blob and "test@example.com" not in blob


def test_sentry_test_says_when_sentry_is_off(owner):
    observability.stop_sentry()
    assert owner.post("/api/health/sentry-test").status_code == 409
