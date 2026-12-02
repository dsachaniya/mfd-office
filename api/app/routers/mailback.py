"""RTA level 3: registrar mailback credentials, schedules and the request log. Office only.

- GET    /mailback/status                   mode (mock | live | off), whether live requests work (never, today),
                                            the report sets, the consent wording, each registrar's saved fields
- PUT    /mailback/credentials/{rta}        save (partner only, two-step verification on and confirmed in the
                                            last 15 minutes; a consent tick each time)
- DELETE /mailback/credentials/{rta}        remove them (same rule)
- GET    /mailback/schedules                this firm's schedules
- POST   /mailback/schedules                add one; PATCH / DELETE /mailback/schedules/{id}
- POST   /mailback/schedules/{id}/run       ask for its reports now
- GET    /mailback/requests                 the request log: reference, status, expected arrival, the upload it came as
- POST   /mailback/requests/check           match files that arrived and mark missing ones overdue, now

Credentials are write-only: no response, log line or audit event carries one. The request body keeps
them under `credentials`, which the audit log removes whole.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from .. import audit
from ..deps import Db, Partner, require_recent_mfa
from ..integrations.mailback import effective_mode, mailback_settings
from ..integrations.mailback.cams_live import NOT_ENABLED as CAMS_NOT_ENABLED
from ..integrations.mailback.kfintech_live import NOT_ENABLED as KFIN_NOT_ENABLED
from ..model_parts.rta_credentials import MailbackRequest, MailbackSchedule, RtaCredential
from ..model_parts.sessions import UserMfa
from ..models import RtaUpload, User
from ..services import mailback_schedule as mb

router = APIRouter(prefix="/mailback", tags=["mailback"])


def which_rta(value: str) -> str:
    rta = value.strip().upper()
    if rta in ("KFIN", "KARVY"):
        rta = "KFINTECH"
    if rta not in mb.NEEDED:
        raise HTTPException(400, "Choose the registrar: CAMS or KFintech")
    return rta


def refused(e: mb.MailbackRefused) -> HTTPException:
    return HTTPException(404 if "not found" in str(e).lower() else 400, str(e))


def credential_editor(request: Request, db: Db, user: Partner) -> User:
    """A partner (not staff) with two-step verification on, confirmed in this session recently."""
    if user.role != "partner":
        raise HTTPException(403, "Only a partner can change registrar credentials.")
    mfa = db.get(UserMfa, user.id)
    if mfa is None or mfa.enabled_at is None:
        raise HTTPException(403, "Turn on two-step verification (Account → Two-step verification) to save registrar credentials.",
                            headers={"X-MFA-Required": "enrol"})
    return require_recent_mfa()(request, db, user)


CredentialEditor = Annotated[User, Depends(credential_editor)]


def _names(db, ids) -> dict[int, str]:
    ids = {i for i in ids if i}
    return dict(db.execute(select(User.id, User.name).where(User.id.in_(ids))).all()) if ids else {}


def _credentials(db, firm_id: int) -> list[dict]:
    rows = {c.rta: c for c in db.scalars(select(RtaCredential).where(RtaCredential.firm_id == firm_id))}
    names = _names(db, [x for c in rows.values() for x in (c.consent_by, c.updated_by)])
    return [mb.credential_view(rows.get(rta), rta, names) for rta in ("CAMS", "KFINTECH")]


# ---------------------------------------------------------------- status

@router.get("/status")
def status(db: Db, user: Partner):
    mode = effective_mode()
    mfa = db.get(UserMfa, user.id)
    return {
        "mode": mode,
        "configured_mode": mailback_settings.mode,
        "live_enabled": False,  # no live adapter is built; both are stubs that refuse
        "live_permission_recorded": bool(mailback_settings.live_permission.strip()),
        "live_message": {"CAMS": CAMS_NOT_ENABLED, "KFINTECH": KFIN_NOT_ENABLED},
        "simulated": mode == "mock",
        "expected_hours": mailback_settings.expected_hours,
        "overdue_hours": mailback_settings.overdue_hours,
        "consent_text": mb.CONSENT_TEXT,
        "consent_version": mb.CONSENT_VERSION,
        "reports": {rta: [{"code": r.code, "name": r.name, "options": dict(r.options)} for r in mb.reports_of(rta)]
                    for rta in ("CAMS", "KFINTECH")},
        "credentials": _credentials(db, user.firm_id),
        "can_edit_credentials": user.role == "partner",
        "two_step_on": bool(mfa and mfa.enabled_at),
        "counts": mb.counts(db, user.firm_id),
    }


# ---------------------------------------------------------------- credentials

class CredentialValues(BaseModel):
    registered_email: str | None = Field(None, max_length=254)
    mailback_password: str | None = Field(None, max_length=200)
    dss_user_id: str | None = Field(None, max_length=120)
    dss_password: str | None = Field(None, max_length=200)
    zip_password: str | None = Field(None, max_length=200)


class CredentialsIn(BaseModel):
    consent: bool = False
    # Kept under one key named "credentials" so the audit log removes the whole of it from any record.
    credentials: CredentialValues = Field(default_factory=CredentialValues)


@router.put("/credentials/{rta}")
def save_credentials(rta: str, body: CredentialsIn, request: Request, db: Db, user: CredentialEditor):
    rta = which_rta(rta)
    before = mb.audit_summary(mb.credential_of(db, user.firm_id, rta))
    try:
        row = mb.save_credentials(db, user.firm_id, user.id, rta, body.credentials.model_dump(exclude_unset=True), body.consent)
    except mb.MailbackRefused as e:
        db.rollback()
        raise refused(e) from None
    audit.record(db, request, "mailback.credentials.save", "rta_credential", row.id, before, mb.audit_summary(row))
    db.commit()
    names = _names(db, [row.consent_by, row.updated_by])
    return mb.credential_view(row, rta, names)


@router.delete("/credentials/{rta}")
def delete_credentials(rta: str, request: Request, db: Db, user: CredentialEditor):
    rta = which_rta(rta)
    row = mb.credential_of(db, user.firm_id, rta)
    if row is None:
        raise HTTPException(404, "No credentials are saved for this registrar")
    audit.record(db, request, "mailback.credentials.delete", "rta_credential", row.id, mb.audit_summary(row), None)
    db.delete(row)
    db.commit()
    return {"ok": True}


# ---------------------------------------------------------------- schedules

class ScheduleIn(BaseModel):
    rta: str
    reports: list[str] = Field(min_length=1, max_length=8)
    frequency: str = "daily"
    weekday: int | None = None
    time_of_day: str = "21:00"
    window_days: int = 3
    enabled: bool = True


class SchedulePatch(BaseModel):
    reports: list[str] | None = Field(None, min_length=1, max_length=8)
    frequency: str | None = None
    weekday: int | None = None
    time_of_day: str | None = None
    window_days: int | None = None
    enabled: bool | None = None


def my_schedule(db, user: User, schedule_id: int) -> MailbackSchedule:
    s = db.get(MailbackSchedule, schedule_id)
    if s is None or s.firm_id != user.firm_id:
        raise HTTPException(404, "Schedule not found")
    return s


@router.get("/schedules")
def schedules(db: Db, user: Partner):
    rows = db.scalars(select(MailbackSchedule).where(MailbackSchedule.firm_id == user.firm_id).order_by(MailbackSchedule.id))
    return [mb.schedule_view(s) for s in rows]


@router.post("/schedules", status_code=201)
def add_schedule(body: ScheduleIn, db: Db, user: Partner):
    rta = which_rta(body.rta)
    count = db.scalar(select(func.count()).select_from(MailbackSchedule).where(MailbackSchedule.firm_id == user.firm_id))
    if count >= mb.MAX_SCHEDULES:
        raise HTTPException(400, f"A firm can keep at most {mb.MAX_SCHEDULES} schedules.")
    try:
        codes = mb.check_schedule(rta, body.reports, body.frequency, body.weekday, body.time_of_day, body.window_days)
    except mb.MailbackRefused as e:
        raise refused(e) from None
    hour, minute = mb.parse_time(body.time_of_day)
    s = MailbackSchedule(firm_id=user.firm_id, rta=rta, reports=codes, frequency=body.frequency,
                         weekday=body.weekday if body.frequency == "weekly" else None, time_of_day=f"{hour:02d}:{minute:02d}",
                         window_days=body.window_days, enabled=body.enabled, created_by=user.id)
    mb.plan_next(s)
    db.add(s)
    db.commit()
    return mb.schedule_view(s)


@router.patch("/schedules/{schedule_id}")
def edit_schedule(schedule_id: int, body: SchedulePatch, db: Db, user: Partner):
    s = my_schedule(db, user, schedule_id)
    sent = body.model_dump(exclude_unset=True)
    reports = sent.get("reports") or s.reports
    frequency = sent.get("frequency") or s.frequency
    weekday = sent["weekday"] if "weekday" in sent else s.weekday
    time_of_day = sent.get("time_of_day") or s.time_of_day
    window = sent["window_days"] if sent.get("window_days") is not None else s.window_days
    try:
        codes = mb.check_schedule(s.rta, reports, frequency, weekday, time_of_day, window)
    except mb.MailbackRefused as e:
        raise refused(e) from None
    hour, minute = mb.parse_time(time_of_day)
    s.reports, s.frequency, s.window_days = codes, frequency, window
    s.weekday = weekday if frequency == "weekly" else None
    s.time_of_day = f"{hour:02d}:{minute:02d}"
    if sent.get("enabled") is not None:
        s.enabled = bool(sent["enabled"])
    mb.plan_next(s)
    db.commit()
    return mb.schedule_view(s)


@router.delete("/schedules/{schedule_id}")
def delete_schedule(schedule_id: int, db: Db, user: Partner):
    db.delete(my_schedule(db, user, schedule_id))
    db.commit()
    return {"ok": True}


@router.post("/schedules/{schedule_id}/run")
def run_schedule(schedule_id: int, db: Db, user: Partner):
    """Ask for the schedule's reports now (one press a minute; a second press in the same minute gives
    back the same requests)."""
    s = my_schedule(db, user, schedule_id)
    slot = "manual:" + mb.slot_of(datetime.now(UTC))
    try:
        rows = mb.run_schedule(db, user.firm_id, s.id, slot, user_id=user.id)
    except mb.MailbackRefused as e:
        raise refused(e) from None
    return [mb.request_view(r) for r in rows]


# ---------------------------------------------------------------- requests

@router.get("/requests")
def requests(db: Db, user: Partner, limit: Annotated[int, Query(ge=1, le=500)] = 100,
             status: Annotated[str | None, Query(pattern="^(requested|arrived|overdue|failed|not_enabled)$")] = None):
    q = select(MailbackRequest).where(MailbackRequest.firm_id == user.firm_id)
    if status:
        q = q.where(MailbackRequest.status == status)
    rows = list(db.scalars(q.order_by(MailbackRequest.requested_at.desc(), MailbackRequest.id.desc()).limit(limit)))
    upload_ids = {r.upload_id for r in rows if r.upload_id}
    uploads = {u.id: u for u in db.scalars(select(RtaUpload).where(RtaUpload.id.in_(upload_ids), RtaUpload.firm_id == user.firm_id))} if upload_ids else {}
    out = []
    for r in rows:
        view = mb.request_view(r)
        u = uploads.get(r.upload_id)
        view["upload"] = {"id": u.id, "filename": u.filename, "status": u.status, "imported": u.imported,
                          "source": u.source} if u else None
        out.append(view)
    return out


@router.post("/requests/check")
def check(db: Db, user: Partner):
    return mb.check_requests(db, user.firm_id)
