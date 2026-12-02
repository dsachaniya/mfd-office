"""The worker process: `python -m app.jobs.worker --concurrency 4`.

Each of the N threads claims a job, runs its handler in a fresh database session,
and marks it done or failed. A heartbeat thread renews the lease of every running
job and puts back jobs whose worker died. A scheduler thread takes part in the
leader election (see scheduler.py) unless --no-scheduler is given. The process
has its own connection pool, sized for N runners plus the heartbeat and the
scheduler, so a large --concurrency never waits on the API's pool.

A job that runs past its time limit, or is cancelled while it runs, is told to
stop through `ctx.check()`. The worker keeps the job, and keeps renewing its
lease, until the handler has really returned: only then is the job recorded as
failed ("timed out") or let go as cancelled, so no other worker can start it
while the first copy still runs. Python cannot kill a thread, so a handler that
has not stopped JOBS_STOP_GRACE_SECONDS after being told makes the whole process
exit (code 75, after handing back its other jobs); the supervisor restarts it.

SIGTERM or Ctrl-C: no new jobs are taken, running ones get JOBS_GRACE_SECONDS to
finish, and any still running after that are handed back to the queue before
the process exits. If the process is killed outright, its leases run out and
another worker takes the jobs again.
"""

from __future__ import annotations

import argparse
import logging
import os
import signal
import socket
import threading
import time
import traceback
from collections.abc import Callable
from dataclasses import dataclass

from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from .. import observability
from ..config import settings
from . import queue, registry
from .registry import Fatal, JobContext
from .scheduler import Leader
from .settings import job_settings

log = logging.getLogger("app.jobs.worker")

STUCK_EXIT_CODE = 75  # EX_TEMPFAIL: a handler would not stop; restart the process


@dataclass
class Running:
    ctx: JobContext
    worker_id: str
    started: float
    timeout: int
    why: str | None = None  # timeout | cancelled | lost | shutdown, once the handler was told to stop
    stop_at: float | None = None


class Worker:
    def __init__(
        self,
        concurrency: int | None = None,
        kinds: list[str] | None = None,
        lease_seconds: int | None = None,
        poll_seconds: float | None = None,
        grace_seconds: float | None = None,
        name: str | None = None,
        scheduler: bool = True,
        burst: bool = False,
        session_factory: Callable[[], Session] | None = None,
        stop_grace_seconds: float | None = None,
        exit_process: Callable[[int], object] = os._exit,
    ):
        self.concurrency = max(1, concurrency or job_settings.worker_concurrency)
        self.kinds = kinds  # None: every registered kind
        self.lease = lease_seconds or job_settings.lease_seconds
        self.poll = poll_seconds if poll_seconds is not None else job_settings.poll_seconds
        self.grace = grace_seconds if grace_seconds is not None else job_settings.grace_seconds
        self.stop_grace = stop_grace_seconds if stop_grace_seconds is not None else job_settings.stop_grace_seconds
        self.exit_process = exit_process
        self.name = name or f"{socket.gethostname()}:{os.getpid()}"
        self.burst = burst  # stop once nothing is ready (for one-off runs and tests)
        self._engine = None
        if session_factory is None:
            # one connection per runner, plus heartbeat, recovery and scheduler ticks; the
            # scheduler's lock has a connection of its own outside this pool
            self._engine = create_engine(settings.database_url, pool_pre_ping=True,
                                         pool_size=self.concurrency + 2, max_overflow=4)
            session_factory = sessionmaker(self._engine, expire_on_commit=False)
        self.session_factory = session_factory
        self.stopping = threading.Event()
        self.idle = threading.Event()
        self.running: dict[int, Running] = {}
        self._lock = threading.Lock()
        self._threads: list[threading.Thread] = []
        self._beat: threading.Thread | None = None
        self.leader = Leader(self.stopping, session_factory=session_factory) if scheduler else None
        self._idle_count = 0

    # ------------------------------------------------------------ lifecycle

    def start(self) -> Worker:
        registry.load()
        if self.kinds is None:
            self.kinds = registry.kinds()
        for i in range(self.concurrency):
            t = threading.Thread(target=self._loop, args=(f"{self.name}:{i}",), name=f"job-runner-{i}", daemon=True)
            t.start()
            self._threads.append(t)
        self._beat = threading.Thread(target=self._heartbeat_loop, name="job-heartbeat", daemon=True)
        self._beat.start()
        if self.leader:
            t = threading.Thread(target=self.leader.run, name="job-scheduler", daemon=True)
            t.start()
        log.info("worker %s: %d thread(s), kinds: %s", self.name, self.concurrency, ", ".join(self.kinds) or "none")
        return self

    def stop(self) -> None:
        self.stopping.set()

    def join(self, timeout: float | None = None) -> bool:
        """Wait for the runner threads; True when they all finished in time."""
        deadline = None if timeout is None else time.monotonic() + timeout
        for t in self._threads:
            t.join(None if deadline is None else max(0.0, deadline - time.monotonic()))
        return not any(t.is_alive() for t in self._threads)

    def shutdown(self) -> bool:
        """Stop taking jobs, let running ones finish within the grace time, hand back the rest."""
        self.stop()
        finished = self.join(self.grace)
        if not finished:
            with self._lock:
                left = list(self.running.items())
            for job_id, run in left:
                timed_out = run.why == "timeout"
                self._request_stop(run, "shutdown", "The worker shut down")
                try:
                    self._let_go(job_id, run, timed_out, "Handed back when the worker shut down")
                    log.warning("worker %s: job %d handed back unfinished", self.name, job_id)
                except Exception:
                    log.exception("worker %s: could not hand back job %d; its lease will run out", self.name, job_id)
        if self._beat:
            self._beat.join(2)
        if self._engine is not None:
            self._engine.dispose()
        return finished

    # ------------------------------------------------------------ runners

    def _loop(self, worker_id: str) -> None:
        while not self.stopping.is_set():
            try:
                with self.session_factory() as db:
                    job = queue.claim(db, worker_id, self.kinds, self.lease)
            except Exception:
                log.exception("worker %s: could not claim", worker_id)
                self.stopping.wait(max(self.poll, 1.0))
                continue
            if job is None:
                if self.burst:
                    with self._lock:
                        self._idle_count += 1
                        if self._idle_count >= self.concurrency and not self.running:
                            self.idle.set()
                            self.stopping.set()
                    if self.stopping.is_set():
                        return
                self.stopping.wait(self.poll)
                continue
            with self._lock:
                self._idle_count = 0
            try:
                self.execute(job, worker_id)
            except Exception:  # e.g. the database went away while recording the outcome
                log.exception("worker %s: job %d: could not record how it ended; its lease will run out",
                              worker_id, job.id)
                self.stopping.wait(1)

    def execute(self, job, worker_id: str) -> None:
        spec = registry.get(job.kind)
        db = self.session_factory()
        ctx = JobContext(job_id=job.id, kind=job.kind, firm_id=job.firm_id, payload=dict(job.payload or {}),
                         attempt=job.attempts, db=db)
        timeout = (spec.timeout if spec and spec.timeout else None) or job_settings.timeout_seconds
        run = Running(ctx, worker_id, time.monotonic(), timeout)
        with self._lock:
            self.running[job.id] = run
        with observability.log_context(request_id=f"job-{job.id}", job_id=job.id, firm_id=job.firm_id,
                                       job_kind=job.kind):
            self._execute(job, worker_id, spec, db, ctx, run)

    def _execute(self, job, worker_id, spec, db, ctx, run) -> None:
        try:
            error, fatal, result = None, False, None
            try:
                if spec is None:
                    raise Fatal(f"No handler for job kind {job.kind!r}")
                result = spec.fn(ctx)
            except Fatal as exc:
                error, fatal = str(exc) or "Failed", True
            except Exception as exc:
                observability.report_exception(exc)  # a no-op while Sentry is off
                detail = "".join(traceback.format_exception_only(type(exc), exc)).strip()
                tail = "".join(traceback.format_tb(exc.__traceback__)[-3:])
                error = f"{detail}\n\n{tail}"

            if ctx.stop.is_set():
                # timed out, cancelled, taken over or handed back meanwhile: drop the work, and
                # only now (the handler has stopped) record it, so nobody else ran it alongside
                self._rollback(db)
                if run.why in ("timeout", "cancelled"):
                    self._let_go(job.id, run, run.why == "timeout")
                return
            if error is None:
                if queue.mark_succeeded(db, job.id, worker_id, result):
                    db.commit()
                else:
                    db.rollback()
                return
            self._rollback(db)
            try:
                status = queue.mark_failed(db, job.id, worker_id, error, fatal=fatal)
                log.warning("job %d (%s) failed, now %s: %s", job.id, job.kind, status, error.split("\n", 1)[0])
            except Exception:
                log.exception("job %d (%s): could not record the failure; its lease will run out", job.id, job.kind)
        finally:
            with self._lock:
                self.running.pop(job.id, None)
            db.close()

    @staticmethod
    def _rollback(db: Session) -> None:
        try:
            db.rollback()
        except Exception:
            log.exception("could not roll back a job's session")

    def _let_go(self, job_id: int, run: Running, timed_out: bool, handback: str | None = None) -> None:
        """Record a stopped job: failed when it timed out, let go when it was cancelled,
        or handed back to the queue (`handback`) when the worker is shutting down."""
        with self.session_factory() as db:
            if timed_out:
                queue.mark_failed(db, job_id, run.worker_id, run.ctx.stop_reason or "Timed out")
            elif handback:
                queue.release(db, job_id, run.worker_id, handback)
            queue.finish_cancelled(db, job_id, run.worker_id)

    # ------------------------------------------------------------ heartbeat

    def _heartbeat_loop(self) -> None:
        every = max(self.lease / 3, 0.2)
        last_recover = 0.0
        while True:
            done = self.stopping.is_set() and not any(t.is_alive() for t in self._threads)
            try:
                self.beat()
                if time.monotonic() - last_recover >= self.lease / 2 and not self.stopping.is_set():
                    with self.session_factory() as db:
                        if n := queue.recover_stale(db):
                            log.warning("worker %s: put back %d job(s) left by a stopped worker", self.name, n)
                    last_recover = time.monotonic()
            except Exception:
                log.exception("worker %s: heartbeat failed", self.name)
            if done:
                return
            time.sleep(every)

    def _request_stop(self, run: Running, why: str, reason: str) -> None:
        with self._lock:
            if run.why is not None:
                return
            run.why, run.stop_at = why, time.monotonic()
            run.ctx.stop_reason = reason
            run.ctx.stop.set()

    def beat(self) -> None:
        """Renew every running job's lease (also while a stopped handler winds down),
        tell handlers past their time or cancelled to stop, and exit the process when
        one has not stopped within the stop grace time."""
        with self._lock:
            runs = list(self.running.items())
        for job_id, run in runs:
            try:
                if run.why is None and time.monotonic() - run.started > run.timeout:
                    self._request_stop(run, "timeout", f"Stopped after running longer than {run.timeout} seconds")
                    log.warning("job %d: %s", job_id, run.ctx.stop_reason)
                if run.why in (None, "timeout", "cancelled"):
                    with self.session_factory() as db:
                        status = queue.heartbeat(db, job_id, run.worker_id, self.lease)
                    if status is None:
                        self._request_stop(run, "lost", "The job was taken over by another worker")
                    elif status == "cancelled":
                        self._request_stop(run, "cancelled", "The job was cancelled")
            except Exception:
                log.exception("worker %s: heartbeat for job %d failed", self.name, job_id)
            if (run.why not in (None, "shutdown") and run.stop_at is not None
                    and time.monotonic() - run.stop_at > self.stop_grace and job_id in self.running):
                self.give_up(job_id, run)
                return

    def give_up(self, job_id: int, run: Running) -> None:
        """A handler ignored the request to stop: record it, hand back every other
        running job, and end the process so the work really stops."""
        log.critical("job %d (%s): its handler has not stopped %.0f s after being told (%s); exiting",
                     job_id, run.ctx.kind, self.stop_grace, run.ctx.stop_reason)
        self.stopping.set()
        with self._lock:
            others = [(i, r) for i, r in self.running.items() if i != job_id]
        try:
            if run.why == "timeout":
                run.ctx.stop_reason = f"{run.ctx.stop_reason}. Its handler did not stop, so the worker restarted"
            if run.why in ("timeout", "cancelled"):
                self._let_go(job_id, run, run.why == "timeout")
            for other_id, other in others:
                timed_out = other.why == "timeout"
                self._request_stop(other, "shutdown", "The worker restarted")
                self._let_go(other_id, other, timed_out, "Handed back when the worker restarted")
        except Exception:
            log.exception("worker %s: could not record every job before exiting; their leases will run out", self.name)
        logging.shutdown()
        self.exit_process(STUCK_EXIT_CODE)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.jobs.worker", description="Run background jobs.")
    parser.add_argument("--concurrency", type=int, default=None, help="jobs run at once (JOBS_WORKER_CONCURRENCY)")
    parser.add_argument("--kinds", default=None, help="comma-separated job kinds to take (default: all)")
    parser.add_argument("--lease", type=int, default=None, help="lease seconds (JOBS_LEASE_SECONDS)")
    parser.add_argument("--poll", type=float, default=None, help="idle wait in seconds (JOBS_POLL_SECONDS)")
    parser.add_argument("--grace", type=float, default=None, help="seconds to let jobs finish on SIGTERM")
    parser.add_argument("--no-scheduler", action="store_true", help="do not take part in running schedules")
    parser.add_argument("--burst", action="store_true", help="exit once no job is ready")
    args = parser.parse_args(argv)
    if args.concurrency is not None and args.concurrency < 1:
        parser.error("--concurrency must be at least 1")

    kinds = [k.strip() for k in args.kinds.split(",") if k.strip()] if args.kinds else None
    worker = Worker(concurrency=args.concurrency, kinds=kinds, lease_seconds=args.lease, poll_seconds=args.poll,
                    grace_seconds=args.grace, scheduler=not args.no_scheduler, burst=args.burst)
    # logs (JSON in production), the slow-query log on the worker's own engine, and Sentry
    observability.setup_process(*([worker._engine] if worker._engine is not None else []))

    def on_signal(signum, _frame):
        log.info("worker %s: %s received, finishing running jobs", worker.name, signal.Signals(signum).name)
        worker.stop()

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    worker.start()
    while not worker.stopping.wait(0.5):
        pass
    clean = worker.shutdown()
    log.info("worker %s: stopped%s", worker.name, "" if clean else " (some jobs were handed back)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
