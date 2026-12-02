"""Self-serve agent signup, the owner's approvals queue and the new office's checklist (package P32).

Public (no session; throttled per address):
    GET  /signup/config                 what the form needs: states, the bot check, the Terms versions
    POST /signup                        apply: firm, name, email, mobile, state, GSTIN, ARN, password, Terms
    POST /signup/resend                 email: a new verify link (always answers ok)
    POST /signup/verify                 token (from the email): returns an upload token
    POST /signup/resume                 email, password: where the application stands (+ an upload token)
    GET  /signup/application            X-Signup-Token: the application as the applicant sees it
    POST /signup/arn-card               X-Signup-Token, file: the ARN card; the application waits for review

Platform owner:
    GET  /admin/approvals?status=       pending_review (default) | unfinished | approved | rejected | all
    GET  /admin/approvals/{id}
    GET  /admin/approvals/{id}/arn-card the uploaded card
    POST /admin/approvals/{id}/approve  the firm opens with a trial; the applicant is emailed
    POST /admin/approvals/{id}/reject   reason: emailed to the applicant, who cannot sign in

The office (partner or staff):
    GET    /onboarding                  the set-up checklist
    PUT    /onboarding/{item}/skip      a partner skips a step
    DELETE /onboarding/{item}/skip      and takes it back
"""

from __future__ import annotations

from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, File, Header, HTTPException, Query, Request, Response, UploadFile
from pydantic import BaseModel, Field

from ..deps import CurrentUser, Db, Partner
from ..integrations import filestore
from ..integrations.storage import content_disposition
from ..model_parts.files import StoredFile
from ..models import User
from ..services import signup as svc
from ..services.sessions import client_ip, user_agent

router = APIRouter(tags=["signup"])

TOKEN_HEADER = "X-Signup-Token"


def owner(user: CurrentUser) -> User:
    if user.role != "owner":
        raise HTTPException(403, "Only the platform owner can do this")
    return user


Owner = Annotated[User, Depends(owner)]


class SignupIn(BaseModel):
    firm_name: str = Field(max_length=160)
    name: str = Field(max_length=160)
    # roomy on purpose: svc.clean_email refuses over 160 characters (firms.contact_email) with a plain
    # "Enter a valid email address" instead of the form-level 422
    email: str = Field(max_length=320)
    mobile: str = Field(max_length=30)
    state_code: str = Field(max_length=2)
    gstin: str | None = Field(default=None, max_length=20)
    arn: str = Field(max_length=30)
    arn_valid_till: date
    euin: str | None = Field(default=None, max_length=20)
    password: str = Field(max_length=4096)
    accept_terms: bool = False
    turnstile_token: str | None = Field(default=None, max_length=4096)


class EmailIn(BaseModel):
    email: str = Field(max_length=320)


class TokenIn(BaseModel):
    token: str = Field(max_length=300)


class ResumeIn(BaseModel):
    email: str = Field(max_length=320)
    password: str = Field(max_length=4096)


class RejectIn(BaseModel):
    reason: str = Field(max_length=2000)


def _open() -> None:
    if not svc.signup_settings.enabled:
        raise HTTPException(403, "Signing up is closed for now. Write to us and we will set up your office.")


# ---------------------------------------------------------------- the applicant

@router.get("/signup/config")
def config():
    return svc.public_config()


@router.post("/signup", status_code=201)
def apply(body: SignupIn, request: Request, db: Db):
    _open()
    ip = client_ip(request)
    svc.check_throttle(db, ip, "signup")
    # the form's own checks first: a Turnstile answer works once, so a typo must not use it up
    form = svc.check_form(svc.SignupForm(**body.model_dump(exclude={"turnstile_token"})))
    if not svc.turnstile_ok(body.turnstile_token, ip):
        raise HTTPException(400, "The check that you are a person did not pass. Try it again.")
    app = svc.apply(db, request, form, ip=ip, user_agent=user_agent(request))
    return {"status": app.status, "email": form.email}


@router.post("/signup/resend")
def resend(body: EmailIn, request: Request, db: Db):
    ip = client_ip(request)
    svc.check_throttle(db, ip, "resend")
    svc.count_attempt(db, ip, "resend")
    svc.resend(db, body.email)
    return {"ok": True}


@router.post("/signup/verify")
def verify(body: TokenIn, db: Db):
    app, token = svc.verify(db, body.token)
    return {**svc.applicant_view(db, app), "upload_token": token}


@router.post("/signup/resume")
def resume(body: ResumeIn, request: Request, db: Db):
    ip = client_ip(request)
    svc.check_throttle(db, ip, "resume")
    try:
        app, token = svc.resume(db, body.email, body.password)
    except HTTPException:
        db.rollback()
        svc.count_attempt(db, ip, "resume")
        raise
    return {**svc.applicant_view(db, app), "upload_token": token}


@router.get("/signup/application")
def application(db: Db, token: Annotated[str | None, Header(alias=TOKEN_HEADER)] = None):
    app = svc.by_upload_token(db, token)
    return svc.applicant_view(db, app)


@router.post("/signup/arn-card")
def arn_card(request: Request, db: Db, file: Annotated[UploadFile, File()],
             token: Annotated[str | None, Header(alias=TOKEN_HEADER)] = None):
    app = svc.by_upload_token(db, token, lock=True)
    cap = svc.signup_settings.max_card_mb * filestore.MB
    data = file.file.read(cap + 1)
    app = svc.save_card(db, request, app, data, file.filename)
    return svc.applicant_view(db, app)


# ---------------------------------------------------------------- the platform owner

@router.get("/admin/approvals")
def approvals(db: Db, user: Owner,
              status: Annotated[str, Query(pattern="^(pending_review|unfinished|approved|rejected|all)$")] = "pending_review"):
    return svc.owner_list(db, None if status == "all" else status)


@router.get("/admin/approvals/{app_id}")
def approval(app_id: int, db: Db, user: Owner):
    return svc.owner_row(db, svc.get_application(db, app_id), detail=True)


@router.get("/admin/approvals/{app_id}/arn-card")
def approval_card(app_id: int, db: Db, user: Owner):
    app = svc.get_application(db, app_id)
    card = db.get(StoredFile, app.arn_card_file_id) if app.arn_card_file_id else None
    if card is None or card.deleted_at is not None or card.purged_at is not None:
        raise HTTPException(404, "No ARN card was uploaded")
    data = filestore.read_bytes(card)
    ctype = filestore.served_type(card.content_type)
    disposition = content_disposition(card.original_name)
    if ctype in svc.CARD_TYPES:  # a PDF or image opens in the browser tab
        disposition = disposition.replace("attachment", "inline", 1)
    return Response(data, media_type=ctype, headers={
        "Content-Disposition": disposition, "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
    })


@router.post("/admin/approvals/{app_id}/approve")
def approve(app_id: int, request: Request, db: Db, user: Owner):
    app = svc.approve(db, request, svc.get_application(db, app_id, lock=True), user)
    return svc.owner_row(db, app, detail=True)


@router.post("/admin/approvals/{app_id}/reject")
def reject(app_id: int, body: RejectIn, request: Request, db: Db, user: Owner):
    app = svc.reject(db, request, svc.get_application(db, app_id, lock=True), user, body.reason)
    return svc.owner_row(db, app, detail=True)


# ---------------------------------------------------------------- the new office

@router.get("/onboarding")
def onboarding(db: Db, user: Partner):
    return svc.checklist(db, user)


@router.put("/onboarding/{item}/skip")
def skip(item: str, db: Db, user: Partner):
    svc.skip(db, user, item, True)
    return svc.checklist(db, user)


@router.delete("/onboarding/{item}/skip")
def unskip(item: str, db: Db, user: Partner):
    svc.skip(db, user, item, False)
    return svc.checklist(db, user)
