"""Health checks.

- GET  /health/live         the process answers (no database); for the container's liveness probe
- GET  /health/ready        the database answers SELECT 1, its migrations are not behind the code's Alembic
                            heads and file storage takes a write; 503 when any of them fails (load balancer).
                            A database ahead of the code (a deploy that migrated first) is ready, with a note.
- GET  /health/deep         platform owner: the ready checks plus NAV freshness, the job queue, dead jobs,
                            the mail failure rate and firms with no registrar (RTA) import for a week
- POST /health/sentry-test  platform owner: sends a test error to Sentry, to prove the set-up end to end

The checks use their own engines (no pool, short connect and statement time limits), not the pool
that serves requests, and /ready has its own threads, so a flood of /status or a slow database
cannot use up what the load balancer's probe needs.

Thresholds can be changed with HEALTH_* settings. Business days are Monday to Friday; exchange
holidays are not known here, so a NAV is called late only when it is more than 2 weekdays old.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from datetime import UTC, date, datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Any
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import create_engine, func, or_, select, text
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from .. import observability
from ..deps import CurrentUser
from ..models import Firm, RtaUpload, Scheme, Transaction, User

router = APIRouter(tags=["health"])
log = logging.getLogger("app.health")

IST = ZoneInfo("Asia/Kolkata")
API_ROOT = Path(__file__).resolve().parents[2]
# /ready has threads of its own; the status page and /deep share the others
_ready_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="health-ready")
side_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="health-side")


class HealthSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    health_check_timeout_seconds: float = 3.0
    health_nav_stale_business_days: int = 2  # a latest NAV more weekdays behind than this is late
    health_queue_warn_minutes: int = 15  # oldest job ready to run has waited this long
    health_queue_fail_minutes: int = 60
    health_mail_fail_warn: float = 0.05  # share of the last day's mail that failed or bounced
    health_mail_fail_alert: float = 0.25
    health_mail_min_count: int = 10  # fewer emails than this are too few to judge
    health_rta_quiet_days: int = 7
    health_connect_timeout_seconds: int = 2  # a database that does not answer fails fast
    health_statement_timeout_ms: int = 2000  # the ready checks
    health_deep_statement_timeout_ms: int = 15000  # the deep checks and the status page's


@lru_cache(maxsize=1)
def health_settings() -> HealthSettings:
    return HealthSettings()


def owner(user: CurrentUser) -> User:
    if user.role != "owner":
        raise HTTPException(403, "Only the platform owner can do this")
    return user


Owner = Annotated[User, Depends(owner)]


def _engine(statement_timeout_ms: int):
    from ..config import settings

    s = health_settings()
    return create_engine(
        settings.database_url, poolclass=NullPool,
        connect_args={"connect_timeout": s.health_connect_timeout_seconds,
                      "options": f"-c statement_timeout={statement_timeout_ms}"},
    )


@lru_cache(maxsize=1)
def _ready_engine():
    return _engine(health_settings().health_statement_timeout_ms)


@lru_cache(maxsize=1)
def _deep_engine():
    return _engine(health_settings().health_deep_statement_timeout_ms)


def health_engine():
    """The engine the ready checks use: no pool, so they never wait behind requests for a connection,
    and short time limits, so a probe's thread is not stuck long when the database stops answering.
    Tests swap in one that cannot connect."""
    return _ready_engine()


def deep_engine():
    """The engine for the deep checks and the status page: the same, with a longer statement limit.
    It follows health_engine when a test has swapped that one."""
    ready = health_engine()
    return ready if ready is not _ready_engine() else _deep_engine()


def today_ist() -> date:
    return datetime.now(IST).date()


def business_days_behind(nav_date: date, today: date) -> int:
    """Weekdays after `nav_date` up to and including `today`: Friday's NAV on Monday is 1 behind."""
    if nav_date >= today:
        return 0
    days = 0
    d = nav_date + timedelta(days=1)
    while d <= today:
        if d.weekday() < 5:
            days += 1
        d += timedelta(days=1)
    return days


def oldest_on_time(today: date, allowed: int) -> date:
    """The oldest NAV date still within `allowed` business days of `today`."""
    d = today
    while business_days_behind(d - timedelta(days=1), today) <= allowed:
        d -= timedelta(days=1)
    return d


# ---------------------------------------------------------------- ready checks

class Warn(str):
    """A check's detail when it passed but something is worth a look (shown amber on the System page)."""


def _timed(name: str, fn: Callable[[], str | None], pool: ThreadPoolExecutor | None = None) -> dict[str, Any]:
    """Run one check with a time limit: {"name", "ok", "warn", "detail", "ms"}."""
    started = time.perf_counter()
    warn = False
    try:
        detail = (pool or _ready_pool).submit(fn).result(timeout=health_settings().health_check_timeout_seconds)
        ok, warn = True, isinstance(detail, Warn)
    except FutureTimeout:
        ok, detail = False, "Did not answer in time"
    except CheckFailed as e:
        ok, detail = False, str(e)
    except Exception:
        log.exception("Health check %s failed", name)
        ok, detail = False, "Not reachable"
    return {"name": name, "ok": ok, "warn": warn, "detail": None if detail is None else str(detail),
            "ms": round((time.perf_counter() - started) * 1000, 1)}


class CheckFailed(Exception):
    """A check that ran and found something wrong; its message is safe to show."""


def check_database() -> str | None:
    with health_engine().connect() as conn:
        conn.execute(text("SELECT 1"))
    return None


@lru_cache(maxsize=1)
def script_directory():
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    cfg = Config(str(API_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(API_ROOT / "migrations"))
    return ScriptDirectory.from_config(cfg)


@lru_cache(maxsize=1)
def code_heads() -> frozenset[str]:
    return frozenset(script_directory().get_heads())


def _known_with_ancestors(script, rev: str) -> set[str] | None:
    """`rev` and every revision before it, or None when this code does not know `rev`."""
    try:
        if script.get_revision(rev) is None:
            return None
        return {r.revision for r in script.iterate_revisions(rev, "base")}
    except Exception:  # alembic raises ResolutionError / CommandError for a revision it has not got
        return None


def migration_state(current: frozenset[str], heads: frozenset[str], script) -> str:
    """Ready when the database is at the code's heads or ahead of them; CheckFailed when it is behind.

    Deploys run `alembic upgrade` before rolling out new code, so for a while the old code meets a newer
    database: that is ready (with a note), or every old instance would leave the load balancer at once.
    A revision this code does not know is taken to be a newer migration.
    """
    if not current:
        raise CheckFailed(f"Database has no migration version; the code expects {', '.join(sorted(heads))}")
    if current == heads:
        return ", ".join(sorted(heads))
    unknown = sorted(r for r in current if _known_with_ancestors(script, r) is None)
    reached: set[str] = set()
    for rev in current:
        reached |= _known_with_ancestors(script, rev) or set()
    behind = sorted(h for h in heads if h not in reached)
    if behind and not unknown:
        raise CheckFailed(f"Database is at {', '.join(sorted(current))}; the code expects {', '.join(sorted(heads))}. "
                          "Run the migrations.")
    if unknown:
        return Warn(f"Database is at {', '.join(sorted(current))}, newer than this code "
                    f"({', '.join(sorted(heads))}); fine while a deploy rolls out")
    return Warn(f"Database is at {', '.join(sorted(current))}, ahead of this code "
                f"({', '.join(sorted(heads))}); fine while a deploy rolls out")


def check_migrations() -> str | None:
    with health_engine().connect() as conn:
        current = frozenset(r[0] for r in conn.execute(text("SELECT version_num FROM alembic_version")))
    return migration_state(current, code_heads(), script_directory())


def check_storage() -> str | None:
    from ..integrations.storage import get_storage, make_key

    store = get_storage()
    key = make_key(0, "health")
    store.put(key, b"ok", "text/plain")
    try:
        if store.get(key) != b"ok":
            raise CheckFailed("File storage gave back something else")
    finally:
        store.delete(key)
    return store.name


READY_CHECKS: dict[str, Callable[[], str | None]] = {
    "database": check_database,
    "migrations": check_migrations,
    "storage": check_storage,
}


def ready_checks(pool: ThreadPoolExecutor | None = None) -> list[dict[str, Any]]:
    """The ready checks, on /ready's own threads unless `pool` is given (the status page and /deep pass side_pool)."""
    out = []
    for name, fn in READY_CHECKS.items():
        if name == "migrations" and out and not out[0]["ok"]:
            out.append({"name": name, "ok": False, "warn": False, "detail": "Database not reachable", "ms": 0.0})
            continue
        out.append(_timed(name, fn, pool))
    return out


# ---------------------------------------------------------------- deep checks

def _status(warn: bool, fail: bool = False) -> str:
    return "fail" if fail else "warn" if warn else "ok"


def nav_check(db: Session, today: date | None = None) -> dict[str, Any]:
    s = health_settings()
    today = today or today_ist()
    latest = db.scalar(select(func.max(Scheme.nav_date)))
    if latest is None:
        return {"key": "nav", "label": "Fund prices (NAV)", "status": "fail", "stale": True,
                "summary": "No scheme has a NAV yet. Run the NAV refresh.", "data": {"latest_nav_date": None}}
    behind = business_days_behind(latest, today)
    stale = behind > s.health_nav_stale_business_days
    on_time = oldest_on_time(today, s.health_nav_stale_business_days)
    held_late = db.scalar(
        select(func.count()).select_from(Scheme).where(
            or_(Scheme.nav_date.is_(None), Scheme.nav_date < on_time),
            select(Transaction.id).where(Transaction.scheme_id == Scheme.id).exists(),
        )
    )
    summary = (
        f"Latest NAV is for {latest:%d %b %Y}, {behind} business day{'s' if behind != 1 else ''} behind."
        + (" The daily NAV refresh may have stopped." if stale else "")
        + (f" {held_late} scheme{'s' if held_late != 1 else ''} held by investors {'have' if held_late != 1 else 'has'} a late NAV." if held_late else "")
    )
    return {
        "key": "nav", "label": "Fund prices (NAV)", "status": _status(stale), "stale": stale, "summary": summary,
        "data": {"latest_nav_date": latest.isoformat(), "business_days_behind": behind,
                 "allowed_business_days": s.health_nav_stale_business_days, "held_schemes_late": held_late},
    }


def queue_check(db: Session, now: datetime | None = None) -> dict[str, Any]:
    from ..jobs import queue
    from ..model_parts.jobs import Job

    s = health_settings()
    now = now or datetime.now(UTC)
    ready = select(func.count()).select_from(Job).where(Job.status.in_(queue.READY))
    waiting = db.scalar(ready.where(Job.run_after <= now)) or 0
    later = db.scalar(ready.where(Job.run_after > now)) or 0
    running = db.scalar(select(func.count()).select_from(Job).where(Job.status == "running")) or 0
    oldest = db.execute(
        select(Job.id, Job.kind, Job.firm_id, Job.run_after)
        .where(Job.status.in_(queue.READY), Job.run_after <= now).order_by(Job.run_after, Job.id).limit(1)
    ).first()
    workers = list(db.scalars(select(Job.locked_by).where(Job.status == "running", Job.locked_until > now).distinct()))
    wait = round((now - oldest.run_after).total_seconds()) if oldest else None
    minutes = (wait or 0) / 60
    status = _status(minutes >= s.health_queue_warn_minutes, minutes >= s.health_queue_fail_minutes)
    if oldest is None:
        summary = "Nothing is waiting."
    else:
        summary = f"{waiting} job{'s' if waiting != 1 else ''} ready to run; the oldest ({oldest.kind}) has waited {_ago(wait)}."
        if status != "ok" and not workers:
            summary += " No worker is running any job: start one with python -m app.jobs.worker."
    return {
        "key": "queue", "label": "Job queue", "status": status, "summary": summary,
        "data": {"waiting": waiting, "later": later, "running": running, "workers": workers,
                 "oldest_wait_seconds": wait,
                 "oldest_job": {"id": oldest.id, "kind": oldest.kind, "firm_id": oldest.firm_id,
                                "run_after": oldest.run_after.isoformat()} if oldest else None},
    }


def dead_jobs_check(db: Session, now: datetime | None = None) -> dict[str, Any]:
    from ..model_parts.jobs import Job

    now = now or datetime.now(UTC)
    since = now - timedelta(hours=24)
    dead = (Job.status == "dead", func.coalesce(Job.finished_at, Job.updated_at) >= since)
    count = db.scalar(select(func.count()).select_from(Job).where(*dead)) or 0
    by_kind = [{"kind": k, "count": n} for k, n in db.execute(
        select(Job.kind, func.count()).where(*dead).group_by(Job.kind).order_by(func.count().desc())).all()]
    latest = db.execute(
        select(Job.id, Job.kind, Job.firm_id, Firm.name, Job.last_error, func.coalesce(Job.finished_at, Job.updated_at))
        .outerjoin(Firm, Firm.id == Job.firm_id).where(*dead).order_by(Job.id.desc()).limit(10)
    ).all()
    summary = "No job gave up in the last 24 hours." if not count else (
        f"{count} job{'s' if count != 1 else ''} used every try and gave up in the last 24 hours."
    )
    return {
        "key": "dead_jobs", "label": "Jobs that gave up", "status": _status(count > 0), "summary": summary,
        "data": {"count": count, "by_kind": by_kind, "latest": [
            {"id": i, "kind": k, "firm_id": f, "firm": name,
             "error": observability.scrub_text(err.split("\n", 1)[0][:300]) if err else None,
             "at": at.isoformat() if at else None}
            for i, k, f, name, err, at in latest
        ]},
    }


def mail_check(db: Session, now: datetime | None = None) -> dict[str, Any]:
    from ..model_parts.mail import MailOutbox

    s = health_settings()
    now = now or datetime.now(UTC)
    rows = dict(db.execute(
        select(MailOutbox.status, func.count()).where(MailOutbox.created_at >= now - timedelta(hours=24))
        .group_by(MailOutbox.status)).all())
    attempted = sum(n for st, n in rows.items() if st not in ("queued", "suppressed"))
    failed = rows.get("failed", 0) + rows.get("bounced", 0)
    rate = failed / attempted if attempted else 0.0
    judged = attempted >= s.health_mail_min_count
    status = _status(judged and rate > s.health_mail_fail_warn, judged and rate > s.health_mail_fail_alert)
    if not attempted:
        summary = "No email went out in the last 24 hours."
    else:
        summary = f"{failed} of {attempted} emails in the last 24 hours failed or bounced ({rate:.1%})."
        if not judged:
            summary += " Too few to judge."
    return {
        "key": "mail", "label": "Email", "status": status, "summary": summary,
        "data": {"window_hours": 24, "attempted": attempted, "failed": failed, "rate": round(rate, 4),
                 "queued": rows.get("queued", 0), "by_status": rows},
    }


RTA_LOADED = ("processed", "partial")  # an upload that brought data in; failed, queued or stuck ones do not count


def rta_check(db: Session, now: datetime | None = None) -> dict[str, Any]:
    s = health_settings()
    now = now or datetime.now(UTC)
    cutoff = now - timedelta(days=s.health_rta_quiet_days)
    last = func.max(RtaUpload.uploaded_at).filter(RtaUpload.status.in_(RTA_LOADED)).label("last")
    last_failed = func.max(RtaUpload.uploaded_at).filter(RtaUpload.status == "failed").label("last_failed")
    rows = db.execute(
        select(Firm.id, Firm.name, Firm.slug, Firm.created_at, last, last_failed)
        .outerjoin(RtaUpload, RtaUpload.firm_id == Firm.id)
        .where(Firm.is_active.is_(True)).group_by(Firm.id).order_by(last.asc().nulls_first(), Firm.name)
    ).all()
    active = len(rows)
    quiet = [
        {"id": i, "name": n, "slug": slug, "created_at": c.isoformat() if c else None,
         "last_ingest_at": at.isoformat() if at else None,
         "days_since": (now - at).days if at else None,
         "last_failed_at": failed.isoformat() if failed else None}
        for i, n, slug, c, at, failed in rows if at is None or at < cutoff
    ]
    failing = sum(1 for *_, at, failed in rows if (at is None or at < cutoff) and failed is not None and failed >= cutoff)
    summary = (
        f"Every active firm loaded registrar files in the last {s.health_rta_quiet_days} days." if not quiet else
        f"{len(quiet)} of {active} active firm{'s' if active != 1 else ''} loaded no registrar file in "
        f"{s.health_rta_quiet_days} days."
        + (f" {failing} of them sent only files that failed." if failing else "")
    )
    return {"key": "rta", "label": "Registrar imports", "status": _status(bool(quiet)), "summary": summary,
            "data": {"quiet_days": s.health_rta_quiet_days, "active_firms": active, "firms": quiet}}


DEEP_CHECKS: list[tuple[str, str, Callable[[Session], dict[str, Any]]]] = [
    ("nav", "Fund prices (NAV)", nav_check),
    ("queue", "Job queue", queue_check),
    ("dead_jobs", "Jobs that gave up", dead_jobs_check),
    ("mail", "Email", mail_check),
    ("rta", "Registrar imports", rta_check),
]


def run_deep(db: Session) -> list[dict[str, Any]]:
    out = []
    for key, label, fn in DEEP_CHECKS:
        try:
            out.append(fn(db))
        except Exception:
            log.exception("Deep health check %s failed", key)
            db.rollback()
            out.append({"key": key, "label": label, "status": "fail", "summary": "Could not run this check; see the API log.", "data": {}})
    return out


def worst(statuses: list[str]) -> str:
    return "fail" if "fail" in statuses else "warn" if "warn" in statuses else "ok"


def _ago(seconds: int | None) -> str:
    if seconds is None:
        return "–"
    if seconds < 90:
        return f"{seconds} s"
    if seconds < 5400:
        return f"{round(seconds / 60)} min"
    return f"{round(seconds / 3600)} h"


# ---------------------------------------------------------------- routes

@router.get("/health/live")
def live():
    return {"ok": True, "status": "live"}


@router.get("/health/ready")
def ready():
    checks = ready_checks()
    ok = all(c["ok"] for c in checks)
    return JSONResponse({"ok": ok, "status": "ready" if ok else "not_ready", "checks": checks}, status_code=200 if ok else 503)


@router.get("/health/deep")
def deep(user: Owner):
    from ..db import SessionLocal

    ready = ready_checks(side_pool)
    database_up = ready[0]["ok"]
    checks: list[dict[str, Any]] = []
    if database_up:
        with SessionLocal(bind=deep_engine()) as db:
            checks = run_deep(db)
    statuses = [("warn" if c["warn"] else "ok") if c["ok"] else "fail" for c in ready] + [c["status"] for c in checks]
    return {
        "status": worst(statuses),
        "checked_at": datetime.now(UTC).isoformat(),
        "ready": ready,
        "checks": checks,
        "sentry": observability.sentry_enabled(),
    }


class SentryTestError(RuntimeError):
    """Raised on purpose by POST /health/sentry-test."""


@router.post("/health/sentry-test")
def sentry_test(user: Owner):
    if not observability.sentry_enabled():
        raise HTTPException(409, "Sentry is not set up. Set SENTRY_DSN on the API and restart it.")
    import sentry_sdk

    try:
        # made-up personal data, so the event in Sentry shows the scrubbing worked
        raise SentryTestError("Test error from the System page for PAN ABCDE1234F, account 123456789012, test@example.com")
    except SentryTestError as e:
        event_id = sentry_sdk.capture_exception(e)
    sentry_sdk.flush(timeout=3)
    return {"sent": True, "event_id": event_id}
