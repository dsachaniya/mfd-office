"""Data lifecycle: exports, data-principal requests and closing a firm (package P23).

Office (/settings/data):
- GET  /data/overview                    closure state, request counts, the retention timeline
- POST /data/exports                     a firm export (partner, recent two-step) or one investor's
- GET  /data/exports                     exports the caller may download
- GET  /data/exports/{id}/link           a signed link valid until the export expires
- GET  /data/exports/{id}/download       the ZIP (signed link + signed in as someone allowed)
- GET  /data/requests                    the queue (open first, overdue flagged)
- POST /data/requests                    log a request received by phone, letter or email
- PATCH /data/requests/{id}              status, answer, who handles it
- POST /data/requests/{id}/erase         carry out an erasure request (partner, recent two-step)
- POST /data/closure, DELETE /data/closure  close the firm, or change its mind in the grace period

Investor (/my/data):
- GET  /data/mine                        their exports and requests
- POST /data/exports                     "download my data" (their own scope)
- POST /data/requests                    access, correction, erasure or grievance
- POST /data/requests/{id}/withdraw
"""

from __future__ import annotations

from datetime import timedelta
from typing import Annotated, Literal

from fastapi import APIRouter, Cookie, Depends, HTTPException, Query, Request
from fastapi.responses import RedirectResponse, StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select

from .. import audit
from ..deps import CurrentUser, Db, Partner, allowed_client_ids, current_user, get_client, require_recent_mfa
from ..integrations.filestore import no_direct_links_in_support
from ..integrations.storage import NotStored, content_disposition, get_storage, storage_settings
from ..model_parts.data_requests import OPEN_REQUEST_STATUSES, DataExport, DataRequest
from ..model_parts.files import StoredFile
from ..model_parts.sessions import UserMfa
from ..models import Client, Firm, User
from ..security import COOKIE
from ..services import access, data_erasure, data_export, data_requests
from ..services.data_export import ExportRefused, lifecycle_settings

router = APIRouter(prefix="/data", tags=["data"])

RecentMfa = Annotated[User, Depends(require_recent_mfa())]


def _partner_only(user: User) -> None:
    if user.role != "partner":
        raise HTTPException(403, "Only a partner can do this")


def _firm(db, user: User) -> Firm:
    firm = db.get(Firm, user.firm_id) if user.firm_id else None
    if firm is None:
        raise HTTPException(404, "Firm not found")
    return firm


# ---------------------------------------------------------------- overview

def _timeline() -> dict:
    s = lifecycle_settings()
    return {
        "request_due_days": s.request_due_days,
        "export_link_hours": s.export_link_hours,
        "closure_grace_days": s.closure_grace_days,
        "raw_file_days": s.raw_file_days,
        "ledger_hold_years": s.ledger_hold_years,
        "backup_retention_days": s.backup_retention_days,
        "session_days": s.session_days,
        "job_days": s.job_days,
        "billing_retention_years": s.billing_retention_years,
    }


@router.get("/overview")
def overview(db: Db, user: Partner):
    firm = _firm(db, user)
    at = data_export.now()
    base = select(func.count()).select_from(DataRequest).where(
        DataRequest.firm_id == firm.id, DataRequest.status.in_(OPEN_REQUEST_STATUSES))
    soon = at + timedelta(days=lifecycle_settings().request_due_soon_days)
    mfa = db.get(UserMfa, user.id)
    return {
        "firm": {"id": firm.id, "name": firm.name},
        "closure": data_erasure.closure_state(firm, at),
        "requests": {
            "open": db.scalar(base) or 0,
            "overdue": db.scalar(base.where(DataRequest.due_at < at)) or 0,
            "due_soon": db.scalar(base.where(DataRequest.due_at >= at, DataRequest.due_at <= soon)) or 0,
        },
        "timeline": _timeline(),
        "is_partner": user.role == "partner",
        "two_step_on": bool(mfa and mfa.enabled_at),
    }


@router.get("/mine")
def mine(db: Db, user: CurrentUser):
    if user.role != "client":
        raise HTTPException(403, "This page is for investors")
    firm = _firm(db, user)
    ids = allowed_client_ids(db, user) or []
    rows = list(db.scalars(select(DataRequest).where(DataRequest.firm_id == firm.id, DataRequest.client_id.in_(ids))
                           .order_by(DataRequest.created_at.desc(), DataRequest.id.desc())))
    members = dict(db.execute(select(Client.id, Client.name).where(Client.id.in_(ids))).all()) if ids else {}
    return {
        "firm": {"name": firm.name, "contact_email": firm.contact_email, "phone": firm.phone},
        "members": [{"id": i, "name": n, "me": i == user.client_id} for i, n in members.items()],
        "requests": data_requests.rows_json(db, rows),
        "exports": _exports(db, user),
        "timeline": _timeline(),
    }


# ---------------------------------------------------------------- exports

class ExportIn(BaseModel):
    scope: Literal["firm", "client"] = "firm"
    client_id: int | None = None
    include_raw: bool = False


def _exports(db, user: User) -> list[dict]:
    q = select(DataExport).where(DataExport.firm_id == user.firm_id)
    if user.role == "partner":
        office = select(User.id).where(User.firm_id == user.firm_id, User.role.in_(access.OFFICE_ROLES))
        q = q.where(or_(DataExport.requested_by == user.id, DataExport.requested_by.in_(office)))
    else:
        q = q.where(DataExport.requested_by == user.id)
    rows = list(db.scalars(q.order_by(DataExport.created_at.desc(), DataExport.id.desc()).limit(50)))
    names = dict(db.execute(select(Client.id, Client.name).where(Client.id.in_({r.client_id for r in rows if r.client_id}))).all())
    return [data_export.export_json(r) | {"client_name": names.get(r.client_id)} for r in rows]


@router.get("/exports")
def list_exports(db: Db, user: CurrentUser):
    return _exports(db, user)


@router.post("/exports", status_code=202)
def start_export(body: ExportIn, request: Request, db: Db, user: RecentMfa):
    if user.firm_id is None:
        raise HTTPException(403, "The platform owner has no firm data to export")
    client_id = body.client_id
    scope = "client" if user.role == "client" else body.scope
    if user.role != "client" and scope == "client":
        if client_id is None:
            raise HTTPException(400, "Choose the investor whose data to export")
        client_id = get_client(db, user, client_id).id
    try:
        row, created = data_export.start_export(db, user, scope=scope, include_raw=body.include_raw, client_id=client_id)
    except ExportRefused as e:
        raise HTTPException(e.status, str(e)) from None
    if created:
        audit.record(db, request, "data.export.requested", "data_export", row.id,
                     after={"scope": row.scope, "client_id": row.client_id, "include_raw": row.include_raw})
    db.commit()
    return data_export.export_json(row) | {"created": created}


def _visible_export(db, user: User, export_id: int) -> DataExport:
    row = db.get(DataExport, export_id)
    if row is None or not data_export.may_download(db, user, row):
        raise HTTPException(404, "Export not found")
    return row


def _live(row: DataExport) -> DataExport | None:
    return None if row.status != "ready" or row.expires_at is None or row.expires_at <= data_export.now() else row


@router.get("/exports/{export_id}/link")
def export_link(export_id: int, request: Request, db: Db, user: CurrentUser):
    no_direct_links_in_support(request)  # the ZIP cannot be masked, and on S3 it is a presigned URL
    row = _visible_export(db, user, export_id)
    if _live(row) is None:
        raise HTTPException(410, "This export has expired. Make a new one.")
    return {"url": data_export.download_url(row, user.id), "expires_at": row.expires_at}


def optional_user(request: Request, db: Db, token: Annotated[str | None, Cookie(alias=COOKIE)] = None) -> User | None:
    try:
        return current_user(request, db, token)
    except HTTPException as e:
        if e.status_code == 401:
            return None
        raise


@router.get("/exports/{export_id}/download")
def export_download(export_id: int, request: Request, db: Db, user: Annotated[User | None, Depends(optional_user)],
                    token: Annotated[str, Query(min_length=10)]):
    if user is None:  # opened from the email while signed out: sign in, then open the link again
        return RedirectResponse("/login", status_code=303, headers={"Cache-Control": "no-store"})
    no_direct_links_in_support(request)
    row = _visible_export(db, user, export_id)
    if not data_export.check_export_token(token, row, user):
        raise HTTPException(403, "This download link is not valid for you, or has expired.")
    if _live(row) is None:
        raise HTTPException(410, "This export has expired. Make a new one.")
    f = db.get(StoredFile, row.stored_file_id) if row.stored_file_id else None
    if f is None or f.purged_at is not None:
        raise HTTPException(410, "This export is no longer kept. Make a new one.")
    audit.record(db, request, "data.export.download", "data_export", row.id)
    db.commit()
    store = get_storage(f.backend)
    url = store.signed_url(f.storage_key, filename=f.original_name, content_type=f.content_type,
                           expires_in=storage_settings().download_link_seconds)
    if url:
        return RedirectResponse(url, status_code=307, headers={"Cache-Control": "no-store"})
    try:
        body = store.stream(f.storage_key)
    except NotStored:
        raise HTTPException(410, "This export is no longer kept. Make a new one.") from None
    return StreamingResponse(body, media_type="application/zip", headers={
        "Content-Disposition": content_disposition(f.original_name), "Content-Length": str(f.size),
        "X-Content-Type-Options": "nosniff", "Cache-Control": "private, no-store",
    })


# ---------------------------------------------------------------- requests

class RequestIn(BaseModel):
    kind: Literal["access", "correction", "erasure", "grievance"]
    details: str | None = Field(None, max_length=4000)
    client_id: int | None = None


class RequestPatch(BaseModel):
    status: Literal["open", "in_progress", "completed", "rejected"] | None = None
    response: str | None = Field(None, max_length=4000)
    assigned_to: int | None = None


class EraseIn(BaseModel):
    # None: hold the anonymised ledger when the rules say so (DATA_LEDGER_HOLD_YEARS)
    hold: bool | None = None
    response: str | None = Field(None, max_length=4000)


def _office_request(db, user: User, request_id: int) -> DataRequest:
    row = db.get(DataRequest, request_id)
    if row is None or row.firm_id != user.firm_id:
        raise HTTPException(404, "Request not found")
    return row


@router.get("/requests")
def list_requests(db: Db, user: Partner, status: Annotated[Literal["open", "closed", "all"], Query()] = "open"):
    q = select(DataRequest).where(DataRequest.firm_id == user.firm_id)
    if status == "open":
        q = q.where(DataRequest.status.in_(OPEN_REQUEST_STATUSES))
    elif status == "closed":
        q = q.where(DataRequest.status.not_in(OPEN_REQUEST_STATUSES))
    rows = list(db.scalars(q.order_by(DataRequest.due_at, DataRequest.id).limit(500)))
    out = data_requests.rows_json(db, rows)
    out.sort(key=lambda r: (not r["overdue"], r["status"] not in OPEN_REQUEST_STATUSES, str(r["due_at"])))
    return out


@router.post("/requests", status_code=201)
def create_request(body: RequestIn, db: Db, user: CurrentUser):
    firm = _firm(db, user)
    if user.role == "client":
        allowed = allowed_client_ids(db, user) or []
        client_id = body.client_id or user.client_id
        if client_id not in allowed:
            raise HTTPException(404, "Client not found")
        client, channel = db.get(Client, client_id), "investor"
    elif user.role in access.OFFICE_ROLES:
        if body.client_id is None:
            raise HTTPException(400, "Choose the investor the request is from")
        client, channel = get_client(db, user, body.client_id), "office"
    else:
        raise HTTPException(403, "Only a firm's team or its investors can make data requests")
    open_same = db.scalar(select(DataRequest.id).where(
        DataRequest.firm_id == firm.id, DataRequest.client_id == client.id, DataRequest.kind == body.kind,
        DataRequest.status.in_(OPEN_REQUEST_STATUSES)).limit(1))
    if open_same:
        raise HTTPException(409, "A request like this is already open. It will be answered by its due date.")
    row = data_requests.create(db, firm, client, body.kind, body.details, user, channel)
    db.commit()
    return data_requests.rows_json(db, [row])[0]


@router.post("/requests/{request_id}/withdraw")
def withdraw_request(request_id: int, db: Db, user: CurrentUser):
    row = db.get(DataRequest, request_id)
    allowed = allowed_client_ids(db, user) if user.role == "client" else []
    if row is None or row.firm_id != user.firm_id or row.client_id not in (allowed or []):
        raise HTTPException(404, "Request not found")
    if row.status not in OPEN_REQUEST_STATUSES:
        raise HTTPException(409, "This request is already closed")
    row.status = "withdrawn"
    row.closed_at = data_export.now()
    row.closed_by = user.id
    db.commit()
    return data_requests.rows_json(db, [row])[0]


@router.patch("/requests/{request_id}")
def update_request(request_id: int, body: RequestPatch, db: Db, user: Partner):
    firm = _firm(db, user)
    row = _office_request(db, user, request_id)
    if row.status not in OPEN_REQUEST_STATUSES and body.status in ("open", "in_progress", "completed", "rejected"):
        raise HTTPException(409, "This request is already closed")
    if body.assigned_to is not None:
        member = db.get(User, body.assigned_to)
        if member is None or member.firm_id != user.firm_id or member.role not in access.OFFICE_ROLES:
            raise HTTPException(400, "Choose someone in your team")
        row.assigned_to = member.id
    if body.status in ("completed", "rejected"):
        if body.status == "completed" and row.kind == "erasure":
            raise HTTPException(400, "Use Erase to carry out an erasure request; that also completes it.")
        data_requests.close(db, firm, row, body.status, body.response, user)
    else:
        if body.status is not None:
            row.status = body.status
        if body.response is not None:
            row.response = body.response.strip() or None
    db.commit()
    return data_requests.rows_json(db, [row])[0]


@router.post("/requests/{request_id}/erase")
def erase(request_id: int, body: EraseIn, request: Request, db: Db, user: RecentMfa):
    _partner_only(user)
    firm = _firm(db, user)
    row = _office_request(db, user, request_id)
    if row.kind != "erasure":
        raise HTTPException(400, "Only an erasure request can erase an investor's data")
    if row.status not in OPEN_REQUEST_STATUSES:
        raise HTTPException(409, "This request is already closed")
    client = db.get(Client, row.client_id) if row.client_id else None
    if client is None or client.firm_id != firm.id:
        raise HTTPException(404, "The investor is no longer on file")
    to = data_requests.investor_address(db, row)
    result = data_erasure.erase_client(db, client, hold=body.hold, actor=user, request=request, request_id=row.id)
    db.refresh(row)
    row.result = result
    answer = body.response or (
        "Your personal data has been erased and your sign-in removed. "
        + ("Your transaction records are kept without your name or contact details, as the law requires a "
           "distributor to keep them for some years." if result["hold"] else "Your records with us have been deleted.")
        + " We keep only a one-way code of your PAN and folio numbers, which cannot be turned back into them, "
          "so that the fund registrars' files do not add you again."
    )
    data_requests.close(db, firm, row, "completed", answer, user, to=to)
    db.commit()
    return data_requests.rows_json(db, [row])[0]


# ---------------------------------------------------------------- closing the firm

class CloseIn(BaseModel):
    firm_name: str = Field(min_length=1, max_length=200)


@router.post("/closure")
def close_firm(body: CloseIn, request: Request, db: Db, user: RecentMfa):
    _partner_only(user)
    firm = _firm(db, user)
    if " ".join(body.firm_name.split()).casefold() != " ".join(firm.name.split()).casefold():
        raise HTTPException(400, "Type the firm's name exactly as it is shown to confirm")
    state = data_erasure.request_closure(db, firm, user, request)
    db.commit()
    return state


@router.delete("/closure")
def cancel_close(request: Request, db: Db, user: RecentMfa):
    _partner_only(user)
    firm = _firm(db, user)
    state = data_erasure.cancel_closure(db, firm, user, request)
    db.commit()
    return state
