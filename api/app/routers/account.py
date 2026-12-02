"""Account links: forgot password, reset, invites, email verification and email change.

No sign-in needed for the link pages (the link is the proof):

    POST /account/forgot            email: always 200 (429 when one address asks too often); queues a
                                    job that sends a reset link only to an active login
    POST /account/token             token: what a link is for (name, firm, kind) before using it
    POST /account/reset             token, password: a new password; every session of the user ends
    POST /account/invite/accept     token, password: an invited login chooses its password
    POST /account/verify            token: proves an email address, or moves the login to a new one

Signed in:

    GET  /account/email             the login's email, whether it is proved, and a change waiting
    POST /account/email/verify      send a new verification link to the login's own email
    POST /account/email             new_email, password: a link to the new address moves the login

A link that is unknown, used, cancelled or expired gets 400 with the reason. Tokens travel in
request bodies (never in an API path), so the audit log removes them by name.
"""

from __future__ import annotations

import hashlib
import logging
import re

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from ..deps import CurrentUser, Db
from ..jobs import enqueue
from ..model_parts.auth_tokens import EmailToken
from ..model_parts.sessions import UserMfa
from ..models import Firm, User
from ..security import hash_password, mfa_required_for, password_problem, verify_dummy, verify_password
from ..services import auth_tokens as links
from ..services import ratelimit
from ..services.sessions import client_ip

log = logging.getLogger(__name__)
router = APIRouter(prefix="/account", tags=["account"])

# Forgot-password requests from one public address: the 10th inside an hour blocks the address for
# an hour (doubling, at most six). Until ratelimit.RULES lists "forgot" itself, it is added here.
FORGOT_PER_IP = ratelimit.Rule(limit=10, window=3600, block=3600, cap=6 * 3600)
ratelimit.RULES.setdefault("forgot", FORGOT_PER_IP)

EMAIL = re.compile(r"^[^@\s<>\"',;]+@[^@\s<>\"',;]+\.[^@\s<>\"',;]+$")


class ForgotIn(BaseModel):
    email: str = Field(max_length=320)


class TokenIn(BaseModel):
    token: str = Field(max_length=400)


class NewPasswordIn(BaseModel):
    token: str = Field(max_length=400)
    password: str = Field(max_length=4096)


class EmailChangeIn(BaseModel):
    new_email: str = Field(max_length=320)
    password: str = Field(max_length=4096)


def audit(db, request: Request, action: str, user: User | None, entity_id=None, after=None, *, actor: User | None = None) -> None:
    """Write an audit event for an account link; never fails the request."""
    try:
        from .. import audit as audit_log

        with db.begin_nested():
            audit_log.record(db, request, action, "user", entity_id, None, after, user=actor or user,
                             firm_id=getattr(user, "firm_id", None))
    except Exception:
        log.exception("Could not record audit event %s", action)


def bad_link(e: links.TokenError) -> HTTPException:
    return HTTPException(400, str(e))


def firm_json(db, user: User) -> dict | None:
    firm = db.get(Firm, user.firm_id) if user.firm_id else None
    if firm is None:
        return None
    return {"name": firm.name, "slug": firm.slug, "brand_color": firm.brand_color, "logo": firm.logo, "tagline": firm.tagline}


def new_hash(password: str) -> str:
    problem = password_problem(password)
    if problem:
        raise HTTPException(400, problem)
    return hash_password(password)


# ---------------------------------------------------------------- forgot and reset

@router.post("/forgot")
def forgot(body: ForgotIn, request: Request, db: Db):
    """Always the same answer in the same steps, so nobody can learn which emails have a login: the
    request never looks the address up. It counts the caller's address (FORGOT_PER_IP), then queues
    an "account.forgot" job carrying the address, and that job decides whether a link goes out
    (auth_tokens.request_reset: only to an active login of an active firm, at most once a minute and
    five times an hour per login)."""
    ip = client_ip(request)
    # only a public address counts (as for sign-in): behind an unlisted proxy everyone shares one
    keys = [f"forgot:{(ip or 'unknown')[:60]}"] if ratelimit.counts_per_ip(ip) else []
    wait = ratelimit.retry_after(db, keys)
    if wait:
        raise HTTPException(429, "Too many requests from this network. Try again later.", headers={"Retry-After": str(wait)})
    for key in keys:
        ratelimit.record_failure(db, key)  # every request counts, known address or not
    email = body.email.strip().lower()
    if EMAIL.match(email) and len(email) <= 200:
        digest = hashlib.sha256(email.encode()).hexdigest()[:40]
        enqueue(db, "account.forgot", {"email": email, "ip": ip}, dedupe_key=f"account.forgot:{digest}")
    db.commit()
    return {"ok": True}


@router.post("/token")
def read_link(body: TokenIn, db: Db):
    """What a link is for, so its page can greet the person before they use it. Nothing changes."""
    try:
        row, user = links.lookup(db, body.token, ("invite", "reset", "verify", "change_email"))
    except links.TokenError as e:
        raise bad_link(e) from None
    mfa = db.get(UserMfa, user.id)
    return {
        "purpose": row.purpose,
        "name": user.name,
        "email": row.email,
        "role": user.role,
        "expires_at": row.expires_at,
        "firm": firm_json(db, user),
        "two_step": {"required": mfa_required_for(user.role), "on": bool(mfa and mfa.enabled_at)},
    }


@router.post("/reset")
def reset(body: NewPasswordIn, request: Request, db: Db):
    try:
        row, user = links.lookup(db, body.token, ("reset",), lock=True)
    except links.TokenError as e:
        raise bad_link(e) from None
    password_hash = new_hash(body.password)
    n = links.set_password(db, row, user, password_hash)
    # The person who just reset may sign in from here at once, even if guesses blocked this account
    # on this address. Nothing else is cleared: a reset proves only the inbox, so the two-step code
    # counter (mfa:) and the other addresses' blocks stay.
    ratelimit.clear(db, ratelimit.email_ip_key(user.email, client_ip(request)))
    links.notify_password_changed(db, user)
    audit(db, request, "account.reset.done", user, user.id, {"sessions_ended": n})
    db.commit()
    return {"ok": True, "email": user.email, "signed_out": n, "firm": firm_json(db, user)}


# ---------------------------------------------------------------- invites

@router.post("/invite/accept")
def accept_invite(body: NewPasswordIn, request: Request, db: Db):
    """The invited person's own password. The page then signs them in with it through
    POST /auth/login, which also asks for two-step set-up when their role must have it."""
    try:
        row, user = links.lookup(db, body.token, ("invite",), lock=True)
    except links.TokenError as e:
        raise bad_link(e) from None
    password_hash = new_hash(body.password)
    links.set_password(db, row, user, password_hash)
    audit(db, request, "account.invite.accepted", user, user.id)
    db.commit()
    mfa = db.get(UserMfa, user.id)
    return {"ok": True, "email": user.email, "role": user.role, "firm": firm_json(db, user),
            "two_step": {"required": mfa_required_for(user.role), "on": bool(mfa and mfa.enabled_at)}}


# ---------------------------------------------------------------- email verification and change

@router.post("/verify")
def verify(body: TokenIn, request: Request, db: Db):
    try:
        row, user = links.lookup(db, body.token, ("verify", "change_email"), lock=True)
    except links.TokenError as e:
        raise bad_link(e) from None
    old = user.email
    if row.purpose == "change_email":
        taken = db.scalar(select(func.count()).select_from(User).where(User.email == row.email, User.id != user.id))
        if taken:
            raise HTTPException(409, "Another login already uses that email address, so the change cannot be made.")
    email = links.confirm_email(db, row, user)
    try:
        audit(db, request, "account.email.changed" if row.purpose == "change_email" else "account.email.verified", user, user.id,
              {"email": email} if row.purpose == "change_email" else None)
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "Another login already uses that email address, so the change cannot be made.") from None
    return {"ok": True, "purpose": row.purpose, "email": email, "changed": email != old, "firm": firm_json(db, user)}


@router.get("/email")
def my_email(user: CurrentUser, db: Db):
    pending = db.scalar(
        select(EmailToken).where(EmailToken.user_id == user.id, EmailToken.purpose == "change_email",
                                 EmailToken.used_at.is_(None), EmailToken.revoked_at.is_(None), EmailToken.expires_at > links.now())
        .order_by(EmailToken.id.desc()).limit(1)
    )
    return {
        "email": user.email,
        "verified": user.email_verified_at is not None,
        "verified_at": user.email_verified_at,
        "pending_email": pending.email if pending else None,
        "pending_expires_at": pending.expires_at if pending else None,
    }


@router.post("/email/verify")
def send_my_verification(user: CurrentUser, request: Request, db: Db):
    if user.email_verified_at is not None:
        raise HTTPException(400, "Your email address is already confirmed.")
    if links.too_soon(db, user.id, "verify"):
        raise HTTPException(429, "A link was sent a moment ago. Check your inbox, or try again in a minute.")
    row = links.send_verification(db, user)
    audit(db, request, "account.email.verify_sent", user, user.id, {"outbox_id": row.outbox_id})
    db.commit()
    return {"ok": True, "email": user.email}


@router.post("/email")
def change_my_email(body: EmailChangeIn, user: CurrentUser, request: Request, db: Db):
    """A link to the new address; the login moves there only when it is opened. Needs the password."""
    key = ratelimit.user_key("pw", user.id)
    wait = ratelimit.retry_after(db, [key])
    if wait:
        raise HTTPException(429, "Too many wrong attempts. Try again in a few minutes.", headers={"Retry-After": str(wait)})
    if len(body.password) > 200:
        verify_dummy()
        ok = False
    else:
        ok = verify_password(body.password, user.password_hash)
    if not ok:
        ratelimit.record_failure(db, key)
        db.commit()
        raise HTTPException(400, "Current password is wrong")
    ratelimit.clear(db, key)
    new = body.new_email.strip().lower()
    if not EMAIL.match(new) or len(new) > 200:
        raise HTTPException(400, "That does not look like an email address")
    if new == user.email:
        raise HTTPException(400, "That is already your email address")
    if db.scalar(select(func.count()).select_from(User).where(User.email == new)):
        raise HTTPException(400, "Another login already uses that email address")
    if links.too_soon(db, user.id, "change_email"):
        raise HTTPException(429, "A link was sent a moment ago. Check that inbox, or try again in a minute.")
    row = links.send_email_change(db, user, new)
    audit(db, request, "account.email.change_requested", user, user.id, {"new_email": new})
    db.commit()
    return {"ok": True, "pending_email": row.email, "expires_at": row.expires_at}
