"""A client's (or family's, or the whole firm's) mutual fund portfolio.

Every endpoint takes the optional query filters client_id, family_id, arn_id
through ClientScope; a client login is confined to its own family.
"""

from collections import defaultdict
from datetime import date
from decimal import Decimal

from fastapi import APIRouter
from sqlalchemy import select

from ..deps import ClientScope, Db
from ..models import Folio, Scheme, Transaction
from ..services.portfolio import build_book, scoped_transactions
from ..services.rows import amc_names, aum_history, client_names, f, holding_row, scoped_sips, txn_row

router = APIRouter(prefix="/portfolio", tags=["portfolio"])


@router.get("/summary")
def summary(db: Db, scope: ClientScope, as_on: date | None = None):
    book = build_book(db, scope, as_on)
    amcs = amc_names(db)
    cost = sum((h.cost for h in book.open), Decimal(0))
    value = sum((h.value for h in book.open), Decimal(0))
    by_category: dict[str, Decimal] = defaultdict(Decimal)
    by_amc: dict[str, Decimal] = defaultdict(Decimal)
    for h in book.open:
        s = book.schemes[h.scheme_id]
        by_category[s.category] += h.value
        by_amc[amcs.get(s.amc_id, "Other")] += h.value
    sips = [s for s in db.scalars(scoped_sips(scope)) if s.status == "active" and s.kind == "SIP"]
    return {
        "as_on": book.as_on,
        "cost": f(cost), "value": f(value), "gain": f(value - cost),
        "abs_return": f((value - cost) / cost * 100) if cost else None,
        "xirr": book.xirr(),
        "realised_gain": f(sum((r.gain for r in book.realised), Decimal(0))),
        "dividends": f(sum((h.dividends for h in book.holdings), Decimal(0))),
        "holdings": len(book.open),
        "clients": len({h.client_id for h in book.open}),
        "sip_count": len(sips), "sip_monthly": f(sum((s.amount for s in sips), Decimal(0))),
        "by_category": [{"name": k, "value": f(v)} for k, v in sorted(by_category.items(), key=lambda kv: -kv[1])],
        "by_amc": [{"name": k, "value": f(v)} for k, v in sorted(by_amc.items(), key=lambda kv: -kv[1])],
    }


@router.get("/holdings")
def holdings(db: Db, scope: ClientScope, as_on: date | None = None):
    book = build_book(db, scope, as_on)
    clients, amcs = client_names(db, scope.firm_id), amc_names(db)
    rows = [holding_row(book, h, clients, amcs) for h in book.open]
    return sorted(rows, key=lambda r: -(r["value"] or 0))


@router.get("/transactions")
def transactions(
    db: Db, scope: ClientScope, start: date | None = None, end: date | None = None,
    type: str | None = None, scheme_id: int | None = None, limit: int = 2000,
):
    q = scoped_transactions(scope, end)
    if start:
        q = q.where(Transaction.date >= start)
    if type:
        q = q.where(Transaction.type == type)
    if scheme_id:
        q = q.where(Transaction.scheme_id == scheme_id)
    txns = list(db.scalars(q.order_by(None).order_by(Transaction.date.desc(), Transaction.id.desc()).limit(min(limit, 10000))))
    schemes = {s.id: s for s in db.scalars(select(Scheme).where(Scheme.id.in_({t.scheme_id for t in txns})))} if txns else {}
    folios = dict(db.execute(select(Folio.id, Folio.folio_no).where(Folio.id.in_({t.folio_id for t in txns}))).all()) if txns else {}
    clients = client_names(db, scope.firm_id)
    return [txn_row(t, schemes[t.scheme_id], folios.get(t.folio_id, ""), clients.get(t.client_id, {}).get("name")) for t in txns]


@router.get("/sips")
def sips(db: Db, scope: ClientScope, kind: str | None = None, status: str | None = None):
    clients = client_names(db, scope.firm_id)
    out = []
    for s in db.scalars(scoped_sips(scope)):
        if (kind and s.kind != kind) or (status and s.status != status):
            continue
        out.append({
            "id": s.id, "client_id": s.client_id, "client": clients.get(s.client_id, {}).get("name"),
            "kind": s.kind, "scheme_id": s.scheme_id, "scheme": s.scheme.name,
            "target_scheme": s.target_scheme.name if s.target_scheme else None,
            "amount": f(s.amount), "frequency": s.frequency, "day": s.day, "start_date": s.start_date,
            "end_date": s.end_date, "status": s.status, "platform": s.platform,
        })
    return sorted(out, key=lambda r: (r["status"] != "active", r["client"] or ""))


@router.get("/history")
def history(db: Db, scope: ClientScope, months: int = 12):
    return aum_history(db, scope, min(max(months, 1), 60))
