"""Background jobs: the office polls its own jobs; the platform owner watches the
queue, retries and cancels jobs, and edits or runs the schedules.

- GET /jobs/{id}                 a job of the caller's firm (404 for any other)
- /admin/jobs, /admin/schedules  platform owner only
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from ..deps import CurrentUser, Db, Partner
from ..jobs import queue, registry, scheduler
from ..model_parts.jobs import JOB_STATUSES, Job, Schedule
from ..models import Firm, User

router = APIRouter(tags=["jobs"])


def owner(user: CurrentUser) -> User:
    if user.role != "owner":
        raise HTTPException(403, "Only the platform owner can do this")
    return user


Owner = Annotated[User, Depends(owner)]


def job_row(job: Job, firm_name: str | None = None, admin: bool = False) -> dict[str, Any]:
    row = {
        "id": job.id, "kind": job.kind, "status": job.status,
        "done": job.status in ("succeeded", "dead", "cancelled"),
        "attempts": job.attempts, "max_attempts": job.max_attempts, "run_after": job.run_after,
        "created_at": job.created_at, "started_at": job.started_at, "finished_at": job.finished_at,
        "result": job.result, "error": job.last_error.split("\n\n", 1)[0] if job.last_error else None,
    }
    if admin:
        row.update(
            firm_id=job.firm_id, firm=firm_name, payload=job.payload, last_error=job.last_error,
            dedupe_key=job.dedupe_key, locked_by=job.locked_by, locked_until=job.locked_until,
            created_by=job.created_by, updated_at=job.updated_at,
        )
    return row


def schedule_row(s: Schedule) -> dict[str, Any]:
    return {
        "id": s.id, "name": s.name, "description": s.description, "cron": s.cron, "when": scheduler.describe(s.cron),
        "kind": s.kind, "has_handler": registry.has(s.kind), "payload": s.payload, "per_firm": s.per_firm,
        "enabled": s.enabled, "last_run_at": s.last_run_at, "next_run_at": s.next_run_at if s.enabled else None,
        "last_enqueued": s.last_enqueued,
    }


def admin_job(db, job_id: int) -> Job:
    job = db.get(Job, job_id)
    if not job:
        raise HTTPException(404, "Job not found")
    return job


def firm_name(db, firm_id: int | None) -> str | None:
    return db.scalar(select(Firm.name).where(Firm.id == firm_id)) if firm_id else None


# ---------------------------------------------------------------- office

@router.get("/jobs/{job_id}")
def get_job(job_id: int, db: Db, user: Partner):
    """Poll a job the office started (an import, a mail run)."""
    job = db.get(Job, job_id)
    if not job or job.firm_id is None or job.firm_id != user.firm_id:
        raise HTTPException(404, "Job not found")
    return job_row(job)


# ---------------------------------------------------------------- platform owner

@router.get("/admin/jobs")
def list_jobs(
    db: Db,
    user: Owner,
    status: Annotated[str | None, Query(pattern="^(" + "|".join(JOB_STATUSES) + ")$")] = None,
    kind: str | None = None,
    firm_id: int | None = None,
    before_id: int | None = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
):
    """The newest jobs (filtered), plus the state of the queue."""
    q = select(Job, Firm.name).outerjoin(Firm, Firm.id == Job.firm_id)
    if status:
        q = q.where(Job.status == status)
    if kind:
        q = q.where(Job.kind == kind)
    if firm_id is not None:
        q = q.where(Job.firm_id == firm_id)
    if before_id is not None:
        q = q.where(Job.id < before_id)
    rows = db.execute(q.order_by(Job.id.desc()).limit(limit)).all()

    now = datetime.now(UTC)
    counts = dict.fromkeys(JOB_STATUSES, 0)
    counts.update(dict(db.execute(select(Job.status, func.count()).group_by(Job.status)).all()))
    ready = select(func.count()).select_from(Job).where(Job.status.in_(queue.READY))
    oldest = db.scalar(select(func.min(Job.run_after)).where(Job.status.in_(queue.READY), Job.run_after <= func.now()))
    summary = {
        "counts": counts,
        "waiting": db.scalar(ready.where(Job.run_after <= func.now())),
        "later": db.scalar(ready.where(Job.run_after > func.now())),
        "running": counts["running"],
        "failed_24h": db.scalar(
            select(func.count()).select_from(Job).where(
                Job.status.in_(("failed", "dead")), Job.updated_at >= now - timedelta(days=1))
        ),
        "oldest_wait_seconds": round((now - oldest).total_seconds()) if oldest else None,
        "workers": list(db.scalars(
            select(Job.locked_by).where(Job.status == "running", Job.locked_until > func.now()).distinct()
        )),
    }
    kinds = sorted(set(registry.kinds()) | set(db.scalars(select(Job.kind).distinct())))
    return {
        "summary": summary,
        "kinds": kinds,
        "jobs": [job_row(job, name, admin=True) for job, name in rows],
        "more": len(rows) == limit,
    }


@router.get("/admin/jobs/{job_id}")
def get_admin_job(job_id: int, db: Db, user: Owner):
    job = admin_job(db, job_id)
    return job_row(job, firm_name(db, job.firm_id), admin=True)


@router.post("/admin/jobs/{job_id}/retry")
def retry_job(job_id: int, db: Db, user: Owner):
    job = admin_job(db, job_id)
    try:
        queue.retry(db, job)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "The same work is already waiting in the queue") from None
    return job_row(job, firm_name(db, job.firm_id), admin=True)


@router.post("/admin/jobs/{job_id}/cancel")
def cancel_job(job_id: int, db: Db, user: Owner):
    job = admin_job(db, job_id)
    try:
        queue.cancel(db, job)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None
    return job_row(job, firm_name(db, job.firm_id), admin=True)


@router.get("/admin/schedules")
def list_schedules(db: Db, user: Owner):
    scheduler.ensure_schedules(db)
    return [schedule_row(s) for s in db.scalars(select(Schedule).order_by(Schedule.name))]


class SchedulePatch(BaseModel):
    cron: str | None = Field(default=None, max_length=100)
    enabled: bool | None = None
    payload: dict | None = None
    description: str | None = Field(default=None, max_length=200)


@router.patch("/admin/schedules/{schedule_id}")
def update_schedule(schedule_id: int, body: SchedulePatch, db: Db, user: Owner):
    s = db.get(Schedule, schedule_id)
    if not s:
        raise HTTPException(404, "Schedule not found")
    if body.cron is not None:
        try:
            s.cron = scheduler.validate_cron(body.cron)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
    if body.enabled is not None:
        s.enabled = body.enabled
    if body.payload is not None:
        s.payload = queue.to_json(body.payload)
    if body.description is not None:
        s.description = body.description.strip() or None
    s.next_run_at = scheduler.next_run(s.cron) if s.enabled else None
    db.commit()
    return schedule_row(s)


@router.post("/admin/schedules/{schedule_id}/run")
def run_schedule(schedule_id: int, db: Db, user: Owner):
    """Enqueue the schedule's work now (one job per active firm for a per-firm schedule)."""
    s = db.get(Schedule, schedule_id)
    if not s:
        raise HTTPException(404, "Schedule not found")
    try:
        jobs = scheduler.run_now(db, s, created_by=user.id)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None
    return {"schedule": schedule_row(s), "jobs": [j.id for j in jobs]}
