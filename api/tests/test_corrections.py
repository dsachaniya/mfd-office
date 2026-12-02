"""Portfolio corrections (package P42): hand-entered and locked transactions, transfers that keep cost
and dates, merging and demerging clients, moving folios, and undo.

The service tests run inside one database transaction that is rolled back, under a firm made for the
test, so nothing is committed. The API tests use the seeded demo firm and delete what they add."""

from __future__ import annotations

import importlib.util
import sys
import uuid
from datetime import date
from decimal import Decimal as D
from pathlib import Path

import pytest
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app.config import settings
from app.db import SessionLocal, engine
from app.deps import Scope
from app.model_parts.client_tags import ClientTag
from app.model_parts.corrections import Correction
from app.model_parts.whatsapp import OPT_IN_SOURCES, WhatsAppOptIn
from app.models import (
    Arn,
    BankAccount,
    Client,
    Family,
    Firm,
    Folio,
    Goal,
    GoalMapping,
    RtaUpload,
    Scheme,
    Sip,
    Transaction,
    User,
)
from app.services import corrections as svc
from app.services import portfolio
from app.services.corrections import CorrectionError
from app.services.rta import pipeline
from app.services.rta.transactions import apply_transactions

_spec = importlib.util.spec_from_file_location("rta_txn_build_corr", Path(__file__).parent / "fixtures" / "rta_txn" / "build.py")
build = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = build
_spec.loader.exec_module(build)


# ---------------------------------------------------------------- a firm of the test's own

class Env:
    def __init__(self, db: Session):
        self.db = db
        firm = Firm(name="Corrections test firm")
        db.add(firm)
        db.flush()
        self.firm_id = firm.id
        db.add(Arn(firm_id=firm.id, code=build.ARN, holder_name="Test", is_primary=True))
        self.user = User(firm_id=firm.id, email=f"corr-{uuid.uuid4().hex[:10]}@example.test", name="Test Partner",
                         role="partner", password_hash="!")
        db.add(self.user)
        db.flush()
        self.equity = db.scalar(select(Scheme).where(Scheme.category == "Equity", Scheme.is_elss.is_(False),
                                                     Scheme.is_closed_ended.is_(False)).order_by(Scheme.id).limit(1))
        assert self.equity is not None, "the seeded database has an equity scheme"

    def client(self, name: str, **kw) -> Client:
        c = Client(firm_id=self.firm_id, name=name, **kw)
        self.db.add(c)
        self.db.flush()
        return c

    def folio(self, client: Client, folio_no: str, scheme: Scheme | None = None, **kw) -> Folio:
        f = Folio(client_id=client.id, amc_id=(scheme or self.equity).amc_id, folio_no=folio_no, **kw)
        self.db.add(f)
        self.db.flush()
        return f

    def txn(self, folio: Folio, when: str, kind: str, units: str, nav: str, scheme: Scheme | None = None, **kw) -> Transaction:
        units_d, nav_d = D(units), D(nav)
        t = Transaction(firm_id=self.firm_id, client_id=folio.client_id, folio_id=folio.id, scheme_id=(scheme or self.equity).id,
                        date=date.fromisoformat(when), type=kind, units=units_d, nav=nav_d, amount=(units_d * nav_d).quantize(D("0.01")),
                        source=kw.pop("source", "rta"), rta_status="ok", **kw)
        self.db.add(t)
        self.db.flush()
        return t

    def book(self, *client_ids: int) -> portfolio.Book:
        return portfolio.build_book(self.db, Scope(self.firm_id, list(client_ids), None, "all"))

    def ledger_state(self) -> dict[int, dict]:
        rows = self.db.scalars(select(Transaction).where(Transaction.firm_id == self.firm_id))
        return {t.id: {**svc.txn_fields(t), "client_id": t.client_id, "upload_id": t.upload_id, "source": t.source} for t in rows}


@pytest.fixture
def env():
    connection = engine.connect()
    outer = connection.begin()
    session = Session(bind=connection, join_transaction_mode="create_savepoint", expire_on_commit=False)
    yield Env(session)
    session.close()
    outer.rollback()
    connection.close()


def realised(book: portfolio.Book, client_id: int) -> list[tuple]:
    return sorted((r.buy_date, r.sell_date, r.units.quantize(D("0.0001")), r.cost.quantize(D("0.01")), r.term)
                  for r in book.realised if r.client_id == client_id)


# ---------------------------------------------------------------- transfers

def gift_case(env: Env):
    giver, receiver = env.client("Giver Shah"), env.client("Receiver Shah")
    fg, fr = env.folio(giver, "G-100"), env.folio(receiver, "R-200")
    env.txn(fg, "2019-05-10", "purchase", "100", "10")
    env.txn(fg, "2020-03-02", "purchase", "50", "8")
    env.txn(fg, "2021-01-04", "redemption", "30", "15")
    out = env.txn(fg, "2023-07-03", "switch_out", "100", "30", raw_type="TO")  # transmission out
    into = env.txn(fr, "2023-07-03", "switch_in", "100", "30", raw_type="TI")  # transmission in
    env.txn(fr, "2024-02-01", "redemption", "100", "32")
    env.txn(fg, "2024-05-02", "redemption", "20", "33")
    return giver, receiver, out, into


def test_gifted_holding_keeps_original_cost_basis_in_capital_gains(env):
    giver, receiver, out, into = gift_case(env)
    before_state = env.ledger_state()
    book = env.book(giver.id, receiver.id)
    # as the registrar reported it: the receiver bought at 30 in July 2023 and sold short term
    assert realised(book, receiver.id) == [(date(2023, 7, 3), date(2024, 2, 1), D("100.0000"), D("3000.00"), "short")]
    giver_before = realised(book, giver.id)
    assert any(r[1] == date(2023, 7, 3) for r in giver_before), "the transmission shows as a sale by the giver"

    plan = svc.plan_transfer(env.db, env.firm_id, out.id, into.id)
    assert [(p.date, p.units, p.cost) for p in plan.pieces] == [
        (date(2019, 5, 10), D("70.0000"), D("700.0000")), (date(2020, 3, 2), D("30.0000"), D("240.0000"))]
    entry = svc.transfer(env.db, None, env.user, out.id, into.id)
    assert entry.kind == "transfer" and set(entry.client_ids) == {giver.id, receiver.id}

    book = env.book(giver.id, receiver.id)
    # the receiver's sale now carries the giver's cost and purchase dates: long term
    assert realised(book, receiver.id) == [
        (date(2019, 5, 10), date(2024, 2, 1), D("70.0000"), D("700.00"), "long"),
        (date(2020, 3, 2), date(2024, 2, 1), D("30.0000"), D("240.00"), "long"),
    ]
    # the giver made no sale on the transfer, and every other sale is as it was
    assert realised(book, giver.id) == [r for r in giver_before if r[1] != date(2023, 7, 3)]
    assert all(h.units < D("0.001") for h in book.holdings), "units still add up to nothing left"
    # the capital gains report reads the same book
    from app.services.reports import realised_report
    report = realised_report(env.db, book, {}, date(2023, 4, 1), date(2024, 3, 31), fmv=({}, []))
    rows = [r for r in report["rows"] if r["client_id"] == receiver.id]
    assert sum(D(str(r["cost"])) for r in rows) == D("940.00") and {r["term"] for r in rows} == {"long"}

    # undo puts every row back as it was
    svc.undo(env.db, None, env.user, entry.id)
    assert env.ledger_state() == before_state
    assert realised(env.book(receiver.id), receiver.id)[0][4] == "short"
    with pytest.raises(CorrectionError):
        svc.undo(env.db, None, env.user, entry.id)


def test_transfer_checks_the_rows(env):
    giver, _receiver, out, into = gift_case(env)
    with pytest.raises(CorrectionError, match="sale"):
        svc.plan_transfer(env.db, env.firm_id, into.id, out.id)
    firm = Firm(name="Someone else")  # another firm cannot reach these rows
    env.db.add(firm)
    env.db.flush()
    with pytest.raises(CorrectionError) as e:
        svc.plan_transfer(env.db, firm.id, out.id, into.id)
    assert e.value.status == 404
    pairs = svc.transfer_candidates(env.db, env.firm_id, giver.id)
    assert [(p["out"]["id"], p["in"]["id"], p["kind"]) for p in pairs] == [(out.id, into.id, "transmission")]


def test_transfer_with_history_missing_uses_the_sale_price(env):
    giver, receiver = env.client("A"), env.client("B")
    fg, fr = env.folio(giver, "G-1"), env.folio(receiver, "R-1")
    env.txn(fg, "2022-01-03", "purchase", "40", "10")
    out = env.txn(fg, "2023-01-02", "redemption", "100", "20")
    into = env.txn(fr, "2023-01-05", "purchase", "100", "20")
    plan = svc.plan_transfer(env.db, env.firm_id, out.id, into.id)
    assert [(p.date, p.units, p.cost) for p in plan.pieces] == [
        (date(2022, 1, 3), D("40.0000"), D("400.0000")), (date(2023, 1, 2), D("60.0000"), D("1200.0000"))]
    assert plan.warnings


def test_transfer_is_refused_when_the_receiver_sold_before_it(env):
    """Lots dated on the giver's purchase dates would be used up by the receiver's own earlier sale."""
    giver, receiver = env.client("Giver"), env.client("Receiver")
    fg, fr = env.folio(giver, "G-7"), env.folio(receiver, "R-7")
    env.txn(fr, "2021-01-01", "purchase", "10", "50")
    env.txn(fr, "2022-01-01", "redemption", "10", "60")
    env.txn(fg, "2019-01-01", "purchase", "100", "10")
    out = env.txn(fg, "2023-01-02", "redemption", "100", "70")
    into = env.txn(fr, "2023-01-02", "purchase", "100", "70")
    sale_2022 = [r for r in realised(env.book(receiver.id), receiver.id) if r[1] == date(2022, 1, 1)]
    assert sale_2022 == [(date(2021, 1, 1), date(2022, 1, 1), D("10.0000"), D("500.00"), "short")]
    state = env.ledger_state()
    with pytest.raises(CorrectionError, match="redemption on 01 Jan 2022") as e:
        svc.plan_transfer(env.db, env.firm_id, out.id, into.id)
    assert e.value.status == 409
    with pytest.raises(CorrectionError):
        svc.transfer(env.db, None, env.user, out.id, into.id)
    assert env.ledger_state() == state
    assert [r for r in realised(env.book(receiver.id), receiver.id) if r[1] == date(2022, 1, 1)] == sale_2022


def test_a_switch_between_schemes_is_not_offered_and_is_warned(env):
    other = env.db.scalar(select(Scheme).where(Scheme.amc_id == env.equity.amc_id, Scheme.id != env.equity.id).limit(1))
    c = env.client("Switcher")
    f = env.folio(c, "SW/1")
    env.txn(f, "2020-01-02", "purchase", "100", "10")
    out = env.txn(f, "2024-01-02", "switch_out", "100", "20")
    into = env.txn(f, "2024-01-02", "switch_in", "50", "40", scheme=other)
    assert svc.transfer_candidates(env.db, env.firm_id, c.id) == [], "a switch is a sale for tax"
    plan = svc.plan_transfer(env.db, env.firm_id, out.id, into.id)
    assert any("sale for tax" in w for w in plan.warnings)


def test_transfer_into_a_cas_folio_keeps_later_statements_coming(env):
    """A transfer lot in an agent folio that only CAS statements fill must not make the next statement look
    like the registrar's: its new rows are still imported."""
    from app.services.cas_import import import_cas

    giver = env.client("Giver Cas")
    receiver = env.client("Receiver Cas", pan="ABCPC4321K")
    fg = env.folio(giver, "GC-1")
    env.txn(fg, "2019-04-01", "purchase", "100", "10")
    out = env.txn(fg, "2025-03-03", "redemption", "100", "30")
    scheme = env.equity

    def statement(start: date, end: date, opening: D, rows: list[tuple]) -> dict:
        close = opening + sum((r[3] for r in rows), D(0))
        return {
            "statement_period": {"from": start.strftime("%d-%b-%Y"), "to": end.strftime("%d-%b-%Y")},
            "investor_info": {"name": "Receiver Cas"}, "cas_type": "DETAILED", "file_type": "CAMS",
            "folios": [{"folio": "RC-9", "amc": "", "PAN": receiver.pan, "schemes": [{
                "scheme": scheme.name, "advisor": build.ARN, "isin": scheme.isin, "amfi": None, "rta": "CAMS",
                "open": opening, "close": close, "close_calculated": close,
                "valuation": {"date": end, "nav": D(30), "value": close * 30, "cost": None},
                "transactions": [{"date": d, "description": k, "amount": a, "units": u, "nav": n, "balance": None, "type": k}
                                 for d, k, a, u, n in rows]}]}],
        }

    first = import_cas(env.db, statement(date(2025, 1, 1), date(2025, 3, 31), D(0),
                                         [(date(2025, 3, 3), "PURCHASE", D("3000.00"), D("100.000"), D(30))]), receiver, [receiver])
    assert first.transactions_added == 1
    into = env.db.scalar(select(Transaction).where(Transaction.client_id == receiver.id, Transaction.type == "purchase"))
    assert into.source == "cas" and env.db.get(Folio, into.folio_id).held_via == "agent"
    svc.transfer(env.db, None, env.user, out.id, into.id)
    lots = env.db.scalars(select(Transaction).where(Transaction.client_id == receiver.id, Transaction.raw_type == "TRANSFER")).all()
    assert [(t.date, t.units, t.source, t.locked) for t in lots] == [(date(2019, 4, 1), D("100.0000"), "cas", True)]

    second = import_cas(env.db, statement(date(2025, 6, 1), date(2025, 6, 30), D(100),
                                          [(date(2025, 6, 5), "PURCHASE", D("620.00"), D("20.000"), D(31))]), receiver, [receiver])
    assert (second.already_with_agent, second.transactions_added) == (0, 1)
    units = {h.folio_id: h.units for h in env.book(receiver.id).holdings}
    assert units == {into.folio_id: D("120.0000")}, "the opening balance is explained by the transfer lot, not doubled"


# ---------------------------------------------------------------- merging

def merge_case(env: Env):
    keep = env.client("Asha Rao", email="asha@example.test")
    dup = env.client("ASHA RAO", pan="ABCPR1234Q", mobile="9800000001", city="Pune")
    fam = Family(firm_id=env.firm_id, name="Rao family")
    env.db.add(fam)
    env.db.flush()
    dup.family_id, dup.is_family_head = fam.id, True
    minor = env.client("Rao junior", guardian_client_id=dup.id)
    shared_keep, shared_dup = env.folio(keep, "555/1"), env.folio(dup, "555/1")
    only_dup = env.folio(dup, "777/1")
    env.txn(shared_keep, "2022-01-03", "purchase", "10", "10")
    env.txn(shared_dup, "2022-02-01", "purchase", "20", "11", rta_ref=f"T-{uuid.uuid4().hex[:8]}")
    env.txn(only_dup, "2022-03-01", "purchase", "30", "12")
    goal = Goal(client_id=dup.id, kind="house", name="House", present_cost=D(5000000), target_date=date(2030, 1, 1))
    env.db.add(goal)
    env.db.flush()
    env.db.add(GoalMapping(goal_id=goal.id, folio_id=shared_dup.id, scheme_id=env.equity.id))
    env.db.add(BankAccount(client_id=dup.id, bank_name="Bank", account_no="000123456789", ifsc="HDFC0000001"))
    env.db.add(Sip(firm_id=env.firm_id, client_id=dup.id, folio_id=shared_dup.id, scheme_id=env.equity.id, amount=D(5000),
                   start_date=date(2022, 1, 5)))
    env.db.add_all([ClientTag(firm_id=env.firm_id, client_id=keep.id, tag="HNI"), ClientTag(firm_id=env.firm_id, client_id=dup.id, tag="HNI"),
                    ClientTag(firm_id=env.firm_id, client_id=dup.id, tag="NRI")])
    # an open WhatsApp opt-in on both: a unique rule only the database knows (a partial index)
    env.db.add_all([WhatsAppOptIn(firm_id=env.firm_id, client_id=keep.id, mobile="919800000000", source=OPT_IN_SOURCES[0]),
                    WhatsAppOptIn(firm_id=env.firm_id, client_id=dup.id, mobile="919800000001", source=OPT_IN_SOURCES[0])])
    login = User(firm_id=env.firm_id, email=f"asha-{uuid.uuid4().hex[:8]}@example.test", name="Asha", role="client",
                 client_id=dup.id, password_hash="!")
    env.db.add(login)
    env.db.flush()
    return keep, dup, fam, minor, shared_keep, shared_dup, only_dup, goal, login


def firm_snapshot(env: Env, client_ids: list[int]) -> dict:
    """Every row of the tables the merge touches, for the firm's clients, as comparable values."""
    db = env.db
    db.flush()
    folio_ids = list(db.scalars(select(Folio.id).where(Folio.client_id.in_(client_ids))))
    goal_ids = list(db.scalars(select(Goal.id).where(Goal.client_id.in_(client_ids))))
    out = {}
    for model, where in (
        (Client, Client.firm_id == env.firm_id), (Family, Family.firm_id == env.firm_id),
        (Folio, Folio.client_id.in_(client_ids)), (Transaction, Transaction.firm_id == env.firm_id),
        (Goal, Goal.client_id.in_(client_ids)), (GoalMapping, GoalMapping.goal_id.in_(goal_ids or [0])),
        (BankAccount, BankAccount.client_id.in_(client_ids)), (Sip, Sip.firm_id == env.firm_id),
        (ClientTag, ClientTag.firm_id == env.firm_id), (User, User.firm_id == env.firm_id),
        (WhatsAppOptIn, WhatsAppOptIn.firm_id == env.firm_id),
    ):
        table = model.__table__
        rows = db.execute(select(table).where(where)).mappings()
        out[table.name] = sorted(repr(sorted(svc.enc_row(dict(r)).items())) for r in rows)
    out["folio_ids"] = sorted(folio_ids)
    return out


def test_merge_moves_everything_and_leaves_no_orphans(env):
    keep, dup, fam, minor, shared_keep, shared_dup, only_dup, goal, login = merge_case(env)
    ids = [keep.id, dup.id, minor.id]
    before = firm_snapshot(env, ids)
    keep_id, dup_id, fam_id, shared_dup_id = keep.id, dup.id, fam.id, shared_dup.id

    preview = svc.merge_preview(env.db, env.firm_id, keep_id, dup_id)
    assert preview["combined_folios"] == ["555/1"] and "pan" in preview["fills"] and preview["family"] == "joins"
    entry = svc.merge_clients(env.db, None, env.user, keep_id, dup_id)
    db = env.db

    # nothing points at the merged client or at the folio that was combined, in any table
    present = svc.present_tables(db)
    for table, col in svc.references("clients", present):
        assert not db.scalar(select(func.count()).select_from(table).where(col == dup_id)), f"{table.name}.{col.name}"
    for table, col in svc.references("folios", present):
        assert not db.scalar(select(func.count()).select_from(table).where(col == shared_dup_id)), f"{table.name}.{col.name}"
    assert db.get(Client, dup_id) is None and db.get(Folio, shared_dup_id) is None
    # every transaction sits in a folio of its own client
    assert not db.scalar(select(func.count()).select_from(Transaction).join(Folio, Folio.id == Transaction.folio_id)
                         .where(Transaction.firm_id == env.firm_id, Transaction.client_id != Folio.client_id))
    kept = db.get(Client, keep_id)
    assert (kept.pan, kept.mobile, kept.city, kept.email) == ("ABCPR1234Q", "9800000001", "Pune", "asha@example.test")
    assert kept.family_id == fam_id and kept.is_family_head, "the kept client takes the duplicate's place in the family"
    assert db.get(Client, minor.id).guardian_client_id == keep_id
    assert db.get(User, login.id).client_id == keep_id, "the investor login moves"
    assert db.get(Goal, goal.id).client_id == keep_id
    assert db.scalar(select(GoalMapping.folio_id).where(GoalMapping.goal_id == goal.id)) == shared_keep.id
    assert sorted(db.scalars(select(ClientTag.tag).where(ClientTag.client_id == keep_id))) == ["HNI", "NRI"]
    assert list(db.scalars(select(WhatsAppOptIn.mobile).where(WhatsAppOptIn.firm_id == env.firm_id))) == ["919800000000"]
    folios = db.scalars(select(Folio).where(Folio.client_id == keep_id)).all()
    assert sorted(f.folio_no for f in folios) == ["555/1", "777/1"]
    units = {h.folio_id: h.units for h in env.book(keep_id).holdings}
    assert units == {shared_keep.id: D("30.0000"), only_dup.id: D("30.0000")}

    # the demerge puts every row back exactly
    result = svc.undo(env.db, None, env.user, entry.id)
    assert result["undone"] and not result["kept_later_changes"]
    assert firm_snapshot(env, ids) == before
    assert db.get(Correction, entry.id).ops is None


def test_merge_keeps_a_transaction_both_folios_carry_once(env):
    """The registrar's copy in one record and a CAS statement's in the other do not double the units."""
    keep, dup = env.client("Ravi Kumar"), env.client("RAVI KUMAR")
    fk, fd = env.folio(keep, "888/1"), env.folio(dup, "888/1")
    rta = env.txn(fk, "2022-01-03", "purchase", "10", "10", rta_ref=f"C:{uuid.uuid4().hex[:8]}:1")
    cas = env.txn(fd, "2022-01-03", "purchase", "10", "10", source="cas", rta_ref=f"CAS:{uuid.uuid4().hex[:12]}")
    own = env.txn(fd, "2022-06-01", "purchase", "5", "12", source="cas", rta_ref=f"CAS:{uuid.uuid4().hex[:12]}")
    ids = [keep.id, dup.id]
    before = firm_snapshot(env, ids)
    preview = svc.merge_preview(env.db, env.firm_id, keep.id, dup.id)
    assert preview["combined_folios"] == ["888/1"] and preview["duplicate_rows"] == 1
    entry = svc.merge_clients(env.db, None, env.user, keep.id, dup.id)
    assert entry.detail["duplicate_rows"] == 1
    assert {h.folio_id: h.units for h in env.book(keep.id).holdings} == {fk.id: D("15.0000")}
    db = env.db
    assert db.get(Transaction, rta.id).type == "purchase", "the registrar's copy is the one kept"
    assert (db.get(Transaction, cas.id).type, db.get(Transaction, cas.id).locked) == ("replaced", True)
    assert db.get(Transaction, own.id).folio_id == fk.id
    svc.undo(db, None, env.user, entry.id)
    assert firm_snapshot(env, ids) == before


def test_merge_prefers_the_registrar_copy_on_the_duplicate_side(env):
    keep, dup = env.client("Keep Cas"), env.client("Dup Rta")
    fk, fd = env.folio(keep, "889/1"), env.folio(dup, "889/1")
    cas = env.txn(fk, "2022-01-03", "purchase", "10", "10", source="cas", rta_ref=f"CAS:{uuid.uuid4().hex[:12]}")
    rta = env.txn(fd, "2022-01-03", "purchase", "10.0005", "10", rta_ref=f"C:{uuid.uuid4().hex[:8]}:1")
    svc.merge_clients(env.db, None, env.user, keep.id, dup.id)
    assert env.db.get(Transaction, cas.id).type == "replaced"
    assert (env.db.get(Transaction, rta.id).type, env.db.get(Transaction, rta.id).folio_id) == ("purchase", fk.id)


def no_split_rows(env: Env) -> bool:
    return not env.db.scalar(select(func.count()).select_from(Transaction).join(Folio, Folio.id == Transaction.folio_id)
                             .where(Transaction.firm_id == env.firm_id, Transaction.client_id != Folio.client_id))


def test_demerge_takes_rows_imported_into_a_moved_folio_back(env):
    keep, dup = env.client("Keep Later"), env.client("Dup Later")
    f = env.folio(dup, "L/1")
    env.txn(f, "2022-01-03", "purchase", "10", "10")
    entry = svc.merge_clients(env.db, None, env.user, keep.id, dup.id)
    later = env.txn(env.db.get(Folio, f.id), "2024-01-03", "purchase", "4", "20")  # an import after the merge
    sip = Sip(firm_id=env.firm_id, client_id=keep.id, folio_id=f.id, scheme_id=env.equity.id, amount=D(1000),
              start_date=date(2024, 1, 5))
    env.db.add(sip)
    env.db.flush()
    assert later.client_id == keep.id
    svc.undo(env.db, None, env.user, entry.id)
    db = env.db
    assert db.get(Folio, f.id).client_id == dup.id
    assert db.get(Transaction, later.id).client_id == dup.id and db.get(Sip, sip.id).client_id == dup.id
    assert no_split_rows(env)


def test_demerge_is_refused_while_a_combined_folio_has_rows_added_since(env):
    keep, dup = env.client("Keep Comb"), env.client("Dup Comb")
    fk, fd = env.folio(keep, "C/1"), env.folio(dup, "C/1")
    env.txn(fk, "2022-01-03", "purchase", "10", "10")
    env.txn(fd, "2022-02-03", "purchase", "5", "10")
    entry = svc.merge_clients(env.db, None, env.user, keep.id, dup.id)
    later = env.txn(env.db.get(Folio, fk.id), "2024-01-03", "purchase", "4", "20")
    with pytest.raises(CorrectionError, match="1 transactions in folio C/1") as e:
        svc.undo(env.db, None, env.user, entry.id)
    assert e.value.status == 409
    env.db.delete(env.db.get(Transaction, later.id))  # the import that added it is deleted
    env.db.flush()
    svc.undo(env.db, None, env.user, entry.id)
    assert env.db.get(Folio, fd.id).client_id == dup.id and no_split_rows(env)


def test_folio_move_undo_takes_rows_imported_since(env):
    a, b = env.client("Move From"), env.client("Move To")
    f = env.folio(a, "MV/9")
    env.txn(f, "2023-01-02", "purchase", "10", "10")
    move = svc.move_folio(env.db, None, env.user, f.id, b.id)
    later = env.txn(env.db.get(Folio, f.id), "2024-01-02", "purchase", "3", "12")
    assert later.client_id == b.id
    svc.undo(env.db, None, env.user, move.id)
    assert env.db.get(Transaction, later.id).client_id == a.id and no_split_rows(env)


def test_merged_family_left_empty_goes_and_comes_back(env):
    keep = env.client("Keep")
    other_fam = Family(firm_id=env.firm_id, name="Keep's family")
    env.db.add(other_fam)
    env.db.flush()
    keep.family_id = other_fam.id
    dup = env.client("Dup")
    fam = Family(firm_id=env.firm_id, name="Dup's family")
    env.db.add(fam)
    env.db.flush()
    dup.family_id = fam.id
    env.db.flush()
    fam_id = fam.id
    entry = svc.merge_clients(env.db, None, env.user, keep.id, dup.id)
    assert env.db.get(Family, fam_id) is None, "an empty family is not left behind"
    assert env.db.get(Client, keep.id).family_id == other_fam.id
    svc.undo(env.db, None, env.user, entry.id)
    assert env.db.get(Family, fam_id) is not None and env.db.get(Client, dup.id).family_id == fam_id


def test_later_change_blocks_undo_until_it_is_undone(env):
    keep, dup = env.client("K"), env.client("D")
    f = env.folio(dup, "1/1")
    t = env.txn(f, "2023-01-02", "purchase", "5", "10")
    merge = svc.merge_clients(env.db, None, env.user, keep.id, dup.id)
    edit = svc.edit_transaction(env.db, None, env.user, t.id, {"amount": D(55)})
    with pytest.raises(CorrectionError, match="later change") as e:
        svc.undo(env.db, None, env.user, merge.id)
    assert e.value.status == 409
    svc.undo(env.db, None, env.user, edit.id)
    svc.undo(env.db, None, env.user, merge.id)
    assert env.db.get(Transaction, t.id).client_id == dup.id


# ---------------------------------------------------------------- transactions by hand and locks

def test_locked_transaction_survives_reimport(env):
    upload = RtaUpload(firm_id=env.firm_id, rta="CAMS", filename="wbr2.csv")
    env.db.add(upload)
    env.db.flush()
    schemes = env.db.scalars(select(Scheme).where(Scheme.amc_id == env.equity.amc_id).order_by(Scheme.id).limit(1)).all()
    def resolve(ref):
        return schemes[0]
    table = build.cams(
        build.cams_row("9001", "1", "01-OCT-2026", "P", "Purchase", "100.0000", "1000.00", "10.0000"),
        build.cams_row("9002", "2", "10-OCT-2026", "R", "Redemption", "40.0000", "480.00", "12.0000"),
    )
    first = apply_transactions(env.db, env.firm_id, "CAMS", table, resolve, (build.ARN,), upload_id=upload.id, today=date(2026, 11, 30))
    assert first.imported == 2
    row = env.db.scalar(select(Transaction).where(Transaction.firm_id == env.firm_id, Transaction.type == "purchase"))
    entry = svc.edit_transaction(env.db, None, env.user, row.id, {"amount": D("1005.00"), "units": D("100.5")})
    row = env.db.get(Transaction, row.id)
    assert row.locked and row.upload_id is None and row.rta_ref, "locked, off its upload, registrar number kept"
    assert entry.summary.startswith("Changed")

    count = env.db.scalar(select(func.count()).select_from(Transaction).where(Transaction.firm_id == env.firm_id))
    again = apply_transactions(env.db, env.firm_id, "CAMS", table, resolve, (build.ARN,), upload_id=None, today=date(2026, 11, 30))
    assert (again.imported, again.duplicates) == (0, 2)
    env.db.expire_all()
    row = env.db.get(Transaction, row.id)
    assert (row.amount, row.units, row.locked) == (D("1005.00"), D("100.5000"), True)
    assert env.db.scalar(select(func.count()).select_from(Transaction).where(Transaction.firm_id == env.firm_id)) == count

    # deleting the upload the row came from removes the other row, not the correction
    pipeline.delete_upload(env.db, env.firm_id, upload.id)
    env.db.expire_all()
    assert env.db.get(Transaction, row.id) is not None
    assert env.db.scalar(select(func.count()).select_from(Transaction).where(Transaction.firm_id == env.firm_id)) == 1


def test_manual_transactions_add_edit_remove_and_undo(env):
    c = env.client("Hand Entry")
    start = env.ledger_state()
    add = svc.add_transaction(env.db, None, env.user, c.id, svc.TxnInput(
        date=date(2024, 1, 2), type="purchase", units=D("12.5"), amount=D(1250), scheme_id=env.equity.id, folio_no="NEW/9"))
    txn_id = add.detail["transaction_id"]
    t = env.db.get(Transaction, txn_id)
    assert (t.source, t.locked, t.nav, env.db.get(Folio, t.folio_id).folio_no) == ("manual", True, D("100.0000"), "NEW/9")
    with pytest.raises(CorrectionError, match="future"):
        svc.add_transaction(env.db, None, env.user, c.id, svc.TxnInput(
            date=date(2999, 1, 1), type="purchase", units=D(1), amount=D(1), scheme_id=env.equity.id, folio_id=t.folio_id))
    rem = svc.remove_transaction(env.db, None, env.user, txn_id)
    assert env.db.get(Transaction, txn_id) is None
    svc.undo(env.db, None, env.user, rem.id)
    assert env.db.get(Transaction, txn_id).units == D("12.5000")
    svc.undo(env.db, None, env.user, add.id)
    assert env.ledger_state() == start
    assert not env.db.scalar(select(func.count()).select_from(Folio).where(Folio.client_id == c.id)), "the new folio goes too"


def test_imported_row_taken_out_is_retired_not_deleted(env):
    c = env.client("Imported")
    f = env.folio(c, "9/9")
    t = env.txn(f, "2024-01-02", "purchase", "10", "10", rta_ref="C:1:2")
    svc.remove_transaction(env.db, None, env.user, t.id)
    t = env.db.get(Transaction, t.id)
    assert (t.type, t.rta_status, t.locked) == ("replaced", "replaced", True)
    assert not env.book(c.id).holdings


def test_move_folio_and_held_via(env):
    a, b = env.client("From"), env.client("To")
    f = env.folio(a, "MV/1")
    t = env.txn(f, "2024-01-02", "purchase", "10", "10")
    goal = Goal(client_id=a.id, kind="car", name="Car", present_cost=D(800000), target_date=date(2028, 1, 1))
    env.db.add(goal)
    env.db.flush()
    env.db.add(GoalMapping(goal_id=goal.id, folio_id=f.id, scheme_id=env.equity.id))
    env.db.flush()
    move = svc.move_folio(env.db, None, env.user, f.id, b.id)
    assert env.db.get(Folio, f.id).client_id == b.id and env.db.get(Transaction, t.id).client_id == b.id
    assert not env.db.scalar(select(func.count()).select_from(GoalMapping).where(GoalMapping.folio_id == f.id))
    held = svc.set_held_via(env.db, None, env.user, f.id, "external", "Another app")
    assert (env.db.get(Folio, f.id).held_via, env.db.get(Folio, f.id).platform) == ("external", "Another app")
    assert not env.book(b.id).holdings or portfolio.build_book(env.db, Scope(env.firm_id, [b.id], None, "agent")).holdings == []
    svc.undo(env.db, None, env.user, held.id)
    svc.undo(env.db, None, env.user, move.id)
    assert env.db.get(Folio, f.id).client_id == a.id and env.db.get(Folio, f.id).held_via == "agent"
    assert env.db.scalar(select(func.count()).select_from(GoalMapping).where(GoalMapping.folio_id == f.id)) == 1
    other = env.folio(b, "MV/1")
    with pytest.raises(CorrectionError, match="Merge"):
        svc.move_folio(env.db, None, env.user, f.id, b.id)
    assert other.id


# ---------------------------------------------------------------- the API

@pytest.fixture
def demo():
    """Two clients in the demo firm with a transmission between them; deleted afterwards."""
    with SessionLocal() as db:
        firm_id = db.scalar(select(User.firm_id).where(User.email == settings.seed_partner_email))
        scheme = db.scalar(select(Scheme).where(Scheme.category == "Equity", Scheme.is_elss.is_(False),
                                                Scheme.is_closed_ended.is_(False)).order_by(Scheme.id).limit(1))
        tag = uuid.uuid4().hex[:6]
        a = Client(firm_id=firm_id, name=f"Corrections Giver {tag}")
        b = Client(firm_id=firm_id, name=f"Corrections Receiver {tag}")
        db.add_all([a, b])
        db.flush()
        fa = Folio(client_id=a.id, amc_id=scheme.amc_id, folio_no=f"CG-{tag}")
        fb = Folio(client_id=b.id, amc_id=scheme.amc_id, folio_no=f"CR-{tag}")
        db.add_all([fa, fb])
        db.flush()

        def t(folio, client, when, kind, units, nav):
            row = Transaction(firm_id=firm_id, client_id=client.id, folio_id=folio.id, scheme_id=scheme.id, date=date.fromisoformat(when),
                              type=kind, units=D(units), nav=D(nav), amount=D(units) * D(nav), source="rta", rta_status="ok")
            db.add(row)
            db.flush()
            return row.id

        t(fa, a, "2019-06-03", "purchase", "50", "20")
        out = t(fa, a, "2023-06-01", "switch_out", "50", "40")
        into = t(fb, b, "2023-06-01", "switch_in", "50", "40")
        t(fb, b, "2023-12-01", "redemption", "50", "45")
        db.commit()
        ids = {"a": a.id, "b": b.id, "out": out, "in": into, "fb": fb.id}
    yield ids
    with SessionLocal() as db:
        db.execute(delete(Client).where(Client.id.in_([ids["a"], ids["b"]])))
        db.commit()


def test_api_transfer_capital_gains_and_undo(partner, investor, demo):
    assert investor.get(f"/api/corrections/clients/{demo['a']}").status_code == 403
    ledger = partner.get(f"/api/corrections/clients/{demo['a']}").json()
    assert len(ledger["transactions"]) == 2 and ledger["folios"][0]["held_via"] == "agent"
    pairs = partner.get("/api/corrections/transfers/candidates", params={"client_id": demo["a"]}).json()
    assert {"out": demo["out"], "in": demo["in"]} in [{"out": p["out"]["id"], "in": p["in"]["id"]} for p in pairs]
    preview = partner.post("/api/corrections/transfers/preview", json={"out_id": demo["out"], "in_id": demo["in"]}).json()
    assert preview["cost"] == 1000.0 and preview["lots"][0]["date"] == "2019-06-03"

    def gains():
        r = partner.get("/api/reports/capital-gains", params={"client_id": demo["b"], "fy": "2023-24", "held": "all"})
        assert r.status_code == 200, r.text
        return r.json()["rows"]

    assert [(row["cost"], row["term"]) for row in gains()] == [(2000.0, "short")]
    r = partner.post("/api/corrections/transfers", json={"out_id": demo["out"], "in_id": demo["in"]})
    assert r.status_code == 201, r.text
    entry = r.json()
    assert entry["kind"] == "transfer" and entry["can_undo"]
    assert [(row["cost"], row["term"]) for row in gains()] == [(1000.0, "long")]
    history = partner.get("/api/corrections", params={"client_id": demo["b"]}).json()
    assert history[0]["id"] == entry["id"]
    with SessionLocal() as db:
        from app.model_parts.audit import AuditEvent
        event = db.scalar(select(AuditEvent).where(AuditEvent.action == "correction.transfer", AuditEvent.entity_id == str(entry["id"])))
        assert event is not None and event.before and event.after
    assert partner.post(f"/api/corrections/{entry['id']}/undo").json()["undone"]
    assert [(row["cost"], row["term"]) for row in gains()] == [(2000.0, "short")]
    assert partner.post(f"/api/corrections/{entry['id']}/undo").status_code == 409


def test_api_lock_held_via_and_errors(partner, demo):
    r = partner.patch(f"/api/corrections/transactions/{demo['out']}", json={"locked": True})
    assert r.status_code == 200 and r.json()["summary"].startswith("Locked")
    r = partner.patch(f"/api/corrections/folios/{demo['fb']}", json={"held_via": "external", "platform": "An app"})
    assert r.status_code == 200
    assert partner.patch(f"/api/corrections/folios/{demo['fb']}", json={"held_via": "external", "platform": "An app"}).status_code == 400
    assert partner.post("/api/corrections/merge/preview", json={"keep_id": demo["a"], "merge_id": demo["a"]}).status_code == 400
    assert partner.get("/api/corrections/clients/999999999").status_code == 404
    preview = partner.post("/api/corrections/merge/preview", json={"keep_id": demo["a"], "merge_id": demo["b"]}).json()
    assert preview["moves"]["folios"] == 1 and preview["moves"]["transactions"] == 2


def test_moving_a_folio_to_the_firm_gives_it_the_firms_arn_and_drops_the_outside_platform(env):
    """A folio an investor's statement filed as held elsewhere under the firm's ARN, moved to the firm by the office,
    counts under that ARN (per-ARN AUM, brokerage) and loses its outside platform; undo puts both back."""
    arn = env.db.scalar(select(Arn).where(Arn.firm_id == env.firm_id))
    second = Arn(firm_id=env.firm_id, code="ARN-424242", holder_name="Second", is_primary=False)
    env.db.add(second)
    env.db.flush()
    c = env.client("Statement Shah")
    f = env.folio(c, "HV/1", held_via="external", broker_code="ARN-424242", platform="Statement names the firm's ARN")
    env.txn(f, "2024-01-02", "purchase", "10", "10", source="cas")
    moved = svc.set_held_via(env.db, None, env.user, f.id, "agent")
    folio = env.db.get(Folio, f.id)
    assert (folio.held_via, folio.arn_id, folio.platform) == ("agent", second.id, None)
    svc.undo(env.db, None, env.user, moved.id)
    env.db.expire_all()
    folio = env.db.get(Folio, f.id)
    assert (folio.held_via, folio.arn_id, folio.platform) == ("external", None, "Statement names the firm's ARN")
    # a broker code that is not the firm's: the firm's primary ARN
    g = env.folio(c, "HV/2", held_via="external", broker_code="ARN-999999", platform="Other distributor (ARN-999999)")
    svc.set_held_via(env.db, None, env.user, g.id, "agent")
    assert (env.db.get(Folio, g.id).arn_id, env.db.get(Folio, g.id).platform) == (arn.id, None)
