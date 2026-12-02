"""Portfolio maths every report rests on: FIFO lots, realised gains, XIRR.

`build_book(db, scope)` reads the transactions a Scope covers and returns a Book:
  book.holdings  – one Holding per (folio, scheme) that ever had units
  book.realised  – one Realised row per lot (or part of a lot) sold

  book.data_gaps – what the transactions on file cannot explain (a sale of more units than held)

Money:
  - A purchase costs the amount paid (stamp duty included; registrar rows already fold it into the
    amount, a row from elsewhere that carries stamp_duty separately has it added).
  - A sale brings in the amount paid out (after exit load), shared over the lots it takes, not
    units x NAV.
  - Rows that were reversed, undo another row or were replaced never count.
  - A scheme merger (both halves on file) is not a sale: the new scheme takes over the old scheme's
    lots with their purchase dates and cost, and the old holding's cash flows (apply_with_mergers).
    So cost, gain, XIRR, ELSS lock-ins and the tax book (services/tax) agree, whatever amount the
    merger rows carry (a CAS prints the market value, the registrar import carries the cost over).

Values on a past date use the NAV on that date from nav_history, or the nearest one before it
(services/nav_lookup.py). When that NAV is missing or old, the holding and the book are marked
provisional and the scheme's history is asked for.

Short or long term comes from services/tax_rules.py (the rules for the date of sale). A working
report, not tax advice.
"""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from ..deps import Scope
from ..models import TXN_IN, TXN_OUT, Folio, Scheme, Transaction
from . import nav_lookup, tax_rules

ZERO = Decimal(0)
DEBT_CUTOFF = tax_rules.SPECIFIED_FROM
UNIT_TOLERANCE = Decimal("0.001")
LIVE_STATUSES = (None, "ok")
NOT_COUNTED = ("reversal", "reversed", "replaced")  # types of rows that never count (see services/rta/transactions)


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
    tax_class: str = ""  # equity | specified_mf | other (tax_rules, for the date of sale)

    @property
    def gain(self) -> Decimal:
        return self.proceeds - self.cost


@dataclass
class DataGap:
    """Something the transactions on file cannot explain."""

    kind: str  # oversold: a sale of more units than the folio held
    client_id: int
    folio_id: int
    scheme_id: int
    date: date
    units: Decimal  # units the sale took that no purchase on file explains
    txn_id: int | None = None
    type: str = ""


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
    nav_source: str = ""  # latest | history | transaction | none
    provisional: bool = False  # valued at a NAV that is missing or old for the date
    last_txn_nav: Decimal | None = None  # NAV of the latest row with a market price, as a fallback
    last_txn_nav_date: date | None = None
    gaps: list[DataGap] = field(default_factory=list)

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
    missing_navs: list[int] = field(default_factory=list)  # schemes valued without a good NAV for as_on
    merger_notes: list[str] = field(default_factory=list)  # scheme merger halves that could not be matched

    @property
    def provisional(self) -> bool:
        """Some holding still held is valued at a NAV that is missing or old for the date."""
        return any(h.provisional for h in self.open)

    @property
    def data_gaps(self) -> list[DataGap]:
        return [g for h in self.holdings for g in h.gaps]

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
    """Long term under the rules for the date of sale (services/tax_rules.py)."""
    return tax_rules.scheme_term(scheme, buy, sell) == "long"


def counts(t: Transaction) -> bool:
    """The row is live: not reversed, not a reversal, not replaced."""
    return getattr(t, "rta_status", None) in LIVE_STATUSES and t.type not in NOT_COUNTED


def purchase_cost(t: Transaction) -> Decimal:
    """What the units of an incoming row cost: the amount paid, stamp duty included."""
    if t.type == "bonus":
        return ZERO
    stamp = getattr(t, "stamp_duty", None) or ZERO
    if getattr(t, "source", None) == "rta":
        stamp = ZERO  # the registrar import already added it to the amount
    base = t.amount if t.amount and t.amount > 0 else t.units * t.nav
    return base + stamp


def sale_proceeds(t: Transaction, units: Decimal) -> Decimal:
    """The part of what a sale paid out that `units` of it brought in."""
    if t.amount and t.amount > 0 and t.units:
        return t.amount * units / t.units
    return units * t.nav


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


class _Ledger:
    """The FIFO queues of a book, one row at a time (rows sorted by date)."""

    def __init__(self, schemes: dict[int, Scheme]):
        self.schemes = schemes
        self.holdings: dict[tuple[int, int], Holding] = {}
        self.realised: list[Realised] = []

    def holding(self, t) -> Holding:
        h = self.holdings.get((t.folio_id, t.scheme_id))
        if h is None:
            h = self.holdings[(t.folio_id, t.scheme_id)] = Holding(t.client_id, t.folio_id, t.scheme_id)
        h.first_date = h.first_date or t.date
        h.last_date = t.date
        return h

    def take(self, h: Holding, t, units: Decimal) -> tuple[list[tuple[Lot, Decimal]], Decimal]:
        """Take `units` out of the holding's oldest lots: [(lot, units taken)], and what no lot covered
        (recorded on the holding's gaps)."""
        taken: list[tuple[Lot, Decimal]] = []
        left = units
        while left > 0 and h.lots:
            lot = h.lots[0]
            part = min(lot.units, left)
            taken.append((lot, part))
            lot.units -= part
            left -= part
            if lot.units <= Decimal("0.0001"):
                h.lots.pop(0)
        if left > UNIT_TOLERANCE:
            h.gaps.append(DataGap("oversold", t.client_id, t.folio_id, t.scheme_id, t.date, left,
                                  getattr(t, "id", None), t.type))
        return taken, left

    def apply(self, t, realise: bool = True) -> None:
        """One live row. realise=False: units that go out leave no Realised row (a merger's switch out
        whose other half is not in the book)."""
        h = self.holding(t)
        if t.nav and t.nav > 0 and t.type in ("purchase", "sip", "redemption", "swp", "dividend_reinvest"):
            h.last_txn_nav, h.last_txn_nav_date = t.nav, t.date
        if t.type in TXN_IN:
            cost = purchase_cost(t)
            h.lots.append(Lot(t.date, t.units, cost / t.units if t.units else ZERO, t.type))
            if t.type not in ("dividend_reinvest", "bonus"):
                h.invested_total += cost
                h.cashflows.append((t.date, -float(cost)))
        elif t.type in TXN_OUT:
            h.redeemed_total += t.amount
            h.cashflows.append((t.date, float(t.amount)))
            taken, _ = self.take(h, t, t.units)
            if not realise:
                return
            scheme = self.schemes[t.scheme_id]
            tax_class = tax_rules.scheme_tax_class(scheme, t.date)
            listed = tax_rules.is_listed(scheme)
            for lot, part in taken:
                self.realised.append(
                    Realised(
                        t.client_id, t.folio_id, t.scheme_id, lot.date, t.date, part,
                        cost=part * lot.nav, proceeds=sale_proceeds(t, part),
                        term=tax_rules.term(tax_class, lot.date, t.date, listed), tax_class=tax_class,
                    )
                )
        elif t.type == "dividend_payout":
            h.dividends += t.amount
            h.cashflows.append((t.date, float(t.amount)))

    def merge(self, out, into, merged_from: dict, fmv_before: date | None) -> str | None:
        """A scheme merger: no sale. The old scheme's lots move to the new scheme with their own purchase
        dates and cost, converted at the merger ratio, and the old holding's money in and out moves with
        them (its share, when only part of it merged), so cost, gain, XIRR and lock-ins run from the
        first purchase. Returns a note when units had no purchase on file."""
        old = self.holding(out)
        held = old.units
        share = min(out.units / held, Decimal(1)) if held > 0 else ZERO
        taken, left = self.take(old, out, out.units)
        new = self.holding(into)
        if old.first_date and old.first_date < new.first_date:
            new.first_date = old.first_date
        new.last_date = into.date
        if share:
            f = float(share)
            new.cashflows.extend((d, a * f) for d, a in old.cashflows)
            old.cashflows = [] if share == 1 else [(d, a * (1 - f)) for d, a in old.cashflows]
            for name in ("invested_total", "redeemed_total", "dividends"):
                part = getattr(old, name) * share
                setattr(old, name, getattr(old, name) - part)
                setattr(new, name, getattr(new, name) + part)
        per_new = into.units / out.units if out.units else ZERO  # new units for each old unit
        carried = ZERO
        for lot, part in taken:
            units, cost = part * per_new, part * lot.nav
            carried += cost
            new.lots.append(Lot(lot.date, units, cost / units if units else ZERO, lot.type))
            if fmv_before is not None and lot.date <= fmv_before and per_new:
                prev = merged_from.get((out.folio_id, out.scheme_id, lot.date))
                factor = 1 / per_new  # old units in one new unit
                merged_from[(into.folio_id, into.scheme_id, lot.date)] = (prev[0], prev[1] * factor) if prev else (out.scheme_id, factor)
        if left <= UNIT_TOLERANCE:
            return None
        # history before the file is missing: the rest at what the merger row carried, dated the merger day
        rest_cost = max((into.amount or ZERO) - carried, ZERO) if into.amount else left * (out.nav or ZERO)
        units = left * per_new
        new.lots.append(Lot(into.date, units, rest_cost / units if units else ZERO, "switch_in"))
        new.invested_total += rest_cost
        new.cashflows.append((into.date, -float(rest_cost)))
        return f"{left:.3f} units had no purchase on file, so they count as bought on the merger day."


def apply_transactions(txns: list[Transaction], schemes: dict[int, Scheme]) -> tuple[list[Holding], list[Realised]]:
    """Plain FIFO over transactions already sorted by date, every switch a sale. Pure: no database.
    A sale of more units than are held is recorded on the holding's `gaps`. build_book uses
    apply_with_mergers, which does not sell on a scheme merger."""
    ledger = _Ledger(schemes)
    for t in txns:
        if counts(t):
            ledger.apply(t)
    return list(ledger.holdings.values()), ledger.realised


# ---------------------------------------------------------------- scheme mergers are not sales

MERGER_OUT_CODES = ("SOM", "TRMO")  # CAMS TRXNTYPE / KFintech TRFLAG of a merger's switch out
MERGER_IN_CODES = ("SIM", "TRMI")


def merger_side(t) -> str | None:
    """"out" or "in" when the row is one half of a scheme merger, by the registrar's code kept in raw_type
    (CAMS "SOM" / "SIM", KFintech "TRMO:..." / "TRMI:...", or a statement type naming a merger)."""
    if t.type not in ("switch_out", "switch_in"):
        return None
    raw = (getattr(t, "raw_type", None) or "").upper()
    if not raw:
        return None
    side = "out" if t.type == "switch_out" else "in"
    if "MERGER" in raw:
        return side
    codes = MERGER_OUT_CODES if side == "out" else MERGER_IN_CODES
    parts = [p for p in re.split(r"[^A-Z]+", raw) if p]
    return side if any(p.startswith(c) for p in parts for c in codes) else None


def pair_mergers(txns: list) -> list[tuple]:
    """Each merger switch out with its switch in: the same investor on the same day, the same folio and the
    closest amount (the registrar import carries the old scheme's cost over) first."""
    ins = [t for t in txns if merger_side(t) == "in"]
    used: set[int] = set()
    pairs = []
    for out in (t for t in txns if merger_side(t) == "out"):
        candidates = [t for t in ins if id(t) not in used and t.client_id == out.client_id and t.date == out.date
                      and t.scheme_id != out.scheme_id]
        if not candidates:
            continue
        found = min(candidates, key=lambda t: (t.folio_id != out.folio_id, abs((t.amount or 0) - (out.amount or 0)),
                                                getattr(t, "id", 0) or 0))
        used.add(id(found))
        pairs.append((out, found))
    return pairs


def apply_with_mergers(txns: list, schemes: dict[int, Scheme], fmv_before: date | None = None
                       ) -> tuple[list[Holding], list[Realised], dict[tuple[int, int, date], tuple[int, Decimal]], list[str]]:
    """apply_transactions with scheme mergers treated as the tax law does (section 47(xviii)): no sale out
    of the old scheme, and the new scheme holds the old scheme's lots with their own purchase dates and
    cost (Ledger.merge). Merged units join the new scheme's queue on the day of the merger.

    Returns (holdings, realised, merged_from, notes). With fmv_before, merged_from maps (folio, new scheme,
    purchase day) of a merged lot bought on or before that day to (the scheme it was bought in, old units
    per new unit), for its fair market value (services/tax). txns must be sorted the way build_book sorts them."""
    live = [t for t in txns if counts(t)]
    halves: dict[int, tuple] = {}
    for pair in pair_mergers(live):
        halves[id(pair[0])] = halves[id(pair[1])] = pair
    ledger = _Ledger(schemes)
    merged_from: dict[tuple[int, int, date], tuple[int, Decimal]] = {}
    notes: list[str] = []
    done: set[int] = set()

    def name(sid: int) -> str:
        s = schemes.get(sid)
        return s.name if s is not None else f"scheme {sid}"

    for t in live:
        pair = halves.get(id(t))
        if pair is not None:
            out, into = pair
            if id(out) in done:  # the other half, already merged
                continue
            done.add(id(out))
            if note := ledger.merge(out, into, merged_from, fmv_before):
                notes.append(f"Merger of {name(out.scheme_id)} into {name(into.scheme_id)} on {into.date:%d %b %Y}: {note}")
            continue
        side = merger_side(t)
        if side == "out":
            notes.append(f"Merger out of {name(t.scheme_id)} on {t.date:%d %b %Y} has no matching merger in: "
                         "the units left with no gain counted, and the new scheme is not in this book.")
            ledger.apply(t, realise=False)
            continue
        if side == "in":
            notes.append(f"Merger into {name(t.scheme_id)} on {t.date:%d %b %Y} has no matching merger out: "
                         "its units count as bought on the merger day.")
        ledger.apply(t)
    return list(ledger.holdings.values()), ledger.realised, merged_from, notes


def scoped_transactions(scope: Scope, as_on: date | None = None):
    """SELECT of the transactions a scope covers, oldest first."""
    q = select(Transaction).where(
        Transaction.firm_id == scope.firm_id,
        # registrar rows that were reversed, undo another row or were replaced never count
        or_(Transaction.rta_status.is_(None), Transaction.rta_status == "ok"),
        Transaction.type.not_in(NOT_COUNTED),
    )
    if scope.client_ids is not None:
        q = q.where(Transaction.client_id.in_(scope.client_ids))
    if scope.arn_id is not None or scope.held != "all":
        q = q.join(Folio, Folio.id == Transaction.folio_id)
        if scope.arn_id is not None:
            q = q.where(Folio.arn_id == scope.arn_id)
        if scope.held != "all":
            q = q.where(Folio.held_via == scope.held)
    if as_on is not None:
        q = q.where(Transaction.date <= as_on)
    return q.order_by(Transaction.date, Transaction.id)


def navs_as_on(db: Session, scheme_ids: list[int], as_on: date) -> dict[int, tuple[Decimal, date]]:
    """Latest NAV on or before a date, per scheme."""
    return nav_lookup.navs_on(db, scheme_ids, as_on)


def value_holdings(db: Session, holdings: list[Holding], schemes: dict[int, Scheme], as_on: date | None,
                   today: date | None = None) -> list[int]:
    """Set each holding's NAV for `as_on` (today when None) and say which schemes lacked a good one.

    Today: the scheme's latest NAV. A past date: that day's NAV from history, or the nearest before
    it. With no NAV, or one more than VALUATION_STALE_NAV_DAYS old, the holding is provisional and
    valued at the most recent price known (a transaction's NAV, an older NAV)."""
    today = today or date.today()
    past = as_on is not None and as_on < today
    day = as_on if past else today
    need_history = [h.scheme_id for h in holdings if past or schemes[h.scheme_id].nav is None]
    hist = nav_lookup.navs_on(db, need_history, day) if need_history else {}
    missing: set[int] = set()
    for h in holdings:
        s = schemes[h.scheme_id]
        if not past and s.nav is not None:
            h.nav, h.nav_date, h.nav_source = s.nav, s.nav_date, "latest"
            continue
        found = hist.get(h.scheme_id)
        if found and nav_lookup.is_fresh(found[1], day):
            h.nav, h.nav_date = found
            h.nav_source = "history"
            continue
        # missing or old: the most recent price we know, and say so
        options = []
        if found:
            options.append((found[1], found[0], "history"))
        if h.last_txn_nav is not None and h.last_txn_nav_date is not None and h.last_txn_nav_date <= day:
            options.append((h.last_txn_nav_date, h.last_txn_nav, "transaction"))
        if options:
            h.nav_date, h.nav, h.nav_source = max(options, key=lambda o: o[0])
        elif s.nav is not None:  # nothing on or before the date: today's NAV is the only one there is
            h.nav, h.nav_date, h.nav_source = s.nav, s.nav_date, "latest"
        elif h.lots:
            h.nav, h.nav_date, h.nav_source = h.lots[-1].nav, h.lots[-1].date, "transaction"
        else:
            h.nav_source = "none"
        h.provisional = True
        if h.units > UNIT_TOLERANCE:
            missing.add(h.scheme_id)
    return sorted(missing)


def build_book(db: Session, scope: Scope, as_on: date | None = None) -> Book:
    today = date.today()
    txns = list(db.scalars(scoped_transactions(scope, as_on)))
    scheme_ids = list({t.scheme_id for t in txns})
    schemes = {s.id: s for s in db.scalars(select(Scheme).where(Scheme.id.in_(scheme_ids)))} if scheme_ids else {}
    folio_ids = list({t.folio_id for t in txns})
    folios = {f.id: f for f in db.scalars(select(Folio).where(Folio.id.in_(folio_ids)))} if folio_ids else {}
    holdings, realised, _, notes = apply_with_mergers(txns, schemes)
    missing = value_holdings(db, holdings, schemes, as_on, today)
    if missing:
        nav_lookup.request_backfill(db, missing, "valuation")
    return Book(as_on or today, holdings, realised, schemes, folios, missing, merger_notes=notes)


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
