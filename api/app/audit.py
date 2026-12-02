"""The audit log: an append-only record of who did what, from where.

Every POST, PUT, PATCH and DELETE under /api is written down automatically by
app/middleware/request_context.py, success or failure, with the route template,
its path parameters, the caller, the client's IP and the request body with
secrets taken out. Sign-ins, failed sign-ins and sign-outs are named by route.

For a change worth showing in detail, record it yourself inside the same
transaction as the change:

    from app import audit

    before = audit.snapshot(client, "name", "email", "pan")
    client.email = body.email
    audit.record(db, request, "client.update", "client", client.id, before, audit.snapshot(client, "name", "email", "pan"))
    db.commit()

A request that records its own event this way (and succeeds) gets no automatic
one as well. To rename the automatic event without writing it yourself, call
`audit.label(request, "client.merge", entity="client", entity_id=7)`.
"""

from __future__ import annotations

import ipaddress
import logging
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.orm import Session

from .model_parts.audit import MIN_RETENTION_DAYS, AuditEvent

log = logging.getLogger("app.audit")


class AuditSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", env_prefix="AUDIT_")

    # AUDIT_RETENTION_DAYS: how long events are kept; never less than a year
    retention_days: int = 3 * 365
    # AUDIT_TRUSTED_PROXIES: comma-separated addresses or networks whose X-Forwarded-For is believed.
    # Loopback covers the web app's own /api proxy; add the load balancer's subnet in production.
    trusted_proxies: str = "127.0.0.1/32,::1/128"
    # AUDIT_ENABLED: switch the automatic record off (explicit audit.record calls still write)
    enabled: bool = True

    @property
    def keep_days(self) -> int:
        return max(self.retention_days, MIN_RETENTION_DAYS)


audit_settings = AuditSettings()


# ---------------------------------------------------------------- request context

@dataclass
class RequestContext:
    """What the middleware knows about a request; lives at request.state.audit."""

    request_id: str
    ip: str | None
    user_agent: str | None
    method: str
    path: str
    user_id: int | None = None  # from the session cookie, before any check
    impersonator_user_id: int | None = None
    label: dict[str, Any] = field(default_factory=dict)
    recorded: list[int] = field(default_factory=list)  # ids of events written with audit.record


def context(request: Any) -> RequestContext | None:
    """The audit context of a Starlette/FastAPI request (or of an ASGI scope)."""
    if request is None:
        return None
    state = request.get("state") if isinstance(request, dict) else getattr(request, "scope", {}).get("state")
    if isinstance(state, dict):
        return state.get("audit")
    return None


def label(request: Any, action: str, *, entity: str | None = None, entity_id: Any = None) -> None:
    """Name the automatic event of this request instead of deriving it from the route."""
    ctx = context(request)
    if ctx is not None:
        ctx.label = {"action": action, "entity": entity, "entity_id": None if entity_id is None else str(entity_id)}


# ---------------------------------------------------------------- client IP

def _networks(spec: str) -> list[ipaddress.IPv4Network | ipaddress.IPv6Network]:
    out = []
    for part in (spec or "").split(","):
        part = part.strip()
        if part:
            try:
                out.append(ipaddress.ip_network(part, strict=False))
            except ValueError:
                log.warning("AUDIT_TRUSTED_PROXIES: %r is not an address or network", part)
    return out


def _parse_ip(value: str | None) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    if not value:
        return None
    value = value.strip().strip('"')
    if value.startswith("[") and "]" in value:  # [2001:db8::1]:443
        value = value[1:value.index("]")]
    elif value.count(":") == 1:  # 203.0.113.9:443
        value = value.split(":")[0]
    try:
        ip = ipaddress.ip_address(value)
    except ValueError:
        return None
    return ip.ipv4_mapped or ip if isinstance(ip, ipaddress.IPv6Address) else ip


def client_ip(peer: str | None, forwarded_for: str | None, real_ip: str | None = None, trusted: str | None = None) -> str | None:
    """The address that really sent the request.

    The connecting peer is believed unless it is a trusted proxy; then
    X-Forwarded-For is read from the right, skipping trusted proxies, and the
    first address that is not one is the client. Anything a client typed into
    the header to the left of that is ignored."""
    nets = _networks(audit_settings.trusted_proxies if trusted is None else trusted)

    def is_trusted(ip) -> bool:
        return any(ip in n for n in nets if n.version == ip.version)

    peer_ip = _parse_ip(peer)
    if peer_ip is None or not is_trusted(peer_ip):
        return str(peer_ip) if peer_ip else (peer[:45] if peer else None)
    hops = [h for h in (forwarded_for or "").split(",") if h.strip()]
    for hop in reversed(hops):
        ip = _parse_ip(hop)
        if ip is None:
            break  # a garbled entry: trust nothing further left
        if not is_trusted(ip):
            return str(ip)
    if not hops:
        ip = _parse_ip(real_ip)
        if ip is not None:
            return str(ip)
    # every hop was a trusted proxy: the leftmost one is the best we know
    for hop in hops:
        ip = _parse_ip(hop)
        if ip is not None:
            return str(ip)
    return str(peer_ip)


# ---------------------------------------------------------------- redaction

SECRET_KEYS = re.compile(
    r"pass(word|wd|phrase|code)?|pwd|(?<![a-z])otp|otp(?![a-z])|totp|secret|token|api[_-]?key|private[_-]?key|authorization|cookie"
    r"|captcha|cvv|mpin|^pin$|recovery|credential|signature|challenge"
    # the bare names a password form uses: {"current": …, "new": …, "confirm": …}
    r"|^(current|new|old|confirm|confirmation|repeat)$"
    # two-step codes under a telling name; a bare "code" is often an ARN or scheme code, so
    # it is removed only on /api/auth/* (see auth_body), where every field but the email is
    r"|(^|_)(mfa|totp|auth|verification|verify|two_?factor|2fa|backup|sms|email)[_-]?codes?$",
    re.I,
)
# On /api/auth/* every field is a secret or a code except these, which say who was signing in
AUTH_BODY_KEEP = frozenset({"email", "firm_slug"})
PAN_KEYS = re.compile(r"(^|_)pan(_|$|no|number)", re.I)
ACCOUNT_KEYS = re.compile(r"account[_-]?(no|num|number)?$|acc(t)?[_-]?(no|num|number)|^iban$|aadhaa?r|demat|bank[_-]?ac", re.I)
PAN_VALUE = re.compile(r"\b([A-Z]{5})([0-9]{4})([A-Z])\b")
REDACTED = "[removed]"
MAX_STRING = 500
MAX_ITEMS = 200


def mask_pan(value: str) -> str:
    """ABCDE1234F → XXXXX1234X: enough to tell two people apart, not enough to use."""
    return PAN_VALUE.sub(lambda m: f"XXXXX{m.group(2)}X", value)


def mask_account(value: Any) -> str:
    digits = str(value)
    keep = digits[-4:] if len(digits) > 4 else ""
    return "X" * max(len(digits) - 4, 4) + keep


def redact(value: Any, key: str | None = None, depth: int = 0) -> Any:
    """A JSON-friendly copy of `value` with passwords, OTPs, secrets and tokens
    removed, PANs masked anywhere they appear, and account numbers cut to their
    last four digits."""
    if key is not None:
        if SECRET_KEYS.search(key):
            return None if value is None else REDACTED
        if value is not None and not isinstance(value, (dict, list, tuple)):
            if PAN_KEYS.search(key):
                return mask_pan(str(value).upper()) if PAN_VALUE.fullmatch(str(value).upper()) else REDACTED
            if ACCOUNT_KEYS.search(key):
                return mask_account(value)
    if depth > 8:
        return "…"
    if isinstance(value, dict):
        return {str(k): redact(v, str(k), depth + 1) for k, v in list(value.items())[:MAX_ITEMS]}
    if isinstance(value, (list, tuple, set)):
        return [redact(v, key, depth + 1) for v in list(value)[:MAX_ITEMS]]
    if isinstance(value, str):
        value = mask_pan(value)
        return value if len(value) <= MAX_STRING else value[:MAX_STRING] + "…"
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return redact(str(value), None, depth + 1)


def auth_body(body: Any) -> Any:
    """A body sent to /api/auth/*: the email and the firm's sign-in page are kept and
    every other value is removed, whatever its name (password, current, new, code,
    challenge …), so a failed password change or a wrong two-step code never stores
    what was typed. The field names stay, to show what was sent."""
    if isinstance(body, dict):
        return {str(k): (redact(v, str(k)) if str(k) in AUTH_BODY_KEEP else (None if v is None else REDACTED))
                for k, v in list(body.items())[:MAX_ITEMS]}
    return None if body is None else REDACTED


def snapshot(obj: Any, *fields: str) -> dict:
    """The named attributes of a row, ready for `before` / `after`."""
    return {f: getattr(obj, f, None) for f in fields}


# ---------------------------------------------------------------- naming events

def route_template(scope: dict) -> str | None:
    """The matched route's template with its router prefix: /api/clients/{client_id}.

    FastAPI may put the included router's own route on the scope, whose path
    lacks the "/api" prefix; the prefix is then read off the front of the real path."""
    route = scope.get("route")
    template = getattr(route, "path_format", None) or getattr(route, "path", None)
    if not template:
        return None
    path = scope.get("path") or ""
    have, want = [p for p in path.split("/") if p], [p for p in template.split("/") if p]
    if len(have) > len(want) and "{" not in "".join(have[: len(have) - len(want)]):
        template = "/" + "/".join(have[: len(have) - len(want)] + want)
    return template


SINGULAR = {"families": "family", "statuses": "status", "aliases": "alias", "addresses": "address"}


def singular(word: str) -> str:
    word = word.replace("-", "_")
    if word in SINGULAR:
        return SINGULAR[word]
    if word.endswith("ies") and len(word) > 4:
        return word[:-3] + "y"
    if word.endswith("s") and not word.endswith("ss") and len(word) > 3:
        return word[:-1]
    return word


VERB = {"POST": "create", "PUT": "update", "PATCH": "update", "DELETE": "delete"}


def describe(method: str, route: str | None, params: dict | None, status: int, response_id: Any = None) -> tuple[str, str | None, str | None]:
    """(action, entity, entity_id) for a request, from its route template.

        DELETE /api/clients/{client_id}             → client.delete, client, 42
        PATCH  /api/settings/team/{user_id}         → user.update, user, 7
        POST   /api/clients                         → client.create, client, <id in the answer>
        POST   /api/clients/{client_id}/banks       → bank.create, bank, <id in the answer> (client in params)
        POST   /api/clients/{client_id}/portal-login → client.portal_login, client, 42
        POST   /api/auth/login                      → auth.login / auth.login.failed
        POST   /api/auth/login/mfa                  → auth.login.mfa / auth.login.mfa_failed

    Every sign-in action starts "auth.login", so filtering by it finds them all.
    """
    params = params or {}
    if not route:
        return f"request.{VERB.get(method, method.lower())}", None, None
    parts = [p for p in route.split("/") if p and p != "api"]
    if parts and parts[0] == "auth":
        rest = "_".join(p.replace("-", "_") for p in parts[1:] if not p.startswith("{")) or "request"
        ok = status < 400
        if rest == "login":
            return ("auth.login" if ok else "auth.login.failed"), "user", None
        if rest.startswith("login_"):  # a second step (code from an app, recovery code …)
            step = rest[len("login_"):]
            return (f"auth.login.{step}" if ok else f"auth.login.{step}_failed"), "user", None
        return f"auth.{rest}", "user", None

    last_param = max((i for i, p in enumerate(parts) if p.startswith("{")), default=None)
    trailing = [p for p in parts[(last_param + 1 if last_param is not None else 0):] if not p.startswith("{")]
    verb = VERB.get(method, method.lower())

    def param_entity(i: int) -> tuple[str, str | None]:
        name = parts[i][1:-1].split(":")[0]
        value = params.get(name)
        if name == "id" or not name.endswith("_id"):
            entity = singular(parts[i - 1]) if i > 0 and not parts[i - 1].startswith("{") else name
        else:
            entity = name[:-3]
        return entity, None if value is None else str(value)

    if last_param is None:  # /clients, /settings/firm, /branding
        entity = singular(trailing[-1]) if trailing else "request"
        if method == "POST" and response_id is not None:
            return f"{entity}.create", entity, str(response_id)
        return f"{entity}.{verb}", entity, None
    if not trailing:  # /clients/{client_id}
        entity, entity_id = param_entity(last_param)
        return f"{entity}.{verb}", entity, entity_id
    # /clients/{client_id}/banks, /jobs/{job_id}/retry
    if method == "POST" and response_id is not None and len(trailing) == 1 and trailing[0].endswith("s"):
        entity = singular(trailing[0])
        return f"{entity}.create", entity, str(response_id)
    entity, entity_id = param_entity(last_param)
    sub = "_".join(t.replace("-", "_") for t in trailing)
    action = f"{entity}.{sub}" if method == "POST" else f"{entity}.{sub}.{verb}"
    return action, entity, entity_id


# ---------------------------------------------------------------- writing

def _clip(value: str | None, size: int) -> str | None:
    return value[:size] if value else value


def build(
    *,
    action: str,
    firm_id: int | None = None,
    actor_user_id: int | None = None,
    actor_role: str | None = None,
    impersonator_user_id: int | None = None,
    entity: str | None = None,
    entity_id: Any = None,
    ctx: RequestContext | None = None,
    route: str | None = None,
    params: dict | None = None,
    status_code: int | None = None,
    note: str | None = None,
    body: Any = None,
    before: Any = None,
    after: Any = None,
) -> AuditEvent:
    return AuditEvent(
        firm_id=firm_id,
        actor_user_id=actor_user_id,
        actor_role=actor_role,
        impersonator_user_id=impersonator_user_id if impersonator_user_id is not None else (ctx.impersonator_user_id if ctx else None),
        action=_clip(action, 80),
        method=ctx.method if ctx else None,
        route=_clip(route, 200),
        path=_clip(ctx.path if ctx else None, 400),
        params=redact(params) if params else None,
        entity=_clip(entity, 60),
        entity_id=_clip(None if entity_id is None else str(entity_id), 64),
        ip=ctx.ip if ctx else None,
        user_agent=_clip(ctx.user_agent if ctx else None, 300),
        request_id=ctx.request_id if ctx else None,
        status_code=status_code,
        note=_clip(note, 300),
        body=redact(body) if body is not None else None,
        before=redact(before) if before is not None else None,
        after=redact(after) if after is not None else None,
    )


def record(
    db: Session,
    request: Any,
    action: str,
    entity: str | None = None,
    entity_id: Any = None,
    before: Any = None,
    after: Any = None,
    *,
    user: Any = None,
    firm_id: int | None = None,
    note: str | None = None,
) -> AuditEvent:
    """Add an event to `db` (it is written when the caller commits).

    The actor is `user` when given, else the signed-in user of `request`. Pass
    `request=None` from a job; then give `firm_id` (and `user` if a person
    started it). `before` and `after` are redacted like every request body."""
    ctx = context(request)
    if user is None and ctx is not None and ctx.user_id is not None:
        from .models import User

        user = db.get(User, ctx.user_id)
    route = route_template(request.scope) if request is not None and hasattr(request, "scope") else None
    params = dict(request.scope.get("path_params") or {}) if route else None
    event = build(
        action=action,
        firm_id=firm_id if firm_id is not None else getattr(user, "firm_id", None),
        actor_user_id=getattr(user, "id", None),
        actor_role=getattr(user, "role", None),
        entity=entity,
        entity_id=entity_id,
        ctx=ctx,
        route=route,
        params=params,
        note=note,
        before=before,
        after=after,
    )
    db.add(event)
    db.flush()
    if ctx is not None:
        ctx.recorded.append(event.id)
    return event


def csv_row(e: AuditEvent, actor: str | None, firm: str | None) -> list[Any]:
    import json

    def js(v: Any) -> str:
        return "" if v is None else json.dumps(v, ensure_ascii=False, separators=(",", ":"))

    return [
        e.id, e.at.isoformat() if e.at else "", e.firm_id or "", firm or "", e.actor_user_id or "", actor or "",
        e.actor_role or "", e.impersonator_user_id or "", e.action, e.method or "", e.route or "", e.path or "",
        e.entity or "", e.entity_id or "", e.status_code or "", e.ip or "", e.user_agent or "", e.request_id or "",
        e.note or "", js(e.params), js(e.body), js(e.before), js(e.after),
    ]


CSV_HEADER = [
    "id", "at", "firm_id", "firm", "actor_user_id", "actor", "actor_role", "impersonator_user_id", "action", "method",
    "route", "path", "entity", "entity_id", "status_code", "ip", "user_agent", "request_id", "note", "params", "body",
    "before", "after",
]
