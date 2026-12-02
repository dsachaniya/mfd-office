"""Sub-broker payouts, RM incentives and commission invoices to AMCs. Office only, and only for a login
that sees the whole firm (a partner, or staff whose scope is all): payouts are firm money.

    GET    /payouts/options                    sub-brokers, RMs, AMCs, categories, line types, GST and TDS defaults
    GET    /payouts/categories                 POST, PATCH /{id}, DELETE /{id};  POST /categories/defaults
    GET    /payouts/rules                      the payout rule master;  POST, PATCH /{id}, DELETE /{id}
    GET    /payouts/rm-rules                   RM incentive rules;  POST, PATCH /{id}, DELETE /{id}
    GET    /payouts/runs                       processed months and the months with brokerage lines
    POST   /payouts/runs                       {month, tds_percent?}: process a month (a draft)
    GET    /payouts/runs/{id}                  the run and its payees
    GET    /payouts/runs/{id}/lines            every line's share (`payee_id` narrows it)
    POST   /payouts/runs/{id}/verify | /post | /reverse {reason}
    DELETE /payouts/runs/{id}                  discard a draft or verified run
    PATCH  /payouts/runs/{id}/payees/{pid}     {paid_on, payment_mode, payment_ref} on a posted run
    GET    /payouts/runs/{id}/payments.csv     the payment detail report
    GET    /payouts/invoices?month=            each AMC's commission for the month and its invoice
    GET    /payouts/invoices/profile           PUT: the firm's GST details and invoice series
    GET    /payouts/invoices/amcs              PUT /amcs/{amc_id}: an AMC's GSTIN, state and address
    POST   /payouts/invoices                   {month, amc_ids, issued_on?}: issue tax invoices
    GET    /payouts/invoices/{id}              GET /{id}.pdf;  POST /{id}/cancel {reason}
    GET    /payouts/invoices/register.csv?month=  the month's invoices, for GSTR-1
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy import distinct, select
from sqlalchemy.exc import IntegrityError

from .. import audit
from ..deps import Db, Partner
from ..model_parts.brokerage_files import LINE_TYPES, BrokerageLine
from ..model_parts.hierarchy import ClientAssignment, SubBroker
from ..model_parts.payouts import (
    CommissionInvoice,
    PayoutCategory,
    PayoutPayee,
    PayoutRule,
    PayoutRun,
    RmIncentiveRule,
)
from ..models import Amc, Client, User
from ..services import access
from ..services import payouts as svc
from ..services.billing import gstin as gstin_rules
from ..services.billing import invoice_pdf

router = APIRouter(prefix="/payouts", tags=["payouts"])


def whole_firm(db: Db, user: Partner) -> User:
    if access.visible_client_ids(db, user) is not None:
        raise HTTPException(403, "Payouts cover the whole firm, so only someone who sees every client can use them. "
                                 "Ask a partner if you need it.")
    return user


Office = Annotated[User, Depends(whole_firm)]


def fail(e: svc.PayoutError):
    raise HTTPException(e.status, str(e)) from None


def csv_response(text: str, name: str) -> Response:
    return Response("﻿" + text, media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{name}.csv"'})


# ---------------------------------------------------------------- lookups

def _sub_broker(db, user: User, sid: int | None) -> int | None:
    if sid is None:
        return None
    if db.scalar(select(SubBroker.id).where(SubBroker.id == sid, SubBroker.firm_id == user.firm_id)) is None:
        raise HTTPException(404, "Sub-broker not found")
    return sid


def _category(db, user: User, cid: int | None) -> int | None:
    if cid is None:
        return None
    if db.scalar(select(PayoutCategory.id).where(PayoutCategory.id == cid, PayoutCategory.firm_id == user.firm_id)) is None:
        raise HTTPException(404, "Category not found")
    return cid


def _amc(db, aid: int | None) -> int | None:
    if aid is None:
        return None
    if db.get(Amc, aid) is None:
        raise HTTPException(404, "AMC not found")
    return aid


def _rm(db, user: User, uid: int | None) -> int | None:
    if uid is None:
        return None
    u = db.get(User, uid)
    if u is None or u.firm_id != user.firm_id or u.role not in access.OFFICE_ROLES:
        raise HTTPException(404, "RM not found")
    return uid


def _client(db, user: User, cid: int | None) -> int | None:
    if cid is None:
        return None
    c = db.get(Client, cid)
    if c is None or c.firm_id != user.firm_id:
        raise HTTPException(404, "Client not found")
    return cid


def _check_dates(start: date, end: date | None) -> None:
    if end is not None and end < start:
        raise HTTPException(400, "The rule cannot end before it starts")


@router.get("/options")
def options(db: Db, user: Office):
    fid = user.firm_id
    brokers = db.scalars(select(SubBroker).where(SubBroker.firm_id == fid).order_by(SubBroker.name))
    rm_ids = set(db.scalars(select(distinct(ClientAssignment.rm_user_id)).where(
        ClientAssignment.firm_id == fid, ClientAssignment.rm_user_id.is_not(None))))
    people = db.scalars(select(User).where(User.firm_id == fid, User.role.in_(access.OFFICE_ROLES)).order_by(User.name))
    rms = [{"id": u.id, "name": u.name, "role": u.role} for u in people if u.role == "rm" or u.id in rm_ids]
    used = set(db.scalars(select(distinct(BrokerageLine.amc_id)).where(BrokerageLine.firm_id == fid,
                                                                       BrokerageLine.amc_id.is_not(None))))
    amcs = [{"id": a.id, "name": a.name, "in_brokerage": a.id in used} for a in db.scalars(select(Amc).order_by(Amc.name))]
    return {
        "sub_brokers": [{"id": b.id, "code": b.code, "name": b.name, "is_active": b.is_active} for b in brokers],
        "rms": rms, "amcs": amcs,
        "categories": [_cat_json(c) for c in svc.categories(db, fid)],
        "line_types": [{"value": t, "label": svc.TYPE_LABELS[t]} for t in LINE_TYPES],
        "gst_percent": float(svc.settings.gst_percent), "tds_percent": float(svc.settings.tds_percent),
        "states": [{"value": k, "label": v} for k, v in gstin_rules.STATES.items()],
    }


# ---------------------------------------------------------------- categories

class CategoryIn(BaseModel):
    name: str = Field(min_length=1, max_length=60)
    line_types: list[str]
    is_active: bool = True


def _cat_json(c: PayoutCategory) -> dict:
    return {"id": c.id, "name": c.name, "line_types": c.line_types or [], "is_active": c.is_active}


def _get_cat(db, user: User, cid: int) -> PayoutCategory:
    c = db.get(PayoutCategory, cid)
    if c is None or c.firm_id != user.firm_id:
        raise HTTPException(404, "Category not found")
    return c


@router.get("/categories")
def list_categories(db: Db, user: Office):
    rows = svc.categories(db, user.firm_id)
    return {"rows": [_cat_json(c) for c in rows],
            "suggested": [{"name": n, "line_types": t} for n, t in svc.DEFAULT_CATEGORIES] if not rows else []}


@router.post("/categories/defaults")
def default_categories(db: Db, user: Office):
    rows = svc.add_default_categories(db, user.firm_id)
    db.commit()
    return {"rows": [_cat_json(c) for c in rows]}


@router.post("/categories")
def add_category(body: CategoryIn, db: Db, user: Office):
    try:
        types = svc.clean_types(body.line_types)
        if body.is_active:
            svc.check_category_types(db, user.firm_id, types)
    except svc.PayoutError as e:
        fail(e)
    c = PayoutCategory(firm_id=user.firm_id, name=body.name.strip(), line_types=types, is_active=body.is_active)
    db.add(c)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "There is already a category with this name") from None
    return _cat_json(c)


@router.patch("/categories/{cid}")
def edit_category(cid: int, body: CategoryIn, db: Db, user: Office):
    c = _get_cat(db, user, cid)
    try:
        types = svc.clean_types(body.line_types)
        if body.is_active:
            svc.check_category_types(db, user.firm_id, types, skip_id=c.id)
    except svc.PayoutError as e:
        fail(e)
    c.name, c.line_types, c.is_active = body.name.strip(), types, body.is_active
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "There is already a category with this name") from None
    return _cat_json(c)


@router.delete("/categories/{cid}", status_code=204)
def delete_category(cid: int, db: Db, user: Office):
    c = _get_cat(db, user, cid)
    if db.scalar(select(PayoutRule.id).where(PayoutRule.category_id == c.id).limit(1)):
        raise HTTPException(409, "Rules use this category. Switch it off instead, or delete those rules first.")
    db.delete(c)
    db.commit()


# ---------------------------------------------------------------- payout rules

class RuleIn(BaseModel):
    sub_broker_id: int | None = None
    category_id: int | None = None
    amc_id: int | None = None
    percent: Decimal = Field(ge=0, le=100)
    basis: Literal["gross", "net"] = "gross"
    strip_gst: bool = False
    effective_from: date
    effective_to: date | None = None
    note: str | None = Field(default=None, max_length=200)


def _rule_json(r: PayoutRule, used: bool = False) -> dict:
    return {"id": r.id, "sub_broker_id": r.sub_broker_id, "category_id": r.category_id, "amc_id": r.amc_id,
            "percent": float(r.percent), "basis": r.basis, "strip_gst": r.strip_gst,
            "effective_from": r.effective_from.isoformat(), "effective_to": r.effective_to.isoformat() if r.effective_to else None,
            "note": r.note, "used": used}


def _get_rule(db, user: User, rid: int) -> PayoutRule:
    r = db.get(PayoutRule, rid)
    if r is None or r.firm_id != user.firm_id:
        raise HTTPException(404, "Rule not found")
    return r


def _apply_rule(db, user: User, r: PayoutRule, body: RuleIn) -> None:
    _check_dates(body.effective_from, body.effective_to)
    r.sub_broker_id = _sub_broker(db, user, body.sub_broker_id)
    r.category_id = _category(db, user, body.category_id)
    r.amc_id = _amc(db, body.amc_id)
    r.percent, r.basis, r.strip_gst = body.percent, body.basis, body.strip_gst
    r.effective_from, r.effective_to = body.effective_from, body.effective_to
    r.note = (body.note or "").strip() or None


@router.get("/rules")
def list_rules(db: Db, user: Office):
    rows = db.scalars(select(PayoutRule).where(PayoutRule.firm_id == user.firm_id)
                      .order_by(PayoutRule.effective_from.desc(), PayoutRule.id.desc()))
    return {"rows": [_rule_json(r, svc.rule_used(db, r.id)) for r in rows]}


@router.post("/rules")
def add_rule(body: RuleIn, request: Request, db: Db, user: Office):
    r = PayoutRule(firm_id=user.firm_id, created_by=user.id)
    _apply_rule(db, user, r, body)
    db.add(r)
    db.flush()
    audit.record(db, request, "payout.rule.add", "payout_rule", r.id, None, _rule_json(r))
    db.commit()
    return _rule_json(r)


@router.patch("/rules/{rid}")
def edit_rule(rid: int, body: RuleIn, request: Request, db: Db, user: Office):
    r = _get_rule(db, user, rid)
    before = _rule_json(r)
    if svc.rule_used(db, r.id):
        # a posted payout used it: only its end date may change, so the record still says what was paid
        same = {k: before[k] for k in ("sub_broker_id", "category_id", "amc_id", "percent", "basis", "strip_gst", "effective_from")}
        new = {"sub_broker_id": body.sub_broker_id, "category_id": body.category_id, "amc_id": body.amc_id,
               "percent": float(body.percent), "basis": body.basis, "strip_gst": body.strip_gst,
               "effective_from": body.effective_from.isoformat()}
        if same != new:
            raise HTTPException(409, "A posted payout used this rule, so only its end date can change. "
                                     "End it and add a new rule from the date the terms change.")
        try:
            svc.check_end_date(db, r.id, body.effective_to)
        except svc.PayoutError as e:
            fail(e)
    _apply_rule(db, user, r, body)
    audit.record(db, request, "payout.rule.edit", "payout_rule", r.id, before, _rule_json(r))
    db.commit()
    return _rule_json(r)


@router.delete("/rules/{rid}", status_code=204)
def delete_rule(rid: int, request: Request, db: Db, user: Office):
    r = _get_rule(db, user, rid)
    if svc.rule_used(db, r.id):
        raise HTTPException(409, "A posted payout used this rule. Give it an end date instead of deleting it.")
    audit.record(db, request, "payout.rule.delete", "payout_rule", r.id, _rule_json(r), None)
    db.delete(r)
    db.commit()


# ---------------------------------------------------------------- RM incentive rules

class RmRuleIn(BaseModel):
    rm_user_id: int | None = None
    client_id: int | None = None
    rate_before: Decimal = Field(ge=0, le=100)
    rate_after: Decimal = Field(ge=0, le=100)
    basis: Literal["gross", "net"] = "gross"
    strip_gst: bool = False
    effective_from: date
    effective_to: date | None = None
    note: str | None = Field(default=None, max_length=200)


def _rm_rule_json(r: RmIncentiveRule, used: bool = False, client: str | None = None) -> dict:
    return {"id": r.id, "rm_user_id": r.rm_user_id, "client_id": r.client_id, "client": client,
            "rate_before": float(r.rate_before), "rate_after": float(r.rate_after), "basis": r.basis, "strip_gst": r.strip_gst,
            "effective_from": r.effective_from.isoformat(), "effective_to": r.effective_to.isoformat() if r.effective_to else None,
            "note": r.note, "used": used}


def _get_rm_rule(db, user: User, rid: int) -> RmIncentiveRule:
    r = db.get(RmIncentiveRule, rid)
    if r is None or r.firm_id != user.firm_id:
        raise HTTPException(404, "Rule not found")
    return r


def _apply_rm_rule(db, user: User, r: RmIncentiveRule, body: RmRuleIn) -> None:
    _check_dates(body.effective_from, body.effective_to)
    r.rm_user_id = _rm(db, user, body.rm_user_id)
    r.client_id = _client(db, user, body.client_id)
    r.rate_before, r.rate_after, r.basis, r.strip_gst = body.rate_before, body.rate_after, body.basis, body.strip_gst
    r.effective_from, r.effective_to = body.effective_from, body.effective_to
    r.note = (body.note or "").strip() or None


@router.get("/rm-rules")
def list_rm_rules(db: Db, user: Office):
    rows = list(db.scalars(select(RmIncentiveRule).where(RmIncentiveRule.firm_id == user.firm_id)
                           .order_by(RmIncentiveRule.effective_from.desc(), RmIncentiveRule.id.desc())))
    ids = {r.client_id for r in rows if r.client_id}
    names = dict(db.execute(select(Client.id, Client.name).where(Client.id.in_(ids)))) if ids else {}
    return {"rows": [_rm_rule_json(r, svc.rule_used(db, r.id, rm=True), names.get(r.client_id)) for r in rows]}


@router.post("/rm-rules")
def add_rm_rule(body: RmRuleIn, request: Request, db: Db, user: Office):
    r = RmIncentiveRule(firm_id=user.firm_id, created_by=user.id)
    _apply_rm_rule(db, user, r, body)
    db.add(r)
    db.flush()
    audit.record(db, request, "payout.rm_rule.add", "rm_incentive_rule", r.id, None, _rm_rule_json(r))
    db.commit()
    return _rm_rule_json(r)


@router.patch("/rm-rules/{rid}")
def edit_rm_rule(rid: int, body: RmRuleIn, request: Request, db: Db, user: Office):
    r = _get_rm_rule(db, user, rid)
    before = _rm_rule_json(r)
    if svc.rule_used(db, r.id, rm=True):
        keys = ("rm_user_id", "client_id", "rate_before", "rate_after", "basis", "strip_gst", "effective_from")
        new = {"rm_user_id": body.rm_user_id, "client_id": body.client_id, "rate_before": float(body.rate_before),
               "rate_after": float(body.rate_after), "basis": body.basis, "strip_gst": body.strip_gst,
               "effective_from": body.effective_from.isoformat()}
        if {k: before[k] for k in keys} != new:
            raise HTTPException(409, "A posted payout used this rule, so only its end date can change. "
                                     "End it and add a new rule from the date the terms change.")
        try:
            svc.check_end_date(db, r.id, body.effective_to, rm=True)
        except svc.PayoutError as e:
            fail(e)
    _apply_rm_rule(db, user, r, body)
    audit.record(db, request, "payout.rm_rule.edit", "rm_incentive_rule", r.id, before, _rm_rule_json(r))
    db.commit()
    return _rm_rule_json(r)


@router.delete("/rm-rules/{rid}", status_code=204)
def delete_rm_rule(rid: int, request: Request, db: Db, user: Office):
    r = _get_rm_rule(db, user, rid)
    if svc.rule_used(db, r.id, rm=True):
        raise HTTPException(409, "A posted payout used this rule. Give it an end date instead of deleting it.")
    audit.record(db, request, "payout.rm_rule.delete", "rm_incentive_rule", r.id, _rm_rule_json(r), None)
    db.delete(r)
    db.commit()


# ---------------------------------------------------------------- runs

class ProcessIn(BaseModel):
    month: date
    tds_percent: Decimal | None = Field(default=None, ge=0, le=100)


class ReasonIn(BaseModel):
    reason: str = Field(min_length=3, max_length=300)


class PaymentIn(BaseModel):
    paid_on: date | None = None
    payment_mode: str | None = Field(default=None, max_length=20)
    payment_ref: str | None = Field(default=None, max_length=60)


def _get_run(db, user: User, run_id: int) -> PayoutRun:
    run = db.get(PayoutRun, run_id)
    if run is None or run.firm_id != user.firm_id:
        raise HTTPException(404, "Payout not found")
    return run


def _run_out(db, run: PayoutRun) -> dict:
    out = svc.run_json(run, svc.user_names(db, run.firm_id, [run]))
    out["payees"] = [svc.payee_json(p) for p in svc.payees_of(db, run)]
    return out


@router.get("/runs")
def list_runs(db: Db, user: Office):
    runs = list(db.scalars(select(PayoutRun).where(PayoutRun.firm_id == user.firm_id)
                           .order_by(PayoutRun.month.desc(), PayoutRun.id.desc())))
    names = svc.user_names(db, user.firm_id, runs)
    return {"runs": [svc.run_json(r, names) for r in runs], "months": svc.months_available(db, user.firm_id)}


@router.post("/runs")
def process(body: ProcessIn, request: Request, db: Db, user: Office):
    try:
        run = svc.process_month(db, user.firm_id, body.month, user.id, body.tds_percent)
    except svc.PayoutError as e:
        db.rollback()
        fail(e)
    audit.record(db, request, "payout.process", "payout_run", run.id, None,
                 {"month": run.month.isoformat(), "net_payable": float(run.net_payable)})
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "Someone else is processing this month. Try again in a moment.") from None
    return _run_out(db, run)


@router.get("/runs/{run_id}")
def get_run(run_id: int, db: Db, user: Office):
    return _run_out(db, _get_run(db, user, run_id))


@router.get("/runs/{run_id}/lines")
def run_lines(run_id: int, db: Db, user: Office, payee_id: int | None = None):
    return {"rows": svc.lines_of(db, _get_run(db, user, run_id), payee_id)}


def _step(run_id: int, request: Request, db, user: User, action: str, reason: str | None = None) -> dict:
    run = _get_run(db, user, run_id)
    before = run.status
    try:
        if action == "verify":
            svc.verify(db, run, user.id)
        elif action == "post":
            svc.post(db, run, user.id)
        else:
            svc.reverse(db, run, user.id, reason or "")
    except svc.PayoutError as e:
        fail(e)
    audit.record(db, request, f"payout.{action}", "payout_run", run.id, {"status": before},
                 {"status": run.status, "month": run.month.isoformat()}, note=reason)
    db.commit()
    return _run_out(db, run)


@router.post("/runs/{run_id}/verify")
def verify_run(run_id: int, request: Request, db: Db, user: Office):
    return _step(run_id, request, db, user, "verify")


@router.post("/runs/{run_id}/post")
def post_run(run_id: int, request: Request, db: Db, user: Office):
    return _step(run_id, request, db, user, "post")


@router.post("/runs/{run_id}/reverse")
def reverse_run(run_id: int, body: ReasonIn, request: Request, db: Db, user: Office):
    return _step(run_id, request, db, user, "reverse", body.reason)


@router.delete("/runs/{run_id}", status_code=204)
def discard_run(run_id: int, request: Request, db: Db, user: Office):
    run = _get_run(db, user, run_id)
    try:
        audit.record(db, request, "payout.discard", "payout_run", run.id, {"status": run.status, "month": run.month.isoformat()})
        svc.discard(db, run)
    except svc.PayoutError as e:
        db.rollback()
        fail(e)
    db.commit()


@router.patch("/runs/{run_id}/payees/{payee_id}")
def record_payment(run_id: int, payee_id: int, body: PaymentIn, request: Request, db: Db, user: Office):
    run = _get_run(db, user, run_id)
    payee = db.get(PayoutPayee, payee_id)
    if payee is None or payee.run_id != run.id:
        raise HTTPException(404, "Payee not found")
    before = svc.payee_json(payee)
    try:
        svc.record_payment(db, run, payee, body.paid_on, body.payment_mode, body.payment_ref)
    except svc.PayoutError as e:
        fail(e)
    audit.record(db, request, "payout.payment", "payout_payee", payee.id, before, svc.payee_json(payee))
    db.commit()
    return svc.payee_json(payee)


@router.get("/runs/{run_id}/payments.csv")
def payments_csv(run_id: int, db: Db, user: Office):
    run = _get_run(db, user, run_id)
    return csv_response(svc.to_csv(svc.payment_rows(db, run), svc.PAYMENT_COLUMNS), f"payouts-{run.month:%Y-%m}-{run.status}")


# ---------------------------------------------------------------- commission invoices

class ProfileIn(BaseModel):
    legal_name: str = Field(min_length=1, max_length=160)
    address: str = Field(min_length=1, max_length=1000)
    gstin: str = Field(min_length=15, max_length=15)
    prefix: str = Field(default="CI", min_length=1, max_length=5)
    sac: str = Field(default="997152", min_length=4, max_length=8)
    amounts_include_gst: bool = False
    signatory: str | None = Field(default=None, max_length=120)


class AmcGstIn(BaseModel):
    legal_name: str | None = Field(default=None, max_length=200)
    gstin: str | None = Field(default=None, max_length=15)
    state_code: str | None = Field(default=None, max_length=2)
    address: str | None = Field(default=None, max_length=1000)


class IssueIn(BaseModel):
    month: date
    amc_ids: list[int] = Field(min_length=1, max_length=100)
    issued_on: date | None = None


@router.get("/invoices")
def invoices(month: date, db: Db, user: Office):
    return svc.month_invoices(db, user.firm_id, month)


@router.get("/invoices/profile")
def get_profile(db: Db, user: Office):
    return {"profile": svc.profile_json(svc.profile_of(db, user.firm_id)),
            "suggested": svc.suggested_profile(db, user.firm_id)}


@router.put("/invoices/profile")
def put_profile(body: ProfileIn, request: Request, db: Db, user: Office):
    before = svc.profile_json(svc.profile_of(db, user.firm_id))
    try:
        p = svc.save_profile(db, user.firm_id, **body.model_dump())
    except svc.PayoutError as e:
        fail(e)
    audit.record(db, request, "commission_invoice.profile", "firm", user.firm_id, before, svc.profile_json(p))
    db.commit()
    return {"profile": svc.profile_json(p)}


@router.get("/invoices/amcs")
def list_amc_details(db: Db, user: Office):
    details = svc.amc_details(db, user.firm_id)
    used = set(db.scalars(select(distinct(BrokerageLine.amc_id)).where(BrokerageLine.firm_id == user.firm_id,
                                                                       BrokerageLine.amc_id.is_not(None))))
    ids = used | set(details)
    amcs = db.scalars(select(Amc).where(Amc.id.in_(ids)).order_by(Amc.name)) if ids else []
    rows = []
    for a in amcs:
        d = details.get(a.id)
        rows.append({"amc_id": a.id, "amc": a.name, "in_brokerage": a.id in used,
                     "legal_name": d.legal_name if d else None, "gstin": d.gstin if d else None,
                     "state_code": d.state_code if d else None, "address": d.address if d else None})
    return {"rows": rows}


@router.put("/invoices/amcs/{amc_id}")
def put_amc_details(amc_id: int, body: AmcGstIn, db: Db, user: Office):
    try:
        d = svc.save_amc_details(db, user.firm_id, amc_id, **body.model_dump())
    except svc.PayoutError as e:
        fail(e)
    db.commit()
    return {"amc_id": d.amc_id, "legal_name": d.legal_name, "gstin": d.gstin, "state_code": d.state_code, "address": d.address}


@router.post("/invoices")
def issue(body: IssueIn, request: Request, db: Db, user: Office):
    issued, refused = [], []
    for amc_id in dict.fromkeys(body.amc_ids):
        try:
            with db.begin_nested():
                inv = svc.issue_invoice(db, user.firm_id, body.month, amc_id, user.id, body.issued_on)
                audit.record(db, request, "commission_invoice.issue", "commission_invoice", inv.id, None,
                             {"number": inv.number, "amc_id": amc_id, "total": float(inv.total)})
            issued.append(svc.invoice_json(inv))
        except svc.PayoutError as e:
            refused.append({"amc_id": amc_id, "reason": str(e)})
        except IntegrityError:
            refused.append({"amc_id": amc_id, "reason": "An invoice for this AMC and month was issued at the same time"})
    db.commit()
    if not issued and refused and len(refused) == 1:
        raise HTTPException(409, refused[0]["reason"])
    return {"issued": issued, "refused": refused}


@router.get("/invoices/register.csv")
def register_csv(month: date, db: Db, user: Office):
    rows = svc.invoice_register(db, user.firm_id, month)
    return csv_response(svc.to_csv(rows, svc.REGISTER_COLUMNS), f"commission-invoices-{month:%Y-%m}")


def _get_invoice(db, user: User, inv_id: int) -> CommissionInvoice:
    inv = db.get(CommissionInvoice, inv_id)
    if inv is None or inv.firm_id != user.firm_id:
        raise HTTPException(404, "Invoice not found")
    return inv


@router.get("/invoices/{inv_id}.pdf")
def invoice_pdf_file(inv_id: int, db: Db, user: Office):
    inv = _get_invoice(db, user, inv_id)
    pdf = invoice_pdf.render(svc.invoice_document(inv))
    name = inv.number.replace("/", "-")
    return Response(pdf, media_type="application/pdf", headers={"Content-Disposition": f'inline; filename="{name}.pdf"'})


@router.get("/invoices/{inv_id}")
def get_invoice(inv_id: int, db: Db, user: Office):
    inv = _get_invoice(db, user, inv_id)
    doc = svc.invoice_document(inv)
    doc.pop("created", None)
    return {**svc.invoice_json(inv), "document": doc}


@router.post("/invoices/{inv_id}/cancel")
def cancel(inv_id: int, body: ReasonIn, request: Request, db: Db, user: Office):
    inv = _get_invoice(db, user, inv_id)
    try:
        svc.cancel_invoice(db, inv, user.id, body.reason)
    except svc.PayoutError as e:
        fail(e)
    audit.record(db, request, "commission_invoice.cancel", "commission_invoice", inv.id, {"status": "issued"},
                 {"status": "cancelled", "number": inv.number}, note=body.reason)
    db.commit()
    return svc.invoice_json(inv)
