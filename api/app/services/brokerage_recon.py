"""Brokerage reconciliation: what the firm should have earned against what it was paid.

    period = make_period(db, firm_id, arn_id, start, end)
    recon = reconcile(db, firm_id, arn_id, period)      # expected, received and the difference
    lost = lost_brokerage(db, firm_id, arn_id, period)  # trail that went away
    lines = lines_to_check(db, firm_id, arn_id, period) # clawbacks, unpaid and forfeited lines

Expected trail
- For every folio and scheme the firm's book holds (folios bought through the firm, `held_via =
  "agent"`, transactions that were not reversed), the units held at the end of each day of the
  period are valued at that day's NAV (the last one published on or before it). That daily AUM
  times the trail rate in force that day (`rate_cards`, kind trail), divided by 365, summed over
  the days, is the trail the fund house should have paid. Days with no rate add nothing and are
  counted as not covered.
- A holding that left the firm by a change of broker (TOCOB, `broker_changes` direction "out")
  stops earning from that day; one that came back ("in") starts again. A move between two of the
  firm's own ARNs changes neither.
- Expected upfront counts real purchases and SIPs only, never the importer's OPEN lots (opening
  balances and holdings that came over by TICOB).
- Expected upfront is the amount of each purchase or SIP instalment in the period times the
  upfront rate in force on its date, where a card gives one.

Received
- From the brokerage lines read from the registrars' files (`brokerage_lines`): paid trail and
  upfront lines count as received, incentives are shown apart, clawbacks (stored negative) are
  shown apart, unpaid and forfeited lines are not received. A line is put against the holding with
  the same folio (compared by `folio_key`) and scheme, else the client's holding in that scheme;
  a line that fits no holding is shown on its own ("not in the book").
- A month with no lines at all falls back to the monthly `brokerage` records (seeded demo rows or
  older imports), matched by client and scheme. Each month says which it used.

Difference = received − expected, on holdings that have a rate; it is negative when the firm was
paid less than its rate cards say. Trail paid a month in arrears for a holding that has since been
redeemed or moved out lands in a month with no AUM; it still counts once the holding was rated in
an earlier month of the period. Yield is brokerage ÷ average AUM, as a per cent a year.

Lost brokerage
- Holdings moved to another distributor (TOCOB) in the period: the value moved times the trail
  rate is the trail lost a year; the part of it that falls inside the period is shown too.
- Redemptions and SWPs in the period: the amount taken out times the trail rate.
- ARN changes: folios of the firm whose registrar record now shows a broker code that is not one
  of the firm's ARNs and no change of broker (in either direction) explains it: the folio's value
  today times the rate.
"""

from __future__ import annotations

import bisect
import csv
import io
import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from ..deps import Scope
from ..model_parts.broker_changes import BrokerChange
from ..model_parts.brokerage_files import BrokerageLine
from ..model_parts.rate_cards import RATE_KINDS, RateCard
from ..models import TXN_IN, TXN_OUT, Amc, Arn, Brokerage, Client, Folio, NavHistory, Scheme, Transaction
from .portfolio import navs_as_on, scoped_transactions
from .rta.folio import folio_key

MAX_MONTHS = 36
UPFRONT_TYPES = ("purchase", "sip")
LOSS_TXN_TYPES = ("redemption", "swp")
TOLERANCE_PCT = 2.0  # a difference within 2 % of the expected amount (or ₹1) is shown as matching


class ReconError(ValueError):
    pass


def money(x) -> float | None:
    return None if x is None else round(float(x), 2)


def month_start(d: date) -> date:
    return d.replace(day=1)


def add_months(d: date, n: int) -> date:
    y, m = divmod(d.month - 1 + n, 12)
    return date(d.year + y, m + 1, 1)


def month_end(d: date) -> date:
    return add_months(month_start(d), 1) - timedelta(days=1)


# ---------------------------------------------------------------- the period

@dataclass
class Period:
    start: date  # first day
    end: date  # last day (never after today)
    months: list[date]

    @property
    def days(self) -> int:
        return (self.end - self.start).days + 1

    def month_days(self, m: date) -> int:
        return (min(month_end(m), self.end) - max(m, self.start)).days + 1

    def as_dict(self) -> dict:
        return {"start": self.start, "end": self.end, "days": self.days, "months": self.months}


def latest_received_month(db: Session, firm_id: int, arn_id: int | None) -> date | None:
    q1 = select(func.max(BrokerageLine.month)).where(BrokerageLine.firm_id == firm_id)
    q2 = select(func.max(Brokerage.month)).where(Brokerage.firm_id == firm_id)
    if arn_id is not None:
        q1 = q1.where(BrokerageLine.arn_id == arn_id)
        q2 = q2.where(Brokerage.arn_id == arn_id)
    found = [d for d in (db.scalar(q1), db.scalar(q2)) if d is not None]
    return max(found) if found else None


def make_period(db: Session, firm_id: int, arn_id: int | None, start: date | None, end: date | None,
                today: date | None = None) -> Period:
    """`start` and `end` are months (any day in them). Without them: the twelve months up to the
    latest month brokerage was received for, or up to last month."""
    today = today or date.today()
    if end is None:
        end_m = latest_received_month(db, firm_id, arn_id) or add_months(month_start(today), -1)
    else:
        end_m = month_start(end)
    start_m = month_start(start) if start is not None else add_months(end_m, -11)
    if start_m > end_m:
        raise ReconError("The first month must come before the last.")
    if start_m > today:
        raise ReconError("The period has not started yet.")
    months = []
    m = start_m
    while m <= end_m:
        months.append(m)
        m = add_months(m, 1)
    if len(months) > MAX_MONTHS:
        raise ReconError(f"Choose at most {MAX_MONTHS} months.")
    months = [m for m in months if m <= today]
    return Period(start_m, min(month_end(end_m), today), months)


# ---------------------------------------------------------------- rate cards

@dataclass(frozen=True)
class SchemeInfo:
    id: int
    amc_id: int
    name: str
    category: str | None
    sub_category: str | None


def _norm(text: str | None) -> str:
    return re.sub(r"\s+", " ", (text or "").strip().lower())


def specificity(card: RateCard, s: SchemeInfo, arn_id: int | None) -> int | None:
    """How closely a card fits a scheme (higher wins), or None when it does not apply."""
    if card.arn_id is not None and card.arn_id != arn_id:
        return None
    score = 1 if card.arn_id is not None else 0
    if card.scheme_id is not None:
        return 100 + score if card.scheme_id == s.id else None
    if card.amc_id is not None:
        if card.amc_id != s.amc_id:
            return None
        score += 10
    if card.category:
        c = _norm(card.category)
        if c == _norm(s.sub_category):
            score += 5
        elif c == _norm(s.category):
            score += 3
        else:
            return None
    return score


class RateBook:
    """The trail or upfront rate (per cent) in force for a scheme, under an ARN, on a day."""

    def __init__(self, cards: list[RateCard], schemes: dict[int, SchemeInfo]):
        self.cards = cards
        self.schemes = schemes
        self._candidates: dict[tuple[int, int | None], list[RateCard]] = {}

    def candidates(self, scheme_id: int, arn_id: int | None) -> list[RateCard]:
        key = (scheme_id, arn_id)
        if key not in self._candidates:
            s = self.schemes.get(scheme_id)
            fits = []
            if s is not None:
                for c in self.cards:
                    score = specificity(c, s, arn_id)
                    if score is not None:
                        fits.append((score, c.effective_from, c.id, c))
            fits.sort(key=lambda x: (x[0], x[1], x[2]), reverse=True)
            self._candidates[key] = [c for *_, c in fits]
        return self._candidates[key]

    def card(self, scheme_id: int, arn_id: int | None, day: date) -> RateCard | None:
        for c in self.candidates(scheme_id, arn_id):
            if c.effective_from <= day and (c.effective_to is None or day <= c.effective_to):
                return c
        return None

    def rate(self, scheme_id: int, arn_id: int | None, day: date) -> float | None:
        c = self.card(scheme_id, arn_id, day)
        return float(c.rate) if c is not None else None


def load_cards(db: Session, firm_id: int, kind: str) -> list[RateCard]:
    return list(db.scalars(select(RateCard).where(RateCard.firm_id == firm_id, RateCard.kind == kind)))


def scheme_infos(db: Session, ids) -> dict[int, SchemeInfo]:
    ids = {i for i in ids if i is not None}
    if not ids:
        return {}
    rows = db.execute(select(Scheme.id, Scheme.amc_id, Scheme.name, Scheme.category, Scheme.sub_category)
                      .where(Scheme.id.in_(ids)))
    return {r.id: SchemeInfo(r.id, r.amc_id, r.name, r.category, r.sub_category) for r in rows}


# ---------------------------------------------------------------- the book over the period

@dataclass
class Position:
    folio_id: int
    scheme_id: int
    client_id: int
    arn_id: int | None
    start_units: float = 0.0
    changes: list[tuple[int, float]] = field(default_factory=list)  # (day index, units added)
    eligible_at_start: bool = True
    stops: list[tuple[int, bool]] = field(default_factory=list)  # (day index, earns from then on)
    buys: list[tuple[date, float]] = field(default_factory=list)  # purchases and SIPs inside the period
    units_by_date: list[tuple[date, float]] = field(default_factory=list)  # running units after each txn

    def units_on(self, day: date) -> float:
        k = bisect.bisect_right(self.units_by_date, (day, float("inf")))
        return self.units_by_date[k - 1][1] if k else 0.0


@dataclass
class Book:
    positions: dict[tuple[int, int], Position]
    folios: dict[int, Folio]
    schemes: dict[int, SchemeInfo]
    last_txn_nav: dict[int, float]


def load_book(db: Session, firm_id: int, arn_id: int | None, period: Period) -> Book:
    scope = Scope(firm_id, None, arn_id, "agent")
    txns = list(db.scalars(scoped_transactions(scope, period.end)))
    positions: dict[tuple[int, int], Position] = {}
    folio_ids = {t.folio_id for t in txns}
    folios = {f.id: f for f in db.scalars(select(Folio).where(Folio.id.in_(folio_ids)))} if folio_ids else {}
    last_nav: dict[int, float] = {}
    for t in txns:
        key = (t.folio_id, t.scheme_id)
        p = positions.get(key)
        if p is None:
            fo = folios[t.folio_id]
            p = positions[key] = Position(t.folio_id, t.scheme_id, t.client_id, fo.arn_id)
        delta = float(t.units) if t.type in TXN_IN else -float(t.units) if t.type in TXN_OUT else 0.0
        if delta:
            prev = p.units_by_date[-1][1] if p.units_by_date else 0.0
            p.units_by_date.append((t.date, prev + delta))
            if t.date < period.start:
                p.start_units += delta
            else:
                p.changes.append(((t.date - period.start).days, delta))
        if t.type in UPFRONT_TYPES and t.raw_type != "OPEN" and t.date >= period.start:
            # real purchases and SIP instalments only: the importer's OPEN lots stand in for missing
            # history or a holding that came over by TICOB, which earn no upfront brokerage
            p.buys.append((t.date, float(t.amount)))
        if t.nav:
            last_nav[t.scheme_id] = float(t.nav)
    schemes = scheme_infos(db, {k[1] for k in positions})
    book = Book(positions, folios, schemes, last_nav)
    _apply_broker_changes(db, firm_id, book, period)
    return book


def _folio_index(book: Book) -> dict[str, list[int]]:
    out: dict[str, list[int]] = defaultdict(list)
    for f in book.folios.values():
        out[folio_key(f.folio_no)].append(f.id)
    return out


def _change_positions(c: BrokerChange, book: Book, index: dict[str, list[int]]) -> list[Position]:
    folio_ids = [c.folio_id] if c.folio_id in book.folios else index.get(folio_key(c.folio_no), [])
    out = []
    for fid in folio_ids:
        for (pf, ps), p in book.positions.items():
            if pf == fid and (c.scheme_id is None or ps == c.scheme_id):
                out.append(p)
    return out


def _apply_broker_changes(db: Session, firm_id: int, book: Book, period: Period) -> None:
    """A holding moved away (TOCOB) earns nothing from that day; one moved back earns again."""
    changes = list(db.scalars(select(BrokerChange).where(BrokerChange.firm_id == firm_id, BrokerChange.date <= period.end)
                              .order_by(BrokerChange.date, BrokerChange.id)))
    if not changes:
        return
    firm_codes = firm_arn_keys(db, firm_id)
    index = _folio_index(book)
    for c in changes:
        if moved_within_firm(c, firm_codes):
            continue  # between the firm's own ARNs: still the firm's trail (as lost_brokerage treats it)
        earns = c.direction == "in"
        for p in _change_positions(c, book, index):
            if c.date < period.start:
                p.eligible_at_start = earns
            else:
                p.stops.append(((c.date - period.start).days, earns))


def daily_navs(db: Session, book: Book, period: Period) -> dict[int, list[float]]:
    """Each scheme's NAV on every day of the period: the last NAV published on or before the day."""
    ids = list(book.schemes)
    if not ids:
        return {}
    seed = {sid: float(nav) for sid, (nav, _d) in navs_as_on(db, ids, period.start - timedelta(days=1)).items()}
    series: dict[int, list[tuple[int, float]]] = defaultdict(list)
    for sid, d, nav in db.execute(
        select(NavHistory.scheme_id, NavHistory.date, NavHistory.nav)
        .where(NavHistory.scheme_id.in_(ids), NavHistory.date >= period.start, NavHistory.date <= period.end)
        .order_by(NavHistory.scheme_id, NavHistory.date)
    ):
        series[sid].append(((d - period.start).days, float(nav)))
    latest = dict(db.execute(select(Scheme.id, Scheme.nav).where(Scheme.id.in_(ids))).all())
    out = {}
    n = period.days
    for sid in ids:
        points = series.get(sid, [])
        current = seed.get(sid)
        if current is None:
            current = points[0][1] if points else book.last_txn_nav.get(sid) or float(latest.get(sid) or 0)
        values, k = [], 0
        for i in range(n):
            while k < len(points) and points[k][0] <= i:
                current = points[k][1]
                k += 1
            values.append(current)
        out[sid] = values
    return out


# ---------------------------------------------------------------- expected

@dataclass
class Acc:
    aum_days: float = 0.0  # rupee-days held (sum of daily AUM)
    covered_days: float = 0.0  # rupee-days with a trail rate
    expected_trail: float = 0.0
    expected_upfront: float = 0.0
    upfront_rate_found: bool = False
    received_trail: float = 0.0
    received_upfront: float = 0.0
    incentive: float = 0.0
    clawback: float = 0.0
    unpaid: float = 0.0
    forfeited: float = 0.0
    lines: int = 0

    def add(self, o: Acc) -> None:
        for k in ("aum_days", "covered_days", "expected_trail", "expected_upfront", "received_trail", "received_upfront",
                  "incentive", "clawback", "unpaid", "forfeited", "lines"):
            setattr(self, k, getattr(self, k) + getattr(o, k))
        self.upfront_rate_found = self.upfront_rate_found or o.upfront_rate_found


def expected(book: Book, period: Period, navs: dict[int, list[float]], trail: RateBook, upfront: RateBook
             ) -> dict[tuple[int, int], dict[date, Acc]]:
    """Expected trail and upfront per holding (folio, scheme) and month."""
    n = period.days
    days = [period.start + timedelta(days=i) for i in range(n)]
    month_of = [month_start(d) for d in days]
    month_cuts = [i for i in range(n) if days[i].day == 1 or i == 0]

    # prefix sums per scheme (AUM per unit) and per scheme+ARN (expected trail, covered AUM per unit)
    aum_prefix: dict[int, list[float]] = {}
    rate_prefix: dict[tuple[int, int | None], tuple[list[float], list[float]]] = {}

    def a_prefix(sid: int) -> list[float]:
        if sid not in aum_prefix:
            acc, out = 0.0, [0.0]
            for v in navs.get(sid, [0.0] * n):
                acc += v
                out.append(acc)
            aum_prefix[sid] = out
        return aum_prefix[sid]

    def r_prefix(sid: int, arn_id: int | None) -> tuple[list[float], list[float]]:
        key = (sid, arn_id)
        if key not in rate_prefix:
            nav = navs.get(sid, [0.0] * n)
            e, c, e_out, c_out = 0.0, 0.0, [0.0], [0.0]
            cands = trail.candidates(sid, arn_id)
            for i in range(n):
                r = trail.rate(sid, arn_id, days[i]) if cands else None
                if r is not None:
                    e += nav[i] * r / 36500.0
                    c += nav[i]
                e_out.append(e)
                c_out.append(c)
            rate_prefix[key] = (e_out, c_out)
        return rate_prefix[key]

    out: dict[tuple[int, int], dict[date, Acc]] = {}
    for key, p in book.positions.items():
        cuts = sorted(set(month_cuts) | {i for i, _ in p.changes} | {i for i, _ in p.stops} | {n})
        changes = sorted(p.changes)
        stops = sorted(p.stops)
        units, earns, ci, si = p.start_units, p.eligible_at_start, 0, 0
        A = a_prefix(p.scheme_id)
        E, C = r_prefix(p.scheme_id, p.arn_id)
        months: dict[date, Acc] = {}
        for a, b in zip(cuts, cuts[1:]):
            while ci < len(changes) and changes[ci][0] <= a:
                units += changes[ci][1]
                ci += 1
            while si < len(stops) and stops[si][0] <= a:
                earns = stops[si][1]
                si += 1
            u = units if earns and units > 1e-9 else 0.0
            if not u or a >= n:
                continue
            m = months.setdefault(month_of[a], Acc())
            m.aum_days += u * (A[b] - A[a])
            m.expected_trail += u * (E[b] - E[a])
            m.covered_days += u * (C[b] - C[a])
        for d, amount in p.buys:
            r = upfront.rate(p.scheme_id, p.arn_id, d)
            if r is not None:
                m = months.setdefault(month_start(d), Acc())
                m.expected_upfront += amount * r / 100.0
                m.upfront_rate_found = True
        if months:
            out[key] = months
    return out


# ---------------------------------------------------------------- received

@dataclass
class Unmatched:
    folio: str | None
    scheme_id: int | None
    scheme_name: str | None
    amc_id: int | None
    client_id: int | None
    investor: str | None


def received(db: Session, firm_id: int, arn_id: int | None, period: Period, book: Book
             ) -> tuple[dict[tuple, dict[date, Acc]], dict[tuple, Unmatched], dict[date, str]]:
    """Received brokerage per holding (or per unmatched folio and scheme) and month, and which
    source each month came from ("lines" | "monthly" | "none")."""
    by_folio: dict[tuple[str, int], tuple[int, int]] = {}
    by_client: dict[tuple[int, int], tuple[int, int]] = {}
    for key in sorted(book.positions):
        p = book.positions[key]
        fo = book.folios[p.folio_id]
        by_folio.setdefault((folio_key(fo.folio_no), p.scheme_id), key)
        by_client.setdefault((p.client_id, p.scheme_id), key)

    out: dict[tuple, dict[date, Acc]] = defaultdict(dict)
    unmatched: dict[tuple, Unmatched] = {}

    q = select(BrokerageLine).where(BrokerageLine.firm_id == firm_id, BrokerageLine.month >= period.start,
                                    BrokerageLine.month <= period.end)
    if arn_id is not None:
        q = q.where(BrokerageLine.arn_id == arn_id)
    line_months: set[date] = set()
    for ln in db.scalars(q):
        line_months.add(ln.month)
        key = None
        if ln.scheme_id is not None:
            key = by_folio.get((folio_key(ln.folio), ln.scheme_id)) if ln.folio else None
            if key is None and ln.client_id is not None:
                key = by_client.get((ln.client_id, ln.scheme_id))
        if key is None:
            key = ("x", folio_key(ln.folio) if ln.folio else "", ln.scheme_id or (ln.scheme_name or ln.scheme_code or "?"))
            if key not in unmatched:
                unmatched[key] = Unmatched(ln.folio, ln.scheme_id, ln.scheme_name, ln.amc_id, ln.client_id, ln.investor_name)
        acc = out[key].setdefault(ln.month, Acc())
        acc.lines += 1
        gross = float(ln.gross)
        if ln.status == "unpaid":
            acc.unpaid += gross
        elif ln.status == "forfeited":
            acc.forfeited += gross
        elif ln.type == "clawback":
            acc.clawback += gross
        elif ln.type == "trail":
            acc.received_trail += gross
        elif ln.type == "upfront":
            acc.received_upfront += gross
        else:
            acc.incentive += gross

    rest = [m for m in period.months if m not in line_months]
    found: set[date] = set()
    if rest:
        q2 = select(Brokerage).where(Brokerage.firm_id == firm_id, Brokerage.month.in_(rest))
        if arn_id is not None:
            q2 = q2.where(Brokerage.arn_id == arn_id)
        for r in db.scalars(q2):
            key = by_client.get((r.client_id, r.scheme_id)) if r.client_id and r.scheme_id else None
            if key is None:
                key = ("x", "", r.scheme_id or f"amc:{r.amc_id}", r.client_id or 0)
                if key not in unmatched:
                    unmatched[key] = Unmatched(None, r.scheme_id, None, r.amc_id, r.client_id, None)
            found.add(r.month)
            acc = out[key].setdefault(r.month, Acc())
            if r.kind == "upfront":
                acc.received_upfront += float(r.amount)
            else:
                acc.received_trail += float(r.amount)
            acc.lines += 1
    sources = {m: "lines" if m in line_months else "monthly" if m in found else "none" for m in period.months}
    return out, unmatched, sources


# ---------------------------------------------------------------- putting it together

@dataclass
class Recon:
    period: Period
    rows: list[dict]  # one per holding (folio + scheme), or unmatched received line group
    monthly: list[dict]
    sources: dict[date, str]
    cards: int


def _figures(acc: Acc, days: int) -> dict:
    """The money columns of a row (or a total) from its accumulated figures."""
    rated = acc.covered_days > 0 or acc.upfront_rate_found
    exp_total = acc.expected_trail + acc.expected_upfront
    got = acc.received_trail + acc.received_upfront
    avg = acc.aum_days / days if days else 0.0
    out = {
        "average_aum": money(avg),
        "expected_trail": money(acc.expected_trail) if rated else None,
        "expected_upfront": money(acc.expected_upfront) if acc.upfront_rate_found else None,
        "expected": money(exp_total) if rated else None,
        "received_trail": money(acc.received_trail),
        "received_upfront": money(acc.received_upfront),
        "received": money(got),
        "incentive": money(acc.incentive),
        "clawback": money(acc.clawback),
        "unpaid": money(acc.unpaid),
        "forfeited": money(acc.forfeited),
        "coverage": round(acc.covered_days / acc.aum_days * 100, 1) if acc.aum_days > 0 else None,
        "yield": round(got / avg * 365 / days * 100, 3) if avg > 0 and days else None,
        "expected_yield": round(exp_total / avg * 365 / days * 100, 3) if rated and avg > 0 and days else None,
    }
    return out


def _status(variance: float | None, expected_amt: float | None, received_amt: float, aum: float) -> str:
    if expected_amt is None:
        return "not_in_book" if aum <= 0 and received_amt else "no_rate"
    if variance is None:
        return "no_rate"
    if abs(variance) <= max(1.0, abs(expected_amt) * TOLERANCE_PCT / 100):
        return "matched"
    return "short" if variance < 0 else "over"


def reconcile(db: Session, firm_id: int, arn_id: int | None, period: Period) -> Recon:
    book = load_book(db, firm_id, arn_id, period)
    trail_cards = load_cards(db, firm_id, "trail")
    upfront_cards = load_cards(db, firm_id, "upfront")
    navs = daily_navs(db, book, period)
    exp = expected(book, period, navs, RateBook(trail_cards, book.schemes), RateBook(upfront_cards, book.schemes))
    got, unmatched, sources = received(db, firm_id, arn_id, period, book)

    extra_schemes = {u.scheme_id for u in unmatched.values() if u.scheme_id and u.scheme_id not in book.schemes}
    schemes = {**book.schemes, **scheme_infos(db, extra_schemes)}
    amcs = dict(db.execute(select(Amc.id, Amc.name)).all())
    client_ids = {p.client_id for p in book.positions.values()} | {u.client_id for u in unmatched.values() if u.client_id}
    clients = dict(db.execute(select(Client.id, Client.name).where(Client.firm_id == firm_id, Client.id.in_(client_ids))).all()) \
        if client_ids else {}

    rows: list[dict] = []
    month_tot: dict[date, Acc] = {m: Acc() for m in period.months}
    month_var: dict[date, float] = defaultdict(float)
    month_rated_received: dict[date, float] = defaultdict(float)
    for key in set(exp) | set(got):
        total = Acc()
        variance = 0.0
        rated_any = False
        for m in period.months:
            acc = Acc()
            if m in exp.get(key, {}):
                acc.add(exp[key][m])
            if m in got.get(key, {}):
                acc.add(got[key][m])
            if not (acc.aum_days or acc.lines or acc.expected_upfront):
                continue
            total.add(acc)
            month_tot[m].add(acc)
            # Trail is often paid a month in arrears: a holding redeemed or moved out in February has
            # its February trail on a line dated March, a month with no AUM. Once the holding was rated
            # earlier in the period, such a month's received lines count against the expected amount
            # instead of being dropped from the difference.
            arrears = rated_any and acc.aum_days <= 0 and (acc.received_trail or acc.received_upfront)
            if acc.covered_days > 0 or acc.upfront_rate_found or arrears:
                rated_any = True
                v = acc.received_trail + acc.received_upfront - acc.expected_trail - acc.expected_upfront
                variance += v
                month_var[m] += v
                month_rated_received[m] += acc.received_trail + acc.received_upfront
        if not (total.aum_days or total.lines):
            continue
        fig = _figures(total, period.days)
        var = round(variance, 2) if rated_any else None
        if key[0] == "x":
            u = unmatched[key]
            s = schemes.get(u.scheme_id) if u.scheme_id else None
            amc_id = s.amc_id if s else u.amc_id
            row = {
                "key": "x:" + ":".join(str(k) for k in key[1:]), "folio_id": None, "folio": u.folio, "client_id": u.client_id,
                "client": clients.get(u.client_id) if u.client_id else u.investor, "scheme_id": u.scheme_id,
                "scheme": s.name if s else u.scheme_name, "amc_id": amc_id, "amc": amcs.get(amc_id) if amc_id else None,
                "category": s.sub_category or s.category if s else None, "in_book": False,
            }
        else:
            p = book.positions[key]
            s = schemes[p.scheme_id]
            row = {
                "key": f"{p.folio_id}:{p.scheme_id}", "folio_id": p.folio_id, "folio": book.folios[p.folio_id].folio_no,
                "client_id": p.client_id, "client": clients.get(p.client_id), "scheme_id": p.scheme_id, "scheme": s.name,
                "amc_id": s.amc_id, "amc": amcs.get(s.amc_id), "category": s.sub_category or s.category, "in_book": True,
            }
        row.update(fig)
        row["variance"] = var
        row["status"] = "not_in_book" if not row["in_book"] else _status(var, fig["expected"], fig["received"] or 0.0,
                                                                           total.aum_days)
        rows.append(row)

    monthly = []
    for m in period.months:
        acc = month_tot[m]
        fig = _figures(acc, period.month_days(m))
        monthly.append({"month": m, "source": sources.get(m, "none"), **fig,
                        "variance": round(month_var[m], 2) if fig["expected"] is not None else None})
    return Recon(period, rows, monthly, sources, len(trail_cards) + len(upfront_cards))


def aggregate(rows: list[dict], by: str, days: int) -> list[dict]:
    """AMC or scheme rows from holding rows. Difference is summed over holdings that have a rate."""
    groups: dict = {}
    sums = ("expected_trail", "expected_upfront", "expected", "received_trail", "received_upfront", "received",
            "incentive", "clawback", "unpaid", "forfeited", "variance")
    for r in rows:
        if by == "amc":
            gk = r["amc_id"] or 0
        else:
            gk = r["scheme_id"] or f"name:{r['scheme'] or '?'}"
        g = groups.get(gk)
        if g is None:
            g = groups[gk] = {
                "id": gk if isinstance(gk, int) and gk else None, "name": (r["amc"] if by == "amc" else r["scheme"]) or "Not known",
                "amc_id": r["amc_id"], "amc": r["amc"], "category": r.get("category") if by == "scheme" else None,
                "holdings": 0, "average_aum": 0.0, "covered_aum": 0.0, "unrated_received": 0.0, "short": 0, "no_rate": 0,
                **{k: None for k in sums},
            }
        g["holdings"] += 1
        g["average_aum"] += r["average_aum"] or 0.0
        g["covered_aum"] += (r["average_aum"] or 0.0) * (r["coverage"] or 0.0) / 100
        for k in sums:
            if r[k] is not None:
                g[k] = (g[k] or 0.0) + r[k]
        if r["variance"] is None:
            g["unrated_received"] += r["received"] or 0.0
        g["short"] += r["status"] == "short"
        g["no_rate"] += r["status"] == "no_rate"
    out = []
    for g in groups.values():
        avg = g["average_aum"]
        rated_got = (g["received"] or 0.0) - g["unrated_received"]
        g["coverage"] = round(g.pop("covered_aum") / avg * 100, 1) if avg > 0 else None
        g["yield"] = round((g["received"] or 0.0) / avg * 365 / days * 100, 3) if avg > 0 and days else None
        g["expected_yield"] = round((g["expected"] or 0.0) / avg * 365 / days * 100, 3) if g["expected"] is not None and avg > 0 else None
        for k in (*sums, "average_aum", "unrated_received"):
            if g[k] is not None:
                g[k] = round(g[k], 2)
        g["status"] = ("no_rate" if g["expected"] is None else
                       _status(g["variance"], g["expected"], rated_got, avg))
        out.append(g)
    out.sort(key=lambda g: (g["variance"] if g["variance"] is not None else 0.0, -(g["received"] or 0.0)))
    return out


def totals(rows: list[dict], days: int) -> dict:
    agg = aggregate([{**r, "amc_id": 0, "amc": "All"} for r in rows], "amc", days)
    t = agg[0] if agg else {"holdings": 0, "average_aum": 0.0, "expected": None, "received": 0.0, "variance": None}
    t.pop("id", None)
    t.pop("name", None)
    t.pop("amc_id", None)
    t.pop("amc", None)
    t.pop("category", None)
    t["not_in_book"] = sum(1 for r in rows if not r["in_book"])
    t["not_in_book_received"] = round(sum(r["received"] or 0.0 for r in rows if not r["in_book"]), 2)
    return t


# ---------------------------------------------------------------- lost brokerage

LOST_REASONS = {
    "moved_away": "Moved to another distributor (TOCOB)",
    "redemption": "Redeemed or withdrawn",
    "arn_change": "Folio now under another broker code",
}


def lost_brokerage(db: Session, firm_id: int, arn_id: int | None, period: Period) -> dict:
    book = load_book(db, firm_id, arn_id, period)
    trail = RateBook(load_cards(db, firm_id, "trail"), book.schemes)
    firm_codes = firm_arn_keys(db, firm_id)
    index = _folio_index(book)
    rows: list[dict] = []
    # Folios a change of broker already explains, in either direction and whenever it happened. An
    # "out" is listed as moved away. An "in" (TICOB) is a holding the firm won: the importer creates
    # the folio from that row before it puts the firm's code on its side, so the folio's broker_code
    # can be the previous distributor's, which is not a loss.
    explained_folios: set[int] = set()
    for fid, fno in db.execute(select(BrokerChange.folio_id, BrokerChange.folio_no).where(
            BrokerChange.firm_id == firm_id)):
        explained_folios.update([fid] if fid else index.get(folio_key(fno), []))
    by_folio: dict[int, list[Position]] = defaultdict(list)
    for p in book.positions.values():
        by_folio[p.folio_id].append(p)

    def lost(value: float | None, rate: float | None, since: date | None) -> tuple[float | None, float | None]:
        if value is None or rate is None:
            return None, None
        a_year = value * rate / 100
        if since is None:
            return round(a_year, 2), None
        return round(a_year, 2), round(a_year * max((period.end - since).days + 1, 0) / 365, 2)

    # moved away (TOCOB)
    changes = list(db.scalars(select(BrokerChange).where(
        BrokerChange.firm_id == firm_id, BrokerChange.direction == "out",
        BrokerChange.date >= period.start, BrokerChange.date <= period.end).order_by(BrokerChange.date)))
    extra = scheme_infos(db, {c.scheme_id for c in changes if c.scheme_id and c.scheme_id not in book.schemes})
    trail.schemes.update(extra)
    navs_at: dict[date, dict] = {}
    for c in changes:
        if moved_within_firm(c, firm_codes):
            continue  # moved between the firm's own ARNs
        hits = _change_positions(c, book, index)
        if arn_id is not None and not hits:
            continue  # the ARN filter: only holdings of this ARN
        targets: list[tuple[int | None, float | None, int | None]] = []  # (scheme_id, value, folio arn)
        if c.scheme_id:
            p = next((h for h in hits if h.scheme_id == c.scheme_id), None)
            targets.append((c.scheme_id, _value_moved(db, c, p, navs_at), p.arn_id if p else None))
        else:
            for p in hits:
                targets.append((p.scheme_id, _value_at(db, p, c.date, navs_at), p.arn_id))
            if not hits:
                targets.append((None, float(c.amount) if c.amount else None, None))
        for sid, value, folio_arn in targets:
            rate = trail.rate(sid, folio_arn, c.date) if sid else None
            a_year, in_period = lost(value, rate, c.date)
            rows.append(_lost_row("moved_away", c.date, c.client_id, c.folio_no, sid, value, rate, a_year, in_period,
                                  f"To {c.to_arn}" if c.to_arn else "To another distributor or direct"))

    # redemptions and SWPs
    scope = Scope(firm_id, None, arn_id, "agent")
    q = scoped_transactions(scope, period.end).where(Transaction.date >= period.start, Transaction.type.in_(LOSS_TXN_TYPES))
    for t in db.scalars(q):
        fo = book.folios.get(t.folio_id)
        rate = trail.rate(t.scheme_id, fo.arn_id if fo else None, t.date)
        value = float(t.amount)
        a_year, in_period = lost(value, rate, t.date)
        rows.append(_lost_row("redemption", t.date, t.client_id, fo.folio_no if fo else None, t.scheme_id, value, rate,
                              a_year, in_period, "SWP" if t.type == "swp" else "Redemption"))

    # folios whose registrar record carries another broker code
    q2 = select(Folio).join(Client, Client.id == Folio.client_id).where(
        Client.firm_id == firm_id, Folio.held_via == "agent", Folio.broker_code.is_not(None))
    if arn_id is not None:
        q2 = q2.where(Folio.arn_id == arn_id)
    today = min(period.end, date.today())
    for fo in db.scalars(q2):
        code = arn_key((fo.broker_code or "").split("/")[0])
        if not code or code in firm_codes or fo.id in explained_folios:
            continue
        for p in by_folio.get(fo.id, []):
            value = _value_at(db, p, today, navs_at)
            if not value:
                continue
            sid = p.scheme_id
            rate = trail.rate(sid, fo.arn_id, today)
            a_year, _ = lost(value, rate, None)
            rows.append(_lost_row("arn_change", None, fo.client_id, fo.folio_no, sid, value, rate, a_year, None,
                                  f"Broker code {fo.broker_code}"))

    names = dict(db.execute(select(Client.id, Client.name).where(
        Client.firm_id == firm_id, Client.id.in_({r["client_id"] for r in rows if r["client_id"]}))).all()) if rows else {}
    schemes = {**book.schemes, **extra}
    amcs = dict(db.execute(select(Amc.id, Amc.name)).all())
    for r in rows:
        s = schemes.get(r["scheme_id"]) if r["scheme_id"] else None
        r["client"] = names.get(r["client_id"])
        r["scheme"] = s.name if s else None
        r["amc_id"] = s.amc_id if s else None
        r["amc"] = amcs.get(s.amc_id) if s else None
    rows.sort(key=lambda r: (-(r["trail_a_year"] or 0), r["reason"]))
    summary = {}
    for reason, label in LOST_REASONS.items():
        mine = [r for r in rows if r["reason"] == reason]
        summary[reason] = {
            "label": label, "count": len(mine), "value": round(sum(r["value"] or 0 for r in mine), 2),
            "trail_a_year": round(sum(r["trail_a_year"] or 0 for r in mine), 2),
            "in_period": round(sum(r["in_period"] or 0 for r in mine), 2),
            "without_rate": sum(1 for r in mine if r["rate"] is None),
        }
    return {
        "period": period.as_dict(), "rows": rows, "summary": summary,
        "total": {k: round(sum(s[k] for s in summary.values()), 2) for k in ("value", "trail_a_year", "in_period")},
    }


def arn_key(code: str | None) -> str:
    text = re.sub(r"[^A-Z0-9]", "", (code or "").upper()).removeprefix("ARN")
    return text.lstrip("0") or text


def firm_arn_keys(db: Session, firm_id: int) -> set[str]:
    return {arn_key(c) for c in db.scalars(select(Arn.code).where(Arn.firm_id == firm_id))}


def moved_within_firm(c: BrokerChange, firm_codes: set[str]) -> bool:
    """A change of broker whose other side is one of the firm's own ARNs (`to_arn` of an "out",
    `from_arn` of an "in"): the holding never left the firm."""
    other = c.to_arn if c.direction == "out" else c.from_arn
    return bool(other) and arn_key(other) in firm_codes


def _nav_on(db: Session, scheme_id: int, day: date, cache: dict[date, dict]) -> float | None:
    found = cache.setdefault(day, {})
    if scheme_id not in found:
        got = navs_as_on(db, [scheme_id], day).get(scheme_id)
        if got is None:
            nav = db.scalar(select(Scheme.nav).where(Scheme.id == scheme_id))
            found[scheme_id] = float(nav) if nav is not None else None
        else:
            found[scheme_id] = float(got[0])
    return found[scheme_id]


def _value_at(db: Session, p: Position, day: date, cache) -> float | None:
    """The holding's value on a day: the units held then (or the day before, if it was emptied that day)."""
    units = max(p.units_on(day - timedelta(days=1)), p.units_on(day))
    if units <= 1e-9:
        return None
    nav = _nav_on(db, p.scheme_id, day, cache)
    return round(units * nav, 2) if nav else None


def _value_moved(db: Session, c: BrokerChange, p: Position | None, cache) -> float | None:
    if c.amount:
        return float(c.amount)
    if c.units and c.scheme_id:
        nav = _nav_on(db, c.scheme_id, c.date, cache)
        if nav:
            return round(float(c.units) * nav, 2)
    return _value_at(db, p, c.date, cache) if p is not None else None


def _lost_row(reason, day, client_id, folio, scheme_id, value, rate, a_year, in_period, detail) -> dict:
    return {
        "reason": reason, "reason_label": LOST_REASONS[reason], "date": day, "client_id": client_id, "folio": folio,
        "scheme_id": scheme_id, "value": money(value), "rate": rate, "trail_a_year": a_year, "in_period": in_period,
        "detail": detail,
    }


# ---------------------------------------------------------------- lines to check

LINE_KINDS = ("clawback", "unpaid", "forfeited")


def lines_to_check(db: Session, firm_id: int, arn_id: int | None, period: Period, kind: str | None = None) -> dict:
    """Clawbacks, unpaid and forfeited brokerage lines in the period."""
    conds = []
    if kind in (None, "all", "clawback"):
        conds.append(BrokerageLine.type == "clawback")
    if kind in (None, "all", "unpaid"):
        conds.append(BrokerageLine.status == "unpaid")
    if kind in (None, "all", "forfeited"):
        conds.append(BrokerageLine.status == "forfeited")
    q = select(BrokerageLine).where(BrokerageLine.firm_id == firm_id, BrokerageLine.month >= period.start,
                                    BrokerageLine.month <= period.end, or_(*conds))
    if arn_id is not None:
        q = q.where(BrokerageLine.arn_id == arn_id)
    lines = list(db.scalars(q.order_by(BrokerageLine.month.desc(), BrokerageLine.id)))
    amcs = dict(db.execute(select(Amc.id, Amc.name)).all())
    names = dict(db.execute(select(Client.id, Client.name).where(
        Client.firm_id == firm_id, Client.id.in_({ln.client_id for ln in lines if ln.client_id}))).all()) if lines else {}
    schemes = dict(db.execute(select(Scheme.id, Scheme.name).where(Scheme.id.in_({ln.scheme_id for ln in lines if ln.scheme_id}))).all()) \
        if lines else {}
    rows, summary = [], {k: {"count": 0, "amount": 0.0} for k in LINE_KINDS}
    for ln in lines:
        k = "unpaid" if ln.status == "unpaid" else "forfeited" if ln.status == "forfeited" else "clawback"
        summary[k]["count"] += 1
        summary[k]["amount"] += float(ln.gross)
        rows.append({
            "id": ln.id, "kind": k, "month": ln.month, "type": ln.type, "status": ln.status, "folio": ln.folio,
            "client_id": ln.client_id, "client": names.get(ln.client_id) if ln.client_id else ln.investor_name,
            "scheme_id": ln.scheme_id, "scheme": schemes.get(ln.scheme_id) if ln.scheme_id else ln.scheme_name,
            "amc": amcs.get(ln.amc_id) if ln.amc_id else ln.amc, "txn_date": ln.txn_date, "txn_amount": money(ln.txn_amount),
            "gross": money(ln.gross), "rta": ln.rta, "remark": ln.raw_type,
        })
    for s in summary.values():
        s["amount"] = round(s["amount"], 2)
    return {"period": period.as_dict(), "rows": rows, "summary": summary}


# ---------------------------------------------------------------- CSV

def to_csv(rows: list[dict], columns: list[tuple[str, str]]) -> str:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow([label for _k, label in columns])
    for r in rows:
        out = []
        for k, _label in columns:
            v = r.get(k)
            if isinstance(v, (date, datetime)):
                v = v.isoformat()
            if isinstance(v, str) and v[:1] in ("=", "+", "-", "@"):
                v = "'" + v  # would run as a formula in a spreadsheet
            out.append("" if v is None else v)
        w.writerow(out)
    return buf.getvalue()


VARIANCE_COLUMNS = [
    ("amc", "AMC"), ("scheme", "Scheme"), ("category", "Category"), ("folio", "Folio"), ("client", "Client"),
    ("average_aum", "Average AUM"), ("coverage", "AUM with a rate %"), ("expected_trail", "Expected trail"),
    ("expected_upfront", "Expected upfront"), ("expected", "Expected"), ("received_trail", "Received trail"),
    ("received_upfront", "Received upfront"), ("received", "Received"), ("variance", "Difference"),
    ("incentive", "Incentive"), ("clawback", "Clawback"), ("unpaid", "Unpaid"), ("forfeited", "Forfeited"),
    ("yield", "Yield a year %"), ("expected_yield", "Expected yield a year %"), ("status", "Status"),
]
LOST_COLUMNS = [
    ("reason_label", "Reason"), ("date", "Date"), ("client", "Client"), ("folio", "Folio"), ("amc", "AMC"),
    ("scheme", "Scheme"), ("value", "Value"), ("rate", "Trail rate %"), ("trail_a_year", "Trail lost a year"),
    ("in_period", "Trail lost in the period"), ("detail", "Detail"),
]
LINE_COLUMNS = [
    ("kind", "Kind"), ("month", "Month"), ("amc", "AMC"), ("scheme", "Scheme"), ("folio", "Folio"), ("client", "Client"),
    ("type", "Type"), ("status", "Status"), ("txn_date", "Transaction date"), ("txn_amount", "Transaction amount"),
    ("gross", "Brokerage"), ("rta", "Registrar"), ("remark", "Registrar's type"),
]


# ---------------------------------------------------------------- rate card import

CARD_COLUMNS = ["amc", "scheme", "category", "kind", "rate", "effective_from", "effective_to", "arn", "note"]
TEMPLATE_CSV = (
    "amc,scheme,category,kind,rate,effective_from,effective_to,arn,note\n"
    "HDFC Mutual Fund,,Equity,trail,0.85,2025-04-01,,,FY26 rate letter\n"
    "HDFC Mutual Fund,,Debt,trail,0.30,2025-04-01,,,FY26 rate letter\n"
    ",119551,,trail,1.10,2025-04-01,2026-03-31,,scheme by AMFI code\n"
    ",INF179K01BE2,,upfront,0.50,2025-04-01,,,scheme by ISIN\n"
)
HEADER_ALIASES = {
    "amc": {"amc", "amcname", "fundhouse", "mutualfund", "amccode"},
    "scheme": {"scheme", "schemename", "schemecode", "amficode", "amfi", "isin"},
    "category": {"category", "subcategory", "schemecategory", "assetclass", "typeofscheme", "schemetype"},
    "kind": {"kind", "type", "brokeragetype", "commissiontype", "ratetype"},
    "rate": {"rate", "ratepct", "brokeragerate", "commissionrate", "percent", "pct", "ratepa", "rateperannum"},
    "trail": {"trail", "trailrate", "trailpct", "trailpa", "trailrateperannum", "trailcommission"},
    "upfront": {"upfront", "upfrontrate", "upfrontpct", "upfrontcommission"},
    "effective_from": {"effectivefrom", "from", "validfrom", "startdate", "effectivedate", "fromdate", "wef", "start"},
    "effective_to": {"effectiveto", "to", "validto", "validtill", "validupto", "enddate", "todate", "till", "end"},
    "arn": {"arn", "arncode", "brokercode", "arnno"},
    "note": {"note", "notes", "reference", "ref", "remarks", "remark", "letter"},
}
DATE_FORMATS = ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%d-%b-%Y", "%d %b %Y", "%d-%b-%y", "%d/%m/%y", "%d.%m.%Y", "%Y/%m/%d")
MAX_IMPORT_ROWS = 5000
MAX_RATE = Decimal("10")


def _header(name: str) -> str | None:
    k = re.sub(r"[^a-z0-9]", "", (name or "").lower())
    return next((field_name for field_name, names in HEADER_ALIASES.items() if k in names), None)


def parse_date(text: str | None) -> date | None:
    text = (text or "").strip()
    if not text:
        return None
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    raise ReconError(f"“{text}” is not a date (use 2025-04-01 or 01-04-2025)")


def parse_rate(text) -> Decimal:
    raw = str(text or "").strip().replace("%", "").replace(",", "").strip()
    if not raw:
        raise ReconError("The rate is missing")
    try:
        rate = Decimal(raw)
    except InvalidOperation:
        raise ReconError(f"“{text}” is not a rate") from None
    if rate < 0 or rate > MAX_RATE:
        raise ReconError("A rate is a per cent between 0 and 10 (0.85 means 0.85%)")
    return rate.quantize(Decimal("0.0001"))


def _amc_norm(name: str) -> str:
    text = re.sub(r"[^a-z0-9 ]", " ", (name or "").lower())
    drop = {"mutual", "fund", "mf", "asset", "management", "company", "co", "limited", "ltd", "amc", "private", "pvt", "india"}
    return " ".join(w for w in text.split() if w not in drop)


class Lookups:
    """AMC, scheme and ARN look-ups for reading rate cards, cached for one import."""

    def __init__(self, db: Session, firm_id: int):
        self.db = db
        self.firm_id = firm_id
        self.amcs = dict(db.execute(select(Amc.id, Amc.name)).all())
        self.amc_norm = {aid: _amc_norm(n) for aid, n in self.amcs.items()}
        self.arns = {arn_key(code): aid for aid, code in db.execute(select(Arn.id, Arn.code).where(Arn.firm_id == firm_id))}

    def amc(self, text: str) -> int:
        """A fund house from its name in a file. Never from a number: registrar AMC codes and fund
        codes are numbers too, and our internal ids mean nothing in a rate letter (the JSON API
        passes an id as an int instead)."""
        t = (text or "").strip()
        n = _amc_norm(t)
        if re.fullmatch(r"[\d\s.]+", t) or (n and len(n) < 3 and not any(v == n for v in self.amc_norm.values())):
            raise ReconError(f"AMC code “{text}” not recognised; use the fund house name")
        if not n:
            raise ReconError(f"AMC “{text}” not found")
        exact = [aid for aid, v in self.amc_norm.items() if v == n]
        if len(exact) == 1:
            return exact[0]
        starts = [aid for aid, v in self.amc_norm.items() if v.startswith(n + " ") or v.startswith(n)]
        if len(starts) == 1:
            return starts[0]
        if not starts:
            raise ReconError(f"AMC “{text}” not found")
        raise ReconError(f"AMC “{text}” fits more than one fund house; write its full name")

    def scheme(self, text: str) -> Scheme:
        t = (text or "").strip()
        s = None
        if t.isdigit():
            s = self.db.scalar(select(Scheme).where(Scheme.amfi_code == int(t)))
        elif re.fullmatch(r"INF[A-Z0-9]{9}", t.upper()):
            s = self.db.scalar(select(Scheme).where(Scheme.isin == t.upper()).order_by(Scheme.id).limit(1))
        else:
            found = list(self.db.scalars(select(Scheme).where(func.lower(Scheme.name) == t.lower()).limit(2)))
            if len(found) > 1:
                raise ReconError(f"Scheme “{text}” fits more than one scheme; use its AMFI code or ISIN")
            s = found[0] if found else None
        if s is None:
            raise ReconError(f"Scheme “{text}” not found (use its AMFI code, ISIN or exact name)")
        return s

    def arn(self, text: str) -> int:
        aid = self.arns.get(arn_key(text))
        if aid is None:
            raise ReconError(f"ARN “{text}” is not one of the firm's")
        return aid


def card_values(lk: Lookups, *, amc=None, scheme=None, category=None, kind="trail", rate=None, effective_from=None,
                effective_to=None, arn=None, note=None) -> dict:
    """Check one card's fields (as text or ids) and return the values to store."""
    kind = (kind or "trail").strip().lower()
    if kind not in RATE_KINDS:
        raise ReconError(f"“{kind}” is not a kind (trail or upfront)")
    amc_id = scheme_id = None
    if scheme not in (None, ""):
        s = lk.scheme(str(scheme)) if not isinstance(scheme, int) else lk.db.get(Scheme, scheme)
        if s is None:
            raise ReconError("Scheme not found")
        scheme_id, amc_id = s.id, s.amc_id
    if amc not in (None, ""):
        a = amc if isinstance(amc, int) else lk.amc(str(amc))
        if a not in lk.amcs:
            raise ReconError("AMC not found")
        if amc_id is not None and a != amc_id:
            raise ReconError("The scheme belongs to another AMC")
        amc_id = a
    category = (category or "").strip() or None
    if scheme_id is not None:
        category = None  # a scheme card needs no category
    start = effective_from if isinstance(effective_from, date) else parse_date(effective_from)
    if start is None:
        raise ReconError("The date the rate takes effect is missing")
    end = effective_to if isinstance(effective_to, date) or effective_to is None else parse_date(effective_to)
    if end is not None and end < start:
        raise ReconError("The rate ends before it starts")
    arn_id = None
    if arn not in (None, ""):
        if isinstance(arn, int):
            if arn not in lk.arns.values():
                raise ReconError("That ARN is not one of the firm's")
            arn_id = arn
        else:
            arn_id = lk.arn(str(arn))
    return {
        "amc_id": amc_id, "scheme_id": scheme_id, "category": category[:80] if category else None, "kind": kind,
        "rate": rate if isinstance(rate, Decimal) else parse_rate(rate), "effective_from": start, "effective_to": end,
        "arn_id": arn_id, "note": (note or "").strip()[:200] or None,
    }


def same_card(db: Session, firm_id: int, v: dict, exclude: int | None = None) -> RateCard | None:
    q = select(RateCard).where(
        RateCard.firm_id == firm_id, RateCard.kind == v["kind"], RateCard.effective_from == v["effective_from"],
        RateCard.amc_id.is_(None) if v["amc_id"] is None else RateCard.amc_id == v["amc_id"],
        RateCard.scheme_id.is_(None) if v["scheme_id"] is None else RateCard.scheme_id == v["scheme_id"],
        RateCard.arn_id.is_(None) if v["arn_id"] is None else RateCard.arn_id == v["arn_id"],
        RateCard.category.is_(None) if v["category"] is None else func.lower(RateCard.category) == v["category"].lower(),
    )
    if exclude is not None:
        q = q.where(RateCard.id != exclude)
    return db.scalar(q.limit(1))


def read_csv(content: bytes) -> list[dict]:
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = content.decode("latin-1")
    sample = text[:4096]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",;\t|")
    except csv.Error:
        dialect = csv.excel
    reader = csv.reader(io.StringIO(text), dialect)
    rows = [r for r in reader]
    if not rows:
        raise ReconError("The file is empty")
    header = [_header(h) for h in rows[0]]
    if "rate" not in header and "trail" not in header and "upfront" not in header:
        raise ReconError("The file needs a rate column (rate, or trail and upfront)")
    if not any(h in header for h in ("amc", "scheme", "category")):
        raise ReconError("The file needs an amc, scheme or category column")
    out = []
    for n, r in enumerate(rows[1:], start=2):
        if not any((c or "").strip() for c in r):
            continue
        rec = {}
        for h, value in zip(header, r):
            if h and h not in rec:
                rec[h] = (value or "").strip()
        rec["_row"] = n
        out.append(rec)
    if len(out) > MAX_IMPORT_ROWS:
        raise ReconError(f"A file can hold at most {MAX_IMPORT_ROWS} rates")
    return out


def import_cards(db: Session, firm_id: int, user_id: int | None, content: bytes, apply: bool) -> dict:
    """Read a rate card CSV. Each row is checked; with `apply` the good rows are saved (a row with the
    same AMC, scheme, category, ARN, kind and start date as a saved card replaces its rate)."""
    lk = Lookups(db, firm_id)
    results, added, updated, failed = [], 0, 0, 0
    seen: set[tuple] = set()
    for rec in read_csv(content):
        wanted = []
        if rec.get("rate"):
            wanted.append((rec.get("kind") or "trail", rec["rate"]))
        if rec.get("trail"):
            wanted.append(("trail", rec["trail"]))
        if rec.get("upfront"):
            wanted.append(("upfront", rec["upfront"]))
        if not wanted:
            wanted.append((rec.get("kind") or "trail", ""))
        for kind, rate in wanted:
            out = {"row": rec["_row"], "amc": rec.get("amc") or None, "scheme": rec.get("scheme") or None,
                   "category": rec.get("category") or None, "kind": kind.lower(), "rate": rate or None,
                   "effective_from": rec.get("effective_from") or None, "effective_to": rec.get("effective_to") or None,
                   "arn": rec.get("arn") or None, "action": None, "error": None}
            try:
                v = card_values(lk, amc=rec.get("amc"), scheme=rec.get("scheme"), category=rec.get("category"), kind=kind,
                                rate=rate, effective_from=rec.get("effective_from"), effective_to=rec.get("effective_to"),
                                arn=rec.get("arn"), note=rec.get("note"))
                key = (v["amc_id"], v["scheme_id"], (v["category"] or "").lower(), v["arn_id"], v["kind"], v["effective_from"])
                if key in seen:
                    raise ReconError("The same rate appears earlier in the file")
                seen.add(key)
                out.update({"rate": float(v["rate"]), "effective_from": v["effective_from"], "effective_to": v["effective_to"],
                            "amc": lk.amcs.get(v["amc_id"]) if v["amc_id"] else None})
                if v["scheme_id"]:
                    out["scheme"] = db.scalar(select(Scheme.name).where(Scheme.id == v["scheme_id"]))
                old = same_card(db, firm_id, v)
                if old is not None:
                    out["action"] = "update"
                    updated += 1
                    if apply:
                        for k in ("rate", "effective_to", "note"):
                            setattr(old, k, v[k])
                        old.source = "csv"
                else:
                    out["action"] = "add"
                    added += 1
                    if apply:
                        db.add(RateCard(firm_id=firm_id, source="csv", created_by=user_id, **v))
            except ReconError as e:
                out["error"] = str(e)
                failed += 1
            results.append(out)
    if apply:
        db.flush()
    return {"rows": results, "add": added, "update": updated, "errors": failed, "applied": apply}


def card_row(c: RateCard, amcs: dict[int, str], schemes: dict[int, str], arns: dict[int, str]) -> dict:
    return {
        "id": c.id, "kind": c.kind, "rate": float(c.rate), "amc_id": c.amc_id, "amc": amcs.get(c.amc_id) if c.amc_id else None,
        "scheme_id": c.scheme_id, "scheme": schemes.get(c.scheme_id) if c.scheme_id else None, "category": c.category,
        "arn_id": c.arn_id, "arn": arns.get(c.arn_id) if c.arn_id else None, "effective_from": c.effective_from,
        "effective_to": c.effective_to, "source": c.source, "note": c.note, "updated_at": c.updated_at,
        "applies_to": applies_to(c),
    }


def applies_to(c: RateCard) -> str:
    if c.scheme_id:
        return "scheme"
    if c.amc_id:
        return "amc_category" if c.category else "amc"
    return "category" if c.category else "all"


# ---------------------------------------------------------------- demo data (for app/seed.py)

DEMO_TRAIL = {"Equity": Decimal("0.85"), "Hybrid": Decimal("0.70"), "Debt": Decimal("0.35"), "Other": Decimal("0.40")}


def seed_demo_rates(db: Session, firm_id: int, effective_from: date = date(2020, 4, 1)) -> int:
    """Invented trail rates (per AMC the firm holds and scheme category) so the demo reconciliation has
    something to compare. Not a real rate letter. Returns the number of cards added."""
    held = db.execute(
        select(Scheme.amc_id, Scheme.category).join(Transaction, Transaction.scheme_id == Scheme.id)
        .where(Transaction.firm_id == firm_id).distinct()
    ).all()
    added = 0
    for amc_id, category in held:
        rate = DEMO_TRAIL.get(category or "Other", DEMO_TRAIL["Other"])
        exists = db.scalar(select(RateCard.id).where(
            RateCard.firm_id == firm_id, RateCard.amc_id == amc_id, RateCard.category == category,
            RateCard.kind == "trail", RateCard.effective_from == effective_from))
        if exists is None:
            db.add(RateCard(firm_id=firm_id, amc_id=amc_id, category=category, kind="trail", rate=rate,
                            effective_from=effective_from, source="manual", note="Demo rate (invented)"))
            added += 1
    db.flush()
    return added
