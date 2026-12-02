"""Who is asking, and which clients they may see.

Every router takes its client ids from `client_scope`, never straight from the
query string, so a client login can only ever read its own family and a partner
only its own firm.
"""

from typing import Annotated

from fastapi import Cookie, Depends, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.orm import Session

from .db import get_db
from .models import Client, User
from .security import COOKIE, read_token

Db = Annotated[Session, Depends(get_db)]


def current_user(db: Db, token: Annotated[str | None, Cookie(alias=COOKIE)] = None) -> User:
    user_id = read_token(token) if token else None
    user = db.get(User, user_id) if user_id else None
    if not user or not user.is_active:
        raise HTTPException(401, "Sign in to continue")
    return user


CurrentUser = Annotated[User, Depends(current_user)]


def partner(user: CurrentUser) -> User:
    if user.role not in ("partner", "staff"):
        raise HTTPException(403, "Only the firm's team can do this")
    return user


Partner = Annotated[User, Depends(partner)]


def allowed_client_ids(db: Session, user: User) -> list[int] | None:
    """None means every client of the firm (partner/staff). A client login gets
    itself, plus its family when it is the family head."""
    if user.role != "client":
        return None
    me = db.get(Client, user.client_id)
    if not me:
        return []
    if me.is_family_head and me.family_id:
        return list(db.scalars(select(Client.id).where(Client.family_id == me.family_id)))
    return [me.id]


class Scope:
    """The clients a request covers, already checked against the caller."""

    def __init__(self, firm_id: int, client_ids: list[int] | None, arn_id: int | None):
        self.firm_id = firm_id
        self.client_ids = client_ids  # None = whole firm
        self.arn_id = arn_id


def client_scope(
    db: Db,
    user: CurrentUser,
    client_id: Annotated[int | None, Query()] = None,
    family_id: Annotated[int | None, Query()] = None,
    arn_id: Annotated[int | None, Query()] = None,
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
    return Scope(user.firm_id, ids, arn_id)


ClientScope = Annotated[Scope, Depends(client_scope)]


def get_client(db: Session, user: User, client_id: int) -> Client:
    """A client the caller may see, or 404."""
    client = db.get(Client, client_id)
    allowed = allowed_client_ids(db, user)
    if not client or client.firm_id != user.firm_id or (allowed is not None and client_id not in allowed):
        raise HTTPException(404, "Client not found")
    return client
