"""Capital gains an investor or a CA can file from: grandfathering, indexation, Schedule CG and Schedule 112A.

Everything about a sale's class, term, rate and the cost inflation index comes from
services/tax_rules.py; this module only applies those answers to the lots in a Book
(services/portfolio.py) and lays the result out the way the income tax return asks for it.

Cost for tax ("cost of acquisition" in the return):
- Equity-oriented units bought on or before 31 Jan 2018 and sold long term on or after
  1 Apr 2018 (section 112A): the higher of the actual cost and the lower of the fair market
  value on 31 Jan 2018 and the sale value (section 55(2)(ac)). The fair market value of a unit
  is its NAV on 31 Jan 2018, read from nav_history (for an ETF the return asks for the highest
  price quoted on the exchange that day; the NAV stands in for it). Without that NAV the actual
  cost is used and the row says so.
- Long-term units of other funds sold before 23 Jul 2024 (section 112 with indexation): the cost
  raised by the cost inflation index from the year bought to the year sold.
- Everything else: the actual cost.

Equity long-term gains on sales before 1 Apr 2018 were exempt (section 10(38)) and are shown apart.

Scheme mergers (section 47(xviii)) are not sales. The registrar files carry a merger as a switch out of the
old scheme and a switch in to the new one (CAMS SOM / SIM, KFintech TRMO / TRMI). build_tax_book drops the
switch out from the sales and gives the new scheme the old scheme's lots, each with its own purchase date and
cost (section 2(42A)(hf) and 49(2AD)); the 31 Jan 2018 value of those units is the old scheme's NAV that day,
converted at the merger ratio. Merged units join the new scheme's queue on the day of the merger. The logic is
portfolio.apply_with_mergers, which portfolio.build_book uses too, so the holdings pages agree with this book.

Section 112A's exemption (Rs 1 lakh, Rs 1.25 lakh from 2024-25) is per investor: schedule_cg works it out for
each investor and adds the results.

Schedule 112A follows the e-filing utility's CSV instructions (112A_115AD_CSV_Instructions.pdf): units bought
after 31 Jan 2018 are one consolidated row (ISIN INNOTREQUIRD, name CONSOLIDATED, no units or price), a
scheme without an ISIN gets INNOTAVAILAB, names carry no special characters, units and prices have four
decimals, and columns 6, 11, 13 and 14 are whole rupees. From 2024-25 (AY 2025-26) the template has column 1b,
"BE" for units sold before 23 Jul 2024 and "AE" for those sold on or after it. THE HEADER TEXT OF THE TEMPLATE
HAS NOT BEEN CHECKED AGAINST A DOWNLOADED UTILITY: save the utility's template as
api/tests/itr_112a_template_fy<first year>.csv (fy2025 for AY 2026-27) and test_tax compares it byte for byte.

Exit loads are already taken out of what a sale paid (portfolio.sale_proceeds), so the
"expenditure on transfer" column is nil; STT, surcharge and cess are left out, and the setting off
of losses is left to the return. A working statement, not tax advice.
"""

from __future__ import annotations

import csv
import io
import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..deps import Scope
from ..models import Folio, Scheme
from . import nav_lookup, portfolio, tax_rules
from .portfolio import Book, Holding, Realised

ZERO = Decimal(0)
CENT = Decimal("0.01")
GRANDFATHER_DAY = date(2018, 1, 31)  # fair market value as on this day (section 55(2)(ac))
GRANDFATHER_FROM = date(2018, 4, 1)  # long-term equity gains became taxable (112A) for transfers from this day
FMV_STALE_DAYS = 7  # a NAV more than this many days before 31 Jan 2018 is not taken as that day's value

DISCLAIMER = (
    "A working statement, not tax advice. Check it with your tax adviser before you file. "
    "Fund classes follow the fund's category unless its real equity share is known; exit loads are already out of the "
    "sale value; STT, surcharge and cess are not included, and losses are not set off here."
)

# Lines of the capital gains schedule (Schedule CG), in the order the return lists them.
LINES: dict[str, str] = {
    "stcg_111a": "Short term, section 111A (equity-oriented funds)",
    "stcg_slab": "Short term, taxed at slab rates (other funds, and section 50AA)",
    "ltcg_112a": "Long term, section 112A (equity-oriented funds)",
    "ltcg_112_indexed": "Long term, section 112 with indexation (other funds, sold before 23 Jul 2024)",
    "ltcg_112": "Long term, section 112 without indexation (other funds)",
    "ltcg_exempt": "Long term, exempt under section 10(38) (equity sold before 1 Apr 2018)",
}

# Schedule 112A columns, as the income tax e-filing utility's CSV template names them (ITR-2 / ITR-3).
SCHEDULE_112A_COLUMNS = [
    "Share/Unit acquired(1a)",
    "ISIN Code(2)",
    "Name of the Share/Unit(3)",
    "No. of Shares/Units(4)",
    "Sale-price per Share/Unit(5)",
    "Full Value of Consideration(Total Sale Value)(4*5)(6)",
    "Cost of acquisition without indexation(higher of 8 and 9)(7)",
    "Cost of acquisition(8)",
    "If the long term capital asset was acquired before 01.02.2018(Lower of 6 and 11)(9)",
    "Fair Market Value per share/unit as on 31st January 2018(10)",
    "Total Fair Market Value of capital asset as per section 55(2)(ac)(4*10)(11)",
    "Expenditure wholly and exclusively in connection with transfer(12)",
    "Total deductions(7+12)(13)",
    "Balance(6-13)(14)",
]
# Column 1b, in the template from 2024-25 (AY 2025-26) on: "BE" sold before 23 Jul 2024, "AE" on or after it.
TRANSFERRED_COLUMN = "Share/Unit Transferred(1b)"
TRANSFERRED_FROM_FY = 2024
ACQUIRED_BEFORE, ACQUIRED_AFTER = "BE", "AE"  # on or before 31 Jan 2018 | after 31 Jan 2018
AE_ISIN, AE_NAME, NO_ISIN = "INNOTREQUIRD", "CONSOLIDATED", "INNOTAVAILAB"  # the utility's fixed values
RUPEE = Decimal(1)
Q4 = Decimal("0.0001")


def columns_112a(fy_start: int) -> list[str]:
    """The Schedule 112A CSV header for the financial year starting in `fy_start`."""
    cols = list(SCHEDULE_112A_COLUMNS)
    if fy_start >= TRANSFERRED_FROM_FY:
        cols.insert(1, TRANSFERRED_COLUMN)
    return cols


def q2(x: Decimal) -> Decimal:
    return Decimal(x).quantize(CENT)


def money(x: Decimal | None) -> float | None:
    return None if x is None else float(q2(x))


def rupees(x: Decimal) -> Decimal:
    """Whole rupees, half up (the utility rounds columns 6, 11, 13 and 14 "to the nearest unit")."""
    return Decimal(x).quantize(RUPEE, rounding=ROUND_HALF_UP)


def q4(x: Decimal) -> Decimal:
    return Decimal(x).quantize(Q4, rounding=ROUND_HALF_UP)


# ------------------------------------------------------------------ scheme mergers: the book for tax

# The merger logic lives in services/portfolio (build_book uses it too); the names stay importable from here.
MERGER_OUT_CODES, MERGER_IN_CODES = portfolio.MERGER_OUT_CODES, portfolio.MERGER_IN_CODES
merger_side, pair_mergers = portfolio.merger_side, portfolio.pair_mergers


def apply_with_mergers(txns: list[Any], schemes: dict[int, Any]
                       ) -> tuple[list[Holding], list[Realised], dict[tuple[int, int, date], tuple[int, Decimal]], list[str]]:
    """portfolio.apply_with_mergers, with merged_from kept for lots bought on or before 31 Jan 2018 (their
    fair market value is the NAV of the scheme they were bought in, at the merger ratio)."""
    return portfolio.apply_with_mergers(txns, schemes, fmv_before=GRANDFATHER_DAY)


@dataclass
class TaxBook(Book):
    """A Book for tax: scheme mergers are not sales and merged lots keep their purchase dates."""

    merged_from: dict[tuple[int, int, date], tuple[int, Decimal]] = field(default_factory=dict)


def build_tax_book(db: Session, scope: Scope, as_on: date | None = None) -> TaxBook:
    """portfolio.build_book, with scheme mergers handled as apply_with_mergers says."""
    today = date.today()
    txns = list(db.scalars(portfolio.scoped_transactions(scope, as_on)))
    scheme_ids = list({t.scheme_id for t in txns})
    schemes = {s.id: s for s in db.scalars(select(Scheme).where(Scheme.id.in_(scheme_ids)))} if scheme_ids else {}
    folio_ids = list({t.folio_id for t in txns})
    folios = {f.id: f for f in db.scalars(select(Folio).where(Folio.id.in_(folio_ids)))} if folio_ids else {}
    holdings, realised, merged_from, notes = apply_with_mergers(txns, schemes)
    missing = portfolio.value_holdings(db, holdings, schemes, as_on, today)
    if missing:
        nav_lookup.request_backfill(db, missing, "valuation")
    return TaxBook(as_on or today, holdings, realised, schemes, folios, missing, merged_from=merged_from,
                   merger_notes=notes)


# ------------------------------------------------------------------ fair market value on 31 Jan 2018

def needs_fmv(buy: date) -> bool:
    return buy <= GRANDFATHER_DAY


class FmvTable(dict):
    """{scheme_id: NAV on 31 Jan 2018}, plus where merged lots came from (TaxBook.merged_from)."""

    def __init__(self, navs: dict[int, Decimal] | None = None, merged_from: dict | None = None):
        super().__init__(navs or {})
        self.merged_from = merged_from or {}


def fmv_for(fmv: dict[int, Decimal], scheme_id: int, folio_id: int | None, buy: date) -> Decimal | None:
    """The 31 Jan 2018 value of one unit of a lot: the scheme's NAV that day, or for a lot that came in a merger
    the NAV of the scheme it was bought in, times the old units in one new unit."""
    origin = getattr(fmv, "merged_from", {}).get((folio_id, scheme_id, buy)) if folio_id is not None else None
    if origin is not None:
        nav = fmv.get(origin[0])
        return None if nav is None else nav * origin[1]
    return fmv.get(scheme_id)


def fmv_navs(db: Session, book: Book) -> tuple[FmvTable, list[int]]:
    """NAV on 31 Jan 2018 for every equity scheme with a lot bought on or before that day (sold or held), and
    for the schemes merged lots were first bought in.

    Returns ({scheme_id: nav}, [scheme ids without one]); history is asked for the missing ones."""
    merged_from = getattr(book, "merged_from", {})
    ids = {r.scheme_id for r in book.realised if needs_fmv(r.buy_date)}
    ids |= {h.scheme_id for h in book.open if any(needs_fmv(lot.date) for lot in h.lots)}
    ids |= {origin for origin, _ in merged_from.values()}
    if not ids:
        return FmvTable({}, merged_from), []
    found = nav_lookup.navs_on(db, ids, GRANDFATHER_DAY)
    navs = {sid: nav for sid, (nav, d) in found.items() if nav_lookup.is_fresh(d, GRANDFATHER_DAY, FMV_STALE_DAYS)}
    missing = sorted(ids - navs.keys())
    if missing:
        nav_lookup.request_backfill(db, missing, "grandfathering")
    return FmvTable(navs, merged_from), missing


# ------------------------------------------------------------------ one lot

@dataclass(frozen=True)
class Assessed:
    """How one lot (sold, or valued as if sold) is taxed."""

    tax_class: str
    term: str
    buy: date
    sell: date
    line: str  # a key of LINES
    section: str  # 111A | 112A | 112 | 50AA | 10(38) | "" (slab)
    rate: Decimal | None  # None: the investor's slab
    period: str | None  # "before" | "after" 23 Jul 2024, only for a year that straddles it
    cost: Decimal  # what the units cost
    cost_for_tax: Decimal  # cost of acquisition after grandfathering or indexation
    proceeds: Decimal
    grandfathered: bool = False
    fmv: Decimal | None = None  # units x NAV on 31 Jan 2018
    fmv_nav: Decimal | None = None
    fmv_missing: bool = False
    indexed: bool = False

    @property
    def gain(self) -> Decimal:
        return self.proceeds - self.cost

    @property
    def taxable_gain(self) -> Decimal:
        return self.proceeds - self.cost_for_tax

    @property
    def acquired(self) -> str:
        """BE: bought on or before 31 Jan 2018; AE: after it (Schedule 112A column 1a)."""
        return ACQUIRED_BEFORE if needs_fmv(self.buy) else ACQUIRED_AFTER


def grandfathered_cost(cost: Decimal, fmv: Decimal, proceeds: Decimal) -> Decimal:
    """Section 55(2)(ac): the higher of the cost and the lower of the fair market value and the sale value."""
    return max(cost, min(fmv, proceeds))


def year_straddles_budget(start: date | None, end: date | None) -> bool:
    return start is not None and end is not None and start < tax_rules.BUDGET_2024 <= end


def assess(tax_class: str, term: str, buy: date, sell: date, units: Decimal, cost: Decimal, proceeds: Decimal,
           fmv_nav: Decimal | None = None, split_period: bool = False) -> Assessed:
    """Tax treatment of `units` bought on `buy` for `cost` and sold on `sell` for `proceeds`.
    tax_class and term come from tax_rules (Realised carries them for the date of sale)."""
    r = tax_rules.rate(tax_class, term, sell, buy)
    period = ("before" if sell < tax_rules.BUDGET_2024 else "after") if split_period else None
    base = {"tax_class": tax_class, "term": term, "buy": buy, "sell": sell, "period": period, "cost": cost,
            "proceeds": proceeds}
    if term == "short":
        line = "stcg_111a" if r.section == "111A" else "stcg_slab"
        return Assessed(line=line, section=r.section, rate=r.rate, cost_for_tax=cost, **base)
    if r.section == "112A":
        if sell < GRANDFATHER_FROM:
            return Assessed(line="ltcg_exempt", section="10(38)", rate=Decimal(0), cost_for_tax=cost, **base)
        if needs_fmv(buy):
            if fmv_nav is None:
                return Assessed(line="ltcg_112a", section="112A", rate=r.rate, cost_for_tax=cost, fmv_missing=True, **base)
            fmv = units * fmv_nav
            return Assessed(line="ltcg_112a", section="112A", rate=r.rate, cost_for_tax=grandfathered_cost(cost, fmv, proceeds),
                            grandfathered=True, fmv=fmv, fmv_nav=fmv_nav, **base)
        return Assessed(line="ltcg_112a", section="112A", rate=r.rate, cost_for_tax=cost, **base)
    if r.indexation:
        indexed = tax_rules.indexed_cost(cost, buy, sell)
        if indexed is not None:
            return Assessed(line="ltcg_112_indexed", section="112", rate=r.rate, cost_for_tax=indexed, indexed=True, **base)
        return Assessed(line="ltcg_112_indexed", section="112", rate=r.rate, cost_for_tax=cost, **base)
    return Assessed(line="ltcg_112" if r.section == "112" else "stcg_slab", section=r.section, rate=r.rate,
                    cost_for_tax=cost, **base)


def assess_realised(r: Realised, scheme: Any, fmv: dict[int, Decimal], split_period: bool = False) -> Assessed:
    tax_class = r.tax_class or tax_rules.scheme_tax_class(scheme, r.sell_date)
    nav = fmv_for(fmv, r.scheme_id, getattr(r, "folio_id", None), r.buy_date)
    return assess(tax_class, r.term, r.buy_date, r.sell_date, r.units, r.cost, r.proceeds, nav, split_period)


def assess_open(scheme: Any, buy: date, units: Decimal, cost: Decimal, value: Decimal, today: date,
                fmv: dict[int, Decimal], folio_id: int | None = None) -> Assessed:
    """An open lot valued as if sold today."""
    tax_class = tax_rules.scheme_tax_class(scheme, today)
    held = tax_rules.term(tax_class, buy, today, tax_rules.is_listed(scheme))
    return assess(tax_class, held, buy, today, units, cost, value, fmv_for(fmv, scheme.id, folio_id, buy))


def rate_label(rate: Decimal | None) -> str:
    if rate is None:
        return "Slab"
    pct = (rate * 100).normalize()
    return f"{pct:f}%"


def lot_fields(a: Assessed) -> dict:
    """The tax columns every gains row carries."""
    return {
        "line": a.line, "section": a.section or "Slab", "rate": rate_label(a.rate), "period": a.period,
        "acquired": a.acquired, "grandfathered": a.grandfathered, "fmv_missing": a.fmv_missing, "indexed": a.indexed,
        "fmv_nav": None if a.fmv_nav is None else round(float(a.fmv_nav), 4), "fmv": money(a.fmv),
        "cost_for_tax": money(a.cost_for_tax), "taxable_gain": float(q2(a.proceeds) - q2(a.cost_for_tax)),
    }


# ------------------------------------------------------------------ a year's sales

@dataclass
class Sold:
    realised: Realised
    scheme: Any
    assessed: Assessed


def sales_in(book: Book, start: date, end: date, fmv: dict[int, Decimal]) -> list[Sold]:
    split = year_straddles_budget(start, end)
    out = []
    for r in book.realised:
        if start <= r.sell_date <= end:
            s = book.schemes[r.scheme_id]
            out.append(Sold(r, s, assess_realised(r, s, fmv, split)))
    return out


def schedule_cg(sales: list[Sold], fy_start: int) -> dict:
    """Schedule CG in short: one line per section (and per part of 2024-25), with sale value, cost, cost for
    tax and gain, plus the 112A exemption for the year. The exemption is per investor: `exemption_used` and
    `ltcg_112a_taxable` add up each investor's own, and `by_client` has them one by one."""
    lines: dict[tuple[str, str | None], dict] = {}
    for s in sales:
        a = s.assessed
        key = (a.line, a.period)
        line = lines.get(key)
        if line is None:
            line = lines[key] = {"line": a.line, "label": LINES[a.line], "period": a.period,
                                 "section": a.section or "Slab", "rate": rate_label(a.rate),
                                 "lots": 0, "proceeds": ZERO, "cost": ZERO, "cost_for_tax": ZERO,
                                 "gain": ZERO, "taxable_gain": ZERO, "profit": ZERO, "loss": ZERO}
        proceeds, cost, cft = q2(a.proceeds), q2(a.cost), q2(a.cost_for_tax)
        line["lots"] += 1
        line["proceeds"] += proceeds
        line["cost"] += cost
        line["cost_for_tax"] += cft
        line["gain"] += proceeds - cost
        line["taxable_gain"] += proceeds - cft
        if proceeds - cft >= 0:
            line["profit"] += proceeds - cft
        else:
            line["loss"] += proceeds - cft
    order = list(LINES)
    rows = sorted(lines.values(), key=lambda x: (order.index(x["line"]), x["period"] != "before"))
    out_rows = [{k: (float(v) if isinstance(v, Decimal) else v) for k, v in row.items()} for row in rows]
    ltcg_112a = sum((row["taxable_gain"] for row in rows if row["line"] == "ltcg_112a"), ZERO)
    exemption_limit = tax_rules.equity_exemption_for_year(fy_start)
    # the exemption is each investor's own: work it out per investor and add up
    per_investor: dict[int, Decimal] = defaultdict(lambda: ZERO)
    for s in sales:
        if s.assessed.line == "ltcg_112a":
            per_investor[s.realised.client_id] += q2(s.assessed.proceeds) - q2(s.assessed.cost_for_tax)
    by_client = {}
    for cid, gain in per_investor.items():
        used = min(exemption_limit, max(gain, ZERO))
        by_client[cid] = {"ltcg_112a": float(gain), "exemption_used": float(used), "ltcg_112a_taxable": float(gain - used)}
    exempt = sum((Decimal(str(c["exemption_used"])) for c in by_client.values()), ZERO)
    taxable_112a = sum((Decimal(str(c["ltcg_112a_taxable"])) for c in by_client.values()), ZERO)

    def total(prefix: str) -> float:
        return float(sum((row["taxable_gain"] for row in rows if row["line"].startswith(prefix)
                          and row["line"] != "ltcg_exempt"), ZERO))

    return {
        "lines": out_rows,
        "short_term": total("stcg"), "long_term": total("ltcg"),
        "ltcg_112a": float(ltcg_112a), "exemption_limit": float(exemption_limit), "exemption_used": float(exempt),
        "ltcg_112a_taxable": float(taxable_112a), "investors": len(by_client), "by_client": by_client,
    }


# ------------------------------------------------------------------ Schedule 112A

def utility_name(name: str | None) -> str:
    """A scheme name the utility takes: letters, digits and spaces only."""
    return re.sub(r"\s+", " ", re.sub(r"[^A-Za-z0-9 ]+", " ", name or "")).strip()


def utility_isin(isin: str | None) -> str:
    """The ISIN, or INNOTAVAILAB when there is none the utility would take (12 characters starting IN)."""
    isin = (isin or "").strip().upper()
    return isin if re.fullmatch(r"IN[A-Z0-9]{10}", isin) else NO_ISIN


def transferred(sell: date) -> str:
    """Column 1b: BE for a sale before 23 Jul 2024, AE on or after it."""
    return ACQUIRED_BEFORE if sell < tax_rules.BUDGET_2024 else ACQUIRED_AFTER


def schedule_112a(sales: list[Sold]) -> list[dict]:
    """Schedule 112A rows per investor, as the e-filing utility takes them.

    Units bought on or before 31 Jan 2018 (BE) are ISIN-wise: one row per ISIN, day sold and 31 Jan 2018 NAV,
    split by whether the actual cost or that value wins, so the return's own sums (column 9 = lower of 6 and
    11, column 7 = higher of 8 and 9) give the gain worked out lot by lot (to the rupee: the utility rounds
    columns 6, 11, 13 and 14). Units bought after it (AE) are one consolidated row per investor (and per part
    of 2024-25): ISIN INNOTREQUIRD, name CONSOLIDATED, no units or sale price."""
    groups: dict[tuple, dict] = {}
    for s in sales:
        a = s.assessed
        if a.line != "ltcg_112a":
            continue
        r = s.realised
        if a.acquired == ACQUIRED_BEFORE:
            wins = "fmv" if a.fmv is not None and a.cost_for_tax > a.cost else "cost"
            key = (r.client_id, ACQUIRED_BEFORE, s.scheme.id, a.period, r.sell_date, a.fmv_nav, wins, a.fmv_missing)
        else:
            key = (r.client_id, ACQUIRED_AFTER, a.period, transferred(r.sell_date))
        g = groups.get(key)
        if g is None:
            g = groups[key] = {"client_id": r.client_id, "acquired": a.acquired, "period": a.period,
                               "transferred": transferred(r.sell_date), "scheme": s.scheme, "schemes": set(),
                               "units": ZERO, "proceeds": ZERO, "cost": ZERO, "fmv_nav": a.fmv_nav,
                               "fmv_missing": a.fmv_missing, "sell_date": r.sell_date if a.acquired == ACQUIRED_BEFORE else None,
                               "taxable_gain": ZERO, "lots": 0}
        g["schemes"].add(s.scheme.name)
        g["units"] += r.units
        g["proceeds"] += q2(a.proceeds)
        g["cost"] += q2(a.cost)
        g["taxable_gain"] += q2(a.proceeds) - q2(a.cost_for_tax)
        g["lots"] += 1
    rows = []
    for g in groups.values():
        cost = g["cost"]
        if g["acquired"] == ACQUIRED_BEFORE:
            scheme = g["scheme"]
            units = q4(g["units"])
            price = q4(g["proceeds"] / g["units"]) if g["units"] else ZERO
            full = rupees(units * price)  # column 6 = 4 x 5, to the rupee
            fmv_nav = q4(g["fmv_nav"]) if g["fmv_nav"] is not None else None
            fmv_total = rupees(units * fmv_nav) if fmv_nav is not None else None  # column 11 = 4 x 10
            col9 = min(full, fmv_total) if fmv_total is not None else None
            col7 = max(cost, col9) if col9 is not None else cost
            isin, name = utility_isin(getattr(scheme, "isin", None)), utility_name(scheme.name)
            scheme_id, scheme_name = scheme.id, scheme.name
        else:
            units = price = fmv_nav = fmv_total = col9 = None
            full = rupees(g["proceeds"])
            col7 = cost
            isin, name, scheme_id, scheme_name = AE_ISIN, AE_NAME, None, None
        expenses = ZERO
        deductions = rupees(col7 + expenses)
        rows.append({
            "client_id": g["client_id"], "scheme_id": scheme_id, "scheme": scheme_name, "schemes": sorted(g["schemes"]),
            "lots": g["lots"], "period": g["period"], "transferred": g["transferred"], "sell_date": g["sell_date"],
            "fmv_missing": g["fmv_missing"], "acquired": g["acquired"], "isin": isin, "name": name,
            "units": None if units is None else float(units),
            "sale_price": None if price is None else float(price),
            "full_value": float(full),
            "cost_without_indexation": float(col7),
            "cost": float(cost),
            "lower_of_6_and_11": None if col9 is None else float(col9),
            "fmv_per_unit": None if fmv_nav is None else float(fmv_nav),
            "fmv_total": None if fmv_total is None else float(fmv_total),
            "expenses": float(expenses),
            "deductions": float(deductions),
            "balance": float(full - deductions),
            "taxable_gain": float(g["taxable_gain"]),  # lot by lot, before the utility's rounding
        })
    return sorted(rows, key=lambda x: (x["client_id"], x["period"] != "before", x["acquired"] != "BE",
                                       x["scheme"] or "", x["sell_date"] or date.min))


def _num(v: Any, places: int = 2) -> str:
    if v is None:
        return ""
    if places == 0:
        return str(rupees(Decimal(str(v))))
    return f"{Decimal(str(v)):.{places}f}"


def schedule_112a_cells(row: dict, fy_start: int | None = None) -> list[str]:
    """One Schedule 112A row as the utility's CSV cells, in columns_112a(fy_start) order. Columns 4, 5 and 9
    to 11 are blank for units bought after 31 Jan 2018 (and for BE units whose 31 Jan 2018 NAV is missing)."""
    before = row["acquired"] == ACQUIRED_BEFORE
    has_fmv = before and row["fmv_total"] is not None
    cells = [
        row["acquired"], row["isin"], row["name"],
        _num(row["units"], 4) if before else "", _num(row["sale_price"], 4) if before else "",
        _num(row["full_value"], 0), _num(row["cost_without_indexation"]), _num(row["cost"]),
        _num(row["lower_of_6_and_11"], 0) if has_fmv else "", _num(row["fmv_per_unit"], 4) if has_fmv else "",
        _num(row["fmv_total"], 0) if has_fmv else "", _num(row["expenses"]), _num(row["deductions"], 0),
        _num(row["balance"], 0),
    ]
    if fy_start is not None and fy_start >= TRANSFERRED_FROM_FY:
        cells.insert(1, row.get("transferred") or ACQUIRED_AFTER)
    return cells


def schedule_112a_csv(rows: list[dict], fy_start: int) -> str:
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\r\n")
    w.writerow(columns_112a(fy_start))
    for row in rows:
        w.writerow(schedule_112a_cells(row, fy_start))
    return buf.getvalue()


# ------------------------------------------------------------------ detailed rows and the package files

REALISED_COLUMNS: list[tuple[str, str]] = [
    ("client", "Investor"), ("pan", "PAN"), ("scheme", "Scheme"), ("isin", "ISIN"), ("folio_no", "Folio"),
    ("buy_date", "Bought on"), ("sell_date", "Sold on"), ("days_held", "Days held"), ("units", "Units"),
    ("proceeds", "Sale value"), ("cost", "Cost"), ("fmv_nav", "NAV on 31 Jan 2018"), ("fmv", "Value on 31 Jan 2018"),
    ("cost_for_tax", "Cost for tax"), ("gain", "Gain"), ("taxable_gain", "Taxable gain"), ("term", "Term"),
    ("asset", "Taxed as"), ("section", "Section"), ("rate", "Rate"), ("period", "Sold (2024-25)"),
    ("grandfathered", "Grandfathered"), ("indexed", "Indexed"),
]
UNREALISED_COLUMNS: list[tuple[str, str]] = [
    ("client", "Investor"), ("scheme", "Scheme"), ("folio_no", "Folio"), ("buy_date", "Bought on"),
    ("units", "Units"), ("cost", "Cost"), ("value", "Value today"), ("gain", "Gain"), ("cost_for_tax", "Cost for tax"),
    ("taxable_gain", "Taxable gain if sold today"), ("term", "Term if sold today"), ("asset", "Taxed as"),
    ("elss", "ELSS"), ("locked", "Locked in"), ("unlock_date", "Lock-in ends"),
]
CG_COLUMNS: list[tuple[str, str]] = [
    ("label", "Line"), ("period", "Sold (2024-25)"), ("section", "Section"), ("rate", "Rate"), ("lots", "Lots"),
    ("proceeds", "Sale value"), ("cost", "Cost"), ("cost_for_tax", "Cost for tax"), ("gain", "Gain"),
    ("taxable_gain", "Taxable gain"), ("profit", "Profits"), ("loss", "Losses"),
]
PERIODS = {"before": "Before 23 Jul 2024", "after": "On or after 23 Jul 2024", None: ""}


def _cell(key: str, value: Any) -> Any:
    if key == "period":
        return PERIODS.get(value, value or "")
    if isinstance(value, bool):
        return "Yes" if value else ""
    if key == "term" and value in ("short", "long"):
        return "Long term" if value == "long" else "Short term"
    if key == "asset" and value in ("equity", "other"):
        return "Equity" if value == "equity" else "Non-equity"
    return "" if value is None else value


def rows_csv(rows: list[dict], columns: list[tuple[str, str]]) -> str:
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\r\n")
    w.writerow([label for _, label in columns])
    for row in rows:
        w.writerow([_cell(k, row.get(k)) for k, _ in columns])
    return buf.getvalue()


def package_xlsx(package: dict, realised: list[dict], s112a: list[dict], unrealised: list[dict]) -> bytes:
    """The tax package as one workbook: Summary, Schedule CG, Schedule 112A, Realised lots, Unrealised lots."""
    from openpyxl import Workbook
    from openpyxl.styles import Font
    from openpyxl.utils import get_column_letter

    wb = Workbook()
    bold = Font(bold=True)

    def sheet(title: str, header: list[str], body: list[list[Any]], first: bool = False):
        ws = wb.active if first else wb.create_sheet()
        ws.title = title
        ws.append(header)
        for c in ws[1]:
            c.font = bold
        for line in body:
            ws.append(line)
        for i, label in enumerate(header, start=1):
            ws.column_dimensions[get_column_letter(i)].width = min(max(12, len(str(label)) + 2), 48)
        ws.freeze_panes = "A2"
        return ws

    cg = package["schedule_cg"]
    summary = [
        ["Investor", package["client"]["name"]], ["PAN", package["client"].get("pan") or ""],
        ["Financial year", package["fy"]], ["Assessment year", package["assessment_year"]],
        ["Sold between", f"{package['start']} and {package['end']}"],
        ["Funds counted", package["held_label"]],
        ["Short-term gain (after grandfathering and indexation)", cg["short_term"]],
        ["Long-term gain (after grandfathering and indexation)", cg["long_term"]],
        ["Section 112A gain", cg["ltcg_112a"]],
        ["Section 112A exemption used (the investor's own, for the year)", cg["exemption_used"]],
        ["Section 112A gain above the exemption", cg["ltcg_112a_taxable"]],
        ["Unrealised gain (if all sold today)", package["unrealised"]["gain"]],
        ["ELSS value still locked in", package["unrealised"]["elss_locked"]["value"]],
        [], ["Note", package["disclaimer"]],
    ]
    summary += [["Check", w] for w in package["warnings"]]
    ws = sheet("Summary", ["Item", "Value"], summary, first=True)
    ws.column_dimensions["A"].width = 52
    ws.column_dimensions["B"].width = 40
    sheet("Schedule CG", [label for _, label in CG_COLUMNS],
          [[_cell(k, line.get(k)) for k, _ in CG_COLUMNS] for line in cg["lines"]])
    fy_start = int(package["fy"].split("-")[0])
    sheet("Schedule 112A", columns_112a(fy_start),
          [[_xl(v) for v in schedule_112a_cells(row, fy_start)] for row in s112a])
    sheet("Realised lots", [label for _, label in REALISED_COLUMNS],
          [[_cell(k, row.get(k)) for k, _ in REALISED_COLUMNS] for row in realised])
    sheet("Unrealised lots", [label for _, label in UNREALISED_COLUMNS],
          [[_cell(k, row.get(k)) for k, _ in UNREALISED_COLUMNS] for row in unrealised])
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def _xl(v: str) -> Any:
    """CSV text back to a number for the workbook, so the sheet adds up."""
    try:
        return float(v) if v not in ("", None) and v.replace(".", "", 1).lstrip("-").isdigit() else v
    except (AttributeError, ValueError):
        return v


def assessment_year(fy: str) -> str:
    start = int(fy.split("-")[0]) + 1
    return f"{start}-{str(start + 1)[2:]}"


def unrealised_summary(rows: list[dict]) -> dict:
    """Unrealised gains split short or long term, and ELSS locked or free."""

    def blank() -> dict:
        return {"cost": ZERO, "value": ZERO, "gain": ZERO, "short": ZERO, "long": ZERO, "taxable_gain": ZERO, "lots": 0}

    parts: dict[str, dict] = defaultdict(blank)
    for r in rows:
        key = ("elss_locked" if r["locked"] else "elss_free") if r.get("elss") else "not_elss"
        for b in (parts[key], parts["total"]):
            cost, value = Decimal(str(r["cost"])), Decimal(str(r["value"]))
            b["cost"] += cost
            b["value"] += value
            b["gain"] += value - cost
            b[r["term"]] += value - cost
            b["taxable_gain"] += Decimal(str(r["taxable_gain"]))
            b["lots"] += 1

    def out(b: dict) -> dict:
        return {k: (v if isinstance(v, int) else float(v)) for k, v in b.items()}

    total = out(parts["total"])
    return {**total, "elss_locked": out(parts["elss_locked"]), "elss_free": out(parts["elss_free"]),
            "not_elss": out(parts["not_elss"])}


__all__ = [
    "ACQUIRED_AFTER", "ACQUIRED_BEFORE", "AE_ISIN", "AE_NAME", "DISCLAIMER", "GRANDFATHER_DAY", "LINES", "NO_ISIN",
    "SCHEDULE_112A_COLUMNS", "TRANSFERRED_COLUMN", "Assessed", "FmvTable", "Sold", "TaxBook", "apply_with_mergers",
    "assess", "assess_open", "assess_realised", "assessment_year", "build_tax_book", "columns_112a", "fmv_for",
    "fmv_navs", "grandfathered_cost", "lot_fields", "merger_side", "package_xlsx", "rows_csv", "sales_in",
    "schedule_112a", "schedule_112a_cells", "schedule_112a_csv", "schedule_cg", "unrealised_summary",
]
