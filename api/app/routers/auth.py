"""Sign-in, sessions and two-step verification.

Sign-in is one step, or two when the user has two-step verification on (or their role must have
it, MFA_REQUIRED_ROLES): POST /auth/login checks the password and then either sets the session
cookie and returns the user, or returns `{"mfa": "verify" | "enrol", "challenge": ...}` with no
cookie; POST /auth/login/mfa finishes with a code (an "enrol" challenge also carries the QR code
to scan first, and its answer carries the new recovery codes).

    POST   /auth/login                    email, password, optional firm_slug (a branded page)
    POST   /auth/login/mfa                challenge_token, otp (authenticator code or a recovery code)
    POST   /auth/logout                   ends this session
    POST   /auth/sign-out-everywhere      ends every session of this user, this one included
    GET    /auth/me
    POST   /auth/password                 current_password, new_password: ends the user's other sessions
    GET    /auth/sessions                 this user's open sessions
    DELETE /auth/sessions/{id}
    POST   /auth/sessions/sign-out-others
    GET    /auth/mfa                      two-step status
    POST   /auth/mfa/setup                password: starts set-up, returns the QR code
    POST   /auth/mfa/enable               otp: finishes set-up, returns ten recovery codes
    POST   /auth/mfa/disable              password, otp (refused when the role must keep it)
    POST   /auth/mfa/recovery-codes       otp: ten new recovery codes
    POST   /auth/mfa/confirm              otp: a fresh check for require_recent_mfa
    POST   /auth/users/{id}/mfa/reset     the platform owner (anyone) or a partner (own firm): clears
                                          someone's two-step set-up and ends their sessions; audited
"""

from __future__ import annotations

import hashlib
import logging
import math
import secrets
from datetime import UTC, datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import AliasChoices, BaseModel, Field
from sqlalchemy import select

from ..services import auth_tokens
from ..deps import CurrentUser, Db, require_recent_mfa
from ..model_parts.sessions import MfaChallenge, UserMfa, UserSession
from ..models import Firm, User
from ..security import (
    COOKIE,
    MAX_PASSWORD,
    auth_settings,
    clear_session_cookie,
    hash_password,
    mfa_required_for,
    needs_rehash,
    password_problem,
    read_claims,
    set_session_cookie,
    verify_dummy,
    verify_password,
)
from ..services import ratelimit, totp
from ..services import sessions as session_service
from ..services.sessions import client_ip, user_agent

log = logging.getLogger(__name__)
router = APIRouter(prefix="/auth", tags=["auth"])

WRONG = "Email or password is wrong"
CHALLENGE_ATTEMPTS = 5


class Login(BaseModel):
    email: str = Field(max_length=320)
    # longer than MAX_PASSWORD is refused like any wrong password, without hashing it
    password: str = Field(max_length=4096)
    firm_slug: str | None = Field(default=None, max_length=60)


# Field names are chosen so the audit log's redaction (app/audit.py SECRET_KEYS: password, otp,
# token …) removes them by name even outside /api/auth/*. The older names (challenge, code, current,
# new) are still accepted from callers that have not moved on.

def _secret(*names: str, max_length: int = 4096):
    return Field(max_length=max_length, validation_alias=AliasChoices(*names))


class MfaLogin(BaseModel):
    challenge_token: str = _secret("challenge_token", "challenge", max_length=200)
    otp: str = _secret("otp", "code", max_length=40)  # an authenticator code or a recovery code


class PasswordChange(BaseModel):
    current_password: str = _secret("current_password", "current")
    new_password: str = _secret("new_password", "new")


class PasswordIn(BaseModel):
    password: str = Field(max_length=4096)


class CodeIn(BaseModel):
    otp: str = _secret("otp", "code", max_length=40)


class DisableIn(BaseModel):
    password: str = Field(max_length=4096)
    otp: str = _secret("otp", "code", max_length=40)


# ---------------------------------------------------------------- helpers

def _audit(db, request: Request, action: str, entity: str, entity_id, before=None, after=None, **kw) -> None:
    """Record through the audit log (app/audit.py) when it is installed. Never fails the request."""
    try:
        from .. import audit  # type: ignore[attr-defined]
    except ImportError:
        log.info("audit %s %s %s", action, entity, entity_id)
        return
    try:
        with db.begin_nested():  # a failure here must not spoil the request's own transaction
            audit.record(db, request, action, entity, entity_id, before, after, **kw)
    except Exception:
        log.exception("Could not record audit event %s", action)


def _too_many(wait: int) -> HTTPException:
    minutes = max(1, math.ceil(wait / 60))
    unit = "minute" if minutes == 1 else "minutes"
    return HTTPException(429, f"Too many wrong attempts. Try again in {minutes} {unit}.", headers={"Retry-After": str(wait)})


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def me_payload(db, user: User) -> dict:
    firm = db.get(Firm, user.firm_id) if user.firm_id else None
    return {
        "id": user.id,
        "name": user.name,
        "email": user.email,
        "role": user.role,
        "client_id": user.client_id,
        "two_step": {"on": totp.enabled(db, user.id) is not None, "required": mfa_required_for(user.role)},
        "email_verified": user.email_verified_at is not None,
        # the platform owner belongs to no firm
        "firm": firm and {
            "id": firm.id,
            "name": firm.name,
            "slug": firm.slug,
            "logo": firm.logo,
            "tagline": firm.tagline,
            "brand_color": firm.brand_color,
            "contact_email": firm.contact_email,
            "phone": firm.phone,
        },
    }


def _can_sign_in(db, user: User) -> None:
    """Raise unless this (password-checked) user may have a session now."""
    if not user.is_active or (user.firm_id is None and user.role != "owner"):
        raise HTTPException(401, WRONG)
    if user.firm_id:
        firm = db.get(Firm, user.firm_id)
        if not firm or not firm.is_active:
            # a suspension's reason, or where a self-signup application stands
            from ..services.agent_admin import sign_in_refusal

            raise HTTPException(403, sign_in_refusal(db, firm))


def _finish(db, user: User, request: Request, response: Response, *, mfa: bool) -> dict:
    user.last_login = datetime.now(UTC)
    _row, token = session_service.create(db, user, request, mfa=mfa)
    payload = me_payload(db, user)
    db.commit()
    set_session_cookie(response, token)
    return payload


def _start_challenge(db, user: User, request: Request, kind: str) -> dict:
    token = secrets.token_urlsafe(32)
    minutes = auth_settings.mfa_challenge_minutes
    ch = MfaChallenge(
        token_hash=_hash_token(token), user_id=user.id, kind=kind,
        pending_secret=totp.new_secret() if kind == "enrol" else None,
        ip=client_ip(request), user_agent=user_agent(request),
        expires_at=datetime.now(UTC) + timedelta(minutes=minutes),
    )
    db.add(ch)
    db.flush()
    out = {"mfa": kind, "challenge": token, "expires_in": minutes * 60, "name": user.name}
    if kind == "enrol":
        out.update(totp.setup_payload(ch.pending_secret, user))
    return out


def _session(request: Request) -> UserSession | None:
    return getattr(request.state, "auth_session", None)


def _check_password_or_raise(db, user: User, password: str) -> None:
    key = ratelimit.user_key("pw", user.id)
    wait = ratelimit.retry_after(db, [key])
    if wait:
        raise _too_many(wait)
    if not verify_password(password, user.password_hash):
        ratelimit.record_failure(db, key)
        db.commit()
        raise HTTPException(400, "Current password is wrong")
    ratelimit.clear(db, key)


def _check_code_or_raise(db, user: User, code: str) -> str:
    """'totp' or 'recovery', or raise (counting the failure)."""
    key = ratelimit.user_key("mfa", user.id)
    wait = ratelimit.retry_after(db, [key])
    if wait:
        raise _too_many(wait)
    method = totp.check_any(db, user.id, code)
    if method is None:
        ratelimit.record_failure(db, key)
        db.commit()
        raise HTTPException(400, "That code is not right. Use the newest code in your authenticator app.")
    ratelimit.clear(db, key)
    return method


# ---------------------------------------------------------------- sign-in

@router.post("/login")
def login(body: Login, request: Request, response: Response, db: Db):
    email = body.email.strip().lower()
    ip = client_ip(request)
    keys = ratelimit.login_keys(email, ip)
    wait = ratelimit.retry_after(db, keys)
    if wait:
        raise _too_many(wait)
    user = db.scalar(select(User).where(User.email == email))
    if user is None:
        verify_dummy()  # an unknown email takes as long as a known one
        ok = False
    else:
        ok = verify_password(body.password, user.password_hash)
    if not ok:
        for key in keys:
            ratelimit.record_failure(db, key)
        db.commit()
        raise HTTPException(401, WRONG)
    _can_sign_in(db, user)
    if body.firm_slug and body.firm_slug.strip():
        firm = db.get(Firm, user.firm_id) if user.firm_id else None
        if firm is None or (firm.slug or "").lower() != body.firm_slug.strip().lower():
            raise HTTPException(403, "This sign-in page belongs to another firm. Use your own adviser's link, or the main sign-in page.")
    ratelimit.clear(db, ratelimit.email_ip_key(email, ip))
    if needs_rehash(user.password_hash) and len(body.password) <= MAX_PASSWORD:
        user.password_hash = hash_password(body.password)
    if totp.enabled(db, user.id) is not None:
        out = _start_challenge(db, user, request, "verify")
        db.commit()
        return out
    if mfa_required_for(user.role):
        out = _start_challenge(db, user, request, "enrol")
        db.commit()
        return out
    return _finish(db, user, request, response, mfa=False)


@router.post("/login/mfa")
def login_mfa(body: MfaLogin, request: Request, response: Response, db: Db):
    now = datetime.now(UTC)
    ch = db.scalar(select(MfaChallenge).where(MfaChallenge.token_hash == _hash_token(body.challenge_token)).with_for_update())
    if ch is None or ch.used_at is not None or ch.expires_at <= now or ch.attempts >= CHALLENGE_ATTEMPTS:
        raise HTTPException(401, "This sign-in has expired. Sign in again.")
    user = db.get(User, ch.user_id)
    if user is None:
        raise HTTPException(401, "This sign-in has expired. Sign in again.")
    _can_sign_in(db, user)
    key = ratelimit.user_key("mfa", user.id)
    wait = ratelimit.retry_after(db, [key])
    if wait:
        raise _too_many(wait)

    codes: list[str] | None = None
    if ch.kind == "enrol":
        step = totp.match_step(ch.pending_secret or "", body.otp)
        method = "enrol" if step is not None else None
    else:
        step = None
        method = totp.check_any(db, user.id, body.otp)
    if method is None:
        ch.attempts += 1
        ratelimit.record_failure(db, key)
        db.commit()
        left = CHALLENGE_ATTEMPTS - ch.attempts
        if left <= 0:
            raise HTTPException(401, "Too many wrong codes. Sign in again.")
        raise HTTPException(400, "That code is not right. Use the newest code in your authenticator app.")

    ch.used_at = now
    ratelimit.clear(db, key)
    if ch.kind == "enrol":
        totp.remove(db, user.id)
        db.add(UserMfa(user_id=user.id, secret=ch.pending_secret, enabled_at=now, last_step=step))
        db.flush()
        codes = totp.new_recovery_codes(db, user.id)
        _audit(db, request, "auth.mfa.enable", "user", user.id, None, {"at_sign_in": True}, user=user)
    elif method == "recovery":
        _audit(db, request, "auth.mfa.recovery_code_used", "user", user.id, user=user)
    payload = _finish(db, user, request, response, mfa=True)
    if codes is not None:
        payload["recovery_codes"] = codes
    if method == "recovery":
        payload["recovery_codes_left"] = totp.recovery_codes_left(db, user.id)
    return payload


@router.post("/logout")
def logout(request: Request, response: Response, db: Db):
    """Ends this session. Works even when the session has already ended, so the cookie always goes."""
    token = request.cookies.get(COOKIE)
    claims = read_claims(token) if token else None
    if claims and claims.get("jti"):
        row = db.scalar(select(UserSession).where(UserSession.jti == claims["jti"]))
        if row is not None and row.user_id == claims["sub"]:
            session_service.revoke(db, row, "logout")
            db.commit()
    clear_session_cookie(response)
    return {"ok": True}


@router.post("/sign-out-everywhere")
def sign_out_everywhere(user: CurrentUser, request: Request, response: Response, db: Db):
    n = session_service.end_all(db, user, "everywhere")
    _audit(db, request, "auth.sign_out_everywhere", "user", user.id, None, {"sessions": n})
    db.commit()
    clear_session_cookie(response)
    return {"ok": True, "signed_out": n}


@router.get("/me")
def me(user: CurrentUser, db: Db):
    return me_payload(db, user)


@router.post("/password")
def change_password(body: PasswordChange, user: CurrentUser, request: Request, response: Response, db: Db):
    _check_password_or_raise(db, user, body.current_password)
    problem = password_problem(body.new_password)
    if problem:
        raise HTTPException(400, problem)
    if body.new_password == body.current_password:
        raise HTTPException(400, "Choose a password different from the current one")
    user.password_hash = hash_password(body.new_password)
    row = _session(request)
    n = session_service.end_all(db, user, "password", keep=row)
    # links asked for while the old password was known stop working (email change, reset, invite)
    auth_tokens.revoke_open(db, user.id, ("change_email", "reset", "invite"))
    _audit(db, request, "auth.password.change", "user", user.id, None, {"other_sessions_ended": n})
    db.commit()
    if row is not None:  # this browser stays signed in, under the new token version
        set_session_cookie(response, session_service.token_for(row, user))
    return {"ok": True, "signed_out": n}


# ---------------------------------------------------------------- sessions

@router.get("/sessions")
def list_sessions(user: CurrentUser, request: Request, db: Db):
    row = _session(request)
    return [session_service.row_json(s, row.id if row else None) for s in session_service.active(db, user.id)]


@router.delete("/sessions/{session_id}")
def remove_session(session_id: int, user: CurrentUser, request: Request, response: Response, db: Db):
    target = db.get(UserSession, session_id)
    if target is None or target.user_id != user.id:
        raise HTTPException(404, "Session not found")
    session_service.revoke(db, target, "removed")
    db.commit()
    current = _session(request)
    if current is not None and current.id == target.id:
        clear_session_cookie(response)
    return {"ok": True}


@router.post("/sessions/sign-out-others")
def sign_out_others(user: CurrentUser, request: Request, db: Db):
    row = _session(request)
    n = session_service.revoke_all(db, user.id, "removed", except_id=row.id if row else None)
    _audit(db, request, "auth.sign_out_others", "user", user.id, None, {"sessions": n})
    db.commit()
    return {"ok": True, "signed_out": n}


# ---------------------------------------------------------------- two-step verification

@router.get("/mfa")
def mfa_status(user: CurrentUser, db: Db):
    mfa = db.get(UserMfa, user.id)
    on = mfa is not None and mfa.enabled_at is not None
    return {
        "on": on,
        "required": mfa_required_for(user.role),
        "enabled_at": mfa.enabled_at.isoformat() if on else None,
        "recovery_codes_left": totp.recovery_codes_left(db, user.id) if on else 0,
    }


@router.post("/mfa/setup")
def mfa_setup(body: PasswordIn, user: CurrentUser, db: Db):
    _check_password_or_raise(db, user, body.password)
    mfa = db.get(UserMfa, user.id)
    if mfa is not None and mfa.enabled_at is not None:
        raise HTTPException(409, "Two-step verification is already on. Turn it off first to move it to another app.")
    secret = totp.new_secret()
    if mfa is None:
        db.add(UserMfa(user_id=user.id, secret=secret))
    else:
        mfa.secret, mfa.last_step = secret, None
    db.commit()
    return totp.setup_payload(secret, user)


@router.post("/mfa/enable")
def mfa_enable(body: CodeIn, user: CurrentUser, request: Request, db: Db):
    mfa = db.get(UserMfa, user.id)
    if mfa is None or mfa.enabled_at is not None:
        raise HTTPException(400, "Start the set-up again.")
    key = ratelimit.user_key("mfa", user.id)
    wait = ratelimit.retry_after(db, [key])
    if wait:
        raise _too_many(wait)
    step = totp.match_step(mfa.secret, body.otp)
    if step is None:
        ratelimit.record_failure(db, key)
        db.commit()
        raise HTTPException(400, "That code is not right. Check the app shows this account, and use its newest code.")
    now = datetime.now(UTC)
    mfa.enabled_at, mfa.last_step = now, step
    codes = totp.new_recovery_codes(db, user.id)
    ratelimit.clear(db, key)
    row = _session(request)
    if row is not None:
        row.mfa_at = now
    _audit(db, request, "auth.mfa.enable", "user", user.id)
    db.commit()
    return {"ok": True, "recovery_codes": codes}


@router.post("/mfa/disable")
def mfa_disable(body: DisableIn, user: CurrentUser, request: Request, db: Db):
    if mfa_required_for(user.role):
        raise HTTPException(400, "Two-step verification must stay on for your account.")
    if totp.enabled(db, user.id) is None:
        raise HTTPException(400, "Two-step verification is not on.")
    _check_password_or_raise(db, user, body.password)
    _check_code_or_raise(db, user, body.otp)
    totp.remove(db, user.id)
    _audit(db, request, "auth.mfa.disable", "user", user.id)
    db.commit()
    return {"ok": True}


@router.post("/mfa/recovery-codes")
def mfa_new_codes(body: CodeIn, user: CurrentUser, request: Request, db: Db):
    if totp.enabled(db, user.id) is None:
        raise HTTPException(400, "Two-step verification is not on.")
    _check_code_or_raise(db, user, body.otp)
    codes = totp.new_recovery_codes(db, user.id)
    _audit(db, request, "auth.mfa.recovery_codes", "user", user.id)
    db.commit()
    return {"ok": True, "recovery_codes": codes}


@router.post("/mfa/confirm")
def mfa_confirm(body: CodeIn, user: CurrentUser, request: Request, db: Db):
    """A fresh code for this session, for actions behind require_recent_mfa."""
    if totp.enabled(db, user.id) is None:
        raise HTTPException(400, "Two-step verification is not on.")
    method = _check_code_or_raise(db, user, body.otp)
    row = _session(request)
    if row is not None:
        row.mfa_at = datetime.now(UTC)
    db.commit()
    return {"ok": True, "method": method}


@router.post("/users/{user_id}/mfa/reset")
def mfa_reset(
    user_id: int, request: Request, db: Db,
    actor: Annotated[User, Depends(require_recent_mfa())],
):
    """Clear someone's two-step set-up (a lost phone). The platform owner may do it for anyone, a
    partner for the other logins of their own firm. Their sessions end; at the next sign-in they set
    it up again if their role needs it."""
    if actor.role not in ("owner", "partner"):
        raise HTTPException(403, "Only a partner can do this")
    target = db.get(User, user_id)
    if target is None or (actor.role == "partner" and target.firm_id != actor.firm_id):
        raise HTTPException(404, "User not found")
    if target.id == actor.id:
        raise HTTPException(400, "Turn your own two-step verification off from your account page.")
    had = totp.remove(db, target.id)
    n = session_service.end_all(db, target, "reset")
    _audit(db, request, "auth.mfa.reset", "user", target.id, {"two_step": had}, {"two_step": False, "sessions_ended": n},
           firm_id=target.firm_id)
    db.commit()
    return {"ok": True, "had_two_step": had, "signed_out": n}
