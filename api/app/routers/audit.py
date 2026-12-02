"""The audit log, read-only.

- /audit         a firm's partner: that firm's events only (staff and investors are kept out)
- /admin/audit   the platform owner: every firm's, and the platform's own

Both take the same filters; /export gives the same rows as a CSV file.
"""

from __future__ import annotations

import csv
import io
from collections.abc import Iterator
from datetime import date, datetime, time, timedelta
from typing import Annotated
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from sqlalchemy import Select, or_, select
from sqlalchemy.orm import Session

from .. import audit
from ..deps import CurrentUser, Db
from ..model_parts.audit import AuditEvent
from ..models import Firm, User

router = APIRouter(tags=["audit"])

IST = ZoneInfo("Asia/Kolkata")
EXPORT_LIMIT = 100_000


def partner_only(user: CurrentUser) -> User:
    if user.role != "partner":
        raise HTTPException(403, "Only a partner can see the audit log")
    return user


def owner_only(user: CurrentUser) -> User:
    if user.role != "owner":
        raise HTTPException(403, "Only the platform owner can do this")
    return user


PartnerOnly = Annotated[User, Depends(partner_only)]
OwnerOnly = Annotated[User, Depends(owner_only)]


class Filters:
    """The filters every list and export takes. Dates are Indian dates, both ends included."""

    def __init__(
        self,
        date_from: Annotated[date | None, Query(alias="from")] = None,
        date_to: Annotated[date | None, Query(alias="to")] = None,
        actor_id: int | None = None,
        action: Annotated[str | None, Query(max_length=80)] = None,
        entity: Annotated[str | None, Query(max_length=60)] = None,
        entity_id: Annotated[str | None, Query(max_length=64)] = None,
        outcome: Annotated[str | None, Query(pattern="^(ok|failed)$")] = None,
        ip: Annotated[str | None, Query(max_length=45)] = None,
        request_id: Annotated[str | None, Query(max_length=64)] = None,
        q: Annotated[str | None, Query(max_length=100)] = None,
    ):
        if date_from and date_to and date_to < date_from:
            raise HTTPException(400, "The end date is before the start date")
        self.date_from, self.date_to = date_from, date_to
        self.actor_id, self.action, self.entity, self.entity_id = actor_id, action, entity, entity_id
        self.outcome, self.ip, self.request_id, self.q = outcome, ip, request_id, q

    def apply(self, query: Select) -> Select:
        e = AuditEvent
        if self.date_from:
            query = query.where(e.at >= datetime.combine(self.date_from, time(), IST))
        if self.date_to:
            query = query.where(e.at < datetime.combine(self.date_to + timedelta(days=1), time(), IST))
        if self.actor_id is not None:
            query = query.where(e.actor_user_id == self.actor_id)
        if self.action:
            # "client" matches client.create, client.delete …; "client.delete" only itself
            a = self.action.strip()
            query = query.where(or_(e.action == a, e.action.startswith(a + ".", autoescape=True)))
        if self.entity:
            query = query.where(e.entity == self.entity.strip())
        if self.entity_id:
            query = query.where(e.entity_id == self.entity_id.strip())
        if self.outcome == "ok":
            query = query.where(or_(e.status_code.is_(None), e.status_code < 400))
        elif self.outcome == "failed":
            query = query.where(e.status_code >= 400)
        if self.ip:
            query = query.where(e.ip == self.ip.strip())
        if self.request_id:
            query = query.where(e.request_id == self.request_id.strip())
        if self.q:
            like = f"%{self.q.strip()}%"
            query = query.where(or_(e.action.ilike(like), e.route.ilike(like), e.path.ilike(like), e.note.ilike(like)))
        return query


AuditFilters = Annotated[Filters, Depends(Filters)]


def _names(db: Session, events: list[AuditEvent]) -> tuple[dict[int, User], dict[int, str]]:
    user_ids = {i for e in events for i in (e.actor_user_id, e.impersonator_user_id) if i}
    firm_ids = {e.firm_id for e in events if e.firm_id}
    users = {u.id: u for u in db.scalars(select(User).where(User.id.in_(user_ids)))} if user_ids else {}
    firms = dict(db.execute(select(Firm.id, Firm.name).where(Firm.id.in_(firm_ids))).all()) if firm_ids else {}
    return users, firms


def _person(u: User | None, fallback_id: int | None) -> dict | None:
    if u is not None:
        return {"id": u.id, "name": u.name, "email": u.email}
    return {"id": fallback_id, "name": f"Removed user #{fallback_id}", "email": None} if fallback_id else None


def _row(e: AuditEvent, users: dict[int, User], firms: dict[int, str]) -> dict:
    return {
        "id": e.id,
        "at": e.at.isoformat() if e.at else None,
        "firm_id": e.firm_id,
        "firm": firms.get(e.firm_id) if e.firm_id else None,
        "actor": _person(users.get(e.actor_user_id), e.actor_user_id),
        "actor_role": e.actor_role,
        "impersonator": _person(users.get(e.impersonator_user_id), e.impersonator_user_id),
        "action": e.action,
        "method": e.method,
        "route": e.route,
        "path": e.path,
        "params": e.params,
        "entity": e.entity,
        "entity_id": e.entity_id,
        "status_code": e.status_code,
        "ok": e.status_code is None or e.status_code < 400,
        "note": e.note,
        "ip": e.ip,
        "user_agent": e.user_agent,
        "request_id": e.request_id,
        "body": e.body,
        "before": e.before,
        "after": e.after,
    }


def _list(db: Session, query: Select, before_id: int | None, limit: int) -> dict:
    if before_id is not None:
        query = query.where(AuditEvent.id < before_id)
    events = list(db.scalars(query.order_by(AuditEvent.id.desc()).limit(limit + 1)))
    more = len(events) > limit
    events = events[:limit]
    users, firms = _names(db, events)
    return {
        "events": [_row(e, users, firms) for e in events],
        "more": more,
        "next_before_id": events[-1].id if more and events else None,
    }


def _facets(db: Session, query: Select) -> dict:
    sub = query.subquery()
    actions = sorted(db.scalars(select(sub.c.action).distinct()))
    actor_ids = [i for i in db.scalars(select(sub.c.actor_user_id).distinct()) if i]
    actors = db.scalars(select(User).where(User.id.in_(actor_ids)).order_by(User.name)) if actor_ids else []
    return {
        "actions": actions,
        "actors": [{"id": u.id, "name": u.name, "email": u.email, "role": u.role} for u in actors],
    }


def _safe(cell) -> object:
    """Keep spreadsheet programs from running a cell as a formula."""
    if isinstance(cell, str) and cell[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + cell
    return cell


def _export(db: Session, request: Request, user: User, query: Select, filters: Filters, name: str) -> StreamingResponse:
    events = list(db.scalars(query.order_by(AuditEvent.id.desc()).limit(EXPORT_LIMIT + 1)))
    if len(events) > EXPORT_LIMIT:
        raise HTTPException(400, f"That is more than {EXPORT_LIMIT:,} events. Narrow the dates or filters.")
    users, firms = _names(db, events)
    # the export itself goes on the record (after the rows were read, so it is not in this file)
    applied = {k: str(v) for k, v in vars(filters).items() if v not in (None, "")}
    audit.record(db, request, "audit.export", "audit", None, after={"filters": applied, "rows": len(events)}, user=user)
    db.commit()

    def rows() -> Iterator[str]:
        out = io.StringIO()
        writer = csv.writer(out)
        out.write("﻿")  # so Excel reads it as UTF-8
        writer.writerow(audit.CSV_HEADER)
        for i, e in enumerate(events):
            actor = users.get(e.actor_user_id)
            writer.writerow([_safe(c) for c in audit.csv_row(e, actor.email if actor else None, firms.get(e.firm_id))])
            if i % 500 == 499:
                yield out.getvalue()
                out.seek(0)
                out.truncate(0)
        yield out.getvalue()

    stamp = datetime.now(IST).strftime("%Y-%m-%d")
    return StreamingResponse(
        rows(), media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{name}-{stamp}.csv"', "Cache-Control": "no-store"},
    )


# ---------------------------------------------------------------- a firm's partner

def _firm_query(user: User, filters: Filters) -> Select:
    return filters.apply(select(AuditEvent).where(AuditEvent.firm_id == user.firm_id))


@router.get("/audit")
def firm_audit(
    db: Db, user: PartnerOnly, filters: AuditFilters,
    before_id: int | None = None, limit: Annotated[int, Query(ge=1, le=500)] = 100,
):
    return _list(db, _firm_query(user, filters), before_id, limit)


@router.get("/audit/facets")
def firm_facets(db: Db, user: PartnerOnly):
    return _facets(db, select(AuditEvent.action, AuditEvent.actor_user_id).where(AuditEvent.firm_id == user.firm_id))


@router.get("/audit/export")
def firm_export(request: Request, db: Db, user: PartnerOnly, filters: AuditFilters):
    return _export(db, request, user, _firm_query(user, filters), filters, "audit-log")


# ---------------------------------------------------------------- the platform owner

def _admin_query(filters: Filters, firm_id: int | None, platform: bool) -> Select:
    query = select(AuditEvent)
    if platform:
        query = query.where(AuditEvent.firm_id.is_(None))
    elif firm_id is not None:
        query = query.where(AuditEvent.firm_id == firm_id)
    return filters.apply(query)


@router.get("/admin/audit")
def admin_audit(
    db: Db, user: OwnerOnly, filters: AuditFilters,
    firm_id: int | None = None, platform: bool = False,
    before_id: int | None = None, limit: Annotated[int, Query(ge=1, le=500)] = 100,
):
    """`firm_id` limits it to one firm; `platform=true` to events that belong to no firm."""
    return _list(db, _admin_query(filters, firm_id, platform), before_id, limit)


@router.get("/admin/audit/facets")
def admin_facets(db: Db, user: OwnerOnly):
    facets = _facets(db, select(AuditEvent.action, AuditEvent.actor_user_id))
    facets["firms"] = [{"id": i, "name": n} for i, n in db.execute(select(Firm.id, Firm.name).order_by(Firm.name))]
    return facets


@router.get("/admin/audit/export")
def admin_export(request: Request, db: Db, user: OwnerOnly, filters: AuditFilters, firm_id: int | None = None, platform: bool = False):
    return _export(db, request, user, _admin_query(filters, firm_id, platform), filters, "audit-log-all")
