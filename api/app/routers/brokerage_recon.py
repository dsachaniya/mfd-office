"""Brokerage reconciliation and rate cards. Office only.

- GET    /brokerage-recon/variance          expected against received for a period: totals, months and rows
                                            (AMCs; `amc_id` → its schemes; `scheme_id` → its folios; `level=folio` all)
- GET    /brokerage-recon/lost              trail lost to TOCOB, redemptions and ARN changes
- GET    /brokerage-recon/lines             clawbacks, unpaid and forfeited lines
- GET    /brokerage-recon/export.csv        `what` = variance | lost | lines, as CSV
- GET    /brokerage-recon/rates             the firm's rate cards
- GET    /brokerage-recon/rates/options     AMCs, categories and ARNs a card can name
- POST   /brokerage-recon/rates             add a card;  PATCH / DELETE /rates/{id}
- POST   /brokerage-recon/rates/import      a rate card CSV (`apply=false` checks it, `apply=true` saves the good rows)
- GET    /brokerage-recon/rates/template.csv  an example file;  GET /rates/export.csv  the cards in the same layout

`start` and `end` are months (any day in them). Everything is limited to the caller's firm; another
firm's ARN, card, AMC filter or scheme filter finds nothing.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Annotated, Literal

from fastapi import APIRouter, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy import select

from .. import audit
from ..deps import Db, Partner
from ..model_parts.rate_cards import RateCard
from ..models import Amc, Arn, Scheme, Transaction, User
from ..services import brokerage_recon as svc

router = APIRouter(prefix="/brokerage-recon", tags=["brokerage"])

MAX_UPLOAD = 2 * 1024 * 1024


def firm_arn(db, user: User, arn_id: int | None) -> int | None:
    if arn_id is None:
        return None
    if db.scalar(select(Arn.id).where(Arn.id == arn_id, Arn.firm_id == user.firm_id)) is None:
        raise HTTPException(404, "ARN not found")
    return arn_id


def period_of(db, user: User, arn_id: int | None, start: date | None, end: date | None) -> svc.Period:
    try:
        return svc.make_period(db, user.firm_id, arn_id, start, end)
    except svc.ReconError as e:
        raise HTTPException(400, str(e)) from None


# ---------------------------------------------------------------- reconciliation

def _variance(db, user: User, arn_id, start, end, amc_id, scheme_id, level) -> dict:
    arn_id = firm_arn(db, user, arn_id)
    period = period_of(db, user, arn_id, start, end)
    recon = svc.reconcile(db, user.firm_id, arn_id, period)
    rows = recon.rows
    if amc_id is not None:
        rows = [r for r in rows if (r["amc_id"] or 0) == amc_id]
    if scheme_id is not None:
        rows = [r for r in rows if r["scheme_id"] == scheme_id]
    if level is None:
        level = "folio" if scheme_id is not None else "scheme" if amc_id is not None else "amc"
    days = period.days
    if level == "folio":
        out_rows = sorted(rows, key=lambda r: (r["variance"] if r["variance"] is not None else 0.0, -(r["received"] or 0)))
    else:
        out_rows = svc.aggregate(rows, level, days)
    sources: dict[str, int] = {}
    for s in recon.sources.values():
        sources[s] = sources.get(s, 0) + 1
    return {
        "period": period.as_dict(), "level": level, "amc_id": amc_id, "scheme_id": scheme_id,
        "totals": svc.totals(rows, days), "monthly": recon.monthly if amc_id is None and scheme_id is None else None,
        "rows": out_rows, "rate_cards": recon.cards, "sources": sources,
    }


@router.get("/variance")
def variance(
    db: Db, user: Partner, arn_id: int | None = None, start: date | None = None, end: date | None = None,
    amc_id: int | None = None, scheme_id: int | None = None,
    level: Annotated[Literal["amc", "scheme", "folio"] | None, Query()] = None,
):
    """What the rate cards say the firm should have been paid, against what it was paid.
    `amc_id=0` is lines whose fund house is not known."""
    return _variance(db, user, arn_id, start, end, amc_id, scheme_id, level)


@router.get("/lost")
def lost(db: Db, user: Partner, arn_id: int | None = None, start: date | None = None, end: date | None = None):
    arn_id = firm_arn(db, user, arn_id)
    return svc.lost_brokerage(db, user.firm_id, arn_id, period_of(db, user, arn_id, start, end))


@router.get("/lines")
def lines(db: Db, user: Partner, arn_id: int | None = None, start: date | None = None, end: date | None = None,
          kind: Annotated[Literal["all", "clawback", "unpaid", "forfeited"], Query()] = "all"):
    arn_id = firm_arn(db, user, arn_id)
    return svc.lines_to_check(db, user.firm_id, arn_id, period_of(db, user, arn_id, start, end), kind)


def csv_response(text: str, name: str) -> Response:
    return Response("﻿" + text, media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{name}.csv"'})


@router.get("/export.csv")
def export(db: Db, user: Partner, what: Annotated[Literal["variance", "lost", "lines"], Query()] = "variance",
           arn_id: int | None = None, start: date | None = None, end: date | None = None):
    arn_id = firm_arn(db, user, arn_id)
    period = period_of(db, user, arn_id, start, end)
    stamp = f"{period.start:%Y-%m}-to-{period.end:%Y-%m}"
    if what == "lost":
        data = svc.lost_brokerage(db, user.firm_id, arn_id, period)
        return csv_response(svc.to_csv(data["rows"], svc.LOST_COLUMNS), f"brokerage-lost-{stamp}")
    if what == "lines":
        data = svc.lines_to_check(db, user.firm_id, arn_id, period)
        return csv_response(svc.to_csv(data["rows"], svc.LINE_COLUMNS), f"brokerage-lines-{stamp}")
    recon = svc.reconcile(db, user.firm_id, arn_id, period)
    rows = sorted(recon.rows, key=lambda r: (r["amc"] or "", r["scheme"] or "", r["folio"] or ""))
    return csv_response(svc.to_csv(rows, svc.VARIANCE_COLUMNS), f"brokerage-reconciliation-{stamp}")


# ---------------------------------------------------------------- rate cards

class RateIn(BaseModel):
    kind: Literal["trail", "upfront"] = "trail"
    rate: Decimal = Field(ge=0, le=10)
    amc_id: int | None = None
    scheme_id: int | None = None
    category: str | None = Field(None, max_length=80)
    arn_id: int | None = None
    effective_from: date
    effective_to: date | None = None
    note: str | None = Field(None, max_length=200)


class RatePatch(BaseModel):
    kind: Literal["trail", "upfront"] | None = None
    rate: Decimal | None = Field(None, ge=0, le=10)
    amc_id: int | None = None
    scheme_id: int | None = None
    category: str | None = Field(None, max_length=80)
    arn_id: int | None = None
    effective_from: date | None = None
    effective_to: date | None = None
    note: str | None = Field(None, max_length=200)


def names_for(db, firm_id: int, cards: list[RateCard]) -> tuple[dict, dict, dict]:
    amcs = dict(db.execute(select(Amc.id, Amc.name).where(Amc.id.in_({c.amc_id for c in cards if c.amc_id}))).all())
    schemes = dict(db.execute(select(Scheme.id, Scheme.name).where(Scheme.id.in_({c.scheme_id for c in cards if c.scheme_id}))).all())
    arns = dict(db.execute(select(Arn.id, Arn.code).where(Arn.firm_id == firm_id)).all())
    return amcs, schemes, arns


def one_row(db, firm_id: int, card: RateCard) -> dict:
    return svc.card_row(card, *names_for(db, firm_id, [card]))


def mine(db, user: User, card_id: int) -> RateCard:
    card = db.get(RateCard, card_id)
    if card is None or card.firm_id != user.firm_id:
        raise HTTPException(404, "Rate not found")
    return card


def checked(db, user: User, **fields) -> dict:
    """A card's fields (ids, as the API takes them) checked and ready to store."""
    names = {"amc_id": "amc", "scheme_id": "scheme", "arn_id": "arn"}
    args = {names.get(k, k): v for k, v in fields.items()}
    try:
        v = svc.card_values(svc.Lookups(db, user.firm_id), **args)
    except svc.ReconError as e:
        raise HTTPException(400, str(e)) from None
    if v["amc_id"] is None and v["scheme_id"] is None and v["category"] is None:
        raise HTTPException(400, "Choose an AMC, a scheme or a category the rate is for")
    return v


AUDIT_FIELDS = ("kind", "rate", "amc_id", "scheme_id", "category", "arn_id", "effective_from", "effective_to", "note")


@router.get("/rates")
def rates(db: Db, user: Partner, kind: Literal["trail", "upfront"] | None = None, amc_id: int | None = None,
          on: date | None = None):
    """The firm's rate cards, newest first. `on` keeps the cards in force on that day."""
    q = select(RateCard).where(RateCard.firm_id == user.firm_id)
    if kind:
        q = q.where(RateCard.kind == kind)
    if amc_id is not None:
        q = q.where(RateCard.amc_id == amc_id)
    if on is not None:
        q = q.where(RateCard.effective_from <= on, (RateCard.effective_to.is_(None)) | (RateCard.effective_to >= on))
    cards = list(db.scalars(q.order_by(RateCard.effective_from.desc(), RateCard.id.desc())))
    names = names_for(db, user.firm_id, cards)
    return {"rates": [svc.card_row(c, *names) for c in cards], "count": len(cards)}


@router.get("/rates/options")
def rate_options(db: Db, user: Partner):
    """AMCs (those the firm holds first), scheme categories and sub-categories, and the firm's ARNs."""
    held = set(db.scalars(select(Scheme.amc_id).join(Transaction, Transaction.scheme_id == Scheme.id)
                          .where(Transaction.firm_id == user.firm_id).distinct()))
    amcs = [{"id": i, "name": n, "held": i in held} for i, n in db.execute(select(Amc.id, Amc.name).order_by(Amc.name))]
    amcs.sort(key=lambda a: (not a["held"], a["name"]))
    cats = sorted({c for c in db.scalars(select(Scheme.category).distinct()) if c})
    subs = sorted({c for c in db.scalars(select(Scheme.sub_category).where(Scheme.plan == "Regular").distinct()) if c})
    arns = [{"id": i, "code": c} for i, c in db.execute(select(Arn.id, Arn.code).where(Arn.firm_id == user.firm_id).order_by(Arn.code))]
    return {"amcs": amcs, "categories": cats, "sub_categories": subs, "arns": arns}


@router.post("/rates", status_code=201)
def add_rate(body: RateIn, request: Request, db: Db, user: Partner):
    v = checked(db, user, **body.model_dump())
    if svc.same_card(db, user.firm_id, v) is not None:
        raise HTTPException(409, "A rate for the same schemes from the same date is already saved; edit it instead")
    card = RateCard(firm_id=user.firm_id, source="manual", created_by=user.id, **v)
    db.add(card)
    db.flush()
    audit.record(db, request, "rate_card.create", "rate_card", card.id, None, audit.snapshot(card, *AUDIT_FIELDS))
    db.commit()
    return one_row(db, user.firm_id, card)


@router.patch("/rates/{card_id}")
def edit_rate(card_id: int, body: RatePatch, request: Request, db: Db, user: Partner):
    card = mine(db, user, card_id)
    before = audit.snapshot(card, *AUDIT_FIELDS)
    given = body.model_dump(exclude_unset=True)
    merged = {k: getattr(card, k) for k in AUDIT_FIELDS} | given
    if "scheme_id" in given and given["scheme_id"] is not None and "amc_id" not in given:
        merged["amc_id"] = None  # taken from the scheme
    v = checked(db, user, **merged)
    if svc.same_card(db, user.firm_id, v, exclude=card.id) is not None:
        raise HTTPException(409, "A rate for the same schemes from the same date is already saved")
    for k, value in v.items():
        setattr(card, k, value)
    db.flush()
    audit.record(db, request, "rate_card.update", "rate_card", card.id, before, audit.snapshot(card, *AUDIT_FIELDS))
    db.commit()
    db.refresh(card)
    return one_row(db, user.firm_id, card)


@router.delete("/rates/{card_id}", status_code=204)
def delete_rate(card_id: int, request: Request, db: Db, user: Partner):
    card = mine(db, user, card_id)
    audit.record(db, request, "rate_card.delete", "rate_card", card.id, audit.snapshot(card, *AUDIT_FIELDS), None)
    db.delete(card)
    db.commit()
    return Response(status_code=204)


@router.post("/rates/import")
async def import_rates(request: Request, db: Db, user: Partner, file: Annotated[UploadFile, File()], apply: bool = False):
    """Check (and with `apply=true` save) a rate card CSV: one rate a row, or trail and upfront columns."""
    content = await file.read(MAX_UPLOAD + 1)
    if len(content) > MAX_UPLOAD:
        raise HTTPException(413, "The file is larger than 2 MB")
    try:
        result = svc.import_cards(db, user.firm_id, user.id, content, apply)
    except svc.ReconError as e:
        raise HTTPException(400, str(e)) from None
    if apply:
        audit.record(db, request, "rate_card.import", "rate_card", None, None,
                     {"file": file.filename, "add": result["add"], "update": result["update"], "errors": result["errors"]})
        db.commit()
    return result


@router.get("/rates/template.csv")
def rate_template(user: Partner):
    return csv_response(svc.TEMPLATE_CSV, "rate-card-template")


@router.get("/rates/export.csv")
def rate_export(db: Db, user: Partner):
    cards = list(db.scalars(select(RateCard).where(RateCard.firm_id == user.firm_id)
                            .order_by(RateCard.kind, RateCard.effective_from, RateCard.id)))
    amcs, schemes, arns = names_for(db, user.firm_id, cards)
    codes = dict(db.execute(select(Scheme.id, Scheme.amfi_code).where(Scheme.id.in_({c.scheme_id for c in cards if c.scheme_id}))).all())
    rows = [{
        "amc": amcs.get(c.amc_id) if c.amc_id and not c.scheme_id else "", "scheme": codes.get(c.scheme_id, "") if c.scheme_id else "",
        "category": c.category or "", "kind": c.kind, "rate": f"{c.rate.normalize():f}", "effective_from": c.effective_from,
        "effective_to": c.effective_to, "arn": arns.get(c.arn_id) if c.arn_id else "", "note": c.note or "",
    } for c in cards]
    return csv_response(svc.to_csv(rows, [(k, k) for k in svc.CARD_COLUMNS]), "rate-cards")
