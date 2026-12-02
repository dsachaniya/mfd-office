from datetime import date
from decimal import Decimal as D
from types import SimpleNamespace as NS

from app.services.portfolio import apply_transactions, xirr


def txn(d, type_, units, nav, i=[0]):
    i[0] += 1
    return NS(id=i[0], client_id=1, folio_id=1, scheme_id=1, date=d, type=type_,
              units=D(units), nav=D(nav), amount=D(units) * D(nav))


def test_fifo_sells_oldest_lot_first_and_splits_terms():
    schemes = {1: NS(category="Equity", is_elss=False)}
    txns = [
        txn(date(2022, 1, 10), "purchase", "100", "10"),
        txn(date(2024, 1, 10), "sip", "100", "20"),
        txn(date(2024, 6, 10), "redemption", "150", "30"),
    ]
    holdings, realised = apply_transactions(txns, schemes)
    h = holdings[0]
    assert h.units == D("50") and h.cost == D("1000")
    assert [(r.units, r.term, r.gain) for r in realised] == [
        (D("100"), "long", D("2000")),
        (D("50"), "short", D("500")),
    ]


def test_debt_bought_after_april_2023_is_always_short_term():
    schemes = {1: NS(category="Debt", is_elss=False)}
    txns = [txn(date(2023, 5, 1), "purchase", "10", "100"), txn(date(2026, 5, 1), "redemption", "10", "120")]
    _, realised = apply_transactions(txns, schemes)
    assert realised[0].term == "short"


def test_xirr_of_money_doubling_in_a_year():
    assert abs(xirr([(date(2023, 1, 1), -100.0), (date(2024, 1, 1), 200.0)]) - 100) < 0.5
    assert xirr([(date(2023, 1, 1), -100.0)]) is None
