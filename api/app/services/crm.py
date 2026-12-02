"""CRM (package P29): leads, tasks, notes and service requests.

- `convert_lead` makes a client from a lead (name, email, mobile, city, optional PAN and ARN, a new
  family when asked) and moves the lead's notes and open tasks onto the client's timeline.
- `timeline` merges a client's notes, calls, meetings, tasks and service requests, newest first.
  It is for the office only: nothing here is ever sent to an investor except service requests
  through `request_json(..., office=False)`.
- `create_request` / `update_request`: an investor's request reaches the office by email; every
  status change (and the office's answer) reaches the investor by email.
- `task_digest` (the daily per-firm `crm.task_digest` job): each person in the office gets one email
  with their tasks due today or overdue and their leads to follow up; tasks nobody owns go to the
  partners. Nothing is sent to someone with nothing due.

Email goes through the outbox (`app.services.mailer.send_email`); the caller commits.
"""

from __future__ import annotations

import logging
from datetime import UTC, date, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from ..models import Client, Family, Firm, User
from .access import OFFICE_ROLES
from .pdf.render import num as indian_number
from ..model_parts.crm import (
    OPEN_LEAD_STAGES,
    OPEN_REQUEST_STATUSES,
    Lead,
    Note,
    ServiceRequest,
    Task,
)

log = logging.getLogger("app.crm")

IST = ZoneInfo("Asia/Kolkata")


class CrmSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", env_prefix="CRM_")

    # email the office when an investor raises a service request
    notify_office: bool = True
    # email the investor when the office changes a request's status or answers it
    notify_investor: bool = True
    # the daily digest lists at most this many tasks per person (the rest are counted)
    digest_max_items: int = 40


_settings: CrmSettings | None = None


def crm_settings() -> CrmSettings:
    global _settings
    if _settings is None:
        _settings = CrmSettings()
    return _settings


SOURCE_LABELS = {
    "referral": "Referral", "walk_in": "Walk-in", "website": "Website", "event": "Event or seminar",
    "social": "Social media", "existing_client": "Existing client", "other": "Other",
}
STAGE_LABELS = {
    "new": "New", "contacted": "Contacted", "meeting": "Meeting set", "proposal": "Proposal sent",
    "won": "Became a client", "lost": "Lost",
}
NOTE_LABELS = {"note": "Note", "call": "Call", "meeting": "Meeting"}
REQUEST_LABELS = {"call_back": "Call me back", "update_details": "Update my details", "statement": "Send me a statement"}
REQUEST_STATUS_LABELS = {"open": "Received", "in_progress": "In progress", "done": "Done", "cancelled": "Cancelled"}
TASK_STATUS_LABELS = {"open": "Open", "done": "Done", "cancelled": "Cancelled"}


def now() -> datetime:
    return datetime.now(UTC)


def today_ist(at: datetime | None = None) -> date:
    return (at or now()).astimezone(IST).date()


def ist(when: datetime | None) -> str:
    return when.astimezone(IST).strftime("%d %b %Y, %I:%M %p IST") if when else "–"


def public_url() -> str:
    from ..config import settings
    from ..integrations.mail import mail_settings

    return (mail_settings().public_url or settings.web_origin).rstrip("/")


def money(v: Decimal | None) -> float | None:
    return float(round(v, 2)) if v is not None else None


# ---------------------------------------------------------------- email

def send(db: Session, firm: Firm | None, to: list[str], subject: str, body: str) -> int:
    """Queue one plain-text email per address through the outbox. Returns how many were queued."""
    from .email_templates import render_text_email
    from .mailer import MailInputError, send_email

    html, text_ = render_text_email(firm, subject, body)
    sent = 0
    seen: set[str] = set()
    for address in to:
        key = (address or "").strip().lower()
        if not key or key in seen:
            continue
        seen.add(key)
        try:
            send_email(db, firm.id if firm is not None else None, address, subject, html, text_, "transactional")
            sent += 1
        except MailInputError:
            log.warning("could not queue %r to %s", subject, address)
    return sent


def office_recipients(db: Session, firm: Firm, assigned_to: int | None = None) -> list[str]:
    """Who hears about a new request: the person it is assigned to, else the partners and the
    firm's contact address."""
    if assigned_to:
        person = db.get(User, assigned_to)
        if person is not None and person.is_active and person.firm_id == firm.id and person.email:
            return [person.email]
    out = [e for e in db.scalars(select(User.email).where(
        User.firm_id == firm.id, User.role == "partner", User.is_active.is_(True))) if e]
    if firm.contact_email:
        out.append(firm.contact_email)
    return out


# ---------------------------------------------------------------- names

def user_names(db: Session, ids) -> dict[int, str]:
    ids = {i for i in ids if i}
    return dict(db.execute(select(User.id, User.name).where(User.id.in_(ids))).all()) if ids else {}


def client_names(db: Session, ids) -> dict[int, str]:
    ids = {i for i in ids if i}
    return dict(db.execute(select(Client.id, Client.name).where(Client.id.in_(ids))).all()) if ids else {}


def lead_names(db: Session, ids) -> dict[int, str]:
    ids = {i for i in ids if i}
    return dict(db.execute(select(Lead.id, Lead.name).where(Lead.id.in_(ids))).all()) if ids else {}


# ---------------------------------------------------------------- JSON rows

def lead_json(row: Lead, users: dict[int, str], clients: dict[int, str], today: date | None = None) -> dict:
    today = today or today_ist()
    open_ = row.stage in OPEN_LEAD_STAGES
    return {
        "id": row.id, "name": row.name, "email": row.email, "mobile": row.mobile, "city": row.city,
        "source": row.source, "source_label": SOURCE_LABELS.get(row.source, row.source), "source_detail": row.source_detail,
        "stage": row.stage, "stage_label": STAGE_LABELS.get(row.stage, row.stage), "open": open_,
        "expected_amount": money(row.expected_amount), "next_follow_up": row.next_follow_up,
        "follow_up_due": bool(open_ and row.next_follow_up and row.next_follow_up <= today),
        "follow_up_overdue": bool(open_ and row.next_follow_up and row.next_follow_up < today),
        "owner_id": row.owner_id, "owner_name": users.get(row.owner_id) if row.owner_id else None,
        "notes": row.notes, "lost_reason": row.lost_reason,
        "client_id": row.client_id, "client_name": clients.get(row.client_id) if row.client_id else None,
        "converted_at": row.converted_at, "created_at": row.created_at, "updated_at": row.updated_at,
    }


def leads_json(db: Session, rows: list[Lead]) -> list[dict]:
    users = user_names(db, [r.owner_id for r in rows])
    clients = client_names(db, [r.client_id for r in rows])
    today = today_ist()
    return [lead_json(r, users, clients, today) for r in rows]


def task_json(row: Task, users: dict[int, str], clients: dict[int, str], leads: dict[int, str], today: date | None = None) -> dict:
    today = today or today_ist()
    open_ = row.status == "open"
    return {
        "id": row.id, "title": row.title, "details": row.details, "status": row.status,
        "status_label": TASK_STATUS_LABELS.get(row.status, row.status), "priority": row.priority, "due_on": row.due_on,
        "due_today": bool(open_ and row.due_on == today), "overdue": bool(open_ and row.due_on and row.due_on < today),
        "assigned_to": row.assigned_to, "assigned_to_name": users.get(row.assigned_to) if row.assigned_to else None,
        "client_id": row.client_id, "client_name": clients.get(row.client_id) if row.client_id else None,
        "lead_id": row.lead_id, "lead_name": leads.get(row.lead_id) if row.lead_id else None,
        "service_request_id": row.service_request_id,
        "created_by": row.created_by, "created_by_name": users.get(row.created_by) if row.created_by else None,
        "created_at": row.created_at, "completed_at": row.completed_at,
    }


def tasks_json(db: Session, rows: list[Task]) -> list[dict]:
    users = user_names(db, [i for r in rows for i in (r.assigned_to, r.created_by)])
    clients = client_names(db, [r.client_id for r in rows])
    leads = lead_names(db, [r.lead_id for r in rows])
    today = today_ist()
    return [task_json(r, users, clients, leads, today) for r in rows]


def note_json(row: Note, users: dict[int, str]) -> dict:
    return {
        "id": row.id, "kind": row.kind, "kind_label": NOTE_LABELS.get(row.kind, row.kind), "body": row.body,
        "client_id": row.client_id, "lead_id": row.lead_id, "happened_at": row.happened_at,
        "created_by": row.created_by, "created_by_name": users.get(row.created_by) if row.created_by else None,
        "created_at": row.created_at, "updated_at": row.updated_at,
    }


def notes_json(db: Session, rows: list[Note]) -> list[dict]:
    users = user_names(db, [r.created_by for r in rows])
    return [note_json(r, users) for r in rows]


def request_json(row: ServiceRequest, clients: dict[int, str], users: dict[int, str] | None = None, *, office: bool) -> dict:
    """An investor sees what they asked, its status and the office's answer; nothing about who in
    the office handles it."""
    out = {
        "id": row.id, "kind": row.kind, "kind_label": REQUEST_LABELS.get(row.kind, row.kind), "topic": row.topic,
        "details": row.details, "preferred_time": row.preferred_time, "status": row.status,
        "status_label": REQUEST_STATUS_LABELS.get(row.status, row.status), "open": row.status in OPEN_REQUEST_STATUSES,
        "response": row.response, "client_id": row.client_id, "client_name": clients.get(row.client_id),
        "created_at": row.created_at, "updated_at": row.updated_at, "closed_at": row.closed_at,
    }
    if office:
        users = users or {}
        out |= {
            "channel": row.channel,
            "raised_by": row.raised_by, "raised_by_name": users.get(row.raised_by) if row.raised_by else None,
            "assigned_to": row.assigned_to, "assigned_to_name": users.get(row.assigned_to) if row.assigned_to else None,
        }
    return out


def requests_json(db: Session, rows: list[ServiceRequest], *, office: bool) -> list[dict]:
    clients = client_names(db, [r.client_id for r in rows])
    users = user_names(db, [i for r in rows for i in (r.raised_by, r.assigned_to)]) if office else None
    return [request_json(r, clients, users, office=office) for r in rows]


# ---------------------------------------------------------------- leads

class Refused(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def convert_lead(db: Session, lead: Lead, user: User, *, pan: str | None = None, arn_id: int | None = None,
                 family_id: int | None = None, new_family: bool = False) -> Client:
    """Make a client from the lead and mark the lead won. The caller has checked the ARN and family
    belong to the firm, and commits (a PAN the firm already has raises IntegrityError on flush)."""
    if lead.client_id is not None or lead.stage == "won":
        raise Refused(409, "This lead is already a client")
    data = {"name": lead.name, "email": lead.email, "mobile": lead.mobile, "city": lead.city,
            "pan": pan or None, "arn_id": arn_id, "family_id": family_id, "is_family_head": False}
    if pan and db.scalar(select(Client.id).where(Client.firm_id == lead.firm_id, Client.pan == pan)):
        raise Refused(409, "A client with this PAN already exists")
    if new_family:
        family = Family(firm_id=lead.firm_id, name=f"{lead.name.split()[-1] if lead.name.split() else lead.name} family")
        db.add(family)
        db.flush()
        data["family_id"], data["is_family_head"] = family.id, True
    # the lead's own notes stay internal: on the timeline, never in Client.notes (an investor reads that)
    client = Client(firm_id=lead.firm_id, **data)
    db.add(client)
    db.flush()
    lead.client_id = client.id
    lead.stage = "won"
    lead.converted_at = now()
    lead.next_follow_up = None
    # the lead's history moves to the client's timeline
    for note in db.scalars(select(Note).where(Note.lead_id == lead.id, Note.firm_id == lead.firm_id)):
        note.client_id = client.id
    for task in db.scalars(select(Task).where(Task.lead_id == lead.id, Task.firm_id == lead.firm_id)):
        task.client_id = client.id
    if lead.notes:
        db.add(Note(firm_id=lead.firm_id, client_id=client.id, lead_id=lead.id, kind="note", created_by=lead.created_by,
                    body=lead.notes, happened_at=lead.created_at or now()))
    db.add(Note(firm_id=lead.firm_id, client_id=client.id, lead_id=lead.id, kind="note", created_by=user.id,
                body=f"Became a client (lead from {SOURCE_LABELS.get(lead.source, lead.source).lower()}"
                     + (f", expected ₹{indian_number(lead.expected_amount, 0)}" if lead.expected_amount else "") + ")."))
    db.flush()
    return client


def pipeline(db: Session, firm_id: int) -> list[dict]:
    rows = db.execute(select(Lead.stage, func.count(), func.coalesce(func.sum(Lead.expected_amount), 0))
                      .where(Lead.firm_id == firm_id).group_by(Lead.stage)).all()
    by = {s: (n, amt) for s, n, amt in rows}
    return [{"stage": s, "label": STAGE_LABELS[s], "count": by.get(s, (0, 0))[0],
             "expected_amount": money(Decimal(by.get(s, (0, 0))[1]))} for s in STAGE_LABELS]


# ---------------------------------------------------------------- tasks

def set_task_status(task: Task, status: str, user: User) -> None:
    if status == task.status:
        return
    task.status = status
    if status == "open":
        task.completed_at, task.completed_by = None, None
    else:
        task.completed_at, task.completed_by = now(), user.id


# ---------------------------------------------------------------- timeline

def timeline(db: Session, firm_id: int, client_id: int, limit: int = 200) -> list[dict]:
    """A client's notes, calls, meetings, tasks and service requests, newest first. Office only."""
    notes = list(db.scalars(select(Note).where(Note.firm_id == firm_id, Note.client_id == client_id)
                            .order_by(Note.happened_at.desc()).limit(limit)))
    tasks = list(db.scalars(select(Task).where(Task.firm_id == firm_id, Task.client_id == client_id)
                            .order_by(Task.created_at.desc()).limit(limit)))
    reqs = list(db.scalars(select(ServiceRequest).where(ServiceRequest.firm_id == firm_id, ServiceRequest.client_id == client_id)
                           .order_by(ServiceRequest.created_at.desc()).limit(limit)))
    out: list[dict] = []
    for n in notes_json(db, notes):
        out.append({"type": n["kind"], "id": f"note-{n['id']}", "at": n["happened_at"], "note": n})
    for t in tasks_json(db, tasks):
        at = t["completed_at"] or t["created_at"]
        out.append({"type": "task", "id": f"task-{t['id']}", "at": at, "task": t})
    for r in requests_json(db, reqs, office=True):
        out.append({"type": "request", "id": f"request-{r['id']}", "at": r["created_at"], "request": r})

    def key(e: dict):
        at = e["at"]
        return at if isinstance(at, datetime) else datetime.min.replace(tzinfo=UTC)

    out.sort(key=key, reverse=True)
    return out[:limit]


# ---------------------------------------------------------------- service requests

def investor_address(db: Session, row: ServiceRequest) -> str | None:
    client = db.get(Client, row.client_id)
    if client is not None and client.email:
        return client.email
    asker = db.get(User, row.raised_by) if row.raised_by else None
    if asker is not None and asker.role == "client":
        return asker.email
    login = db.scalar(select(User.email).where(User.client_id == row.client_id, User.role == "client",
                                               User.is_active.is_(True)).limit(1))
    return login


def _describe(row: ServiceRequest) -> str:
    label = REQUEST_LABELS.get(row.kind, row.kind)
    return f"{label}{f' ({row.topic})' if row.topic else ''}"


def create_request(db: Session, firm: Firm, client: Client, user: User, *, kind: str, topic: str | None,
                   details: str | None, preferred_time: str | None, channel: str) -> ServiceRequest:
    row = ServiceRequest(
        firm_id=firm.id, client_id=client.id, kind=kind, topic=(topic or "").strip() or None,
        details=(details or "").strip() or None, preferred_time=(preferred_time or "").strip() or None,
        status="open", channel=channel, raised_by=user.id, created_at=now(),
    )
    db.add(row)
    db.flush()
    if channel == "investor" and crm_settings().notify_office:
        send(db, firm, office_recipients(db, firm), f"New request from {client.name}: {_describe(row).lower()}",
             f"{client.name} asked: {_describe(row)}.\n\n"
             + (f"What they wrote:\n{row.details}\n\n" if row.details else "")
             + (f"Best time to call: {row.preferred_time}\n" if row.preferred_time else "")
             + (f"Mobile on file: {client.mobile}\n" if client.mobile and row.kind == "call_back" else "")
             + f"\nOpen the request queue: {public_url()}/crm/requests")
    return row


def update_request(db: Session, firm: Firm, row: ServiceRequest, user: User, *, status: str | None,
                   response: str | None, assigned_to: int | None, assign: bool) -> ServiceRequest:
    """Change status, answer and who handles it; email the investor when status or answer change."""
    before = (row.status, row.response)
    if assign:
        row.assigned_to = assigned_to
    if response is not None:
        row.response = response.strip() or None
    if status is not None and status != row.status:
        row.status = status
        if status in OPEN_REQUEST_STATUSES:
            row.closed_at, row.closed_by = None, None
        else:
            row.closed_at, row.closed_by = now(), user.id
    row.updated_at = now()
    db.flush()
    changed = (row.status, row.response) != before
    if changed and crm_settings().notify_investor:
        to = investor_address(db, row)
        if to:
            word = {"in_progress": "is being worked on", "done": "is done", "cancelled": "was cancelled",
                    "open": "was received"}.get(row.status, "was updated")
            send(db, firm, [to], f"Your request {word}",
                 f"Your request to {firm.name} ({_describe(row).lower()}, made {ist(row.created_at)}) {word}.\n\n"
                 + (f"Their answer:\n{row.response}\n\n" if row.response else "")
                 + f"See your requests: {public_url()}/my/requests\n\nQuestions? Reply to this email to reach {firm.name}.")
    return row


def cancel_by_investor(db: Session, firm: Firm, row: ServiceRequest, user: User) -> ServiceRequest:
    row.status = "cancelled"
    row.closed_at, row.closed_by = now(), user.id
    row.updated_at = now()
    db.flush()
    if crm_settings().notify_office:
        client = db.get(Client, row.client_id)
        send(db, firm, office_recipients(db, firm, row.assigned_to),
             f"Request cancelled by {client.name if client else 'the investor'}",
             f"{client.name if client else 'The investor'} cancelled their request: {_describe(row).lower()}, "
             f"made {ist(row.created_at)}.\n\n{public_url()}/crm/requests")
    return row


# ---------------------------------------------------------------- daily digest

def task_digest(db: Session, firm_id: int, at: datetime | None = None) -> dict:
    """Email each person in the office their tasks due today or overdue, and their leads to follow
    up. Open tasks and leads with no one on them, or with someone who has left (an inactive or
    deleted login), go to every partner. The caller commits."""
    firm = db.get(Firm, firm_id)
    if firm is None or not firm.is_active:
        return {"skipped": "firm off or gone"}
    today = today_ist(at)
    team = list(db.scalars(select(User).where(User.firm_id == firm_id, User.role.in_(OFFICE_ROLES),
                                              User.is_active.is_(True)).order_by(User.id)))
    if not team:
        return {"emails": 0, "people": 0}
    tasks = list(db.scalars(select(Task).where(Task.firm_id == firm_id, Task.status == "open", Task.due_on.is_not(None),
                                               Task.due_on <= today).order_by(Task.due_on, Task.priority.desc(), Task.id)))
    leads = list(db.scalars(select(Lead).where(Lead.firm_id == firm_id, Lead.stage.in_(OPEN_LEAD_STAGES),
                                               Lead.next_follow_up.is_not(None), Lead.next_follow_up <= today)
                            .order_by(Lead.next_follow_up, Lead.id)))
    clients = client_names(db, [t.client_id for t in tasks])
    lead_by = lead_names(db, [t.lead_id for t in tasks])
    partners = {u.id for u in team if u.role == "partner"}
    active = {u.id for u in team}
    # someone who has left keeps their tasks and leads: name them so a partner knows whose they were
    gone_ids = ({t.assigned_to for t in tasks} | {ld.owner_id for ld in leads}) - active - {None}
    gone = dict(db.execute(select(User.id, User.name).where(User.id.in_(gone_ids))).all()) if gone_ids else {}

    def unowned(who: int | None) -> bool:
        return who is None or who not in active

    def was(who: int | None) -> str:
        if who is None:
            return ""
        return f" (was {gone.get(who) or 'someone who has left'})"

    cap = crm_settings().digest_max_items
    emails = people = 0
    for person in team:
        is_partner = person.id in partners
        mine = [t for t in tasks if t.assigned_to == person.id or (is_partner and unowned(t.assigned_to))]
        follow = [ld for ld in leads if ld.owner_id == person.id or (is_partner and unowned(ld.owner_id))]
        if not mine and not follow:
            continue
        people += 1
        due_today = [t for t in mine if t.due_on == today]
        overdue = [t for t in mine if t.due_on < today]

        def line(t: Task) -> str:
            about = clients.get(t.client_id) or lead_by.get(t.lead_id)
            late = f" (due {t.due_on.strftime('%d %b')})" if t.due_on < today else ""
            return (f"- {'[High] ' if t.priority == 'high' else ''}{t.title}"
                    f"{f' — {about}' if about else ''}{late}"
                    f"{' (not assigned)' if t.assigned_to is None else was(t.assigned_to) if t.assigned_to not in active else ''}")

        parts = []
        if due_today:
            parts.append("Due today:\n" + "\n".join(line(t) for t in due_today[:cap]))
        if overdue:
            parts.append("Overdue:\n" + "\n".join(line(t) for t in overdue[:cap]))
        hidden = max(0, len(due_today) - cap) + max(0, len(overdue) - cap)
        if hidden:
            parts.append(f"…and {hidden} more.")
        if follow:
            parts.append("Leads to follow up:\n" + "\n".join(
                f"- {ld.name} ({STAGE_LABELS[ld.stage].lower()}"
                + (f", follow-up was {ld.next_follow_up.strftime('%d %b')}" if ld.next_follow_up < today else "")
                + ")" + (was(ld.owner_id) if ld.owner_id is not None and ld.owner_id not in active else "")
                for ld in follow[:cap]))
        bits = []
        if due_today:
            bits.append(f"{len(due_today)} due today")
        if overdue:
            bits.append(f"{len(overdue)} overdue")
        if follow:
            bits.append(f"{len(follow)} lead follow-up{'s' if len(follow) != 1 else ''}")
        subject = "Your day: " + ", ".join(bits)
        body = (f"Good morning {person.name.split()[0] if person.name else ''}. Here is what needs you today, "
                f"{today.strftime('%d %b %Y')}.\n\n" + "\n\n".join(parts)
                + f"\n\nOpen your tasks: {public_url()}/crm/tasks")
        emails += send(db, firm, [person.email], subject, body)
    db.flush()
    return {"emails": emails, "people": people, "tasks": len(tasks), "follow_ups": len(leads)}


def overview(db: Session, user: User) -> dict:
    firm_id = user.firm_id
    today = today_ist()
    open_tasks = select(func.count()).select_from(Task).where(Task.firm_id == firm_id, Task.status == "open")
    mine = open_tasks.where(Task.assigned_to == user.id)
    open_leads = select(func.count()).select_from(Lead).where(Lead.firm_id == firm_id, Lead.stage.in_(OPEN_LEAD_STAGES))
    # a partner also sees tasks nobody has, and those of someone who has left
    active_team = select(User.id).where(User.firm_id == firm_id, User.is_active.is_(True))
    who = (or_(Task.assigned_to == user.id, Task.assigned_to.is_(None), Task.assigned_to.not_in(active_team))
           if user.role == "partner" else Task.assigned_to == user.id)
    my_tasks = list(db.scalars(select(Task).where(
        Task.firm_id == firm_id, Task.status == "open", Task.due_on.is_not(None), Task.due_on <= today, who,
    ).order_by(Task.due_on, Task.priority.desc(), Task.id).limit(20)))
    follow = list(db.scalars(select(Lead).where(
        Lead.firm_id == firm_id, Lead.stage.in_(OPEN_LEAD_STAGES), Lead.next_follow_up.is_not(None),
        Lead.next_follow_up <= today).order_by(Lead.next_follow_up, Lead.id).limit(20)))
    reqs = list(db.scalars(select(ServiceRequest).where(
        ServiceRequest.firm_id == firm_id, ServiceRequest.status.in_(OPEN_REQUEST_STATUSES))
        .order_by(ServiceRequest.created_at).limit(10)))
    pipe = pipeline(db, firm_id)
    return {
        "counts": {
            "open_leads": db.scalar(open_leads) or 0,
            "pipeline_amount": sum((p["expected_amount"] or 0) for p in pipe if p["stage"] in OPEN_LEAD_STAGES),
            "follow_ups_due": db.scalar(open_leads.where(Lead.next_follow_up.is_not(None), Lead.next_follow_up <= today)) or 0,
            "open_tasks": db.scalar(open_tasks) or 0,
            "my_due_today": db.scalar(mine.where(Task.due_on == today)) or 0,
            "my_overdue": db.scalar(mine.where(Task.due_on < today)) or 0,
            "open_requests": db.scalar(select(func.count()).select_from(ServiceRequest).where(
                ServiceRequest.firm_id == firm_id, ServiceRequest.status.in_(OPEN_REQUEST_STATUSES))) or 0,
        },
        "pipeline": pipe,
        "my_tasks": tasks_json(db, my_tasks),
        "follow_ups": leads_json(db, follow),
        "requests": requests_json(db, reqs, office=True),
        "today": today,
    }
