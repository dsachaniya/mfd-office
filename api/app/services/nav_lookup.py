"""NAVs on past dates, from nav_history, and asking for history that is missing.

A value on a past date uses the scheme's NAV on that date or, when there is none (a holiday, a
weekend), the nearest one before it. When the nearest NAV is more than `stale_days` older than the
date, or there is none at all, the value is provisional: the caller shows it as such, falls back on
the best NAV it has, and `request_backfill` queues a download of the scheme's history (the
`rta.nav_history` job, mfapi.in through services/amfi.backfill_history), at most once per scheme
per `backfill_cooldown_minutes` in this process.
"""

from __future__ import annotations

import bisect
import hashlib
import logging
import threading
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal

from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.orm import Session

from ..models import NavHistory

log = logging.getLogger(__name__)
NAV_JOB_KIND = "rta.nav_history"  # services/rta/pipeline.NAV_KIND (not imported: it imports this module's users)


class ValuationSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_prefix="VALUATION_", extra="ignore")

    stale_nav_days: int = 7  # a NAV older than this (before the date asked for) makes the value provisional
    backfill_on_read: bool = True  # queue a NAV history download when a value is provisional
    backfill_cooldown_minutes: int = 360  # ask again for the same scheme no sooner than this


valuation_settings = ValuationSettings()

_asked: dict[int, float] = {}
_asked_lock = threading.Lock()


def navs_on(db: Session, scheme_ids: Iterable[int], as_on: date) -> dict[int, tuple[Decimal, date]]:
    """The NAV on `as_on`, or the nearest one before it, per scheme: {scheme_id: (nav, its date)}."""
    ids = sorted(set(scheme_ids))
    if not ids:
        return {}
    rows = db.execute(
        select(NavHistory.scheme_id, NavHistory.nav, NavHistory.date)
        .where(NavHistory.scheme_id.in_(ids), NavHistory.date <= as_on)
        .ext(distinct_on(NavHistory.scheme_id))
        .order_by(NavHistory.scheme_id, NavHistory.date.desc())
    )
    return {sid: (nav, d) for sid, nav, d in rows}


def is_fresh(nav_date: date | None, as_on: date, stale_days: int | None = None) -> bool:
    """A NAV dated `nav_date` is good enough for a value on `as_on`."""
    if nav_date is None:
        return False
    days = valuation_settings.stale_nav_days if stale_days is None else stale_days
    return as_on - nav_date <= timedelta(days=days)


@dataclass
class Series:
    """One scheme's NAVs, oldest first, for finding the nearest NAV on or before many dates."""

    dates: list[date] = field(default_factory=list)
    navs: list[Decimal] = field(default_factory=list)

    def on(self, day: date) -> tuple[Decimal, date] | None:
        k = bisect.bisect_right(self.dates, day)
        return (self.navs[k - 1], self.dates[k - 1]) if k else None


def series(db: Session, scheme_ids: Iterable[int], start: date, end: date | None = None) -> dict[int, Series]:
    """NAVs from `start` to `end` per scheme, plus the nearest one before `start`, so `Series.on`
    answers for every date from `start` on."""
    ids = sorted(set(scheme_ids))
    out: dict[int, Series] = {sid: Series() for sid in ids}
    if not ids:
        return out
    for sid, (nav, d) in navs_on(db, ids, start - timedelta(days=1)).items():
        out[sid].dates.append(d)
        out[sid].navs.append(nav)
    q = (select(NavHistory.scheme_id, NavHistory.date, NavHistory.nav)
         .where(NavHistory.scheme_id.in_(ids), NavHistory.date >= start).order_by(NavHistory.scheme_id, NavHistory.date))
    if end is not None:
        q = q.where(NavHistory.date <= end)
    for sid, d, nav in db.execute(q):
        out[sid].dates.append(d)
        out[sid].navs.append(nav)
    return out


def request_backfill(db: Session, scheme_ids: Iterable[int], reason: str = "valuation") -> int | None:
    """Queue a NAV history download for schemes whose history is missing. Runs in a session of its
    own, so the caller's transaction is untouched; never raises. Returns the job id, or None when
    nothing was queued (switched off, asked recently, or the job system is not available)."""
    if not valuation_settings.backfill_on_read:
        return None
    now = time.monotonic()
    cooldown = valuation_settings.backfill_cooldown_minutes * 60
    with _asked_lock:
        ids = sorted({int(s) for s in scheme_ids if s is not None and now - _asked.get(int(s), -1e18) >= cooldown})
        for sid in ids:
            _asked[sid] = now
    if not ids:
        return None
    try:
        from ..jobs import registry
        from ..jobs.queue import enqueue

        if not registry.has(NAV_JOB_KIND):
            return None
        key = "nav-gap:" + hashlib.sha1(",".join(map(str, ids)).encode()).hexdigest()[:24]
        with Session(bind=db.get_bind()) as own:
            job = enqueue(own, NAV_JOB_KIND, {"scheme_ids": ids, "reason": reason}, dedupe_key=key)
            own.commit()
            return job.id
    except Exception as exc:  # noqa: BLE001  (a read must never fail because history could not be asked for)
        log.warning("NAV history request for %s failed: %s", ids, exc)
        with _asked_lock:
            for sid in ids:
                _asked.pop(sid, None)
        return None


def forget_requests() -> None:
    """For tests: forget which schemes were asked for."""
    with _asked_lock:
        _asked.clear()


__all__ = ["Series", "ValuationSettings", "forget_requests", "is_fresh", "navs_on", "request_backfill", "series",
           "valuation_settings"]
