"""Indian capital gains rules for mutual fund units, in one place.

Everything that decides how a sale of units is taxed lives here: which tax class a fund falls in,
how long units must be held to be long term, the rates and the yearly exemption, and the cost
inflation index. The portfolio maths (services/portfolio.py) and the reports ask this module; none
of them carry their own copy of a rule.

Every rule that changed is looked up by the date it applies to: the class and the rates by the
date of sale (transfer), the "specified mutual fund" treatment by the date of purchase as well.

Tax classes
- equity: an equity-oriented fund, at least 65% in shares of Indian listed companies (ELSS,
  equity funds, aggressive hybrid, arbitrage, equity savings, most balanced advantage funds, equity
  index funds and ETFs), or a fund of funds that puts at least 90% into such ETFs.
- specified_mf (section 50AA): for a sale before 1 Apr 2025, a fund with at most 35% in Indian
  shares; for a sale on or after 1 Apr 2025 (Finance (No. 2) Act 2024), a fund with more than 65%
  in debt and money market instruments, or a fund of funds with at least 65% in such funds. Units
  bought on or after 1 Apr 2023 are always short term and taxed at the investor's slab.
- other: everything else (balanced hybrid, multi asset, gold and silver funds, overseas funds
  under the 2025 definition, specified funds' units bought before 1 Apr 2023).

Holding periods (months held, "more than" makes it long term)
- equity: 12.
- other, sold before 23 Jul 2024: 36. Sold on or after 23 Jul 2024: 12 for listed units (ETFs),
  24 for the rest.
- specified_mf bought on or after 1 Apr 2023: never long term.

Rates (by date of sale; surcharge and cess left out)
- equity short term (111A): 15% before 23 Jul 2024, 20% from then.
- equity long term (112A): 10% before 23 Jul 2024, 12.5% from then, on gains above the yearly
  exemption of Rs 1 lakh, Rs 1.25 lakh from 23 Jul 2024 (and for the whole of 2024-25 onwards).
- other long term: 20% with indexation before 23 Jul 2024, 12.5% without from then.
- other short term and specified_mf: slab (rate None).

The fund's equity share decides its class. When the caller has the real share (from a fact sheet)
it should pass it; otherwise a typical share for the AMFI category is assumed, which is right for
most funds of the category and wrong for a few (a balanced advantage fund that runs below 65%
equity, a multi-asset fund above it). A working tool, not tax advice.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from functools import lru_cache
from typing import Any

EQUITY, SPECIFIED, OTHER = "equity", "specified_mf", "other"
TAX_CLASSES = (EQUITY, SPECIFIED, OTHER)

SPECIFIED_FROM = date(2023, 4, 1)  # units bought on or after this day of a specified MF: always short term
BUDGET_2024 = date(2024, 7, 23)  # new holding periods, rates and exemption for transfers on or after this day
SPECIFIED_2025 = date(2025, 4, 1)  # the new "specified mutual fund" definition, for transfers on or after this day

EQUITY_MIN = Decimal(65)  # equity-oriented: at least this % in Indian listed shares
SPECIFIED_EQUITY_MAX = Decimal(35)  # specified MF before 1 Apr 2025: at most this % in Indian shares
SPECIFIED_DEBT_MIN = Decimal(65)  # specified MF from 1 Apr 2025: more than this % in debt
FOF_EQUITY_MIN = Decimal(90)  # a fund of funds is equity-oriented with at least this % in equity ETFs

# Cost inflation index (base year 2001-02 = 100), by the year a financial year starts.
CII: dict[int, int] = {
    2001: 100, 2002: 105, 2003: 109, 2004: 113, 2005: 117, 2006: 122, 2007: 129, 2008: 137, 2009: 148,
    2010: 167, 2011: 184, 2012: 200, 2013: 220, 2014: 240, 2015: 254, 2016: 264, 2017: 272, 2018: 280,
    2019: 289, 2020: 301, 2021: 317, 2022: 331, 2023: 348, 2024: 363, 2025: 376,
}


# ------------------------------------------------------------------ fund class

@dataclass(frozen=True)
class Mix:
    """What a fund holds, in % of its assets."""

    equity: Decimal  # shares of Indian listed companies (for a fund of funds: units of equity ETFs)
    debt: Decimal  # debt and money market (for a fund of funds: units of debt funds)
    fof: bool = False
    listed: bool = False  # an ETF, traded on an exchange


# typical mixes of the AMFI sub-categories that are not plain equity or plain debt
HYBRID_MIX: list[tuple[str, int, int]] = [
    ("aggressive", 72, 28),
    ("arbitrage", 70, 30),  # hedged shares still count towards the 65%
    ("equity savings", 70, 30),
    ("balanced advantage", 66, 34),  # most keep at least 65% gross equity for tax; pass the real share if not
    ("dynamic asset allocation", 66, 34),
    ("conservative", 20, 80),
    ("balanced hybrid", 50, 50),
    ("multi asset", 50, 25),
]

MONTHS = r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*"
DEBT_WORDS = re.compile(
    r"\b(debt|bond|gilt|g-?sec|sdl|t-?bill|liquid|money market|overnight|income|crisil[\s-]*ibx|aaa|nbfc|hfc|"
    r"target maturity|corporate bond|psu bond|psu debt|treasury|duration|floater|credit)\b"
    # a target maturity index fund: "... Index - Sep 2027 Fund", "... Dec 2026 Index Fund"
    rf"|\bindex\b[\s-]*{MONTHS}[\s-]+20\d\d\b|\b{MONTHS}[\s-]+20\d\d[\s-]+index\b",
    re.IGNORECASE)
# Gold and silver only: a "Commodities" fund (ICICI Prudential Commodities, Nifty Commodities index) holds
# shares of Indian commodity companies and is an equity fund.
COMMODITY_WORDS = re.compile(r"\b(gold|silver|precious)\b", re.IGNORECASE)
FOREIGN_WORDS = re.compile(r"\b(overseas|global|international|world|nasdaq|s&p|us|u\.s\.|usa|america\w*|hang seng|"
                           r"china|japan|taiwan|europe\w*|emerging markets?|feeder|fang\+?|msci)\b", re.IGNORECASE)
# Fund houses whose name says India; their name alone does not make a fund Indian.
AMC_INDIA = re.compile(r"^\s*(nippon|invesco|franklin|pgim|bank of)\s+india\b", re.IGNORECASE)
# What an Indian equity index name says (MSCI India, S&P BSE Sensex, Nifty ...).
INDIA_MARKET = re.compile(r"\b(india|bharat|nifty|sensex|bse)\b", re.IGNORECASE)
EQUITY_WORDS = re.compile(r"\b(nifty|sensex|bse|equity|midcap|mid cap|smallcap|small cap|largecap|large cap|"
                          r"flexi ?cap|multi ?cap|value|momentum|quality|alpha|low vol\w*|dividend|cpse|bank\w*|"
                          r"it|pharma|infra\w*|consumption|psu bank|shariah|commodit\w*)\b", re.IGNORECASE)


def is_foreign(name: str) -> bool:
    """The name says the fund holds overseas assets (US, Japan, Nasdaq, Hang Seng ...) and not an Indian
    index: "MSCI India ETF" and "S&P BSE Sensex" are Indian; "Nippon India Japan Equity" is not."""
    if not FOREIGN_WORDS.search(name):
        return False
    return not INDIA_MARKET.search(AMC_INDIA.sub("", name))


def _hint(name: str) -> str:
    """What a fund's name says it holds: commodity, foreign, debt, equity or ''."""
    if COMMODITY_WORDS.search(name):
        return "commodity"
    if is_foreign(name):
        return "foreign"
    if DEBT_WORDS.search(name):
        return "debt"
    if EQUITY_WORDS.search(name):
        return "equity"
    return ""


@lru_cache(maxsize=4096)
def typical_mix(category: str | None, sub_category: str | None = None, name: str | None = None,
                is_elss: bool = False) -> Mix:
    """The usual mix of a fund of this AMFI category (Equity | Debt | Hybrid | Other, plus the
    sub-category such as 'Aggressive Hybrid Fund' or 'FoF Overseas'), helped by its name."""
    cat = (category or "").strip().lower()
    sub = (sub_category or "").strip().lower()
    name = name or ""
    text = f"{sub} {name.lower()}"
    fof = "fof" in text or "fund of fund" in text or "fund-of-fund" in text
    listed = bool(re.search(r"\betfs?\b", sub) or re.search(r"\betfs?\b", name, re.IGNORECASE)) and not fof
    if is_elss or "elss" in sub:
        return Mix(Decimal(95), Decimal(5))
    if fof:
        hint = _hint(name) or ("foreign" if "overseas" in sub else "")
        if hint == "equity" and re.search(r"\betfs?\b", name, re.IGNORECASE):
            return Mix(Decimal(95), Decimal(5), fof=True)  # a fund of funds of Indian equity ETFs
        if hint == "debt":
            return Mix(Decimal(0), Decimal(95), fof=True)
        if hint in ("commodity", "foreign"):
            return Mix(Decimal(0), Decimal(5), fof=True)
        return Mix(Decimal(0), Decimal(40), fof=True)  # an asset allocator: units of active funds of every kind
    if cat == "equity":
        # AMFI files some overseas funds (US Bluechip, Japan Equity, S&P 500 ETF) and a few gold and silver
        # ETFs under Equity; they hold no Indian shares, so they are "other", not equity-oriented.
        if COMMODITY_WORDS.search(name) or is_foreign(name):
            return Mix(Decimal(0), Decimal(0), listed=listed)
        return Mix(Decimal(95), Decimal(5), listed=listed)
    if cat == "debt":
        return Mix(Decimal(0), Decimal(100), listed=listed)
    if cat == "hybrid":
        for key, eq, debt in HYBRID_MIX:
            if key in sub:
                return Mix(Decimal(eq), Decimal(debt), listed=listed)
        return Mix(Decimal(50), Decimal(50), listed=listed)
    # Other: index funds, ETFs, solution-oriented funds; the name says what they track
    hint = _hint(name) or ("commodity" if COMMODITY_WORDS.search(sub) else "foreign" if FOREIGN_WORDS.search(sub) else "")
    if hint == "commodity" or hint == "foreign":
        return Mix(Decimal(0), Decimal(0), listed=listed)
    if hint == "debt":
        return Mix(Decimal(0), Decimal(100), listed=listed)
    if "retirement" in sub or "child" in sub or "life cycle" in sub:
        low = name.lower()
        if "conservative" in low or "debt" in low or "income" in low:
            return Mix(Decimal(20), Decimal(80))
        if "hybrid" in low and "aggressive" not in low:
            return Mix(Decimal(50), Decimal(50))
        return Mix(Decimal(80), Decimal(20))
    if hint == "equity" or "index" in sub or listed:
        return Mix(Decimal(100), Decimal(0), listed=listed)
    return Mix(Decimal(50), Decimal(50), listed=listed)


def _dec(value: Any) -> Decimal | None:
    return None if value is None else Decimal(str(value))


def fund_tax_class(category: str | None, sub_category: str | None = None, *, name: str | None = None,
                   equity_share: Any = None, debt_share: Any = None, is_elss: bool = False,
                   sale_date: date | None = None) -> str:
    """equity | specified_mf | other for a sale on `sale_date` (today when None).

    equity_share: % of the fund in Indian listed shares (for a fund of funds, in units of Indian
    equity ETFs); debt_share: % in debt and money market. Either one left out is taken from the
    category's typical mix (with an equity share given, debt is what is left, unless the fund
    holds gold or overseas assets)."""
    sale_date = sale_date or date.today()
    mix = typical_mix(category, sub_category, name, is_elss)
    equity, debt = _dec(equity_share), _dec(debt_share)
    if equity is not None and debt is None:
        no_debt_rest = mix.equity + mix.debt < 90  # gold, overseas: what is not equity is not debt either
        debt = mix.debt if no_debt_rest else max(Decimal(0), Decimal(100) - equity)
    equity = mix.equity if equity is None else equity
    debt = mix.debt if debt is None else debt
    if is_elss:
        return EQUITY
    if equity >= (FOF_EQUITY_MIN if mix.fof else EQUITY_MIN):
        return EQUITY
    if sale_date < SPECIFIED_2025:
        return SPECIFIED if equity <= SPECIFIED_EQUITY_MAX else OTHER
    if mix.fof:
        return SPECIFIED if debt >= SPECIFIED_DEBT_MIN else OTHER
    return SPECIFIED if debt > SPECIFIED_DEBT_MIN else OTHER


def scheme_tax_class(scheme: Any, sale_date: date | None = None, equity_share: Any = None,
                     debt_share: Any = None) -> str:
    """fund_tax_class for a Scheme row (or anything with category, sub_category, name, is_elss)."""
    return fund_tax_class(
        getattr(scheme, "category", None), getattr(scheme, "sub_category", None), name=getattr(scheme, "name", None),
        equity_share=equity_share, debt_share=debt_share, is_elss=bool(getattr(scheme, "is_elss", False)),
        sale_date=sale_date,
    )


def gains_asset(tax_class: str) -> str:
    """The capital gains statement's bucket: "equity" (111A / 112A, with the yearly exemption) or "other"."""
    return "equity" if tax_class == EQUITY else "other"


def scheme_gains_asset(scheme: Any, sale_date: date | None = None) -> str:
    """gains_asset for a Scheme sold (or valued as if sold) on `sale_date`."""
    return gains_asset(scheme_tax_class(scheme, sale_date))


def is_listed(scheme: Any) -> bool:
    return typical_mix(getattr(scheme, "category", None), getattr(scheme, "sub_category", None),
                       getattr(scheme, "name", None), bool(getattr(scheme, "is_elss", False))).listed


# ------------------------------------------------------------------ holding period

def add_months(d: date, months: int) -> date:
    y, m = divmod(d.month - 1 + months, 12)
    year, month = d.year + y, m + 1
    for day in (d.day, 30, 29, 28):
        try:
            return date(year, month, day)
        except ValueError:
            continue
    raise ValueError(d)


def holding_months(tax_class: str, buy: date, sell: date, listed: bool = False) -> int | None:
    """Months units must be held for more than to be long term; None when they never are."""
    if tax_class == EQUITY:
        return 12
    if tax_class == SPECIFIED and buy >= SPECIFIED_FROM:
        return None
    if sell < BUDGET_2024:
        return 36
    return 12 if listed else 24


def term(tax_class: str, buy: date, sell: date, listed: bool = False) -> str:
    """short | long."""
    months = holding_months(tax_class, buy, sell, listed)
    if months is None:
        return "short"
    return "long" if sell > add_months(buy, months) else "short"


def scheme_term(scheme: Any, buy: date, sell: date) -> str:
    return term(scheme_tax_class(scheme, sell), buy, sell, is_listed(scheme))


# ------------------------------------------------------------------ rates

@dataclass(frozen=True)
class Rate:
    rate: Decimal | None  # None: taxed at the investor's slab
    indexation: bool = False
    exemption: Decimal = Decimal(0)  # yearly exemption on long-term gains of equity funds (112A)
    section: str = ""

    @property
    def slab(self) -> bool:
        return self.rate is None


def rate(tax_class: str, holding: str, sale: date, buy: date | None = None) -> Rate:
    """The rate on a gain of `holding` (short | long) on units of `tax_class` sold on `sale`."""
    new = sale >= BUDGET_2024
    if tax_class == SPECIFIED and (buy is None or buy >= SPECIFIED_FROM):
        return Rate(None, section="50AA")
    if tax_class == EQUITY:
        if holding == "short":
            return Rate(Decimal("0.20") if new else Decimal("0.15"), section="111A")
        return Rate(Decimal("0.125") if new else Decimal("0.10"), exemption=equity_exemption(sale), section="112A")
    if holding == "short":
        return Rate(None)
    return Rate(Decimal("0.125"), section="112") if new else Rate(Decimal("0.20"), indexation=True, section="112")


def equity_exemption(sale: date) -> Decimal:
    """Long-term gains of equity funds free of tax in a year: Rs 1 lakh, Rs 1.25 lakh from 23 Jul 2024."""
    return Decimal(125000) if sale >= BUDGET_2024 else Decimal(100000)


def equity_exemption_for_year(fy_start: int) -> Decimal:
    """The exemption for a whole financial year (2024-25 onwards: Rs 1.25 lakh for the year)."""
    return Decimal(125000) if fy_start >= 2024 else Decimal(100000)


# ------------------------------------------------------------------ cost inflation index

def fy_start(d: date) -> int:
    return d.year if d.month >= 4 else d.year - 1


def cii(when: date | int) -> int | None:
    """Cost inflation index of a financial year (a date in it, or the year it starts); None when not
    published. Years before 2001-02 use 2001-02 (cost is then the fair value on 1 Apr 2001)."""
    year = fy_start(when) if isinstance(when, date) else int(when)
    year = max(year, 2001)
    return CII.get(year)


def indexed_cost(cost: Decimal, buy: date, sell: date) -> Decimal | None:
    """Cost raised by inflation from the year bought to the year sold; None without both indices."""
    a, b = cii(buy), cii(sell)
    if a is None or b is None:
        return None
    return (Decimal(cost) * b / a).quantize(Decimal("0.01"))


# ------------------------------------------------------------------ one sale

@dataclass(frozen=True)
class Treatment:
    tax_class: str
    term: str
    months: int | None
    rate: Rate


def treatment(scheme: Any, buy: date, sell: date, equity_share: Any = None, debt_share: Any = None) -> Treatment:
    """Everything about how a lot of `scheme` bought on `buy` and sold on `sell` is taxed."""
    cls = scheme_tax_class(scheme, sell, equity_share, debt_share)
    listed = is_listed(scheme)
    held = term(cls, buy, sell, listed)
    return Treatment(cls, held, holding_months(cls, buy, sell, listed), rate(cls, held, sell, buy))


__all__ = [
    "BUDGET_2024", "CII", "EQUITY", "OTHER", "SPECIFIED", "SPECIFIED_2025", "SPECIFIED_FROM", "TAX_CLASSES", "Mix", "Rate",
    "Treatment", "add_months", "cii", "equity_exemption", "equity_exemption_for_year", "fund_tax_class", "gains_asset",
    "holding_months", "indexed_cost", "is_foreign", "is_listed", "rate", "scheme_gains_asset", "scheme_tax_class",
    "scheme_term", "term", "treatment", "typical_mix",
]
