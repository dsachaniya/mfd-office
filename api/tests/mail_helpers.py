"""Shared by test_mail.py and test_engage.py: run the mail jobs of one firm in this process,
and remove the mail rows a test leaves behind."""

from __future__ import annotations

from sqlalchemy import delete, func, select

from app.db import SessionLocal
from app.jobs import Stopped, registry
from app.jobs.queue import to_json
from app.jobs.registry import JobContext
from app.model_parts.jobs import Job
from app.model_parts.mail import MailEvent, MailOutbox, MailSuppression

MAIL_KINDS = ("mail.campaign", "mail.send")


def drain(firm_id: int | None, rounds: int = 2000) -> dict[str, int]:
    """Run every waiting mail job of the firm (oldest first, retries included) until none is left.
    Returns how many jobs ended each way."""
    seen = {"succeeded": 0, "failed": 0}
    for _ in range(rounds):
        with SessionLocal() as db:
            job = db.scalars(
                select(Job).where(Job.kind.in_(MAIL_KINDS), Job.firm_id == firm_id, Job.status.in_(("queued", "failed")))
                .order_by(Job.id).limit(1).with_for_update(skip_locked=True)
            ).first()
            if job is None:
                return seen
            job.status, job.attempts, job.locked_by = "running", job.attempts + 1, "pytest-mail"
            db.commit()
            ctx = JobContext(job_id=job.id, kind=job.kind, firm_id=job.firm_id, payload=dict(job.payload or {}),
                             attempt=job.attempts, db=db)
            try:
                result = registry.get(job.kind).fn(ctx)
            except (Exception, Stopped) as exc:
                db.rollback()
                job = db.get(Job, job.id)
                job.status = "dead" if job.attempts >= job.max_attempts else "failed"
                job.last_error, job.locked_by = str(exc)[:4000], None
                seen["failed"] += 1
            else:
                job = db.get(Job, job.id)
                job.status, job.result, job.locked_by = "succeeded", to_json(result), None
                seen["succeeded"] += 1
            db.commit()
    raise AssertionError("mail jobs kept coming")


def marks() -> dict[str, int]:
    """The highest ids now, so `remove_after` can delete what a test adds."""
    with SessionLocal() as db:
        return {
            "outbox": db.scalar(select(func.max(MailOutbox.id))) or 0,
            "event": db.scalar(select(func.max(MailEvent.id))) or 0,
            "suppression": db.scalar(select(func.max(MailSuppression.id))) or 0,
            "job": db.scalar(select(func.max(Job.id))) or 0,
        }


def remove_after(m: dict[str, int]) -> None:
    with SessionLocal() as db:
        db.execute(delete(MailEvent).where(MailEvent.id > m["event"]))
        db.execute(delete(MailSuppression).where(MailSuppression.id > m["suppression"]))
        db.execute(delete(MailOutbox).where(MailOutbox.id > m["outbox"]))
        db.execute(delete(Job).where(Job.id > m["job"], Job.kind.in_(MAIL_KINDS)))
        db.commit()
