"""RTA transaction normaliser (app.services.rta.transactions). Every test runs inside one database
transaction that is rolled back, under a firm made for the test, so nothing is ever committed."""

import importlib.util
import sys
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app.db import engine
from app.model_parts.broker_changes import BrokerChange
from app.models import Arn, Client, Firm, Folio, Scheme, Transaction
from app.services import portfolio
from app.services.rta.codes import IN, OUT, classify_cams, classify_kfin, is_reversal, reinvest_choice
from app.services.rta.folio import folio_key, norm_folio, same_folio
from app.services.rta.transactions import (
    TxnFileError,
    apply_transactions,
    date_order,
    dedupe_key,
    legacy_ref,
    live,
    live_units,
    parse_date,
)

_spec = importlib.util.spec_from_file_location("rta_txn_build", Path(__file__).parent / "fixtures" / "rta_txn" / "build.py")
build = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = build
_spec.loader.exec_module(build)

TODAY = date(2026, 11, 30)


class Env:
    def __init__(self, db: Session):
        self.db = db
        firm = Firm(name="RTA normaliser test firm")
        db.add(firm)
        db.flush()
        db.add(Arn(firm_id=firm.id, code=build.ARN, holder_name="Test", is_primary=True))
        db.flush()
        self.firm_id = firm.id
        amc_id = db.scalar(select(Scheme.amc_id).where(Scheme.isin.is_not(None)).group_by(Scheme.amc_id)
                           .having(func.count() >= 3).order_by(Scheme.amc_id).limit(1))
        old, new, liq = db.scalars(select(Scheme).where(Scheme.amc_id == amc_id).order_by(Scheme.id).limit(3))
        self.schemes = {"OLD": old, "NEW": new, "LIQ": liq, "INF000X01AA1": old, "INF000X01BB9": liq}

    def resolve(self, ref):
        return self.schemes.get(ref.product_code) or self.schemes.get(ref.isin)

    def run(self, table, rta="CAMS", codes=(build.ARN,), **kw):
        return apply_transactions(self.db, self.firm_id, rta, table, self.resolve, codes, today=TODAY, **kw)

    def folio(self, folio_no: str) -> Folio:
        found = [f for f in self.db.scalars(select(Folio).join(Client).where(Client.firm_id == self.firm_id))
                 if folio_key(f.folio_no) == folio_key(folio_no)]
        assert len(found) == 1, found
        return found[0]

    def units(self, folio_no: str, code: str) -> Decimal:
        return live_units(self.db, self.firm_id, self.folio(folio_no).id, self.schemes[code].id)

    def txns(self, **where) -> list[Transaction]:
        q = select(Transaction).where(Transaction.firm_id == self.firm_id).order_by(Transaction.date, Transaction.id)
        for k, v in where.items():
            q = q.where(getattr(Transaction, k) == v)
        return list(self.db.scalars(q))

    def count_rows(self) -> int:
        return (self.db.scalar(select(func.count()).select_from(Transaction).where(Transaction.firm_id == self.firm_id))
                + self.db.scalar(select(func.count()).select_from(BrokerChange).where(BrokerChange.firm_id == self.firm_id)))


@pytest.fixture
def env():
    connection = engine.connect()
    outer = connection.begin()
    session = Session(bind=connection, join_transaction_mode="create_savepoint", expire_on_commit=False)
    yield Env(session)
    session.close()
    outer.rollback()
    connection.close()


# ---------------------------------------------------------------- pure parts

def test_cams_types_by_longest_prefix():
    assert classify_cams("P", "Purchase", "", False).kind == "purchase"
    assert classify_cams("SIN", "Systematic Investment", "", False).kind == "sip"
    assert classify_cams("SI", "Switch In", "", False).kind == "switch_in"
    assert classify_cams("SIM", "", "", False).merger and classify_cams("SIM", "", "", False).direction == IN
    assert classify_cams("SOM", "", "", False).merger and classify_cams("SOM", "", "", False).direction == OUT
    assert classify_cams("TICOB", "", "", False).action == "cob"
    assert classify_cams("TOCOB", "", "", False).action == "cob" and classify_cams("TOCOB", "", "", False).direction == OUT
    assert classify_cams("TI", "", "", False).kind == "switch_in"
    assert classify_cams("TO", "", "", False).kind == "switch_out"
    assert classify_cams("BON", "", "", False).kind == "bonus"
    assert classify_cams("NFO", "", "", False).kind == "purchase"
    assert classify_cams("R", "Systematic Withdrawal", "", False).kind == "swp"
    assert classify_cams("N", "", "", False).action == "none"
    assert classify_cams("J", "", "", False).action == "none"
    assert classify_cams("DR", "", "Y", False).kind == "dividend_reinvest"
    assert classify_cams("D", "", "N", True).kind == "dividend_payout"
    assert classify_cams("DP", "IDCW Paid", "", True).kind == "dividend_payout"
    assert classify_cams("DP", "", "", False).kind == "redemption"
    assert classify_cams("XYZ", "", "", False).action == "unknown"


def test_kfin_direction_from_trflag_then_purred():
    to = classify_kfin("TO", "P", "ADD", "", "", False)
    assert (to.direction, to.kind, to.transfer) == (OUT, "switch_out", True)
    assert classify_kfin("", "P", "SIN", "", "", False).kind == "sip"
    assert classify_kfin("", "R", "", "", "", False).kind == "redemption"
    assert classify_kfin("", "P", "", "Dividend Reinvestment", "R", False).kind == "dividend_reinvest"
    assert classify_kfin("DP", "", "", "", "P", True).kind == "dividend_payout"
    assert classify_kfin("TICOB", "P", "", "", "", False).action == "cob"
    assert is_reversal("", "", "ADDR", rta="KFINTECH")
    assert is_reversal("R", "", rta="CAMS") and is_reversal("N", "Purchase Rejection", rta="CAMS")
    assert reinvest_choice("Y") == "reinvest" and reinvest_choice("Payout") == "payout" and reinvest_choice("") is None


def test_folio_key_matches_check_digits():
    assert folio_key("1234567/89") == folio_key("1234567") == folio_key(" 01234567 / 12 ") == "1234567"
    assert norm_folio(" 1234567 / 89 ") == "1234567/89" and norm_folio(1234567.0) == "1234567"
    assert same_folio("1234567/89", "1234567") and not same_folio("1234567", "1234568")


def test_date_order_decided_from_the_whole_file():
    assert date_order(["13/11/2026", "05/11/2026"], today=TODAY) == ("dmy", "proven")
    assert date_order(["11/04/2026", "11/13/2026"], today=TODAY) == ("mdy", "proven")
    assert date_order(["13/11/2026", "11/13/2026"], today=TODAY) == ("dmy", "mixed")
    # all ambiguous: day first would put 11/12 on 11 Dec, after today
    assert date_order(["11/04/2026", "11/12/2026"], today=TODAY) == ("mdy", "checked")
    # all ambiguous: day first would put the trade (2 Mar) after the report date (3 Feb)
    assert date_order(["02/03/2026"], ["03/02/2026"], today=TODAY) == ("mdy", "checked")
    assert date_order(["03/11/2026", "05/11/2026"], today=TODAY) == ("dmy", "guessed")
    assert date_order(["03-NOV-2026", "05/05/2026"], today=TODAY) == ("dmy", "none")
    assert parse_date("11/04/2026", "mdy") == date(2026, 11, 4)
    assert parse_date("11/04/2026", "dmy") == date(2026, 4, 11)
    assert parse_date("03-NOV-2026") == date(2026, 11, 3)
    assert parse_date("2026-11-03 00:00:00") == date(2026, 11, 3)
    assert parse_date(date(2026, 1, 2)) == date(2026, 1, 2)


def test_dedupe_keys_follow_openreversefeed():
    d = date(2026, 11, 5)
    assert dedupe_key("CAMS", usr_no="5001", raw_type="P", txn_no="1", when=d) == "C:5001:P:1:20261105"
    assert dedupe_key("KFINTECH", txn_no="K1", parent_no="K0", folio="5550001234", when=d) == "K:K1:K0:5550001234:20261105"
    assert len(dedupe_key("CAMS", usr_no="9" * 40, raw_type="P", txn_no="8" * 40, when=d)) <= 60


def test_unreadable_layout_is_refused(env):
    with pytest.raises(TxnFileError):
        env.run(build.Table(["FOO", "BAR"], [{"FOO": "1", "BAR": "2"}]))


# ---------------------------------------------------------------- acceptance

def test_sample_purchase_and_its_rejection_leave_zero_units(env):
    result = env.run(build.sample_cams(lines=(3, 4)))
    assert result.errors == 0, result.log
    assert result.reversed == 1 and result.reversals == 1
    assert env.units("1234567/89", "OLD") == 0
    original, rejection = env.txns(scheme_id=env.schemes["OLD"].id)
    assert original.rta_status == "reversed" and original.reversed_by_id == rejection.id
    assert rejection.rta_status == "reversal"
    # neither row has a units type, so the portfolio maths sees zero with or without live()
    assert (original.type, rejection.type) == ("reversed", "reversal")
    assert (original.raw_type, rejection.raw_type) == ("P", "PR")
    for where in ([], [live()]):
        rows = list(env.db.scalars(select(Transaction).where(Transaction.firm_id == env.firm_id, *where)
                                   .order_by(Transaction.date, Transaction.id)))
        holdings, _ = portfolio.apply_transactions(rows, {s.id: s for s in env.schemes.values()})
        assert all(h.units == 0 and h.invested_total == 0 for h in holdings)


def test_whole_sample_file(env):
    result = env.run(build.sample_cams())
    assert result.errors == 0, result.log
    assert env.units("1234567/89", "OLD") == Decimal("123.4570")


def test_reversal_of_a_redemption_restores_units(env):
    result = env.run(build.redemption_reversal())
    assert result.errors == 0, result.log
    assert env.units("1234567", "OLD") == 100
    redemption = env.txns(rta_status="reversed")
    assert len(redemption) == 1 and redemption[0].reversed_by_id is not None and redemption[0].raw_type == "R"
    rows = env.txns()  # every row, no live() filter
    holdings, _ = portfolio.apply_transactions(rows, {s.id: s for s in env.schemes.values()})
    assert holdings[0].units == 100


def test_change_of_broker_is_not_units(env):
    result = env.run(build.change_of_broker())
    assert result.errors == 0, result.log
    assert result.broker_changes == 1 and result.imported == 1
    assert env.units("1234567", "OLD") == 100  # not doubled
    change = env.db.scalar(select(BrokerChange).where(BrokerChange.firm_id == env.firm_id))
    assert (change.direction, change.from_arn, change.to_arn) == ("in", "ARN-555555", build.ARN)
    assert change.folio_id == env.folio("1234567").id and change.date == date(2026, 10, 15)
    assert len(env.txns()) == 1


def test_merger_moves_units_and_cost(env):
    result = env.run(build.merger())
    assert result.errors == 0, result.log
    assert len(result.switch_pairs) == 1
    assert env.units("1234567", "OLD") == 0 and env.units("1234567", "NEW") == 75
    live_rows = list(env.db.scalars(select(Transaction).where(Transaction.firm_id == env.firm_id, live())
                                    .order_by(Transaction.date, Transaction.id)))
    holdings, realised = portfolio.apply_transactions(live_rows, {s.id: s for s in env.schemes.values()})
    new = next(h for h in holdings if h.scheme_id == env.schemes["NEW"].id)
    assert new.cost == pytest.approx(Decimal(1000), abs=Decimal("0.01"))
    assert sum(r.gain for r in realised) == pytest.approx(0, abs=0.01)
    out_id, in_id = result.switch_pairs[0]
    assert env.db.get(Transaction, out_id).type == "switch_out" and env.db.get(Transaction, in_id).type == "switch_in"


def test_kfin_trflag_to_with_purred_p_is_transfer_out(env):
    result = env.run(build.kfin_transfer_out(), rta="KFINTECH")
    assert result.errors == 0, result.log
    out = env.txns(rta_ref=next(t.rta_ref for t in env.txns() if t.rta_ref.startswith("K:K2:")))[0]
    assert out.type == "switch_out" and out.raw_type.startswith("TO:P")
    assert env.units("5550001234", "LIQ") == 30


def test_kfin_reversal_found_by_parent_number(env):
    table = build.kfin(
        build.kfin_row("K1", "01/10/2026", purred="P", trtype="NEW", units="50.0000", amount="5000.00", nav="100.0000"),
        build.kfin_row("K9", "03/10/2026", ptrno="K1", purred="P", trtype="NEWR", desc="Purchase Reversal",
                       units="-50.0000", amount="-5000.00", nav="100.0000", mode="R"),
    )
    result = env.run(table, rta="KFINTECH")
    assert result.reversed == 1 and result.unmatched_reversals == 0
    assert env.units("5550001234", "LIQ") == 0


def test_importing_the_same_file_twice_adds_nothing(env):
    first = env.run(build.everything())
    assert first.errors == 0, first.log
    before = env.count_rows()
    second = env.run(build.everything())
    assert env.count_rows() == before
    assert second.imported == 0 and second.opening_lots == 0
    assert second.duplicates == len(build.everything().rows)


def test_month_first_file(env):
    result = env.run(build.kfin_month_first(), rta="KFINTECH")
    assert result.errors == 0, result.log
    assert result.date_order == "mdy"
    assert [t.date for t in env.txns()] == [date(2026, 11, 4), date(2026, 11, 13)]


def test_rows_under_other_brokers_are_quarantined(env):
    result = env.run(build.foreign_broker())
    assert result.imported == 1
    assert [q["row"] for q in result.quarantined] == [1, 2]
    assert "ARN-999999" in result.quarantined[0]["reason"] and result.quarantined[1]["reason"] == "no broker code"
    assert len(env.txns()) == 1


def test_stamp_duty_is_cost_and_idcw_reinvest(env):
    result = env.run(build.everything())
    buy = next(t for t in env.txns() if t.rta_ref.startswith("C:9001:"))
    assert buy.amount == Decimal("1000.00") and buy.stamp_duty == Decimal("0.50") and buy.nav == Decimal("100.0000")
    assert buy.euin == "E123456" and buy.sub_broker_code == "SUB-01" and buy.raw_type == "P"
    reinvest = next(t for t in env.txns() if t.rta_ref.startswith("C:9002:"))
    assert reinvest.type == "dividend_reinvest"
    row = next(r for r in result.reconciliation if r["folio_no"] == "7777777")
    assert row["status"] == "match" and row["file_units"] == 11.0


def test_opening_balance_only_when_history_is_missing(env):
    mid = build.cams(build.cams_row("A1", "51", "10-OCT-2026", "P", "Purchase", "10.0000", "100.00", "10.0000", balance="110.0000"))
    result = env.run(mid)
    opening = env.txns(raw_type="OPEN")
    assert result.opening_lots == 1 and len(opening) == 1
    assert opening[0].units == 100 and opening[0].date == date(2026, 10, 9) and opening[0].rta_status == "ok"
    assert env.units("1234567", "OLD") == 110
    assert result.reconciliation[0]["status"] == "opened"

    # history now on record: a later balance that disagrees is reported, not patched
    later = build.cams(build.cams_row("A2", "52", "20-OCT-2026", "P", "Purchase", "5.0000", "50.00", "10.0000", balance="120.0000"))
    result = env.run(later)
    assert result.opening_lots == 0
    assert result.reconciliation[0]["status"] == "mismatch" and result.reconciliation[0]["difference"] == -5.0

    # the real history arrives: the opening lot steps aside
    history = build.cams(build.cams_row("A0", "50", "01-SEP-2026", "P", "Purchase", "100.0000", "900.00", "9.0000"))
    result = env.run(history)
    assert result.replaced_opening_lots == 1
    lot = env.txns(raw_type="OPEN")[0]
    assert (lot.rta_status, lot.type) == ("replaced", "replaced")
    assert env.units("1234567", "OLD") == 115


def test_aum_row_alone_opens_a_lot(env):
    table = build.Table(["FOLIO_NO", "PRODCODE", "INV_NAME", "PAN", "ASONDATE", "CLOS_BAL", "BROKCODE"],
                        [{"FOLIO_NO": "4444444", "PRODCODE": "LIQ", "INV_NAME": "Test Investor C", "PAN": "ABCPC1111D",
                          "ASONDATE": "31/10/2026", "CLOS_BAL": "25.5000", "BROKCODE": build.ARN}])
    result = env.run(table)
    assert result.errors == 0, result.log
    assert result.opening_lots == 1 and env.units("4444444", "LIQ") == Decimal("25.5")
    assert env.run(table).opening_lots == 0


def test_short_folio_lands_in_the_same_folio(env):
    env.run(build.cams(build.cams_row("B1", "61", "01-OCT-2026", "P", "Purchase", "10.0000", "100.00", "10.0000")))
    env.run(build.cams(build.cams_row("B2", "62", "02-OCT-2026", "P", "Purchase", "10.0000", "100.00", "10.0000",
                                      folio="1234567", pan="")))
    assert env.units("1234567/89", "OLD") == 20


def test_rejection_saved_before_its_original(env):
    rejection = build.cams(build.cams_row("C1", "72", "05-OCT-2026", "P", "Purchase Rejection", "-10.0000", "-100.00",
                                          "10.0000", mode="R"))
    first = env.run(rejection)
    assert first.unmatched_reversals == 1
    original = build.cams(build.cams_row("C1", "71", "01-OCT-2026", "P", "Purchase", "10.0000", "100.00", "10.0000"))
    second = env.run(original)
    assert second.reversed == 1
    assert env.units("1234567", "OLD") == 0


def test_reader_table_from_p03_fits(env):
    readers = pytest.importorskip("app.services.rta.readers")
    sample = build.sample_cams(lines=(2,))
    table = readers.RawTable(source_name="WBR2.csv", header=sample.header, rows=sample.rows)
    result = env.run(table)
    assert result.imported == 1 and env.units("1234567", "OLD") == Decimal("123.4570")


# ---------------------------------------------------------------- review fixes

def test_rows_without_numbers_are_not_merged(env):
    def idcw(folio, pan, name):
        return build.cams_row("", "", "05-OCT-2026", "DR", "IDCW Reinvestment", "2.0000", "200.00", "100.0000",
                              reinvest="Y", folio=folio, pan=pan, name=name)
    table = build.cams(idcw("1111111", build.PAN_A, "Test Investor A"), idcw("2222222", build.PAN_B, "Test Investor B"),
                       idcw("2222222", build.PAN_B, "Test Investor B"))  # the same contents twice: two rows
    result = env.run(table)
    assert result.errors == 0, result.log
    assert (result.imported, result.duplicates, result.unnumbered) == (3, 0, 3)
    assert env.units("1111111", "OLD") == 2 and env.units("2222222", "OLD") == 4
    before = env.count_rows()
    again = env.run(table)
    assert (again.imported, again.duplicates) == (0, 3) and env.count_rows() == before


def test_partial_history_shrinks_the_opening_lot(env):
    aum = build.Table(["FOLIO_NO", "PRODCODE", "INV_NAME", "PAN", "ASONDATE", "CLOS_BAL", "BROKCODE"],
                      [{"FOLIO_NO": "1234567", "PRODCODE": "OLD", "INV_NAME": "Test Investor A", "PAN": build.PAN_A,
                        "ASONDATE": "31/10/2026", "CLOS_BAL": "100.0000", "BROKCODE": build.ARN}])
    assert env.run(aum).opening_lots == 1
    window = build.cams(build.cams_row("D1", "81", "01-SEP-2026", "P", "Purchase", "10.0000", "100.00", "10.0000",
                                       folio="1234567"))
    result = env.run(window)
    assert (result.shrunk_opening_lots, result.replaced_opening_lots) == (1, 0)
    lot = env.txns(raw_type="OPEN")[0]
    assert lot.units == 90 and lot.rta_status == "ok"
    assert env.units("1234567", "OLD") == 100
    env.run(window)  # the same file again changes nothing
    assert env.txns(raw_type="OPEN")[0].units == 90 and env.units("1234567", "OLD") == 100
    rest = build.cams(build.cams_row("D0", "80", "01-AUG-2026", "P", "Purchase", "90.0000", "900.00", "10.0000",
                                     folio="1234567"))
    assert env.run(rest).replaced_opening_lots == 1
    assert env.units("1234567", "OLD") == 100


def test_sell_reversal_by_code_or_sign(env):
    by_code = build.cams(
        build.cams_row("E1", "91", "01-OCT-2026", "P", "Purchase", "100.0000", "1000.00", "10.0000"),
        build.cams_row("E2", "92", "10-OCT-2026", "R", "Redemption", "40.0000", "480.00", "12.0000"),
        build.cams_row("E2", "93", "12-OCT-2026", "RR", "Redemption", "-40.0000", "-480.00", "12.0000"),
    )
    result = env.run(by_code)
    assert result.errors == 0 and result.reversed == 1, result.log
    assert env.units("1234567/89", "OLD") == 100

    by_sign = build.cams(
        build.cams_row("F1", "94", "01-OCT-2026", "P", "Purchase", "100.0000", "1000.00", "10.0000", folio="3333333"),
        build.cams_row("F2", "95", "10-OCT-2026", "R", "Redemption", "40.0000", "480.00", "12.0000", folio="3333333"),
        build.cams_row("F2", "96", "12-OCT-2026", "R", "Redemption", "-40.0000", "-480.00", "12.0000", folio="3333333"),
    )
    result = env.run(by_sign)
    assert result.errors == 0 and result.reversed == 1, result.log
    assert env.units("3333333", "OLD") == 100


def test_file_that_signs_every_sell_negative(env):
    table = build.cams(
        build.cams_row("G1", "97", "01-OCT-2026", "P", "Purchase", "100.0000", "1000.00", "10.0000"),
        build.cams_row("G2", "98", "10-OCT-2026", "R", "Redemption", "-40.0000", "-480.00", "12.0000"),
        build.cams_row("G3", "99", "11-OCT-2026", "R", "Redemption", "-10.0000", "-120.00", "12.0000"),
    )
    result = env.run(table)
    assert result.errors == 0 and result.reversals == 0, result.log
    assert env.units("1234567/89", "OLD") == 50


def test_all_ambiguous_month_first_file(env):
    table = build.kfin(
        build.kfin_row("A1", "11/04/2026", purred="P", trtype="NEW", units="10.0000", amount="1000.00", nav="100.0000"),
        build.kfin_row("A2", "11/12/2026", purred="P", trtype="ADD", units="5.0000", amount="510.00", nav="102.0000"),
    )
    result = env.run(table, rta="KFINTECH")
    assert result.errors == 0, result.log
    assert (result.date_order, result.date_order_basis) == ("mdy", "checked")
    assert [t.date for t in env.txns()] == [date(2026, 11, 4), date(2026, 11, 12)]


def test_reversal_without_number_needs_the_amount_to_agree(env):
    env.run(build.cams(build.cams_row("H1", "101", "01-OCT-2026", "P", "Purchase", "10.0000", "100.00", "10.0000")))
    rejection = build.cams(build.cams_row("H9", "109", "20-OCT-2026", "P", "Purchase Rejection", "-10.0000", "-150.00",
                                          "15.0000", mode="R"))
    result = env.run(rejection)
    assert (result.reversed, result.unmatched_reversals) == (0, 1)
    assert env.units("1234567/89", "OLD") == 10
    assert env.txns(raw_type="P")[0].rta_status == "ok"


def test_change_of_broker_alone_opens_the_holding(env):
    table = build.cams(build.cams_row("J1", "111", "15-OCT-2026", "TICOB", "Transfer In - Change of Broker", "100.0000",
                                      "1100.00", "11.0000", other="ARN-555555", folio="5555555"))
    result = env.run(table)
    assert result.errors == 0, result.log
    assert (result.broker_changes, result.opening_lots, result.imported) == (1, 1, 0)
    assert env.units("5555555", "OLD") == 100
    lot = env.txns(raw_type="OPEN")[0]
    assert lot.date == date(2026, 10, 14)
    assert [r["status"] for r in result.reconciliation] == ["opened"]
    before = env.count_rows()
    again = env.run(table)
    assert (again.duplicates, again.opening_lots) == (1, 0) and env.count_rows() == before
    assert [r["status"] for r in again.reconciliation] == ["match"]


def test_rows_the_old_importer_saved_are_duplicates(env):
    table = build.cams(build.cams_row("K1", "121", "01-OCT-2026", "P", "Purchase", "10.0000", "100.00", "10.0000"))
    env.run(table)
    txn = env.txns()[0]
    txn.rta_ref = legacy_ref("CAMS", "121", "1234567/89", env.schemes["OLD"])  # as rta_import.make_ref wrote it
    txn.rta_status = None
    env.db.flush()
    from app.services.rta_import import make_ref
    assert txn.rta_ref == make_ref("CAMS", "121", "1234567/89", env.schemes["OLD"])
    result = env.run(table)
    assert (result.imported, result.duplicates) == (0, 1)
    assert len(env.txns()) == 1


# ---------------------------------------------------------------- registrar rows after CAS rows (P24)

def cas_statement(scheme, folio: str, advisor: str, rows: list[tuple[date, str, str, str, str]], close: str) -> dict:
    """A detailed CAS with one fund: rows are (date, type, units, nav, amount)."""
    return {
        "statement_period": {"from": "01-Jan-2026", "to": "30-Nov-2026"}, "investor_info": {"name": "Test Investor A"},
        "cas_type": "DETAILED", "file_type": "CAMS",
        "folios": [{"folio": folio, "amc": "", "PAN": build.PAN_A, "schemes": [{
            "scheme": scheme.name, "advisor": advisor, "isin": None, "amfi": str(scheme.amfi_code), "rta": "CAMS",
            "open": Decimal(0), "close": Decimal(close), "close_calculated": Decimal(close),
            "valuation": {"date": date(2026, 11, 30), "nav": Decimal(12), "value": None, "cost": None},
            "transactions": [{"date": d, "type": k, "units": Decimal(u), "nav": Decimal(n), "amount": Decimal(a),
                              "description": k, "balance": None} for d, k, u, n, a in rows],
        }]}],
    }


def investor_a(env) -> Client:
    client = env.db.scalar(select(Client).where(Client.firm_id == env.firm_id, Client.pan == build.PAN_A))
    if client is None:
        client = Client(firm_id=env.firm_id, name="Test Investor A", pan=build.PAN_A)
        env.db.add(client)
        env.db.flush()
    return client


def load_cas(env, statement: dict, *, trusted: bool = True):
    """Import a statement as the office would (trusted) or as an investor's own upload (trusted=False)."""
    from app.services.cas_import import import_cas, lock_imports

    client = investor_a(env)
    lock_imports(env.db, env.firm_id)
    return import_cas(env.db, statement, client, [client], trust_firm_arn=trusted)


def hand_folio(env, folio_no: str, scheme, units: str, day: date, platform: str = "Groww") -> Folio:
    """A fund held elsewhere entered by hand (POST /wealth/external-holdings): an external folio and one purchase."""
    client = investor_a(env)
    folio = env.db.scalar(select(Folio).where(Folio.client_id == client.id, Folio.folio_no == folio_no))
    if folio is None:
        folio = Folio(client_id=client.id, amc_id=scheme.amc_id, folio_no=folio_no, held_via="external", platform=platform)
        env.db.add(folio)
        env.db.flush()
    env.db.add(Transaction(firm_id=env.firm_id, client_id=client.id, folio_id=folio.id, scheme_id=scheme.id, date=day,
                           type="purchase", units=Decimal(units), nav=Decimal(10), amount=Decimal(units) * 10, source="manual"))
    env.db.flush()
    return folio


def book_units(env) -> dict[tuple[str, int], Decimal]:
    from app.deps import Scope

    book = portfolio.build_book(env.db, Scope(env.firm_id, None, None, "all"))
    return {(book.folios[h.folio_id].held_via, h.scheme_id): h.units for h in book.open}


CAS_ROWS = [(date(2026, 3, 2), "PURCHASE", "10.000", "10.0000", "100.00"),
            (date(2026, 4, 2), "PURCHASE_SIP", "5.000", "10.0000", "50.00")]


def test_cas_folio_then_registrar_file_counts_units_once(env):
    old = env.schemes["OLD"]
    cas = load_cas(env, cas_statement(old, "1234567/89", build.ARN, CAS_ROWS, "15"))
    assert cas.transactions_added == 2
    assert env.units("1234567/89", "OLD") == 15
    registrar = build.cams(
        build.cams_row("L1", "131", "02-MAR-2026", "P", "Purchase", "10.0000", "100.00", "10.0000"),
        build.cams_row("L2", "132", "02-APR-2026", "SIN", "Systematic Investment", "5.0000", "50.00", "10.0000",
                       balance="15.0000"),
    )
    result = env.run(registrar)
    assert result.errors == 0, result.log
    assert result.replaced_cas_rows == 2 and result.opening_lots == 0
    assert env.units("1234567/89", "OLD") == 15  # the registrar's 15, not 30
    replaced = env.txns(source="cas")
    assert {(t.type, t.rta_status) for t in replaced} == {("replaced", "replaced")}
    assert sorted(t.raw_type for t in replaced) == ["purchase", "sip"]  # the type they had
    assert book_units(env) == {("agent", old.id): Decimal(15)}
    assert result.reconciliation[0]["status"] == "match"
    # the same statement again is recognised and skipped: the registrar feed keeps this fund now
    again = load_cas(env, cas_statement(old, "1234567/89", build.ARN, CAS_ROWS, "15"))
    assert again.transactions_added == 0 and env.units("1234567/89", "OLD") == 15


def test_cas_history_before_the_registrar_file_stays(env):
    old = env.schemes["OLD"]
    load_cas(env, cas_statement(old, "1234567/89", build.ARN, CAS_ROWS, "15"))
    later = build.cams(build.cams_row("M1", "141", "02-APR-2026", "SIN", "Systematic Investment", "5.0000", "50.00",
                                      "10.0000", balance="15.0000"))
    result = env.run(later)
    assert result.replaced_cas_rows == 1  # the April SIP; March is history the file does not have
    assert env.units("1234567/89", "OLD") == 15 and result.opening_lots == 0


def test_elsewhere_folio_beside_a_registrar_folio(env):
    old, new = env.schemes["OLD"], env.schemes["NEW"]
    env.run(build.cams(build.cams_row("N1", "151", "02-JAN-2026", "P", "Purchase", "20.0000", "200.00", "10.0000")))
    # the investor's statement shows a fund the firm's feed does not carry yet: it goes to '<folio> elsewhere'
    cas = load_cas(env, cas_statement(new, "1234567/89", "DIRECT", CAS_ROWS, "15"))
    assert cas.folios_added == 1
    elsewhere = env.db.scalar(select(Folio).join(Client).where(Client.firm_id == env.firm_id, Folio.held_via == "external"))
    assert elsewhere.folio_no.endswith("elsewhere")
    assert book_units(env) == {("agent", old.id): 20, ("external", new.id): 15}
    # then the registrar file brings that fund (a change of broker to the firm, say)
    result = env.run(build.cams(
        build.cams_row("N2", "152", "02-MAR-2026", "P", "Purchase", "10.0000", "100.00", "10.0000", code="NEW"),
        build.cams_row("N3", "153", "02-APR-2026", "SIN", "Systematic Investment", "5.0000", "50.00", "10.0000", code="NEW"),
    ))
    assert result.errors == 0, result.log
    assert result.replaced_cas_rows == 2
    assert book_units(env) == {("agent", old.id): 20, ("agent", new.id): 15}


def test_registrar_rows_for_a_folio_held_only_outside_the_firm_open_a_folio_of_its_own(env):
    """A CAS made the folio first (another distributor's OLD, a Direct NEW): the firm's registrar rows under its
    own ARN (after a change of broker to the firm, say) are the firm's business, so they go to an agent folio with
    the same number, never into the external one, which keeps NEW and is renamed '<folio> elsewhere'."""
    from app.deps import Scope

    old, new = env.schemes["OLD"], env.schemes["NEW"]
    load_cas(env, cas_statement(old, "1234567/89", build.OTHER_ARN, CAS_ROWS, "15"))
    load_cas(env, cas_statement(new, "1234567/89", "DIRECT", CAS_ROWS, "15"))
    outside = env.folio("1234567/89")
    assert outside.held_via == "external"
    assert book_units(env) == {("external", old.id): 15, ("external", new.id): 15}
    table = build.cams(build.cams_row("X1", "901", "02-MAY-2026", "SIN", "Systematic Investment", "5.0000", "50.00",
                                      "10.0000", balance="20.0000"))
    result = env.run(table)
    assert result.errors == 0, result.log
    assert result.new_folios == 1 and result.replaced_cas_rows == 2 and result.opening_lots == 1
    folios = {f.folio_no: f for f in env.db.scalars(select(Folio).where(Folio.client_id == outside.client_id))}
    assert set(folios) == {"1234567/89", "1234567/89 elsewhere"}
    agent = folios["1234567/89"]
    assert (agent.held_via, agent.arn_id is not None, agent.amc_id) == ("agent", True, outside.amc_id)
    assert folios["1234567/89 elsewhere"].id == outside.id and outside.held_via == "external"
    assert {t.folio_id for t in env.txns(source="rta")} == {agent.id}
    assert book_units(env) == {("agent", old.id): 20, ("external", new.id): 15}
    office = portfolio.build_book(env.db, Scope(env.firm_id, None, None, "agent"))
    assert {h.scheme_id: h.units for h in office.open} == {old.id: 20}  # in the firm's AUM
    assert not [e for e in result.log if e["level"] == "warning" and "outside the firm" in e["message"]]
    # the same file again, and the same statement again, change nothing
    again = env.run(table)
    assert (again.duplicates, again.imported, again.new_folios) == (1, 0, 0)
    cas_again = load_cas(env, cas_statement(old, "1234567/89", build.OTHER_ARN, CAS_ROWS, "15"))
    assert cas_again.transactions_added == 0
    assert book_units(env) == {("agent", old.id): 20, ("external", new.id): 15}


def test_registrar_rows_beside_an_outside_folio_without_a_balance_keep_its_history(env):
    old = env.schemes["OLD"]
    load_cas(env, cas_statement(old, "1234567", build.OTHER_ARN, CAS_ROWS, "15"))
    result = env.run(build.cams(build.cams_row("X2", "902", "02-MAY-2026", "SIN", "Systematic Investment", "5.0000",
                                               "50.00", "10.0000")))
    assert result.errors == 0, result.log
    # the numbers differ ('1234567' and '1234567/89'), so the outside folio keeps its own
    folios = {f.folio_no: f.held_via for f in env.db.scalars(select(Folio).join(Client).where(Client.firm_id == env.firm_id))}
    assert folios == {"1234567": "external", "1234567/89": "agent"}
    # no balance on file: the CAS history before the registrar's first row stays where it is
    assert result.replaced_cas_rows == 0 and result.opening_lots == 0
    assert book_units(env) == {("agent", old.id): 5, ("external", old.id): 15}


def elsewhere_with_cas(env):
    """The firm's feed holds OLD in folio 1234567/89; a CAS puts NEW (Mar 10 + Apr 5 units) in '<folio> elsewhere'."""
    env.run(build.cams(build.cams_row("Q1", "171", "02-JAN-2026", "P", "Purchase", "20.0000", "200.00", "10.0000")))
    load_cas(env, cas_statement(env.schemes["NEW"], "1234567/89", "DIRECT", CAS_ROWS, "15"))


def test_elsewhere_cas_history_stays_when_the_file_has_no_balance(env):
    old, new = env.schemes["OLD"], env.schemes["NEW"]
    elsewhere_with_cas(env)
    # a feed without a balance column that carries only the April SIP
    result = env.run(build.cams(build.cams_row("Q2", "172", "02-APR-2026", "SIN", "Systematic Investment", "5.0000",
                                               "50.00", "10.0000", code="NEW")))
    assert result.errors == 0, result.log
    assert result.replaced_cas_rows == 1 and result.opening_lots == 0  # April only: nothing stands for March
    assert book_units(env) == {("agent", old.id): 20, ("agent", new.id): 5, ("external", new.id): 10}


def test_elsewhere_cas_history_goes_when_the_balance_opens_a_lot(env):
    old, new = env.schemes["OLD"], env.schemes["NEW"]
    elsewhere_with_cas(env)
    result = env.run(build.cams(build.cams_row("Q3", "173", "02-APR-2026", "SIN", "Systematic Investment", "5.0000",
                                               "50.00", "10.0000", code="NEW", balance="15.0000")))
    assert result.errors == 0, result.log
    assert result.replaced_cas_rows == 2 and result.opening_lots == 1  # the opening lot stands for March
    assert book_units(env) == {("agent", old.id): 20, ("agent", new.id): 15}


def test_cas_rows_after_the_registrar_file_stay(env):
    old = env.schemes["OLD"]
    later = [(date(2026, m, 2), "PURCHASE_SIP", "5.000", "10.0000", "50.00") for m in (5, 6, 7)]
    load_cas(env, cas_statement(old, "1234567/89", build.ARN, CAS_ROWS + later, "30"))
    result = env.run(build.cams(
        build.cams_row("R1", "181", "02-MAR-2026", "P", "Purchase", "10.0000", "100.00", "10.0000"),
        build.cams_row("R2", "182", "02-APR-2026", "SIN", "Systematic Investment", "5.0000", "50.00", "10.0000"),
    ))
    assert result.replaced_cas_rows == 2  # March and April; May to July have no registrar row yet
    assert env.units("1234567/89", "OLD") == 30
    assert [t.date.month for t in env.txns(source="cas") if t.type != "replaced"] == [5, 6, 7]
    # the next file carries May to July and retires the rest
    more = env.run(build.cams(*(build.cams_row(f"R{m}", f"18{m}", f"02-{mon}-2026", "SIN", "Systematic Investment",
                                               "5.0000", "50.00", "10.0000")
                                for m, mon in ((5, "MAY"), (6, "JUN"), (7, "JUL")))))
    assert more.replaced_cas_rows == 3 and env.units("1234567/89", "OLD") == 30


def test_registrar_import_takes_the_import_lock_before_writing(env):
    from app.services.cas_import import LOCK_KEY

    env.run(build.cams(build.cams_row("S1", "191", "02-JAN-2026", "P", "Purchase", "1.0000", "10.00", "10.0000",
                                      folio="7777777")))
    held = env.db.scalar(text("SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND pid = pg_backend_pid() "
                              "AND classid = :a AND objid = :b"), {"a": LOCK_KEY, "b": env.firm_id})
    assert held == 1  # taken although no CAS row was there to retire


def test_gross_amount_already_includes_stamp_duty(env):
    table = build.cams(build.cams_row("P1", "161", "05-OCT-2026", "P", "Purchase", "9.9950", "1000.00", "100.0000",
                                      stamp="0.50", folio="8888888"))
    env.run(table)
    buy = env.txns()[0]
    assert buy.amount == Decimal("1000.00") and buy.stamp_duty == Decimal("0.50")


def test_dbf_field_names_cut_to_ten_characters(env):
    """A WBR2 DBF names its fields in at most 10 characters (TRNSERIALN, SCHEME_COD, ORIGINAL_T)."""
    header = ["USRTRXNO", "TRNSERIALN", "ORIGINAL_T", "FOLIO_NO", "SCHEME_COD", "INV_NAME", "PAN", "TRADDATE", "TRXNMODE",
              "TRXNTYPE", "TRXN_NATUR", "UNITS", "TRXN_AMOUN", "PURPRICE", "BROKER_COD", "CLOSING_BA"]

    def row(usr, no, orig, when, kind, nature, units, amount, mode="N", balance=""):
        return dict(zip(header, [usr, no, orig, "6666666", "OLD", "Test Investor A", build.PAN_A, when, mode, kind, nature,
                                 units, amount, "10.0000", build.ARN, balance], strict=True))

    table = build.Table(header, [
        row("Q1", "171", "", "01-OCT-2026", "P", "Purchase", "10.0000", "100.00"),
        row("Q2", "172", "", "02-OCT-2026", "P", "Purchase", "5.0000", "50.00"),
        row("Q2", "173", "Q2", "03-OCT-2026", "PR", "Purchase Rejection", "-5.0000", "-50.00", mode="R", balance="10.0000"),
    ])
    resolve = env.resolve
    env.resolve = lambda ref: env.schemes.get(ref.scheme_code) or resolve(ref)
    result = env.run(table)
    assert result.errors == 0, result.log
    assert result.unnumbered == 0 and result.reversed == 1
    assert env.units("6666666", "OLD") == 10
    assert all(t.rta_ref.startswith("C:Q") for t in env.txns())
    assert result.reconciliation[0]["status"] == "match"
    # the pipeline's renaming of cut names still works, and now leaves known names alone
    from app.services.rta import pipeline, readers

    raw = readers.RawTable(source_name="WBR2.DBF", header=header, rows=table.rows, format="dbf")
    assert pipeline._dbf_full_names(raw, "CAMS").header == header


# ---------------------------------------------------------------- locked rows, mergers for tax, EUIN declaration

def cas_period(scheme, folio: str, advisor: str, start: str, end: str, opening: str,
               rows: list[tuple[date, str, str, str, str]], close: str) -> dict:
    """cas_statement with its own period and opening balance."""
    statement = cas_statement(scheme, folio, advisor, rows, close)
    statement["statement_period"] = {"from": start, "to": end}
    statement["folios"][0]["schemes"][0]["open"] = Decimal(opening)
    return statement


def test_a_locked_cas_lot_survives_an_older_statement(env):
    old = env.schemes["OLD"]
    load_cas(env, cas_period(old, "3300001", "DIRECT", "01-Jun-2026", "30-Nov-2026", "10",
                             [(date(2026, 7, 2), "PURCHASE", "5.000", "10.0000", "50.00")], "15"))
    lot = next(t for t in env.txns(source="cas") if t.raw_type == "OPEN")
    lot.units, lot.locked = Decimal("12.0000"), True  # a manual correction
    env.db.flush()
    # the older statement explains the opening balance: an unlocked lot would be deleted
    older = load_cas(env, cas_period(old, "3300001", "DIRECT", "01-Jan-2026", "31-May-2026", "0",
                                     [(date(2026, 3, 2), "PURCHASE", "10.000", "10.0000", "100.00")], "10"))
    assert older.replaced_lots == 0 and older.adjusted_lots == 0
    env.db.expire_all()
    kept = env.db.get(Transaction, lot.id)
    assert (kept.type, kept.units, kept.locked, kept.rta_status) == ("purchase", Decimal("12.0000"), True, None)
    # the newer statement again neither moves the locked lot nor resizes it
    load_cas(env, cas_period(old, "3300001", "DIRECT", "01-Jun-2026", "30-Nov-2026", "10",
                             [(date(2026, 7, 2), "PURCHASE", "5.000", "10.0000", "50.00")], "15"))
    env.db.expire_all()
    assert env.db.get(Transaction, lot.id).units == Decimal("12.0000")


def test_a_locked_cas_purchase_is_not_undone_by_a_statement_reversal(env):
    old = env.schemes["OLD"]
    load_cas(env, cas_period(old, "3300002", "DIRECT", "01-Jan-2026", "31-Mar-2026", "0",
                             [(date(2026, 3, 2), "PURCHASE", "10.000", "10.0000", "100.00")], "10"))
    bought = env.txns(source="cas")[0]
    bought.locked = True
    env.db.flush()
    result = load_cas(env, cas_period(old, "3300002", "DIRECT", "01-Jan-2026", "31-Mar-2026", "0",
                                      [(date(2026, 3, 2), "PURCHASE", "10.000", "10.0000", "100.00"),
                                       (date(2026, 3, 5), "REVERSAL", "-10.000", "10.0000", "-100.00")], "0"))
    assert result.reversals == 1
    env.db.expire_all()
    kept = env.db.get(Transaction, bought.id)
    assert (kept.type, kept.rta_status, kept.reversed_by_id) == ("purchase", None, None)
    out = [t for t in env.txns(source="cas") if t.id != bought.id]
    assert [(t.type, t.raw_type) for t in out] == [("redemption", "REVERSAL")]  # the units still go out


def test_a_locked_registrar_row_is_not_reversed_or_its_lot_shrunk(env):
    env.run(build.cams(build.cams_row("LK1", "301", "01-OCT-2026", "P", "Purchase", "10.0000", "100.00", "10.0000")))
    bought = env.txns()[0]
    bought.locked = True
    env.db.flush()
    rejection = env.run(build.cams(build.cams_row("LK1", "302", "05-OCT-2026", "P", "Purchase Rejection", "-10.0000",
                                                  "-100.00", "10.0000", mode="R")))
    assert (rejection.reversed, rejection.unmatched_reversals) == (0, 1)
    env.db.expire_all()
    assert (env.db.get(Transaction, bought.id).type, env.db.get(Transaction, bought.id).rta_status) == ("purchase", "ok")

    aum = build.Table(["FOLIO_NO", "PRODCODE", "INV_NAME", "PAN", "ASONDATE", "CLOS_BAL", "BROKCODE"],
                      [{"FOLIO_NO": "7700770", "PRODCODE": "OLD", "INV_NAME": "Test Investor A", "PAN": build.PAN_A,
                        "ASONDATE": "31/10/2026", "CLOS_BAL": "100.0000", "BROKCODE": build.ARN}])
    assert env.run(aum).opening_lots == 1
    lot = next(t for t in env.txns(raw_type="OPEN") if t.folio_id == env.folio("7700770").id)
    lot.locked = True
    env.db.flush()
    window = env.run(build.cams(build.cams_row("LK2", "303", "01-SEP-2026", "P", "Purchase", "10.0000", "100.00",
                                               "10.0000", folio="7700770")))
    assert (window.shrunk_opening_lots, window.replaced_opening_lots) == (0, 0)
    env.db.expire_all()
    assert (env.db.get(Transaction, lot.id).units, env.db.get(Transaction, lot.id).rta_status) == (100, "ok")


def test_a_locked_cas_row_is_still_retired_beside_registrar_rows_and_named(env):
    old = env.schemes["OLD"]
    load_cas(env, cas_statement(old, "1234567/89", build.ARN, CAS_ROWS, "15"))
    sip = next(t for t in env.txns(source="cas") if t.type == "sip")
    sip.locked = True
    env.db.flush()
    result = env.run(build.cams(
        build.cams_row("L1", "131", "02-MAR-2026", "P", "Purchase", "10.0000", "100.00", "10.0000"),
        build.cams_row("L2", "132", "02-APR-2026", "SIN", "Systematic Investment", "5.0000", "50.00", "10.0000",
                       balance="15.0000"),
    ))
    assert result.replaced_cas_rows == 2
    assert env.units("1234567/89", "OLD") == 15  # not counted twice
    notes = [e["message"] for e in result.log if "locked" in e["message"]]
    assert len(notes) == 1 and f"entry #{sip.id}" in notes[0] and "02 Apr 2026" in notes[0]


def test_a_hand_entered_row_does_not_hand_a_cas_folio_to_the_feed(env):
    old = env.schemes["OLD"]
    load_cas(env, cas_statement(old, "3300003", build.ARN, CAS_ROWS[:1], "10"))
    folio = env.folio("3300003")
    assert folio.held_via == "agent"
    env.db.add(Transaction(firm_id=env.firm_id, client_id=folio.client_id, folio_id=folio.id, scheme_id=old.id,
                           date=date(2026, 3, 20), type="purchase", units=Decimal(1), nav=Decimal(10), amount=Decimal(10),
                           source="manual", locked=True))
    env.db.flush()
    again = load_cas(env, cas_statement(old, "3300003", build.ARN, CAS_ROWS, "16"))
    assert (again.already_with_agent, again.transactions_added) == (0, 1)
    assert env.units("3300003", "OLD") == 16


def test_cas_merger_rows_keep_their_type_for_tax(env):
    from app.services.tax import merger_side

    old, new = env.schemes["OLD"], env.schemes["NEW"]
    load_cas(env, cas_statement(old, "3300004", "DIRECT", [
        (date(2026, 3, 2), "PURCHASE", "10.000", "10.0000", "100.00"),
        (date(2026, 6, 1), "SWITCH_OUT_MERGER", "-10.000", "12.0000", "-120.00")], "0"))
    load_cas(env, cas_statement(new, "3300004", "DIRECT", [
        (date(2026, 6, 1), "SWITCH_IN_MERGER", "8.000", "15.0000", "120.00")], "8"))
    by_type = {t.type: t for t in env.txns(source="cas")}
    assert by_type["switch_out"].raw_type == "SWITCH_OUT_MERGER" and merger_side(by_type["switch_out"]) == "out"
    assert by_type["switch_in"].raw_type == "SWITCH_IN_MERGER" and merger_side(by_type["switch_in"]) == "in"
    assert by_type["purchase"].raw_type is None


def test_a_merger_told_by_its_description_is_marked_for_tax(env):
    from app.services.tax import merger_side

    result = env.run(build.cams(
        build.cams_row("MG1", "401", "01-OCT-2026", "P", "Purchase", "100.0000", "1000.00", "10.0000"),
        build.cams_row("MG2", "402", "20-OCT-2026", "SO", "Switch Out - Scheme Merger", "100.0000", "1500.00", "15.0000"),
        build.cams_row("MG2", "403", "20-OCT-2026", "SI", "Switch In - Scheme Merger", "75.0000", "1500.00", "20.0000",
                       code="NEW"),
    ))
    assert result.errors == 0 and len(result.switch_pairs) == 1, result.log
    out, into = (env.db.get(Transaction, i) for i in result.switch_pairs[0])
    assert (out.raw_type, merger_side(out)) == ("SO:MERGER", "out")
    assert (into.raw_type, merger_side(into)) == ("SI:MERGER", "in")
    assert env.run(build.cams(  # the same rows again are duplicates: the ref keeps the registrar's own code
        build.cams_row("MG2", "402", "20-OCT-2026", "SO", "Switch Out - Scheme Merger", "100.0000", "1500.00", "15.0000"),
    )).duplicates == 1
    # a merger the code already names is saved as the registrar wrote it
    env.run(build.merger())
    assert {t.raw_type for t in env.txns() if t.type in ("switch_out", "switch_in")} == {"SO:MERGER", "SI:MERGER", "SOM", "SIM"}


@pytest.mark.parametrize("rta", ["CAMS", "KFINTECH"])
def test_euin_declaration_flag_is_kept(env, rta):
    if rta == "CAMS":
        rows = [build.cams_row(f"EU{i}", f"50{i}", "01-OCT-2026", "P", "Purchase", "1.0000", "10.00", "10.0000")
                for i in range(4)]
        header, column = [*build.CAMS_HEADER, "EUIN_OPT"], "EUIN_OPT"
    else:
        rows = [build.kfin_row(f"EU{i}", "01/10/2026", purred="P", trtype="NEW", desc="Purchase", units="1.0000",
                               amount="10.00", nav="10.0000") for i in range(4)]
        header, column = [*build.KFIN_HEADER, "EUINOPT"], "EUINOPT"
    for row, flag in zip(rows, ("Y", "N", "", "yes"), strict=True):
        row[column] = flag
    result = env.run(build.Table(header, rows), rta=rta)
    assert result.errors == 0 and result.imported == 4, result.log
    assert [t.euin_declined for t in sorted(env.txns(), key=lambda t: t.rta_ref)] == [True, False, None, True]
    # a file without the column leaves it unknown
    env.run(build.cams(build.cams_row("EU9", "509", "02-OCT-2026", "P", "Purchase", "1.0000", "10.00", "10.0000")))
    assert env.txns(rta_ref=next(t.rta_ref for t in env.txns() if t.rta_ref.startswith("C:EU9")))[0].euin_declined is None


def test_cas_folio_matching_sees_the_whole_firm_in_a_scoped_session(env):
    from app.services import access

    old = env.schemes["OLD"]
    mine = Client(firm_id=env.firm_id, name="Test Investor A", pan=build.PAN_A)
    theirs = Client(firm_id=env.firm_id, name="Test Investor B", pan=build.PAN_B)
    env.db.add_all([mine, theirs])
    env.db.flush()
    env.db.add(Folio(client_id=theirs.id, amc_id=old.amc_id, folio_no="3300005", held_via="external"))
    env.db.flush()
    # a relationship manager who sees only investor A
    env.db.info[access.INFO_KEY] = access.Visible(user_id=0, firm_id=env.firm_id, role="rm", client_ids=[mine.id],
                                                  family_ids=[])
    try:
        result = load_cas(env, cas_statement(old, "3300005", "DIRECT", CAS_ROWS, "15"))
    finally:
        env.db.info.pop(access.INFO_KEY, None)
    assert result.folios_added == 0 and result.transactions_added == 0
    assert any("already recorded under another investor" in s for s in result.skipped)


# ---------------------------------------------------------------- folios held outside the firm, then the firm's registrar rows

def test_an_investors_statement_naming_the_firm_becomes_the_firms_folio_when_the_feed_brings_it(env):
    """An investor's own upload naming the firm's ARN is filed as held elsewhere; the registrar rows under that
    ARN then make that very folio the firm's (one folio, its number and pre-file history kept), as if the office
    had uploaded the statement."""
    from app.services.cas_import import FIRM_ARN_PLATFORM

    old = env.schemes["OLD"]
    cas = load_cas(env, cas_statement(old, "1234567/89", build.ARN, CAS_ROWS, "15"), trusted=False)
    outside = env.folio("1234567/89")
    assert (outside.held_via, outside.arn_id, outside.platform) == ("external", None, FIRM_ARN_PLATFORM)
    assert any(build.ARN in w and "held elsewhere" in w for w in cas.warnings)
    later = build.cams(build.cams_row("M1", "141", "02-APR-2026", "SIN", "Systematic Investment", "5.0000", "50.00",
                                      "10.0000", balance="15.0000"))
    result = env.run(later)
    assert result.errors == 0, result.log
    folio = env.folio("1234567/89")  # still one folio
    assert folio.id == outside.id and folio.folio_no == "1234567/89"
    assert (folio.held_via, folio.arn_id is not None, folio.platform) == ("agent", True, None)
    # as test_cas_history_before_the_registrar_file_stays: April is the registrar's, March is history it lacks
    assert (result.new_folios, result.replaced_cas_rows, result.opening_lots) == (0, 1, 0)
    assert book_units(env) == {("agent", old.id): Decimal(15)}
    assert result.reconciliation[0]["status"] == "match"


def test_an_office_upload_after_an_investors_makes_the_folio_the_firms(env):
    """An investor's own upload naming the firm's ARN is filed as held elsewhere; the office's upload of the same
    statement then makes that folio the firm's (its ARN, no platform), and the units are counted once."""
    from app.services.cas_import import FIRM_ARN_PLATFORM

    old = env.schemes["OLD"]
    statement = cas_statement(old, "1234567/89", build.ARN, CAS_ROWS, "15")
    load_cas(env, statement, trusted=False)
    outside = env.folio("1234567/89")
    assert (outside.held_via, outside.platform) == ("external", FIRM_ARN_PLATFORM)
    cas = load_cas(env, statement)
    folio = env.folio("1234567/89")
    assert folio.id == outside.id and cas.folios_added == 0 and cas.transactions_added == 0
    assert (folio.held_via, folio.arn_id is not None, folio.platform) == ("agent", True, None)
    assert any("now held through the firm" in w for w in cas.warnings)
    assert book_units(env) == {("agent", old.id): Decimal(15)}


def test_an_office_upload_leaves_a_folio_the_office_marked_as_held_elsewhere(env):
    from app.model_parts.corrections import Correction

    old = env.schemes["OLD"]
    statement = cas_statement(old, "1234567/89", build.ARN, CAS_ROWS, "15")
    load_cas(env, statement, trusted=False)
    folio = env.folio("1234567/89")
    env.db.add(Correction(firm_id=env.firm_id, client_id=folio.client_id, kind="held_via", summary="marked",
                          client_ids=[folio.client_id], detail={"folio_id": folio.id}))
    env.db.flush()
    load_cas(env, statement)
    assert env.folio("1234567/89").held_via == "external"
    assert book_units(env) == {("external", old.id): Decimal(15)}


def test_a_hand_entered_purchase_then_a_registrar_sip_with_a_balance_counts_once(env):
    old = env.schemes["OLD"]
    hand_folio(env, "1234567/89", old, "15", date(2026, 3, 1))
    result = env.run(build.cams(build.cams_row("H1", "601", "02-MAY-2026", "SIN", "Systematic Investment", "5.0000",
                                               "50.00", "10.0000", balance="20.0000")))
    assert result.errors == 0, result.log
    folio = env.folio("1234567/89")
    assert (folio.held_via, folio.platform, result.new_folios, result.opening_lots) == ("agent", None, 0, 0)
    assert book_units(env) == {("agent", old.id): Decimal(20)}  # not 15 outside plus an opening lot of 20
    assert result.reconciliation[0]["status"] == "match"


def test_a_hand_entered_holding_then_a_change_of_broker_counts_once(env):
    old = env.schemes["OLD"]
    hand_folio(env, "1234567/89", old, "15", date(2026, 3, 1))
    result = env.run(build.cams(build.cams_row("H2", "602", "15-OCT-2026", "TICOB", "Transfer In - Change of Broker",
                                               "15.0000", "150.00", "10.0000", other="ARN-555555")))
    assert result.errors == 0, result.log
    assert (result.broker_changes, result.opening_lots) == (1, 0)
    assert book_units(env) == {("agent", old.id): Decimal(15)}


def test_a_hand_entry_in_a_folio_with_other_funds_takes_the_registrar_rows_with_a_warning(env):
    old, new = env.schemes["OLD"], env.schemes["NEW"]
    load_cas(env, cas_statement(new, "1234567/89", build.OTHER_ARN, CAS_ROWS, "15"))
    hand_folio(env, "1234567/89", old, "15", date(2026, 3, 1))
    result = env.run(build.cams(build.cams_row("H3", "603", "02-MAY-2026", "SIN", "Systematic Investment", "5.0000",
                                               "50.00", "10.0000", balance="20.0000")))
    assert result.errors == 0, result.log
    assert (result.new_folios, result.opening_lots) == (0, 0)
    assert book_units(env) == {("external", old.id): Decimal(20), ("external", new.id): Decimal(15)}
    assert any(e["level"] == "warning" and "mark the folio as held through the firm" in e["message"] for e in result.log)


def test_a_folio_the_office_marked_as_held_elsewhere_stays_so(env):
    from app.model_parts.corrections import Correction

    old = env.schemes["OLD"]
    load_cas(env, cas_statement(old, "1234567/89", build.ARN, CAS_ROWS, "15"), trusted=False)
    folio = env.folio("1234567/89")
    env.db.add(Correction(firm_id=env.firm_id, client_id=folio.client_id, kind="held_via", summary="marked",
                          client_ids=[folio.client_id], detail={"folio_id": folio.id}))
    env.db.flush()
    result = env.run(build.cams(build.cams_row("H4", "604", "02-APR-2026", "SIN", "Systematic Investment", "5.0000",
                                               "50.00", "10.0000", balance="15.0000")))
    assert result.errors == 0, result.log
    assert env.folio("1234567/89").held_via == "external" and result.new_folios == 0
    assert book_units(env) == {("external", old.id): Decimal(15)}
    assert any(e["level"] == "warning" and "held outside the firm" in e["message"] for e in result.log)


def test_hand_entries_without_a_folio_number_stay_beside_the_registrar_rows_with_a_warning(env):
    """A purchase entered by hand without a number (EXT-…) of a fund the firm's registrar folio also holds may be a
    holding elsewhere (another distributor's folio at the same fund house), so the registrar rows do not retire it:
    it keeps counting, with a warning to retire the entry if it is this holding."""
    old = env.schemes["OLD"]
    number = f"EXT-{investor_a(env).id}-{old.amfi_code}"
    hand = hand_folio(env, number, old, "15", date(2026, 3, 1))
    result = env.run(build.cams(
        build.cams_row("H5", "605", "02-MAR-2026", "P", "Purchase", "10.0000", "100.00", "10.0000"),
        build.cams_row("H6", "606", "02-APR-2026", "SIN", "Systematic Investment", "5.0000", "50.00", "10.0000",
                       balance="15.0000"),
    ))
    assert result.errors == 0, result.log
    assert (result.replaced_hand_rows, result.replaced_cas_rows) == (0, 0)
    kept = env.txns(folio_id=hand.id)[0]
    assert (kept.type, kept.rta_status) == ("purchase", None)
    assert book_units(env) == {("agent", old.id): Decimal(15), ("external", old.id): Decimal(15)}
    assert any(e["level"] == "warning" and f"folio {number}: 15 units of" in e["message"]
               and "retire the entry if so" in e["message"] for e in result.log)


def test_a_hand_entry_after_the_registrar_files_last_row_counts_once(env):
    """The firm's own purchases in a folio and fund the feed carries arrive through the feed, so a hand entry in that
    folio dated after the file's last row is retired too (the next file brings it), and the balance matches."""
    old = env.schemes["OLD"]
    hand = hand_folio(env, "1234567/89", old, "15", date(2026, 6, 1))
    result = env.run(build.cams(build.cams_row("HA", "610", "02-MAY-2026", "SIN", "Systematic Investment", "5.0000",
                                               "50.00", "10.0000", balance="20.0000")))
    assert result.errors == 0, result.log
    assert result.replaced_hand_rows == 1
    assert env.txns(folio_id=hand.id, type="replaced")
    assert book_units(env) == {("agent", old.id): Decimal(20)}  # not 35
    # the history before the file is missing, so an opening lot stands for it and the units equal the balance
    assert (result.opening_lots, result.reconciliation[0]["status"]) == (1, "opened")


def test_a_hand_entry_moved_into_a_statement_folio_is_retired_by_the_registrar_rows(env):
    """cas_import moves a hand entry dated outside a statement into the statement's folio; when the firm's feed
    then carries that folio, the entry is retired with the statement's rows, never left beside them."""
    old = env.schemes["OLD"]
    hand_folio(env, f"EXT-{investor_a(env).id}-{old.amfi_code}", old, "5", date(2026, 6, 1))
    # a statement of March and April; the June purchase is after it, so it moves into the statement's folio
    cas = load_cas(env, cas_period(old, "1234567/89", build.OTHER_ARN, "01-Mar-2026", "30-Apr-2026", "0", CAS_ROWS, "15"))
    assert cas.hand_entries_moved == 1
    result = env.run(build.cams(
        build.cams_row("H7", "607", "02-MAR-2026", "P", "Purchase", "10.0000", "100.00", "10.0000"),
        build.cams_row("H8", "608", "02-APR-2026", "SIN", "Systematic Investment", "5.0000", "50.00", "10.0000"),
        build.cams_row("H9", "609", "01-JUN-2026", "P", "Purchase", "5.0000", "50.00", "10.0000", balance="20.0000"),
    ))
    assert result.errors == 0, result.log
    assert (result.replaced_cas_rows, result.replaced_hand_rows) == (2, 1)
    assert book_units(env) == {("agent", old.id): Decimal(20)}  # not 25


def test_a_hand_entry_larger_than_the_opening_balance_is_replaced_not_turned_into_a_sale(env):
    """The form asks for the units held, so a hand entry often holds today's total. Dated before a detailed statement
    that opens with fewer units, it is replaced by the opening lot instead of moved in (moved in, reconcile would turn
    the lot into a sale of the difference that never happened)."""
    from app.deps import Scope

    old = env.schemes["OLD"]
    hand_folio(env, f"EXT-{investor_a(env).id}-{old.amfi_code}", old, "25", date(2025, 12, 1))
    cas = load_cas(env, cas_period(old, "3300006", "DIRECT", "01-Mar-2026", "30-Apr-2026", "10",
                                   [(date(2026, 4, 2), "PURCHASE", "5.000", "10.0000", "50.00")], "15"))
    assert (cas.hand_entries_replaced, cas.hand_entries_moved) == (1, 0)
    assert any("more than the 10 units" in w for w in cas.warnings)
    book = portfolio.build_book(env.db, Scope(env.firm_id, None, None, "all"))
    assert book.realised == []
    assert book_units(env) == {("external", old.id): Decimal(15)}
    # within the opening balance it still moves in and stands for part of it
    other = env.schemes["NEW"]
    hand_folio(env, f"EXT-{investor_a(env).id}-{other.amfi_code}", other, "4", date(2025, 12, 1))
    cas = load_cas(env, cas_period(other, "3300007", "DIRECT", "01-Mar-2026", "30-Apr-2026", "10",
                                   [(date(2026, 4, 2), "PURCHASE", "5.000", "10.0000", "50.00")], "15"))
    assert (cas.hand_entries_replaced, cas.hand_entries_moved) == (0, 1)
    assert portfolio.build_book(env.db, Scope(env.firm_id, None, None, "all")).realised == []
    assert book_units(env)[("external", other.id)] == 15
