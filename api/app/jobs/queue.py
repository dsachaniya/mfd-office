"""The job queue on Postgres alone.

`enqueue` adds a job inside the caller's transaction (commit to make it visible,
or pass commit=True). Workers `claim` with SELECT … FOR UPDATE SKIP LOCKED and
own a job while `locked_by` is theirs and its lease (`locked_until`) is fresh.
Every later step (heartbeat, done, failed) checks that ownership, so a job that
was cancelled, timed out or taken over after a lost lease cannot be finished by
the worker that lost it.
"""

from __future__ import annotations

import random
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi.encoders import jsonable_encoder
from sqlalchemy import case, delete, func, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from .. import models as _models  # noqa: F401  (core tables the jobs table points at)
from ..model_parts.jobs import OPEN_STATUSES, Job
from . import registry
from .settings import job_settings

DEFAULT_MAX_ATTEMPTS = 5
READY = ("queued", "failed")
_OPEN_SQL = "dedupe_key IS NOT NULL AND status IN ('queued', 'running', 'failed')"
jobs = Job.__table__


def to_json(value: Any) -> Any:
    """Dates, Decimals and the like as plain JSON values."""
    return jsonable_encoder(value)


def _aware(when: datetime | None) -> datetime | None:
    if when is not None and when.tzinfo is None:
        return when.replace(tzinfo=UTC)
    return when


def backoff_seconds(attempt: int) -> float:
    """Wait before the next try after `attempt` failed tries: base, 2×base, 4×base … up to the cap,
    plus up to a tenth more so a burst of failures does not come back all at once."""
    base = job_settings.backoff_seconds * 2 ** max(attempt - 1, 0)
    delay = min(base, job_settings.backoff_max_seconds)
    return delay + random.uniform(0, delay / 10)


def enqueue(
    db: Session,
    kind: str,
    payload: dict | None = None,
    firm_id: int | None = None,
    run_after: datetime | None = None,
    dedupe_key: str | None = None,
    max_attempts: int | None = None,
    created_by: int | None = None,
    commit: bool = False,
) -> Job:
    """Add a job and return it. With a `dedupe_key` that an unfinished job already holds,
    that job is returned and nothing is added. The job joins the caller's transaction."""
    spec = registry.get(kind)
    if spec is None:
        raise ValueError(f"No handler for job kind {kind!r}")
    values = {
        "kind": kind,
        "firm_id": firm_id,
        "payload": to_json(payload or {}),
        "status": "queued",
        "attempts": 0,
        "max_attempts": max_attempts or spec.max_attempts or DEFAULT_MAX_ATTEMPTS,
        "dedupe_key": dedupe_key,
        "created_by": created_by,
    }
    if run_after is not None:
        values["run_after"] = _aware(run_after)
    for _ in range(3):
        stmt = pg_insert(Job).values(**values)
        if dedupe_key is not None:
            stmt = stmt.on_conflict_do_nothing(index_elements=["dedupe_key"], index_where=text(_OPEN_SQL))
        new_id = db.scalar(stmt.returning(Job.id))
        job_id = new_id
        if job_id is None:  # an unfinished job holds the key
            job_id = db.scalar(
                select(Job.id).where(Job.dedupe_key == dedupe_key, Job.status.in_(OPEN_STATUSES))
            )
        if job_id is not None:
            job = db.get(Job, job_id, populate_existing=True)
            if commit:
                db.commit()
            return job
    raise RuntimeError("Could not add the job")  # the open job kept finishing between two reads


def claim(db: Session, worker_id: str, kinds: list[str] | None = None, lease_seconds: int | None = None) -> Job | None:
    """Take the oldest ready job, or None. Commits."""
    lease = timedelta(seconds=lease_seconds or job_settings.lease_seconds)
    q = select(Job.id).where(Job.status.in_(READY), Job.run_after <= func.now())
    if kinds is not None:
        if not kinds:
            return None
        q = q.where(Job.kind.in_(kinds))
    job_id = db.scalar(q.order_by(Job.run_after, Job.id).limit(1).with_for_update(skip_locked=True))
    if job_id is None:
        db.rollback()
        return None
    db.execute(
        update(jobs).where(jobs.c.id == job_id).values(
            status="running", locked_by=worker_id, locked_until=func.now() + lease,
            attempts=jobs.c.attempts + 1, started_at=func.now(), finished_at=None, updated_at=func.now(),
        )
    )
    db.commit()
    return db.get(Job, job_id, populate_existing=True)


def _owned(job_id: int, worker_id: str):
    return (jobs.c.id == job_id) & (jobs.c.locked_by == worker_id) & (jobs.c.status == "running")


def heartbeat(db: Session, job_id: int, worker_id: str, lease_seconds: int | None = None) -> str | None:
    """Extend the lease. Returns the job's status ("running", or "cancelled" while its
    handler is still winding down), or None when the job is no longer this worker's. Commits."""
    lease = timedelta(seconds=lease_seconds or job_settings.lease_seconds)
    row = db.execute(
        update(jobs)
        .where(jobs.c.id == job_id, jobs.c.locked_by == worker_id, jobs.c.status.in_(("running", "cancelled")))
        .values(locked_until=func.now() + lease)
        .returning(jobs.c.status)
    ).first()
    db.commit()
    return row[0] if row else None


def mark_succeeded(db: Session, job_id: int, worker_id: str, result: Any = None) -> bool:
    """Mark done in the handler's own transaction; the caller commits when True and
    rolls back when False (the job was cancelled, timed out or taken over)."""
    if result is not None and not isinstance(result, dict):
        result = {"value": result}
    row = db.execute(
        update(jobs).where(_owned(job_id, worker_id)).values(
            status="succeeded", result=to_json(result), locked_by=None, locked_until=None,
            finished_at=func.now(), updated_at=func.now(),
        ).returning(jobs.c.id)
    ).first()
    return row is not None


def mark_failed(db: Session, job_id: int, worker_id: str, error: str, fatal: bool = False) -> str | None:
    """Record a failed try: back to the queue after a growing wait, or dead once the tries
    are used up (or at once when `fatal`). Returns the new status, or None when the job
    was not this worker's. Commits."""
    row = db.execute(
        select(jobs.c.attempts, jobs.c.max_attempts).where(_owned(job_id, worker_id)).with_for_update()
    ).first()
    if row is None:
        db.rollback()
        return None
    attempts, max_attempts = row
    values: dict[str, Any] = {"last_error": (error or "Failed")[:4000], "locked_by": None, "locked_until": None,
                              "updated_at": func.now()}
    if fatal or attempts >= max_attempts:
        values.update(status="dead", finished_at=func.now())
    else:
        values.update(status="failed", run_after=func.now() + timedelta(seconds=backoff_seconds(attempts)))
    db.execute(update(jobs).where(jobs.c.id == job_id).values(**values))
    db.commit()
    return values["status"]


def release(db: Session, job_id: int, worker_id: str, reason: str) -> bool:
    """Hand a running job back unfinished (the worker is shutting down): ready again
    at once, and the try does not count. Commits."""
    row = db.execute(
        update(jobs).where(_owned(job_id, worker_id)).values(
            status="queued", locked_by=None, locked_until=None, run_after=func.now(),
            attempts=func.greatest(jobs.c.attempts - 1, 0), last_error=reason[:4000], updated_at=func.now(),
        ).returning(jobs.c.id)
    ).first()
    db.commit()
    return row is not None


def finish_cancelled(db: Session, job_id: int, worker_id: str) -> bool:
    """The handler of a job cancelled while it ran has now stopped: let go of it,
    so it can be retried. Commits."""
    row = db.execute(
        update(jobs).where(jobs.c.id == job_id, jobs.c.locked_by == worker_id, jobs.c.status == "cancelled")
        .values(locked_by=None, locked_until=None, updated_at=func.now()).returning(jobs.c.id)
    ).first()
    db.commit()
    return row is not None


def recover_stale(db: Session) -> int:
    """Put back jobs whose worker stopped renewing the lease (it was killed or lost
    the database). Ready again at once; dead if that was the last try. Commits."""
    stale = db.execute(
        select(jobs.c.id, jobs.c.attempts, jobs.c.max_attempts, jobs.c.locked_by)
        .where(jobs.c.status == "running", jobs.c.locked_until < func.now())
        .with_for_update(skip_locked=True)
    ).all()
    for job_id, attempts, max_attempts, locked_by in stale:
        error = f"The worker running it ({locked_by}) stopped before it finished"
        values: dict[str, Any] = {"locked_by": None, "locked_until": None, "last_error": error, "updated_at": func.now()}
        if attempts >= max_attempts:
            values.update(status="dead", finished_at=func.now())
        else:
            values.update(status="failed", run_after=func.now())
        db.execute(update(jobs).where(jobs.c.id == job_id).values(**values))
    # a job cancelled while it ran, whose worker died before its handler stopped
    db.execute(
        update(jobs).where(jobs.c.status == "cancelled", jobs.c.locked_by.is_not(None), jobs.c.locked_until < func.now())
        .values(locked_by=None, locked_until=None, updated_at=func.now())
    )
    db.commit()
    return len(stale)


def _still_stopping():
    return jobs.c.locked_by.is_not(None) & (jobs.c.locked_until > func.now())


def retry(db: Session, job: Job) -> Job:
    """Run a failed, dead or cancelled job again now. A dead or cancelled one gets its
    tries back. The change is one conditional UPDATE, so it cannot race a worker that
    claims or finishes the job meanwhile; a cancelled job whose handler has not stopped
    yet cannot be retried until it has. Commits; raises ValueError when the job is not
    in a state to retry, and IntegrityError when another open job has its dedupe key."""
    row = db.execute(
        update(jobs)
        .where(jobs.c.id == job.id, jobs.c.status.in_(("failed", "dead", "cancelled")), ~_still_stopping())
        .values(
            status="queued",
            attempts=case((jobs.c.status == "failed", jobs.c.attempts), else_=0),
            run_after=func.now(),  # the database's clock, which claim() compares against
            finished_at=None, locked_by=None, locked_until=None, updated_at=func.now(),
        )
        .returning(jobs.c.id)
    ).first()
    if row is None:
        db.rollback()
        db.refresh(job)
        if job.status == "cancelled":
            raise ValueError("This job is still stopping. Try again in a minute.")
        raise ValueError(f"A {job.status} job cannot be retried")
    db.commit()
    db.refresh(job)
    return job


def cancel(db: Session, job: Job) -> Job:
    """Stop a job that has not finished, in one conditional UPDATE. A running one keeps
    its worker and lease until its handler has stopped (told at the next heartbeat;
    whatever it returns is thrown away), so it cannot be retried and run twice
    meanwhile. Commits; raises ValueError when the job has already finished."""
    running = jobs.c.status == "running"
    row = db.execute(
        update(jobs)
        .where(jobs.c.id == job.id, jobs.c.status.in_(OPEN_STATUSES))
        .values(
            status="cancelled", finished_at=func.now(), updated_at=func.now(),
            locked_by=case((running, jobs.c.locked_by), else_=None),
            locked_until=case((running, jobs.c.locked_until), else_=None),
        )
        .returning(jobs.c.id)
    ).first()
    if row is None:
        db.rollback()
        db.refresh(job)
        raise ValueError(f"A {job.status} job cannot be cancelled")
    db.commit()
    db.refresh(job)
    return job


def purge(db: Session, older_than_days: int | None = None) -> int:
    """Delete succeeded jobs that finished more than `older_than_days` ago. Commits."""
    days = job_settings.purge_after_days if older_than_days is None else older_than_days
    n = db.execute(
        delete(jobs).where(jobs.c.status == "succeeded", jobs.c.finished_at < func.now() - timedelta(days=days))
    ).rowcount
    db.commit()
    return n
