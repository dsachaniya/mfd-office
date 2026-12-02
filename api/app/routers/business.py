"""Business dashboards for the firm's team: AUM, SIP book, sales, brokerage.

Office only (Partner). Each endpoint takes an optional arn_id: holdings and
transactions follow the folio's ARN, clients and SIPs the client's ARN (as the
main dashboard does), brokerage its own arn_id column.
"""

from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import case, delete, func, select

from .. import audit
from ..deps import Db, Partner, Scope
from ..model_parts.targets import TARGET_METRICS, BusinessTarget
from ..models import Amc, Arn, Brokerage, Client, Family, Scheme, Transaction
from ..services import business_mis as mis
from ..services.portfolio import build_book, financial_year, fy_bounds
from ..services.reports import ZERO, clients_in_scope, month_start
from ..services.rows import amc_names, aum_history, client_names, f

router = APIRouter(prefix="/business", tags=["business"])


def pct(part: Decimal | float | None, whole: Decimal | float | None) -> float | None:
    return round(float(part) / float(whole) * 100, 2) if part is not None and whole else None


@router.get("/summary")
def summary(db: Db, user: Partner, arn_id: int | None = None):
    """MF and SIP summary: the book today, the live SIP book, and sales this month and this financial year."""
    scope = Scope(user.firm_id, None, arn_id)
    today = date.today()
    book = build_book(db, scope)
    cost = sum((h.cost for h in book.open), ZERO)
    value = sum((h.value for h in book.open), ZERO)
    sips = mis.business_sips(db, user.firm_id, arn_id, kind=None)
    running = [s for s in sips if mis.sip_state(s, today) == "running"]
    live = [s for s in running if s.kind == "SIP"]
    sip_book = sum((s.amount for s in live), ZERO)
    fy = financial_year(today)
    fy_start, _ = fy_bounds(fy)
    month = month_start(today)
    return {
        "as_on": today, "fy": fy, "fy_start": fy_start, "month_start": month,
        "aum": f(value), "cost": f(cost), "gain": f(value - cost), "abs_return": pct(value - cost, cost),
        "xirr": book.xirr(),
        "clients": len(clients_in_scope(db, scope)),
        "investors": len({h.client_id for h in book.open}),
        "folios": len({h.folio_id for h in book.open}),
        "holdings": len(book.open),
        "sip_count": len(live), "sip_monthly": f(sip_book),
        "sip_average": f(sip_book / len(live)) if live else None,
        "sip_investors": len({s.client_id for s in live}),
        "stp_count": sum(1 for s in running if s.kind == "STP"),
        "swp_count": sum(1 for s in running if s.kind == "SWP"),
        "month": mis.flows(db, user.firm_id, arn_id, month, today),
        "fy_to_date": mis.flows(db, user.firm_id, arn_id, fy_start, today),
    }


@router.get("/aum-growth")
def aum_growth(db: Db, user: Partner, arn_id: int | None = None, months: int = 24):
    """AUM at each month end with the month's net flow, and the change over a month and a year.

    The last point is today, so its flows cover the month so far. The flows are the firm's own sales (as
    on Statistics and Summary): CAS rows, opening balances and holdings that came over by a change of
    broker move the AUM but are not sales, so they fall into the market movement.
    """
    months = min(max(months, 13), 60)
    scope = Scope(user.firm_id, None, arn_id)
    points = mis.with_business_flows(db, user.firm_id, arn_id, aum_history(db, scope, months))
    # today's point is the book itself (latest scheme NAV), so this page shows the same AUM as every other
    points[-1]["aum"] = f(sum((h.value for h in build_book(db, scope).open), ZERO))
    out = []
    for i, p in enumerate(points):
        prev = points[i - 1] if i else None
        year = points[i - 12] if i >= 12 else None
        row = dict(p)
        row["change"] = f(p["aum"] - prev["aum"]) if prev else None
        row["change_pct"] = pct(p["aum"] - prev["aum"], prev["aum"]) if prev else None
        row["yoy_change"] = f(p["aum"] - year["aum"]) if year else None
        row["yoy_pct"] = pct(p["aum"] - year["aum"], year["aum"]) if year else None
        # what the market did: growth that the month's net flow does not explain
        row["market"] = f(p["aum"] - prev["aum"] - p["net"]) if prev else None
        out.append(row)
    last = out[-1]
    return {
        "points": out[1:],  # the first point only anchors the changes; its flows are not counted
        "aum": last["aum"],
        "mom": {"since": out[-2]["date"], "change": last["change"], "pct": last["change_pct"]},
        "yoy": {"since": out[-13]["date"], "change": last["yoy_change"], "pct": last["yoy_pct"]},
        "net_flow_12m": f(sum(p["net"] for p in out[-12:])),
    }


@router.get("/aum-breakup")
def aum_breakup(db: Db, user: Partner, arn_id: int | None = None, as_on: date | None = None):
    """AUM on a day (today by default) split seven ways, the registrar too. Every split adds up to
    `total` (to the paisa rounding of its rows). A past day is valued at each scheme's NAV on it."""
    today = date.today()
    if as_on is not None and as_on > today:
        raise HTTPException(422, "Choose today or a day before it.")
    book = build_book(db, Scope(user.firm_id, None, arn_id), as_on if as_on and as_on < today else None)
    rtas = mis.folio_rtas(db, user.firm_id, {h.folio_id for h in book.open})
    names, amcs = client_names(db, user.firm_id), amc_names(db)
    families = dict(db.execute(select(Family.id, Family.name).where(Family.firm_id == user.firm_id)).all())
    arns = {a.id: f"{a.code} · {a.holder_name}" for a in db.scalars(select(Arn).where(Arn.firm_id == user.firm_id))}

    def blank() -> dict:
        return {"aum": ZERO, "cost": ZERO, "clients": set(), "holdings": 0}

    splits: dict[str, dict] = {k: defaultdict(blank) for k in ("amc", "scheme", "client", "family", "category", "arn", "rta")}
    label: dict[str, dict] = {k: {} for k in splits}
    total = ZERO
    for h in book.open:
        s = book.schemes[h.scheme_id]
        fam = names.get(h.client_id, {}).get("family_id")
        arn = book.folios[h.folio_id].arn_id
        value, cost = h.value, h.cost
        total += value
        keys = {
            "amc": (s.amc_id, amcs.get(s.amc_id, "Other")),
            "scheme": (s.id, s.name),
            "client": (h.client_id, names.get(h.client_id, {}).get("name")),
            "family": (fam or 0, families.get(fam, "No family") if fam else "No family"),
            "category": (s.category, s.category),
            "arn": (arn or 0, arns.get(arn, "No ARN") if arn else "No ARN"),
            "rta": (rtas.get(h.folio_id) or "UNKNOWN", mis.rta_label(rtas.get(h.folio_id))),
        }
        for split, (key, name) in keys.items():
            b = splits[split][key]
            b["aum"] += value
            b["cost"] += cost
            b["clients"].add(h.client_id)
            b["holdings"] += 1
            label[split][key] = name

    def rows(split: str) -> list[dict]:
        out = [{"id": key, "name": label[split][key], "aum": f(b["aum"]), "cost": f(b["cost"]),
                "gain": f(b["aum"] - b["cost"]), "share": pct(b["aum"], total),
                "clients": len(b["clients"]), "holdings": b["holdings"]} for key, b in splits[split].items()]
        return sorted(out, key=lambda r: -r["aum"])

    return {"as_on": book.as_on, "total": f(total), **{k: rows(k) for k in splits}}


@router.get("/statistics")
def statistics(db: Db, user: Partner, arn_id: int | None = None, months: int = 12):
    """Month by month: new clients, SIPs registered and ceased, sales and transaction count."""
    scope = Scope(user.firm_id, None, arn_id)
    today = date.today()
    months = min(max(months, 1), 36)
    start = month_start(today, months - 1)
    keys = [month_start(today, i) for i in range(months - 1, -1, -1)]
    out = {k: {"month": k, "new_clients": 0, "sips_started": 0, "sip_amount_started": ZERO, "sips_ceased": 0,
               "purchase": ZERO, "sip": ZERO, "redemption": ZERO, "transactions": 0} for k in keys}

    people = clients_in_scope(db, scope)
    for c in people:
        k = c.created_at.date().replace(day=1) if c.created_at else None
        if k in out:
            out[k]["new_clients"] += 1
    sips = mis.business_sips(db, user.firm_id, arn_id, "SIP")
    last_paid = mis.last_instalments(db, user.firm_id, sips, today)  # stands in for a cease date the registrar left out
    for s in sips:
        if s.status == "rejected":
            continue
        if (k := mis.sip_began(s).replace(day=1)) in out:
            out[k]["sips_started"] += 1
            out[k]["sip_amount_started"] += s.amount
        if mis.sip_state(s, today) == "ceased" and (stop := mis.known_stop(s, today, last_paid)) and (k := stop.replace(day=1)) in out:
            out[k]["sips_ceased"] += 1

    # the firm's own business only: funds held elsewhere, CAS rows, reversed rows and opening-balance lots
    # (older holdings, or ones that came over by a change of broker) are not its sales
    month = func.date_trunc("month", Transaction.date)
    q = mis.sales_txns(user.firm_id, arn_id, month, Transaction.type, func.sum(Transaction.amount), func.count()).where(
        Transaction.date >= start, Transaction.date <= today)
    for m, typ, amount, n in db.execute(q.group_by(month, Transaction.type)):
        row = out.get(m.date() if hasattr(m, "date") else m)
        if row is None:
            continue
        row["transactions"] += n
        if typ in ("purchase", "sip"):
            row[typ] += amount
        elif typ in ("redemption", "swp"):
            row["redemption"] += amount

    rows = []
    for k in keys:
        r = out[k]
        gross = r["purchase"] + r["sip"]
        rows.append({**r, "sip_amount_started": f(r["sip_amount_started"]), "purchase": f(r["purchase"]), "sip": f(r["sip"]),
                     "gross": f(gross), "redemption": f(r["redemption"]), "net": f(gross - r["redemption"])})
    stamps = {c.created_at.date() for c in people if c.created_at}
    return {"start": start, "end": today, "rows": rows,
            # true when every client was created on one day, i.e. loaded in one go
            "clients_created_together": len(stamps) == 1,
            # true while every transaction is the demo seed's; real registrar or hand-entered rows turn it off
            "demo_data": mis.is_demo_data(db, user.firm_id)}


@router.get("/brokerage")
def brokerage(db: Db, user: Partner, arn_id: int | None = None, start: date | None = None, end: date | None = None):
    """Brokerage received, month by month and by AMC, scheme, client and ARN.

    `start` and `end` are months (any day in the month). Yield is brokerage on the
    rows that carry an AUM, divided by that AUM, times 12.
    """
    base = [Brokerage.firm_id == user.firm_id]
    if arn_id is not None:
        base.append(Brokerage.arn_id == arn_id)
    first, last = db.execute(select(func.min(Brokerage.month), func.max(Brokerage.month)).where(*base)).one()
    where = list(base)
    if start:
        where.append(Brokerage.month >= start.replace(day=1))
    if end:
        where.append(Brokerage.month <= end.replace(day=1))

    amount = func.sum(Brokerage.amount)
    aum = func.sum(Brokerage.aum)
    on_aum = func.sum(case((Brokerage.aum.is_not(None), Brokerage.amount), else_=0))
    trail = func.sum(case((Brokerage.kind == "trail", Brokerage.amount), else_=0))

    def row(name, total, aum_sum, with_aum, months: int = 1, **extra) -> dict:
        return {**extra, "name": name, "amount": f(total),
                "aum": f(aum_sum / months) if aum_sum is not None and months else None,
                "yield": round(float(with_aum) / float(aum_sum) * 1200, 3) if aum_sum else None}

    monthly = [
        {**row(None, total, aum_sum, with_aum), "month": m, "trail": f(tr), "upfront": f(total - tr)}
        for m, total, aum_sum, with_aum, tr in db.execute(
            select(Brokerage.month, amount, aum, on_aum, trail).where(*where).group_by(Brokerage.month).order_by(Brokerage.month))
    ]
    n_months = len(monthly)

    def split(column, names: dict) -> list[dict]:
        out = [
            row(names.get(key, "Not recorded") if key is not None else "Not recorded", total, aum_sum, with_aum,
                n_months, id=key, share=None)
            for key, total, aum_sum, with_aum in db.execute(select(column, amount, aum, on_aum).where(*where).group_by(column))
        ]
        grand = sum(r["amount"] for r in out)
        for r in out:
            r["share"] = pct(r["amount"], grand)
        return sorted(out, key=lambda r: -r["amount"])

    scheme_ids = select(Brokerage.scheme_id).where(*where).distinct()
    schemes = dict(db.execute(select(Scheme.id, Scheme.name).where(Scheme.id.in_(scheme_ids))).all())
    amcs = dict(db.execute(select(Amc.id, Amc.name)).all())
    clients = {cid: c["name"] for cid, c in client_names(db, user.firm_id).items()}
    arns = {a.id: f"{a.code} · {a.holder_name}" for a in db.scalars(select(Arn).where(Arn.firm_id == user.firm_id))}

    total, aum_sum, with_aum = db.execute(select(amount, aum, on_aum).where(*where)).one()
    total = total or Decimal(0)
    return {
        "first_month": first, "last_month": last,
        "start": monthly[0]["month"] if monthly else None, "end": monthly[-1]["month"] if monthly else None,
        "months": n_months, "total": f(total), "monthly_average": f(total / n_months) if n_months else None,
        "average_aum": f(aum_sum / n_months) if aum_sum and n_months else None,
        "yield": round(float(with_aum) / float(aum_sum) * 1200, 3) if aum_sum else None,
        "monthly": monthly,
        "by_amc": split(Brokerage.amc_id, amcs),
        "by_scheme": split(Brokerage.scheme_id, schemes),
        "by_client": split(Brokerage.client_id, clients),
        "by_arn": split(Brokerage.arn_id, arns),
    }


# ---------------------------------------------------------------- SIP book, change of broker, redemptions, cross-sell

def _client_aum(db, firm_id: int, arn_id: int | None) -> dict[int, Decimal]:
    aum: dict[int, Decimal] = defaultdict(Decimal)
    for h in build_book(db, Scope(firm_id, None, arn_id)).open:
        aum[h.client_id] += h.value
    return aum


@router.get("/sip-book")
def sip_book(db: Db, user: Partner, arn_id: int | None = None,
             kind: str = Query("SIP", pattern="^(SIP|STP|SWP)$"),
             maturing_days: int = Query(90, ge=7, le=730), months: int = Query(12, ge=3, le=60)):
    """SIP mining: every SIP of the firm's own book with its state (running, forthcoming, paused,
    ceased early, expired, rejected) and flags (new this month, maturing), the clients with no
    running SIP, the SIPs whose recent instalments are missing and the book month by month."""
    today = date.today()
    return mis.sip_mining(db, user.firm_id, arn_id, today, kind=kind, maturing_days=maturing_days,
                          trend_months=months, aum_by_client=_client_aum(db, user.firm_id, arn_id))


@router.get("/broker-change")
def broker_change(db: Db, user: Partner, arn_id: int | None = None, start: date | None = None, end: date | None = None,
                  direction: str | None = Query(None, pattern="^(in|out)$")):
    """Change of broker rows from the registrar feeds: holdings that came to the firm (in) and left it (out)."""
    if start and end and start > end:
        raise HTTPException(422, "The start date is after the end date.")
    return mis.broker_changes(db, user.firm_id, arn_id, start, end, direction)


def _period(start: date | None, end: date | None, default_days: int = 365) -> tuple[date, date]:
    end = end or date.today()
    start = start or end - timedelta(days=default_days)
    if start > end:
        raise HTTPException(422, "The start date is after the end date.")
    return start, end


@router.get("/redemptions")
def redemptions(db: Db, user: Partner, arn_id: int | None = None, start: date | None = None, end: date | None = None):
    """Redemption analysis for a period (the last 12 months by default)."""
    start, end = _period(start, end)
    return mis.redemption_analysis(db, user.firm_id, arn_id, start, end, client_names(db, user.firm_id))


@router.get("/cross-sell")
def cross_sell(db: Db, user: Partner, arn_id: int | None = None):
    """Clients whose holding with the firm is all in one category."""
    book = build_book(db, Scope(user.firm_id, None, arn_id))
    ids = {h.client_id for h in book.open}
    people = {c.id: c for c in db.scalars(select(Client).where(Client.firm_id == user.firm_id, Client.id.in_(ids)))} if ids else {}
    return {"as_on": book.as_on, **mis.cross_sell(book, client_names(db, user.firm_id), people)}


# ---------------------------------------------------------------- targets

def _arn_of_firm(db, user, arn_id: int | None) -> int | None:
    if arn_id is not None and db.scalar(select(Arn.id).where(Arn.id == arn_id, Arn.firm_id == user.firm_id)) is None:
        raise HTTPException(404, "ARN not found")
    return arn_id


@router.get("/targets")
def targets(db: Db, user: Partner, arn_id: int | None = None, fy: str | None = Query(None, pattern=r"^\d{4}-\d{2}$")):
    """A financial year's monthly targets (AUM, net sales, SIP book) for the firm, or one ARN, beside what was achieved.

    Targets set for the whole firm are separate from each ARN's own; `arn_id` picks which set."""
    arn_id = _arn_of_firm(db, user, arn_id)
    today = date.today()
    fy = fy or financial_year(today)
    fy_start, fy_end = fy_bounds(fy)
    months = [month_start(fy_end, back) for back in range(11, -1, -1)]
    set_rows = db.scalars(select(BusinessTarget).where(
        BusinessTarget.firm_id == user.firm_id, BusinessTarget.month >= fy_start, BusinessTarget.month <= fy_end,
        BusinessTarget.arn_id.is_(None) if arn_id is None else BusinessTarget.arn_id == arn_id))
    goal: dict[date, dict[str, float]] = defaultdict(dict)
    for t in set_rows:
        goal[t.month][t.metric] = f(t.amount)

    # AUM at each past month end of the year (and today for the current month)
    aum_at: dict[date, float] = {}
    if fy_start <= today:
        back = (today.year - fy_start.year) * 12 + today.month - fy_start.month
        for p in aum_history(db, Scope(user.firm_id, None, arn_id), min(max(back, 1), 120)):
            aum_at[p["date"]] = p["aum"]
        if today <= fy_end:  # today's point is the book itself, as on every other page
            aum_at[today] = f(sum((h.value for h in build_book(db, Scope(user.firm_id, None, arn_id)).open), ZERO))
    actual = mis.month_actuals(db, user.firm_id, arn_id, months, today, aum_at)

    rows = []
    for m in months:
        a = actual[m]
        got = {"aum": a.aum, "net_sales": a.net_sales, "sip_book": a.sip_book}
        rows.append({
            "month": m, "current": m == month_start(today), "future": m > today,
            "target": {k: goal[m].get(k) for k in TARGET_METRICS},
            "actual": got,
            "achieved_pct": {k: mis.pct(got[k], goal[m].get(k)) if got[k] is not None and goal[m].get(k) else None
                             for k in TARGET_METRICS},
        })
    # the year: AUM and SIP book are levels (the latest month counts), net sales add up
    done = [r for r in rows if not r["future"]]
    last = done[-1] if done else None
    year_target = {
        "aum": rows[-1]["target"]["aum"], "sip_book": rows[-1]["target"]["sip_book"],
        "net_sales": f(sum(Decimal(str(r["target"]["net_sales"])) for r in rows if r["target"]["net_sales"] is not None))
        if any(r["target"]["net_sales"] is not None for r in rows) else None,
    }
    year_actual = {
        "aum": last["actual"]["aum"] if last else None, "sip_book": last["actual"]["sip_book"] if last else None,
        "net_sales": f(sum(Decimal(str(r["actual"]["net_sales"] or 0)) for r in done)) if done else None,
    }
    return {
        "fy": fy, "fy_start": fy_start, "fy_end": fy_end, "arn_id": arn_id, "metrics": list(TARGET_METRICS),
        "can_edit": user.role == "partner", "rows": rows,
        "year": {"target": year_target, "actual": year_actual,
                 "achieved_pct": {k: mis.pct(year_actual[k], year_target[k]) if year_actual[k] is not None and year_target[k]
                                  else None for k in TARGET_METRICS}},
    }


class TargetIn(BaseModel):
    month: date
    metric: str = Field(pattern="^(aum|net_sales|sip_book)$")
    amount: Decimal | None = Field(None, ge=0, le=Decimal("1e15"))  # None clears the target


class TargetsIn(BaseModel):
    arn_id: int | None = None
    targets: list[TargetIn] = Field(max_length=120)


@router.put("/targets")
def save_targets(body: TargetsIn, request: Request, db: Db, user: Partner):
    """Set or clear monthly targets. Only a partner may change them."""
    if user.role != "partner":
        raise HTTPException(403, "Only a partner can set targets")
    arn_id = _arn_of_firm(db, user, body.arn_id)
    saved = cleared = 0
    for t in body.targets:
        month = t.month.replace(day=1)
        where = [BusinessTarget.firm_id == user.firm_id, BusinessTarget.month == month, BusinessTarget.metric == t.metric,
                 BusinessTarget.arn_id.is_(None) if arn_id is None else BusinessTarget.arn_id == arn_id]
        row = db.scalar(select(BusinessTarget).where(*where))
        if t.amount is None:
            if row is not None:
                db.execute(delete(BusinessTarget).where(BusinessTarget.id == row.id))
                cleared += 1
            continue
        amount = t.amount.quantize(Decimal("0.01"))
        if row is None:
            db.add(BusinessTarget(firm_id=user.firm_id, arn_id=arn_id, month=month, metric=t.metric, amount=amount,
                                  updated_by=user.id))
        else:
            row.amount, row.updated_by = amount, user.id
        saved += 1
    audit.label(request, "business.targets", entity="arn" if arn_id else "firm", entity_id=arn_id or user.firm_id)
    db.commit()
    return {"saved": saved, "cleared": cleared}
