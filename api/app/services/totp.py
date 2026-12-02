"""Two-step verification with an authenticator app (TOTP, RFC 6238) and recovery codes.

- The secret is stored encrypted (`user_mfa.secret`, app/crypto.py). Set-up keeps it with
  `enabled_at` NULL until the first correct code shows the app has it.
- A code is accepted for the current 30-second step or one step either side, and never twice:
  `last_step` remembers the newest step used.
- Ten recovery codes are made when two-step verification is turned on (or the codes are renewed).
  They are shown once and stored only as keyed hashes; each works once.
"""

from __future__ import annotations

import hmac
import secrets
import time
from datetime import UTC, datetime

import pyotp
import qrcode
import qrcode.image.svg
from sqlalchemy import delete, func, select, update
from sqlalchemy.orm import Session

from ..crypto import lookup_hash
from ..model_parts.sessions import MfaRecoveryCode, UserMfa
from ..models import User
from ..security import auth_settings

RECOVERY_CODES = 10
_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"  # no 0/o, 1/l/i


def new_secret() -> str:
    return pyotp.random_base32()


def provisioning_uri(secret: str, user: User) -> str:
    return pyotp.TOTP(secret).provisioning_uri(name=user.email, issuer_name=auth_settings.mfa_issuer)


def qr_svg(uri: str) -> str:
    """The URI as an SVG QR code, ready to drop into the page."""
    img = qrcode.make(uri, image_factory=qrcode.image.svg.SvgPathImage, box_size=8, border=2)
    return img.to_string(encoding="unicode")


def setup_payload(secret: str, user: User) -> dict:
    uri = provisioning_uri(secret, user)
    # the secret grouped in fours, for typing into an app by hand
    grouped = " ".join(secret[i : i + 4] for i in range(0, len(secret), 4))
    return {"secret": grouped, "otpauth_uri": uri, "qr_svg": qr_svg(uri)}


def _clean(code: str) -> str:
    return "".join(ch for ch in (code or "") if not ch.isspace() and ch != "-").lower()


def match_step(secret: str, code: str, at: float | None = None) -> int | None:
    """The 30-second step `code` is right for (now, or one step either side), else None."""
    code = _clean(code)
    if len(code) != 6 or not code.isdigit():
        return None
    totp = pyotp.TOTP(secret)
    now = time.time() if at is None else at
    step = totp.timecode(datetime.fromtimestamp(now, UTC))
    for offset in (0, -1, 1):
        if hmac.compare_digest(totp.generate_otp(step + offset), code):
            return step + offset
    return None


def check_code(db: Session, mfa: UserMfa, code: str) -> bool:
    """A TOTP code for an enabled secret, never accepting the same step twice. Flushes."""
    step = match_step(mfa.secret, code)
    if step is None or (mfa.last_step is not None and step <= mfa.last_step):
        return False
    # compare-and-set, so two requests racing with the same code cannot both pass
    res = db.execute(
        update(UserMfa)
        .where(UserMfa.user_id == mfa.user_id, (UserMfa.last_step.is_(None)) | (UserMfa.last_step < step))
        .values(last_step=step)
    )
    if not res.rowcount:
        return False
    mfa.last_step = step
    return True


def enabled(db: Session, user_id: int) -> UserMfa | None:
    mfa = db.get(UserMfa, user_id)
    return mfa if mfa is not None and mfa.enabled_at is not None else None


# ---------------------------------------------------------------- recovery codes

def _code_hash(user_id: int, code: str) -> str:
    return lookup_hash(f"mfa-recovery:{user_id}:{_clean(code)}", exact=True)


def _new_code() -> str:
    raw = "".join(secrets.choice(_ALPHABET) for _ in range(10))
    return f"{raw[:5]}-{raw[5:]}"


def new_recovery_codes(db: Session, user_id: int) -> list[str]:
    """Replace a user's recovery codes with ten new ones; returns them in plain text, once."""
    db.execute(delete(MfaRecoveryCode).where(MfaRecoveryCode.user_id == user_id))
    codes = [_new_code() for _ in range(RECOVERY_CODES)]
    db.add_all(MfaRecoveryCode(user_id=user_id, code_hash=_code_hash(user_id, c)) for c in codes)
    db.flush()
    return codes


def use_recovery_code(db: Session, user_id: int, code: str) -> bool:
    """True once for each code; marks it used. Flushes."""
    cleaned = _clean(code)
    if len(cleaned) != 10:
        return False
    res = db.execute(
        update(MfaRecoveryCode)
        .where(
            MfaRecoveryCode.user_id == user_id,
            MfaRecoveryCode.code_hash == _code_hash(user_id, cleaned),
            MfaRecoveryCode.used_at.is_(None),
        )
        .values(used_at=datetime.now(UTC))
    )
    db.flush()
    return bool(res.rowcount)


def recovery_codes_left(db: Session, user_id: int) -> int:
    return db.scalar(
        select(func.count()).select_from(MfaRecoveryCode)
        .where(MfaRecoveryCode.user_id == user_id, MfaRecoveryCode.used_at.is_(None))
    ) or 0


def check_any(db: Session, user_id: int, code: str) -> str | None:
    """'totp' or 'recovery' when `code` is either, else None."""
    mfa = enabled(db, user_id)
    if mfa is None:
        return None
    if check_code(db, mfa, code):
        return "totp"
    if use_recovery_code(db, user_id, code):
        return "recovery"
    return None


def remove(db: Session, user_id: int) -> bool:
    """Turn two-step verification off for a user: secret and recovery codes go. Flushes."""
    had = db.get(UserMfa, user_id) is not None
    db.execute(delete(MfaRecoveryCode).where(MfaRecoveryCode.user_id == user_id))
    db.execute(delete(UserMfa).where(UserMfa.user_id == user_id))
    db.flush()
    return had
