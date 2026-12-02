"""DPDP notice and consent (app/services/consent.py does the work).

Everyone signed in
- GET  /consent/status                      what the gate needs: nothing, the Terms (office) or the notice (investor)

Investors
- GET  /consent/me                          the notice, each purpose's state and the history (/my/privacy)
- POST /consent/me/decide                   the gate's answer: {notice_id, purposes: [...]}
- POST /consent/me/{purpose}/give           agree to one purpose under the current notice
- POST /consent/me/{purpose}/withdraw       withdraw it

The office
- GET  /consent/terms                       whether the firm has accepted the current Terms and DPA
- POST /consent/terms/accept                a partner accepts them: {terms_version, dpa_version}
- GET  /consent/notice                      the notice in force, its versions, the firm's defaults
- GET  /consent/notice/{version}            one version as published
- POST /consent/notice                      a partner publishes a new version (everyone is asked again)
- GET  /consent/summary                     how many investors agreed to what, and the latest changes
- GET  /consent/clients/{client_id}         one investor's records
- GET  /consent/export.csv                  every record of the firm (partner)

/api/consent/* is open while the gate is closed, so the office routes check the Terms themselves.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy import select

from .. import audit
from ..deps import CurrentUser, Db, Partner, get_client
from ..model_parts.consent import ConsentNotice
from ..models import Firm, User
from ..services import consent as svc

router = APIRouter(prefix="/consent", tags=["consent"])
IST = ZoneInfo("Asia/Kolkata")


def office(db: Db, user: Partner) -> User:
    svc.require_terms(db, user)
    return user


def partner_with_terms(user: Annotated[User, Depends(office)]) -> User:
    if user.role != "partner":
        raise HTTPException(403, "Only a partner can do this")
    return user


Office = Annotated[User, Depends(office)]
PartnerWithTerms = Annotated[User, Depends(partner_with_terms)]


def _firm(db, user: User) -> Firm:
    firm = db.get(Firm, user.firm_id) if user.firm_id else None
    if firm is None:
        raise HTTPException(404, "Firm not found")
    return firm


# ---------------------------------------------------------------- the gate

@router.get("/status")
def status(db: Db, user: CurrentUser):
    if user.role in svc.OFFICE_ROLES:
        terms = svc.terms_status(db, user)
        # accepted before, but not this version: the pages say the terms were updated
        terms["updated"] = not terms["accepted"] and any(h["purpose"] == "terms" for h in terms.pop("history"))
        # the pages ask whatever CONSENT_ENFORCE says; that setting only decides whether the API refuses too
        return {"audience": "office", "required": None if terms["accepted"] else "terms", "terms": terms}
    if user.role == "client":
        needs = svc.needs_notice(db, user)
        out = {"audience": "client", "required": "notice" if needs else None}
        if needs:
            firm = _firm(db, user)
            out["notice"] = svc.notice_json(svc.current_notice(db, firm))
        db.commit()
        return out
    return {"audience": user.role, "required": None}


# ---------------------------------------------------------------- investors

class Decision(BaseModel):
    notice_id: int
    purposes: list[str] = Field(default_factory=list, max_length=10)


@router.get("/me")
def mine(db: Db, user: CurrentUser):
    out = svc.investor_view(db, user)
    db.commit()
    return out


@router.post("/me/decide")
def decide(body: Decision, request: Request, db: Db, user: CurrentUser):
    out = svc.decide(db, request, user, body.notice_id, body.purposes)
    db.commit()
    return out


@router.post("/me/{purpose}/give")
def give(purpose: str, request: Request, db: Db, user: CurrentUser):
    row = svc.give(db, request, user, purpose)
    db.commit()
    return {"changed": row is not None, "purpose": purpose}


@router.post("/me/{purpose}/withdraw")
def withdraw(purpose: str, request: Request, db: Db, user: CurrentUser):
    row = svc.withdraw(db, request, user, purpose)
    db.commit()
    return {"changed": row is not None, "purpose": purpose}


# ---------------------------------------------------------------- the office

class Acceptance(BaseModel):
    terms_version: str = Field(max_length=40)
    dpa_version: str = Field(max_length=40)


@router.get("/terms")
def terms(db: Db, user: Partner):
    return svc.terms_status(db, user)


@router.post("/terms/accept")
def accept(body: Acceptance, request: Request, db: Db, user: Partner):
    s = svc.consent_settings
    if body.terms_version != s.terms_version or body.dpa_version != s.dpa_version:
        raise HTTPException(409, "The terms have been updated since you opened them. Reload and read the new version.")
    svc.accept_terms(db, request, _firm(db, user), user)
    db.commit()
    return svc.terms_status(db, user)


class Grievance(BaseModel):
    grievance_name: str | None = Field(default=None, max_length=160)
    grievance_email: str | None = Field(default=None, max_length=200)
    grievance_phone: str | None = Field(default=None, max_length=30)


@router.get("/notice")
def notice(db: Db, user: Office):
    firm = _firm(db, user)
    current = svc.current_notice(db, firm)
    versions = db.scalars(select(ConsentNotice).where(ConsentNotice.firm_id == firm.id)
                          .order_by(ConsentNotice.version.desc())).all()
    names = {u.id: u.name for u in db.scalars(select(User).where(
        User.id.in_({v.published_by for v in versions if v.published_by})))}
    db.commit()
    return {
        "current": svc.notice_json(current),
        "versions": [{**svc.notice_json(v, content=False), "published_by": names.get(v.published_by)} for v in versions],
        "defaults": svc.default_grievance(firm),
        "firm_name": firm.name,
        "firm_name_changed": current.firm_name != firm.name,
        "can_publish": user.role == "partner",
    }


@router.get("/notice/{version}")
def notice_version(version: int, db: Db, user: Office):
    row = db.scalar(select(ConsentNotice).where(ConsentNotice.firm_id == user.firm_id, ConsentNotice.version == version))
    if row is None:
        raise HTTPException(404, "There is no such version")
    return svc.notice_json(row)


@router.post("/notice")
def publish(body: Grievance, request: Request, db: Db, user: PartnerWithTerms):
    from ..services.mailer import valid_address

    if body.grievance_email and body.grievance_email.strip() and not valid_address(body.grievance_email):
        raise HTTPException(422, "Enter a valid email address for privacy questions")
    if not ((body.grievance_email or "").strip() or (body.grievance_phone or "").strip()):
        raise HTTPException(422, "Give an email address or a phone number investors can reach about privacy")
    firm = _firm(db, user)
    row = svc.publish_notice(db, firm, user, body.grievance_name, body.grievance_email, body.grievance_phone)
    audit.record(db, request, "consent.notice.publish", "consent_notice", row.id,
                 after={"version": row.version, "grievance_name": row.grievance_name,
                        "grievance_email": row.grievance_email, "grievance_phone": row.grievance_phone}, user=user)
    db.commit()
    return svc.notice_json(row)


@router.get("/summary")
def summary(db: Db, user: Office):
    out = svc.summary(db, _firm(db, user))
    db.commit()
    return out


@router.get("/clients/{client_id}")
def client_records(client_id: int, db: Db, user: Office):
    client = get_client(db, user, client_id)
    return {"client_id": client.id, "name": client.name, "records": svc.history(db, user.firm_id, client_id=client.id)}


@router.get("/export.csv")
def export(request: Request, db: Db, user: PartnerWithTerms):
    body = svc.export_csv(db, user.firm_id)
    audit.record(db, request, "consent.export", "firm", user.firm_id, user=user)
    db.commit()
    stamp = datetime.now(IST).strftime("%Y-%m-%d")
    return Response(body, media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="consents-{stamp}.csv"'})
