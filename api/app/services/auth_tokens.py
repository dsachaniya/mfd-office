"""Emailed account links: invites, password resets and email verification.

Nobody types a password for anyone else. A new login gets an invite and chooses its own password;
a forgotten password is reset from a link; an email address is proved by opening a link sent to it.

    from app.services.auth_tokens import create_invite, unusable_password_hash

    user = User(firm_id=firm.id, email=email, name=name, role="partner", password_hash=unusable_password_hash())
    db.add(user)
    db.flush()
    create_invite(db, user, inviter)   # queues the email; the caller commits
    db.commit()

Links (lifetimes from the env, defaults below):
    invite        /invite/<token>   7 days    set a password (and, optionally, two-step verification)
    reset         /reset/<token>    30 min    set a new password; every session of the user ends
    verify        /verify/<token>   24 hours  proves the login's email address
    change_email  /verify/<token>   24 hours  sent to a new address; opening it moves the login there

Every link works once. Sending a new link of a kind cancels the older ones of that kind, and
setting a password (from an invite or a reset) cancels every other open link of that user, an
email change waiting to be confirmed included: a reset is how someone shuts out a person who knew
their password, so nothing that person asked for may outlive it. A link sent to an address the login no longer uses does not work. Only the SHA-256 of a
token is stored; the email (queued through app.services.mailer) carries the token itself.

Settings (env, all optional):
    ACCOUNT_INVITE_DAYS        how long an invite link works (default 7)
    ACCOUNT_RESET_MINUTES      how long a reset link works (default 30)
    ACCOUNT_VERIFY_HOURS       how long a verify or change-email link works (default 24)
    ACCOUNT_RESEND_SECONDS     the shortest gap between two links of a kind to one login (default 60)
    ACCOUNT_LINKS_PER_HOUR     the most links of a kind one login gets in an hour (default 5)
"""

from __future__ import annotations

import hashlib
import logging
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from ..config import settings
from ..integrations.mail import mail_settings
from ..model_parts.auth_tokens import TOKEN_PURPOSES, EmailToken, LoginSwitchOff
from ..models import Firm, User
from ..security import hash_password
from . import sessions
from .email_templates import auth as templates

log = logging.getLogger(__name__)


class AccountSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", env_prefix="ACCOUNT_")

    invite_days: int = 7
    reset_minutes: int = 30
    verify_hours: int = 24
    resend_seconds: int = 60
    links_per_hour: int = 5


account_settings = AccountSettings()

PAGES = {"invite": "invite", "reset": "reset", "verify": "verify", "change_email": "verify"}
PASSWORD_LINKS = ("invite", "reset")


class TokenError(Exception):
    """A link that cannot be used, with the reason in plain words."""


class TooSoon(Exception):
    """Another link of this kind went out a moment ago (or too many in the last hour)."""


def now() -> datetime:
    return datetime.now(UTC)


def lifetime(purpose: str) -> timedelta:
    s = account_settings
    return {
        "invite": timedelta(days=s.invite_days),
        "reset": timedelta(minutes=s.reset_minutes),
        "verify": timedelta(hours=s.verify_hours),
        "change_email": timedelta(hours=s.verify_hours),
    }[purpose]


def hash_token(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def unusable_password_hash() -> str:
    """A real argon2 hash of a random secret nobody knows: give it to a login created for an invite.
    Sign-in with any password fails, as slowly as a wrong password for anyone else."""
    return hash_password(secrets.token_urlsafe(32))


def public_url() -> str:
    return (mail_settings().public_url or settings.web_origin).rstrip("/")


def link_for(purpose: str, raw: str) -> str:
    return f"{public_url()}/{PAGES[purpose]}/{raw}"


# ---------------------------------------------------------------- issuing

def revoke_open(db: Session, user_id: int, purposes: tuple[str, ...] | list[str]) -> int:
    res = db.execute(
        update(EmailToken)
        .where(EmailToken.user_id == user_id, EmailToken.purpose.in_(tuple(purposes)),
               EmailToken.used_at.is_(None), EmailToken.revoked_at.is_(None))
        .values(revoked_at=now())
    )
    return res.rowcount or 0


def too_soon(db: Session, user_id: int, purpose: str) -> bool:
    """True when another link of this kind went to this login moments ago, or too many this hour."""
    s = account_settings
    since = now() - timedelta(hours=1)
    rows = db.execute(
        select(func.count(), func.max(EmailToken.created_at))
        .where(EmailToken.user_id == user_id, EmailToken.purpose == purpose, EmailToken.created_at >= since)
    ).one()
    count, last = rows
    if count and count >= s.links_per_hour:
        return True
    return bool(last and last > now() - timedelta(seconds=s.resend_seconds))


def issue(db: Session, user: User, purpose: str, *, email: str | None = None, by: User | None = None) -> tuple[EmailToken, str]:
    """A new link of `purpose` for `user`; older open links of that kind stop working. Flushes."""
    if purpose not in TOKEN_PURPOSES:
        raise ValueError(f"Unknown link kind {purpose!r}")
    revoke_open(db, user.id, (purpose,))
    raw = secrets.token_urlsafe(32)
    row = EmailToken(
        token_hash=hash_token(raw), purpose=purpose, user_id=user.id, firm_id=user.firm_id,
        email=(email or user.email).strip().lower(), created_by=by.id if by is not None else None,
        expires_at=now() + lifetime(purpose),
    )
    db.add(row)
    db.flush()
    return row, raw


def _queue(db: Session, user: User, to: str, message: tuple[str, str, str]):
    """Queue one account email through the outbox. Returns the outbox row (status "queued" or
    "suppressed"), or None when the address cannot take mail at all."""
    from .mailer import MailInputError, send_email

    subject, html, text = message
    try:
        return send_email(db, user.firm_id, to, subject, html, text, "transactional")
    except MailInputError as e:
        log.warning("Account email to user %s not queued: %s", user.id, e)
        return None


def _firm(db: Session, user: User) -> Firm | None:
    return db.get(Firm, user.firm_id) if user.firm_id else None


def _platform() -> str:
    return mail_settings().platform_name


def create_invite(db: Session, user: User, inviter: User | None = None) -> EmailToken:
    """Email `user` an invite (a link to choose their own password, valid ACCOUNT_INVITE_DAYS).

    For the admin and client packages as much as the settings pages. `user` must be flushed (have an
    id); give a brand-new login `unusable_password_hash()`. A newer invite cancels the older one.
    The email is queued in the caller's transaction: commit to send. `row.outbox_id` names the
    email; it is None when the address cannot take mail."""
    row, raw = issue(db, user, "invite", by=inviter)
    message = templates.invite(_firm(db, user), user, inviter, link_for("invite", raw), row.expires_at, platform_name=_platform())
    out = _queue(db, user, row.email, message)
    row.outbox_id = out.id if out is not None else None
    db.flush()
    return row


def send_reset(db: Session, user: User, by: User | None = None) -> EmailToken:
    """Email `user` a link to choose a new password (valid ACCOUNT_RESET_MINUTES). With `by` (a
    partner resetting someone) the email says the office did it. The caller commits."""
    row, raw = issue(db, user, "reset", by=by)
    message = templates.reset(_firm(db, user), user, link_for("reset", raw), account_settings.reset_minutes,
                              by_office=by is not None, platform_name=_platform())
    out = _queue(db, user, row.email, message)
    row.outbox_id = out.id if out is not None else None
    db.flush()
    return row


def send_verification(db: Session, user: User) -> EmailToken:
    """Email `user` a link that proves their address (valid ACCOUNT_VERIFY_HOURS). Use it for a login
    made without an invite (a sign-up, an office that typed the address). The caller commits."""
    row, raw = issue(db, user, "verify")
    message = templates.verify(_firm(db, user), user, link_for("verify", raw), account_settings.verify_hours, platform_name=_platform())
    out = _queue(db, user, row.email, message)
    row.outbox_id = out.id if out is not None else None
    db.flush()
    return row


def send_email_change(db: Session, user: User, new_email: str) -> EmailToken:
    """Email the new address a link that moves the login there once opened, and tell the old
    address it was asked for. The caller commits."""
    row, raw = issue(db, user, "change_email", email=new_email)
    firm = _firm(db, user)
    message = templates.verify(firm, user, link_for("change_email", raw), account_settings.verify_hours, new_address=True,
                               platform_name=_platform())
    out = _queue(db, user, row.email, message)
    row.outbox_id = out.id if out is not None else None
    _queue(db, user, user.email, templates.email_change_notice(firm, user, row.email, platform_name=_platform()))
    db.flush()
    return row


def request_reset(db: Session, email: str, ip: str | None = None) -> bool:
    """The work behind POST /account/forgot, run by the "account.forgot" job so the request itself
    takes the same steps for every address. Sends a reset link only to an active login of an active
    firm (or an owner), at most once a minute and five times an hour per login. Returns whether a
    link went out. Flushes; the caller (the job runner) commits."""
    email = (email or "").strip().lower()
    if not email or len(email) > 320:
        return False
    user = db.scalar(select(User).where(User.email == email))
    if user is None or not user.is_active or (user.firm_id is None and user.role != "owner"):
        return False
    firm = _firm(db, user)
    if user.firm_id is not None and (firm is None or not firm.is_active):
        return False
    if too_soon(db, user.id, "reset"):
        return False
    row = send_reset(db, user)
    try:
        from .. import audit as audit_log

        with db.begin_nested():
            audit_log.record(db, None, "account.reset.requested", "user", user.id, None,
                             {"outbox_id": row.outbox_id, "ip": ip}, user=user, firm_id=user.firm_id)
    except Exception:
        log.exception("Could not record audit event account.reset.requested")
    return True


# ---------------------------------------------------------------- using a link

GONE = "This link is not valid. Use the most recent email you were sent, or ask for a new link."
USED = "This link has already been used. Ask for a new one if you still need it."
EXPIRED = "This link has expired. Ask for a new one."


def lookup(db: Session, raw: str | None, purposes: tuple[str, ...], *, lock: bool = False) -> tuple[EmailToken, User]:
    """The open link `raw` stands for and its login, or TokenError with the reason."""
    raw = (raw or "").strip()
    if not raw or len(raw) > 200:
        raise TokenError(GONE)
    q = select(EmailToken).where(EmailToken.token_hash == hash_token(raw))
    if lock:
        q = q.with_for_update()
    row = db.scalar(q)
    if row is None or row.purpose not in purposes or row.revoked_at is not None:
        raise TokenError(GONE)
    if row.used_at is not None:
        raise TokenError(USED)
    if row.expires_at <= now():
        raise TokenError(EXPIRED)
    user = db.get(User, row.user_id)
    if user is None:
        raise TokenError(GONE)
    if row.purpose != "change_email" and row.email != (user.email or "").strip().lower():
        raise TokenError(GONE)  # sent to an address this login no longer uses
    if not user.is_active:
        raise TokenError("This login is switched off. Contact your adviser or your firm.")
    if user.firm_id is not None:
        firm = db.get(Firm, user.firm_id)
        if firm is None or not firm.is_active:
            raise TokenError("This account is switched off. Contact support.")
    return row, user


def set_password(db: Session, row: EmailToken, user: User, password_hash: str) -> int:
    """Use an invite or reset link: the new password, the email proved, every session ended, and
    every other open link of the user cancelled (an email change waiting to be confirmed too, so
    whoever asked for it with the old password cannot move the login afterwards). Returns how many
    sessions ended. Flushes."""
    at = now()
    row.used_at = at
    user.password_hash = password_hash
    if user.email_verified_at is None:
        user.email_verified_at = at
    revoke_open(db, user.id, TOKEN_PURPOSES)
    n = sessions.end_all(db, user, "reset")
    db.flush()
    return n


def confirm_email(db: Session, row: EmailToken, user: User) -> str:
    """Use a verify or change-email link. Returns the login's email afterwards. Flushes; the caller
    turns an IntegrityError (the new address taken meanwhile) into a message."""
    at = now()
    row.used_at = at
    if row.purpose == "change_email":
        user.email = row.email
        # links sent to the old address stop working
        revoke_open(db, user.id, ("verify", "reset", "invite"))
    user.email_verified_at = at
    revoke_open(db, user.id, ("verify",))
    db.flush()
    return user.email


def notify_password_changed(db: Session, user: User) -> None:
    _queue(db, user, user.email, templates.password_changed(_firm(db, user), user, platform_name=_platform()))


# ---------------------------------------------------------------- state for the settings pages

@dataclass
class InviteState:
    status: str | None  # "invited" (link open) | "expired" (link ran out) | None (has a password)
    sent_at: datetime | None
    expires_at: datetime | None
    email_status: str | None  # the outbox status of the latest invite: queued, sent, bounced …


def invite_states(db: Session, user_ids: list[int]) -> dict[int, InviteState]:
    """For each login, its latest invite: still open, run out, or done with (accepted, or a password
    set another way). Logins never invited are left out."""
    if not user_ids:
        return {}
    from ..model_parts.mail import MailOutbox

    latest = (
        select(EmailToken.user_id, func.max(EmailToken.id).label("id"))
        .where(EmailToken.user_id.in_(user_ids), EmailToken.purpose == "invite").group_by(EmailToken.user_id).subquery()
    )
    rows = db.execute(
        select(EmailToken, MailOutbox.status).join(latest, latest.c.id == EmailToken.id)
        .outerjoin(MailOutbox, MailOutbox.id == EmailToken.outbox_id)
    ).all()
    at = now()
    out: dict[int, InviteState] = {}
    for tok, email_status in rows:
        if tok.used_at is not None or tok.revoked_at is not None:
            status = None
        elif tok.expires_at <= at:
            status = "expired"
        else:
            status = "invited"
        out[tok.user_id] = InviteState(status, tok.created_at, tok.expires_at, email_status if status else None)
    return out


def has_set_password(db: Session, user: User) -> bool:
    """True once the person has used their login: signed in, or used an invite or reset link. Until
    then an invite may be sent (again), also to a login an office made with a typed password."""
    if user.last_login is not None:
        return True
    return bool(db.scalar(select(func.count()).select_from(EmailToken).where(
        EmailToken.user_id == user.id, EmailToken.purpose.in_(PASSWORD_LINKS), EmailToken.used_at.is_not(None))))


def used_a_password_link(db: Session, user_ids: list[int]) -> set[int]:
    """The logins among `user_ids` that chose a password from an invite or reset link."""
    if not user_ids:
        return set()
    return set(db.scalars(select(EmailToken.user_id).where(
        EmailToken.user_id.in_(user_ids), EmailToken.purpose.in_(PASSWORD_LINKS), EmailToken.used_at.is_not(None)).distinct()))


# ---------------------------------------------------------------- switching a login off and on

def switched_off_by(db: Session, user_ids: list[int]) -> dict[int, LoginSwitchOff]:
    if not user_ids:
        return {}
    return {r.user_id: r for r in db.scalars(select(LoginSwitchOff).where(LoginSwitchOff.user_id.in_(user_ids)))}


def record_switch(db: Session, login: User, active: bool, by: User) -> None:
    """Remember who switched `login` off (cleared when it is switched back on). Flushes."""
    row = db.get(LoginSwitchOff, login.id)
    if active:
        if row is not None:
            db.delete(row)
    elif row is None:
        db.add(LoginSwitchOff(user_id=login.id, firm_id=login.firm_id, by_user_id=by.id, by_role=by.role))
    db.flush()


def staff_may_switch_on(db: Session, login: User) -> bool:
    """Staff may switch a login back on only when staff switched it off. A login switched off by a
    partner, or before anyone was recorded, needs a partner."""
    if login.is_active:
        return True
    row = db.get(LoginSwitchOff, login.id)
    return row is not None and row.by_role == "staff"
