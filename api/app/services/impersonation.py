"""Support access: an agent lets the platform owner in, and the owner signs in as someone of the firm.

1. A firm's partner grants access (`grant`): for SUPPORT_GRANT_HOURS (24) by default, at most
   SUPPORT_GRANT_MAX_HOURS, view-only unless they also allow changes. A new grant replaces the
   open one; `revoke_grant` ends it and every support session under it at once.
2. The owner starts a support session (`start`) for an office login (partner, staff, RM, sub-broker) of that firm. Without
   an open grant that is a 403. The session is an ordinary `user_sessions` row of that login, but
   its cookie's JWT carries `imp` (and `act.sub`, as RFC 8693 names it) = the owner's user id, and
   a `support_sessions` row flags it: read-only by default, never longer than the grant, at most
   SUPPORT_SESSION_MINUTES (60).
3. `enforce(db, request, user)` runs on every signed-in request (app/deps.py current_user calls it):
   - a token with `imp` must have an open support session under an open grant, or it is a 401;
   - in a read-only session every POST, PUT, PATCH and DELETE is a 403, except ending support,
     signing out and the POSTs that only read (access.READ_POSTS, treated as reads everywhere here);
   - with changes allowed, a write goes through only under WRITE_ALLOWED (client records, registrar
     files, corrections, CRM and the like) and never under WRITE_REFUSED: no logins, passwords,
     two-step, registrar or mailbox secrets, domains, data exports or erasure, billing, messages to
     investors or support access itself. A route another package adds later stays refused until it
     is listed here (fail closed);
   - every request is audited with impersonator_user_id: reads here (`support.view`, read POSTs
     included, since the middleware skips them), writes (done or refused) by the request-context
     middleware, which reads the same `imp` claim.
   `start` refuses (503) unless the guard ran in the same request, so support sessions cannot be
   opened while app/deps.py does not call it.
   The support session's two-step time is set long ago, so every require_recent_mfa check refuses.
4. `end` closes the support session and gives the owner their own session back when it is still open,
   even when the support cookie itself has run out.
5. `sweep` closes support sessions whose sign-in ended some other way (signed out, ran out, ended by
   the firm or a password change), with end_reason logout | expired | revoked.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import jwt
from fastapi import HTTPException, Request
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from .. import audit
from ..config import settings
from ..model_parts.sessions import UserSession
from ..model_parts.support_access import SupportGrant, SupportSession
from ..models import Firm, User
from ..security import COOKIE
from . import access, sessions


class SupportSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", env_prefix="SUPPORT_")

    grant_hours: int = 24  # SUPPORT_GRANT_HOURS: how long a grant lasts unless the partner picks another length
    grant_max_hours: int = 7 * 24  # SUPPORT_GRANT_MAX_HOURS: the longest a partner may grant
    session_minutes: int = 60  # SUPPORT_SESSION_MINUTES: the longest one support session lasts


support_settings = SupportSettings()

MUTATING = {"POST", "PUT", "PATCH", "DELETE"}
# writes a support session may always make, read-only or not
ALWAYS_ALLOWED = ("/api/impersonation/end", "/api/auth/logout")
# with changes allowed, the only places a support session may write (a path equal to one, or under it)
WRITE_ALLOWED = (
    "/api/clients", "/api/families", "/api/corrections", "/api/scheme-mapping", "/api/other-holdings",
    "/api/rta/upload", "/api/rta/uploads", "/api/brokerage-files", "/api/brokerage-recon",
    "/api/goals", "/api/planning", "/api/risk", "/api/crm", "/api/alerts", "/api/research", "/api/compliance",
    "/api/documents", "/api/files", "/api/business/targets", "/api/onboarding",
    "/api/settings/firm", "/api/settings/arns", "/api/branding",
    "/api/hierarchy/branches", "/api/hierarchy/assignments",
    "/api/wealth/cas", "/api/wealth/external-folios", "/api/wealth/external-holdings",
    "/api/segments",
)
# refused even under WRITE_ALLOWED: logins and their passwords, investor portal logins, bulk exports
WRITE_REFUSED = (
    re.compile(r"^/api/clients/[^/]+/portal-login(/|$)"),
    re.compile(r"^/api/segments/export(/|$)"),
    re.compile(r"^/api/risk/requests(/|$)"),  # emails investors a questionnaire link
    re.compile(r"^/api/(auth|account|billing|support-access|admin|data|domains|settings/team|settings/investor-logins"
               r"|rta/passwords|mailback|inbound|hierarchy/people|consent|engage|whatsapp|signup)(/|$)"),
)
TEAM_ROLES = access.OFFICE_ROLES  # any office login, RMs and sub-brokers too
# a support session's two-step time: long ago, so require_recent_mfa always asks again (and cannot be answered)
SUPPORT_MFA_AT = datetime(2000, 1, 1, tzinfo=UTC)

READ_ONLY = "You are looking at this office through support access, which is view-only. Nothing was changed."
NOT_WITH_SUPPORT = "This cannot be changed through support access. Ask the firm to do it themselves."
ENDED = "Support access to this firm has ended. Sign in again with your own account."
NOT_WIRED = "Support sessions are not available yet."


def _norm(path: str) -> str:
    """The request path as the router matches it, with doubled and trailing slashes folded."""
    path = re.sub(r"/{2,}", "/", path or "/")
    return path.rstrip("/") or "/"


def _under(path: str, prefixes: tuple[str, ...]) -> bool:
    return any(path == p or path.startswith(p + "/") for p in prefixes)


def write_allowed(path: str, route: str | None = None) -> bool:
    """May a support session with changes allowed write here? `route` is the matched route template."""
    seen = [_norm(path)] + ([_norm(route)] if route else [])
    if any(rx.match(p) for rx in WRITE_REFUSED for p in seen):
        return False
    return all(_under(p, WRITE_ALLOWED) for p in seen)


class SupportError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message

    def http(self) -> HTTPException:
        return HTTPException(self.status, self.message)


def now() -> datetime:
    return datetime.now(UTC)


def _aware(d: datetime | None) -> datetime | None:
    return d if d is None or d.tzinfo else d.replace(tzinfo=UTC)


# ---------------------------------------------------------------- grants (the agent's side)

def grant_is_open(g: SupportGrant | None, at: datetime | None = None) -> bool:
    return g is not None and g.revoked_at is None and _aware(g.expires_at) > (at or now())


def open_grant(db: Session, firm_id: int, at: datetime | None = None) -> SupportGrant | None:
    """The firm's open grant (not revoked, not run out), or None."""
    at = at or now()
    return db.scalar(select(SupportGrant).where(
        SupportGrant.firm_id == firm_id, SupportGrant.revoked_at.is_(None), SupportGrant.expires_at > at,
    ).order_by(SupportGrant.id.desc()).limit(1))


def grant(db: Session, firm_id: int, by: User, *, hours: int | None = None, allow_write: bool = False,
          note: str | None = None) -> SupportGrant:
    """A new grant for `hours` (SUPPORT_GRANT_HOURS by default); an open one is replaced, and support
    sessions under it end. Flushes; the caller commits."""
    hours = support_settings.grant_hours if hours is None else hours
    if hours < 1 or hours > support_settings.grant_max_hours:
        raise SupportError(400, f"Choose between 1 and {support_settings.grant_max_hours} hours")
    for old in db.scalars(select(SupportGrant).where(SupportGrant.firm_id == firm_id, SupportGrant.revoked_at.is_(None))):
        _close_grant(db, old, by, "revoked")
    at = now()
    row = SupportGrant(firm_id=firm_id, granted_by=by.id, allow_write=allow_write,
                       note=(note or "").strip()[:300] or None, created_at=at, expires_at=at + timedelta(hours=hours))
    db.add(row)
    db.flush()
    return row


def _close_grant(db: Session, g: SupportGrant, by: User | None, reason: str) -> int:
    if g.revoked_at is None:
        g.revoked_at = now()
        g.revoked_by = by.id if by is not None else None
    return end_sessions(db, grant_id=g.id, reason=reason)


def revoke_grant(db: Session, g: SupportGrant, by: User) -> int:
    """End the grant and every support session under it. Returns how many sessions ended. Flushes."""
    n = _close_grant(db, g, by, "revoked")
    db.flush()
    return n


def end_sessions(db: Session, *, grant_id: int | None = None, firm_id: int | None = None, reason: str = "ended") -> int:
    """End the open support sessions of a grant (or of a whole firm): their sign-ins stop at once."""
    q = select(SupportSession).where(SupportSession.ended_at.is_(None))
    if grant_id is not None:
        q = q.where(SupportSession.grant_id == grant_id)
    if firm_id is not None:
        q = q.where(SupportSession.firm_id == firm_id)
    rows = list(db.scalars(q))
    for ss in rows:
        _end_one(db, ss, reason)
    return len(rows)


def _end_one(db: Session, ss: SupportSession, reason: str, at: datetime | None = None) -> None:
    ss.ended_at = ss.ended_at or at or now()
    ss.end_reason = ss.end_reason or reason[:20]
    if ss.session_id is not None:
        db.execute(update(UserSession).where(UserSession.id == ss.session_id, UserSession.revoked_at.is_(None))
                   .values(revoked_at=now(), revoked_reason="support"))


# how a sign-in's revoked_reason reads as a support session's end_reason
_END_REASONS = {"logout": "logout", "expired": "expired", "idle": "expired", "support": "ended"}


def sweep(db: Session, firm_id: int | None = None) -> int:
    """Close the support sessions still marked open whose sign-in has ended (signed out, ran out,
    idle, ended by the firm or a password change) or whose grant has. Returns how many. Flushes."""
    at = now()
    q = (select(SupportSession, UserSession, SupportGrant)
         .outerjoin(UserSession, UserSession.id == SupportSession.session_id)
         .outerjoin(SupportGrant, SupportGrant.id == SupportSession.grant_id)
         .where(SupportSession.ended_at.is_(None)))
    if firm_id is not None:
        q = q.where(SupportSession.firm_id == firm_id)
    n = 0
    for ss, us, g in db.execute(q).all():
        if us is None:
            reason, when = "expired", at
        elif us.revoked_at is not None:
            reason, when = _END_REASONS.get(us.revoked_reason or "", "revoked"), _aware(us.revoked_at)
        elif _aware(us.expires_at) <= at:
            reason, when = "expired", _aware(us.expires_at)
        elif sessions.is_idle(us, at):
            reason, when = "expired", _aware(us.last_seen_at)
        elif not grant_is_open(g, at):
            reason = "revoked" if g is not None and g.revoked_at is not None else "expired"
            when = _aware(g.revoked_at or g.expires_at) if g is not None else at
        else:
            continue
        _end_one(db, ss, reason, min(when, at))
        n += 1
    if n:
        db.flush()
    return n


# ---------------------------------------------------------------- starting and ending (the owner's side)

def make_token(row: UserSession, user: User, impersonator: User) -> str:
    """The session JWT of `user` (as security.make_token makes it) that also names who is acting."""
    claims = {
        "sub": str(user.id), "jti": row.jti, "ver": int(user.token_version or 0), "exp": row.expires_at,
        "iat": now(), "imp": impersonator.id, "act": {"sub": str(impersonator.id)},
    }
    return jwt.encode(claims, settings.jwt_secret, algorithm="HS256")


@dataclass
class Started:
    support: SupportSession
    token: str
    target: User
    grant: SupportGrant


def start(db: Session, request: Request | None, owner: User, firm: Firm, *, target: User | None = None,
          write: bool = False, reason: str | None = None) -> Started:
    """Open a support session as `target` (the firm's first partner by default). Raises SupportError:
    403 without an open grant or when changes were asked for but not allowed. Flushes; the caller
    commits and sets the cookie."""
    if owner.role != "owner":
        raise SupportError(403, "Only the platform owner can do this")
    if request is None or not getattr(request.state, "support_guard", False):
        # app/deps.current_user has not run enforce() in this request: a support session would be
        # neither read-only nor audited, so none is opened
        raise SupportError(503, NOT_WIRED)
    g = open_grant(db, firm.id)
    if g is None:
        raise SupportError(403, "This firm has not given support access. Ask the partner to allow it in Settings, Support access.")
    if write and not g.allow_write:
        raise SupportError(403, "The firm allowed view-only support access.")
    if not firm.is_active:
        raise SupportError(409, "This firm is suspended. Reactivate it first.")
    if target is None:
        target = db.scalar(select(User).where(User.firm_id == firm.id, User.role == "partner", User.is_active.is_(True))
                           .order_by(User.id).limit(1))
    if target is None or target.firm_id != firm.id or target.role not in TEAM_ROLES or not target.is_active:
        raise SupportError(404, "Choose an active office login of this firm")
    at = now()
    ends = min(_aware(g.expires_at), at + timedelta(minutes=support_settings.session_minutes))
    row, _ = sessions.create(db, target, request, mfa=False)
    # set, so a role that must use two-step still gets in; long ago, so every recent-two-step check refuses
    row.mfa_at = SUPPORT_MFA_AT
    row.expires_at = ends
    own = getattr(getattr(request, "state", None), "auth_session", None) if request is not None else None
    ss = SupportSession(grant_id=g.id, firm_id=firm.id, session_id=row.id, impersonator_id=owner.id,
                        target_user_id=target.id, owner_session_id=own.id if own is not None and own.user_id == owner.id else None,
                        read_only=not write, reason=(reason or "").strip()[:300] or None, started_at=at)
    db.add(ss)
    db.flush()
    return Started(ss, make_token(row, target, owner), target, g)


def claims_of(request: Request, *, expired_ok: bool = False) -> dict | None:
    """The cookie token's claims once its signature checks out. Its expiry is checked too unless
    `expired_ok` (ending a support session that has run out must still give the owner's session back)."""
    token = request.cookies.get(COOKIE)
    if not token:
        return None
    try:
        claims = jwt.decode(token, settings.jwt_secret, algorithms=["HS256"],
                            options={"verify_exp": not expired_ok, "require": ["exp", "sub"]})
        claims["sub"] = int(claims["sub"])
        return claims
    except (jwt.PyJWTError, KeyError, ValueError, TypeError):
        return None


def impersonator_of(request: Request) -> int | None:
    """The owner acting in this request's session, from the signed token, or None."""
    claims = claims_of(request)
    raw = claims.get("imp") if claims else None
    try:
        return int(raw) if raw is not None else None
    except (TypeError, ValueError):
        return None


def support_session_for(db: Session, request: Request) -> SupportSession | None:
    """The support session this request's cookie belongs to (open, ended or run out), or None."""
    claims = claims_of(request, expired_ok=True)
    if not claims or claims.get("imp") is None or not claims.get("jti"):
        return None
    ss = db.scalar(select(SupportSession).join(UserSession, UserSession.id == SupportSession.session_id)
                   .where(UserSession.jti == claims.get("jti")))
    if ss is None or str(ss.impersonator_id) != str(claims.get("imp")) or ss.target_user_id != claims["sub"]:
        return None
    return ss


def end(db: Session, request: Request, reason: str = "ended") -> tuple[SupportSession | None, str | None]:
    """End the caller's support session. Returns it and, when the owner's own session is still
    open, a token for it (set it as the cookie to go back to the console). Flushes."""
    ss = support_session_for(db, request)
    if ss is None:
        return None, None
    _end_one(db, ss, reason)
    db.flush()
    owner = db.get(User, ss.impersonator_id) if ss.impersonator_id else None
    back = db.get(UserSession, ss.owner_session_id) if ss.owner_session_id else None
    if owner is None or back is None or not owner.is_active or back.revoked_at is not None:
        return ss, None
    at = now()
    if _aware(back.expires_at) <= at or sessions.is_idle(back, at):
        return ss, None
    back.last_seen_at = at
    db.flush()
    return ss, sessions.token_for(back, owner)


# ---------------------------------------------------------------- the guard

def enforce(db: Session, request: Request, user: User) -> None:
    """Run after app/deps.current_user has accepted the session. Does nothing for an ordinary sign-in."""
    request.state.support_guard = True  # start() opens support sessions only where this guard runs
    imp = impersonator_of(request)
    if imp is None:
        return
    row = getattr(request.state, "auth_session", None)
    ss = db.scalar(select(SupportSession).where(SupportSession.session_id == row.id)) if row is not None else None
    if ss is None or ss.ended_at is not None or ss.impersonator_id != imp or ss.target_user_id != user.id:
        raise HTTPException(401, ENDED)
    g = db.get(SupportGrant, ss.grant_id)
    if not grant_is_open(g):
        _end_one(db, ss, "expired" if g is not None and g.revoked_at is None else "revoked")
        db.commit()
        raise HTTPException(401, ENDED)
    request.state.impersonator_user_id = imp
    ctx = audit.context(request)
    if ctx is not None:
        ctx.impersonator_user_id = imp
    path = _norm(request.scope.get("path") or request.url.path)
    method = request.method.upper()
    # a POST that only reads (access.READ_POSTS, such as running a segment's rules) is a look, not a change:
    # it works in a read-only session and is recorded below, because the middleware does not write it down
    if method in MUTATING and not access.is_read_post(method, path):
        if path in ALWAYS_ALLOWED:
            return
        if ss.read_only or not write_allowed(path, audit.route_template(request.scope)):
            # the request-context middleware writes the refused write down, with the impersonator
            audit.label(request, "support.write_refused", entity="firm", entity_id=user.firm_id)
            raise HTTPException(403, READ_ONLY if ss.read_only else NOT_WITH_SUPPORT)
        return  # allowed: the middleware (or the endpoint's own audit.record) writes it down with the impersonator
    # a read: the middleware only writes changes down, so record the look here
    route = audit.route_template(request.scope)
    db.add(audit.build(
        action="support.view", firm_id=user.firm_id, actor_user_id=user.id, actor_role=user.role,
        impersonator_user_id=imp, entity="support_session", entity_id=ss.id, ctx=ctx, route=route,
        params=dict(request.scope.get("path_params") or {}) or None,
        body={"query": str(request.url.query)[:500]} if request.url.query else None,
    ))
    db.commit()


# ---------------------------------------------------------------- JSON

def grant_json(g: SupportGrant | None, names: dict[int, str] | None = None) -> dict | None:
    if g is None:
        return None
    names = names or {}
    return {
        "id": g.id, "allow_write": g.allow_write, "note": g.note, "created_at": g.created_at, "expires_at": g.expires_at,
        "revoked_at": g.revoked_at, "open": grant_is_open(g),
        "granted_by": names.get(g.granted_by) if g.granted_by else None,
        "revoked_by": names.get(g.revoked_by) if g.revoked_by else None,
    }


def session_json(ss: SupportSession, names: dict[int, str] | None = None) -> dict:
    names = names or {}
    return {
        "id": ss.id, "grant_id": ss.grant_id, "read_only": ss.read_only, "reason": ss.reason,
        "started_at": ss.started_at, "ended_at": ss.ended_at, "end_reason": ss.end_reason,
        # callers sweep() first, so a session that ended elsewhere (signed out, ran out) is closed by now
        "open": ss.ended_at is None,
        "impersonator": names.get(ss.impersonator_id) if ss.impersonator_id else None,
        "as_user": names.get(ss.target_user_id),
    }


def user_names(db: Session, ids: set[int | None]) -> dict[int, str]:
    ids = {i for i in ids if i}
    if not ids:
        return {}
    return {u.id: u.name for u in db.scalars(select(User).where(User.id.in_(ids)))}
