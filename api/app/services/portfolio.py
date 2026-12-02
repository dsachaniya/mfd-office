"""Portfolio maths every report rests on: FIFO lots, realised gains, XIRR.

`build_book(db, scope)` reads the transactions a Scope covers and returns a Book:
  book.holdings  – one Holding per (folio, scheme) that ever had units
  book.realised  – one Realised row per lot (or part of a lot) sold

Tax term is a simplification of the Indian rules, good for a working report but
not tax advice:
  - Equity and ELSS: long term when held more than 12 months.
  - Everything else: units bought on or after 1 Apr 2023 are always short term
    (taxed at slab); older units are long term when held more than 24 months.
  Hybrid funds are treated as equity-oriented.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..deps import Scope
from ..models import TXN_IN, TXN_OUT, Folio, NavHistory, Scheme, Transaction

ZERO = Decimal(0)
DEBT_CUTOFF = date(2023, 4, 1)


@dataclass
class Lot:
    date: date
    units: Decimal  # units still held from this purchase
    nav: Decimal  # cost per unit
    type: str = "purchase"

    @property
    def cost(self) -> Decimal:
        return self.units * self.nav


@dataclass
class Realised:
    client_id: int
    folio_id: int
    scheme_id: int
    buy_date: date
    sell_date: date
    units: Decimal
    cost: Decimal
    proceeds: Decimal
    term: str  # short | long

    @property
    def gain(self) -> Decimal:
        return self.proceeds - self.cost


@dataclass
class Holding:
    client_id: int
    folio_id: int
    scheme_id: int
    lots: list[Lot] = field(default_factory=list)
    cashflows: list[tuple[date, float]] = field(default_factory=list)  # money out is negative
    invested_total: Decimal = ZERO  # every rupee ever put in
    redeemed_total: Decimal = ZERO
    dividends: Decimal = ZERO
    first_date: date | None = None
    last_date: date | None = None
    nav: Decimal = ZERO
    nav_date: date | None = None

    @property
    def units(self) -> Decimal:
        return sum((lot.units for lot in self.lots), ZERO)

    @property
    def cost(self) -> Decimal:
        """Cost of the units still held."""
        return sum((lot.cost for lot in self.lots), ZERO)

    @property
    def value(self) -> Decimal:
        return self.units * self.nav

    @property
    def gain(self) -> Decimal:
        return self.value - self.cost

    @property
    def abs_return(self) -> float | None:
        return float(self.gain / self.cost * 100) if self.cost > 0 else None

    def xirr(self, as_on: date) -> float | None:
        flows = list(self.cashflows)
        if self.value > 0:
            flows.append((as_on, float(self.value)))
        return xirr(flows)


@dataclass
class Book:
    as_on: date
    holdings: list[Holding]
    realised: list[Realised]
    schemes: dict[int, Scheme]
    folios: dict[int, Folio]

    @property
    def open(self) -> list[Holding]:
        """Holdings that still have units."""
        return [h for h in self.holdings if h.units > Decimal("0.001")]

    def xirr(self, holdings: list[Holding] | None = None) -> float | None:
        flows: list[tuple[date, float]] = []
        value = 0.0
        for h in holdings if holdings is not None else self.holdings:
            flows.extend(h.cashflows)
            value += float(h.value)
        if value > 0:
            flows.append((self.as_on, value))
        return xirr(flows)


def is_long_term(scheme: Scheme, buy: date, sell: date) -> bool:
    days = (sell - buy).days
    if scheme.category in ("Equity", "Hybrid") or scheme.is_elss:
        return days > 365
    if buy >= DEBT_CUTOFF:
        return False
    return days > 730


def xirr(flows: list[tuple[date, float]]) -> float | None:
    """Annualised return (%) of dated cash flows; None when it cannot be found."""
    flows = [f for f in flows if f[1]]
    if len(flows) < 2 or not (any(a < 0 for _, a in flows) and any(a > 0 for _, a in flows)):
        return None
    t0 = min(d for d, _ in flows)
    if max(d for d, _ in flows) == t0:
        return None
    years = [((d - t0).days / 365.0, a) for d, a in flows]

    def npv(rate: float) -> float:
        return sum(a / (1 + rate) ** t for t, a in years)

    lo, hi = -0.9999, 10.0
    f_lo, f_hi = npv(lo), npv(hi)
    if f_lo * f_hi > 0:
        return None
    for _ in range(100):
        mid = (lo + hi) / 2
        f_mid = npv(mid)
        if abs(f_mid) < 1e-6:
            break
        if f_lo * f_mid < 0:
            hi = mid
        else:
            lo, f_lo = mid, f_mid
    return round((lo + hi) / 2 * 100, 2)


def apply_transactions(txns: list[Transaction], schemes: dict[int, Scheme]) -> tuple[list[Holding], list[Realised]]:
    """FIFO over transactions already sorted by date. Pure: no database."""
    holdings: dict[tuple[int, int], Holding] = {}
    realised: list[Realised] = []
    for t in txns:
        h = holdings.get((t.folio_id, t.scheme_id))
        if h is None:
            h = holdings[(t.folio_id, t.scheme_id)] = Holding(t.client_id, t.folio_id, t.scheme_id)
        h.first_date = h.first_date or t.date
        h.last_date = t.date
        if t.type in TXN_IN:
            h.lots.append(Lot(t.date, t.units, t.nav if t.type != "bonus" else ZERO, t.type))
            if t.type not in ("dividend_reinvest", "bonus"):
                h.invested_total += t.amount
                h.cashflows.append((t.date, -float(t.amount)))
        elif t.type in TXN_OUT:
            h.redeemed_total += t.amount
            h.cashflows.append((t.date, float(t.amount)))
            left = t.units
            while left > 0 and h.lots:
                lot = h.lots[0]
                take = min(lot.units, left)
                realised.append(
                    Realised(
                        t.client_id, t.folio_id, t.scheme_id, lot.date, t.date, take,
                        cost=take * lot.nav, proceeds=take * t.nav,
                        term="long" if is_long_term(schemes[t.scheme_id], lot.date, t.date) else "short",
                    )
                )
                lot.units -= take
                left -= take
                if lot.units <= Decimal("0.0001"):
                    h.lots.pop(0)
        elif t.type == "dividend_payout":
            h.dividends += t.amount
            h.cashflows.append((t.date, float(t.amount)))
    return list(holdings.values()), realised


def scoped_transactions(scope: Scope, as_on: date | None = None):
    """SELECT of the transactions a scope covers, oldest first."""
    q = select(Transaction).where(Transaction.firm_id == scope.firm_id)
    if scope.client_ids is not None:
        q = q.where(Transaction.client_id.in_(scope.client_ids))
    if scope.arn_id is not None:
        q = q.join(Folio, Folio.id == Transaction.folio_id).where(Folio.arn_id == scope.arn_id)
    if as_on is not None:
        q = q.where(Transaction.date <= as_on)
    return q.order_by(Transaction.date, Transaction.id)


def navs_as_on(db: Session, scheme_ids: list[int], as_on: date) -> dict[int, tuple[Decimal, date]]:
    """Latest NAV on or before a date, per scheme."""
    if not scheme_ids:
        return {}
    rows = db.execute(
        select(NavHistory.scheme_id, NavHistory.nav, NavHistory.date)
        .where(NavHistory.scheme_id.in_(scheme_ids), NavHistory.date <= as_on)
        .distinct(NavHistory.scheme_id)
        .order_by(NavHistory.scheme_id, NavHistory.date.desc())
    )
    return {sid: (nav, d) for sid, nav, d in rows}


def build_book(db: Session, scope: Scope, as_on: date | None = None) -> Book:
    today = date.today()
    txns = list(db.scalars(scoped_transactions(scope, as_on)))
    scheme_ids = list({t.scheme_id for t in txns})
    schemes = {s.id: s for s in db.scalars(select(Scheme).where(Scheme.id.in_(scheme_ids)))} if scheme_ids else {}
    folio_ids = list({t.folio_id for t in txns})
    folios = {f.id: f for f in db.scalars(select(Folio).where(Folio.id.in_(folio_ids)))} if folio_ids else {}
    holdings, realised = apply_transactions(txns, schemes)

    past = navs_as_on(db, scheme_ids, as_on) if as_on and as_on < today else {}
    for h in holdings:
        s = schemes[h.scheme_id]
        if h.scheme_id in past:
            h.nav, h.nav_date = past[h.scheme_id]
        elif s.nav is not None:
            h.nav, h.nav_date = s.nav, s.nav_date
        elif h.lots:
            h.nav, h.nav_date = h.lots[-1].nav, h.lots[-1].date
    return Book(as_on or today, holdings, realised, schemes, folios)


def financial_year(d: date) -> str:
    start = d.year if d.month >= 4 else d.year - 1
    return f"{start}-{str(start + 1)[2:]}"


def fy_bounds(fy: str) -> tuple[date, date]:
    start = int(fy.split("-")[0])
    return date(start, 4, 1), date(start + 1, 3, 31)


def allocation(book: Book) -> dict[str, Decimal]:
    out: dict[str, Decimal] = defaultdict(lambda: ZERO)
    for h in book.open:
        out[book.schemes[h.scheme_id].category] += h.value
    return dict(out)
