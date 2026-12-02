"""Job kinds and the functions that run them.

    from app.jobs.registry import JobContext, handler

    @handler("rta.import", timeout=1200)
    def run_import(ctx: JobContext) -> dict:
        ...  # use ctx.db, ctx.payload, ctx.firm_id; call ctx.check() between steps
        return {"rows": 120}

Put the module in app/jobs/handlers/; every module there is imported on first use,
so the API (to check a kind when enqueueing) and the worker both see it.

A handler may run more than once for the same job (a retry, or a worker that died
mid-way), so make it safe to repeat. Whatever it returns must be JSON-friendly
(dates and Decimals are converted). The worker commits `ctx.db` together with
marking the job done; if the job was cancelled or timed out meanwhile, that
session is rolled back instead (work the handler committed itself stays).
Raise `Fatal` to stop at once without the remaining retries.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy.orm import Session


class Fatal(Exception):
    """A failure that retrying will not fix: the job goes straight to dead."""


class Stopped(Exception):
    """Raised by `JobContext.check()` once the job was cancelled, timed out or lost its lease."""


@dataclass
class JobContext:
    job_id: int
    kind: str
    firm_id: int | None
    payload: dict
    attempt: int
    db: Session
    stop: threading.Event = field(default_factory=threading.Event)
    stop_reason: str | None = None

    def check(self) -> None:
        """Call between steps of long work; raises Stopped when the job should end."""
        if self.stop.is_set():
            raise Stopped(self.stop_reason or "Stopped")


@dataclass(frozen=True)
class Handler:
    kind: str
    fn: Callable[[JobContext], Any]
    timeout: int | None  # seconds; None uses JOBS_TIMEOUT_SECONDS
    max_attempts: int | None  # default for enqueue when the caller gives none


_handlers: dict[str, Handler] = {}
_loaded = False
_lock = threading.Lock()


def handler(kind: str, *, timeout: int | None = None, max_attempts: int | None = None):
    """Register `fn` as the code that runs jobs of `kind`."""

    def wrap(fn: Callable[[JobContext], Any]):
        existing = _handlers.get(kind)
        if existing and existing.fn.__qualname__ != fn.__qualname__:
            raise ValueError(f"Job kind {kind!r} already has a handler ({existing.fn.__module__})")
        _handlers[kind] = Handler(kind, fn, timeout, max_attempts)
        return fn

    return wrap


def load() -> None:
    """Import every module in app/jobs/handlers once."""
    global _loaded
    if _loaded:
        return
    with _lock:
        if not _loaded:
            from . import handlers  # noqa: F401  (its __init__ imports each module)

            _loaded = True


def get(kind: str) -> Handler | None:
    load()
    return _handlers.get(kind)


def has(kind: str) -> bool:
    return get(kind) is not None


def kinds() -> list[str]:
    load()
    return sorted(_handlers)


def unregister(kind: str) -> None:
    """For tests that register throwaway kinds."""
    _handlers.pop(kind, None)
