"""CRM (package P29): leads, tasks, notes and service requests.

- `crm_leads`: prospects the office is working on: where they came from, how far along they are
  (`stage`), the amount they may invest and the next follow-up. Converting one makes a client and
  records it in `client_id`.
- `crm_tasks`: to-dos for someone in the team, due on a day, optionally about a client or a lead.
  A daily digest emails each person what is due today or overdue (`crm.task_digest`).
- `crm_notes`: notes, calls and meetings on a client's (or a lead's) timeline. Internal to the
  office: no investor route ever returns them.
- `service_requests`: what an investor asks the office from /my/requests (call me back, update my
  details, send me a statement). The office works them from a queue; the investor sees the status
  and the office's answer, and gets an email when it changes.
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from ..db import Base

LEAD_SOURCES = ("referral", "walk_in", "website", "event", "social", "existing_client", "other")
LEAD_STAGES = ("new", "contacted", "meeting", "proposal", "won", "lost")
OPEN_LEAD_STAGES = ("new", "contacted", "meeting", "proposal")
TASK_STATUSES = ("open", "done", "cancelled")
TASK_PRIORITIES = ("normal", "high")
NOTE_KINDS = ("note", "call", "meeting")
REQUEST_KINDS = ("call_back", "update_details", "statement")
REQUEST_STATUSES = ("open", "in_progress", "done", "cancelled")
OPEN_REQUEST_STATUSES = ("open", "in_progress")


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


class Lead(Base):
    __tablename__ = "crm_leads"
    __table_args__ = (
        CheckConstraint(_in("source", LEAD_SOURCES), name="ck_crm_leads_source"),
        CheckConstraint(_in("stage", LEAD_STAGES), name="ck_crm_leads_stage"),
        Index("ix_crm_leads_firm_follow_up", "firm_id", "next_follow_up",
              postgresql_where=text("stage IN ('new', 'contacted', 'meeting', 'proposal')")),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(160))
    email: Mapped[str | None] = mapped_column(String(200))
    mobile: Mapped[str | None] = mapped_column(String(20))
    city: Mapped[str | None] = mapped_column(String(80))
    source: Mapped[str] = mapped_column(String(16), default="other", server_default="other")
    source_detail: Mapped[str | None] = mapped_column(String(160))  # who referred them, which event
    stage: Mapped[str] = mapped_column(String(12), default="new", server_default="new")
    expected_amount: Mapped[Decimal | None] = mapped_column(Numeric(18, 2))
    next_follow_up: Mapped[date | None] = mapped_column(Date)
    # the person in the office who looks after this lead
    owner_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), index=True)
    notes: Mapped[str | None] = mapped_column(Text)
    lost_reason: Mapped[str | None] = mapped_column(String(300))
    # set when the lead became a client. CASCADE: the lead holds the same person's details, so deleting
    # or erasing the client (data_erasure finds CASCADE tables on its own) removes the lead it came from
    client_id: Mapped[int | None] = mapped_column(ForeignKey("clients.id", ondelete="CASCADE"), index=True)
    converted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class Task(Base):
    __tablename__ = "crm_tasks"
    __table_args__ = (
        CheckConstraint(_in("status", TASK_STATUSES), name="ck_crm_tasks_status"),
        CheckConstraint(_in("priority", TASK_PRIORITIES), name="ck_crm_tasks_priority"),
        Index("ix_crm_tasks_firm_open_due", "firm_id", "due_on", postgresql_where=text("status = 'open'")),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), index=True)
    title: Mapped[str] = mapped_column(String(200))
    details: Mapped[str | None] = mapped_column(Text)
    assigned_to: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), index=True)
    due_on: Mapped[date | None] = mapped_column(Date)
    status: Mapped[str] = mapped_column(String(10), default="open", server_default="open")
    priority: Mapped[str] = mapped_column(String(8), default="normal", server_default="normal")
    client_id: Mapped[int | None] = mapped_column(ForeignKey("clients.id", ondelete="CASCADE"), index=True)
    lead_id: Mapped[int | None] = mapped_column(ForeignKey("crm_leads.id", ondelete="CASCADE"), index=True)
    service_request_id: Mapped[int | None] = mapped_column(ForeignKey("service_requests.id", ondelete="SET NULL"))
    created_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))


class Note(Base):
    __tablename__ = "crm_notes"
    __table_args__ = (
        CheckConstraint(_in("kind", NOTE_KINDS), name="ck_crm_notes_kind"),
        CheckConstraint("client_id IS NOT NULL OR lead_id IS NOT NULL", name="ck_crm_notes_subject"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), index=True)
    client_id: Mapped[int | None] = mapped_column(ForeignKey("clients.id", ondelete="CASCADE"), index=True)
    lead_id: Mapped[int | None] = mapped_column(ForeignKey("crm_leads.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(String(8), default="note", server_default="note")
    body: Mapped[str] = mapped_column(Text)
    # when the call or meeting took place (a note: when it was written)
    happened_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    created_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class ServiceRequest(Base):
    __tablename__ = "service_requests"
    __table_args__ = (
        CheckConstraint(_in("kind", REQUEST_KINDS), name="ck_service_requests_kind"),
        CheckConstraint(_in("status", REQUEST_STATUSES), name="ck_service_requests_status"),
        Index("ix_service_requests_firm_open", "firm_id", "created_at",
              postgresql_where=text("status IN ('open', 'in_progress')")),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), index=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("clients.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(String(16))
    # which detail to update (address, mobile …) or which statement to send (valuation, capital gains …)
    topic: Mapped[str | None] = mapped_column(String(40))
    details: Mapped[str | None] = mapped_column(Text)  # in the investor's words
    preferred_time: Mapped[str | None] = mapped_column(String(80))  # for a call back: "weekday mornings"
    status: Mapped[str] = mapped_column(String(12), default="open", server_default="open")
    response: Mapped[str | None] = mapped_column(Text)  # the office's answer, shown to the investor
    # "investor" (raised on /my/requests) or "office" (logged by the team for a call or a visit)
    channel: Mapped[str] = mapped_column(String(10), default="investor", server_default="investor")
    raised_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    assigned_to: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    closed_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
