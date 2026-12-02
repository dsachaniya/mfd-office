"""Sub-broker payouts, RM incentives and commission tax invoices to AMCs (package P45).

Monthly payouts (`process_month`)
- Reads the firm's brokerage lines for one month (app/model_parts/brokerage_files.BrokerageLine).
  Only paid lines count: unpaid and forfeited lines are left out and counted under `skipped`.
- A line belongs to a sub-broker by its registrar sub-broker value (`BrokerageLine.sub_broker`),
  matched the way the team hierarchy matches it (routers/hierarchy.CodeBook: the sub-broker's code or
  its own ARN, without spaces, an "ARN-" prefix or leading zeros). A line with no value falls back to
  the client's assignment (`client_assignments.sub_broker_id`); one with neither is direct business.
  A line whose value matches no sub-broker pays no one and is listed under `unknown_code` with the
  codes, so the operator can add the sub-broker and process the month again.
- The rule in force on the first day of the month that fits best wins: a rule naming the sub-broker
  beats one for all sub-brokers, then one naming the category, then one naming the AMC; among equal
  ones the latest `effective_from`, then the latest made.
- Base = the line's gross (or net) brokerage; with `strip_gst` it is first divided back by
  (100 + GST) / 100, so ₹1,180 becomes ₹1,000 at 18 %. Payout = base × rule per cent, to the paisa.
- RM incentive: the client's RM (`client_assignments.rm_user_id`) earns `rate_before` on lines dated
  before the day the client was assigned to them (the transaction date, else the brokerage month)
  and `rate_after` on lines dated that day or later. That day is `payout_rm_starts.since`, which only
  moves when the RM changes (`client_assignments.assigned_at` moves on any edit of the row). A client
  assigned before that table existed takes its assigned_at the first time it is seen, and keeps it. A rule for the client beats one for the RM,
  which beats one for every RM.
- TDS (section 194H, PAYOUTS_TDS_PERCENT) is taken from sub-broker payouts; RM incentives are paid
  with salary and carry none here.
- A run goes draft → verified → posted. Processing a month again replaces a draft or verified run;
  a posted run must be reversed first (it is kept, marked reversed). Payment details are recorded per
  payee on a posted run. What was paid on a reversed run is carried onto the next run's payees as
  `already_paid`, and their `net_payable` is what is still owed (below zero: paid too much).

Commission invoices (`issue_invoice`)
- One tax invoice per AMC and month, from the firm's GSTIN (`commission_invoice_profiles`) to the
  AMC's (`amc_gst_details`), numbered in the firm's own series `<prefix>/<yy-yy>/<serial>` with no gaps.
- The invoice adds up to the brokerage lines of that AMC and month (every line but forfeited ones):
  the taxable value is their gross, with GST on top; or, when the firm says the registrar's gross
  already includes GST, the total is their gross and the taxable value is worked back from it.
- CGST + SGST when the AMC is in the firm's state, IGST otherwise.
"""

from __future__ import annotations

import csv
import io
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import ROUND_HALF_UP, Decimal
from zoneinfo import ZoneInfo

from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from ..model_parts.billing import FirmBillingProfile
from ..model_parts.brokerage_files import LINE_TYPES, BrokerageLine
from ..model_parts.hierarchy import ClientAssignment, SubBroker
from ..model_parts.payouts import (
    AmcGstDetail,
    CommissionInvoice,
    CommissionInvoiceProfile,
    CommissionInvoiceSequence,
    PayoutCategory,
    PayoutLine,
    PayoutPayee,
    PayoutRmStart,
    PayoutRule,
    PayoutRun,
    RmIncentiveRule,
)
from ..models import Amc, User
from ..routers.hierarchy import CodeBook
from .billing import gstin as gstin_rules
from .billing.gst import amount_in_words, format_number, fy_of, india_date
from .pdf.render import num as indian_number

IST = ZoneInfo("Asia/Kolkata")
CENT = Decimal("0.01")
ZERO = Decimal("0")
TYPE_LABELS = {"upfront": "Upfront", "trail": "Trail", "incentive": "Incentive", "clawback": "Clawback"}
DEFAULT_CATEGORIES = (("Trail", ["trail"]), ("Upfront", ["upfront", "clawback"]), ("Incentive", ["incentive"]))
SKIP_LABELS = {
    "unpaid": "Not yet paid by the fund house",
    "forfeited": "Forfeited",
    "direct": "Direct business (no sub-broker)",
    "unknown_code": "Sub-broker code not in your team",
    "no_rule": "Sub-broker with no payout rule in force",
    "no_rm_rule": "RM with no incentive rule in force",
}


class PayoutSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_prefix="PAYOUTS_", extra="ignore")

    gst_percent: Decimal = Decimal("18")  # PAYOUTS_GST_PERCENT: GST on commission (strip and invoice)
    tds_percent: Decimal = Decimal("2")  # PAYOUTS_TDS_PERCENT: section 194H on sub-broker commission


settings = PayoutSettings()


class PayoutError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


# ---------------------------------------------------------------- small helpers

def money(x) -> Decimal:
    return Decimal(str(x or 0)).quantize(CENT, rounding=ROUND_HALF_UP)


def f(x) -> float | None:
    return None if x is None else float(x)


def month_start(d: date) -> date:
    return d.replace(day=1)


def month_text(d: date) -> str:
    return f"{d:%B %Y}"


def strip_gst(amount: Decimal, gst_percent: Decimal) -> Decimal:
    """The amount without the GST in it: amount × 100 / (100 + GST), to the paisa."""
    return money(Decimal(amount) * 100 / (100 + Decimal(gst_percent)))


def share(base: Decimal, percent: Decimal) -> Decimal:
    return money(Decimal(base) * Decimal(percent) / 100)


def in_force(rule, day: date) -> bool:
    return rule.effective_from <= day and (rule.effective_to is None or rule.effective_to >= day)


def ist_day(when: datetime | None) -> date | None:
    if when is None:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return when.astimezone(IST).date()


# ---------------------------------------------------------------- categories and rules

def categories(db: Session, firm_id: int) -> list[PayoutCategory]:
    return list(db.scalars(select(PayoutCategory).where(PayoutCategory.firm_id == firm_id).order_by(PayoutCategory.id)))


def clean_types(types) -> list[str]:
    got = [t for t in LINE_TYPES if t in set(types or [])]
    if not got:
        raise PayoutError("Choose at least one kind of brokerage for the category")
    return got


def check_category_types(db: Session, firm_id: int, types: list[str], skip_id: int | None = None) -> None:
    """A brokerage line type belongs to at most one active category."""
    for c in categories(db, firm_id):
        if c.id == skip_id or not c.is_active:
            continue
        both = set(c.line_types or []) & set(types)
        if both:
            names = ", ".join(TYPE_LABELS[t].lower() for t in LINE_TYPES if t in both)
            raise PayoutError(f"{c.name} already covers {names}. A kind of brokerage can be in one category only.", 409)


def add_default_categories(db: Session, firm_id: int) -> list[PayoutCategory]:
    have = categories(db, firm_id)
    taken = {t for c in have if c.is_active for t in c.line_types or []}
    names = {c.name.lower() for c in have}
    for name, types in DEFAULT_CATEGORIES:
        if name.lower() in names or set(types) & taken:
            continue
        db.add(PayoutCategory(firm_id=firm_id, name=name, line_types=types))
    db.flush()
    return categories(db, firm_id)


def category_for(cats: list[PayoutCategory], line_type: str) -> PayoutCategory | None:
    for c in cats:
        if c.is_active and line_type in (c.line_types or []):
            return c
    return None


def pick_rule(rules: list[PayoutRule], day: date, sub_broker_id: int, category_id: int | None,
              amc_id: int | None) -> PayoutRule | None:
    best, best_key = None, None
    for r in rules:
        if not in_force(r, day):
            continue
        if r.sub_broker_id is not None and r.sub_broker_id != sub_broker_id:
            continue
        if r.category_id is not None and r.category_id != category_id:
            continue
        if r.amc_id is not None and r.amc_id != amc_id:
            continue
        key = ((r.sub_broker_id is not None) * 4 + (r.category_id is not None) * 2 + (r.amc_id is not None),
               r.effective_from, r.id or 0)
        if best_key is None or key > best_key:
            best, best_key = r, key
    return best


def pick_rm_rule(rules: list[RmIncentiveRule], day: date, rm_user_id: int, client_id: int) -> RmIncentiveRule | None:
    best, best_key = None, None
    for r in rules:
        if not in_force(r, day):
            continue
        if r.client_id is not None and r.client_id != client_id:
            continue
        if r.rm_user_id is not None and r.rm_user_id != rm_user_id:
            continue
        key = ((r.client_id is not None) * 2 + (r.rm_user_id is not None), r.effective_from, r.id or 0)
        if best_key is None or key > best_key:
            best, best_key = r, key
    return best


def rule_used(db: Session, rule_id: int, rm: bool = False) -> bool:
    return last_posted_month(db, rule_id, rm) is not None


def last_posted_month(db: Session, rule_id: int, rm: bool = False) -> date | None:
    """The latest month a posted payout used the rule for, or None."""
    col = PayoutLine.rm_rule_id if rm else PayoutLine.rule_id
    return db.scalar(select(func.max(PayoutRun.month)).join(PayoutLine, PayoutLine.run_id == PayoutRun.id)
                     .where(col == rule_id, PayoutRun.status == "posted"))


def check_end_date(db: Session, rule_id: int, effective_to: date | None, rm: bool = False) -> None:
    """A rule a posted payout used may end, but not before the last month it was used for."""
    last = last_posted_month(db, rule_id, rm)
    if last is not None and effective_to is not None and effective_to < month_end(last):
        raise PayoutError(f"The payout for {month_text(last)} is posted with this rule, so it cannot end before "
                          f"{month_end(last):%d %b %Y}. Reverse that payout first to end it earlier.", 409)


# ---------------------------------------------------------------- processing a month

def live_run(db: Session, firm_id: int, month: date, lock: bool = False) -> PayoutRun | None:
    q = select(PayoutRun).where(PayoutRun.firm_id == firm_id, PayoutRun.month == month_start(month),
                                PayoutRun.status != "reversed")
    if lock:
        q = q.with_for_update()
    return db.scalar(q)


@dataclass
class _Payee:
    kind: str
    key: int
    name: str
    code: str | None
    lines: int = 0
    brokerage: Decimal = ZERO
    payout: Decimal = ZERO
    rows: list | None = None


def _skip(skipped: dict, why: str, amount: Decimal, code: str | None = None) -> None:
    s = skipped.setdefault(why, {"lines": 0, "amount": ZERO})
    s["lines"] += 1
    s["amount"] += Decimal(amount)
    if code:
        s.setdefault("codes", set()).add(code)


def rm_days(db: Session, firm_id: int, assignments: dict[int, ClientAssignment]) -> dict[int, date | None]:
    """The day each assigned client's current RM took them. A client whose RM was set before
    payout_rm_starts existed (or outside the app) takes its assigned_at day, written down now so later
    edits of the assignment row do not move it."""
    with_rm = {cid: a for cid, a in assignments.items() if a.rm_user_id}
    if not with_rm:
        return {}
    starts = {s.client_id: s for s in db.scalars(select(PayoutRmStart).where(PayoutRmStart.client_id.in_(list(with_rm))))}
    out: dict[int, date | None] = {}
    for cid, a in with_rm.items():
        s = starts.get(cid)
        if s is not None and s.rm_user_id == a.rm_user_id:
            out[cid] = s.since
            continue
        day = ist_day(a.assigned_at)
        out[cid] = day
        if day is None:
            continue
        stmt = pg_insert(PayoutRmStart).values(client_id=cid, firm_id=firm_id, rm_user_id=a.rm_user_id, since=day,
                                               source="assigned_at")
        db.execute(stmt.on_conflict_do_update(index_elements=["client_id"], set_={
            "rm_user_id": stmt.excluded.rm_user_id, "since": stmt.excluded.since, "source": "assigned_at",
            "updated_at": func.now()}))
    return out


def paid_before(db: Session, firm_id: int, month: date) -> dict[tuple[str, int], dict]:
    """What each payee was paid for the month on runs since reversed, from the latest reversed run
    (whose own already_paid carries the runs before it)."""
    last = db.scalar(select(PayoutRun).where(PayoutRun.firm_id == firm_id, PayoutRun.month == month,
                                             PayoutRun.status == "reversed")
                     .order_by(PayoutRun.reversed_at.desc().nulls_last(), PayoutRun.id.desc()).limit(1))
    if last is None:
        return {}
    out = {}
    for p in db.scalars(select(PayoutPayee).where(PayoutPayee.run_id == last.id)):
        key = p.sub_broker_id if p.kind == "subbroker" else p.rm_user_id
        if key is None:
            continue
        paid = Decimal(p.already_paid or 0) + (Decimal(p.net_payable or 0) if p.paid_on else ZERO)
        if paid != 0:
            out[(p.kind, key)] = {"amount": money(paid), "name": p.payee_name, "code": p.payee_code}
    return out


def process_month(db: Session, firm_id: int, month: date, user_id: int | None = None,
                  tds_percent: Decimal | None = None) -> PayoutRun:
    """Work out the month's sub-broker payouts and RM incentives as a draft run (replacing a draft or
    verified one). Refuses a month that is posted: reverse it first."""
    month = month_start(month)
    existing = live_run(db, firm_id, month, lock=True)
    if existing is not None:
        if existing.status == "posted":
            raise PayoutError(f"The payout for {month_text(month)} is posted. Reverse it before processing the month again.", 409)
        db.delete(existing)
        db.flush()
    gst = settings.gst_percent
    tds_pct = settings.tds_percent if tds_percent is None else Decimal(str(tds_percent))
    if tds_pct < 0 or tds_pct > 100:
        raise PayoutError("TDS must be between 0 and 100 per cent")

    lines = list(db.scalars(select(BrokerageLine).where(BrokerageLine.firm_id == firm_id, BrokerageLine.month == month)
                            .order_by(BrokerageLine.id)))
    cats = categories(db, firm_id)
    rules = list(db.scalars(select(PayoutRule).where(PayoutRule.firm_id == firm_id)))
    rm_rules = list(db.scalars(select(RmIncentiveRule).where(RmIncentiveRule.firm_id == firm_id)))
    brokers = list(db.scalars(select(SubBroker).where(SubBroker.firm_id == firm_id)))
    book = CodeBook(brokers)
    by_id = {b.id: b for b in brokers}
    client_ids = {ln.client_id for ln in lines if ln.client_id}
    assignments = {a.client_id: a for a in db.scalars(
        select(ClientAssignment).where(ClientAssignment.firm_id == firm_id, ClientAssignment.client_id.in_(client_ids)))
    } if client_ids else {}
    rm_ids = {a.rm_user_id for a in assignments.values() if a.rm_user_id}
    rms = {u.id: u for u in db.scalars(select(User).where(User.id.in_(rm_ids), User.firm_id == firm_id))} if rm_ids else {}
    rm_since = rm_days(db, firm_id, assignments)

    skipped: dict[str, dict] = {}
    payees: dict[tuple[str, int], _Payee] = {}
    total = ZERO
    read = 0

    def payee(kind: str, key: int, name: str, code: str | None) -> _Payee:
        p = payees.get((kind, key))
        if p is None:
            p = payees[(kind, key)] = _Payee(kind, key, name, code, rows=[])
        return p

    for ln in lines:
        gross = Decimal(ln.gross or 0)
        if ln.status == "forfeited":
            _skip(skipped, "forfeited", gross)
            continue
        if ln.status != "paid":
            _skip(skipped, "unpaid", gross)
            continue
        read += 1
        total += gross
        cat = category_for(cats, ln.type)
        line_day = ln.txn_date or ln.month
        assignment = assignments.get(ln.client_id) if ln.client_id else None

        # the sub-broker's share
        code = (ln.sub_broker or "").strip()
        sb = None
        if code:
            sb, _how = book.find(code)
        elif assignment is not None and assignment.sub_broker_id:
            sb = by_id.get(assignment.sub_broker_id)
        if sb is None:
            # a code the registrar printed but nobody in the team has: pay no one, and say so
            if code:
                _skip(skipped, "unknown_code", gross, code)
            else:
                _skip(skipped, "direct", gross)
        else:
            rule = pick_rule(rules, month, sb.id, cat.id if cat else None, ln.amc_id)
            if rule is None:
                _skip(skipped, "no_rule", gross)
            else:
                amount = Decimal(ln.gross if rule.basis == "gross" else ln.net or 0)
                base = strip_gst(amount, gst) if rule.strip_gst else money(amount)
                out = share(base, rule.percent)
                p = payee("subbroker", sb.id, sb.name, sb.code)
                p.lines += 1
                p.brokerage += gross
                p.payout += out
                p.rows.append(dict(kind="subbroker", brokerage_line_id=ln.id, client_id=ln.client_id,
                                   category_id=cat.id if cat else None, rule_id=rule.id, amc_id=ln.amc_id,
                                   scheme_name=ln.scheme_name, line_type=ln.type, line_date=line_day, amount=money(amount),
                                   gst_stripped=rule.strip_gst, base=base, percent=rule.percent, payout=out))

        # the RM's incentive
        rm_id = assignment.rm_user_id if assignment is not None else None
        if rm_id and rm_id in rms:
            rr = pick_rm_rule(rm_rules, month, rm_id, ln.client_id)
            if rr is None:
                _skip(skipped, "no_rm_rule", gross)
            else:
                assigned = rm_since.get(ln.client_id)
                phase = "before" if assigned is not None and line_day < assigned else "after"
                pct = rr.rate_before if phase == "before" else rr.rate_after
                amount = Decimal(ln.gross if rr.basis == "gross" else ln.net or 0)
                base = strip_gst(amount, gst) if rr.strip_gst else money(amount)
                out = share(base, pct)
                rm = rms[rm_id]
                p = payee("rm", rm_id, rm.name, None)
                p.lines += 1
                p.brokerage += gross
                p.payout += out
                p.rows.append(dict(kind="rm", brokerage_line_id=ln.id, client_id=ln.client_id,
                                   category_id=cat.id if cat else None, rm_rule_id=rr.id, amc_id=ln.amc_id,
                                   scheme_name=ln.scheme_name, line_type=ln.type, line_date=line_day, amount=money(amount),
                                   gst_stripped=rr.strip_gst, base=base, percent=pct, phase=phase, payout=out))

    # someone paid on a reversed run but with nothing this time still gets a row: the money is owed back
    earlier = paid_before(db, firm_id, month)
    for (kind, key), e in earlier.items():
        payee(kind, key, e["name"], e["code"])

    run = PayoutRun(firm_id=firm_id, month=month, status="draft", gst_percent=gst, tds_percent=tds_pct,
                    line_count=read, brokerage=money(total), processed_by=user_id, skipped={
                        k: {"lines": v["lines"], "amount": float(money(v["amount"])),
                            **({"codes": sorted(v["codes"])} if v.get("codes") else {})}
                        for k, v in skipped.items()})
    db.add(run)
    db.flush()
    sb_total = rm_total = tds_total = paid_total = net_total = ZERO
    for p in sorted(payees.values(), key=lambda x: (x.kind != "subbroker", x.name.lower())):
        payout = money(p.payout)
        pct = tds_pct if p.kind == "subbroker" else ZERO
        tds = share(payout, pct) if payout > 0 else ZERO
        already = earlier.get((p.kind, p.key), {}).get("amount", ZERO)
        row = PayoutPayee(run_id=run.id, firm_id=firm_id, kind=p.kind,
                          sub_broker_id=p.key if p.kind == "subbroker" else None,
                          rm_user_id=p.key if p.kind == "rm" else None, payee_name=p.name, payee_code=p.code,
                          lines=p.lines, brokerage=money(p.brokerage), payout=payout, tds_percent=pct, tds=tds,
                          net=payout - tds, already_paid=already, net_payable=payout - tds - already)
        db.add(row)
        db.flush()
        db.add_all([PayoutLine(run_id=run.id, payee_id=row.id, firm_id=firm_id, **r) for r in p.rows])
        if p.kind == "subbroker":
            sb_total += payout
        else:
            rm_total += payout
        tds_total += tds
        paid_total += already
        net_total += payout - tds - already
    run.subbroker_payout, run.rm_incentive, run.tds = sb_total, rm_total, tds_total
    run.already_paid, run.net_payable = paid_total, net_total
    db.flush()
    return run


def verify(db: Session, run: PayoutRun, user_id: int | None) -> PayoutRun:
    if run.status != "draft":
        raise PayoutError(f"Only a draft can be verified; this payout is {run.status}.", 409)
    run.status, run.verified_by, run.verified_at = "verified", user_id, datetime.now(UTC)
    db.flush()
    return run


def post(db: Session, run: PayoutRun, user_id: int | None) -> PayoutRun:
    if run.status != "verified":
        raise PayoutError("Verify the payout before posting it." if run.status == "draft"
                          else f"This payout is already {run.status}.", 409)
    run.status, run.posted_by, run.posted_at = "posted", user_id, datetime.now(UTC)
    db.flush()
    return run


def reverse(db: Session, run: PayoutRun, user_id: int | None, reason: str) -> PayoutRun:
    if run.status != "posted":
        raise PayoutError("Only a posted payout is reversed. A draft or verified one is simply processed again or discarded.", 409)
    reason = (reason or "").strip()
    if len(reason) < 3:
        raise PayoutError("Say why the payout is being reversed")
    run.status, run.reversed_by, run.reversed_at, run.reversal_reason = "reversed", user_id, datetime.now(UTC), reason[:300]
    db.flush()
    return run


def discard(db: Session, run: PayoutRun) -> None:
    if run.status not in ("draft", "verified"):
        raise PayoutError("A posted payout is reversed, not deleted." if run.status == "posted"
                          else "A reversed payout is kept on record.", 409)
    db.delete(run)
    db.flush()


def record_payment(db: Session, run: PayoutRun, payee: PayoutPayee, paid_on: date | None, mode: str | None,
                   ref: str | None) -> PayoutPayee:
    if run.status != "posted":
        raise PayoutError("Record payments once the payout is posted.", 409)
    if paid_on is not None and paid_on < run.month:
        raise PayoutError("The payment date is before the month the payout is for")
    payee.paid_on = paid_on
    payee.payment_mode = (mode or "").strip()[:20] or None
    payee.payment_ref = (ref or "").strip()[:60] or None
    db.flush()
    return payee


# ---------------------------------------------------------------- reading runs

def run_json(run: PayoutRun, names: dict[int, str] | None = None) -> dict:
    names = names or {}
    skipped = [{"reason": k, "label": SKIP_LABELS.get(k, k), **v} for k, v in (run.skipped or {}).items()]
    return {
        "id": run.id, "month": run.month.isoformat(), "status": run.status,
        "gst_percent": f(run.gst_percent), "tds_percent": f(run.tds_percent), "lines": run.line_count,
        "brokerage": f(run.brokerage), "subbroker_payout": f(run.subbroker_payout), "rm_incentive": f(run.rm_incentive),
        "tds": f(run.tds), "already_paid": f(run.already_paid), "net_payable": f(run.net_payable), "skipped": skipped,
        "processed_at": run.processed_at.isoformat() if run.processed_at else None,
        "processed_by": names.get(run.processed_by), "verified_at": run.verified_at.isoformat() if run.verified_at else None,
        "verified_by": names.get(run.verified_by), "posted_at": run.posted_at.isoformat() if run.posted_at else None,
        "posted_by": names.get(run.posted_by), "reversed_at": run.reversed_at.isoformat() if run.reversed_at else None,
        "reversed_by": names.get(run.reversed_by), "reversal_reason": run.reversal_reason,
    }


def user_names(db: Session, firm_id: int, runs: list[PayoutRun]) -> dict[int, str]:
    ids = {i for r in runs for i in (r.processed_by, r.verified_by, r.posted_by, r.reversed_by) if i}
    if not ids:
        return {}
    return dict(db.execute(select(User.id, User.name).where(User.id.in_(ids), User.firm_id == firm_id)).all())


def payees_of(db: Session, run: PayoutRun) -> list[PayoutPayee]:
    return list(db.scalars(select(PayoutPayee).where(PayoutPayee.run_id == run.id)
                           .order_by(PayoutPayee.kind.desc(), PayoutPayee.payee_name)))


def payee_json(p: PayoutPayee) -> dict:
    return {
        "id": p.id, "kind": p.kind, "sub_broker_id": p.sub_broker_id, "rm_user_id": p.rm_user_id, "name": p.payee_name,
        "code": p.payee_code, "lines": p.lines, "brokerage": f(p.brokerage), "payout": f(p.payout),
        "tds_percent": f(p.tds_percent), "tds": f(p.tds), "net": f(p.net), "already_paid": f(p.already_paid),
        "net_payable": f(p.net_payable),
        "paid_on": p.paid_on.isoformat() if p.paid_on else None, "payment_mode": p.payment_mode, "payment_ref": p.payment_ref,
    }


def lines_of(db: Session, run: PayoutRun, payee_id: int | None = None) -> list[dict]:
    q = (select(PayoutLine, Amc.name, BrokerageLine.folio, BrokerageLine.investor_name)
         .outerjoin(Amc, Amc.id == PayoutLine.amc_id)
         .outerjoin(BrokerageLine, BrokerageLine.id == PayoutLine.brokerage_line_id)
         .where(PayoutLine.run_id == run.id).order_by(PayoutLine.id))
    if payee_id is not None:
        q = q.where(PayoutLine.payee_id == payee_id)
    out = []
    for ln, amc, folio, investor in db.execute(q):
        out.append({
            "id": ln.id, "payee_id": ln.payee_id, "kind": ln.kind, "brokerage_line_id": ln.brokerage_line_id,
            "client_id": ln.client_id, "investor": investor, "folio": folio, "amc": amc, "scheme": ln.scheme_name,
            "type": ln.line_type, "date": ln.line_date.isoformat() if ln.line_date else None, "amount": f(ln.amount),
            "gst_stripped": ln.gst_stripped, "base": f(ln.base), "percent": f(ln.percent), "phase": ln.phase,
            "payout": f(ln.payout), "rule_id": ln.rule_id, "rm_rule_id": ln.rm_rule_id,
        })
    return out


PAYMENT_COLUMNS = [("kind", "Payee type"), ("name", "Payee"), ("code", "Sub-broker code"), ("lines", "Brokerage lines"),
                   ("brokerage", "Brokerage"), ("payout", "Payout"), ("tds_percent", "TDS %"), ("tds", "TDS"),
                   ("net", "Net after TDS"), ("already_paid", "Paid on a reversed run"), ("net_payable", "Net payable"),
                   ("paid_on", "Paid on"), ("payment_mode", "Mode"), ("payment_ref", "Reference")]


def to_csv(rows: list[dict], columns: list[tuple[str, str]]) -> str:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow([label for _, label in columns])

    def safe(v):
        if v is None:
            return ""
        s = str(v)
        return f"'{s}" if isinstance(v, str) and s[:1] in ("=", "+", "-", "@") else s

    for r in rows:
        w.writerow([safe(r.get(k)) for k, _ in columns])
    return buf.getvalue()


def payment_rows(db: Session, run: PayoutRun) -> list[dict]:
    rows = []
    for p in payees_of(db, run):
        row = payee_json(p)
        row["kind"] = "Sub-broker" if p.kind == "subbroker" else "RM incentive"
        rows.append(row)
    return rows


def months_available(db: Session, firm_id: int) -> list[dict]:
    """Months with brokerage lines, newest first, with the live run's status."""
    q = (select(BrokerageLine.month, func.count(), func.coalesce(func.sum(BrokerageLine.gross), 0))
         .where(BrokerageLine.firm_id == firm_id).group_by(BrokerageLine.month).order_by(BrokerageLine.month.desc()))
    runs = {r.month: r for r in db.scalars(select(PayoutRun).where(PayoutRun.firm_id == firm_id, PayoutRun.status != "reversed"))}
    out = []
    for month, count, gross in db.execute(q):
        run = runs.get(month)
        out.append({"month": month.isoformat(), "lines": count, "brokerage": f(money(gross)),
                    "run_id": run.id if run else None, "status": run.status if run else None})
    return out


# ---------------------------------------------------------------- commission invoices

def profile_of(db: Session, firm_id: int) -> CommissionInvoiceProfile | None:
    return db.get(CommissionInvoiceProfile, firm_id)


def suggested_profile(db: Session, firm_id: int) -> dict | None:
    """The firm's billing details (from its subscription), to start the form with."""
    b = db.get(FirmBillingProfile, firm_id)
    if b is None:
        return None
    address = "\n".join(x for x in [b.address, " ".join(y for y in [b.city, b.pincode] if y)] if x)
    return {"legal_name": b.legal_name, "address": address, "gstin": b.gstin, "state_code": b.state_code}


def profile_json(p: CommissionInvoiceProfile | None) -> dict | None:
    if p is None:
        return None
    return {"legal_name": p.legal_name, "address": p.address, "gstin": p.gstin, "state_code": p.state_code,
            "state": gstin_rules.STATES.get(p.state_code, ""), "prefix": p.prefix, "sac": p.sac,
            "amounts_include_gst": p.amounts_include_gst, "signatory": p.signatory}


def save_profile(db: Session, firm_id: int, *, legal_name: str, address: str, gstin: str, prefix: str, sac: str,
                 amounts_include_gst: bool, signatory: str | None) -> CommissionInvoiceProfile:
    gstin = (gstin or "").strip().upper()
    problem = gstin_rules.problem(gstin)
    if problem:
        raise PayoutError(problem)
    prefix = (prefix or "").strip().upper()
    try:
        format_number(prefix, "26-27", 1)
    except Exception:
        raise PayoutError("The invoice prefix must be 1 to 5 capital letters or digits") from None
    sac = (sac or "").strip()
    if not sac.isdigit() or not 4 <= len(sac) <= 8:
        raise PayoutError("The SAC is 4 to 8 digits")
    if not (legal_name or "").strip() or not (address or "").strip():
        raise PayoutError("The legal name and address go on every invoice")
    p = profile_of(db, firm_id) or CommissionInvoiceProfile(firm_id=firm_id)
    p.legal_name, p.address, p.gstin, p.state_code = legal_name.strip()[:160], address.strip(), gstin, gstin[:2]
    p.prefix, p.sac, p.amounts_include_gst = prefix, sac, bool(amounts_include_gst)
    p.signatory = (signatory or "").strip()[:120] or None
    db.add(p)
    db.flush()
    return p


def save_amc_details(db: Session, firm_id: int, amc_id: int, *, legal_name: str | None, gstin: str | None,
                     state_code: str | None, address: str | None) -> AmcGstDetail:
    if db.get(Amc, amc_id) is None:
        raise PayoutError("AMC not found", 404)
    gstin = (gstin or "").strip().upper() or None
    if gstin:
        problem = gstin_rules.problem(gstin)
        if problem:
            raise PayoutError(problem)
        state_code = gstin[:2]
    if state_code not in gstin_rules.STATES:
        raise PayoutError("Give the AMC's GSTIN or the state it is registered in")
    row = db.scalar(select(AmcGstDetail).where(AmcGstDetail.firm_id == firm_id, AmcGstDetail.amc_id == amc_id))
    if row is None:
        row = AmcGstDetail(firm_id=firm_id, amc_id=amc_id)
        db.add(row)
    row.legal_name = (legal_name or "").strip()[:200] or None
    row.gstin, row.state_code, row.address = gstin, state_code, (address or "").strip() or None
    db.flush()
    return row


def amc_details(db: Session, firm_id: int) -> dict[int, AmcGstDetail]:
    return {r.amc_id: r for r in db.scalars(select(AmcGstDetail).where(AmcGstDetail.firm_id == firm_id))}


def invoice_lines(db: Session, firm_id: int, month: date, amc_id: int | None = None) -> list[BrokerageLine]:
    q = select(BrokerageLine).where(BrokerageLine.firm_id == firm_id, BrokerageLine.month == month_start(month),
                                    BrokerageLine.status != "forfeited", BrokerageLine.amc_id.is_not(None))
    if amc_id is not None:
        q = q.where(BrokerageLine.amc_id == amc_id)
    return list(db.scalars(q.order_by(BrokerageLine.id)))


@dataclass(frozen=True)
class Amounts:
    taxable: Decimal
    cgst: Decimal
    sgst: Decimal
    igst: Decimal

    @property
    def total(self) -> Decimal:
        return self.taxable + self.cgst + self.sgst + self.igst


def invoice_amounts(lines_total: Decimal, rate: Decimal, intra_state: bool, include_gst: bool) -> Amounts:
    """Taxable value and tax for an invoice that ties to `lines_total`: the taxable value when the
    lines are before GST, the total when they already include it."""
    lines_total = money(lines_total)
    if include_gst:
        taxable = strip_gst(lines_total, rate)
        tax = lines_total - taxable
    else:
        taxable = lines_total
        tax = share(taxable, rate)
    if intra_state:
        paise = int(tax * 100)
        cgst = Decimal(paise - paise // 2) / 100
        return Amounts(taxable, money(cgst), money(tax - cgst), ZERO)
    return Amounts(taxable, ZERO, ZERO, tax)


def items_of(lines: list[BrokerageLine]) -> list[dict]:
    by: dict[str, list] = defaultdict(lambda: [0, ZERO])
    for ln in lines:
        by[ln.type][0] += 1
        by[ln.type][1] += Decimal(ln.gross or 0)
    return [{"type": t, "label": TYPE_LABELS[t], "lines": by[t][0], "amount": float(money(by[t][1]))}
            for t in LINE_TYPES if t in by]


def month_invoices(db: Session, firm_id: int, month: date) -> dict:
    """Every AMC with brokerage lines in the month: what an invoice would come to, and the invoice if
    one is issued."""
    month = month_start(month)
    profile = profile_of(db, firm_id)
    details = amc_details(db, firm_id)
    lines = invoice_lines(db, firm_id, month)
    by_amc: dict[int, list[BrokerageLine]] = defaultdict(list)
    for ln in lines:
        by_amc[ln.amc_id].append(ln)
    names = dict(db.execute(select(Amc.id, Amc.name).where(Amc.id.in_(list(by_amc)))).all()) if by_amc else {}
    issued = {i.amc_id: i for i in db.scalars(select(CommissionInvoice).where(
        CommissionInvoice.firm_id == firm_id, CommissionInvoice.month == month, CommissionInvoice.status == "issued"))}
    no_amc = db.execute(select(func.count(), func.coalesce(func.sum(BrokerageLine.gross), 0)).where(
        BrokerageLine.firm_id == firm_id, BrokerageLine.month == month, BrokerageLine.status != "forfeited",
        BrokerageLine.amc_id.is_(None))).one()
    rate = settings.gst_percent
    rows = []
    for amc_id, ls in sorted(by_amc.items(), key=lambda kv: (names.get(kv[0]) or "").lower()):
        total = money(sum((Decimal(x.gross or 0) for x in ls), ZERO))
        d = details.get(amc_id)
        inv = issued.get(amc_id)
        problem = None
        if profile is None:
            problem = "Add your GST details first"
        elif d is None:
            problem = "Add this AMC's GSTIN"
        elif total <= 0:
            problem = "Clawbacks are more than the brokerage: no invoice is due"
        amounts = (invoice_amounts(total, rate, d.state_code == profile.state_code, profile.amounts_include_gst)
                   if profile is not None and d is not None and total > 0 else None)
        rows.append({
            "amc_id": amc_id, "amc": names.get(amc_id), "lines": len(ls), "lines_total": f(total),
            "gst_in_lines": f(money(sum((Decimal(x.gst or 0) for x in ls), ZERO))), "items": items_of(ls),
            "gstin": d.gstin if d else None, "state_code": d.state_code if d else None,
            "taxable": f(amounts.taxable) if amounts else None, "tax": f(amounts.total - amounts.taxable) if amounts else None,
            "total": f(amounts.total) if amounts else None, "problem": None if inv else problem,
            "invoice": invoice_json(inv) if inv else None,
        })
    return {"month": month.isoformat(), "gst_percent": f(rate), "profile": profile_json(profile),
            "rows": rows, "without_amc": {"lines": no_amc[0], "amount": f(money(no_amc[1]))}}


def next_number(db: Session, firm_id: int, series: str, fy: str) -> tuple[int, str]:
    """The next serial in the firm's series; the row stays locked until the caller commits (a rollback
    gives the number back), so numbers have no gaps and no duplicates."""
    stmt = (pg_insert(CommissionInvoiceSequence).values(firm_id=firm_id, series=series, fy=fy, last_value=1)
            .on_conflict_do_update(index_elements=["firm_id", "series", "fy"],
                                   set_={"last_value": CommissionInvoiceSequence.last_value + 1})
            .returning(CommissionInvoiceSequence.last_value))
    seq = int(db.execute(stmt).scalar_one())
    return seq, format_number(series, fy, seq)


def issue_invoice(db: Session, firm_id: int, month: date, amc_id: int, user_id: int | None = None,
                  issued_on: date | None = None) -> CommissionInvoice:
    month = month_start(month)
    profile = profile_of(db, firm_id)
    if profile is None:
        raise PayoutError("Add your GST details (GSTIN, legal name, address) before invoicing AMCs.", 409)
    detail = amc_details(db, firm_id).get(amc_id)
    amc = db.get(Amc, amc_id)
    if amc is None:
        raise PayoutError("AMC not found", 404)
    if detail is None:
        raise PayoutError(f"Add {amc.name}'s GSTIN or state before invoicing it.", 409)
    if db.scalar(select(CommissionInvoice.id).where(CommissionInvoice.firm_id == firm_id, CommissionInvoice.amc_id == amc_id,
                                                    CommissionInvoice.month == month, CommissionInvoice.status == "issued")):
        raise PayoutError(f"{amc.name} already has an invoice for {month_text(month)}. Cancel it to issue a new one.", 409)
    lines = invoice_lines(db, firm_id, month, amc_id)
    if not lines:
        raise PayoutError(f"There is no brokerage from {amc.name} for {month_text(month)}.", 404)
    total = money(sum((Decimal(x.gross or 0) for x in lines), ZERO))
    if total <= 0:
        raise PayoutError("Clawbacks are more than the brokerage for this month: no invoice is due.", 409)
    today = india_date()
    issued_on = issued_on or today
    if issued_on < month or issued_on > today:
        raise PayoutError("The invoice date must be in or after the month it is for, and not in the future")
    rate = settings.gst_percent
    intra = detail.state_code == profile.state_code
    amounts = invoice_amounts(total, rate, intra, profile.amounts_include_gst)
    fy = fy_of(issued_on)
    try:
        seq, number = next_number(db, firm_id, profile.prefix, fy)
    except Exception as e:  # format_number: the series has run out or the prefix is bad
        raise PayoutError(str(e), 409) from None
    inv = CommissionInvoice(
        firm_id=firm_id, amc_id=amc_id, month=month, number=number, series=profile.prefix, fy=fy, seq=seq,
        issued_on=issued_on, status="issued", supplier_name=profile.legal_name, supplier_address=profile.address,
        supplier_gstin=profile.gstin, supplier_state_code=profile.state_code, signatory=profile.signatory,
        buyer_name=detail.legal_name or amc.name, buyer_address=detail.address, buyer_gstin=detail.gstin,
        buyer_state_code=detail.state_code, place_of_supply=detail.state_code, sac=profile.sac, rate_percent=rate,
        amounts_include_gst=profile.amounts_include_gst, taxable=amounts.taxable, cgst=amounts.cgst, sgst=amounts.sgst,
        igst=amounts.igst, total=amounts.total, lines_total=total, line_count=len(lines), items=items_of(lines),
        issued_by=user_id,
    )
    db.add(inv)
    db.flush()
    return inv


def cancel_invoice(db: Session, inv: CommissionInvoice, user_id: int | None, reason: str) -> CommissionInvoice:
    if inv.status != "issued":
        raise PayoutError("This invoice is already cancelled.", 409)
    reason = (reason or "").strip()
    if len(reason) < 3:
        raise PayoutError("Say why the invoice is being cancelled")
    inv.status, inv.cancelled_by, inv.cancelled_at, inv.cancel_reason = "cancelled", user_id, datetime.now(UTC), reason[:300]
    db.flush()
    return inv


def invoice_json(inv: CommissionInvoice) -> dict:
    return {
        "id": inv.id, "number": inv.number, "date": inv.issued_on.isoformat(), "month": inv.month.isoformat(),
        "status": inv.status, "amc_id": inv.amc_id, "buyer_name": inv.buyer_name, "buyer_gstin": inv.buyer_gstin,
        "buyer_state_code": inv.buyer_state_code, "place_of_supply": inv.place_of_supply,
        "taxable": f(inv.taxable), "cgst": f(inv.cgst), "sgst": f(inv.sgst), "igst": f(inv.igst), "total": f(inv.total),
        "lines_total": f(inv.lines_total), "lines": inv.line_count, "items": inv.items,
        "amounts_include_gst": inv.amounts_include_gst, "cancel_reason": inv.cancel_reason,
    }


def _paise(x: Decimal) -> int:
    return int((Decimal(x) * 100).to_integral_value(rounding=ROUND_HALF_UP))


def invoice_document(inv: CommissionInvoice) -> dict:
    """The dict app/services/billing/invoice_pdf.render draws."""
    states = gstin_rules.STATES
    parts = ", ".join(f"{i['label'].lower()} Rs. {indian_number(i['amount'])}" for i in inv.items or [])
    rate = inv.rate_percent
    return {
        "id": inv.id, "kind": "invoice", "number": inv.number, "date": inv.issued_on.isoformat(),
        "date_text": f"{inv.issued_on:%d %b %Y}", "created": datetime.combine(inv.issued_on, datetime.min.time()),
        "supplier": {"name": inv.supplier_name, "address": inv.supplier_address, "gstin": inv.supplier_gstin,
                     "state_code": inv.supplier_state_code, "state": states.get(inv.supplier_state_code, ""),
                     "email": None, "signatory": inv.signatory},
        "buyer": {"name": inv.buyer_name, "address": inv.buyer_address, "gstin": inv.buyer_gstin,
                  "state_code": inv.buyer_state_code, "state": states.get(inv.buyer_state_code, "")},
        "place_of_supply": inv.place_of_supply, "place_of_supply_name": states.get(inv.place_of_supply, inv.place_of_supply),
        "sac": inv.sac,
        "description": f"Commission for distributing mutual fund schemes, {month_text(inv.month)}"
                       + (f" ({parts}; {inv.line_count} brokerage lines)" if parts else ""),
        "period_text": f"{inv.month:%d %b %Y} to {month_end(inv.month):%d %b %Y}", "reason": None,
        "rate_percent": int(rate) if rate == int(rate) else float(rate),
        "taxable_paise": _paise(inv.taxable), "cgst_paise": _paise(inv.cgst), "sgst_paise": _paise(inv.sgst),
        "igst_paise": _paise(inv.igst), "total_paise": _paise(inv.total), "amount_words": amount_in_words(_paise(inv.total)),
        "payment_ref": None, "original": None, "practice": False, "practice_note": None,
        "footer": f"Commission as shown in the registrars' brokerage statements for {month_text(inv.month)}."
                  + (" Cancelled: " + (inv.cancel_reason or "") if inv.status == "cancelled" else ""),
    }


def month_end(d: date) -> date:
    nxt = date(d.year + (d.month == 12), d.month % 12 + 1, 1)
    return date.fromordinal(nxt.toordinal() - 1)


REGISTER_COLUMNS = [("number", "Invoice number"), ("date", "Invoice date"), ("status", "Status"), ("buyer_name", "AMC"),
                    ("buyer_gstin", "AMC GSTIN"), ("place_of_supply", "Place of supply"), ("taxable", "Taxable value"),
                    ("cgst", "CGST"), ("sgst", "SGST"), ("igst", "IGST"), ("total", "Invoice value"),
                    ("lines_total", "Brokerage lines"), ("lines", "Line count")]


def invoice_register(db: Session, firm_id: int, month: date) -> list[dict]:
    q = (select(CommissionInvoice).where(CommissionInvoice.firm_id == firm_id, CommissionInvoice.month == month_start(month))
         .order_by(CommissionInvoice.fy, CommissionInvoice.seq))
    return [invoice_json(i) for i in db.scalars(q)]
