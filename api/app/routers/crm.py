"""CRM (package P29): leads, tasks, notes and service requests.

Office (partner or staff; an investor gets 403 on every one of these):
- GET    /crm/overview                      counts, pipeline by stage, my tasks due, follow-ups, open requests
- GET    /crm/team                          the firm's partners and staff (for assigning)
- GET    /crm/leads                         ?stage=open|won|lost|all|<stage> &q= &due=1
- POST   /crm/leads
- GET    /crm/leads/{id}                    the lead with its notes and tasks
- PATCH  /crm/leads/{id}
- DELETE /crm/leads/{id}
- POST   /crm/leads/{id}/convert            makes a client from the lead
- GET    /crm/tasks                         ?status=open|done|cancelled|all &mine=1 &due=today|overdue|week &client_id= &lead_id=
- POST   /crm/tasks, PATCH /crm/tasks/{id}, DELETE /crm/tasks/{id}
- GET    /crm/notes                         ?client_id= or ?lead_id=
- POST   /crm/notes, PATCH /crm/notes/{id}, DELETE /crm/notes/{id}
- GET    /crm/clients/{client_id}/timeline  notes, calls, meetings, tasks and service requests
- GET    /crm/requests                      the service request queue ?status=open|closed|all
- POST   /crm/requests                      log a request made by phone or in person
- PATCH  /crm/requests/{id}                 status, answer, who handles it (the investor is emailed)

Investor (/my/requests):
- GET    /crm/my/requests                   their own (and, for a family head, their family's) requests
- POST   /crm/my/requests                   call me back, update my details, send me a statement
- POST   /crm/my/requests/{id}/cancel

Notes and tasks are internal: no investor route returns them.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .. import audit
from ..deps import CurrentUser, Db, Partner, allowed_client_ids, get_client
from ..model_parts.crm import (
    LEAD_STAGES,
    OPEN_LEAD_STAGES,
    OPEN_REQUEST_STATUSES,
    Lead,
    Note,
    ServiceRequest,
    Task,
)
from ..models import Arn, Client, Family, Firm, User
from ..services import access, crm

router = APIRouter(prefix="/crm", tags=["crm"])

LeadSource = Literal["referral", "walk_in", "website", "event", "social", "existing_client", "other"]
LeadStage = Literal["new", "contacted", "meeting", "proposal", "won", "lost"]
RequestKind = Literal["call_back", "update_details", "statement"]


def _firm(db: Session, user: User) -> Firm:
    firm = db.get(Firm, user.firm_id) if user.firm_id else None
    if firm is None:
        raise HTTPException(404, "Firm not found")
    return firm


def _team_member(db: Session, user: User, member_id: int | None) -> int | None:
    if member_id is None:
        return None
    member = db.get(User, member_id)
    if member is None or member.firm_id != user.firm_id or member.role not in access.OFFICE_ROLES or not member.is_active:
        raise HTTPException(400, "Choose someone in your team")
    return member.id


def _lead(db: Session, user: User, lead_id: int) -> Lead:
    row = db.get(Lead, lead_id)
    if row is None or row.firm_id != user.firm_id:
        raise HTTPException(404, "Lead not found")
    return row


def _task(db: Session, user: User, task_id: int) -> Task:
    row = db.get(Task, task_id)
    if row is None or row.firm_id != user.firm_id:
        raise HTTPException(404, "Task not found")
    return row


def _note(db: Session, user: User, note_id: int) -> Note:
    row = db.get(Note, note_id)
    if row is None or row.firm_id != user.firm_id:
        raise HTTPException(404, "Note not found")
    return row


def _request_row(db: Session, user: User, request_id: int) -> ServiceRequest:
    row = db.get(ServiceRequest, request_id)
    if row is None or row.firm_id != user.firm_id:
        raise HTTPException(404, "Request not found")
    return row


def _strip(v: str | None) -> str | None:
    return (v or "").strip() or None


# ---------------------------------------------------------------- overview

@router.get("/overview")
def overview(db: Db, user: Partner):
    return crm.overview(db, user)


@router.get("/team")
def team(db: Db, user: Partner):
    rows = db.execute(select(User.id, User.name, User.role).where(
        User.firm_id == user.firm_id, User.role.in_(access.OFFICE_ROLES), User.is_active.is_(True)).order_by(User.name))
    return [{"id": i, "name": n, "role": r, "me": i == user.id} for i, n, r in rows]


# ---------------------------------------------------------------- leads

class LeadIn(BaseModel):
    name: str = Field(min_length=2, max_length=160)
    email: str | None = Field(None, max_length=200)
    mobile: str | None = Field(None, max_length=20)
    city: str | None = Field(None, max_length=80)
    source: LeadSource = "other"
    source_detail: str | None = Field(None, max_length=160)
    stage: LeadStage = "new"
    expected_amount: Decimal | None = Field(None, ge=0, le=Decimal("1e15"))
    next_follow_up: date | None = None
    owner_id: int | None = None
    notes: str | None = Field(None, max_length=4000)
    lost_reason: str | None = Field(None, max_length=300)

    @field_validator("email")
    @classmethod
    def _email(cls, v: str | None) -> str | None:
        v = (v or "").strip()
        if v and ("@" not in v or " " in v):
            raise ValueError("Enter a valid email address")
        return v or None


class LeadPatch(LeadIn):
    name: str | None = Field(None, min_length=2, max_length=160)
    source: LeadSource | None = None
    stage: LeadStage | None = None


LEAD_FIELDS = ("name", "email", "mobile", "city", "source", "source_detail", "stage", "expected_amount",
               "next_follow_up", "owner_id", "notes", "lost_reason")


@router.get("/leads")
def list_leads(db: Db, user: Partner, stage: str = "open", q: str | None = None,
               due: Annotated[bool, Query()] = False, owner_id: int | None = None):
    query = select(Lead).where(Lead.firm_id == user.firm_id)
    if stage == "open":
        query = query.where(Lead.stage.in_(OPEN_LEAD_STAGES))
    elif stage in LEAD_STAGES:
        query = query.where(Lead.stage == stage)
    elif stage != "all":
        raise HTTPException(400, "Unknown stage")
    if q and q.strip():
        like = f"%{q.strip()}%"
        query = query.where(or_(Lead.name.ilike(like), Lead.email.ilike(like), Lead.mobile.ilike(like), Lead.city.ilike(like)))
    if due:
        query = query.where(Lead.next_follow_up.is_not(None), Lead.next_follow_up <= crm.today_ist())
    if owner_id is not None:
        query = query.where(Lead.owner_id == owner_id)
    rows = list(db.scalars(query.order_by(Lead.next_follow_up.asc().nulls_last(), Lead.created_at.desc(), Lead.id.desc()).limit(1000)))
    return crm.leads_json(db, rows)


@router.post("/leads", status_code=201)
def create_lead(body: LeadIn, db: Db, user: Partner):
    if body.stage == "won":
        raise HTTPException(400, "Add the lead first, then use Make a client to mark it won")
    data = body.model_dump()
    # left out: whoever adds the lead looks after it; null: nobody yet (the partners see it)
    data["owner_id"] = _team_member(db, user, body.owner_id) if "owner_id" in body.model_fields_set else user.id
    for k in ("email", "mobile", "city", "source_detail", "notes", "lost_reason"):
        data[k] = _strip(data[k])
    row = Lead(firm_id=user.firm_id, created_by=user.id, **data)
    row.name = body.name.strip()
    db.add(row)
    db.commit()
    return crm.leads_json(db, [row])[0]


@router.get("/leads/{lead_id}")
def get_lead(lead_id: int, db: Db, user: Partner):
    row = _lead(db, user, lead_id)
    notes = list(db.scalars(select(Note).where(Note.firm_id == user.firm_id, Note.lead_id == row.id).order_by(Note.happened_at.desc())))
    tasks = list(db.scalars(select(Task).where(Task.firm_id == user.firm_id, Task.lead_id == row.id)
                            .order_by(Task.status, Task.due_on.asc().nulls_last(), Task.id)))
    return crm.leads_json(db, [row])[0] | {"activity": crm.notes_json(db, notes), "tasks": crm.tasks_json(db, tasks)}


@router.patch("/leads/{lead_id}")
def update_lead(lead_id: int, body: LeadPatch, db: Db, user: Partner):
    row = _lead(db, user, lead_id)
    data = body.model_dump(exclude_unset=True)
    if "stage" in data and data["stage"] is None:
        data.pop("stage")
    if "stage" in data and data["stage"] != row.stage:
        if data["stage"] == "won":
            raise HTTPException(400, "Use Make a client to mark a lead won")
        if row.client_id is not None:
            raise HTTPException(409, "This lead is already a client")
    if "name" in data and not data["name"]:
        data.pop("name")
    if "source" in data and data["source"] is None:
        data.pop("source")
    if "owner_id" in data:
        data["owner_id"] = _team_member(db, user, data["owner_id"])
    for k in ("email", "mobile", "city", "source_detail", "notes", "lost_reason"):
        if k in data:
            data[k] = _strip(data[k])
    for k, v in data.items():
        if k in LEAD_FIELDS:
            setattr(row, k, v.strip() if k == "name" else v)
    db.commit()
    return crm.leads_json(db, [row])[0]


@router.delete("/leads/{lead_id}", status_code=204)
def delete_lead(lead_id: int, request: Request, db: Db, user: Partner):
    row = _lead(db, user, lead_id)
    if row.client_id is not None:
        # its notes and tasks are on the client's timeline now and would go with it
        raise HTTPException(409, "This lead is already a client; its history is on the client's timeline")
    audit.record(db, request, "crm.lead.deleted", "crm_lead", row.id, before={"name": row.name, "stage": row.stage})
    db.delete(row)
    db.commit()


class ConvertIn(BaseModel):
    pan: str | None = Field(default=None, pattern=r"^[A-Z]{5}[0-9]{4}[A-Z]$")
    arn_id: int | None = None
    family_id: int | None = None
    new_family: bool = False


@router.post("/leads/{lead_id}/convert", status_code=201)
def convert_lead(lead_id: int, body: ConvertIn, request: Request, db: Db, user: Partner):
    row = _lead(db, user, lead_id)
    if body.arn_id is not None:
        arn = db.get(Arn, body.arn_id)
        if arn is None or arn.firm_id != user.firm_id:
            raise HTTPException(400, "ARN not found")
    arn_id = body.arn_id
    if arn_id is None:  # the firm's primary ARN, when it has one
        arn_id = db.scalar(select(Arn.id).where(Arn.firm_id == user.firm_id).order_by(Arn.is_primary.desc(), Arn.id).limit(1))
    if body.family_id is not None:
        family = db.get(Family, body.family_id)
        if family is None or family.firm_id != user.firm_id:
            raise HTTPException(400, "Family not found")
    if body.family_id is not None and body.new_family:
        raise HTTPException(400, "Choose a family or a new family, not both")
    try:
        client = crm.convert_lead(db, row, user, pan=body.pan, arn_id=arn_id, family_id=body.family_id,
                                  new_family=body.new_family)
        audit.record(db, request, "crm.lead.converted", "client", client.id,
                     after={"lead_id": row.id, "name": client.name})
        db.commit()
    except crm.Refused as e:
        db.rollback()
        raise HTTPException(e.status, str(e)) from None
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "A client with this PAN already exists") from None
    return {"client_id": client.id, "client_name": client.name, "lead": crm.leads_json(db, [row])[0]}


# ---------------------------------------------------------------- tasks

class TaskIn(BaseModel):
    title: str = Field(min_length=2, max_length=200)
    details: str | None = Field(None, max_length=4000)
    assigned_to: int | None = None
    due_on: date | None = None
    priority: Literal["normal", "high"] = "normal"
    client_id: int | None = None
    lead_id: int | None = None
    service_request_id: int | None = None


class TaskPatch(BaseModel):
    title: str | None = Field(None, min_length=2, max_length=200)
    details: str | None = Field(None, max_length=4000)
    assigned_to: int | None = None
    due_on: date | None = None
    priority: Literal["normal", "high"] | None = None
    status: Literal["open", "done", "cancelled"] | None = None
    client_id: int | None = None
    lead_id: int | None = None


def _links(db: Session, user: User, client_id: int | None, lead_id: int | None) -> tuple[int | None, int | None]:
    if client_id is not None:
        client_id = get_client(db, user, client_id).id
    if lead_id is not None:
        lead_id = _lead(db, user, lead_id).id
    return client_id, lead_id


@router.get("/tasks")
def list_tasks(db: Db, user: Partner, status: str = "open", mine: bool = False,
               due: Literal["today", "overdue", "week", "any"] = "any", client_id: int | None = None,
               lead_id: int | None = None, assigned_to: int | None = None):
    query = select(Task).where(Task.firm_id == user.firm_id)
    if status in ("open", "done", "cancelled"):
        query = query.where(Task.status == status)
    elif status != "all":
        raise HTTPException(400, "Unknown status")
    if mine:
        query = query.where(Task.assigned_to == user.id)
    elif assigned_to is not None:
        query = query.where(Task.assigned_to == assigned_to)
    today = crm.today_ist()
    if due == "today":
        query = query.where(Task.due_on == today)
    elif due == "overdue":
        query = query.where(Task.due_on < today)
    elif due == "week":
        query = query.where(Task.due_on <= today + timedelta(days=7))
    if client_id is not None:
        query = query.where(Task.client_id == get_client(db, user, client_id).id)
    if lead_id is not None:
        query = query.where(Task.lead_id == _lead(db, user, lead_id).id)
    order = ((Task.due_on.asc().nulls_last(), Task.priority.desc(), Task.id) if status == "open"
             else (Task.completed_at.desc().nulls_last(), Task.id.desc()))
    rows = list(db.scalars(query.order_by(*order).limit(1000)))
    return crm.tasks_json(db, rows)


@router.post("/tasks", status_code=201)
def create_task(body: TaskIn, db: Db, user: Partner):
    client_id, lead_id = _links(db, user, body.client_id, body.lead_id)
    request_id = None
    if body.service_request_id is not None:
        req = _request_row(db, user, body.service_request_id)
        request_id, client_id = req.id, client_id or req.client_id
    row = Task(firm_id=user.firm_id, title=body.title.strip(), details=_strip(body.details),
               # left out: whoever adds it; null: nobody yet (the partners see it)
               assigned_to=_team_member(db, user, body.assigned_to) if "assigned_to" in body.model_fields_set else user.id,
               due_on=body.due_on, priority=body.priority, client_id=client_id, lead_id=lead_id,
               service_request_id=request_id, created_by=user.id, status="open")
    db.add(row)
    db.commit()
    return crm.tasks_json(db, [row])[0]


@router.patch("/tasks/{task_id}")
def update_task(task_id: int, body: TaskPatch, db: Db, user: Partner):
    row = _task(db, user, task_id)
    data = body.model_dump(exclude_unset=True)
    if "client_id" in data or "lead_id" in data:
        c, ld = _links(db, user, data.get("client_id", row.client_id), data.get("lead_id", row.lead_id))
        row.client_id, row.lead_id = c, ld
    if "assigned_to" in data:
        row.assigned_to = _team_member(db, user, data["assigned_to"])
    if data.get("title"):
        row.title = data["title"].strip()
    if "details" in data:
        row.details = _strip(data["details"])
    if "due_on" in data:
        row.due_on = data["due_on"]
    if data.get("priority"):
        row.priority = data["priority"]
    if data.get("status"):
        crm.set_task_status(row, data["status"], user)
    db.commit()
    return crm.tasks_json(db, [row])[0]


@router.delete("/tasks/{task_id}", status_code=204)
def delete_task(task_id: int, db: Db, user: Partner):
    row = _task(db, user, task_id)
    db.delete(row)
    db.commit()


# ---------------------------------------------------------------- notes, calls, meetings

class NoteIn(BaseModel):
    kind: Literal["note", "call", "meeting"] = "note"
    body: str = Field(min_length=1, max_length=8000)
    client_id: int | None = None
    lead_id: int | None = None
    happened_at: datetime | None = None


class NotePatch(BaseModel):
    kind: Literal["note", "call", "meeting"] | None = None
    body: str | None = Field(None, min_length=1, max_length=8000)
    happened_at: datetime | None = None


@router.get("/notes")
def list_notes(db: Db, user: Partner, client_id: int | None = None, lead_id: int | None = None):
    if client_id is None and lead_id is None:
        raise HTTPException(400, "Choose a client or a lead")
    query = select(Note).where(Note.firm_id == user.firm_id)
    if client_id is not None:
        query = query.where(Note.client_id == get_client(db, user, client_id).id)
    if lead_id is not None:
        query = query.where(Note.lead_id == _lead(db, user, lead_id).id)
    return crm.notes_json(db, list(db.scalars(query.order_by(Note.happened_at.desc(), Note.id.desc()).limit(500))))


@router.post("/notes", status_code=201)
def create_note(body: NoteIn, db: Db, user: Partner):
    if body.client_id is None and body.lead_id is None:
        raise HTTPException(400, "Choose a client or a lead")
    client_id, lead_id = _links(db, user, body.client_id, body.lead_id)
    if lead_id is not None and client_id is None:
        client_id = db.get(Lead, lead_id).client_id  # a converted lead's notes belong on the client too
    text = body.body.strip()
    if not text:
        raise HTTPException(400, "Write something first")
    at = body.happened_at
    if at is not None and at.tzinfo is None:
        at = at.replace(tzinfo=crm.IST)
    row = Note(firm_id=user.firm_id, client_id=client_id, lead_id=lead_id, kind=body.kind, body=text,
               happened_at=at or crm.now(), created_by=user.id)
    db.add(row)
    db.commit()
    return crm.notes_json(db, [row])[0]


@router.patch("/notes/{note_id}")
def update_note(note_id: int, body: NotePatch, db: Db, user: Partner):
    row = _note(db, user, note_id)
    if row.created_by != user.id and user.role != "partner":
        raise HTTPException(403, "Only the person who wrote it or a partner can change it")
    if body.kind:
        row.kind = body.kind
    if body.body is not None:
        text = body.body.strip()
        if not text:
            raise HTTPException(400, "Write something first")
        row.body = text
    if body.happened_at is not None:
        at = body.happened_at
        row.happened_at = at if at.tzinfo else at.replace(tzinfo=crm.IST)
    db.commit()
    return crm.notes_json(db, [row])[0]


@router.delete("/notes/{note_id}", status_code=204)
def delete_note(note_id: int, db: Db, user: Partner):
    row = _note(db, user, note_id)
    if row.created_by != user.id and user.role != "partner":
        raise HTTPException(403, "Only the person who wrote it or a partner can delete it")
    db.delete(row)
    db.commit()


@router.get("/clients/{client_id}/timeline")
def client_timeline(client_id: int, db: Db, user: Partner):
    client = get_client(db, user, client_id)
    lead = db.scalar(select(Lead).where(Lead.firm_id == user.firm_id, Lead.client_id == client.id).limit(1))
    open_tasks = db.scalars(select(Task.id).where(Task.firm_id == user.firm_id, Task.client_id == client.id, Task.status == "open"))
    return {
        "client": {"id": client.id, "name": client.name},
        "from_lead": crm.leads_json(db, [lead])[0] if lead else None,
        "open_tasks": len(list(open_tasks)),
        "events": crm.timeline(db, user.firm_id, client.id),
    }


# ---------------------------------------------------------------- service requests: the office

class OfficeRequestIn(BaseModel):
    client_id: int
    kind: RequestKind
    topic: str | None = Field(None, max_length=40)
    details: str | None = Field(None, max_length=4000)
    preferred_time: str | None = Field(None, max_length=80)
    assigned_to: int | None = None


class RequestPatch(BaseModel):
    status: Literal["open", "in_progress", "done", "cancelled"] | None = None
    response: str | None = Field(None, max_length=4000)
    assigned_to: int | None = None


@router.get("/requests")
def list_requests(db: Db, user: Partner, status: Literal["open", "closed", "all"] = "open",
                  client_id: int | None = None, mine: bool = False):
    query = select(ServiceRequest).where(ServiceRequest.firm_id == user.firm_id)
    if status == "open":
        query = query.where(ServiceRequest.status.in_(OPEN_REQUEST_STATUSES))
    elif status == "closed":
        query = query.where(ServiceRequest.status.not_in(OPEN_REQUEST_STATUSES))
    if client_id is not None:
        query = query.where(ServiceRequest.client_id == get_client(db, user, client_id).id)
    if mine:
        query = query.where(ServiceRequest.assigned_to == user.id)
    order = (ServiceRequest.created_at.asc(),) if status == "open" else (ServiceRequest.updated_at.desc(),)
    rows = list(db.scalars(query.order_by(*order, ServiceRequest.id).limit(1000)))
    return crm.requests_json(db, rows, office=True)


@router.post("/requests", status_code=201)
def log_request(body: OfficeRequestIn, db: Db, user: Partner):
    firm = _firm(db, user)
    client = get_client(db, user, body.client_id)
    row = crm.create_request(db, firm, client, user, kind=body.kind, topic=body.topic, details=body.details,
                             preferred_time=body.preferred_time, channel="office")
    row.assigned_to = _team_member(db, user, body.assigned_to) if "assigned_to" in body.model_fields_set else user.id
    db.commit()
    return crm.requests_json(db, [row], office=True)[0]


@router.patch("/requests/{request_id}")
def update_request(request_id: int, body: RequestPatch, db: Db, user: Partner):
    firm = _firm(db, user)
    row = _request_row(db, user, request_id)
    fields = body.model_fields_set
    assign = "assigned_to" in fields
    assigned = _team_member(db, user, body.assigned_to) if assign else None
    crm.update_request(db, firm, row, user, status=body.status, response=body.response if "response" in fields else None,
                       assigned_to=assigned, assign=assign)
    db.commit()
    return crm.requests_json(db, [row], office=True)[0]


# ---------------------------------------------------------------- service requests: the investor

class MyRequestIn(BaseModel):
    kind: RequestKind
    topic: str | None = Field(None, max_length=40)
    details: str | None = Field(None, max_length=4000)
    preferred_time: str | None = Field(None, max_length=80)
    client_id: int | None = None  # a family head may ask on a member's behalf


def _investor(user: User) -> None:
    if user.role != "client":
        raise HTTPException(403, "This page is for investors")


MY_OPEN_LIMIT = 10


@router.get("/my/requests")
def my_requests(db: Db, user: CurrentUser):
    _investor(user)
    firm = _firm(db, user)
    ids = allowed_client_ids(db, user) or []
    rows = list(db.scalars(select(ServiceRequest).where(ServiceRequest.firm_id == firm.id, ServiceRequest.client_id.in_(ids))
                           .order_by(ServiceRequest.created_at.desc(), ServiceRequest.id.desc()).limit(200))) if ids else []
    members = crm.client_names(db, ids)
    return {
        "firm": {"name": firm.name, "contact_email": firm.contact_email, "phone": firm.phone},
        "members": [{"id": i, "name": members[i], "me": i == user.client_id} for i in ids if i in members],
        "requests": crm.requests_json(db, rows, office=False),
    }


@router.post("/my/requests", status_code=201)
def raise_request(body: MyRequestIn, db: Db, user: CurrentUser):
    _investor(user)
    firm = _firm(db, user)
    allowed = allowed_client_ids(db, user) or []
    client_id = body.client_id or user.client_id
    if client_id not in allowed:
        raise HTTPException(404, "Client not found")
    client = db.get(Client, client_id)
    if client is None or client.firm_id != firm.id:
        raise HTTPException(404, "Client not found")
    waiting = list(db.scalars(select(ServiceRequest).where(
        ServiceRequest.firm_id == firm.id, ServiceRequest.client_id.in_(allowed),
        ServiceRequest.status.in_(OPEN_REQUEST_STATUSES))))
    if any(r.client_id == client.id and r.kind == body.kind and (r.topic or "") == (_strip(body.topic) or "") for r in waiting):
        raise HTTPException(409, "You already have a request like this open. The office will get back to you.")
    if len(waiting) >= MY_OPEN_LIMIT:
        raise HTTPException(429, f"You have {len(waiting)} requests open. Wait for the office to answer some first.")
    row = crm.create_request(db, firm, client, user, kind=body.kind, topic=body.topic, details=body.details,
                             preferred_time=body.preferred_time, channel="investor")
    db.commit()
    return crm.requests_json(db, [row], office=False)[0]


@router.post("/my/requests/{request_id}/cancel")
def cancel_my_request(request_id: int, db: Db, user: CurrentUser):
    _investor(user)
    firm = _firm(db, user)
    row = db.get(ServiceRequest, request_id)
    allowed = allowed_client_ids(db, user) or []
    if row is None or row.firm_id != firm.id or row.client_id not in allowed:
        raise HTTPException(404, "Request not found")
    if row.status not in OPEN_REQUEST_STATUSES:
        raise HTTPException(409, "This request is already closed")
    crm.cancel_by_investor(db, firm, row, user)
    db.commit()
    return crm.requests_json(db, [row], office=False)[0]
