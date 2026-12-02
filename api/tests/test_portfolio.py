from datetime import date
from decimal import Decimal as D
from itertools import count
from types import SimpleNamespace as NS

from app.services.portfolio import apply_transactions, xirr

_ids = count(1)


def txn(d, type_, units, nav):
    return NS(id=next(_ids), client_id=1, folio_id=1, scheme_id=1, date=d, type=type_,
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
    assert h.units == D(50) and h.cost == D(1000)
    assert [(r.units, r.term, r.gain) for r in realised] == [
        (D(100), "long", D(2000)),
        (D(50), "short", D(500)),
    ]


def test_debt_bought_after_april_2023_is_always_short_term():
    schemes = {1: NS(category="Debt", is_elss=False)}
    txns = [txn(date(2023, 5, 1), "purchase", "10", "100"), txn(date(2026, 5, 1), "redemption", "10", "120")]
    _, realised = apply_transactions(txns, schemes)
    assert realised[0].term == "short"


def test_xirr_of_money_doubling_in_a_year():
    assert abs(xirr([(date(2023, 1, 1), -100.0), (date(2024, 1, 1), 200.0)]) - 100) < 0.5
    assert xirr([(date(2023, 1, 1), -100.0)]) is None


# ---------------------------------------------------------------- scheme mergers in the book

from app.services.portfolio import apply_with_mergers  # noqa: E402

OLD = NS(id=1, category="Equity", sub_category="ELSS", name="Old Tax Saver", is_elss=True, isin="INF000PORT01")
NEW = NS(id=2, category="Equity", sub_category="ELSS", name="New Tax Saver", is_elss=True, isin="INF000PORT02")


def row(d, type_, units, amount, scheme_id, raw=None):
    return NS(id=next(_ids), client_id=1, folio_id=1, scheme_id=scheme_id, date=d, type=type_, units=D(units),
              nav=D(amount) / D(units), amount=D(amount), raw_type=raw)


def merger(amount: str, *, extra=(), in_first=False):
    """10 units of OLD bought for 100 in 2020, merged into 6 units of NEW on 1 Jun 2025. A CAS prints the
    market value (300) on both halves; the registrar import carries the cost (100) over."""
    out = row(date(2025, 6, 1), "switch_out", "10", amount, 1, "SWITCH_OUT_MERGER")
    into = row(date(2025, 6, 1), "switch_in", "6", amount, 2, "SWITCH_IN_MERGER")
    return [row(date(2020, 1, 10), "purchase", "10", "100", 1), *extra, *((into, out) if in_first else (out, into))]


def test_a_merger_in_the_book_keeps_the_cost_dates_and_cash_flows():
    for amount in ("300", "100"):  # a CAS and a registrar merger give the same book
        for in_first in (False, True):
            holdings, realised, _, notes = apply_with_mergers(merger(amount, in_first=in_first), {1: OLD, 2: NEW})
            assert realised == [] and notes == []
            old = next(h for h in holdings if h.scheme_id == 1)
            new = next(h for h in holdings if h.scheme_id == 2)
            assert old.units == 0 and old.cashflows == [] and old.invested_total == 0
            assert [(lot.date, lot.units, lot.cost) for lot in new.lots] == [(date(2020, 1, 10), D(6), D(100))]
            assert new.first_date == date(2020, 1, 10) and new.invested_total == 100
            assert new.cashflows == [(date(2020, 1, 10), -100.0)]
            new.nav = D(50)  # worth 300
            rate = new.xirr(date(2025, 6, 1))
            assert rate is not None and 20 < rate < 30  # 100 to 300 over about five and a half years


def test_a_plain_switch_is_still_a_sale_in_the_book():
    rows = merger("300")
    rows[1].raw_type = rows[2].raw_type = None
    _, realised, _, _ = apply_with_mergers(rows, {1: OLD, 2: NEW})
    assert [(r.cost, r.proceeds) for r in realised] == [(D(100), D(300))]


def test_a_partial_merger_moves_its_share_of_the_cash_flows():
    extra = (row(date(2021, 1, 10), "purchase", "10", "200", 1),)
    holdings, realised, _, _ = apply_with_mergers(merger("300", extra=extra), {1: OLD, 2: NEW})
    old = next(h for h in holdings if h.scheme_id == 1)
    new = next(h for h in holdings if h.scheme_id == 2)
    assert realised == [] and old.units == 10 and old.cost == 200  # the 2021 lot stays in OLD
    assert [(lot.date, lot.cost) for lot in new.lots] == [(date(2020, 1, 10), D(100))]
    # half the units merged, so half of OLD's money in goes with them; the book total is unchanged
    assert old.invested_total == new.invested_total == 150
    assert sum(a for h in holdings for _, a in h.cashflows) == -300.0


def test_a_merger_with_missing_history_counts_the_rest_on_the_merger_day():
    rows = merger("300")[1:]  # no purchase on file
    holdings, realised, _, notes = apply_with_mergers(rows, {1: OLD, 2: NEW})
    new = next(h for h in holdings if h.scheme_id == 2)
    assert realised == [] and len(notes) == 1 and "no purchase on file" in notes[0]
    assert [(lot.date, lot.units, lot.cost) for lot in new.lots] == [(date(2025, 6, 1), D(6), D(300))]
