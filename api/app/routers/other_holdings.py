"""Insurance policies, deposits, small savings and other holdings (package P38).

- GET    /other-holdings                 the holdings in scope (an investor: their own or their family's;
                                          the office: the firm's, or one client's / family's / ARN's) with
                                          their worked-out values, totals and what falls due (?days=90)
- GET    /other-holdings/kinds           the kinds, sub-types and choices the form offers
- POST   /other-holdings/preview         work out a value and maturity for a form without saving it
- POST   /other-holdings                 add one (an investor for themselves or, as family head, a member)
- GET    /other-holdings/{id}
- PATCH  /other-holdings/{id}            change fields (not the client or the kind)
- DELETE /other-holdings/{id}            remove it and its line in net worth
- POST   /other-holdings/{id}/paid       "Mark paid": record a premium as paid ({"due_on"} optional; default
                                          the first one to pay) and move the next due date on by one step
- POST   /other-holdings/snapshot        office: write every holding's value into net worth now
                                          (the daily other_holdings.snapshot job does the same)

Every save writes the holding's value into its `other_assets` row at once, so /wealth and net worth
show it straight away; the daily job keeps deposits' accrued interest current. Every write takes the
firm's holdings lock (services/other_holdings.lock_firm) before loading the row, as the snapshot does.
"""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from typing import Literal

from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select

from .. import audit
from ..deps import ClientScope, CurrentUser, Db, Partner, get_client
from ..model_parts.other_holdings import OtherHolding
from ..models import Client
from ..services import other_holdings as oh
from ..services.rows import client_names, f

router = APIRouter(prefix="/other-holdings", tags=["other holdings"])

AUDIT_FIELDS = ("client_id", "kind", "subtype", "name", "provider", "status", "premium", "premium_frequency",
                "next_due_on", "last_paid_on", "sum_assured", "principal", "instalment", "rate", "compounding", "payout",
                "start_on", "maturity_on", "current_value", "quantity", "price", "value_as_on")

Kind = Literal["insurance", "fd", "rd", "bond", "small_savings", "ppf", "epf", "nps", "gold", "real_estate", "shares", "other"]
Money = Decimal


class MoneyBack(BaseModel):
    on: date
    amount: Decimal = Field(gt=0, le=Decimal("1e13"))


class HoldingFields(BaseModel):
    subtype: str | None = Field(default=None, max_length=30)
    name: str | None = Field(default=None, min_length=1, max_length=160)
    provider: str | None = Field(default=None, max_length=120)
    reference: str | None = Field(default=None, max_length=60)
    status: Literal["active", "closed"] | None = None
    premium: Money | None = Field(default=None, ge=0, le=Decimal("1e13"))
    premium_frequency: Literal["monthly", "quarterly", "half_yearly", "yearly", "single"] | None = None
    next_due_on: date | None = None
    premium_until: date | None = None
    sum_assured: Money | None = Field(default=None, ge=0, le=Decimal("1e14"))
    maturity_amount: Money | None = Field(default=None, ge=0, le=Decimal("1e14"))
    money_back: list[MoneyBack] | None = Field(default=None, max_length=40)
    principal: Money | None = Field(default=None, ge=0, le=Decimal("1e14"))
    instalment: Money | None = Field(default=None, ge=0, le=Decimal("1e12"))
    rate: Decimal | None = Field(default=None, ge=0, le=30)
    compounding: Literal["monthly", "quarterly", "half_yearly", "yearly", "simple"] | None = None
    payout: Literal["cumulative", "payout"] | None = None
    start_on: date | None = None
    maturity_on: date | None = None
    current_value: Money | None = Field(default=None, ge=0, le=Decimal("1e14"))
    quantity: Decimal | None = Field(default=None, ge=0, le=Decimal("1e12"))
    price: Decimal | None = Field(default=None, ge=0, le=Decimal("1e10"))
    value_as_on: date | None = None
    notes: str | None = Field(default=None, max_length=2000)

    @field_validator("subtype", "name", "provider", "reference", "notes", mode="before")
    @classmethod
    def strip(cls, v):
        if isinstance(v, str):
            v = v.strip()
            return v or None
        return v


class HoldingIn(HoldingFields):
    client_id: int | None = None  # an investor may leave it out for themselves
    kind: Kind
    name: str = Field(min_length=1, max_length=160)


class Preview(HoldingFields):
    kind: Kind


def _apply(h: OtherHolding, values: dict) -> None:
    for k, v in values.items():
        if k == "money_back" and v is not None:
            v = [{"on": (i["on"] if isinstance(i["on"], str) else i["on"].isoformat()), "amount": float(i["amount"])} for i in v]
        setattr(h, k, v)


def _check(h: OtherHolding) -> None:
    found = oh.problems(h)
    if found:
        raise HTTPException(422, ". ".join(found))


class Paid(BaseModel):
    due_on: date | None = None  # the premium paid for (earlier ones count as paid too); default the first to pay


def _visible(db, user, holding_id: int, write: bool = False) -> OtherHolding:
    if write and user.firm_id is not None:
        oh.lock_firm(db, user.firm_id)  # wait for a running snapshot; the row is read after it
    h = db.get(OtherHolding, holding_id)
    if h is None or h.firm_id != user.firm_id:
        raise HTTPException(404, "Not found")
    get_client(db, user, h.client_id)  # 404 unless the caller may see this investor
    return h


def row(h: OtherHolding, today: date, names: dict[int, dict] | None = None, days: int = 90) -> dict:
    w = oh.work_out(h, today)
    due = oh.next_premium(h, today)
    upcoming = oh.upcoming_premium(h, today) if due is not None and due < today else None
    value = oh.value_of(h, today)
    gain = (w.value - w.invested) if w.value is not None and w.invested is not None and w.derived else None
    return {
        "id": h.id, "client_id": h.client_id, "client": (names or {}).get(h.client_id, {}).get("name"),
        "kind": h.kind, "kind_label": oh.KINDS.get(h.kind, h.kind), "subtype": h.subtype,
        "subtype_label": oh.SUBTYPES.get(h.kind, {}).get(h.subtype or "", h.subtype),
        "category": oh.category_of(h), "name": h.name, "provider": h.provider, "reference": h.reference,
        "status": h.status,
        "premium": f(h.premium), "premium_frequency": h.premium_frequency, "next_due_on": h.next_due_on,
        "premium_until": h.premium_until, "sum_assured": f(h.sum_assured), "maturity_amount": f(h.maturity_amount),
        "money_back": h.money_back or [],
        "principal": f(h.principal), "instalment": f(h.instalment), "rate": float(h.rate) if h.rate is not None else None,
        "compounding": h.compounding, "payout": h.payout, "start_on": h.start_on, "maturity_on": h.maturity_on,
        "current_value": f(h.current_value), "quantity": float(h.quantity) if h.quantity is not None else None,
        "price": float(h.price) if h.price is not None else None, "value_as_on": h.value_as_on, "notes": h.notes,
        # worked out
        "value": f(value), "value_on": w.as_on, "derived": w.derived, "invested": f(w.invested), "gain": f(gain),
        "maturity_value": f(w.maturity_value),
        "days_to_maturity": (h.maturity_on - today).days if h.maturity_on and h.maturity_on >= today else None,
        "next_premium_on": due, "premium_overdue": bool(due and due < today), "upcoming_premium_on": upcoming,
        "last_paid_on": h.last_paid_on,
        "annual_premium": f(oh.annual_premium(h)) or None,
        "events": [_event(e, due) for e in oh.events(h, today, today + timedelta(days=days))],
        "in_net_worth": h.other_asset_id is not None, "snapshot_on": h.snapshot_on,
    }


def _event(e: oh.Event, first_due: date | None = None) -> dict:
    # payable: a premium "Mark paid" can record (paying a later one counts the earlier ones as paid)
    payable = e.what == "premium" and first_due is not None and e.on >= first_due
    return {"what": e.what, "on": e.on, "amount": f(e.amount), "overdue": e.overdue, "payable": payable}


@router.get("/kinds")
def kinds(user: CurrentUser):
    return {
        "kinds": [{"value": k, "label": v} for k, v in oh.KINDS.items()],
        "subtypes": {k: [{"value": s, "label": label} for s, label in v.items()] for k, v in oh.SUBTYPES.items()},
        "premium_frequencies": list(oh.PREMIUM_FREQUENCIES), "compounding": list(oh.COMPOUNDING), "payouts": list(oh.PAYOUTS),
        "small_savings_defaults": {k: {"compounding": c, "payout": p} for k, (c, p) in oh.SMALL_SAVINGS_DEFAULTS.items()},
        "premium_grace_days": oh.holdings_settings().premium_grace_days,
    }


@router.get("")
def list_holdings(db: Db, scope: ClientScope, user: CurrentUser, days: int = Query(90, ge=1, le=730),
                  kind: str | None = Query(None, max_length=20), include_closed: bool = False):
    """The holdings in scope, with totals and what falls due in the next `days` days."""
    today = oh.today_ist()
    q = (select(OtherHolding).join(Client, Client.id == OtherHolding.client_id)
         .where(OtherHolding.firm_id == scope.firm_id, Client.firm_id == scope.firm_id))
    if scope.client_ids is not None:
        q = q.where(OtherHolding.client_id.in_(scope.client_ids or [-1]))
    if scope.arn_id is not None:
        q = q.where(Client.arn_id == scope.arn_id)
    if kind:
        q = q.where(OtherHolding.kind == kind)
    if not include_closed:
        q = q.where(OtherHolding.status == "active")
    holdings = list(db.scalars(q.order_by(OtherHolding.kind, OtherHolding.name, OtherHolding.id)))
    names = client_names(db, scope.firm_id)
    rows = [row(h, today, names, days) for h in holdings]
    upcoming = sorted(
        ({**ev, "holding_id": r["id"], "name": r["name"], "kind": r["kind"], "kind_label": r["kind_label"],
          "client_id": r["client_id"], "client": r["client"], "provider": r["provider"]} for r in rows for ev in r["events"]),
        key=lambda e: (e["on"], e["holding_id"]),
    )
    by_kind: dict[str, dict] = {}
    for r in rows:
        b = by_kind.setdefault(r["kind"], {"kind": r["kind"], "label": r["kind_label"], "count": 0, "value": 0.0})
        b["count"] += 1
        b["value"] = round(b["value"] + (r["value"] or 0), 2)
    active = [r for r in rows if r["status"] == "active"]

    def cover(sub: str) -> float:
        return round(sum(r["sum_assured"] or 0 for r in active if r["kind"] == "insurance" and r["subtype"] == sub), 2)

    return {
        "today": today, "days": days,
        "items": rows,
        "upcoming": upcoming,
        "totals": {
            "count": len(active),
            "value": round(sum(r["value"] or 0 for r in active), 2),
            "policies": sum(1 for r in active if r["kind"] == "insurance"),
            "annual_premium": round(sum(r["annual_premium"] or 0 for r in active), 2),
            "life_cover": cover("life"), "health_cover": cover("health"),
            "premiums_due": sum(1 for e in upcoming if e["what"] == "premium"),
            "premiums_overdue": sum(1 for e in upcoming if e["what"] == "premium" and e["overdue"]),
            "maturing": sum(1 for e in upcoming if e["what"] in ("maturity", "money_back")),
            "maturing_value": round(sum(e["amount"] or 0 for e in upcoming if e["what"] in ("maturity", "money_back")), 2),
        },
        "by_kind": sorted(by_kind.values(), key=lambda b: -b["value"]),
    }


@router.post("/preview")
def preview(body: Preview, user: CurrentUser):
    """The value today and at maturity of what the form holds, without saving anything."""
    today = oh.today_ist()
    h = OtherHolding(kind=body.kind, status="active", name="Preview")
    _apply(h, body.model_dump(exclude_unset=True, exclude={"kind"}))
    w = oh.work_out(h, today)
    return {"problems": oh.problems(h), "value": f(w.value), "value_on": w.as_on, "invested": f(w.invested),
            "maturity_value": f(w.maturity_value), "derived": w.derived, "next_premium_on": oh.next_premium(h, today),
            "annual_premium": f(oh.annual_premium(h)) or None}


@router.post("", status_code=201)
def add(body: HoldingIn, request: Request, db: Db, user: CurrentUser):
    client_id = body.client_id
    if client_id is None:
        if user.role != "client" or user.client_id is None:
            raise HTTPException(400, "Choose the client this holding belongs to")
        client_id = user.client_id
    client = get_client(db, user, client_id)
    oh.lock_firm(db, client.firm_id)
    have = db.query(OtherHolding).filter(OtherHolding.client_id == client.id).count()
    if have >= oh.holdings_settings().max_rows_per_client:
        raise HTTPException(409, "This investor already has the most holdings that can be kept here")
    h = OtherHolding(firm_id=client.firm_id, client_id=client.id, kind=body.kind, status="active", created_by=user.id)
    _apply(h, body.model_dump(exclude_unset=True, exclude={"client_id", "kind"}))
    h.status = h.status or "active"
    _check(h)
    db.add(h)
    db.flush()
    today = oh.today_ist()
    oh.sync_one(db, h, today)
    audit.record(db, request, "other_holding.create", "other_holding", h.id, None, audit.snapshot(h, *AUDIT_FIELDS))
    db.commit()
    return row(h, today, client_names(db, client.firm_id))


@router.get("/{holding_id}")
def one(holding_id: int, db: Db, user: CurrentUser):
    h = _visible(db, user, holding_id)
    return row(h, oh.today_ist(), client_names(db, h.firm_id))


@router.patch("/{holding_id}")
def change(holding_id: int, body: HoldingFields, request: Request, db: Db, user: CurrentUser):
    h = _visible(db, user, holding_id, write=True)
    values = body.model_dump(exclude_unset=True)
    if "name" in values and not values["name"]:
        raise HTTPException(422, "The holding needs a name")
    if "status" in values and values["status"] is None:
        values.pop("status")
    before = audit.snapshot(h, *AUDIT_FIELDS)
    if "next_due_on" in values and values["next_due_on"] != h.next_due_on:
        h.last_paid_on = None  # a date typed in starts the schedule afresh: it is a premium still to pay
    _apply(h, values)
    _check(h)
    today = oh.today_ist()
    oh.sync_one(db, h, today)
    audit.record(db, request, "other_holding.update", "other_holding", h.id, before, audit.snapshot(h, *AUDIT_FIELDS))
    db.commit()
    return row(h, today, client_names(db, h.firm_id))


@router.delete("/{holding_id}", status_code=204)
def remove(holding_id: int, request: Request, db: Db, user: CurrentUser):
    h = _visible(db, user, holding_id, write=True)
    before = audit.snapshot(h, *AUDIT_FIELDS)
    oh.remove_snapshot(db, h)
    db.delete(h)
    audit.record(db, request, "other_holding.delete", "other_holding", holding_id, before, None)
    db.commit()
    return Response(status_code=204)


@router.post("/{holding_id}/paid")
def paid(holding_id: int, request: Request, db: Db, user: CurrentUser, body: Paid | None = None):
    """Record a premium as paid: it stops showing as due or overdue and the next date comes up."""
    h = _visible(db, user, holding_id, write=True)
    before = audit.snapshot(h, "next_due_on", "last_paid_on")
    today = oh.today_ist()
    try:
        oh.record_payment(h, today, body.due_on if body else None)
    except ValueError as e:
        raise HTTPException(409, str(e)) from e
    db.flush()
    audit.record(db, request, "other_holding.premium_paid", "other_holding", h.id, before,
                 audit.snapshot(h, "next_due_on", "last_paid_on"))
    db.commit()
    return row(h, today, client_names(db, h.firm_id))


@router.post("/snapshot")
def snapshot(db: Db, user: Partner):
    """Write every holding's value into net worth now, as the morning job does."""
    summary = oh.sync_firm(db, user.firm_id)
    db.commit()
    return summary
