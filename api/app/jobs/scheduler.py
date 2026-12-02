"""Cron schedules that put jobs in the queue.

Cron lines are read in Asia/Kolkata. Exactly one scheduler leads at a time: the
one holding a Postgres advisory lock on its own connection. Every worker process
runs a `Leader` thread; the others wait and take over if the leader's connection
goes away. A missed run (no worker was up) runs once when one comes back, then
the schedule moves on to its next time; runs are never stacked up.

Each run enqueues with a dedupe key made of the schedule's name and the slot it
was due at, plus the firm for a per-firm schedule, so a run cannot be added twice.
"""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, field
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from croniter import croniter
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from ..config import settings
from ..db import SessionLocal
from ..model_parts.jobs import Job, Schedule
from ..models import Firm
from . import queue, registry
from .settings import job_settings

log = logging.getLogger("app.jobs.scheduler")

IST = ZoneInfo("Asia/Kolkata")
LOCK_KEY = 5_310_420_017  # pg_advisory_lock key held by the leading scheduler


@dataclass(frozen=True)
class ScheduleSpec:
    name: str
    cron: str
    kind: str
    description: str
    payload: dict = field(default_factory=dict)
    per_firm: bool = False


BUILTIN: list[ScheduleSpec] = [
    ScheduleSpec("nav-refresh", "30 23 * * *", "nav.refresh", "Latest NAVs from AMFI, after the day's NAVs are out"),
    ScheduleSpec("nav-catch-up", "0 7 * * *", "nav.refresh", "Morning catch-up for NAVs AMFI published late",
                 {"catch_up": True}),
    ScheduleSpec("greetings", "0 8 * * *", "engage.greetings", "Each active firm's automatic greetings and reminders",
                 per_firm=True),
    ScheduleSpec("purge-jobs", "0 3 * * *", "jobs.purge", "Delete succeeded jobs older than 30 days",
                 {"days": job_settings.purge_after_days}),
    ScheduleSpec("purge-auth", "15 3 * * *", "auth.purge",
                 "Delete ended sign-in sessions, old two-step challenges and stale failed sign-in counters", {"days": 30}),
    ScheduleSpec("purge-audit", "30 3 * * *", "audit.purge",
                 "Delete audit events older than the retention period (3 years by default, never under 1)"),
    # registrar data: level 2 (mailbox) and level 3 (scheduled requests; the live adapter stays off)
    ScheduleSpec("inbound-imap", "*/15 * * * *", "inbound.imap_poll_all",
                 "Check the IMAP mailboxes firms connected for registrar mail"),
    ScheduleSpec("mailback-tick", "*/5 * * * *", "mailback.tick",
                 "Registrar mailback: run due firm schedules, match files that arrived, mark requests with no file "
                 "after 36 hours overdue"),
    # alerts and digests
    ScheduleSpec("alerts-daily", "30 7 * * *", "alerts.run", "Each active firm's alerts and the office's morning email",
                 per_firm=True),
    ScheduleSpec("alerts-platform", "20 * * * *", "alerts.platform",
                 "Platform watchdog: jobs that gave up, late NAV refresh, failing email"),
    ScheduleSpec("crm-task-digest", "45 7 * * *", "crm.task_digest",
                 "Each person's tasks due today or overdue and lead follow-ups, by email", per_firm=True),
    # billing
    ScheduleSpec("billing-reconcile", "17 * * * *", "billing.reconcile",
                 "Fetch open Razorpay subscriptions and waiting checkouts and apply what the webhooks missed"),
    # data lifecycle (DPDP)
    ScheduleSpec("data-retention", "45 3 * * *", "data.retention",
                 "Purge raw registrar/CAS files after 90 days, files past retention, expired exports, a deleted firm's "
                 "billing records past retention, old sessions and finished jobs"),
    ScheduleSpec("firm-closures", "0 4 * * *", "data.firm_closures", "Hard-delete firms whose closure grace period is over"),
    ScheduleSpec("data-requests-due", "30 9 * * *", "data.requests_due",
                 "Remind each firm's partners of overdue and nearly due data requests", per_firm=True),
    # fund research
    ScheduleSpec("research-stats", "15 0 * * *", "research.stats", "Category averages and quartile ranks from the day's NAVs"),
    ScheduleSpec("research-facts", "0 6 * * 1", "research.facts_load",
                 "TER and fund size from the source RESEARCH_FACTS_SOURCE names (off by default)"),
    ScheduleSpec("research-history", "*/5 * * * *", "research.history", "Backstop: download any NAV history still waiting"),
    # GST invoices, custom domains, other holdings, WhatsApp and SMS
    ScheduleSpec("invoice-sweep", "35 * * * *", "invoice.sweep",
                 "Invoice captured payments still waiting for a GST invoice and issue credit notes for refunds Razorpay "
                 "reported"),
    ScheduleSpec("domains-verify", "*/10 * * * *", "domains.verify",
                 "Check DNS for firms' own web addresses that are waiting to be verified or not yet pointing here"),
    ScheduleSpec("other-holdings-snapshot", "0 6 * * *", "other_holdings.snapshot",
                 "Each active firm's insurance, deposits and other holdings: today's values written into net worth",
                 per_firm=True),
    ScheduleSpec("text-sweep-whatsapp", "*/5 * * * *", "whatsapp.send", "Send WhatsApp messages left waiting for a live provider"),
    ScheduleSpec("text-sweep-sms", "*/5 * * * *", "sms.send", "Send SMS left waiting for a live gateway"),
    ScheduleSpec("statements-daily", "15 7 * * *", "statements.run",
                 "Each active firm's report schedules that are due: render the branded PDFs and email them", per_firm=True),
]


# ---------------------------------------------------------------- cron in IST

def validate_cron(expr: str) -> str:
    expr = " ".join((expr or "").split())
    if len(expr.split(" ")) != 5 or not croniter.is_valid(expr):
        raise ValueError("Use five cron fields: minute hour day-of-month month day-of-week, for example 30 23 * * *")
    return expr


def next_run(cron: str, after: datetime | None = None) -> datetime:
    """The first time after `after` that `cron` matches on the Indian clock, in UTC."""
    base = (after or datetime.now(UTC)).astimezone(IST)
    nxt: datetime = croniter(cron, base).get_next(datetime)
    if nxt.tzinfo is None:
        nxt = nxt.replace(tzinfo=IST)
    return nxt.astimezone(UTC)


DAYS = ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"]


def describe(cron: str) -> str:
    """Plain words for the common shapes; the cron line itself otherwise."""
    parts = cron.split()
    if len(parts) == 5 and parts[0].isdigit() and parts[1].isdigit() and parts[2] == parts[3] == "*":
        at = f"{int(parts[1]):02d}:{int(parts[0]):02d} IST"
        if parts[4] == "*":
            return f"Every day at {at}"
        if parts[4] in ("1-5", "MON-FRI", "mon-fri"):
            return f"Weekdays at {at}"
        if parts[4].isdigit() and int(parts[4]) <= 7:
            return f"Every {DAYS[int(parts[4]) % 7]} at {at}"
    if len(parts) == 5 and parts[0].isdigit() and parts[1:] == ["*", "*", "*", "*"]:
        return f"Every hour at :{int(parts[0]):02d}"
    return f"{cron} (IST)"


# ---------------------------------------------------------------- firing

def ensure_schedules(db: Session) -> int:
    """Add any built-in schedule that is missing. Edits made since are kept. Commits."""
    have = set(db.scalars(select(Schedule.name)))
    added = 0
    for spec in BUILTIN:
        if spec.name in have or not registry.has(spec.kind):
            continue
        db.add(Schedule(name=spec.name, description=spec.description, cron=spec.cron, kind=spec.kind,
                        payload=dict(spec.payload), per_firm=spec.per_firm, enabled=True, next_run_at=next_run(spec.cron)))
        added += 1
    if added:
        try:
            db.commit()
        except Exception:  # another process added them first
            db.rollback()
            return 0
    return added


def slot_label(when: datetime) -> str:
    return when.astimezone(IST).strftime("%Y-%m-%dT%H:%M")


def fire(db: Session, schedule: Schedule, slot: str, created_by: int | None = None) -> list[Job]:
    """Enqueue one run of `schedule` (one job per active firm when per_firm). Does not commit."""
    base = f"schedule:{schedule.name}:{slot}"
    if not schedule.per_firm:
        return [queue.enqueue(db, schedule.kind, schedule.payload, dedupe_key=base, created_by=created_by)]
    firm_ids = db.scalars(select(Firm.id).where(Firm.is_active.is_(True)).order_by(Firm.id))
    return [
        queue.enqueue(db, schedule.kind, schedule.payload, firm_id=firm_id, dedupe_key=f"{base}:firm:{firm_id}",
                      created_by=created_by)
        for firm_id in firm_ids
    ]


def tick(db: Session, now: datetime | None = None, only: list[str] | None = None) -> list[Job]:
    """Fire every enabled schedule that is due and move it to its next time. Commits."""
    now = now or datetime.now(UTC)
    q = select(Schedule).where(Schedule.enabled.is_(True), Schedule.next_run_at.is_not(None),
                               Schedule.next_run_at <= now)
    if only is not None:
        q = q.where(Schedule.name.in_(only))
    added: list[Job] = []
    for schedule in db.scalars(q.order_by(Schedule.next_run_at).with_for_update(skip_locked=True)).all():
        if registry.has(schedule.kind):
            try:
                with db.begin_nested():  # one broken schedule must not hold up the rest
                    jobs = fire(db, schedule, slot_label(schedule.next_run_at))
                schedule.last_enqueued = len(jobs)
                added.extend(jobs)
            except Exception:
                log.exception("schedule %s: could not enqueue", schedule.name)
                schedule.last_enqueued = 0
        else:
            log.warning("schedule %s: no handler for %s, skipped", schedule.name, schedule.kind)
            schedule.last_enqueued = 0
        schedule.last_run_at = now
        schedule.next_run_at = next_run(schedule.cron, now)
    # a schedule switched on without a time yet
    q = select(Schedule).where(Schedule.enabled.is_(True), Schedule.next_run_at.is_(None))
    if only is not None:
        q = q.where(Schedule.name.in_(only))
    for schedule in db.scalars(q.with_for_update(skip_locked=True)).all():
        schedule.next_run_at = next_run(schedule.cron, now)
    db.commit()
    return added


def run_now(db: Session, schedule: Schedule, created_by: int | None = None) -> list[Job]:
    """Fire a schedule now, outside its times. A second press while that run is still
    open gives back the same jobs. Commits."""
    if not registry.has(schedule.kind):
        raise ValueError(f"No handler for job kind {schedule.kind!r}")
    jobs = fire(db, schedule, "manual", created_by)
    schedule.last_run_at = datetime.now(UTC)
    schedule.last_enqueued = len(jobs)
    db.commit()
    return jobs


# ---------------------------------------------------------------- leader

def try_lead(conn: Connection) -> bool:
    """Take the scheduler lock on `conn` (session level, held until released or closed)."""
    return bool(conn.execute(select(func.pg_try_advisory_lock(LOCK_KEY))).scalar())


def stop_leading(conn: Connection) -> None:
    conn.execute(select(func.pg_advisory_unlock(LOCK_KEY)))


class Leader:
    """Runs in a worker process: tries for the lock, and while it holds it ticks the schedules.

    The lock lives on a connection of its own from an engine without a pool (unless
    `bind` is given), so closing it really ends that database session and frees the
    lock. Leaving the leading loop for any reason releases the lock in `finally`; if
    that fails, the connection is thrown away rather than kept with the lock on it."""

    def __init__(self, stop: threading.Event, tick_seconds: float | None = None, bind: Engine | None = None,
                 session_factory=SessionLocal):
        self.stop = stop
        self.tick_seconds = tick_seconds or job_settings.scheduler_tick_seconds
        self.bind = bind
        self.session_factory = session_factory
        self.leading = False

    def run(self) -> None:
        bind = self.bind or create_engine(settings.database_url, poolclass=NullPool)
        try:
            while not self.stop.is_set():
                try:
                    self._attempt(bind)
                except Exception:
                    log.exception("scheduler: error, trying again shortly")
                    self.stop.wait(self.tick_seconds)
        finally:
            if self.bind is None:
                bind.dispose()

    def _attempt(self, bind: Engine) -> None:
        with bind.connect() as raw:
            conn = raw.execution_options(isolation_level="AUTOCOMMIT")
            if not try_lead(conn):
                self.stop.wait(self.tick_seconds)
                return
            self.leading = True
            try:
                log.info("scheduler: leading")
                self._lead(conn)
            finally:
                self.leading = False
                try:
                    stop_leading(conn)
                except Exception:
                    log.warning("scheduler: could not release the lock; dropping its connection")
                    raw.invalidate()

    def _lead(self, conn: Connection) -> None:
        with self.session_factory() as db:
            ensure_schedules(db)
        while not self.stop.is_set():
            with self.session_factory() as db:
                fired = tick(db)
            if fired:
                log.info("scheduler: enqueued %d job(s)", len(fired))
            conn.execute(text("SELECT 1"))  # notice a lost connection (and with it the lock)
            self.stop.wait(self.tick_seconds)
