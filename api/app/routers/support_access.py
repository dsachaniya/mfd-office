"""Support access, the agent's side, and the support session itself.

- GET    /support-access              the firm's open grant, its past grants and who looked when
- POST   /support-access              a partner lets the platform owner in (24 hours by default)
- DELETE /support-access/{grant_id}   end it now; open support sessions stop at once
- GET    /impersonation/status        for the banner: is this a support session, whose, until when
- POST   /impersonation/end           end the support session; the owner's own session comes back
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import select

from .. import audit
from ..deps import Db, Partner, require_recent_mfa
from ..model_parts.sessions import UserSession
from ..model_parts.support_access import SupportGrant, SupportSession
from ..models import Firm, User
from ..security import clear_session_cookie, set_session_cookie
from ..services import impersonation

router = APIRouter(tags=["support"])


def granting_partner(user: Annotated[User, Depends(require_recent_mfa())]) -> User:
    if user.role != "partner":
        raise HTTPException(403, "Only a partner can give or end support access")
    return user


GrantingPartner = Annotated[User, Depends(granting_partner)]


class GrantIn(BaseModel):
    hours: int | None = Field(default=None, ge=1, le=24 * 30)
    allow_write: bool = False
    note: str | None = Field(default=None, max_length=300)


@router.get("/support-access")
def overview(db: Db, user: Partner):
    if impersonation.sweep(db, user.firm_id):  # visits that ended by sign-out or running out show as ended
        db.commit()
    grants = list(db.scalars(select(SupportGrant).where(SupportGrant.firm_id == user.firm_id)
                             .order_by(SupportGrant.id.desc()).limit(20)))
    support = list(db.scalars(select(SupportSession).where(SupportSession.firm_id == user.firm_id)
                              .order_by(SupportSession.started_at.desc()).limit(50)))
    names = impersonation.user_names(db, {g.granted_by for g in grants} | {g.revoked_by for g in grants}
                                     | {s.impersonator_id for s in support} | {s.target_user_id for s in support})
    current = impersonation.open_grant(db, user.firm_id)
    s = impersonation.support_settings
    return {
        "can_change": user.role == "partner",
        "open": impersonation.grant_json(current, names),
        "grants": [impersonation.grant_json(g, names) for g in grants],
        "sessions": [impersonation.session_json(x, names) for x in support],
        "default_hours": s.grant_hours, "max_hours": s.grant_max_hours, "session_minutes": s.session_minutes,
    }


@router.post("/support-access", status_code=201)
def give(body: GrantIn, request: Request, db: Db, user: GrantingPartner):
    try:
        g = impersonation.grant(db, user.firm_id, user, hours=body.hours, allow_write=body.allow_write, note=body.note)
    except impersonation.SupportError as e:
        raise e.http() from None
    audit.record(db, request, "support.grant", "support_grant", g.id,
                 after={"expires_at": g.expires_at.isoformat(), "allow_write": g.allow_write, "note": g.note},
                 user=user, firm_id=user.firm_id)
    db.commit()
    return impersonation.grant_json(g, {user.id: user.name})


@router.delete("/support-access/{grant_id}")
def revoke(grant_id: int, request: Request, db: Db, user: GrantingPartner):
    g = db.get(SupportGrant, grant_id)
    if g is None or g.firm_id != user.firm_id:
        raise HTTPException(404, "Not found")
    ended = impersonation.revoke_grant(db, g, user)
    audit.record(db, request, "support.revoke", "support_grant", g.id, after={"sessions_ended": ended},
                 user=user, firm_id=user.firm_id)
    db.commit()
    return {**impersonation.grant_json(g, {user.id: user.name}), "sessions_ended": ended}


@router.get("/impersonation/status")
def status(request: Request, db: Db):
    """{"active": false} for an ordinary sign-in. Reads the cookie itself, so it answers (and is not
    recorded as a look at the firm) whatever the session."""
    claims = impersonation.claims_of(request, expired_ok=True)  # a run-out support cookie still says "ended"
    if not claims or claims.get("imp") is None:
        return {"active": False}
    ss = impersonation.support_session_for(db, request)
    row = db.get(UserSession, ss.session_id) if ss is not None and ss.session_id else None
    if (ss is None or ss.ended_at is not None or row is None or row.revoked_at is not None
            or impersonation._aware(row.expires_at) <= impersonation.now()):
        return {"active": False, "ended": True}
    names = impersonation.user_names(db, {ss.impersonator_id, ss.target_user_id})
    firm = db.get(Firm, ss.firm_id)
    g = db.get(SupportGrant, ss.grant_id)
    return {
        "active": True, "read_only": ss.read_only, "impersonator": names.get(ss.impersonator_id),
        "as_user": names.get(ss.target_user_id), "firm": firm.name if firm else None, "firm_id": ss.firm_id,
        "started_at": ss.started_at, "ends_at": min(row.expires_at, g.expires_at) if g else row.expires_at,
        "reason": ss.reason,
    }


@router.post("/impersonation/end")
def end(request: Request, response: Response, db: Db):
    """End the support session in this browser. The owner's own session comes back when it is still
    open; otherwise the cookie is cleared and they sign in again."""
    ss, token = impersonation.end(db, request, "ended")
    if ss is None:
        raise HTTPException(400, "This is not a support session")
    audit.record(db, request, "support.end", "support_session", ss.id,
                 user=db.get(User, ss.impersonator_id) if ss.impersonator_id else None, firm_id=ss.firm_id)
    db.commit()
    if token:
        set_session_cookie(response, token)
    else:
        clear_session_cookie(response)
    return {"ok": True, "back_to_console": bool(token), "firm_id": ss.firm_id}
