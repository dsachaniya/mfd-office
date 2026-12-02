"""Passwords, session tokens and the session cookie.

- Passwords are hashed with argon2. `verify_password` always spends the same time, whether or not
  the email exists (`verify_dummy` for unknown emails), and `needs_rehash` tells when a stored hash
  uses weaker parameters than today's.
- A session token is a signed JWT carrying the user (`sub`), the session row (`jti`) and the user's
  `token_version` (`ver`). The row can be revoked one by one; bumping `User.token_version` ends
  every session of that user at once. app/deps.py checks both on every request.
- The cookie is `mfd_session` locally and `__Host-mfd_session` once COOKIE_SECURE is on (HTTPS):
  the `__Host-` prefix makes the browser refuse it unless it is Secure, host-only and on path /.

Settings (env, all optional):
    SESSION_IDLE_MINUTES       sign out after this long without a request (default 120)
    MFA_REQUIRED_ROLES         roles that must use two-step verification, comma list. Unset, it is
                               owner,partner,rm,subbroker when ENV is staging or prod and nobody in dev and
                               tests; set it empty to switch the requirement off on purpose
    MFA_ISSUER                 the name authenticator apps show (default MFD Office)
    MFA_CHALLENGE_MINUTES      how long the second sign-in step stays open (default 5)
    MFA_RECENT_MINUTES         default window for require_recent_mfa (default 15)
    PASSWORD_BREACH_CHECK      off | mock | live: refuse passwords found in breaches
                               (live asks Have I Been Pwned by k-anonymity; default off)
    LOGIN_THROTTLE             1/0, throttle failed sign-ins (default 1)
"""

from __future__ import annotations

import hashlib
import logging
import secrets
from datetime import UTC, datetime, timedelta
from functools import lru_cache

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
from pydantic_settings import BaseSettings, SettingsConfigDict

from .config import settings
from .settings_guard import current_env

log = logging.getLogger(__name__)

_hasher = PasswordHasher()

# Roles that must use two-step verification in staging and prod unless MFA_REQUIRED_ROLES says otherwise.
# RMs and sub-brokers work outside the office with a book of clients of their own, so they are included.
DEFAULT_MFA_ROLES = frozenset({"owner", "partner", "rm", "subbroker"})

MAX_PASSWORD = 200
MIN_PASSWORD = 10


class AuthSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    env: str = "dev"  # ENV: dev | staging | prod (as app/settings_guard.py reads it)
    session_idle_minutes: int = 120
    # None (unset) means DEFAULT_MFA_ROLES in staging and prod, nobody in dev; add "staff" to cover the office
    mfa_required_roles: str | None = None
    mfa_issuer: str = "MFD Office"
    mfa_challenge_minutes: int = 5
    mfa_recent_minutes: int = 15
    password_breach_check: str = "off"  # off | mock | live
    login_throttle: bool = True

    def required_roles(self) -> set[str]:
        if self.mfa_required_roles is None:
            return set(DEFAULT_MFA_ROLES) if current_env(self) in ("staging", "prod") else set()
        return {r.strip().lower() for r in self.mfa_required_roles.split(",") if r.strip()}


auth_settings = AuthSettings()

# The browser keeps a `__Host-` cookie only when it is Secure, so the prefix goes with HTTPS.
COOKIE = "__Host-mfd_session" if settings.cookie_secure else "mfd_session"


def mfa_required_for(role: str) -> bool:
    return role in auth_settings.required_roles()


# ---------------------------------------------------------------- passwords

def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(password: str, password_hash: str) -> bool:
    if len(password) > MAX_PASSWORD:
        verify_dummy()
        return False
    try:
        return _hasher.verify(password_hash, password)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False
    except Exception:
        return False


@lru_cache(maxsize=1)
def _dummy_hash() -> str:
    return _hasher.hash(secrets.token_urlsafe(24))


def verify_dummy() -> None:
    """Spend the time of one real verify, so an unknown email answers as slowly as a known one."""
    try:
        _hasher.verify(_dummy_hash(), "not the password")
    except Exception:
        pass


def needs_rehash(password_hash: str) -> bool:
    try:
        return _hasher.check_needs_rehash(password_hash)
    except Exception:
        return False


def password_problem(password: str) -> str | None:
    """Why a new password cannot be used, in plain words, or None."""
    if len(password) < MIN_PASSWORD:
        return f"Use at least {MIN_PASSWORD} characters"
    if len(password) > MAX_PASSWORD:
        return f"Use at most {MAX_PASSWORD} characters"
    if not password.strip():
        return "The password cannot be only spaces"
    if is_breached(password):
        return "This password has appeared in a data breach elsewhere. Choose a different one."
    return None


# A few of the most common breached passwords, for PASSWORD_BREACH_CHECK=mock (no network).
_MOCK_BREACHED = {
    "password123", "password1234", "1234567890", "12345678910", "qwertyuiop", "iloveyou123",
    "password@123", "india@1234", "welcome@123", "admin@12345",
}


def is_breached(password: str) -> bool:
    mode = auth_settings.password_breach_check.lower()
    if mode == "off":
        return False
    if mode == "mock":
        return password.lower() in _MOCK_BREACHED
    if mode == "live":
        return _pwned_live(password)
    return False


def _pwned_live(password: str) -> bool:
    """LIVE: Have I Been Pwned range API by k-anonymity (only the first five characters of the SHA-1
    leave this machine). Not exercised by tests. Any network failure lets the password through."""
    import httpx

    digest = hashlib.sha1(password.encode()).hexdigest().upper()  # noqa: S324 - the API's own format
    prefix, rest = digest[:5], digest[5:]
    try:
        r = httpx.get(f"https://api.pwnedpasswords.com/range/{prefix}", timeout=3.0,
                      headers={"Add-Padding": "true", "User-Agent": "mfd-office-password-check"})
        r.raise_for_status()
    except Exception as e:  # never block a password change on a third party being down
        log.warning("Breached-password check unavailable: %s", type(e).__name__)
        return False
    for line in r.text.splitlines():
        suffix, _, count = line.partition(":")
        if suffix.strip() == rest and count.strip() not in ("", "0"):
            return True
    return False


# ---------------------------------------------------------------- tokens

def make_token(user_id: int, jti: str, version: int, expires: datetime | None = None) -> str:
    expires = expires or datetime.now(UTC) + timedelta(hours=settings.session_hours)
    claims = {"sub": str(user_id), "jti": jti, "ver": int(version), "exp": expires, "iat": datetime.now(UTC)}
    return jwt.encode(claims, settings.jwt_secret, algorithm="HS256")


def read_claims(token: str) -> dict | None:
    """The token's claims once the signature and expiry check out, else None."""
    try:
        claims = jwt.decode(token, settings.jwt_secret, algorithms=["HS256"])
        claims["sub"] = int(claims["sub"])
        return claims
    except (jwt.PyJWTError, KeyError, ValueError, TypeError):
        return None


def read_token(token: str) -> int | None:
    """The user id a token names (signature and expiry only; app/deps.py does the session checks)."""
    claims = read_claims(token)
    return claims["sub"] if claims else None


def new_jti() -> str:
    return secrets.token_urlsafe(24)


def set_session_cookie(response, token: str) -> None:
    response.set_cookie(
        COOKIE,
        token,
        httponly=True,
        samesite="lax",
        secure=settings.cookie_secure,
        max_age=settings.session_hours * 3600,
        path="/",
    )


def clear_session_cookie(response) -> None:
    response.delete_cookie(COOKIE, path="/", secure=settings.cookie_secure, httponly=True, samesite="lax")
