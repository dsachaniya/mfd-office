"""JSON rows shared by routers, plus monthly AUM history."""

from __future__ import annotations

import bisect
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..deps import Scope
from ..models import TXN_IN, TXN_OUT, Amc, Client, NavHistory, Scheme, Sip, Transaction
from .portfolio import Book, Holding, scoped_transactions


def f(x) -> float | None:
    return None if x is None else round(float(x), 2)


def client_names(db: Session, firm_id: int) -> dict[int, dict]:
    rows = db.execute(select(Client.id, Client.name, Client.pan, Client.family_id).where(Client.firm_id == firm_id))
    return {r.id: {"name": r.name, "pan": r.pan, "family_id": r.family_id} for r in rows}


def amc_names(db: Session) -> dict[int, str]:
    return dict(db.execute(select(Amc.id, Amc.name)).all())


def holding_row(book: Book, h: Holding, clients: dict[int, dict], amcs: dict[int, str]) -> dict:
    s = book.schemes[h.scheme_id]
    folio = book.folios[h.folio_id]
    return {
        "client_id": h.client_id, "client": clients.get(h.client_id, {}).get("name"),
        "folio_id": h.folio_id, "folio_no": folio.folio_no,
        "scheme_id": s.id, "scheme": s.name, "amc_id": s.amc_id, "amc": amcs.get(s.amc_id),
        "category": s.category, "sub_category": s.sub_category, "is_elss": s.is_elss,
        "units": round(float(h.units), 4), "avg_cost": f(h.cost / h.units) if h.units > 0 else None,
        "cost": f(h.cost), "nav": round(float(h.nav), 4), "nav_date": h.nav_date,
        "value": f(h.value), "gain": f(h.gain), "abs_return": f(h.abs_return), "xirr": h.xirr(book.as_on),
        "dividends": f(h.dividends), "first_date": h.first_date,
    }


def txn_row(t: Transaction, scheme: Scheme, folio_no: str, client: str | None) -> dict:
    return {
        "id": t.id, "date": t.date, "client_id": t.client_id, "client": client, "folio_no": folio_no,
        "scheme_id": t.scheme_id, "scheme": scheme.name, "category": scheme.category, "type": t.type,
        "amount": f(t.amount), "units": round(float(t.units), 4), "nav": round(float(t.nav), 4), "source": t.source,
    }


def scoped_sips(scope: Scope):
    q = select(Sip).where(Sip.firm_id == scope.firm_id)
    if scope.client_ids is not None:
        q = q.where(Sip.client_id.in_(scope.client_ids))
    return q


def month_ends(months: int, today: date | None = None) -> list[date]:
    """Last day of each of the past `months` months, then today."""
    today = today or date.today()
    out, y, m = [], today.year, today.month
    for _ in range(months):
        first = date(y, m, 1)
        out.append(first - timedelta(days=1))
        y, m = (y - 1, 12) if m == 1 else (y, m - 1)
    return sorted(out) + [today]


def aum_history(db: Session, scope: Scope, months: int = 12) -> list[dict]:
    """AUM, and net money in, at each month end: units held then x NAV then."""
    txns = list(db.scalars(scoped_transactions(scope)))
    points = month_ends(months)
    scheme_ids = list({t.scheme_id for t in txns})
    series: dict[int, tuple[list[date], list[Decimal]]] = defaultdict(lambda: ([], []))
    if scheme_ids:
        for sid, d, nav in db.execute(
            select(NavHistory.scheme_id, NavHistory.date, NavHistory.nav)
            .where(NavHistory.scheme_id.in_(scheme_ids), NavHistory.date >= points[0] - timedelta(days=15))
            .order_by(NavHistory.scheme_id, NavHistory.date)
        ):
            series[sid][0].append(d)
            series[sid][1].append(nav)
    units: dict[int, Decimal] = defaultdict(Decimal)
    last_nav: dict[int, Decimal] = {}
    out, i, prev = [], 0, points[0]
    for n, point in enumerate(points):
        inflow = outflow = Decimal(0)
        while i < len(txns) and txns[i].date <= point:
            t = txns[i]
            if t.type in TXN_IN:
                units[t.scheme_id] += t.units
                if n and t.date > prev and t.type in ("purchase", "sip"):
                    inflow += t.amount
            elif t.type in TXN_OUT:
                units[t.scheme_id] -= t.units
                if n and t.date > prev and t.type in ("redemption", "swp"):
                    outflow += t.amount
            last_nav[t.scheme_id] = t.nav
            i += 1
        aum = Decimal(0)
        for sid, u in units.items():
            if u <= 0:
                continue
            dates, navs = series[sid]
            k = bisect.bisect_right(dates, point)
            aum += u * (navs[k - 1] if k else last_nav.get(sid, Decimal(0)))
        out.append({"date": point, "aum": f(aum), "inflow": f(inflow), "outflow": f(outflow), "net": f(inflow - outflow)})
        prev = point
    return out
