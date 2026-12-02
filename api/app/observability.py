"""Logs, slow queries and error reporting.

`install(app)` is called by app/main.py before any other middleware. It

- sets up logging: one line per record, as JSON when LOG_JSON=1 (production) or as readable text,
  each carrying the request's `request_id`, `user_id` and `firm_id`;
- logs every request once it is answered (logger `app.request`: method, path, status, duration_ms);
- logs any database statement slower than SLOW_QUERY_MS (500 ms) through SQLAlchemy events
  (logger `app.slow_query`; the SQL text only, never its parameters);
- turns on Sentry when SENTRY_DSN is set (FastAPI integration). Every event goes through
  `scrub_event` first, which removes PANs, account and phone numbers, email addresses, cookies,
  authorisation headers and anything named like a secret, and keeps only the user's id.

A process other than the API (the job worker, a CLI) calls `setup_process(engine)` for the same logs,
slow-query log and Sentry, names what it is working on with `log_context(job_id=…, firm_id=…)` and
sends exceptions it catches with `report_exception(exc)`. Code inside a request adds fields with `bind(…)`.
"""

from __future__ import annotations

import json
import logging
import re
import sys
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from functools import lru_cache
from typing import Any

from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import event
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send


class ObservabilitySettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    log_json: bool = False  # one JSON object per line; set 1 in production
    log_level: str = "INFO"
    log_requests: bool = True  # a line per answered request (health probes only at DEBUG)
    slow_query_ms: int = 500  # 0 switches the slow-query log off
    sentry_dsn: str = ""  # empty: Sentry off
    sentry_environment: str = "development"
    sentry_release: str = ""
    sentry_traces_sample_rate: float = 0.0


@lru_cache(maxsize=1)
def obs_settings() -> ObservabilitySettings:
    return ObservabilitySettings()


# ---------------------------------------------------------------- scrubbing

# Boundaries are letters and digits, not \b or \w, so a PAN or number joined by "_" (CAMS_ABCDE1234F_2024.pdf,
# acct_123456789012) is still found, and a number ending a sentence ("account 123456789012.") is too.
PAN = re.compile(r"(?<![A-Za-z0-9])[A-Za-z]{5}[0-9]{4}[A-Za-z](?![A-Za-z0-9])")
EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")
# bank accounts, cards, phone numbers: a run of 9 to 18 digits standing on its own (not the digits of a decimal)
LONG_NUMBER = re.compile(r"(?<![A-Za-z0-9.])\d{9,18}(?!\.?\d)(?![A-Za-z0-9])")
AADHAAR = re.compile(r"(?<![A-Za-z0-9])\d{4}[ -]\d{4}[ -]\d{4}(?![A-Za-z0-9])")
# Indian mobile numbers written with a country code or spaces: +91 98765 43210, 91-98765-43210, 98765 43210
MOBILE = re.compile(r"(?<![A-Za-z0-9.])(?:\+?91[ -]?)?[6-9]\d{4}[ -]?\d{5}(?!\.?\d)(?![A-Za-z0-9])")
COOKIE_PAIR = re.compile(r"\b(mfd_session|session|csrftoken|token)=[^;\s]+", re.I)

SECRET_KEY = re.compile(
    r"pass(word|wd|phrase|code)?|pwd|(?<![a-z])otp|totp|secret|token|api[_-]?key|private[_-]?key|authori[sz]ation"
    r"|cookie|csrf|captcha|cvv|mpin|^pin$|credential|signature|session",
    re.I,
)
PII_KEY = re.compile(
    r"(^|_)pan(_|$|no|number)|account[_-]?(no|num|number)$|acc(t)?[_-]?(no|num|number)|^iban$|aadhaa?r|bank[_-]?ac"
    r"|e-?mail|phone|mobile|^ip(_address)?$|x-forwarded-for|x-real-ip",
    re.I,
)
# structural Sentry fields that are ids, not user data
KEEP_KEYS = {"event_id", "trace_id", "span_id", "parent_span_id", "release", "dist", "sdk", "platform", "timestamp",
             "start_timestamp", "level", "logger", "environment", "server_name", "request_id", "firm_id", "user_id"}
REMOVED = "[removed]"


def scrub_text(text: str) -> str:
    """The text with PANs, email addresses, Aadhaar-like and long digit runs replaced."""
    text = PAN.sub("[PAN]", text)
    text = EMAIL.sub("[email]", text)
    text = AADHAAR.sub("[number]", text)
    text = MOBILE.sub("[number]", text)
    text = LONG_NUMBER.sub("[number]", text)
    return COOKIE_PAIR.sub(lambda m: f"{m.group(1)}=[removed]", text)


def scrub(value: Any, key: str | None = None, depth: int = 0) -> Any:
    """A copy of `value` (dicts, lists, strings) with personal data and secrets removed."""
    if key is not None and key not in KEEP_KEYS and (SECRET_KEY.search(key) or PII_KEY.search(key)):
        return None if value is None else REMOVED
    if depth > 12:
        return "…"
    if isinstance(value, dict):
        return {k: scrub(v, str(k), depth + 1) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [scrub(v, None, depth + 1) for v in value]
    if isinstance(value, str):
        return value if key in KEEP_KEYS else scrub_text(value)
    return value


def scrub_event(event: dict, hint: dict | None = None) -> dict:
    """Sentry's before_send: tag the request and firm, keep only the user's id, scrub the rest."""
    request = event.get("request")
    if isinstance(request, dict):
        request.pop("cookies", None)
        request.pop("env", None)  # REMOTE_ADDR and friends
        headers = request.get("headers")
        if isinstance(headers, dict):
            request["headers"] = {k: v for k, v in headers.items() if not (SECRET_KEY.search(k) or PII_KEY.search(k))}
        query = request.get("query_string")
        if isinstance(query, str):
            request["query_string"] = scrub_text(query)
    fields = context_fields()
    tags = event.setdefault("tags", {})
    if isinstance(tags, dict):
        for name in ("request_id", "firm_id", "job_id"):
            if fields.get(name) is not None:
                tags.setdefault(name, str(fields[name]))
    user = event.get("user") if isinstance(event.get("user"), dict) else {}
    user_id = user.get("id") or fields.get("user_id")
    event["user"] = {"id": str(user_id)} if user_id is not None else {}
    return scrub(event)


def scrub_breadcrumb(crumb: dict, hint: dict | None = None) -> dict:
    return scrub(crumb)


# ---------------------------------------------------------------- request context

_ctx: ContextVar[dict | None] = ContextVar("mfd_log_context", default=None)
_FIRMS: dict[int, tuple[float, int | None]] = {}  # user id -> (looked up at, firm id)
_FIRM_TTL = 600.0
_FIRM_CACHE_MAX = 20_000


def bind(**fields: Any) -> None:
    """Add fields (firm_id=…, job_id=…) to every log line for the rest of this request or task."""
    holder = _ctx.get()
    if holder is None:
        _ctx.set(dict(fields))
    else:
        holder.update(fields)


@contextmanager
def log_context(**fields: Any) -> Iterator[dict]:
    """Log lines inside carry these fields, e.g. `with log_context(job_id=job.id, firm_id=job.firm_id):`."""
    holder = {**(_ctx.get() or {}), **fields}
    token = _ctx.set(holder)
    try:
        yield holder
    finally:
        _ctx.reset(token)


def _cached_firm(user_id: int | None) -> tuple[bool, int | None]:
    if user_id is None:
        return False, None
    hit = _FIRMS.get(user_id)
    if hit and time.monotonic() - hit[0] < _FIRM_TTL:
        return True, hit[1]
    return False, None


def remember_firm(user_id: int, firm_id: int | None) -> None:
    if len(_FIRMS) >= _FIRM_CACHE_MAX:
        _FIRMS.clear()
    _FIRMS[user_id] = (time.monotonic(), firm_id)


def _lookup_firm(user_id: int) -> int | None:
    from sqlalchemy import select

    from .db import SessionLocal
    from .models import User

    try:
        with SessionLocal() as db:
            firm_id = db.scalar(select(User.firm_id).where(User.id == user_id))
    except Exception:
        return None
    remember_firm(user_id, firm_id)
    return firm_id


def context_fields() -> dict[str, Any]:
    """request_id, user_id and firm_id (and anything bound) for the code running now."""
    holder = _ctx.get()
    if not holder:
        return {}
    state = holder.get("_state") or {}
    out = {k: v for k, v in holder.items() if not k.startswith("_")}
    for name in ("request_id", "user_id", "firm_id"):
        if state.get(name) is not None:
            out[name] = state[name]
    if out.get("firm_id") is None and out.get("user_id") is not None:
        known, firm_id = _cached_firm(out["user_id"])
        if known:
            out["firm_id"] = firm_id
    return out


# ---------------------------------------------------------------- logging

_STANDARD = set(logging.LogRecord("", 0, "", 0, "", (), None).__dict__) | {"message", "asctime", "taskName"}
_CONTEXT = ("request_id", "user_id", "firm_id")


class ContextFilter(logging.Filter):
    """Puts request_id, user_id and firm_id (or None) on every record."""

    def filter(self, record: logging.LogRecord) -> bool:
        fields = context_fields()
        for name in _CONTEXT:
            if getattr(record, name, None) is None:
                setattr(record, name, fields.get(name))
        extra = {k: v for k, v in fields.items() if k not in _CONTEXT}
        if extra:
            record.context = extra
        return True


class JsonFormatter(logging.Formatter):
    """One JSON object per line: ts, level, logger, message, request_id, user_id, firm_id, extras."""

    def format(self, record: logging.LogRecord) -> str:
        out: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "message": scrub_text(record.getMessage()),
        }
        for name in _CONTEXT:
            out[name] = getattr(record, name, None)
        for key, value in record.__dict__.items():
            if key not in _STANDARD and key not in out and not key.startswith("_"):
                out[key] = value
        if record.exc_info:
            out["exc"] = scrub_text(self.formatException(record.exc_info))
        return json.dumps(scrub(out), default=str, ensure_ascii=False)


class TextFormatter(logging.Formatter):
    def __init__(self) -> None:
        super().__init__("%(asctime)s %(levelname)-7s %(name)s [req=%(request_id)s user=%(user_id)s firm=%(firm_id)s] %(message)s")

    def format(self, record: logging.LogRecord) -> str:
        for name in _CONTEXT:
            if not hasattr(record, name):
                setattr(record, name, None)
        return scrub_text(super().format(record))


def configure_logging(s: ObservabilitySettings | None = None) -> logging.Handler:
    """Install (or replace) our handler on the root logger. With LOG_JSON, uvicorn's own lines go out as JSON too."""
    s = s or obs_settings()
    formatter: logging.Formatter = JsonFormatter() if s.log_json else TextFormatter()
    root = logging.getLogger()
    for h in list(root.handlers):
        if getattr(h, "_mfd", False):
            root.removeHandler(h)
    handler = logging.StreamHandler(sys.stderr)
    handler._mfd = True  # type: ignore[attr-defined]
    handler.setFormatter(formatter)
    handler.addFilter(ContextFilter())
    root.addHandler(handler)
    root.setLevel(s.log_level.upper())
    if s.log_json:
        for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
            for h in logging.getLogger(name).handlers:
                h.setFormatter(formatter)
                if not any(isinstance(f, ContextFilter) for f in h.filters):
                    h.addFilter(ContextFilter())
    return handler


# ---------------------------------------------------------------- slow queries

slow_log = logging.getLogger("app.slow_query")


def install_slow_query_log(engine, threshold_ms: int | None = None) -> None:
    """Log statements on `engine` that take `threshold_ms` or longer (SQL text only, no parameters)."""
    threshold = obs_settings().slow_query_ms if threshold_ms is None else threshold_ms
    if threshold <= 0 or getattr(engine, "_mfd_slow_log", False):
        return
    engine._mfd_slow_log = True

    def before(conn, cursor, statement, parameters, context, executemany):
        if context is not None:
            context._mfd_started = time.perf_counter()

    def after(conn, cursor, statement, parameters, context, executemany):
        started = getattr(context, "_mfd_started", None)
        if started is None:
            return
        ms = (time.perf_counter() - started) * 1000
        if ms >= threshold:
            sql = " ".join(statement.split())
            slow_log.warning(
                "Slow query: %d ms: %s", round(ms), sql[:300],
                extra={"duration_ms": round(ms, 1), "statement": sql[:2000], "executemany": bool(executemany)},
            )

    event.listen(engine, "before_cursor_execute", before)
    event.listen(engine, "after_cursor_execute", after)


# ---------------------------------------------------------------- Sentry

_sentry_on = False


def sentry_enabled() -> bool:
    return _sentry_on


def init_sentry(dsn: str | None = None, *, transport: Any = None, environment: str | None = None,
                release: str | None = None, traces_sample_rate: float | None = None) -> bool:
    """Start Sentry when a DSN is given (or SENTRY_DSN is set). `transport` replaces the network one (tests)."""
    global _sentry_on
    s = obs_settings()
    dsn = dsn if dsn is not None else s.sentry_dsn
    if not dsn:
        return False
    try:
        import sentry_sdk
        from sentry_sdk.integrations.fastapi import FastApiIntegration
        from sentry_sdk.integrations import logging as sentry_logging
        from sentry_sdk.integrations.logging import LoggingIntegration
        from sentry_sdk.integrations.starlette import StarletteIntegration
    except ImportError:
        logging.getLogger("app.observability").warning("SENTRY_DSN is set but sentry-sdk is not installed")
        return False
    options: dict[str, Any] = {
        "dsn": dsn,
        "environment": environment or s.sentry_environment,
        "release": release or s.sentry_release or None,
        "traces_sample_rate": s.sentry_traces_sample_rate if traces_sample_rate is None else traces_sample_rate,
        "before_send": scrub_event,
        "before_breadcrumb": scrub_breadcrumb,
        # ERROR log records become events (sentry-sdk 3 sends none by default), INFO and up become breadcrumbs.
        # A failed health check or a job that failed is logged and caught, so this is how they reach Sentry.
        "integrations": [StarletteIntegration(), FastApiIntegration(),
                         LoggingIntegration(level=logging.INFO, event_level=logging.ERROR)],
        "max_request_body_size": "never",  # request bodies carry PANs and bank details
    }
    import inspect

    from sentry_sdk.consts import ClientConstructor

    if "data_collection" in inspect.signature(ClientConstructor.__init__).parameters:  # sentry-sdk 3
        # Local variables in stack frames are off: they hold investor names, addresses, folios and whole
        # registrar rows, which the text patterns cannot tell apart. Key-value data is "off", not False:
        # sentry-sdk 3 reads False as "use the default denylist" and would still collect cookies.
        options["data_collection"] = {
            "user_info": False,
            "cookies": {"mode": "off"},
            "url_query_params": {"mode": "off"},
            "http_bodies": [],
            "database_query_data": False,
            "stack_frame_variables": False,
        }
    else:  # sentry-sdk 2
        options["send_default_pii"] = False
        options["include_local_variables"] = False
    if transport is not None:
        options["transport"] = transport
    sentry_sdk.init(**options)
    # the request line of a 5xx is logged at ERROR; the exception itself is already an event.
    # sentry-sdk 3 calls this ignore_logger_for_events (its ignore_logger is for Sentry Logs); 2 calls it ignore_logger.
    (getattr(sentry_logging, "ignore_logger_for_events", None) or sentry_logging.ignore_logger)(request_log.name)
    _sentry_on = True
    return True


def report_exception(exc: BaseException) -> str | None:
    """Send a caught exception to Sentry (scrubbed, tagged with the log context); None while Sentry is off."""
    if not _sentry_on:
        return None
    try:
        import sentry_sdk

        fields = context_fields()
        with sentry_sdk.new_scope() as scope:
            for name in ("request_id", "firm_id", "job_id"):
                if fields.get(name) is not None:
                    scope.set_tag(name, str(fields[name]))
            return sentry_sdk.capture_exception(exc)
    except Exception:  # pragma: no cover - reporting must never break the caller
        return None


def stop_sentry() -> None:
    """Turn Sentry off again (tests)."""
    global _sentry_on
    if _sentry_on:
        import sentry_sdk

        sentry_sdk.flush(timeout=2)
        sentry_sdk.init(dsn=None)
    _sentry_on = False


def _sentry_tags(fields: dict[str, Any]) -> None:
    if not _sentry_on:
        return
    try:
        import sentry_sdk

        for name in ("request_id", "firm_id"):
            if fields.get(name) is not None:
                sentry_sdk.set_tag(name, str(fields[name]))
        if fields.get("user_id") is not None:
            sentry_sdk.set_user({"id": str(fields["user_id"])})
    except Exception:  # pragma: no cover
        pass


# ---------------------------------------------------------------- middleware

request_log = logging.getLogger("app.request")
REQUEST_ID = re.compile(r"^[A-Za-z0-9._:-]{1,64}$")
QUIET_PATHS = ("/api/health/live", "/api/health/ready", "/api/health")


class ObservabilityMiddleware:
    """Sets the log context for the request and writes one line when it is answered."""

    def __init__(self, app: ASGIApp, log_requests: bool = True) -> None:
        self.app = app
        self.log_requests = log_requests

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        state = scope.setdefault("state", {})
        rid = state.get("request_id")
        if not rid:
            given = Headers(scope=scope).get("x-request-id", "").strip()
            rid = given if REQUEST_ID.match(given) else uuid.uuid4().hex
            state["request_id"] = rid
        holder: dict[str, Any] = {"request_id": rid, "_state": state}
        token = _ctx.set(holder)
        started = time.perf_counter()
        status = 500

        async def send_tagged(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                headers = MutableHeaders(scope=message)
                if "x-request-id" not in headers:
                    headers["X-Request-ID"] = rid
            await send(message)

        try:
            await self.app(scope, receive, send_tagged)
        except Exception:
            status = 500
            raise
        finally:
            try:
                await self._finish(scope, state, status, started)
            finally:
                _ctx.reset(token)

    async def _finish(self, scope: Scope, state: dict, status: int, started: float) -> None:
        user_id = state.get("user_id")
        if state.get("firm_id") is None and isinstance(user_id, int):
            known, firm_id = _cached_firm(user_id)
            if not known:
                firm_id = await run_in_threadpool(_lookup_firm, user_id)
            if firm_id is not None:
                bind(firm_id=firm_id)
        fields = context_fields()
        _sentry_tags(fields)
        if not self.log_requests:
            return
        path = scope.get("path", "")
        ms = round((time.perf_counter() - started) * 1000, 1)
        level = logging.DEBUG if path in QUIET_PATHS and status < 500 else (logging.ERROR if status >= 500 else logging.INFO)
        request_log.log(
            level, "%s %s %s %s ms", scope.get("method"), path, status, ms,
            extra={"method": scope.get("method"), "path": path, "status": status, "duration_ms": ms},
        )


def setup_process(*engines) -> None:
    """Logs, the slow-query log and Sentry for a process that is not the API: the job worker, a CLI.

    The slow-query log goes on app.db's engine and on each engine given (the worker builds its own).
    Wrap each unit of work in `log_context(job_id=…, firm_id=…)` and pass a caught exception to
    `report_exception` so it reaches Sentry with those tags.
    """
    s = obs_settings()
    configure_logging(s)
    from .db import engine

    for e in (engine, *engines):
        install_slow_query_log(e, s.slow_query_ms)
    init_sentry()


def install(app) -> None:
    setup_process()
    app.add_middleware(ObservabilityMiddleware, log_requests=obs_settings().log_requests)
