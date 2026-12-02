"""Capital gains for filing (P34): grandfathering, indexation, Schedule CG, Schedule 112A and the tax package.

Pure tests feed portfolio.apply_transactions; database tests run inside one transaction that is rolled
back, under a firm, an investor and a scheme made for the test."""

import csv
import io
import re
from datetime import date
from decimal import Decimal as D
from itertools import count
from pathlib import Path
from types import SimpleNamespace as NS

import pytest
from openpyxl import load_workbook
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import engine
from app.deps import Scope
from app.models import Amc, Client, Firm, Folio, NavHistory, Scheme, Transaction
from app.routers import reports as reports_router
from app.services import nav_lookup, tax, tax_rules
from app.services.portfolio import Book, apply_transactions

HERE = Path(__file__).parent
# Header rows saved from the e-filing utility's own Schedule 112A CSV template, one file per financial year:
# tests/itr_112a_template_fy2025.csv is the template of the AY 2026-27 utility. Without one, the header test skips.
TEMPLATES = sorted(HERE.glob("itr_112a_template_fy*.csv"))

_ids = count(1)


# tax_package masks a family member's PAN for an investor viewer; these calls read as the office
OFFICE_VIEWER = NS(role="partner", client_id=None)

def txn(d, type_, units, nav, amount=None, scheme_id=1):
    return NS(id=next(_ids), client_id=1, folio_id=scheme_id, scheme_id=scheme_id, date=d, type=type_, units=D(units),
              nav=D(nav), amount=D(amount) if amount is not None else D(units) * D(nav))


EQ = NS(id=1, category="Equity", sub_category="Large Cap Fund", name="Test Large Cap Fund", is_elss=False,
        isin="INF000TEST01")
DEBT = NS(id=2, category="Debt", sub_category="Corporate Bond Fund", name="Test Corporate Bond Fund", is_elss=False,
          isin="INF000TEST02")


def book_of(rows, schemes) -> Book:
    holdings, realised = apply_transactions(rows, schemes)
    return Book(date.today(), holdings, realised, schemes, {})


# ---------------------------------------------------------------- grandfathering by hand

def test_grandfathered_cost_is_max_of_cost_and_min_of_fmv_and_sale():
    cost, fmv = D(10000), D(15000)
    assert tax.grandfathered_cost(cost, fmv, D(20000)) == 15000  # sale above the 31 Jan 2018 value
    assert tax.grandfathered_cost(cost, fmv, D(12000)) == 12000  # sale between cost and that value: no gain
    assert tax.grandfathered_cost(cost, fmv, D(8000)) == 10000  # sale below cost: the loss stays
    assert tax.grandfathered_cost(D(18000), fmv, D(20000)) == 18000  # cost above the value: cost


def test_a_2016_equity_buy_sold_in_2025_matches_a_hand_computation():
    rows = [txn(date(2016, 6, 15), "purchase", "1000", "10"),
            txn(date(2025, 6, 20), "redemption", "1000", "20", "20000")]
    book = book_of(rows, {1: EQ})
    (sold,) = tax.sales_in(book, date(2025, 4, 1), date(2026, 3, 31), {1: D(15)})
    a = sold.assessed
    # by hand: FMV = 1000 x 15 = 15000; min(15000, 20000) = 15000; max(10000, 15000) = 15000; gain 20000 - 15000
    assert (a.tax_class, a.term, a.line, a.section, a.rate) == ("equity", "long", "ltcg_112a", "112A", D("0.125"))
    assert a.grandfathered and a.fmv == D(15000) and a.cost_for_tax == D(15000)
    assert a.gain == D(10000) and a.taxable_gain == D(5000) and a.acquired == "BE"


def test_sale_below_the_31_jan_2018_value_has_no_gain_and_below_cost_keeps_the_loss():
    a = tax.assess("equity", "long", date(2016, 6, 15), date(2025, 6, 20), D(1000), D(10000), D(12000), D(15))
    assert a.cost_for_tax == D(12000) and a.taxable_gain == 0
    a = tax.assess("equity", "long", date(2016, 6, 15), date(2025, 6, 20), D(1000), D(10000), D(8000), D(15))
    assert a.cost_for_tax == D(10000) and a.taxable_gain == D(-2000)


def test_no_31_jan_2018_nav_falls_back_on_cost_and_says_so():
    a = tax.assess("equity", "long", date(2016, 6, 15), date(2025, 6, 20), D(1000), D(10000), D(20000), None)
    assert a.fmv_missing and not a.grandfathered and a.cost_for_tax == D(10000) and a.acquired == "BE"
    sales = [tax.Sold(NS(client_id=1, scheme_id=1, units=D(1000), sell_date=date(2025, 6, 20)), EQ, a)]
    (row,) = tax.schedule_112a(sales)
    cells = tax.schedule_112a_cells(row)
    assert cells[0] == "BE" and cells[8:11] == ["", "", ""] and cells[13] == "10000"


def test_units_bought_after_31_jan_2018_and_equity_sold_before_april_2018():
    a = tax.assess("equity", "long", date(2018, 2, 1), date(2025, 6, 20), D(10), D(100), D(300), D(15))
    assert a.acquired == "AE" and not a.grandfathered and a.cost_for_tax == D(100)
    # long-term equity gains were exempt under section 10(38) until 31 Mar 2018
    a = tax.assess("equity", "long", date(2016, 6, 15), date(2018, 3, 20), D(10), D(100), D(300), D(15))
    assert a.line == "ltcg_exempt" and a.section == "10(38)"


def test_short_term_equity_is_111a_and_short_term_debt_is_slab():
    a = tax.assess("equity", "short", date(2025, 1, 10), date(2025, 6, 20), D(10), D(100), D(120))
    assert (a.line, a.section, a.rate) == ("stcg_111a", "111A", D("0.20"))
    a = tax.assess(tax_rules.SPECIFIED, "short", date(2023, 5, 1), date(2025, 6, 20), D(10), D(100), D(120))
    assert (a.line, a.rate) == ("stcg_slab", None) and a.section == "50AA"


# ---------------------------------------------------------------- indexation

def test_debt_bought_2019_sold_long_term_in_2023_is_indexed():
    rows = [txn(date(2019, 5, 10), "purchase", "1000", "10", scheme_id=2),
            txn(date(2023, 6, 1), "redemption", "1000", "13", "13000", scheme_id=2)]
    book = book_of(rows, {2: DEBT})
    (sold,) = tax.sales_in(book, date(2023, 4, 1), date(2024, 3, 31), {})
    a = sold.assessed
    # by hand: 10000 x CII 2023-24 (348) / CII 2019-20 (289) = 12041.52; gain 13000 - 12041.52 = 958.48
    assert (a.term, a.line, a.section, a.rate, a.indexed) == ("long", "ltcg_112_indexed", "112", D("0.20"), True)
    assert a.cost_for_tax == D("12041.52") and a.taxable_gain == D("958.48")


def test_debt_sold_after_23_july_2024_is_not_indexed():
    rows = [txn(date(2019, 5, 10), "purchase", "1000", "10", scheme_id=2),
            txn(date(2024, 8, 1), "redemption", "1000", "14", "14000", scheme_id=2)]
    (sold,) = tax.sales_in(book_of(rows, {2: DEBT}), date(2024, 4, 1), date(2025, 3, 31), {})
    a = sold.assessed
    assert (a.line, a.rate, a.indexed, a.period) == ("ltcg_112", D("0.125"), False, "after")
    assert a.cost_for_tax == D(10000)


# ---------------------------------------------------------------- Schedule CG and 112A

def test_2024_25_is_split_at_23_july_and_the_exemption_is_for_the_year():
    rows = [txn(date(2021, 1, 10), "purchase", "300", "100"),
            txn(date(2024, 6, 10), "redemption", "100", "200", "20000"),
            txn(date(2024, 9, 10), "redemption", "100", "300", "30000"),
            txn(date(2024, 12, 10), "redemption", "100", "250", "25000")]
    sales = tax.sales_in(book_of(rows, {1: EQ}), date(2024, 4, 1), date(2025, 3, 31), {})
    cg = tax.schedule_cg(sales, 2024)
    lines = {(x["line"], x["period"]): x for x in cg["lines"]}
    assert lines[("ltcg_112a", "before")]["taxable_gain"] == 10000 and lines[("ltcg_112a", "before")]["rate"] == "10%"
    assert lines[("ltcg_112a", "after")]["taxable_gain"] == 35000 and lines[("ltcg_112a", "after")]["rate"] == "12.5%"
    assert cg["ltcg_112a"] == 45000 and cg["exemption_limit"] == 125000 and cg["exemption_used"] == 45000
    assert cg["ltcg_112a_taxable"] == 0
    rows112 = tax.schedule_112a(sales)
    # units bought after 31 Jan 2018: one consolidated row per part of the year, column 1b BE before 23 Jul
    assert [(r["acquired"], r["transferred"], r["isin"], r["name"], r["units"], r["balance"]) for r in rows112] == [
        ("AE", "BE", "INNOTREQUIRD", "CONSOLIDATED", None, 10000.0), ("AE", "AE", "INNOTREQUIRD", "CONSOLIDATED", None, 35000.0)]
    text = tax.schedule_112a_csv(rows112, 2024)
    lines = list(csv.reader(io.StringIO(text)))
    assert lines[0][:3] == ["Share/Unit acquired(1a)", "Share/Unit Transferred(1b)", "ISIN Code(2)"] and len(lines[0]) == 15
    assert lines[1] == ["AE", "BE", "INNOTREQUIRD", "CONSOLIDATED", "", "", "20000", "10000.00", "10000.00", "", "", "",
                        "0.00", "10000", "10000"]
    assert [x[1] for x in lines[1:]] == ["BE", "AE"]
    # asking for one side only (a utility that wants two files)
    assert all(r["transferred"] == "AE" for r in rows112 if r["period"] == "after")


def test_the_112a_exemption_is_per_investor():
    """Ten investors with a lakh of 112A gain each: every one is inside their own exemption, so nothing is taxable."""
    rows = []
    for cid in range(1, 11):
        rows += [NS(**{**vars(txn(date(2021, 1, 10), "purchase", "1000", "100")), "client_id": cid, "folio_id": cid}),
                 NS(**{**vars(txn(date(2025, 6, 10), "redemption", "1000", "200", "200000")), "client_id": cid,
                       "folio_id": cid})]
    sales = tax.sales_in(book_of(rows, {1: EQ}), date(2025, 4, 1), date(2026, 3, 31), {})
    cg = tax.schedule_cg(sales, 2025)
    assert cg["ltcg_112a"] == 1_000_000 and cg["investors"] == 10
    assert cg["exemption_used"] == 1_000_000 and cg["ltcg_112a_taxable"] == 0
    assert all(c == {"ltcg_112a": 100000.0, "exemption_used": 100000.0, "ltcg_112a_taxable": 0.0} for c in cg["by_client"].values())
    # one investor with 2 lakh: 1.25 lakh exempt, 75,000 taxable
    one = [txn(date(2021, 1, 10), "purchase", "1000", "100"), txn(date(2025, 6, 10), "redemption", "1000", "300", "300000")]
    cg = tax.schedule_cg(tax.sales_in(book_of(one, {1: EQ}), date(2025, 4, 1), date(2026, 3, 31), {}), 2025)
    assert (cg["exemption_used"], cg["ltcg_112a_taxable"]) == (125000, 75000)


def test_schedule_112a_rows_add_up_lot_by_lot():
    """A 2016 lot and a 2017 lot sold together, one where cost wins and one after 2018: the return's own
    column sums give exactly the gains worked out lot by lot."""
    rows = [txn(date(2016, 6, 15), "purchase", "1000", "10"),  # cost 10000, FMV 15000
            txn(date(2017, 3, 1), "purchase", "500", "18"),  # cost 9000, FMV 7500: cost wins
            txn(date(2019, 5, 10), "purchase", "200", "16"),
            txn(date(2025, 6, 20), "redemption", "1700", "20", "34000")]
    sales = tax.sales_in(book_of(rows, {1: EQ}), date(2025, 4, 1), date(2026, 3, 31), {1: D(15)})
    out = tax.schedule_112a(sales)
    assert [r["acquired"] for r in out] == ["BE", "BE", "AE"]
    assert sum(r["balance"] for r in out) == float(sum(s.assessed.taxable_gain for s in sales)) == 5000 + 1000 + 800
    for r in out:
        if r["fmv_total"] is not None:
            assert r["lower_of_6_and_11"] == min(r["full_value"], r["fmv_total"])
            assert r["cost_without_indexation"] == max(r["cost"], r["lower_of_6_and_11"])
        assert r["balance"] == r["full_value"] - r["deductions"]


# ---------------------------------------------------------------- the utility's CSV rules (112A_115AD_CSV_Instructions.pdf)

def _utility_rows(fy_start=2025):
    scheme = NS(**{**vars(EQ), "name": "Test Large Cap Fund - Growth (Direct) & Co.", "isin": "INF000TEST01"})
    no_isin = NS(id=3, category="Equity", sub_category="Flexi Cap Fund", name="No ISIN Fund", is_elss=False, isin=None)
    rows = [txn(date(2016, 6, 15), "purchase", "1000.1234", "10"),
            txn(date(2017, 3, 1), "purchase", "500", "18"),
            txn(date(2019, 5, 10), "purchase", "200", "16"),
            txn(date(2017, 5, 1), "purchase", "10", "50", scheme_id=3),
            txn(date(fy_start + 1, 1, 20), "redemption", "1700.1234", "20.3333", "34569.12"),
            txn(date(fy_start + 1, 1, 20), "redemption", "10", "70", "700", scheme_id=3)]
    sales = tax.sales_in(book_of(rows, {1: scheme, 3: no_isin}), date(fy_start, 4, 1), date(fy_start + 1, 3, 31),
                         {1: D("15.1234"), 3: D(55)})
    return tax.schedule_112a(sales), sales


def test_schedule_112a_follows_the_utility_rules():
    rows, sales = _utility_rows()
    lines = list(csv.reader(io.StringIO(tax.schedule_112a_csv(rows, 2025))))
    header, body = lines[0], lines[1:]
    col = {name: i for i, name in enumerate(header)}
    assert header == tax.columns_112a(2025) and len(header) == 15
    acquired, isin, name = body[0][0], header.index("ISIN Code(2)"), header.index("Name of the Share/Unit(3)")
    assert acquired == "BE"
    ae = [r for r in body if r[0] == "AE"]
    assert len(ae) == 1, "units bought after 31 Jan 2018 are one consolidated row"
    assert ae[0][isin] == "INNOTREQUIRD" and ae[0][name] == "CONSOLIDATED"
    units_i, price_i = col["No. of Shares/Units(4)"], col["Sale-price per Share/Unit(5)"]
    assert ae[0][units_i] == "" and ae[0][price_i] == ""
    for r in body:
        assert r[1] == "AE"  # sold on or after 23 Jul 2024
        assert re.fullmatch(r"[A-Za-z0-9 ]+", r[name]), "names carry no special characters"
        assert r[isin].startswith("IN") and len(r[isin]) == 12
        for i in (units_i, price_i, col["Fair Market Value per share/unit as on 31st January 2018(10)"]):
            assert r[i] == "" or re.fullmatch(r"\d+(\.\d{1,4})?", r[i]), "up to four decimals"
        six, thirteen, fourteen = (r[col[h]] for h in (
            "Full Value of Consideration(Total Sale Value)(4*5)(6)", "Total deductions(7+12)(13)", "Balance(6-13)(14)"))
        assert all(re.fullmatch(r"-?\d+", x) for x in (six, thirteen, fourteen)), "whole rupees"
        assert int(fourteen) == int(six) - int(thirteen)
        if r[0] == "BE":
            units, price = D(r[units_i]), D(r[price_i])
            assert D(six) == (units * price).quantize(D(1), rounding="ROUND_HALF_UP")  # 6 = 4 x 5
            fmv_cell = r[col["Fair Market Value per share/unit as on 31st January 2018(10)"]]
            eleven = r[col["Total Fair Market Value of capital asset as per section 55(2)(ac)(4*10)(11)"]]
            assert D(eleven) == (units * D(fmv_cell)).quantize(D(1), rounding="ROUND_HALF_UP")  # 11 = 4 x 10
            nine = r[col["If the long term capital asset was acquired before 01.02.2018(Lower of 6 and 11)(9)"]]
            assert D(nine) == min(D(six), D(eleven))
            seven = r[col["Cost of acquisition without indexation(higher of 8 and 9)(7)"]]
            assert D(seven) == max(D(r[col["Cost of acquisition(8)"]]), D(nine))
    assert {r[isin] for r in body} == {"INF000TEST01", "INNOTAVAILAB", "INNOTREQUIRD"}
    assert "Test Large Cap Fund Growth Direct Co" in {r[name] for r in body}
    # the rounded rows stay within a rupee a row of the gain worked out lot by lot
    lot_by_lot = sum(s.assessed.taxable_gain for s in sales if s.assessed.line == "ltcg_112a")
    assert abs(sum(D(r[-1]) for r in body) - lot_by_lot) <= len(body)


def test_years_before_2024_25_have_no_column_1b():
    rows, _ = _utility_rows(2022)
    header = next(csv.reader(io.StringIO(tax.schedule_112a_csv(rows, 2022))))
    assert header == tax.SCHEDULE_112A_COLUMNS and len(header) == 14 and "Share/Unit Transferred(1b)" not in header


@pytest.mark.skipif(not TEMPLATES, reason="no Schedule 112A template from the e-filing utility saved in tests/ "
                                          "(itr_112a_template_fy<year>.csv): the header text is not checked")
@pytest.mark.parametrize("template", TEMPLATES, ids=lambda p: p.name)
def test_csv_header_is_byte_for_byte_the_utility_template(template):
    fy_start = int(re.search(r"fy(\d{4})", template.name)[1])
    want = template.read_bytes().removeprefix(b"\xef\xbb\xbf").splitlines()[0]
    got = tax.schedule_112a_csv([], fy_start).encode().splitlines()[0]
    assert got == want


# ---------------------------------------------------------------- against the database

class Env:
    def __init__(self, db: Session):
        self.db = db
        firm = Firm(name="Tax package test firm")
        db.add(firm)
        db.flush()
        self.firm_id = firm.id
        self.client = Client(firm_id=firm.id, name="Tax Test Investor", pan="ABCPT1234Q")
        self.other = Client(firm_id=firm.id, name="Tax Test Spouse", pan="ABCPT1235Q")
        db.add_all([self.client, self.other])
        db.flush()
        amc_id = db.scalar(select(Amc.id).order_by(Amc.id).limit(1))
        code = 990_000_000 + next(_ids)
        self.scheme = Scheme(amfi_code=code, amc_id=amc_id, name="Tax Test Large Cap Fund - Growth", category="Equity",
                             sub_category="Large Cap Fund", isin="INF0TAXTEST1", nav=D(20), nav_date=date.today())
        db.add(self.scheme)
        db.flush()
        db.add(NavHistory(scheme_id=self.scheme.id, date=date(2018, 1, 31), nav=D(15)))
        self.folio = Folio(client_id=self.client.id, amc_id=amc_id, folio_no="TAX-1", held_via="agent")
        db.add(self.folio)
        db.flush()

    def txn(self, d, kind, units, nav, amount=None):
        self.db.add(Transaction(firm_id=self.firm_id, client_id=self.client.id, folio_id=self.folio.id,
                                scheme_id=self.scheme.id, date=d, type=kind, units=D(units), nav=D(nav),
                                amount=D(amount) if amount is not None else D(units) * D(nav), source="manual"))
        self.db.flush()

    def scope(self, *ids) -> Scope:
        return Scope(self.firm_id, list(ids or [self.client.id]), None, "all")


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setattr(nav_lookup, "request_backfill", lambda db, ids, reason="": None)
    connection = engine.connect()
    outer = connection.begin()
    session = Session(bind=connection, join_transaction_mode="create_savepoint", expire_on_commit=False)
    e = Env(session)
    e.txn(date(2016, 6, 15), "purchase", "1000", "10")
    e.txn(date(2017, 3, 1), "purchase", "500", "12")
    e.txn(date(2019, 5, 10), "purchase", "200", "16")
    e.txn(date(2025, 6, 20), "redemption", "1700", "20", "34000")
    e.txn(date(2025, 7, 1), "purchase", "100", "18")
    yield e
    session.close()
    outer.rollback()
    connection.close()


def test_capital_gains_report_grandfathers_from_nav_history(env):
    data = reports_router.capital_gains(env.db, env.scope(), fy="2025-26")
    # by hand: 2016 lot 20000 - max(10000, min(15000, 20000)) = 5000; 2017 lot 10000 - max(6000, min(7500, 10000))
    # = 2500; 2019 lot 4000 - 3200 = 800
    assert data["summary"]["gain"] == 10000 + 4000 + 800
    assert data["taxable"]["equity_long"] == 5000 + 2500 + 800
    by_buy = {r["buy_date"]: r for r in data["rows"]}
    assert by_buy[date(2016, 6, 15)]["cost_for_tax"] == 15000 and by_buy[date(2016, 6, 15)]["fmv_nav"] == 15
    assert by_buy[date(2016, 6, 15)]["grandfathered"] and not by_buy[date(2019, 5, 10)]["grandfathered"]
    cg = data["schedule_cg"]
    assert cg["ltcg_112a"] == 8300 and cg["exemption_used"] == 8300 and cg["ltcg_112a_taxable"] == 0
    assert "not tax advice" in data["disclaimer"]


def test_schedule_112a_csv_for_one_investor(env):
    res = reports_router.schedule_112a_csv(env.db, env.scope(), fy="2025-26")
    assert res.media_type == "text/csv" and "attachment" in res.headers["content-disposition"]
    lines = list(csv.reader(io.StringIO(res.body.decode())))
    assert lines[0] == tax.columns_112a(2025)
    # by hand: 1500 units at 20 = 30000; 31 Jan 2018 value 1500 x 15 = 22500; cost 10000 + 6000 = 16000;
    # 9 = min(30000, 22500); 7 = max(16000, 22500); gain 30000 - 22500
    assert lines[1] == ["BE", "AE", "INF0TAXTEST1", "Tax Test Large Cap Fund Growth", "1500.0000", "20.0000", "30000",
                        "22500.00", "16000.00", "22500", "15.0000", "22500", "0.00", "22500", "7500"]
    assert lines[2] == ["AE", "AE", "INNOTREQUIRD", "CONSOLIDATED", "", "", "4000",
                        "3200.00", "3200.00", "", "", "", "0.00", "3200", "800"]
    with pytest.raises(Exception) as err:
        reports_router.schedule_112a_csv(env.db, env.scope(env.client.id, env.other.id), fy="2025-26")
    assert getattr(err.value, "status_code", None) == 422


def test_tax_package_summary_and_files(env):
    pkg = reports_router.tax_package(env.db, env.scope(), OFFICE_VIEWER, fy="2025-26")
    assert pkg["client"]["pan"] == "ABCPT1234Q" and pkg["assessment_year"] == "2026-27"
    assert pkg["schedule_cg"]["long_term"] == 8300 and len(pkg["schedule_112a"]) == 2
    u = pkg["unrealised"]
    assert u["lots"] == 1 and u["value"] == 2000 and u["cost"] == 1800 and u["long"] == 200 and u["short"] == 0  # bought 1 Jul 2025, held over a year
    assert u["not_elss"]["value"] == 2000 and u["elss_locked"]["lots"] == 0
    book = load_workbook(io.BytesIO(reports_router.tax_package_xlsx(env.db, env.scope(), OFFICE_VIEWER, fy="2025-26").body))
    assert book.sheetnames == ["Summary", "Schedule CG", "Schedule 112A", "Realised lots", "Unrealised lots"]
    assert [c.value for c in book["Schedule 112A"][1]] == tax.columns_112a(2025)
    assert book["Schedule 112A"].max_row == 3 and book["Realised lots"].max_row == 4
    assert book["Schedule 112A"]["O2"].value == 7500
    detail = list(csv.DictReader(io.StringIO(reports_router.tax_package_csv(env.db, env.scope(), OFFICE_VIEWER, fy="2025-26").body.decode())))
    assert len(detail) == 3 and sum(float(r["Taxable gain"]) for r in detail) == 8300
    assert {r["Section"] for r in detail} == {"112A"}


def test_notional_gains_split_elss_locked_and_free(env):
    elss = Scheme(amfi_code=990_500_000 + next(_ids), amc_id=env.scheme.amc_id, name="Tax Test ELSS Tax Saver - Growth",
                  category="Equity", sub_category="ELSS", is_elss=True, isin="INF0TAXTEST2", nav=D(50),
                  nav_date=date.today())
    env.db.add(elss)
    env.db.flush()
    for d, units in ((date(2021, 1, 10), "10"), (date.today().replace(day=1), "4")):
        env.db.add(Transaction(firm_id=env.firm_id, client_id=env.client.id, folio_id=env.folio.id, scheme_id=elss.id,
                               date=d, type="purchase", units=D(units), nav=D(40), amount=D(units) * 40, source="manual"))
    env.db.flush()
    data = reports_router.notional_gains(env.db, env.scope())
    s = data["summary"]
    assert s["elss_free"]["lots"] == 1 and s["elss_free"]["value"] == 500 and s["elss_free"]["long"] == 100
    assert s["elss_locked"]["lots"] == 1 and s["elss_locked"]["value"] == 200 and s["elss_locked"]["short"] == 40
    assert s["not_elss"]["value"] == 2000
    assert s["elss_locked"]["value"] + s["elss_free"]["value"] + s["not_elss"]["value"] == s["value"]
    assert all(r["locked"] == (r["elss"] and r["unlock_date"] > date.today()) for r in data["rows"])


# ---------------------------------------------------------------- scheme mergers are not sales

OLD = NS(id=4, category="Equity", sub_category="Large Cap Fund", name="Old Bluechip Fund", is_elss=False, isin="INF000TEST04")
NEW = NS(id=5, category="Equity", sub_category="Large Cap Fund", name="New Large Cap Fund", is_elss=False, isin="INF000TEST05")


def merger_rows(out_code="SOM", in_code="SIM"):
    """A 2016 lot and a Jan 2025 lot of OLD, merged into NEW on 1 Jun 2025 at 2 new units for each old unit; the
    importer carries the FIFO cost (10000 + 4000) over on both halves."""
    def t(d, kind, units, nav, amount, scheme, raw=None):
        row = txn(d, kind, units, nav, amount, scheme_id=scheme)
        row.folio_id, row.raw_type = 7, raw
        return row
    return [t(date(2016, 6, 15), "purchase", "1000", "10", "10000", 4),
            t(date(2025, 1, 10), "purchase", "200", "20", "4000", 4),
            t(date(2025, 6, 1), "switch_out", "1200", "11.6667", "14000", 4, out_code),
            t(date(2025, 6, 1), "switch_in", "2400", "5.8333", "14000", 5, in_code)]


@pytest.mark.parametrize("codes", [("SOM", "SIM"), ("TRMO:R:TRMO", "TRMI:P:TRMI"), ("SWITCH_OUT_MERGER", "SWITCH_IN_MERGER")])
def test_a_scheme_merger_is_not_a_sale_and_the_lots_keep_their_dates(codes):
    holdings, realised, merged_from, notes = tax.apply_with_mergers(merger_rows(*codes), {4: OLD, 5: NEW})
    assert realised == [] and notes == []
    (new,) = [h for h in holdings if h.scheme_id == 5 and h.units > 0]
    assert [(lot.date, lot.units, lot.cost) for lot in new.lots] == [
        (date(2016, 6, 15), D(2000), D(10000)), (date(2025, 1, 10), D(400), D(4000))]
    assert sum((h.units for h in holdings if h.scheme_id == 4), D(0)) == 0
    assert merged_from == {(7, 5, date(2016, 6, 15)): (4, D("0.5"))}  # half an old unit in each new unit


def test_without_merger_handling_the_same_rows_make_up_gains():
    """What the plain book does with the same rows: lot-by-lot "sales" that only cancel in total."""
    book = book_of(merger_rows(), {4: OLD, 5: NEW})
    sales = tax.sales_in(book, date(2025, 4, 1), date(2026, 3, 31), {4: D(15)})
    assert len(sales) == 2 and {s.assessed.line for s in sales} == {"ltcg_112a", "stcg_111a"}


def test_merged_units_sold_later_are_grandfathered_at_the_old_schemes_value():
    rows = merger_rows() + [txn(date(2025, 9, 1), "redemption", "2000", "12", "24000", scheme_id=5)]
    rows[-1].folio_id = 7
    holdings, realised, merged_from, _ = tax.apply_with_mergers(rows, {4: OLD, 5: NEW})
    book = tax.TaxBook(date.today(), holdings, realised, {4: OLD, 5: NEW}, {}, merged_from=merged_from)
    fmv = tax.FmvTable({4: D(15), 5: D(99)}, merged_from)  # the new scheme's own 31 Jan 2018 NAV is not used
    (sold,) = tax.sales_in(book, date(2025, 4, 1), date(2026, 3, 31), fmv)
    a = sold.assessed
    # by hand: 2000 new units = 1000 old units bought in 2016; value on 31 Jan 2018 1000 x 15 = 15000
    # (7.5 a new unit); cost for tax max(10000, min(15000, 24000)) = 15000; gain 24000 - 15000 = 9000
    assert (sold.realised.buy_date, a.term, a.acquired, a.line) == (date(2016, 6, 15), "long", "BE", "ltcg_112a")
    assert a.fmv_nav == D("7.5") and a.fmv == D(15000) and a.cost_for_tax == D(15000) and a.taxable_gain == D(9000)


def test_a_merger_without_its_other_half_is_noted():
    rows = merger_rows()[:3]
    _, realised, _, notes = tax.apply_with_mergers(rows, {4: OLD, 5: NEW})
    assert realised == [] and len(notes) == 1 and "no matching merger in" in notes[0]
    rows = [merger_rows()[3]]
    _, _, _, notes = tax.apply_with_mergers(rows, {4: OLD, 5: NEW})
    assert len(notes) == 1 and "no matching merger out" in notes[0]


def test_a_plain_switch_is_still_a_sale():
    rows = merger_rows(out_code="SO", in_code="SI")
    _, realised, merged_from, _ = tax.apply_with_mergers(rows, {4: OLD, 5: NEW})
    assert len(realised) == 2 and merged_from == {}


def test_capital_gains_report_skips_a_registrar_merger(env):
    new = Scheme(amfi_code=990_600_000 + next(_ids), amc_id=env.scheme.amc_id, name="Tax Test Merged Large Cap - Growth",
                 category="Equity", sub_category="Large Cap Fund", isin="INF0TAXTEST3", nav=D(12), nav_date=date.today())
    env.db.add(new)
    env.db.flush()
    held = D(100)  # what is left after the 2025 sale: the 1 Jul 2025 lot
    for scheme_id, kind, units, raw in ((env.scheme.id, "switch_out", held, "SOM"), (new.id, "switch_in", held * 2, "SIM")):
        env.db.add(Transaction(firm_id=env.firm_id, client_id=env.client.id, folio_id=env.folio.id, scheme_id=scheme_id,
                               date=date(2025, 11, 1), type=kind, units=units, nav=D(1800) / units, amount=D(1800),
                               source="rta", raw_type=raw, rta_status="ok"))
    env.db.flush()
    data = reports_router.capital_gains(env.db, env.scope(), fy="2025-26")
    assert len(data["rows"]) == 3 and data["summary"]["gain"] == 14800  # only the June 2025 sale
    pkg = reports_router.tax_package(env.db, env.scope(), OFFICE_VIEWER, fy="2025-26")
    assert pkg["unrealised"]["lots"] == 1 and pkg["unrealised"]["cost"] == 1800
    rows = reports_router.notional_gains(env.db, env.scope())["rows"]
    assert [(r["scheme"], r["buy_date"], r["units"]) for r in rows] == [(new.name, date(2025, 7, 1), 200.0)]


def test_a_family_head_sees_a_members_pan_masked_in_the_tax_package():
    package = {"client": {"id": 2, "name": "Member", "pan": "ABCDE1234F"}}
    report = {"rows": [{"pan": "ABCDE1234F", "scheme": "x"}]}
    head = NS(role="client", client_id=1)
    out, rows, _ = reports_router._for_viewer(head, package, report, [])
    assert out["client"]["pan"] == "XXXXX1234X" and rows["rows"][0]["pan"] == "XXXXX1234X"
    own = {"client": {"id": 1, "name": "Head", "pan": "ABCDE1234F"}}
    assert reports_router._for_viewer(head, own, {"rows": []}, [])[0]["client"]["pan"] == "ABCDE1234F"
    assert reports_router._for_viewer(OFFICE_VIEWER, {"client": {"id": 2, "pan": "ABCDE1234F"}}, {"rows": []}, [])[0][
        "client"]["pan"] == "ABCDE1234F"


# ---------------------------------------------------------------- sales the history does not explain (B3)

def _oversell(env):
    """After the June 2025 sale only the 1 Jul 2025 lot (100 units) is held; this sells 300, at 20: 200 units
    (4000 of the 6000 paid out) have no purchase on file."""
    env.txn(date(2025, 9, 1), "redemption", "300", "20", "6000")


def test_units_sold_beyond_the_history_are_reported_not_dropped(env):
    _oversell(env)
    data = reports_router.capital_gains(env.db, env.scope(), fy="2025-26")
    assert data["summary"]["proceeds"] == 34000 + 2000  # FIFO covers only the 100 units on file
    (gap,) = data["data_gaps"]
    assert (gap["units"], gap["sale_value"], gap["date"], gap["folio_no"]) == (200.0, 4000.0, date(2025, 9, 1), "TAX-1")
    assert data["unexplained"] == {"sales": 1, "units": 200.0, "sale_value": 4000.0}
    note = [w for w in data["warnings"] if "200.0000 more units" in w]
    assert note and "₹4,000.00" in note[0] and "Schedule 112A" in note[0] and "Tax Test Investor" in note[0]
    # another year knows nothing of it
    assert reports_router.capital_gains(env.db, env.scope(), fy="2024-25")["data_gaps"] == []
    assert reports_router.schedule_112a(env.db, env.scope(), fy="2025-26")["data_gaps"] == data["data_gaps"]


def test_the_tax_package_and_its_files_carry_the_unexplained_units(env):
    _oversell(env)
    pkg = reports_router.tax_package(env.db, env.scope(), OFFICE_VIEWER, fy="2025-26")
    assert pkg["unexplained"]["sale_value"] == 4000 and len(pkg["data_gaps"]) == 1
    assert any("₹4,000.00" in w for w in pkg["warnings"])
    detail = list(csv.DictReader(io.StringIO(
        reports_router.tax_package_csv(env.db, env.scope(), OFFICE_VIEWER, fy="2025-26").body.decode())))
    last = detail[-1]
    assert last["Section"] == reports_router.UNEXPLAINED_SECTION and float(last["Units"]) == 200
    assert last["Cost"] == "" and last["Gain"] == "" and last["ISIN"] == "INF0TAXTEST1" and last["PAN"] == "ABCPT1234Q"
    assert sum(float(r["Sale value"]) for r in detail) == 34000 + 6000  # every rupee paid out is in the file
    book = load_workbook(io.BytesIO(reports_router.tax_package_xlsx(env.db, env.scope(), OFFICE_VIEWER, fy="2025-26").body))
    sections = [row[-5].value for row in book["Realised lots"].iter_rows(min_row=2)]
    assert sections.count(reports_router.UNEXPLAINED_SECTION) == 1
    checks = [r[1].value for r in book["Summary"].iter_rows() if r[0].value == "Check"]
    assert any("₹4,000.00" in (c or "") for c in checks)


def test_the_pdfs_list_the_unexplained_sales(env):
    import pypdf

    from app.services.pdf import statements

    _oversell(env)
    firm = env.db.get(Firm, env.firm_id)
    for kind in ("capital_gains", "tax_package"):
        body = statements.build(env.db, firm, kind, env.scope(), statements.Window(fy="2025-26"))
        text = " ".join(p.extract_text() for p in pypdf.PdfReader(io.BytesIO(body)).pages)
        assert "Sales the history does not explain" in text, kind
        assert "4,000" in text, kind


def test_a_merger_out_beyond_the_history_is_not_an_unexplained_sale(env):
    new = Scheme(amfi_code=990_700_000 + next(_ids), amc_id=env.scheme.amc_id, name="Tax Test Merged Fund - Growth",
                 category="Equity", sub_category="Large Cap Fund", isin="INF0TAXTEST4", nav=D(12), nav_date=date.today())
    env.db.add(new)
    env.db.flush()
    for scheme_id, kind, units, raw in ((env.scheme.id, "switch_out", D(150), "SOM"), (new.id, "switch_in", D(300), "SIM")):
        env.db.add(Transaction(firm_id=env.firm_id, client_id=env.client.id, folio_id=env.folio.id, scheme_id=scheme_id,
                               date=date(2025, 11, 1), type=kind, units=units, nav=D(2700) / units, amount=D(2700),
                               source="rta", raw_type=raw, rta_status="ok"))
    env.db.flush()
    data = reports_router.capital_gains(env.db, env.scope(), fy="2025-26")
    assert data["data_gaps"] == [] and data["unexplained"]["sales"] == 0
    assert any("had no purchase on file" in w for w in data["warnings"])  # the merger note says it instead
