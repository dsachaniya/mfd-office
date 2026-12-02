"""Portfolio corrections (package P42): the office fixes what the feeds got wrong. Office only.

- GET    /corrections                          the journal of changes (?client_id=), newest first, each with
                                                whether it can be undone now
- GET    /corrections/clients/{client_id}      one client's folios and every transaction on file, counted or not
- POST   /corrections/clients/{client_id}/transactions   add a transaction by hand (locked unless told not to)
- PATCH  /corrections/transactions/{txn_id}    change a transaction; it is locked so imports leave it alone
- DELETE /corrections/transactions/{txn_id}    take a transaction out (a hand-entered one is deleted, an
                                                imported one retired)
- GET    /corrections/transfers/candidates     sales and purchases that look like one transfer (?client_id=)
- POST   /corrections/transfers/preview        the lots a transfer would move, at their cost and dates
- POST   /corrections/transfers                re-map the pair as a transfer that keeps cost and dates
- POST   /corrections/merge/preview            what merging two clients would move
- POST   /corrections/merge                    fold a duplicate client into the one kept
- POST   /corrections/folios/{folio_id}/move   give a folio to another client
- PATCH  /corrections/folios/{folio_id}        held through the firm or held elsewhere
- POST   /corrections/{correction_id}/undo     undo a change (for a merge: demerge)

The logic is in app/services/corrections.py; every change is journaled there with an audit event.
"""

from __future__ import annotations

import datetime as dt
from decimal import Decimal
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field

from ..deps import Db, Partner
from ..services import corrections as svc
from ..services.corrections import CorrectionError

router = APIRouter(prefix="/corrections", tags=["corrections"])

TxnType = Literal["purchase", "sip", "switch_in", "stp_in", "dividend_reinvest", "bonus", "redemption", "switch_out",
                  "stp_out", "swp", "dividend_payout"]
Big = Decimal("1e13")


class TxnBody(BaseModel):
    date: dt.date
    type: TxnType
    units: Decimal = Field(ge=0, le=Big)
    amount: Decimal = Field(ge=0, le=Big)
    scheme_id: int
    nav: Decimal | None = Field(default=None, ge=0, le=Decimal("1e9"))
    folio_id: int | None = None
    folio_no: str | None = Field(default=None, max_length=30)
    held_via: Literal["agent", "external"] = "agent"
    stamp_duty: Decimal | None = Field(default=None, ge=0, le=Decimal("1e9"))
    locked: bool = True


class TxnChange(BaseModel):
    date: dt.date | None = None
    type: TxnType | None = None
    units: Decimal | None = Field(default=None, ge=0, le=Big)
    amount: Decimal | None = Field(default=None, ge=0, le=Big)
    nav: Decimal | None = Field(default=None, ge=0, le=Decimal("1e9"))
    scheme_id: int | None = None
    stamp_duty: Decimal | None = Field(default=None, ge=0, le=Decimal("1e9"))
    locked: bool | None = None


class Pair(BaseModel):
    out_id: int
    in_id: int


class MergeBody(BaseModel):
    keep_id: int
    merge_id: int
    fill_blanks: bool = True


class MoveBody(BaseModel):
    client_id: int


class HeldBody(BaseModel):
    held_via: Literal["agent", "external"]
    platform: str | None = Field(default=None, max_length=80)


def _fail(db, e: CorrectionError):
    db.rollback()
    raise HTTPException(e.status, e.message) from None


def _done(db, entry) -> dict:
    db.commit()
    return svc.entry_json(db, entry)


@router.get("")
def journal(db: Db, user: Partner, client_id: int | None = None, limit: Annotated[int, Query(ge=1, le=500)] = 100):
    if client_id is not None:
        try:
            svc.firm_client(db, user.firm_id, client_id)
        except CorrectionError as e:
            _fail(db, e)
    return svc.history(db, user.firm_id, client_id, limit)


@router.get("/clients/{client_id}")
def ledger(client_id: int, db: Db, user: Partner):
    try:
        return svc.ledger(db, user.firm_id, client_id)
    except CorrectionError as e:
        _fail(db, e)


@router.post("/clients/{client_id}/transactions", status_code=201)
def add_transaction(client_id: int, body: TxnBody, request: Request, db: Db, user: Partner):
    try:
        entry = svc.add_transaction(db, request, user, client_id, svc.TxnInput(**body.model_dump()))
    except CorrectionError as e:
        _fail(db, e)
    return _done(db, entry)


@router.patch("/transactions/{txn_id}")
def edit_transaction(txn_id: int, body: TxnChange, request: Request, db: Db, user: Partner):
    changes = {k: v for k, v in body.model_dump(exclude_unset=True).items() if v is not None or k == "stamp_duty"}
    if not changes:
        raise HTTPException(400, "Nothing to change")
    try:
        entry = svc.edit_transaction(db, request, user, txn_id, changes)
    except CorrectionError as e:
        _fail(db, e)
    return _done(db, entry)


@router.delete("/transactions/{txn_id}")
def remove_transaction(txn_id: int, request: Request, db: Db, user: Partner):
    try:
        entry = svc.remove_transaction(db, request, user, txn_id)
    except CorrectionError as e:
        _fail(db, e)
    return _done(db, entry)


@router.get("/transfers/candidates")
def transfer_candidates(db: Db, user: Partner, client_id: int):
    try:
        return svc.transfer_candidates(db, user.firm_id, client_id)
    except CorrectionError as e:
        _fail(db, e)


@router.post("/transfers/preview")
def transfer_preview(body: Pair, db: Db, user: Partner):
    try:
        return svc.plan_json(db, svc.plan_transfer(db, user.firm_id, body.out_id, body.in_id))
    except CorrectionError as e:
        _fail(db, e)


@router.post("/transfers", status_code=201)
def transfer(body: Pair, request: Request, db: Db, user: Partner):
    try:
        entry = svc.transfer(db, request, user, body.out_id, body.in_id)
    except CorrectionError as e:
        _fail(db, e)
    return _done(db, entry)


@router.post("/merge/preview")
def merge_preview(body: MergeBody, db: Db, user: Partner):
    try:
        return svc.merge_preview(db, user.firm_id, body.keep_id, body.merge_id)
    except CorrectionError as e:
        _fail(db, e)


@router.post("/merge", status_code=201)
def merge(body: MergeBody, request: Request, db: Db, user: Partner):
    try:
        entry = svc.merge_clients(db, request, user, body.keep_id, body.merge_id, body.fill_blanks)
    except CorrectionError as e:
        _fail(db, e)
    return _done(db, entry)


@router.post("/folios/{folio_id}/move")
def move_folio(folio_id: int, body: MoveBody, request: Request, db: Db, user: Partner):
    try:
        entry = svc.move_folio(db, request, user, folio_id, body.client_id)
    except CorrectionError as e:
        _fail(db, e)
    return _done(db, entry)


@router.patch("/folios/{folio_id}")
def set_held_via(folio_id: int, body: HeldBody, request: Request, db: Db, user: Partner):
    try:
        entry = svc.set_held_via(db, request, user, folio_id, body.held_via, body.platform)
    except CorrectionError as e:
        _fail(db, e)
    return _done(db, entry)


@router.post("/{correction_id}/undo")
def undo(correction_id: int, request: Request, db: Db, user: Partner):
    try:
        result = svc.undo(db, request, user, correction_id)
    except CorrectionError as e:
        _fail(db, e)
    db.commit()
    return result
