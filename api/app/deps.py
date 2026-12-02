"""Who is asking, and which clients they may see.

Every router takes its client ids from `client_scope`, never straight from the
query string, so a client login can only ever read its own family and a partner
only its own firm.
"""

from datetime import UTC, datetime, timedelta
from typing import Annotated

from fastapi import Cookie, Depends, HTTPException, Query, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from .db import get_db
from .model_parts.sessions import UserMfa
from .models import Client, User
from .security import COOKIE, auth_settings, mfa_required_for, read_claims
from .services import access, impersonation, sessions

Db = Annotated[Session, Depends(get_db)]

SIGN_IN_AGAIN = {
    "firm_off": "This account is switched off. Contact support.",
    "idle": "You were signed out after a period of no activity. Sign in again.",
    "mfa": "Sign in again with two-step verification.",
}


def current_user(request: Request, db: Db, token: Annotated[str | None, Cookie(alias=COOKIE)] = None) -> User:
    """The signed-in user. The cookie's session must be open (not signed out, idle, expired or ended
    by a password change), the user active, the token's version current and the firm switched on.
    The session row is left on `request.state.auth_session` for require_recent_mfa."""
    claims = read_claims(token) if token else None
    if not claims:
        raise HTTPException(401, "Sign in to continue")
    found = sessions.check(db, claims)
    if isinstance(found, str):
        raise HTTPException(401, SIGN_IN_AGAIN.get(found, "Sign in to continue"))
    user, row = found
    request.state.auth_session = row
    request.state.user_id = user.id
    request.state.firm_id = user.firm_id
    # RMs, sub-brokers and branch-limited staff: every query on this session sees only their clients
    access.scope_session(db, user)
    # support sessions: read-only unless the partner allowed changes, and every read is on the record
    impersonation.enforce(db, request, user)
    return user


CurrentUser = Annotated[User, Depends(current_user)]


def require_recent_mfa(minutes: int | None = None):
    """A dependency for sensitive actions (saving RTA passwords, billing, deleting data): the caller
    must have passed two-step verification in this session within `minutes`
    (MFA_RECENT_MINUTES, 15, by default).

        @router.post("/rta/credentials")
        def save(user: Annotated[User, Depends(require_recent_mfa(10))], ...): ...

    Someone without two-step verification passes unless their role must use it
    (MFA_REQUIRED_ROLES); then they are told to turn it on. A refusal is a 403 with the header
    `X-MFA-Required: recent` (confirm a code at POST /api/auth/mfa/confirm, then retry) or
    `X-MFA-Required: enrol` (turn it on first)."""
    window = timedelta(minutes=minutes if minutes is not None else auth_settings.mfa_recent_minutes)

    def check(request: Request, db: Db, user: CurrentUser) -> User:
        mfa = db.get(UserMfa, user.id)
        if mfa is None or mfa.enabled_at is None:
            if mfa_required_for(user.role):
                raise HTTPException(403, "Turn on two-step verification to do this.", headers={"X-MFA-Required": "enrol"})
            return user
        row = getattr(request.state, "auth_session", None)
        at = row.mfa_at if row is not None else None
        if at is None or at < datetime.now(UTC) - window:
            raise HTTPException(403, "Enter a code from your authenticator app to continue.", headers={"X-MFA-Required": "recent"})
        return user

    return check


RecentMfa = Annotated[User, Depends(require_recent_mfa())]


def partner(user: CurrentUser) -> User:
    if user.role not in access.OFFICE_ROLES:
        raise HTTPException(403, "Only the firm's team can do this")
    return user


Partner = Annotated[User, Depends(partner)]


def allowed_client_ids(db: Session, user: User) -> list[int] | None:
    """None means every client of the firm (partner, and staff whose scope is the whole firm). An RM,
    a sub-broker or branch-limited staff get their own clients; a client login gets itself, plus its
    family when it is the family head."""
    if user.role != "client":
        return access.visible_client_ids(db, user)
    me = db.get(Client, user.client_id)
    if not me:
        return []
    if me.is_family_head and me.family_id:
        return list(db.scalars(select(Client.id).where(Client.family_id == me.family_id)))
    return [me.id]


class Scope:
    """The clients a request covers, already checked against the caller."""

    def __init__(self, firm_id: int, client_ids: list[int] | None, arn_id: int | None, held: str = "agent"):
        self.firm_id = firm_id
        self.client_ids = client_ids  # None = whole firm
        self.arn_id = arn_id
        # "agent": only what was bought through the firm (its business numbers).
        # "all": also what the investor holds elsewhere. "external": only that.
        self.held = held


def client_scope(
    db: Db,
    user: CurrentUser,
    client_id: Annotated[int | None, Query()] = None,
    family_id: Annotated[int | None, Query()] = None,
    arn_id: Annotated[int | None, Query()] = None,
    held: Annotated[str | None, Query(pattern="^(agent|all|external)$")] = None,
) -> Scope:
    allowed = allowed_client_ids(db, user)
    ids: list[int] | None = allowed
    if client_id is not None:
        owner = db.get(Client, client_id)
        if not owner or owner.firm_id != user.firm_id or (allowed is not None and client_id not in allowed):
            raise HTTPException(404, "Client not found")
        ids = [client_id]
    elif family_id is not None:
        members = list(
            db.scalars(select(Client.id).where(Client.family_id == family_id, Client.firm_id == user.firm_id))
        )
        ids = members if allowed is None else [i for i in members if i in allowed]
        if not ids:
            raise HTTPException(404, "Family not found")
    if user.role == "client":
        arn_id = None
    # An investor sees everything they own unless they ask otherwise; the office sees its own business.
    return Scope(user.firm_id, ids, arn_id, held or ("all" if user.role == "client" else "agent"))


ClientScope = Annotated[Scope, Depends(client_scope)]


def get_client(db: Session, user: User, client_id: int) -> Client:
    """A client the caller may see, or 404."""
    client = db.get(Client, client_id)
    allowed = allowed_client_ids(db, user)
    if not client or client.firm_id != user.firm_id or (allowed is not None and client_id not in allowed):
        raise HTTPException(404, "Client not found")
    return client
