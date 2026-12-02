"""Data-principal requests: an investor asks for a copy of their data, a correction, erasure, or
raises a grievance; the office answers within DATA_REQUEST_DUE_DAYS (90) from a queue.

- `create` adds one (from /my/data, or logged by the office for a call or a letter), sets its due
  date and emails the firm's partners and contact address.
- `close` records the outcome and emails the investor the office's answer.
- `due_reminders` (the daily per-firm `data.requests_due` job) emails the office a list of requests
  that are overdue or due within DATA_REQUEST_DUE_SOON_DAYS (7), once a day at most.
"""

from __future__ import annotations

import math
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..model_parts.data_requests import OPEN_REQUEST_STATUSES, DataRequest
from ..models import Client, Firm, User
from .data_erasure import _mail, firm_recipients
from .data_export import ist, lifecycle_settings, now, public_url

KIND_LABELS = {
    "access": "A copy of my data",
    "correction": "Correct my data",
    "erasure": "Erase my data",
    "grievance": "A complaint about my data",
}
STATUS_LABELS = {
    "open": "Open", "in_progress": "In progress", "completed": "Completed", "rejected": "Turned down", "withdrawn": "Withdrawn",
}


def is_overdue(row: DataRequest, at: datetime | None = None) -> bool:
    return row.status in OPEN_REQUEST_STATUSES and row.due_at is not None and row.due_at < (at or now())


def days_left(row: DataRequest, at: datetime | None = None) -> int | None:
    if row.status not in OPEN_REQUEST_STATUSES or row.due_at is None:
        return None
    return math.ceil((row.due_at - (at or now())).total_seconds() / 86400)


def request_json(row: DataRequest, names: dict[int, str] | None = None, clients: dict[int, str] | None = None) -> dict:
    names, clients = names or {}, clients or {}
    left = days_left(row)
    soon = lifecycle_settings().request_due_soon_days
    return {
        "id": row.id, "kind": row.kind, "kind_label": KIND_LABELS.get(row.kind, row.kind), "status": row.status,
        "status_label": STATUS_LABELS.get(row.status, row.status), "details": row.details, "response": row.response,
        "channel": row.channel, "client_id": row.client_id, "client_name": clients.get(row.client_id) if row.client_id else None,
        "requested_by": row.requested_by, "requested_by_name": names.get(row.requested_by) if row.requested_by else None,
        "assigned_to": row.assigned_to, "assigned_to_name": names.get(row.assigned_to) if row.assigned_to else None,
        "created_at": row.created_at, "due_at": row.due_at, "closed_at": row.closed_at, "result": row.result,
        "overdue": is_overdue(row), "days_left": left, "due_soon": left is not None and 0 <= left <= soon,
    }


def rows_json(db: Session, rows: list[DataRequest]) -> list[dict]:
    user_ids = {i for r in rows for i in (r.requested_by, r.assigned_to) if i}
    client_ids = {r.client_id for r in rows if r.client_id}
    names = dict(db.execute(select(User.id, User.name).where(User.id.in_(user_ids))).all()) if user_ids else {}
    clients = dict(db.execute(select(Client.id, Client.name).where(Client.id.in_(client_ids))).all()) if client_ids else {}
    return [request_json(r, names, clients) for r in rows]


def create(db: Session, firm: Firm, client: Client, kind: str, details: str | None, user: User, channel: str) -> DataRequest:
    created = now()
    row = DataRequest(
        firm_id=firm.id, client_id=client.id, kind=kind, status="open", details=(details or "").strip() or None,
        channel=channel, requested_by=user.id, created_at=created,
        due_at=created + timedelta(days=lifecycle_settings().request_due_days),
    )
    db.add(row)
    db.flush()
    who = client.name if channel == "investor" else f"{client.name} (logged by {user.name})"
    _mail(db, firm, firm_recipients(db, firm), f"New data request: {KIND_LABELS[kind].lower()}",
          f"{who} made a data request: {KIND_LABELS[kind]}.\n\n"
          + (f"What they wrote:\n{row.details}\n\n" if row.details else "")
          + f"It is due by {ist(row.due_at)}. Answer it from Settings, Data: {public_url()}/settings/data")
    return row


def investor_address(db: Session, row: DataRequest) -> str | None:
    client = db.get(Client, row.client_id) if row.client_id else None
    if client is not None and client.email:
        return client.email
    asker = db.get(User, row.requested_by) if row.requested_by else None
    return asker.email if asker is not None and asker.role == "client" else None


def close(db: Session, firm: Firm, row: DataRequest, status: str, response: str | None, user: User, *,
          notify: bool = True, to: str | None = None) -> DataRequest:
    """Record the outcome and email the investor (at `to`, or the address on file)."""
    row.status = status
    if response is not None:
        row.response = response.strip() or None
    row.closed_at = now()
    row.closed_by = user.id
    db.flush()
    to = (to or investor_address(db, row)) if notify else None
    if to:
        word = {"completed": "has been dealt with", "rejected": "could not be done"}.get(status, "has been closed")
        _mail(db, firm, [to], f"Your data request {word}",
              f"Your request to {firm.name} ({KIND_LABELS[row.kind].lower()}, made {ist(row.created_at)}) {word}.\n\n"
              + (f"Their answer:\n{row.response}\n\n" if row.response else "")
              + f"Questions? Reply to this email to reach {firm.name}.")
    return row


def due_reminders(db: Session, firm_id: int, at: datetime | None = None) -> dict:
    """Email the office once a day about requests overdue or nearly due. The caller commits."""
    at = at or now()
    firm = db.get(Firm, firm_id)
    if firm is None:
        return {"skipped": "gone"}
    soon = at + timedelta(days=lifecycle_settings().request_due_soon_days)
    day_start = at.replace(hour=0, minute=0, second=0, microsecond=0)
    rows = list(db.scalars(select(DataRequest).where(
        DataRequest.firm_id == firm_id, DataRequest.status.in_(OPEN_REQUEST_STATUSES), DataRequest.due_at <= soon,
    ).order_by(DataRequest.due_at)))
    rows = [r for r in rows if r.reminded_at is None or r.reminded_at < day_start]
    if not rows:
        return {"overdue": 0, "due_soon": 0, "emails": 0}
    names = dict(db.execute(select(Client.id, Client.name).where(Client.id.in_({r.client_id for r in rows if r.client_id}))).all())
    lines = []
    overdue = 0
    for r in rows:
        late = r.due_at < at
        overdue += late
        lines.append(f"- {names.get(r.client_id, 'An investor')}: {KIND_LABELS[r.kind].lower()}, "
                     f"{'OVERDUE since' if late else 'due'} {ist(r.due_at)}")
        r.reminded_at = at
    subject = f"{overdue} data request(s) overdue" if overdue else "Data requests due soon"
    sent = _mail(db, firm, firm_recipients(db, firm), subject,
                 "These data requests need an answer:\n\n" + "\n".join(lines)
                 + f"\n\nOpen the queue in Settings, Data: {public_url()}/settings/data")
    db.flush()
    return {"overdue": overdue, "due_soon": len(rows) - overdue, "emails": sent}
