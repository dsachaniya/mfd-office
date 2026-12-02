"""The job queue, workers, schedules and their API. Every test uses its own job kinds
("test.<hex>…") and schedule names ("test-…"), restricts claims to those kinds and
deletes what it made, so the seeded data and other people's jobs are left alone."""

from __future__ import annotations

import os
import secrets
import signal
import subprocess
import sys
import threading
import time
from collections import Counter
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, delete, func, select, update
from sqlalchemy.pool import NullPool

from app.config import settings
from app.db import SessionLocal, engine
from app.jobs import Fatal, enqueue, queue, registry, scheduler
from app.jobs.registry import JobContext, handler
from app.jobs.worker import Worker
from app.main import app
from app.model_parts.jobs import Job, Schedule
from app.models import Arn, Firm, User

API_DIR = Path(__file__).resolve().parents[1]


def wait_for(check, timeout: float = 15.0, every: float = 0.05):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        value = check()
        if value:
            return value
        time.sleep(every)
    raise AssertionError("timed out waiting")


def load(job_id: int) -> Job:
    with SessionLocal() as db:
        return db.get(Job, job_id)


@pytest.fixture
def kinds():
    """Makes throwaway job kinds; removes their handlers and jobs afterwards."""
    made: list[str] = []

    def make(fn=None, **kw) -> str:
        kind = f"test.{secrets.token_hex(4)}"
        handler(kind, **kw)(fn or (lambda ctx: {"ok": True}))
        made.append(kind)
        return kind

    yield make
    with SessionLocal() as db:
        if made:
            db.execute(delete(Job).where(Job.kind.in_(made)))
        db.execute(delete(Schedule).where(Schedule.name.like("test-%")))
        db.commit()
    for kind in made:
        registry.unregister(kind)


def add(kind: str, n: int = 1, **kw) -> list[int]:
    with SessionLocal() as db:
        ids = [enqueue(db, kind, {"i": i}, **kw).id for i in range(n)]
        db.commit()
    return ids


# ---------------------------------------------------------------- enqueue

def test_enqueue_dedupes_while_open(kinds):
    kind = kinds()
    with SessionLocal() as db:
        first = enqueue(db, kind, {"a": 1}, dedupe_key=f"{kind}:x", commit=True)
        again = enqueue(db, kind, {"a": 2}, dedupe_key=f"{kind}:x", commit=True)
        assert again.id == first.id and again.payload == {"a": 1}
        other = enqueue(db, kind, dedupe_key=f"{kind}:y", commit=True)
        assert other.id != first.id
        # once finished the key is free again
        db.execute(update(Job).where(Job.id == first.id).values(status="succeeded"))
        db.commit()
        fresh = enqueue(db, kind, dedupe_key=f"{kind}:x", commit=True)
        assert fresh.id != first.id and fresh.status == "queued" and fresh.max_attempts == 5
        with pytest.raises(ValueError):
            enqueue(db, "test.no-such-kind")
    assert registry.has(kind) and not registry.has("test.no-such-kind")
    assert {"nav.refresh", "engage.greetings", "jobs.purge"} <= set(registry.kinds())


def test_enqueue_joins_the_callers_transaction(kinds):
    kind = kinds()
    with SessionLocal() as db:
        job_id = enqueue(db, kind).id
        db.rollback()
        assert db.get(Job, job_id) is None


# ---------------------------------------------------------------- claiming

def test_threads_never_claim_the_same_job(kinds):
    kind = kinds()
    ids = add(kind, 60)
    claimed: list[int] = []
    lock = threading.Lock()

    def grab(n: int):
        while True:
            with SessionLocal() as db:
                job = queue.claim(db, f"t{n}", [kind])
            if job is None:
                return
            with lock:
                claimed.append(job.id)

    threads = [threading.Thread(target=grab, args=(n,)) for n in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert sorted(claimed) == sorted(ids)
    assert len(set(claimed)) == len(claimed)


def test_two_workers_run_each_job_once(kinds):
    ran: list[int] = []
    lock = threading.Lock()

    def work(ctx: JobContext):
        with lock:
            ran.append(ctx.job_id)
        time.sleep(0.01)
        return {"i": ctx.payload["i"], "on": date(2026, 11, 30)}

    kind = kinds(work)
    ids = add(kind, 40)
    workers = [Worker(concurrency=3, kinds=[kind], poll_seconds=0.05, scheduler=False, burst=True, name=f"w{i}")
               for i in range(2)]
    for w in workers:
        w.start()
    for w in workers:
        assert w.join(60)
        w.shutdown()
    assert Counter(ran) == Counter(ids)  # every job exactly once
    with SessionLocal() as db:
        rows = db.scalars(select(Job).where(Job.id.in_(ids))).all()
        assert {j.status for j in rows} == {"succeeded"}
        assert all(j.attempts == 1 and j.locked_by is None and j.result["on"] == "2026-11-30" for j in rows)


# ---------------------------------------------------------------- failures

def test_failing_job_backs_off_then_dies(kinds):
    def boom(ctx):
        raise RuntimeError(f"broken on try {ctx.attempt}")

    kind = kinds(boom)
    (job_id,) = add(kind, max_attempts=3)
    worker = Worker(kinds=[kind], scheduler=False)
    delays = []
    for attempt in (1, 2, 3):
        with SessionLocal() as db:
            job = queue.claim(db, "solo", [kind])
            assert job and job.id == job_id and job.attempts == attempt
        before = datetime.now(UTC)
        worker.execute(job, "solo")
        job = load(job_id)
        assert f"broken on try {attempt}" in job.last_error and job.locked_by is None
        if attempt < 3:
            assert job.status == "failed"
            delays.append((job.run_after - before).total_seconds())
            with SessionLocal() as db:  # nothing ready until the wait is over
                assert queue.claim(db, "solo", [kind]) is None
                db.execute(update(Job).where(Job.id == job_id).values(run_after=func.now()))
                db.commit()
    assert job.status == "dead" and job.attempts == 3 and job.finished_at is not None
    assert "RuntimeError: broken on try 3" in job.last_error
    assert 25 < delays[0] < 40 and 55 < delays[1] < 75  # 30 s, then 60 s (plus a little jitter)
    assert queue.backoff_seconds(10) <= 3600 * 1.1


def test_fatal_error_skips_the_remaining_tries(kinds):
    def refuse(ctx):
        raise Fatal("The file is not a registrar file")

    kind = kinds(refuse)
    (job_id,) = add(kind)
    with SessionLocal() as db:
        job = queue.claim(db, "solo", [kind])
    Worker(kinds=[kind], scheduler=False).execute(job, "solo")
    job = load(job_id)
    assert job.status == "dead" and job.attempts == 1 and job.last_error == "The file is not a registrar file"


def test_job_running_too_long_is_stopped(kinds):
    def forever(ctx):
        while True:
            ctx.check()
            time.sleep(0.05)

    kind = kinds(forever, timeout=1)
    (job_id,) = add(kind, max_attempts=1)
    worker = Worker(concurrency=1, kinds=[kind], lease_seconds=1, poll_seconds=0.05, scheduler=False, burst=True).start()
    assert worker.join(15)
    worker.shutdown()
    job = load(job_id)
    assert job.status == "dead" and "longer than 1 seconds" in job.last_error


def test_cancelled_running_job_keeps_no_result(kinds):
    started, release = threading.Event(), threading.Event()

    def slow(ctx):
        started.set()
        release.wait(10)
        return {"should": "be dropped"}

    kind = kinds(slow)
    (job_id,) = add(kind)
    worker = Worker(concurrency=1, kinds=[kind], lease_seconds=1, poll_seconds=0.05, scheduler=False, burst=True).start()
    assert started.wait(10)
    with SessionLocal() as db:
        queue.cancel(db, db.get(Job, job_id))
    wait_for(lambda: worker.running.get(job_id) is None or worker.running[job_id].ctx.stop.is_set(), 5)
    time.sleep(1.5)  # past the first lease: the worker keeps it while the handler winds down
    job = load(job_id)
    assert job.status == "cancelled" and job.locked_by is not None
    with SessionLocal() as db, pytest.raises(ValueError, match="still stopping"):
        queue.retry(db, db.get(Job, job_id))
    with SessionLocal() as db:
        assert queue.claim(db, "other", [kind]) is None
    release.set()
    assert worker.join(10)
    worker.shutdown()
    job = load(job_id)
    assert job.status == "cancelled" and job.result is None and job.locked_by is None
    with SessionLocal() as db:  # stopped now, so it can be retried
        assert queue.retry(db, db.get(Job, job_id)).status == "queued"


def test_timed_out_job_is_kept_until_its_handler_stops(kinds):
    started, release = threading.Event(), threading.Event()

    def deaf(ctx):  # never calls ctx.check()
        started.set()
        release.wait(20)
        return {"late": True}

    kind = kinds(deaf, timeout=1)
    (job_id,) = add(kind)
    worker = Worker(concurrency=1, kinds=[kind], lease_seconds=1, poll_seconds=0.05, scheduler=False, burst=True).start()
    assert started.wait(10)
    wait_for(lambda: worker.running[job_id].why == "timeout", 10)
    time.sleep(1.5)  # well past the lease: still renewed, still running, nobody else can take it
    with SessionLocal() as db:
        queue.recover_stale(db)
        assert queue.claim(db, "other", [kind]) is None
    job = load(job_id)
    assert job.status == "running" and job.locked_by == worker.name + ":0"
    release.set()
    assert worker.join(10)
    worker.shutdown()
    job = load(job_id)
    assert job.status == "failed" and "longer than 1 seconds" in job.last_error and job.result is None


def test_handler_that_will_not_stop_ends_the_process(kinds):
    release, exited = threading.Event(), []
    kind = kinds(lambda ctx: release.wait(20) and {"late": True}, timeout=1, max_attempts=1)
    (job_id,) = add(kind)
    worker = Worker(concurrency=1, kinds=[kind], lease_seconds=1, poll_seconds=0.05, scheduler=False,
                    stop_grace_seconds=1, exit_process=exited.append).start()
    try:
        wait_for(lambda: exited, 15)
        assert exited == [75]
        job = load(job_id)
        assert job.status == "dead" and "did not stop" in job.last_error and job.locked_by is None
    finally:
        release.set()
        worker.join(10)
        worker.shutdown()
    assert load(job_id).result is None  # what it returned after giving up is thrown away


def test_runner_survives_errors_while_recording_outcomes(kinds, monkeypatch):
    def work(ctx):
        if ctx.payload["i"] == 0:
            raise RuntimeError("handler failed")
        return {"i": ctx.payload["i"]}

    kind = kinds(work)
    ids = add(kind, 3)
    real_failed, real_succeeded = queue.mark_failed, queue.mark_succeeded
    calls = Counter()

    def failed(*a, **kw):
        calls["failed"] += 1
        raise ConnectionError("database went away")

    def succeeded(*a, **kw):
        calls["succeeded"] += 1
        if calls["succeeded"] == 1:
            raise ConnectionError("database went away")
        return real_succeeded(*a, **kw)

    monkeypatch.setattr(queue, "mark_failed", failed)
    monkeypatch.setattr(queue, "mark_succeeded", succeeded)
    worker = Worker(concurrency=1, kinds=[kind], poll_seconds=0.05, scheduler=False, burst=True).start()
    assert worker.join(30)
    worker.shutdown()
    monkeypatch.setattr(queue, "mark_failed", real_failed)
    rows = {i: load(i) for i in ids}
    assert calls["failed"] == 1 and calls["succeeded"] == 2
    # the one runner thread went on to the next jobs; the two it could not record wait for their lease
    assert rows[ids[2]].status == "succeeded"
    assert rows[ids[0]].status == "running" and rows[ids[1]].status == "running"


def test_worker_pool_is_sized_for_its_concurrency():
    worker = Worker(concurrency=20, scheduler=False)
    try:
        assert worker._engine.pool.size() == 22 and worker._engine is not engine
    finally:
        worker._engine.dispose()


def test_retry_and_cancel_do_not_race_a_worker(kinds):
    kind = kinds()
    failed_id, queued_id = add(kind, 2)
    with SessionLocal() as db:
        db.execute(update(Job).where(Job.id == failed_id).values(status="failed", run_after=func.now()))
        db.execute(update(Job).where(Job.id == queued_id).values(run_after=func.now() + timedelta(hours=1)))
        db.commit()
    with SessionLocal() as owner, SessionLocal() as other:
        seen_failed, seen_queued = owner.get(Job, failed_id), owner.get(Job, queued_id)
        assert seen_failed.status == "failed" and seen_queued.status == "queued"
        # a worker claims the failed job, and the queued one finishes, after the owner's page loaded them
        assert queue.claim(other, "w1", [kind]).id == failed_id
        other.execute(update(Job).where(Job.id == queued_id).values(status="succeeded", result={"ok": True}))
        other.commit()
        with pytest.raises(ValueError, match="running job cannot be retried"):
            queue.retry(owner, seen_failed)
        with pytest.raises(ValueError, match="succeeded job cannot be cancelled"):
            queue.cancel(owner, seen_queued)
    job = load(failed_id)
    assert job.status == "running" and job.locked_by == "w1"
    job = load(queued_id)
    assert job.status == "succeeded" and job.result == {"ok": True}


def test_stale_lease_is_recovered_and_reclaimed(kinds):
    kind = kinds()
    (job_id,) = add(kind)
    with SessionLocal() as db:
        assert queue.claim(db, "dead-worker", [kind], lease_seconds=1)
        queue.recover_stale(db)  # the lease is still fresh: left alone
    assert load(job_id).status == "running"
    time.sleep(1.3)
    with SessionLocal() as db:
        assert queue.heartbeat(db, job_id, "someone-else") is None
        queue.recover_stale(db)
    job = load(job_id)
    assert job.status == "failed" and "dead-worker" in job.last_error
    with SessionLocal() as db:
        job = queue.claim(db, "new-worker", [kind])
        assert job and job.id == job_id and job.attempts == 2
        # the old worker can no longer finish it
        assert queue.mark_succeeded(db, job_id, "dead-worker", {}) is False
        db.rollback()


# ---------------------------------------------------------------- the worker process

def start_worker_process(kind: str, *extra: str) -> subprocess.Popen:
    code = (
        "import sys, time\n"
        "from app.jobs.registry import handler\n"
        f"@handler({kind!r})\n"
        "def nap(ctx):\n"
        "    time.sleep(float(ctx.payload.get('sleep', 0)))\n"
        "    return {'slept': ctx.payload.get('sleep')}\n"
        "from app.jobs.worker import main\n"
        "sys.exit(main(sys.argv[1:]))\n"
    )
    args = [sys.executable, "-c", code, "--kinds", kind, "--no-scheduler", "--concurrency", "2", "--poll", "0.1", *extra]
    return subprocess.Popen(args, cwd=API_DIR, env={**os.environ, "PYTHONPATH": str(API_DIR)},
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)


def test_worker_finishes_its_job_and_exits_on_sigterm(kinds):
    kind = kinds()
    proc = start_worker_process(kind, "--lease", "2", "--grace", "20")
    try:
        with SessionLocal() as db:
            job_id = enqueue(db, kind, {"sleep": 1.5}, commit=True).id
        wait_for(lambda: load(job_id).status == "running", 20)
        proc.send_signal(signal.SIGTERM)
        out, _ = proc.communicate(timeout=30)
        assert proc.returncode == 0, out
        assert "SIGTERM received" in out
    finally:
        if proc.poll() is None:
            proc.kill()
    job = load(job_id)
    assert job.status == "succeeded" and job.result == {"slept": 1.5}


def test_killed_workers_job_is_taken_again(kinds):
    kind = kinds(lambda ctx: {"second": True})  # this process's handler for the same kind
    proc = start_worker_process(kind, "--lease", "1")
    try:
        with SessionLocal() as db:
            job_id = enqueue(db, kind, {"sleep": 60}, commit=True).id
        wait_for(lambda: load(job_id).status == "running", 20)
        proc.kill()
        proc.wait(10)
    finally:
        if proc.poll() is None:
            proc.kill()
    worker = Worker(concurrency=1, kinds=[kind], lease_seconds=1, poll_seconds=0.1, scheduler=False).start()
    try:
        wait_for(lambda: load(job_id).status == "succeeded", 20)
    finally:
        worker.shutdown()
    job = load(job_id)
    assert job.attempts == 2 and job.result == {"second": True} and "stopped before it finished" in job.last_error


# ---------------------------------------------------------------- schedules

def test_cron_runs_on_indian_time():
    noon_utc = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)  # 17:30 IST
    assert scheduler.next_run("30 23 * * *", noon_utc) == datetime(2026, 11, 30, 18, 0, tzinfo=UTC)
    assert scheduler.next_run("0 7 * * *", noon_utc) == datetime(2026, 12, 1, 1, 30, tzinfo=UTC)
    assert scheduler.next_run("0 8 * * *", datetime(2026, 11, 30, 2, 0, tzinfo=UTC)) == datetime(2026, 11, 30, 2, 30, tzinfo=UTC)
    assert scheduler.describe("30 23 * * *") == "Every day at 23:30 IST"
    assert scheduler.validate_cron(" 0  7 * * 1-5 ") == "0 7 * * 1-5"
    for bad in ("", "61 * * * *", "* * * *", "0 7 * * * *"):
        with pytest.raises(ValueError):
            scheduler.validate_cron(bad)
    built = {s.name: s for s in scheduler.BUILTIN}
    assert (built["nav-refresh"].cron, built["nav-refresh"].kind) == ("30 23 * * *", "nav.refresh")
    assert (built["nav-catch-up"].cron, built["nav-catch-up"].kind) == ("0 7 * * *", "nav.refresh")
    assert built["greetings"].cron == "0 8 * * *" and built["greetings"].per_firm
    assert built["purge-jobs"].kind == "jobs.purge"


def test_per_firm_schedule_enqueues_one_job_per_active_firm(kinds):
    kind = kinds()
    name = f"test-{secrets.token_hex(3)}"
    with SessionLocal() as db:
        off = Firm(name="Switched Off Test Firm", is_active=False)
        db.add(off)
        db.add(Schedule(name=name, cron="0 8 * * *", kind=kind, payload={"x": 1}, per_firm=True,
                        next_run_at=datetime.now(UTC) - timedelta(minutes=5)))
        db.commit()
        active = set(db.scalars(select(Firm.id).where(Firm.is_active.is_(True))))
        try:
            jobs = scheduler.tick(db, only=[name])
            assert {j.firm_id for j in jobs} == active and len(jobs) == len(active)
            assert off.id not in {j.firm_id for j in jobs}
            keys = {j.dedupe_key for j in jobs}
            assert len(keys) == len(jobs) and all(k.startswith(f"schedule:{name}:") for k in keys)
            assert all(j.payload == {"x": 1} and j.kind == kind for j in jobs)
            s = db.scalar(select(Schedule).where(Schedule.name == name))
            assert s.next_run_at > datetime.now(UTC) and s.last_enqueued == len(jobs)
            assert s.next_run_at.astimezone(scheduler.IST).strftime("%H:%M") == "08:00"
            assert scheduler.tick(db, only=[name]) == []  # not due again
            # the same slot again adds nothing new
            slot = jobs[0].dedupe_key.removeprefix(f"schedule:{name}:").split(":firm:")[0]
            again = scheduler.fire(db, s, slot)
            db.commit()
            assert sorted(j.id for j in again) == sorted(j.id for j in jobs)
        finally:
            db.execute(delete(Firm).where(Firm.id == off.id))
            db.commit()


def test_one_firm_schedule_and_manual_run(kinds):
    kind = kinds()
    name = f"test-{secrets.token_hex(3)}"
    with SessionLocal() as db:
        s = Schedule(name=name, cron="30 23 * * *", kind=kind, payload={}, per_firm=False,
                     next_run_at=datetime.now(UTC) - timedelta(seconds=1))
        db.add(s)
        db.commit()
        (job,) = scheduler.tick(db, only=[name])
        assert job.firm_id is None and job.dedupe_key.startswith(f"schedule:{name}:")
        first = scheduler.run_now(db, s)
        assert scheduler.run_now(db, s)[0].id == first[0].id  # a second press while it waits


def test_only_one_scheduler_leads():
    with engine.connect() as a, engine.connect() as b:
        a = a.execution_options(isolation_level="AUTOCOMMIT")
        b = b.execution_options(isolation_level="AUTOCOMMIT")
        assert scheduler.try_lead(a)
        assert not scheduler.try_lead(b)
        scheduler.stop_leading(a)
        assert scheduler.try_lead(b)
        scheduler.stop_leading(b)


def test_scheduler_error_releases_the_lock(monkeypatch):
    """An error while leading must not leave the lock on a pooled connection."""
    stop = threading.Event()
    calls = Counter()

    def broken_tick(db):
        calls["tick"] += 1
        stop.set()
        raise RuntimeError("statement timeout")

    monkeypatch.setattr(scheduler, "ensure_schedules", lambda db: 0)
    monkeypatch.setattr(scheduler, "tick", broken_tick)
    for bind in (engine, None):  # the app's pooled engine, and the leader's own default
        stop.clear()
        leader = scheduler.Leader(stop, tick_seconds=0.05, bind=bind)
        leader.run()
        assert not leader.leading
        fresh = create_engine(settings.database_url, poolclass=NullPool)
        try:
            with fresh.connect() as raw:
                conn = raw.execution_options(isolation_level="AUTOCOMMIT")
                assert scheduler.try_lead(conn)  # another backend gets it at once
                scheduler.stop_leading(conn)
        finally:
            fresh.dispose()
    assert calls["tick"] == 2


# ---------------------------------------------------------------- built-in handlers

def ctx_for(db, kind: str, payload: dict, firm_id: int | None = None) -> JobContext:
    return JobContext(job_id=0, kind=kind, firm_id=firm_id, payload=payload, attempt=1, db=db)


def test_nav_handler_calls_the_amfi_refresh(monkeypatch):
    from app.jobs.handlers import nav

    calls = []
    monkeypatch.setattr(nav.amfi, "sync_schemes", lambda db: calls.append(db) or 123)
    with SessionLocal() as db:
        out = registry.get("nav.refresh").fn(ctx_for(db, "nav.refresh", {"catch_up": True}))
    assert out == {"schemes": 123, "catch_up": True} and len(calls) == 1


def test_greetings_handler_runs_for_the_firm_on_indian_date(monkeypatch):
    from app.jobs.handlers import greetings

    seen = {}

    def fake(db, mailer, firm, today):
        seen.update(firm=firm.id, today=today)
        return {"date": today, "sent": 0}

    monkeypatch.setattr(greetings.engage, "run_greetings", fake)
    with SessionLocal() as db:
        firm_id = db.scalar(select(Firm.id).where(Firm.is_active.is_(True)).order_by(Firm.id))
        out = registry.get("engage.greetings").fn(ctx_for(db, "engage.greetings", {"date": "2026-12-01"}, firm_id))
        assert seen == {"firm": firm_id, "today": date(2026, 12, 1)} and out["simulated"] in (True, False)
        registry.get("engage.greetings").fn(ctx_for(db, "engage.greetings", {}, firm_id))
        assert seen["today"] == datetime.now(scheduler.IST).date()
        with pytest.raises(Fatal):
            registry.get("engage.greetings").fn(ctx_for(db, "engage.greetings", {}, None))


def test_purge_removes_old_succeeded_jobs(kinds):
    kind = kinds()
    old, recent, old_dead = add(kind, 3)
    with SessionLocal() as db:
        long_ago = datetime.now(UTC) - timedelta(days=40)
        db.execute(update(Job).where(Job.id.in_([old, recent])).values(status="succeeded"))
        db.execute(update(Job).where(Job.id == old).values(finished_at=long_ago))
        db.execute(update(Job).where(Job.id == recent).values(finished_at=datetime.now(UTC)))
        db.execute(update(Job).where(Job.id == old_dead).values(status="dead", finished_at=long_ago))
        db.commit()
        out = registry.get("jobs.purge").fn(ctx_for(db, "jobs.purge", {"days": 30}))
        assert out["deleted"] >= 1
    assert load(old) is None and load(recent) is not None and load(old_dead) is not None


# ---------------------------------------------------------------- API

def sign_in(email: str, password: str) -> TestClient:
    client = TestClient(app)
    r = client.post("/api/auth/login", json={"email": email, "password": password})
    assert r.status_code == 200, r.text
    return client


@pytest.fixture(scope="module")
def platform_owner() -> TestClient:
    return sign_in(settings.seed_owner_email, settings.seed_password)


@pytest.fixture
def other_firm():
    with SessionLocal() as db:
        firm = Firm(name="Jobs Test Firm")
        db.add(firm)
        db.flush()
        db.add(Arn(firm_id=firm.id, code="ARN-778", holder_name="Jobs Test", is_primary=True))
        db.commit()
        firm_id = firm.id
    yield firm_id
    with SessionLocal() as db:
        db.execute(delete(Firm).where(Firm.id == firm_id))
        db.commit()


def test_office_sees_only_its_own_firms_jobs(partner, investor, other_firm, kinds):
    kind = kinds()
    with SessionLocal() as db:
        mine = db.scalar(select(User.firm_id).where(User.email == settings.seed_partner_email))
    (own,) = add(kind, firm_id=mine)
    (theirs,) = add(kind, firm_id=other_firm)
    (platform,) = add(kind)
    r = partner.get(f"/api/jobs/{own}")
    assert r.status_code == 200 and r.json()["status"] == "queued" and r.json()["done"] is False
    assert "payload" not in r.json() and "locked_by" not in r.json()
    assert partner.get(f"/api/jobs/{theirs}").status_code == 404
    assert partner.get(f"/api/jobs/{platform}").status_code == 404
    assert partner.get("/api/jobs/999999999").status_code == 404
    assert investor.get(f"/api/jobs/{own}").status_code == 403


def test_owner_watches_retries_and_cancels(platform_owner, partner, kinds):
    kind = kinds()
    dead, waiting = add(kind, 2)
    with SessionLocal() as db:
        db.execute(update(Job).where(Job.id == dead).values(status="dead", attempts=5, last_error="Boom\n\ntrace"))
        db.commit()
    assert partner.get("/api/admin/jobs").status_code == 403

    r = platform_owner.get("/api/admin/jobs", params={"kind": kind})
    assert r.status_code == 200
    body = r.json()
    assert {j["id"] for j in body["jobs"]} == {dead, waiting}
    assert body["summary"]["counts"]["dead"] >= 1 and body["summary"]["waiting"] >= 1 and kind in body["kinds"]
    assert platform_owner.get("/api/admin/jobs", params={"kind": kind, "status": "dead"}).json()["jobs"][0]["error"] == "Boom"
    assert platform_owner.get("/api/admin/jobs", params={"status": "nonsense"}).status_code == 422

    r = platform_owner.post(f"/api/admin/jobs/{dead}/retry")
    assert r.status_code == 200 and r.json()["status"] == "queued" and r.json()["attempts"] == 0
    assert platform_owner.post(f"/api/admin/jobs/{dead}/retry").status_code == 409
    r = platform_owner.post(f"/api/admin/jobs/{waiting}/cancel")
    assert r.status_code == 200 and r.json()["status"] == "cancelled"
    assert platform_owner.post(f"/api/admin/jobs/{waiting}/cancel").status_code == 409
    assert platform_owner.get(f"/api/admin/jobs/{waiting}").json()["status"] == "cancelled"
    assert platform_owner.get("/api/admin/jobs/999999999").status_code == 404


def test_owner_edits_and_runs_schedules(platform_owner, partner, kinds):
    kind = kinds()
    name = f"test-{secrets.token_hex(3)}"
    with SessionLocal() as db:
        s = Schedule(name=name, cron="0 8 * * *", kind=kind, payload={}, per_firm=True,
                     next_run_at=scheduler.next_run("0 8 * * *"))
        db.add(s)
        db.commit()
        sid = s.id
        active = db.scalar(select(Firm.id).where(Firm.is_active.is_(True)).limit(1))
    assert partner.get("/api/admin/schedules").status_code == 403

    rows = {r["name"]: r for r in platform_owner.get("/api/admin/schedules").json()}
    assert {"nav-refresh", "nav-catch-up", "greetings", "purge-jobs"} <= rows.keys()
    assert rows["nav-refresh"]["when"] == rows["nav-refresh"]["when"] and rows[name]["per_firm"] is True

    assert platform_owner.patch(f"/api/admin/schedules/{sid}", json={"cron": "every day"}).status_code == 400
    r = platform_owner.patch(f"/api/admin/schedules/{sid}", json={"cron": "15 9 * * 1-5", "payload": {"days": 7}})
    assert r.status_code == 200 and r.json()["when"] == "Weekdays at 09:15 IST" and r.json()["payload"] == {"days": 7}
    r = platform_owner.patch(f"/api/admin/schedules/{sid}", json={"enabled": False})
    assert r.json()["enabled"] is False and r.json()["next_run_at"] is None

    r = platform_owner.post(f"/api/admin/schedules/{sid}/run")
    assert r.status_code == 200 and len(r.json()["jobs"]) >= 1
    with SessionLocal() as db:
        made = db.scalars(select(Job).where(Job.id.in_(r.json()["jobs"]))).all()
        assert active in {j.firm_id for j in made} and all(j.payload == {"days": 7} for j in made)
