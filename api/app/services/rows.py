"""JSON rows shared by routers, plus monthly AUM history."""

from __future__ import annotations

from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..deps import Scope
from ..models import TXN_IN, TXN_OUT, Amc, Client, Folio, Scheme, Sip, Transaction
from . import nav_lookup
from .portfolio import UNIT_TOLERANCE, Book, DataGap, Holding, scoped_transactions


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
        "folio_id": h.folio_id, "folio_no": folio.folio_no, "held_via": folio.held_via,
        "platform": folio.platform if folio.held_via == "external" else None,
        "scheme_id": s.id, "scheme": s.name, "amc_id": s.amc_id, "amc": amcs.get(s.amc_id),
        "category": s.category, "sub_category": s.sub_category, "is_elss": s.is_elss,
        "units": round(float(h.units), 4), "avg_cost": f(h.cost / h.units) if h.units > 0 else None,
        "cost": f(h.cost), "nav": round(float(h.nav), 4), "nav_date": h.nav_date,
        "value": f(h.value), "gain": f(h.gain), "abs_return": f(h.abs_return), "xirr": h.xirr(book.as_on),
        "dividends": f(h.dividends), "first_date": h.first_date,
        # valued at a NAV that is missing or old for the date; its history has been asked for
        "provisional": h.provisional, "nav_source": h.nav_source,
    }


def gap_row(g: DataGap, schemes: dict[int, Scheme], folios: dict[int, Folio], clients: dict[int, dict]) -> dict:
    """A data gap as JSON: what the transactions on file cannot explain, in plain words."""
    scheme = schemes.get(g.scheme_id)
    folio = folios.get(g.folio_id)
    name = scheme.name if scheme else "a fund"
    return {
        "kind": g.kind, "client_id": g.client_id, "client": clients.get(g.client_id, {}).get("name"),
        "folio_id": g.folio_id, "folio_no": folio.folio_no if folio else None, "scheme_id": g.scheme_id,
        "scheme": scheme.name if scheme else None, "date": g.date, "units": round(float(g.units), 4),
        "transaction_id": g.txn_id, "type": g.type,
        "message": (f"A {g.type.replace('_', ' ') or 'sale'} of {name} on {g.date:%d %b %Y} took {g.units:.4f} more units "
                    "than the transactions on file add up to. An earlier purchase is probably missing."),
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
    if scope.arn_id is not None:
        q = q.join(Client, Client.id == Sip.client_id).where(Client.arn_id == scope.arn_id)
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


def aum_history(db: Session, scope: Scope, months: int = 12, today: date | None = None) -> list[dict]:
    """AUM, and net money in, at each month end: units held then x NAV then (from nav_history, the
    nearest NAV on or before the day). A point valued without a good NAV for some scheme is marked
    provisional, and that scheme's history is asked for."""
    txns = list(db.scalars(scoped_transactions(scope)))
    points = month_ends(months, today)
    scheme_ids = list({t.scheme_id for t in txns})
    navs = nav_lookup.series(db, scheme_ids, points[0], points[-1])
    # today's point is valued at the scheme's latest NAV, exactly as build_book does
    latest = dict(db.execute(select(Scheme.id, Scheme.nav).where(Scheme.id.in_(scheme_ids))).all()) if scheme_ids else {}
    units: dict[int, Decimal] = defaultdict(Decimal)
    last_nav: dict[int, tuple[Decimal, date]] = {}
    missing: set[int] = set()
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
            if t.nav and t.type not in ("bonus", "switch_in", "switch_out"):
                last_nav[t.scheme_id] = (t.nav, t.date)
            i += 1
        aum = Decimal(0)
        provisional: list[int] = []
        for sid, u in units.items():
            if u <= UNIT_TOLERANCE:
                continue
            if n == len(points) - 1 and latest.get(sid) is not None:
                aum += u * latest[sid]
                continue
            found = navs[sid].on(point) if sid in navs else None
            if found and nav_lookup.is_fresh(found[1], point):
                aum += u * found[0]
                continue
            known = [x for x in (found, last_nav.get(sid)) if x is not None]
            aum += u * (max(known, key=lambda x: x[1])[0] if known else Decimal(0))
            provisional.append(sid)
        missing.update(provisional)
        out.append({"date": point, "aum": f(aum), "inflow": f(inflow), "outflow": f(outflow), "net": f(inflow - outflow),
                    "provisional": bool(provisional)})
        prev = point
    if missing:
        nav_lookup.request_backfill(db, missing, "aum_history")
    return out
