"""The background job queue and its cron schedules (app/jobs).

A job is one piece of work run outside a request: an import, a batch of mail, an
alert run, the NAV refresh, a purge. Workers claim jobs with
SELECT … FOR UPDATE SKIP LOCKED, so two workers never take the same row, and keep
a lease (`locked_until`) fresh while they run it; a job whose lease runs out was
left by a worker that died and is put back in the queue.

Status: queued → running → succeeded, or → failed (waiting for its next try at
`run_after`) → … → dead once `max_attempts` is used up. cancelled is set by hand.
`dedupe_key` is unique among jobs that have not finished (queued, running, failed),
so enqueueing the same key twice gives back the job already waiting.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import JSON, Boolean, DateTime, ForeignKey, Index, Integer, String, Text, func, text
from sqlalchemy.orm import Mapped, mapped_column

from ..db import Base

OPEN_STATUSES = ("queued", "running", "failed")
JOB_STATUSES = ("queued", "running", "succeeded", "failed", "dead", "cancelled")


class Job(Base):
    __tablename__ = "jobs"
    __table_args__ = (
        # one open job per dedupe key; a finished job frees the key
        Index(
            "uq_jobs_dedupe_open", "dedupe_key", unique=True,
            postgresql_where=text("dedupe_key IS NOT NULL AND status IN ('queued', 'running', 'failed')"),
        ),
        # what the workers scan: open jobs whose time has come
        Index("ix_jobs_ready", "run_after", "id", postgresql_where=text("status IN ('queued', 'failed')")),
        Index("ix_jobs_status_kind", "status", "kind"),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    kind: Mapped[str] = mapped_column(String(60))
    # NULL for platform-wide work (NAV refresh, purge)
    firm_id: Mapped[int | None] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), index=True)
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    status: Mapped[str] = mapped_column(String(12), default="queued", server_default="queued")
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    max_attempts: Mapped[int] = mapped_column(Integer, default=5, server_default="5")
    run_after: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    locked_by: Mapped[str | None] = mapped_column(String(120))
    locked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(Text)
    result: Mapped[dict | None] = mapped_column(JSON)
    dedupe_key: Mapped[str | None] = mapped_column(String(200))
    created_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class Schedule(Base):
    """A cron line, read in Asia/Kolkata, that enqueues `kind` with `payload` when due.
    With `per_firm` it enqueues one job for every active firm."""

    __tablename__ = "schedules"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(60), unique=True)
    description: Mapped[str | None] = mapped_column(String(200))
    cron: Mapped[str] = mapped_column(String(100))
    kind: Mapped[str] = mapped_column(String(60))
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    per_firm: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    next_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_enqueued: Mapped[int | None] = mapped_column(Integer)  # jobs the last run added
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())
