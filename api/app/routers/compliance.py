"""Compliance and data-quality reports for the office (app/services/compliance.py).

- GET /compliance                              every report with its row count
- GET /compliance/{report}                     one report's rows (the first 2,000; `truncated` says when more)
- GET /compliance/{report}/export.csv          the same rows, all of them, as a CSV
- PUT /compliance/folios/{folio_id}/nomination record a nomination opt-out (or a registered nomination) by hand

Every read takes client_id / family_id / arn_id through ClientScope and is limited to the caller's firm;
`days` sets the look-ahead of the minors and ARN reports, `since` the first date of the EUIN report,
`include_unchecked` adds to the nominee report the folios whose registrar master was never loaded.
A report's `notes` say what it could not check.

Rights (app/services/access.py): the reads need Reports view, the CSV export Reports export and the
opt-out Reports edit, checked here as well as by the PermissionGate once /api/compliance is in the
"reports" menu's prefixes.
"""

from datetime import date
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field

from .. import audit
from ..deps import ClientScope, Db, Partner, Scope
from ..models import Client, Folio
from ..services import access
from ..services import compliance as svc

router = APIRouter(prefix="/compliance", tags=["compliance"])

Days = Annotated[int | None, Query(ge=0, le=3650)]


def require_perm(menu: str, right: str):
    """The caller's role must have `right` on `menu`. Like access.require_perm, which cannot be used
    as written: with `from __future__ import annotations` in access.py its `check(db: Db, user:
    CurrentUser)` names are looked up in access.py's globals, so FastAPI reads them as query fields."""
    def check(db: Db, user: Partner) -> None:
        if not access.can(db, user, menu, right):
            raise HTTPException(403, access.refusal(menu, right))
    return Depends(check)


def ctx_of(scope: Scope, days: int | None = None, since: date | None = None, include_unchecked: bool = False) -> svc.Ctx:
    return svc.Ctx(scope.firm_id, scope.client_ids, scope.arn_id, today=date.today(), days=days, since=since,
                   include_unchecked=include_unchecked)


def report_of(key: str) -> svc.Report:
    report = svc.REPORTS.get(key)
    if report is None:
        raise HTTPException(404, "No such report")
    return report


@router.get("", dependencies=[require_perm("reports", "view")])
def reports(db: Db, user: Partner, scope: ClientScope, days: Days = None, since: date | None = None,
            include_unchecked: bool = False):
    return {"as_on": date.today().isoformat(), "reports": svc.summary(db, ctx_of(scope, days, since, include_unchecked))}


@router.get("/{key}", dependencies=[require_perm("reports", "view")])
def one(key: str, db: Db, user: Partner, scope: ClientScope, days: Days = None, since: date | None = None,
        include_unchecked: bool = False):
    report = report_of(key)
    ctx = ctx_of(scope, days, since, include_unchecked)
    ctx.limit = svc.SCREEN_CAP + 1  # a report that can stop early does; the count is then taken in the database
    rows = svc.run(db, key, ctx)
    truncated = len(rows) > svc.SCREEN_CAP
    total = svc.count(db, key, ctx) if truncated else len(rows)
    return {**svc.describe(report), "as_on": date.today().isoformat(), "total": total, "truncated": truncated,
            "notes": svc.notes(db, key, ctx), "rows": rows[:svc.SCREEN_CAP]}


@router.get("/{key}/export.csv", dependencies=[require_perm("reports", "export")])
def export(key: str, db: Db, user: Partner, scope: ClientScope, days: Days = None, since: date | None = None,
           include_unchecked: bool = False):
    report = report_of(key)
    rows = svc.run(db, key, ctx_of(scope, days, since, include_unchecked))
    name = f"{report.key.replace('_', '-')}-{date.today().isoformat()}.csv"
    return Response("﻿" + svc.to_csv(report, rows), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


class NominationIn(BaseModel):
    status: Literal["opted_out", "registered"] | None = None
    note: str | None = Field(default=None, max_length=200)


@router.put("/folios/{folio_id}/nomination", dependencies=[require_perm("reports", "edit")])
def nomination(folio_id: int, body: NominationIn, request: Request, db: Db, user: Partner):
    folio = db.get(Folio, folio_id)
    client = db.get(Client, folio.client_id) if folio else None
    if folio is None or client is None or client.firm_id != user.firm_id:
        raise HTTPException(404, "Folio not found")
    before = svc.folio_nomination(db, folio)
    row = svc.set_nomination(db, folio, body.status, user_id=user.id, note=body.note)
    audit.record(db, request, "folio.nomination", "folio", folio.id, {"nomination": before},
                 {"nomination": row.nomination, "note": row.nomination_note}, user=user)
    db.commit()
    return {"folio_id": folio.id, "folio_no": folio.folio_no, "client_id": client.id, "nomination": row.nomination,
            "note": row.nomination_note}
