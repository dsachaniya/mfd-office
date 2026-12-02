"""Sign-in sessions: create, check, list and end them.

A session is a `user_sessions` row plus a cookie whose JWT names it (`jti`) and carries the user's
`token_version`. `check()` is what app/deps.py runs on every signed-in request.

Other packages that change a password or switch a login off for someone else call
`end_all(db, user, "reset")` so the person's open sessions end on their next request.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from fastapi import Request
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from ..config import settings
from ..model_parts.sessions import UserSession
from ..models import Firm, User
from ..security import auth_settings, make_token, mfa_required_for, new_jti

TOUCH_EVERY = timedelta(seconds=60)  # write last_seen_at at most once a minute per session


def client_ip(request: Request | None) -> str | None:
    """The caller's address: what the request-context middleware worked out from trusted proxy
    headers when it ran, else the socket peer."""
    if request is None:
        return None
    state = getattr(request, "state", None)
    for name in ("client_ip", "ip"):
        value = getattr(state, name, None) if state is not None else None
        if isinstance(value, str) and value:
            return value[:64]
    return request.client.host[:64] if request.client else None


def user_agent(request: Request | None) -> str | None:
    ua = request.headers.get("user-agent") if request is not None else None
    return ua[:300] if ua else None


def create(db: Session, user: User, request: Request | None, *, mfa: bool = False) -> tuple[UserSession, str]:
    """A new session for `user` and the token for its cookie. Flushes; the caller commits."""
    now = datetime.now(UTC)
    row = UserSession(
        jti=new_jti(), user_id=user.id, firm_id=user.firm_id, created_at=now, last_seen_at=now,
        expires_at=now + timedelta(hours=settings.session_hours), ip=client_ip(request),
        user_agent=user_agent(request), mfa_at=now if mfa else None,
    )
    db.add(row)
    db.flush()
    return row, token_for(row, user)


def token_for(row: UserSession, user: User) -> str:
    return make_token(user.id, row.jti, user.token_version or 0, row.expires_at)


def revoke(db: Session, row: UserSession, reason: str) -> None:
    if row.revoked_at is None:
        row.revoked_at = datetime.now(UTC)
        row.revoked_reason = reason[:20]
        db.flush()


def revoke_all(db: Session, user_id: int, reason: str, *, except_id: int | None = None) -> int:
    """End every open session of a user, but `except_id`. Returns how many ended."""
    q = update(UserSession).where(UserSession.user_id == user_id, UserSession.revoked_at.is_(None))
    if except_id is not None:
        q = q.where(UserSession.id != except_id)
    res = db.execute(q.values(revoked_at=datetime.now(UTC), revoked_reason=reason[:20]))
    return res.rowcount or 0


def end_all(db: Session, user: User, reason: str, *, keep: UserSession | None = None) -> int:
    """Bump the user's token_version (old cookies stop working) and revoke their sessions, keeping
    `keep` alive: re-issue its cookie with `token_for(keep, user)`. Flushes; the caller commits."""
    user.token_version = (user.token_version or 0) + 1
    n = revoke_all(db, user.id, reason, except_id=keep.id if keep else None)
    db.flush()
    return n


def is_idle(row: UserSession, now: datetime) -> bool:
    return row.last_seen_at < now - timedelta(minutes=auth_settings.session_idle_minutes)


def check(db: Session, claims: dict) -> tuple[User, UserSession] | str:
    """The user and session a token's claims stand for, or why they do not: a short reason string."""
    jti = claims.get("jti")
    if not jti or "ver" not in claims:
        return "old_token"
    row = db.scalar(select(UserSession).where(UserSession.jti == jti))
    if row is None or row.user_id != claims["sub"]:
        return "unknown"
    if row.revoked_at is not None:
        return "revoked"
    now = datetime.now(UTC)
    if row.expires_at <= now:
        revoke(db, row, "expired")
        db.commit()
        return "expired"
    if is_idle(row, now):
        revoke(db, row, "idle")
        db.commit()
        return "idle"
    user = db.get(User, row.user_id)
    if user is None or not user.is_active:
        return "inactive"
    if (user.token_version or 0) != claims["ver"]:
        return "version"
    if user.firm_id is None and user.role != "owner":
        return "no_firm"
    if user.firm_id is not None:
        firm = db.get(Firm, user.firm_id)
        if firm is None or not firm.is_active:
            revoke(db, row, "firm_off")
            db.commit()
            return "firm_off"
    if mfa_required_for(user.role) and row.mfa_at is None:
        return "mfa"
    if now - row.last_seen_at >= TOUCH_EVERY:
        db.execute(update(UserSession).where(UserSession.id == row.id).values(last_seen_at=now))
        db.commit()
        row.last_seen_at = now
    return user, row


def active(db: Session, user_id: int) -> list[UserSession]:
    """Open sessions of a user, newest activity first (idle and expired ones left out)."""
    now = datetime.now(UTC)
    rows = db.scalars(
        select(UserSession)
        .where(UserSession.user_id == user_id, UserSession.revoked_at.is_(None), UserSession.expires_at > now)
        .order_by(UserSession.last_seen_at.desc())
    ).all()
    return [r for r in rows if not is_idle(r, now)]


def device_label(ua: str | None) -> str:
    """A short plain name for a browser's user agent: "Chrome on Windows"."""
    if not ua:
        return "Unknown device"
    s = ua.lower()
    browser = (
        "Edge" if "edg/" in s else
        "Opera" if "opr/" in s else
        "Chrome" if "chrome/" in s or "crios/" in s else
        "Firefox" if "firefox/" in s or "fxios/" in s else
        "Safari" if "safari/" in s else
        "App" if "okhttp" in s or "expo" in s else
        "Browser"
    )
    system = (
        "iPhone" if "iphone" in s else
        "iPad" if "ipad" in s else
        "Android" if "android" in s else
        "Windows" if "windows" in s else
        "Mac" if "mac os" in s or "macintosh" in s else
        "Linux" if "linux" in s else
        ""
    )
    return f"{browser} on {system}" if system else browser


def row_json(row: UserSession, current_id: int | None) -> dict:
    return {
        "id": row.id,
        "device": device_label(row.user_agent),
        "user_agent": row.user_agent,
        "ip": row.ip,
        "created_at": row.created_at.isoformat(),
        "last_seen_at": row.last_seen_at.isoformat(),
        "expires_at": row.expires_at.isoformat(),
        "two_step": row.mfa_at is not None,
        "current": row.id == current_id,
    }


def purge(db: Session, days: int = 30) -> int:
    """Delete sessions that ended (revoked or expired) more than `days` ago."""
    from sqlalchemy import delete

    cutoff = datetime.now(UTC) - timedelta(days=days)
    res = db.execute(
        delete(UserSession).where(
            ((UserSession.revoked_at.is_not(None)) & (UserSession.revoked_at < cutoff)) | (UserSession.expires_at < cutoff)
        )
    )
    return res.rowcount or 0
