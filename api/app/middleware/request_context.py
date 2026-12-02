"""Request context and the automatic audit record.

For every HTTP request this sets, on request.state:
- request_id: the caller's X-Request-ID when it looks sane, else a new one (sent back as X-Request-ID);
- client_ip: the real client address, read through trusted proxies only (AUDIT_TRUSTED_PROXIES);
- user_id: the user named by the session cookie (not yet checked: deps.current_user still decides);
- audit: the app.audit.RequestContext that audit.record() and audit.label() use.

Then every POST, PUT, PATCH and DELETE under /api is written to audit_events once
the answer has gone out, whether it succeeded or failed, unless the endpoint
recorded its own event with audit.record() and succeeded. The POSTs that only read
(access.READ_POSTS) are not written here; in a support session
services/impersonation.enforce records them as `support.view`, like every other look. Sign-ins (auth.login*)
are always written, even when the endpoint recorded a 2FA event of its own.

Bodies sent to /api/auth/* keep only the email and firm_slug (audit.auth_body);
every password, code and challenge token is removed whatever its field is called.

It is plain ASGI (no BaseHTTPMiddleware), so the route FastAPI matched is on the
scope when the endpoint returns, and an upload streams through untouched apart
from the first 64 KB kept for JSON bodies.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import uuid
from http.cookies import SimpleCookie
from typing import Any

import jwt
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers, MutableHeaders
from starlette.requests import cookie_parser
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .. import audit
from ..audit import RequestContext, audit_settings
from ..services.access import is_read_post

log = logging.getLogger("app.audit")

MUTATING = {"POST", "PUT", "PATCH", "DELETE"}
REQUEST_ID = re.compile(r"^[A-Za-z0-9._:-]{1,64}$")
KEEP_BODY = 64 * 1024  # request bytes kept for the record; the rest streams past
KEEP_ANSWER = 16 * 1024  # answer bytes kept, to read a new row's id or the error shown


def _cookie_name() -> str:
    try:
        from ..security import COOKIE

        return COOKIE
    except Exception:  # pragma: no cover
        return "mfd_session"


def _user_from_token(token: str | None) -> tuple[int | None, int | None]:
    """(user id, impersonator id) from a session token; (None, None) when it does not read."""
    if not token:
        return None, None
    user_id: int | None = None
    try:
        from ..security import read_token

        found = read_token(token)
        if isinstance(found, int):
            user_id = found
        elif isinstance(found, tuple) and found and isinstance(found[0], int):
            user_id = found[0]
        elif found is not None and isinstance(getattr(found, "user_id", None), int):
            user_id = found.user_id
    except Exception:
        user_id = None
    if user_id is None:
        return None, None
    impersonator = None
    try:
        from ..config import settings

        claims = jwt.decode(token, settings.jwt_secret, algorithms=["HS256"])
        # "imp": the user id of whoever is acting as this user; RFC 8693 puts it in act.sub
        act = claims.get("act")
        raw = claims.get("imp") or (act.get("sub") if isinstance(act, dict) else None)
        impersonator = int(raw) if raw is not None else None
    except Exception:
        impersonator = None
    return user_id, impersonator


def _issued_cookie(headers: list[tuple[bytes, bytes]], name: str) -> str | None:
    """The session token an answer sets (None when it sets none or clears it)."""
    for key, value in headers:
        if key.lower() != b"set-cookie":
            continue
        jar: SimpleCookie = SimpleCookie()
        try:
            jar.load(value.decode("latin-1"))
        except Exception:
            continue
        if name in jar and jar[name].value and jar[name]["max-age"] not in ("0",):
            return jar[name].value
    return None


def _json(raw: bytes, content_type: str | None) -> Any:
    if not raw or not content_type or "json" not in content_type:
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return None


def _body_for_record(raw: bytes, size: int, content_type: str | None, *, auth: bool = False) -> Any:
    if size == 0:
        return None
    ctype = (content_type or "").split(";")[0].strip().lower() or None
    if ctype and "json" in ctype and size <= KEEP_BODY:
        parsed = _json(raw, ctype)
        if parsed is not None:
            return audit.auth_body(parsed) if auth else parsed
    # files, forms and anything too big: say what it was, keep none of it
    return {"content_type": ctype, "bytes": size}


def _note(answer: Any, status: int) -> str | None:
    if status < 400 or not isinstance(answer, dict):
        return None
    detail = answer.get("detail")
    if isinstance(detail, str):
        return detail
    if isinstance(detail, list) and detail and isinstance(detail[0], dict):
        first = detail[0]
        where = ".".join(str(p) for p in (first.get("loc") or [])[1:])
        return f"{where}: {first.get('msg')}" if where else str(first.get("msg"))
    return None


def _signing_in(db, sent: dict) -> Any:
    """The user a sign-in attempt was for: the account its email names (first step) or
    the one its challenge token was issued to (second step). None when neither reads."""
    from sqlalchemy import func, select

    from ..models import User

    email = sent.get("email")
    if isinstance(email, str) and email.strip():
        return db.scalar(select(User).where(func.lower(User.email) == email.strip().lower()[:320]))
    challenge = sent.get("challenge")
    if isinstance(challenge, str) and 0 < len(challenge) <= 200:
        try:
            from ..model_parts.sessions import MfaChallenge
        except ImportError:  # pragma: no cover - two-step sign-in not installed
            return None
        token_hash = hashlib.sha256(challenge.encode()).hexdigest()
        user_id = db.scalar(select(MfaChallenge.user_id).where(MfaChallenge.token_hash == token_hash))
        return db.get(User, user_id) if user_id else None
    return None


class RequestContextMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app
        self.cookie = _cookie_name()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = Headers(scope=scope)
        given = headers.get("x-request-id", "").strip()
        request_id = given if REQUEST_ID.match(given) else uuid.uuid4().hex
        peer = scope.get("client")[0] if scope.get("client") else None
        ip = audit.client_ip(peer, headers.get("x-forwarded-for"), headers.get("x-real-ip"))
        token = cookie_parser(headers.get("cookie", "")).get(self.cookie)
        user_id, impersonator = _user_from_token(token)
        method = scope.get("method", "GET").upper()
        path = scope.get("path", "")
        ctx = RequestContext(
            request_id=request_id, ip=ip, user_agent=headers.get("user-agent"), method=method, path=path,
            user_id=user_id, impersonator_user_id=impersonator,
        )
        state = scope.setdefault("state", {})
        state.update(audit=ctx, request_id=request_id, client_ip=ip, user_id=user_id, impersonator_user_id=impersonator)

        watch = audit_settings.enabled and method in MUTATING and path.startswith("/api/") and not is_read_post(method, path)
        kept = bytearray()
        size = 0
        answer = bytearray()
        status = 500
        answer_headers: list[tuple[bytes, bytes]] = []

        async def receive_kept() -> Message:
            nonlocal size
            message = await receive()
            if message["type"] == "http.request":
                chunk = message.get("body", b"")
                size += len(chunk)
                if len(kept) < KEEP_BODY:
                    kept.extend(chunk[: KEEP_BODY - len(kept)])
            return message

        async def send_tagged(message: Message) -> None:
            nonlocal status, answer_headers
            if message["type"] == "http.response.start":
                status = message["status"]
                MutableHeaders(scope=message)["X-Request-ID"] = request_id
                answer_headers = list(message.get("headers", []))
            elif message["type"] == "http.response.body" and watch and len(answer) < KEEP_ANSWER:
                answer.extend(message.get("body", b"")[: KEEP_ANSWER - len(answer)])
            await send(message)

        if not watch:
            await self.app(scope, receive, send_tagged)
            return

        try:
            await self.app(scope, receive_kept, send_tagged)
        except Exception:
            status = 500
            await self._write(scope, ctx, status, bytes(kept), size, headers, answer_headers, b"")
            raise
        await self._write(scope, ctx, status, bytes(kept), size, headers, answer_headers, bytes(answer))

    async def _write(self, scope, ctx, status, raw, size, headers, answer_headers, answer) -> None:
        if ctx.recorded and status < 400 and not ctx.path.startswith("/api/auth/login"):
            return  # the endpoint wrote its own, more detailed event (a sign-in is always written)
        try:
            await run_in_threadpool(self._write_sync, scope, ctx, status, raw, size, headers, answer_headers, answer)
        except Exception:  # never let the record break the answer
            log.exception("Could not write the audit event for %s %s", ctx.method, ctx.path)

    def _write_sync(self, scope, ctx: RequestContext, status, raw, size, headers, answer_headers, answer) -> None:
        from ..db import SessionLocal
        from ..models import User

        route = audit.route_template(scope)
        params = dict(scope.get("path_params") or {}) if route else None
        content_type = headers.get("content-type")
        is_auth = ctx.path.startswith("/api/auth/") or (route or "").startswith("/api/auth/")
        # what was sent, before redaction: only to find whose sign-in it was, never stored
        sent = _json(raw, content_type) if is_auth and size <= KEEP_BODY else None
        sent = sent if isinstance(sent, dict) else {}
        body = _body_for_record(raw, size, content_type, auth=is_auth)
        answer_type = next((v.decode("latin-1") for k, v in answer_headers if k.lower() == b"content-type"), None)
        answer_json = _json(answer, answer_type)
        response_id = answer_json.get("id") if isinstance(answer_json, dict) and status < 300 else None

        action, entity, entity_id = audit.describe(ctx.method, route, params, status, response_id)
        if ctx.label:
            action = ctx.label["action"]
            entity = ctx.label.get("entity") or entity
            entity_id = ctx.label.get("entity_id") or entity_id
        if ctx.recorded and status < 400 and not action.startswith("auth.login"):
            return  # the endpoint wrote its own, more detailed event

        with SessionLocal() as db:
            actor_id = ctx.user_id
            subject: User | None = None
            if action.startswith("auth.login"):
                issued = _issued_cookie(answer_headers, self.cookie)
                if issued:
                    actor_id, _imp = _user_from_token(issued)
                elif action == "auth.login":
                    action = "auth.login.second_step"  # passed the password, a code is still to come
                subject = _signing_in(db, sent)
            actor = db.get(User, actor_id) if actor_id else None
            if subject is None and action in ("auth.logout", "auth.password"):
                subject = actor
            if subject is not None and entity == "user" and entity_id is None:
                entity_id = str(subject.id)
            # a sign-in belongs to the firm of the account it named, whoever tried it
            owner = subject if action.startswith("auth.login") and subject is not None else actor
            firm_id = owner.firm_id if owner else None

            db.add(audit.build(
                action=action,
                firm_id=firm_id,
                actor_user_id=actor.id if actor else None,
                actor_role=actor.role if actor else None,
                entity=entity,
                entity_id=entity_id,
                ctx=ctx,
                route=route,
                params=params,
                status_code=status,
                note=_note(answer_json, status),
                body=body,
            ))
            db.commit()


def install(app) -> None:
    app.add_middleware(RequestContextMiddleware)
