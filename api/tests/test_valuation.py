"""Valuation on past dates, money in and out, data gaps and the tax rules (P24).

Database tests run inside one transaction that is rolled back, under a firm made for the test."""

from datetime import date
from decimal import Decimal as D
from itertools import count
from types import SimpleNamespace as NS

import pytest
from sqlalchemy import exists, select
from sqlalchemy.orm import Session

from app.db import engine
from app.deps import Scope
from app.model_parts.jobs import Job
from app.models import Client, Firm, Folio, NavHistory, Scheme, Transaction
from app.routers import portfolio as portfolio_router
from app.services import nav_lookup, portfolio, tax_rules
from app.services.portfolio import apply_transactions, build_book
from app.services.rows import aum_history
from app.services.tax_rules import EQUITY, OTHER, SPECIFIED

# ---------------------------------------------------------------- database set-up


class Env:
    def __init__(self, db: Session):
        self.db = db
        firm = Firm(name="Valuation test firm")
        db.add(firm)
        db.flush()
        self.firm_id = firm.id
        self.client = Client(firm_id=firm.id, name="Valuation Test Investor", pan="ABCPV1234Q")
        db.add(self.client)
        db.flush()
        # a scheme with no NAV history of its own, so the test's NAVs are the only ones
        self.scheme = db.scalar(select(Scheme).where(
            Scheme.nav.is_not(None), ~exists().where(NavHistory.scheme_id == Scheme.id)).order_by(Scheme.id).limit(1))
        self.folio = Folio(client_id=self.client.id, amc_id=self.scheme.amc_id, folio_no="VAL-1", held_via="agent")
        db.add(self.folio)
        db.flush()

    def navs(self, *rows: tuple[date, str]) -> None:
        for d, nav in rows:
            self.db.add(NavHistory(scheme_id=self.scheme.id, date=d, nav=D(nav)))
        self.db.flush()

    def txn(self, d: date, kind: str, units: str, nav: str, amount: str | None = None, **kw) -> Transaction:
        t = Transaction(firm_id=self.firm_id, client_id=self.client.id, folio_id=self.folio.id, scheme_id=self.scheme.id,
                        date=d, type=kind, units=D(units), nav=D(nav),
                        amount=D(amount) if amount is not None else D(units) * D(nav), source=kw.pop("source", "manual"),
                        **kw)
        self.db.add(t)
        self.db.flush()
        return t

    def scope(self) -> Scope:
        return Scope(self.firm_id, [self.client.id], None)


@pytest.fixture
def env():
    connection = engine.connect()
    outer = connection.begin()
    session = Session(bind=connection, join_transaction_mode="create_savepoint", expire_on_commit=False)
    yield Env(session)
    session.close()
    outer.rollback()
    connection.close()


@pytest.fixture
def asked(monkeypatch):
    """Records history requests instead of queueing jobs."""
    calls: list[tuple[list[int], str]] = []
    monkeypatch.setattr(nav_lookup, "request_backfill", lambda db, ids, reason="": calls.append((sorted(ids), reason)))
    return calls


MARCH = [(date(2025, 3, 27), "10"), (date(2025, 3, 28), "11"), (date(2025, 3, 31), "12"), (date(2025, 4, 1), "13")]

# ---------------------------------------------------------------- past dates


def test_value_on_31_march_2025_uses_that_days_nav(env, asked):
    env.navs(*MARCH)
    env.txn(date(2025, 1, 10), "purchase", "100", "9")
    book = build_book(env.db, env.scope(), date(2025, 3, 31))
    (h,) = book.open
    assert (h.nav, h.nav_date, h.nav_source) == (D(12), date(2025, 3, 31), "history")
    assert h.value == D(1200) and not h.provisional and not book.provisional
    assert asked == []
    # a Sunday takes the Friday before it
    (h,) = build_book(env.db, env.scope(), date(2025, 3, 30)).open
    assert (h.nav, h.nav_date) == (D(11), date(2025, 3, 28))


def test_missing_history_is_provisional_and_asks_for_it(env, asked):
    env.navs(*MARCH)
    env.txn(date(2025, 1, 10), "purchase", "100", "9")
    book = build_book(env.db, env.scope(), date(2025, 6, 30))  # the last NAV on file is 1 Apr: too old
    (h,) = book.open
    assert h.provisional and book.provisional and book.missing_navs == [env.scheme.id]
    assert (h.nav, h.nav_date) == (D(13), date(2025, 4, 1))  # the most recent price known
    assert asked == [([env.scheme.id], "valuation")]
    # before any history: the purchase's own NAV, never today's
    (h,) = build_book(env.db, env.scope(), date(2025, 2, 1)).open
    assert (h.nav, h.nav_source, h.provisional) == (D(9), "transaction", True)
    out = portfolio_router.summary(env.db, env.scope(), date(2025, 6, 30))
    assert out["provisional"] is True and out["provisional_schemes"][0]["scheme_id"] == env.scheme.id


def test_aum_history_uses_history_and_marks_gaps(env, asked):
    env.navs(*MARCH)
    env.txn(date(2025, 1, 10), "purchase", "100", "9")
    points = aum_history(env.db, env.scope(), 3, today=date(2025, 5, 15))
    by_day = {p["date"]: p for p in points}
    assert by_day[date(2025, 3, 31)]["aum"] == 1200.0 and not by_day[date(2025, 3, 31)]["provisional"]
    assert by_day[date(2025, 2, 28)]["aum"] == 900.0 and by_day[date(2025, 2, 28)]["provisional"]  # no NAV yet
    assert by_day[date(2025, 4, 30)]["aum"] == 1300.0 and by_day[date(2025, 4, 30)]["provisional"]  # 1 Apr is too old
    assert asked == [([env.scheme.id], "aum_history")]


def test_reversed_and_replaced_rows_never_count(env, asked):
    env.txn(date(2025, 1, 10), "purchase", "100", "9")
    env.txn(date(2025, 2, 10), "purchase", "50", "9", rta_status="reversed")  # undone, kept its type
    env.txn(date(2025, 2, 11), "reversed", "40", "9", rta_status="reversed")
    env.txn(date(2025, 2, 12), "replaced", "30", "9", rta_status="replaced")
    (h,) = build_book(env.db, env.scope()).open
    assert h.units == 100
    rows = portfolio_router.transactions(env.db, env.scope(), limit=10)
    assert [r["units"] for r in rows] == [100.0]


def test_oversold_redemption_is_a_data_gap(env, asked):
    env.txn(date(2025, 1, 10), "purchase", "10", "100")
    sale = env.txn(date(2025, 2, 10), "redemption", "15", "110", "1650")
    out = portfolio_router.summary(env.db, env.scope())
    (gap,) = out["data_gaps"]
    assert gap["kind"] == "oversold" and gap["units"] == 5.0 and gap["transaction_id"] == sale.id
    assert gap["folio_no"] == "VAL-1" and gap["date"] == date(2025, 2, 10) and "missing" in gap["message"]


def test_a_cas_merger_is_not_a_sale_in_the_book(env, asked):
    """A CAS prints a scheme merger at market value on both halves: the book (summary, holdings, health)
    must still carry the old cost and purchase date, as the tax book does."""
    new = env.db.scalar(select(Scheme).where(Scheme.nav.is_not(None), Scheme.id != env.scheme.id).order_by(Scheme.id).limit(1))
    env.txn(date(2020, 1, 10), "purchase", "10", "10", source="cas")
    env.txn(date(2025, 6, 1), "switch_out", "10", "30", source="cas", raw_type="SWITCH_OUT_MERGER")
    env.db.add(Transaction(firm_id=env.firm_id, client_id=env.client.id, folio_id=env.folio.id, scheme_id=new.id,
                           date=date(2025, 6, 1), type="switch_in", units=D(6), nav=D(50), amount=D(300), source="cas",
                           raw_type="SWITCH_IN_MERGER"))
    env.db.flush()
    book = build_book(env.db, env.scope())
    assert book.realised == [] and book.merger_notes == []
    (h,) = book.open
    assert h.scheme_id == new.id and h.cost == D(100) and h.first_date == date(2020, 1, 10)
    assert [(lot.date, lot.units) for lot in h.lots] == [(date(2020, 1, 10), D(6))]
    out = portfolio_router.summary(env.db, env.scope())
    assert out["realised_gain"] == 0 and out["cost"] == 100


# ---------------------------------------------------------------- money in and out (pure)


_ids = count(1)


def txn(d, type_, units, nav, amount=None, **kw):
    return NS(id=next(_ids), client_id=1, folio_id=1, scheme_id=1, date=d, type=type_, units=D(units), nav=D(nav),
              amount=D(amount) if amount is not None else D(units) * D(nav), **kw)


EQ = {1: NS(category="Equity", sub_category="Flexi Cap Fund", name="Test Flexi Cap Fund", is_elss=False)}


def test_redemption_with_exit_load_uses_the_amount_paid():
    rows = [txn(date(2024, 1, 10), "purchase", "100", "10"),
            txn(date(2024, 6, 10), "redemption", "100", "12", "1188")]  # 1% exit load: 1188, not 1200
    _, realised = apply_transactions(rows, EQ)
    assert realised[0].proceeds == D(1188) and realised[0].gain == D(188)
    assert realised[0].tax_class == EQUITY and realised[0].term == "short"


def test_redemption_proceeds_are_shared_over_lots():
    rows = [txn(date(2023, 1, 10), "purchase", "60", "10"), txn(date(2024, 1, 10), "purchase", "40", "20"),
            txn(date(2024, 6, 10), "redemption", "100", "25", "2475")]
    _, realised = apply_transactions(rows, EQ)
    assert [r.proceeds for r in realised] == [D(1485), D(990)]
    assert [r.term for r in realised] == ["long", "short"]


def test_stamp_duty_is_added_to_cost():
    manual = txn(date(2024, 1, 10), "purchase", "10", "99.95", "999.50", stamp_duty=D("0.50"), source="cas")
    (h,), _ = apply_transactions([manual], EQ)
    assert h.cost == D("1000.00") and h.invested_total == D("1000.00")
    # a registrar row already carries it in the amount
    rta = txn(date(2024, 1, 10), "purchase", "10", "100.00", "1000.00", stamp_duty=D("0.50"), source="rta")
    (h,), _ = apply_transactions([rta], EQ)
    assert h.cost == D("1000.00")


def test_reversed_status_is_skipped_by_the_pure_maths():
    rows = [txn(date(2024, 1, 10), "purchase", "100", "10"),
            txn(date(2024, 2, 10), "purchase", "50", "10", rta_status="reversed")]
    (h,), _ = apply_transactions(rows, EQ)
    assert h.units == 100


def test_oversold_gap_and_partial_proceeds():
    rows = [txn(date(2024, 1, 10), "purchase", "10", "100"), txn(date(2024, 2, 10), "redemption", "15", "110", "1650")]
    (h,), realised = apply_transactions(rows, EQ)
    assert realised[0].units == 10 and realised[0].proceeds == D(1100)
    assert [(g.kind, g.units) for g in h.gaps] == [("oversold", D(5))]


# ---------------------------------------------------------------- tax rules


def scheme(category, sub, name="Test Fund", elss=False):
    return NS(category=category, sub_category=sub, name=name, is_elss=elss)


AGGRESSIVE = scheme("Hybrid", "Aggressive Hybrid Fund", "Test Aggressive Hybrid Fund")
CONSERVATIVE = scheme("Hybrid", "Conservative Hybrid Fund", "Test Conservative Hybrid Fund")
BALANCED = scheme("Hybrid", "Balanced Hybrid Fund", "Test Balanced Hybrid Fund")
DEBT = scheme("Debt", "Corporate Bond Fund", "Test Corporate Bond Fund")
GOLD_ETF = scheme("Other", "Gold ETF", "Test Gold ETF")
GOLD_FOF = scheme("Other", "FoF Domestic", "Test Gold Fund of Fund")
OVERSEAS_FOF = scheme("Other", "FoF Overseas", "Test US Opportunities FoF")


def test_aggressive_hybrid_is_equity_and_conservative_bought_2024_is_specified():
    assert tax_rules.scheme_tax_class(AGGRESSIVE, date(2025, 6, 1)) == EQUITY
    assert tax_rules.scheme_term(AGGRESSIVE, date(2024, 1, 10), date(2025, 1, 11)) == "long"
    for sale in (date(2024, 12, 1), date(2027, 6, 1)):  # under both definitions of a specified fund
        assert tax_rules.scheme_tax_class(CONSERVATIVE, sale) == SPECIFIED
    t = tax_rules.treatment(CONSERVATIVE, date(2024, 3, 5), date(2027, 6, 1))
    assert (t.tax_class, t.term, t.months, t.rate.slab) == (SPECIFIED, "short", None, True)
    # the portfolio maths asks the same rules
    assert portfolio.is_long_term(CONSERVATIVE, date(2024, 3, 5), date(2027, 6, 1)) is False


def test_specified_units_bought_before_april_2023_follow_the_old_debt_rules():
    assert tax_rules.scheme_term(DEBT, date(2022, 1, 10), date(2024, 3, 1)) == "short"  # 36 months before 23 Jul 2024
    assert tax_rules.scheme_term(DEBT, date(2020, 1, 10), date(2024, 1, 11)) == "long"
    old = tax_rules.treatment(DEBT, date(2020, 1, 10), date(2024, 1, 11))
    assert (old.rate.rate, old.rate.indexation) == (D("0.20"), True)
    new = tax_rules.treatment(DEBT, date(2022, 1, 10), date(2025, 2, 1))  # 24 months from 23 Jul 2024
    assert (new.term, new.months, new.rate.rate, new.rate.indexation) == ("long", 24, D("0.125"), False)


def test_hybrid_by_equity_share():
    assert tax_rules.scheme_tax_class(BALANCED, date(2025, 6, 1)) == OTHER
    bal_adv = scheme("Hybrid", "Dynamic Asset Allocation or Balanced Advantage", "Test Balanced Advantage Fund")
    assert tax_rules.scheme_tax_class(bal_adv, date(2025, 6, 1)) == EQUITY
    assert tax_rules.scheme_tax_class(bal_adv, date(2025, 6, 1), equity_share=40) == OTHER
    assert tax_rules.scheme_tax_class(bal_adv, date(2024, 6, 1), equity_share=30) == SPECIFIED
    assert tax_rules.fund_tax_class("Hybrid", "Multi Asset Allocation", equity_share=68, sale_date=date(2025, 6, 1)) == EQUITY
    assert tax_rules.holding_months(OTHER, date(2023, 1, 1), date(2024, 7, 1)) == 36
    assert tax_rules.holding_months(OTHER, date(2023, 1, 1), date(2024, 8, 1)) == 24


def test_fund_of_funds_under_the_2024_rules():
    # before 1 Apr 2025: at most 35% Indian equity, so specified; from then: not >65% debt, so other
    assert tax_rules.scheme_tax_class(OVERSEAS_FOF, date(2025, 3, 1)) == SPECIFIED
    assert tax_rules.scheme_tax_class(OVERSEAS_FOF, date(2025, 6, 1)) == OTHER
    gold = tax_rules.treatment(GOLD_FOF, date(2023, 6, 1), date(2026, 1, 15))
    assert (gold.tax_class, gold.months, gold.term, gold.rate.rate) == (OTHER, 24, "long", D("0.125"))
    etf = tax_rules.treatment(GOLD_ETF, date(2023, 6, 1), date(2025, 7, 1))  # listed: 12 months
    assert (etf.tax_class, etf.months, etf.term) == (OTHER, 12, "long")
    assert tax_rules.treatment(GOLD_ETF, date(2023, 6, 1), date(2024, 12, 1)).rate.slab
    debt_fof = scheme("Other", "FoF Domestic", "Test Bharat Bond FoF")
    assert tax_rules.scheme_tax_class(debt_fof, date(2025, 6, 1)) == SPECIFIED
    equity_fof = scheme("Other", "FoF Domestic", "Test Nifty 50 ETF FoF")
    assert tax_rules.scheme_tax_class(equity_fof, date(2025, 6, 1)) == EQUITY


def test_index_funds_by_what_they_track():
    assert tax_rules.scheme_tax_class(scheme("Other", "Index Funds", "Test Nifty 50 Index Fund")) == EQUITY
    assert tax_rules.scheme_tax_class(scheme("Other", "Index Funds", "Test CRISIL IBX Gilt Index Fund")) == SPECIFIED
    assert tax_rules.scheme_tax_class(scheme("Other", "Other  ETFs", "Test Nifty PSU Bank ETF")) == EQUITY
    assert tax_rules.scheme_tax_class(scheme("Equity", "ELSS", "Test Tax Saver", elss=True)) == EQUITY


def test_overseas_and_metal_funds_filed_under_equity_are_other():
    # real names from the AMFI master, filed under Equity
    us = scheme("Equity", "Thematic Fund", "Nippon India US Equity Opportunities Fund - Regular Plan - Growth Option")
    t = tax_rules.treatment(us, date(2024, 10, 10), date(2025, 12, 1))
    assert (t.tax_class, t.term, t.months, t.rate.slab) == (OTHER, "short", 24, True)
    for name, sub in (("Nippon India Japan Equity Fund - Direct Plan - Growth Option", "Thematic Fund"),
                      ("ICICI Prudential US Bluechip Equity Fund - Direct Plan - Growth", "Sectoral/ Thematic"),
                      ("Aditya Birla Sun Life International Equity Fund - Direct Plan - GROWTH", "Sectoral/ Thematic"),
                      ("Mirae Asset S&P 500 Top 50 ETF", "Equity ETF"),
                      ("Aditya Birla Sun Life Gold ETF", "Equity ETF")):
        assert tax_rules.scheme_tax_class(scheme("Equity", sub, name), date(2025, 12, 1)) == OTHER, name
    # an Indian index from MSCI, and Indian commodity companies, stay equity in either category
    for cat, sub, name in (("Equity", "Equity ETF", "360 ONE MSCI India ETF - Direct Plan - GROWTH Option"),
                           ("Equity", "Equity ETF", "Aditya Birla Sun Life MSCI India ETF"),
                           ("Other", "Other  ETFs", "DSP MSCI INDIA ETF"),
                           ("Other", "Index Funds", "Kotak Nifty Commodities Index Fund - Direct Plan - Growth"),
                           ("Equity", "Sectoral/ Thematic", "ICICI Prudential Commodities Fund - Direct Plan - Growth"),
                           ("Equity", "Thematic Fund", "Nippon India Consumption Fund - Direct Plan - Growth")):
        assert tax_rules.scheme_tax_class(scheme(cat, sub, name), date(2025, 12, 1)) == EQUITY, name
    # the fund house's own "India" does not make an overseas fund Indian
    assert tax_rules.scheme_tax_class(scheme("Other", "Other  ETFs", "Nippon India ETF Hang Seng BeES"),
                                      date(2025, 12, 1)) == OTHER


def test_target_maturity_index_funds_with_hyphenated_names_are_specified():
    for name in ("Aditya Birla Sun Life Crisil-IBX AAA Financial Services Index-Sep 2027 Fund - Regular Plan - Growth",
                 "Nippon India CRISIL - IBX AAA Financial Services - Dec 2026 Index Fund - Direct Plan - Growth",
                 "Kotak CRISIL-IBX AAA Financial Services Index-Sep 2027 Fund - Regular Plan - Growth",
                 "Aditya Birla Sun Life Crisil-IBX AAA NBFC-HFC INDEX-Sep 2026 Fund - Direct Plan - Growth"):
        s = scheme("Other", "Index Funds", name)
        t = tax_rules.treatment(s, date(2024, 2, 1), date(2025, 12, 1))
        assert (t.tax_class, t.term, t.rate.slab, t.rate.section) == (SPECIFIED, "short", True, "50AA"), name
    # equity index funds with cap splits in the name stay equity
    assert tax_rules.scheme_tax_class(scheme("Other", "Index Funds", "HDFC NIFTY500 Multicap 50:25:25 Index Fund")) == EQUITY


def test_gains_bucket_follows_the_tax_class():
    sale = date(2025, 12, 1)
    assert tax_rules.scheme_gains_asset(CONSERVATIVE, sale) == "other"  # not every hybrid is equity
    assert tax_rules.scheme_gains_asset(AGGRESSIVE, sale) == "equity"
    assert tax_rules.scheme_gains_asset(scheme("Hybrid", "Arbitrage Fund", "Test Arbitrage Fund"), sale) == "equity"
    assert tax_rules.scheme_gains_asset(scheme("Other", "Index Funds", "Test Nifty 50 Index Fund"), sale) == "equity"
    assert tax_rules.gains_asset(SPECIFIED) == tax_rules.gains_asset(OTHER) == "other"


def test_rates_and_exemption_by_sale_date():
    before, after = date(2024, 7, 22), date(2024, 7, 23)
    assert tax_rules.rate(EQUITY, "short", before).rate == D("0.15")
    assert tax_rules.rate(EQUITY, "short", after).rate == D("0.20")
    assert tax_rules.rate(EQUITY, "long", before).rate == D("0.10")
    assert tax_rules.rate(EQUITY, "long", after).rate == D("0.125")
    assert tax_rules.rate(EQUITY, "long", before).exemption == 100000
    assert tax_rules.rate(EQUITY, "long", after).exemption == 125000
    assert tax_rules.equity_exemption_for_year(2024) == 125000 and tax_rules.equity_exemption_for_year(2023) == 100000
    assert tax_rules.rate(OTHER, "short", after).slab


def test_holding_period_counts_months():
    # held exactly 12 months is still short term; a day more is long
    assert tax_rules.term(EQUITY, date(2023, 1, 10), date(2024, 1, 10)) == "short"
    assert tax_rules.term(EQUITY, date(2023, 1, 10), date(2024, 1, 11)) == "long"
    assert tax_rules.add_months(date(2024, 1, 31), 1) == date(2024, 2, 29)


def test_cost_inflation_index():
    assert tax_rules.cii(2001) == 100 and tax_rules.cii(date(2025, 3, 31)) == 363 and tax_rules.cii(date(2025, 4, 1)) == 376
    assert tax_rules.cii(1995) == 100 and tax_rules.cii(2040) is None
    assert tax_rules.indexed_cost(D(1000), date(2020, 1, 10), date(2024, 1, 11)) == D("1204.15")  # 2023-24 over 2019-20: 348 / 289


# ---------------------------------------------------------------- API


def test_transaction_limit_is_checked(partner, asked):
    for bad in (-1, 0, 10001):
        assert partner.get(f"/api/portfolio/transactions?limit={bad}").status_code == 422
    r = partner.get("/api/portfolio/transactions?limit=1")
    assert r.status_code == 200 and len(r.json()) <= 1


def test_summary_carries_gaps_and_provisional(partner, asked):
    body = partner.get("/api/portfolio/summary").json()
    assert isinstance(body["data_gaps"], list) and isinstance(body["provisional"], bool)
    assert "provisional_schemes" in body


def test_backfill_request_queues_one_job_per_cooldown(env):
    nav_lookup.forget_requests()
    try:
        job_id = nav_lookup.request_backfill(env.db, [env.scheme.id], "test")
        assert job_id is not None
        job = env.db.get(Job, job_id)
        assert job.kind == nav_lookup.NAV_JOB_KIND and job.payload["scheme_ids"] == [env.scheme.id]
        assert nav_lookup.request_backfill(env.db, [env.scheme.id], "test") is None  # asked recently
    finally:
        nav_lookup.forget_requests()
