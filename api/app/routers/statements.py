"""Branded PDF statements and the schedules that email them (P43).

Under /reports/statements, so the office's Reports rights cover it.

- GET  /reports/statements                     what can be made (kinds, years, frequencies) and the firm's branding
- PUT  /reports/statements/settings            the disclaimer printed on every statement (partner)
- GET  /reports/statements/{kind}.pdf          one statement for client_id / family_id (or, office only, the firm);
                                               protect=true locks it with the PAN (the family head's for a family)
- GET  /reports/statements/sent                statements emailed to the clients in scope (an investor: their own)
- GET  /reports/statements/sent/{id}/{kind}.pdf  one of those again, for the same period
- GET/POST /reports/statements/schedules, PATCH/DELETE /schedules/{id}, POST /schedules/{id}/send,
  GET /schedules/{id}/runs                     the office's report schedules

Every read goes through ClientScope or get_client, so an investor reaches only their own statements (and
their family's when they are its head) and an office login only the clients it may see. A statement for more
than one client or family (an office login's whole book) is an export, so it needs the Reports export right
like the CSV and Excel files; a transaction or capital gains statement for more than
STATEMENTS_MAX_CLIENTS clients is refused (too long for a PDF; the CSV export is the tool for that).
A login that sees only part of the firm reaches only schedules whose every recipient it sees.
"""

from __future__ import annotations

from datetime import date
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select

from .. import audit
from ..deps import ClientScope, CurrentUser, Db, Partner, Scope, allowed_client_ids, get_client
from ..integrations.mail import is_simulated
from ..jobs import enqueue
from ..model_parts.client_tags import ClientSegment
from ..model_parts.report_schedules import ReportRun, ReportSchedule, StatementSettings
from ..models import Client, Family, Firm, User
from ..services import access
from ..services.pdf import schedules, statements
from ..services.reports import fy_list

router = APIRouter(prefix="/reports/statements", tags=["statements"])

Frequency = Literal["monthly", "quarterly", "yearly", "fy_end"]
Target = Literal["client", "family", "segment"]


def _pdf(body: bytes, name: str) -> Response:
    return Response(body, media_type="application/pdf", headers={
        "Content-Disposition": f'attachment; filename="{name}"', "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff"})


HEAVY_KINDS = ("transactions", "capital_gains")  # a line per transaction or sale: firm-wide, thousands of rows


def _family_members(db, firm_id: int, family_id: int | None) -> list[int]:
    """Every member of the family, including those the caller cannot see (the request session is limited
    to the caller's clients, which would hide exactly the members that matter here)."""
    if not family_id:
        return []
    with access.unscoped(db):
        return list(db.scalars(select(Client.id).where(Client.firm_id == firm_id, Client.family_id == family_id)))


def _family_name(db, scope: Scope, family_id: int | None, user: User) -> int | None:
    """The family a multi-member scope stands for (named, or an investor's own), for the statement's heading."""
    if family_id:
        return family_id
    if scope.client_ids and len(scope.client_ids) > 1 and user.client_id:
        me = db.get(Client, user.client_id)
        return me.family_id if me else None
    return None


# ---------------------------------------------------------------- what can be made

@router.get("")
def overview(db: Db, user: CurrentUser):
    firm = db.get(Firm, user.firm_id)
    row = db.get(StatementSettings, user.firm_id)
    brand = statements.brand_for(db, firm)
    return {
        "kinds": statements.kinds_json(), "years": fy_list(date.today()),
        "frequencies": [{"value": k, "label": v} for k, v in schedules.FREQUENCIES.items()],
        "branding": {"name": firm.name, "brand_color": firm.brand_color, "has_logo": brand.logo is not None,
                     "arn": brand.arn},
        "disclaimer": statements.disclaimer_for(db, user.firm_id),
        "custom_disclaimer": bool(row and (row.disclaimer or "").strip()),
        "default_disclaimer": statements.DEFAULT_DISCLAIMER,
        "can_edit": user.role == "partner",
        # MAIL_MODE=mock: scheduled emails are recorded, not delivered (the page says so)
        "mail_simulated": is_simulated(),
    }


class SettingsIn(BaseModel):
    disclaimer: str | None = Field(None, max_length=2000)  # empty or null: the standard wording


@router.put("/settings")
def save_settings(body: SettingsIn, request: Request, db: Db, user: Partner):
    if user.role != "partner":
        raise HTTPException(403, "Only a partner can change what statements say")
    row = db.get(StatementSettings, user.firm_id)
    before = {"disclaimer": row.disclaimer} if row else None
    if row is None:
        row = StatementSettings(firm_id=user.firm_id)
        db.add(row)
    row.disclaimer = (body.disclaimer or "").strip() or None
    row.updated_by_id = user.id
    audit.record(db, request, "statements.settings", "statement_settings", user.firm_id, before,
                 {"disclaimer": row.disclaimer})
    db.commit()
    return {"disclaimer": statements.disclaimer_for(db, user.firm_id), "custom_disclaimer": row.disclaimer is not None}


# ---------------------------------------------------------------- one statement

@router.get("/{kind}.pdf")
def download(
    kind: str, request: Request, db: Db, user: CurrentUser, scope: ClientScope,
    client_id: int | None = None, family_id: int | None = None, as_on: date | None = None,
    start: date | None = None, end: date | None = None,
    fy: Annotated[str | None, Query(max_length=7)] = None, protect: bool = False,
):
    if kind not in statements.KINDS:
        raise HTTPException(404, "No such statement")
    whole_book = client_id is None and family_id is None
    if user.role in access.OFFICE_ROLES and whole_book and not access.can(db, user, "reports", "export"):
        raise HTTPException(403, "A statement for every client you see is an export, which your role cannot do. "
                                 "Choose a client or a family, or ask a partner.")
    cap = statements.pdf_settings.max_clients
    if kind in HEAVY_KINDS and (scope.client_ids is None or len(scope.client_ids) > cap):
        label = statements.KINDS[kind].label.lower()
        raise HTTPException(422, f"A {label} for more than {cap} clients is too long for a PDF. Choose a client or "
                                 "a family, or use the report's CSV export.")
    if start and end and start > end:
        raise HTTPException(422, "The start date is after the end date")
    if as_on and as_on > date.today():
        raise HTTPException(422, "Choose a date up to today")
    firm = db.get(Firm, user.firm_id)
    try:
        password = statements.password_for(db, scope) if protect else None
        body = statements.build(db, firm, kind, scope, statements.Window(as_on=as_on, start=start, end=end, fy=fy),
                                password=password, family_id=_family_name(db, scope, family_id, user))
    except statements.StatementError as e:
        raise HTTPException(422, str(e)) from None
    who = statements.subject_line(db, scope, family_id).split(" · ")[0]
    audit.record(db, request, "statement.download", "statement", kind, None,
                 {"kind": kind, "clients": len(scope.client_ids) if scope.client_ids is not None else "all",
                  "locked": bool(password)})
    db.commit()
    return _pdf(body, statements.filename(kind, who, (as_on or end or date.today()).isoformat()))


# ---------------------------------------------------------------- what was emailed

def _names(db, ids: set[int]) -> dict[int, str]:
    return dict(db.execute(select(Client.id, Client.name).where(Client.id.in_(ids))).all()) if ids else {}


@router.get("/sent")
def sent(db: Db, scope: ClientScope, limit: Annotated[int, Query(ge=1, le=500)] = 100):
    # runs outlive their schedule (schedule_id NULL once it is deleted), so no join on report_schedules
    q = select(ReportRun).where(ReportRun.firm_id == scope.firm_id)
    if scope.client_ids is not None:
        q = q.where(ReportRun.client_id.in_(scope.client_ids))
    rows = db.scalars(q.order_by(ReportRun.created_at.desc(), ReportRun.id.desc()).limit(limit)).all()
    names = _names(db, {r.client_id for r in rows})
    return [schedules.run_row(r, names.get(r.client_id), None) for r in rows]


@router.get("/sent/{run_id}/{kind}.pdf")
def sent_again(run_id: int, kind: str, request: Request, db: Db, user: CurrentUser):
    """An emailed statement once more, for its period, locked as the email's was (one client, so the Reports
    view right is enough). Once the schedule is deleted: everything they hold, locked with the PAN."""
    run = db.get(ReportRun, run_id)
    if run is None or run.firm_id != user.firm_id:
        raise HTTPException(404, "Statement not found")
    client = get_client(db, user, run.client_id)  # 404 for anyone who may not see this investor
    if kind not in (run.reports or []):
        raise HTTPException(404, "That statement was not in this email")
    schedule = db.get(ReportSchedule, run.schedule_id) if run.schedule_id else None
    start, _, end = run.period.partition("..")
    period = schedules.Period(run.period, run.period_label, date.fromisoformat(start), date.fromisoformat(end))
    scope = Scope(user.firm_id, [client.id], None, schedule.held if schedule else "all")
    password = (client.pan or "").strip().upper() if schedule is None or schedule.protect else None
    try:
        body = statements.build(db, db.get(Firm, user.firm_id), kind, scope, schedules.window_for(kind, period),
                                password=password or None)
    except statements.StatementError as e:
        raise HTTPException(422, str(e)) from None
    audit.record(db, request, "statement.download", "report_run", run.id, None, {"kind": kind, "locked": bool(password)})
    db.commit()
    return _pdf(body, statements.filename(kind, client.name, period.end.isoformat()))


# ---------------------------------------------------------------- schedules (office)

class ScheduleIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    target: Target
    client_id: int | None = None
    family_id: int | None = None
    segment_id: int | None = None
    reports: list[str] = Field(min_length=1, max_length=len(statements.KINDS))
    frequency: Frequency
    day: int = Field(5, ge=1, le=28)
    held: Literal["all", "agent"] = "all"
    protect: bool = True
    enabled: bool = True

    @field_validator("reports")
    @classmethod
    def known(cls, v: list[str]) -> list[str]:
        bad = [k for k in v if k not in statements.KINDS]
        if bad:
            raise ValueError(f"Unknown statement: {', '.join(bad)}")
        return list(dict.fromkeys(v))


class SchedulePatch(BaseModel):
    name: str | None = Field(None, min_length=1, max_length=120)
    reports: list[str] | None = Field(None, min_length=1, max_length=len(statements.KINDS))
    frequency: Frequency | None = None
    day: int | None = Field(None, ge=1, le=28)
    held: Literal["all", "agent"] | None = None
    protect: bool | None = None
    enabled: bool | None = None

    _known = field_validator("reports")(ScheduleIn.known.__func__)


def _visible(db, user: User, schedule: ReportSchedule) -> bool:
    """A login that sees only part of the firm sees schedules for its own clients and families only."""
    allowed = allowed_client_ids(db, user)
    if allowed is None:
        return True
    if schedule.target == "client":
        return schedule.client_id in allowed
    if schedule.target == "family":
        members = _family_members(db, user.firm_id, schedule.family_id)
        return bool(members) and all(m in allowed for m in members)
    return False


def _get(db, user: User, schedule_id: int) -> ReportSchedule:
    s = db.get(ReportSchedule, schedule_id)
    if s is None or s.firm_id != user.firm_id or not _visible(db, user, s):
        raise HTTPException(404, "Schedule not found")
    return s


def _check_target(db, user: User, body: ScheduleIn) -> dict:
    if body.target == "client":
        if not body.client_id:
            raise HTTPException(422, "Choose the client")
        get_client(db, user, body.client_id)
        return {"client_id": body.client_id}
    if body.target == "family":
        fam = db.get(Family, body.family_id) if body.family_id else None
        if fam is None or fam.firm_id != user.firm_id:
            raise HTTPException(404, "Family not found")
        allowed = allowed_client_ids(db, user)
        members = _family_members(db, user.firm_id, fam.id)
        if allowed is not None and (not members or any(m not in allowed for m in members)):
            raise HTTPException(404, "Family not found")
        return {"family_id": fam.id}
    seg = db.get(ClientSegment, body.segment_id) if body.segment_id else None
    if seg is None or seg.firm_id != user.firm_id:
        raise HTTPException(404, "Segment not found")
    if access.visible_client_ids(db, user) is not None:
        raise HTTPException(403, "A segment can pick clients across the whole firm, so only someone who sees every "
                                 "client can schedule statements for it")
    return {"segment_id": seg.id}


@router.get("/schedules")
def list_schedules(db: Db, user: Partner):
    rows = db.scalars(select(ReportSchedule).where(ReportSchedule.firm_id == user.firm_id)
                      .order_by(ReportSchedule.enabled.desc(), ReportSchedule.next_run_on, ReportSchedule.id)).all()
    return [schedules.describe(db, s) for s in rows if _visible(db, user, s)]


@router.post("/schedules", status_code=201)
def create_schedule(body: ScheduleIn, request: Request, db: Db, user: Partner):
    target = _check_target(db, user, body)
    s = ReportSchedule(
        firm_id=user.firm_id, name=body.name.strip(), target=body.target, reports=body.reports,
        frequency=body.frequency, day=body.day, held=body.held, protect=body.protect, enabled=body.enabled,
        next_run_on=schedules.next_run_on(body.frequency, body.day, schedules.today_ist()), created_by_id=user.id,
        **target,
    )
    db.add(s)
    db.flush()
    audit.record(db, request, "report_schedule.create", "report_schedule", s.id, None, schedules.describe(db, s))
    db.commit()
    return schedules.describe(db, s)


@router.patch("/schedules/{schedule_id}")
def edit_schedule(schedule_id: int, body: SchedulePatch, request: Request, db: Db, user: Partner):
    s = _get(db, user, schedule_id)
    before = schedules.describe(db, s)
    data = body.model_dump(exclude_unset=True)
    for key in ("name", "reports", "frequency", "day", "held", "protect", "enabled"):
        if key in data and data[key] is not None:
            setattr(s, key, data[key].strip() if key == "name" else data[key])
    if {"frequency", "day", "enabled"} & data.keys():
        s.next_run_on = schedules.next_run_on(s.frequency, s.day, schedules.today_ist())
    audit.record(db, request, "report_schedule.update", "report_schedule", s.id, before, schedules.describe(db, s))
    db.commit()
    return schedules.describe(db, s)


@router.delete("/schedules/{schedule_id}", status_code=204)
def delete_schedule(schedule_id: int, request: Request, db: Db, user: Partner):
    s = _get(db, user, schedule_id)
    audit.record(db, request, "report_schedule.delete", "report_schedule", s.id, schedules.describe(db, s), None)
    db.delete(s)
    db.commit()


@router.post("/schedules/{schedule_id}/send", status_code=202)
def send_now(schedule_id: int, request: Request, db: Db, user: Partner):
    """Email the latest period that has ended to anyone on the schedule who has not had it yet."""
    s = _get(db, user, schedule_id)
    period = schedules.send_now_period(s.frequency, schedules.today_ist())
    job = enqueue(db, "statements.send", {"schedule_id": s.id}, firm_id=user.firm_id, created_by=user.id,
                  dedupe_key=f"statements.send:{s.id}:{period.key}")
    audit.label(request, "report_schedule.send", entity="report_schedule", entity_id=s.id)
    db.commit()
    return {"job_id": job.id, "period": period.label}


@router.get("/schedules/{schedule_id}/runs")
def schedule_runs(schedule_id: int, db: Db, user: Partner, limit: Annotated[int, Query(ge=1, le=500)] = 200):
    s = _get(db, user, schedule_id)
    rows = db.scalars(select(ReportRun).where(ReportRun.schedule_id == s.id)
                      .order_by(ReportRun.created_at.desc(), ReportRun.id.desc()).limit(limit)).all()
    names = _names(db, {r.client_id for r in rows})
    return [schedules.run_row(r, names.get(r.client_id), s.name) for r in rows]
