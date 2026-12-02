"""Business MIS (package P25): dashboard flows, SIP mining, AUM by registrar and on a past day, change of
broker, redemptions, cross-sell and targets.

Every test builds its own firm inside one database transaction that is rolled back, and reads the
API through a TestClient whose database session and signed-in partner are that firm's, so nothing
is committed and the seeded demo firm is never touched.
"""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import deps
from app.db import engine, get_db
from app.main import app
from app.model_parts.broker_changes import BrokerChange
from app.model_parts.targets import BusinessTarget
from app.models import Arn, Client, Firm, Folio, RtaUpload, Scheme, Sip, Transaction, User
from app.routers import business as business_router
from app.services import business_mis as mis

TODAY = date.today()
D = Decimal
PERPETUAL = date(2099, 12, 31)  # how registers often give a SIP with no end


def months_ago(n: int, day: int = 3) -> date:
    m = mis.month_start(TODAY, n)
    return m.replace(day=min(day, 28))


class Env:
    """A firm with two ARNs, agent and external folios, transactions of every source and SIPs in every state."""

    def __init__(self, db: Session):
        self.db = db
        firm = Firm(name="Business MIS test firm")
        db.add(firm)
        db.flush()
        self.firm = firm
        self.arn1 = Arn(firm_id=firm.id, code="ARN-990001", holder_name="Main", is_primary=True)
        self.arn2 = Arn(firm_id=firm.id, code="ARN-990002", holder_name="Second")
        db.add_all([self.arn1, self.arn2])
        db.flush()
        self.partner = User(firm_id=firm.id, email=f"mis-partner-{firm.id}@example.test", name="MIS partner",
                            password_hash="x", role="partner")
        self.staff = User(firm_id=firm.id, email=f"mis-staff-{firm.id}@example.test", name="MIS staff",
                          password_hash="x", role="staff")
        db.add_all([self.partner, self.staff])
        # two schemes of different categories (and fund houses) that have a NAV
        self.equity = db.scalar(select(Scheme).where(Scheme.category == "Equity", Scheme.nav.is_not(None)).order_by(Scheme.id).limit(1))
        self.debt = db.scalar(select(Scheme).where(Scheme.category == "Debt", Scheme.nav.is_not(None),
                                                   Scheme.amc_id != self.equity.amc_id).order_by(Scheme.id).limit(1))
        assert self.equity and self.debt, "the scheme master has no NAVs; run python -m app.seed"
        self.a = self.client("Asha Agent", self.arn1)  # equity and debt with the firm
        self.b = self.client("Bharat Single", self.arn1)  # equity only: cross-sell
        self.c = self.client("Chitra Second", self.arn2)  # under the second ARN
        self.d = self.client("Dev Nosip", self.arn1)  # no SIP at all
        self.fa_eq = self.folio(self.a, self.equity, self.arn1, "A-EQ")
        self.fa_debt = self.folio(self.a, self.debt, self.arn1, "A-DEBT")
        self.fb_eq = self.folio(self.b, self.equity, self.arn1, "B-EQ")
        self.fc_eq = self.folio(self.c, self.equity, self.arn2, "C-EQ")
        self.fa_ext = self.folio(self.a, self.equity, None, "A-EXT", held_via="external")
        self.n = 0
        self.sip_txns: list[Transaction] = []

    def client(self, name: str, arn: Arn) -> Client:
        c = Client(firm_id=self.firm.id, arn_id=arn.id, name=name, mobile="9000000000")
        self.db.add(c)
        self.db.flush()
        return c

    def folio(self, client: Client, scheme: Scheme, arn: Arn | None, no: str, held_via: str = "agent") -> Folio:
        fo = Folio(client_id=client.id, amc_id=scheme.amc_id, arn_id=arn.id if arn else None, folio_no=f"{no}-{self.firm.id}",
                   held_via=held_via, platform="An app" if held_via == "external" else None)
        self.db.add(fo)
        self.db.flush()
        return fo

    def txn(self, folio: Folio, scheme: Scheme, when: date, kind: str, amount: float, source: str = "rta",
            status: str | None = None, ref: str | None = None, upload_id: int | None = None,
            raw_type: str | None = None) -> Transaction:
        self.n += 1
        nav = scheme.nav
        t = Transaction(firm_id=self.firm.id, client_id=folio.client_id, folio_id=folio.id, scheme_id=scheme.id, date=when,
                        type=kind, amount=D(str(amount)), units=(D(str(amount)) / nav).quantize(D("0.0001")), nav=nav,
                        source=source, rta_status=status, rta_ref=ref or f"T{self.firm.id}-{self.n}", upload_id=upload_id,
                        raw_type=raw_type)
        self.db.add(t)
        return t

    def sip(self, client: Client, folio: Folio | None, scheme: Scheme, start: date, *, status: str = "active",
            end: date | None = None, ceased_on: date | None = None, registered_on: date | None = None,
            amount: float = 5000, source: str = "rta", paid: bool = True, kind: str = "SIP",
            paid_until: date | None = None, paid_source: str = "rta", upload_id: int | None = None) -> Sip:
        s = Sip(firm_id=self.firm.id, client_id=client.id, folio_id=folio.id if folio else None, scheme_id=scheme.id,
                kind=kind, amount=D(str(amount)), day=start.day, start_date=start, end_date=end, status=status,
                ceased_on=ceased_on, registered_on=registered_on, source=source, frequency="Monthly")
        self.db.add(s)
        self.db.flush()
        if paid and folio is not None:
            for due in mis.due_dates(s, start, min(TODAY, ceased_on or TODAY, end or TODAY, paid_until or TODAY)):
                self.sip_txns.append(self.txn(folio, scheme, due, "sip", amount, source=paid_source, upload_id=upload_id))
        return s


@pytest.fixture
def env():
    connection = engine.connect()
    outer = connection.begin()
    session = Session(bind=connection, join_transaction_mode="create_savepoint", expire_on_commit=False)
    e = Env(session)

    def override_db():
        yield session

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[deps.partner] = lambda: e.partner
    e.http = TestClient(app)
    yield e
    app.dependency_overrides.pop(get_db, None)
    app.dependency_overrides.pop(deps.partner, None)
    session.close()
    outer.rollback()
    connection.close()


def fixture_sips(e: Env) -> dict[str, list[Sip]]:
    """SIPs in every state; the dict says which state each should land in."""
    first_of_month = mis.month_start(TODAY)
    out = {
        "running": [
            e.sip(e.a, e.fa_eq, e.equity, months_ago(8)),
            e.sip(e.a, e.fa_debt, e.debt, months_ago(5, 12), amount=2000, paid=False),  # running but unpaid: missing
            e.sip(e.c, e.fc_eq, e.equity, months_ago(6), amount=3000),  # second ARN
            e.sip(e.b, e.fb_eq, e.equity, months_ago(10), end=TODAY + timedelta(days=30), amount=1000),  # maturing
            e.sip(e.b, e.fb_eq, e.equity, TODAY, registered_on=TODAY, amount=1500),  # new this month
        ],
        "forthcoming": [e.sip(e.a, e.fa_eq, e.equity, TODAY + timedelta(days=20), registered_on=max(first_of_month, TODAY - timedelta(days=1)),
                              amount=2500)],
        "paused": [e.sip(e.a, e.fa_eq, e.equity, months_ago(4), status="paused", amount=700)],
        "ceased": [e.sip(e.b, e.fb_eq, e.equity, months_ago(9), status="ceased", ceased_on=months_ago(2),
                         end=TODAY + timedelta(days=500), amount=4000),
                   e.sip(e.c, e.fc_eq, e.equity, months_ago(9), status="ceased", end=months_ago(1), amount=600),
                   # a perpetual SIP (ends 2099) the registrar marked ceased with no cease date; last paid 3 months ago
                   e.sip(e.b, e.fb_eq, e.equity, months_ago(9), status="ceased", end=PERPETUAL, paid_until=months_ago(3),
                         amount=1200)],
        "expired": [e.sip(e.a, e.fa_eq, e.equity, months_ago(20), status="expired", end=months_ago(3), amount=800),
                    e.sip(e.a, e.fa_eq, e.equity, months_ago(14), end=months_ago(1, 1), amount=900),  # past its end, still "active"
                    e.sip(e.a, e.fa_eq, e.equity, months_ago(12), status="expired", end=PERPETUAL, paid_until=months_ago(4),
                          amount=650)],  # expired by status only
        "rejected": [e.sip(e.c, e.fc_eq, e.equity, months_ago(2), status="rejected", amount=300, paid=False)],
    }
    # never in the firm's book: on a folio held elsewhere, and from a CAS statement with no folio
    e.sip(e.a, e.fa_ext, e.equity, months_ago(6), amount=99000)
    e.sip(e.a, None, e.equity, months_ago(6), amount=88000, source="cas", paid=False)
    e.db.flush()
    return out


# ---------------------------------------------------------------- dashboard flows

def test_dashboard_flows_count_agent_money_only_and_follow_the_arn(env):
    e = env
    recent = TODAY - timedelta(days=5)
    e.txn(e.fa_eq, e.equity, recent, "purchase", 10000)  # counted
    e.txn(e.fc_eq, e.equity, recent, "purchase", 20000)  # counted, second ARN
    e.txn(e.fa_ext, e.equity, recent, "purchase", 50000)  # held elsewhere: never
    e.txn(e.fa_eq, e.equity, recent, "purchase", 70000, source="cas")  # from a CAS statement: never
    e.txn(e.fa_eq, e.equity, recent, "purchase", 30000, status="reversed")  # reversed registrar row: never
    e.txn(e.fa_eq, e.equity, recent, "redemption", 3000)
    e.txn(e.fa_ext, e.equity, recent, "redemption", 40000)  # elsewhere
    e.txn(e.fa_eq, e.equity, TODAY - timedelta(days=45), "purchase", 11000)  # too old
    sip = e.sip(e.a, e.fa_eq, e.equity, months_ago(3))
    e.db.flush()
    sip_30d = sum(float(t.amount) for t in e.sip_txns if t.date >= TODAY - timedelta(days=30))

    d = e.http.get("/api/dashboard").json()
    assert d["flows_30d"]["lumpsum"] == 30000
    assert d["flows_30d"]["redemption"] == 3000
    assert d["flows_30d"]["sip"] == pytest.approx(sip_30d)
    assert d["flows_30d"]["net"] == pytest.approx(30000 + sip_30d - 3000)
    assert d["sip_count"] == 1 and d["sip_monthly"] == float(sip.amount)

    one = e.http.get("/api/dashboard", params={"arn_id": e.arn2.id}).json()
    assert one["flows_30d"] == {"lumpsum": 20000, "sip": 0, "redemption": 0, "net": 20000}
    assert one["sip_count"] == 0


def test_summary_and_statistics_leave_out_cas_and_reversed_rows(env):
    e = env
    e.txn(e.fa_eq, e.equity, TODAY, "purchase", 10000)
    e.txn(e.fa_eq, e.equity, TODAY, "purchase", 70000, source="cas")
    e.txn(e.fa_eq, e.equity, TODAY, "purchase", 30000, status="reversed")
    e.db.flush()
    s = e.http.get("/api/business/summary").json()
    assert s["month"]["purchase"] == 10000
    st = e.http.get("/api/business/statistics").json()
    assert st["rows"][-1]["purchase"] == 10000


def test_statistics_says_demo_only_while_every_row_is_the_seeds(env):
    e = env
    e.txn(e.fa_eq, e.equity, TODAY, "purchase", 10000, ref="SEED-mis-1")
    e.txn(e.fa_eq, e.equity, TODAY, "purchase", 5000, source="cas", ref="CAS:mis-1")  # an investor's CAS never decides it
    e.db.flush()
    assert e.http.get("/api/business/statistics").json()["demo_data"] is True
    e.txn(e.fa_eq, e.equity, TODAY, "purchase", 10000, ref="C:123:P:456:20261101")  # a registrar row
    e.db.flush()
    assert e.http.get("/api/business/statistics").json()["demo_data"] is False


# ---------------------------------------------------------------- SIP mining

def test_sip_mining_counts_match_the_fixture_sips_in_every_state(env):
    e = env
    sips = fixture_sips(e)
    book = e.http.get("/api/business/sip-book").json()
    counts = book["counts"]
    for state, rows in sips.items():
        assert counts[state]["count"] == len(rows), state
        assert counts[state]["amount"] == pytest.approx(sum(float(s.amount) for s in rows)), state
    by_id = {r["sip_id"]: r["state"] for r in book["rows"]}
    for state, rows in sips.items():
        assert all(by_id[s.id] == state for s in rows), state
    assert len(book["rows"]) == sum(len(v) for v in sips.values())  # external and CAS SIPs left out
    assert counts["new_this_month"]["count"] == 2  # the new running one and the forthcoming one
    assert counts["maturing"]["count"] == 1
    running = sips["running"]
    assert book["book"] == {"count": len(running), "amount": sum(float(s.amount) for s in running),
                            "investors": len({s.client_id for s in running}),
                            "average": round(sum(float(s.amount) for s in running) / len(running), 2)}
    # missing: only the running SIP with no instalments
    assert [r["sip_id"] for r in book["missing"]] == [running[1].id]
    assert book["missing"][0]["missed_count"] >= 2 and book["missing"][0]["last_paid"] is None
    # clients with no running SIP: Dev only (Asha, Bharat and Chitra each have one)
    assert [r["client_id"] for r in book["no_sip"]] == [e.d.id]
    # the trend's last point is today's book
    assert book["trend"][-1]["count"] == len(running)
    assert book["trend"][-1]["amount"] == pytest.approx(sum(float(s.amount) for s in running))
    # a SIP ceased with no cease date and a 2099 end: never shown as ceasing in 2099; its last instalment
    # stands in for the stop, in Statistics too, and it is out of the targets' SIP book
    perpetual = {r["sip_id"]: r for r in book["rows"]}[sips["ceased"][2].id]
    assert perpetual["ceased_on"] is None and perpetual["last_paid"] == months_ago(3).isoformat()
    stats = {r["month"]: r for r in e.http.get("/api/business/statistics").json()["rows"]}
    assert stats[mis.month_start(TODAY, 3).isoformat()]["sips_ceased"] == 1
    assert stats[mis.month_start(TODAY, 2).isoformat()]["sips_ceased"] == 1
    assert stats[mis.month_start(TODAY, 1).isoformat()]["sips_ceased"] == 1
    this_month = next(r for r in e.http.get("/api/business/targets").json()["rows"] if r["current"])
    assert this_month["actual"]["sip_book"] == pytest.approx(sum(float(s.amount) for s in running))


def test_sip_mining_follows_the_arn(env):
    e = env
    sips = fixture_sips(e)
    one = e.http.get("/api/business/sip-book", params={"arn_id": e.arn2.id}).json()
    assert one["counts"]["running"]["count"] == 1
    assert one["counts"]["ceased"]["count"] == 1
    assert one["counts"]["rejected"]["count"] == 1
    assert {r["sip_id"] for r in one["rows"]} == {sips["running"][2].id, sips["ceased"][1].id, sips["rejected"][0].id}
    assert [r["client_id"] for r in one["no_sip"]] == []


def test_sip_state_rules():
    s = SimpleNamespace(status="ceased", ceased_on=date(2026, 5, 1), end_date=date(2026, 5, 1), start_date=date(2025, 1, 1))
    assert mis.sip_state(s, TODAY) == "expired"  # ceased on its last day: ran its course
    s.ceased_on = date(2026, 3, 1)
    assert mis.sip_state(s, TODAY) == "ceased"


def test_an_ended_sip_with_no_stop_date_is_not_live_today():
    for status in ("ceased", "expired"):
        s = SimpleNamespace(id=1, status=status, ceased_on=None, end_date=PERPETUAL, start_date=date(2025, 1, 1))
        assert mis.stop_unknown(s, TODAY)
        assert not mis.sip_live_on(s, TODAY, TODAY)
        assert mis.sip_stopped(s, TODAY) == TODAY  # nothing to go by
        last = date(2025, 6, 3)
        assert mis.sip_stopped(s, TODAY, last) == last
        assert mis.sip_live_on(s, date(2025, 5, 31), TODAY, last) and not mis.sip_live_on(s, date(2025, 6, 30), TODAY, last)
        assert mis.known_stop(s, TODAY, {}) is None and mis.known_stop(s, TODAY, {1: last}) == last
    # a cease date in the future: still not in today's book
    s = SimpleNamespace(id=2, status="ceased", ceased_on=TODAY + timedelta(days=10), end_date=None, start_date=date(2025, 1, 1))
    assert not mis.sip_live_on(s, TODAY, TODAY)


# ---------------------------------------------------------------- AUM by registrar and on a past day

def test_aum_breakup_splits_by_registrar_and_on_a_past_day(env):
    e = env
    upload = RtaUpload(firm_id=e.firm.id, rta="KFINTECH", filename="mfsd201.dbf")
    e.db.add(upload)
    e.db.flush()
    e.txn(e.fa_eq, e.equity, months_ago(6), "purchase", 100000, ref="C:1:P:2:20260101")  # CAMS by its reference
    e.txn(e.fa_debt, e.debt, months_ago(6), "purchase", 50000, upload_id=upload.id)  # KFintech by its file
    e.txn(e.fb_eq, e.equity, months_ago(6), "purchase", 25000)  # nothing to go by
    e.txn(e.fa_eq, e.equity, TODAY - timedelta(days=2), "purchase", 40000, ref="C:9:P:9:20261128")
    e.db.flush()
    data = e.http.get("/api/business/aum-breakup").json()
    rta = {r["name"]: r for r in data["rta"]}
    assert set(rta) <= {"CAMS", "KFintech", "Not known"} and "KFintech" in rta
    assert sum(r["aum"] for r in data["rta"]) == pytest.approx(data["total"], abs=0.05)
    assert sum(r["aum"] for r in data["amc"]) == pytest.approx(data["total"], abs=0.05)
    assert rta["KFintech"]["holdings"] == 1

    before = (TODAY - timedelta(days=10)).isoformat()
    past = e.http.get("/api/business/aum-breakup", params={"as_on": before}).json()
    assert past["as_on"] == before
    cost_then = sum(r["cost"] for r in past["scheme"])
    assert cost_then == pytest.approx(175000, abs=1)  # the 40,000 bought two days ago is not in it
    assert e.http.get("/api/business/aum-breakup", params={"as_on": (TODAY + timedelta(days=1)).isoformat()}).status_code == 422


# ---------------------------------------------------------------- change of broker

def test_change_of_broker_lists_ticob_in_folios(env):
    e = env
    for n, (direction, when, folio) in enumerate([("in", months_ago(1), e.fa_eq), ("in", months_ago(2), e.fc_eq),
                                                  ("out", months_ago(1), e.fb_eq)]):
        e.db.add(BrokerChange(
            firm_id=e.firm.id, client_id=folio.client_id, folio_id=folio.id, scheme_id=e.equity.id, rta="CAMS",
            folio_no=folio.folio_no, date=when, direction=direction, units=D("100"), amount=D("5000"),
            from_arn="ARN-111" if direction == "in" else (e.arn1.code if folio.arn_id == e.arn1.id else e.arn2.code),
            to_arn=(e.arn1.code if folio.arn_id == e.arn1.id else e.arn2.code) if direction == "in" else "ARN-222",
            raw_type="TICOB" if direction == "in" else "TOCOB", rta_ref=f"cob-{e.firm.id}-{n}"))
    e.db.flush()
    data = e.http.get("/api/business/broker-change").json()
    assert data["in"]["count"] == 2 and data["out"]["count"] == 1
    ins = [r for r in data["rows"] if r["direction"] == "in"]
    assert {r["folio_no"] for r in ins} == {e.fa_eq.folio_no, e.fc_eq.folio_no}
    assert all(r["value"] == pytest.approx(100 * float(e.equity.nav), abs=0.01) for r in ins)
    assert data["in"]["value"] == pytest.approx(200 * float(e.equity.nav), abs=0.02)

    only_in = e.http.get("/api/business/broker-change", params={"direction": "in"}).json()
    assert [r["direction"] for r in only_in["rows"]] == ["in", "in"]
    second = e.http.get("/api/business/broker-change", params={"arn_id": e.arn2.id}).json()
    assert [r["folio_no"] for r in second["rows"]] == [e.fc_eq.folio_no]
    recent = e.http.get("/api/business/broker-change", params={"start": mis.month_start(TODAY, 1).isoformat()}).json()
    assert recent["in"]["count"] == 1 and recent["out"]["count"] == 1


# ---------------------------------------------------------------- redemptions and cross-sell

def test_redemption_analysis_and_cross_sell(env):
    e = env
    e.txn(e.fa_eq, e.equity, months_ago(6), "purchase", 100000)
    e.txn(e.fa_debt, e.debt, months_ago(6), "purchase", 50000)
    e.txn(e.fb_eq, e.equity, months_ago(6), "purchase", 30000)
    e.txn(e.fc_eq, e.equity, months_ago(6), "purchase", 20000)
    e.txn(e.fa_eq, e.equity, months_ago(1), "redemption", 20000)  # partial
    e.txn(e.fa_debt, e.debt, months_ago(1), "redemption", 50000)  # the whole holding
    e.txn(e.fa_ext, e.equity, months_ago(1), "redemption", 90000)  # elsewhere: never
    e.db.flush()
    r = e.http.get("/api/business/redemptions").json()
    assert r["count"] == 2 and r["total"] == 70000 and r["full_exits"] == 1
    assert {row["full_exit"] for row in r["rows"] if row["category"] == "Debt"} == {True}
    assert {c["name"]: c["amount"] for c in r["by_category"]} == {"Debt": 50000, "Equity": 20000}
    assert r["gross_sales"] == 200000 and r["redemption_ratio"] == 35.0

    x = e.http.get("/api/business/cross-sell").json()
    # Asha holds a little equity only now (her debt is gone), Bharat and Chitra equity only
    assert {row["client_id"] for row in x["rows"]} == {e.a.id, e.b.id, e.c.id}
    assert all(row["category"] == "Equity" and "Debt" in row["missing"] for row in x["rows"])


# ---------------------------------------------------------------- targets

def call_save(e: Env, user: User, body: dict):
    request = SimpleNamespace(scope={})
    return business_router.save_targets(business_router.TargetsIn.model_validate(body), request, e.db, user)


def test_targets_show_percent_achieved(env):
    e = env
    month = mis.month_start(TODAY)
    e.txn(e.fa_eq, e.equity, month, "purchase", 40000)
    e.txn(e.fa_eq, e.equity, month, "redemption", 10000)
    e.sip(e.a, e.fa_eq, e.equity, months_ago(3), amount=5000)
    e.db.flush()
    saved = call_save(e, e.partner, {"targets": [
        {"month": TODAY.isoformat(), "metric": "net_sales", "amount": 100000},
        {"month": month.isoformat(), "metric": "sip_book", "amount": 10000},
        {"month": month.isoformat(), "metric": "aum", "amount": 1000000},
    ]})
    assert saved == {"saved": 3, "cleared": 0}
    data = e.http.get("/api/business/targets").json()
    row = next(r for r in data["rows"] if r["month"] == month.isoformat())
    assert row["current"] is True
    net = row["actual"]["net_sales"]
    sip_paid_this_month = sum(float(t.amount) for t in e.sip_txns if t.date >= month)
    assert net == pytest.approx(30000 + sip_paid_this_month)
    assert row["achieved_pct"]["net_sales"] == pytest.approx(round(net / 100000 * 100, 2))
    assert row["actual"]["sip_book"] == 5000 and row["achieved_pct"]["sip_book"] == 50.0
    assert row["achieved_pct"]["aum"] == pytest.approx(round(row["actual"]["aum"] / 1000000 * 100, 2))
    assert data["can_edit"] is True
    future = [r for r in data["rows"] if r["future"]]
    assert all(r["actual"]["aum"] is None and r["achieved_pct"]["aum"] is None for r in future)

    # the same month again updates; an empty amount clears; one ARN's targets are its own
    call_save(e, e.partner, {"targets": [{"month": month.isoformat(), "metric": "sip_book", "amount": 20000},
                                         {"month": month.isoformat(), "metric": "aum", "amount": None}]})
    call_save(e, e.partner, {"arn_id": e.arn2.id, "targets": [{"month": month.isoformat(), "metric": "sip_book", "amount": 1}]})
    assert e.db.scalar(select(func.count()).select_from(BusinessTarget).where(BusinessTarget.firm_id == e.firm.id)) == 3
    row = next(r for r in e.http.get("/api/business/targets").json()["rows"] if r["month"] == month.isoformat())
    assert row["target"] == {"aum": None, "net_sales": 100000, "sip_book": 20000}
    assert row["achieved_pct"]["sip_book"] == 25.0
    arn_row = next(r for r in e.http.get("/api/business/targets", params={"arn_id": e.arn2.id}).json()["rows"]
                   if r["month"] == month.isoformat())
    assert arn_row["target"]["sip_book"] == 1 and arn_row["actual"]["sip_book"] == 0


def test_targets_are_the_partners_and_the_firms_own(env):
    e = env
    with pytest.raises(HTTPException) as refused:
        call_save(e, e.staff, {"targets": [{"month": TODAY.isoformat(), "metric": "aum", "amount": 1}]})
    assert refused.value.status_code == 403
    other = e.db.scalar(select(Arn).where(Arn.firm_id != e.firm.id).limit(1))
    if other is not None:
        with pytest.raises(HTTPException) as missing:
            call_save(e, e.partner, {"arn_id": other.id, "targets": [{"month": TODAY.isoformat(), "metric": "aum", "amount": 1}]})
        assert missing.value.status_code == 404
        assert e.http.get("/api/business/targets", params={"arn_id": other.id}).status_code == 404
    with pytest.raises(ValidationError):
        business_router.TargetsIn.model_validate({"targets": [{"month": TODAY.isoformat(), "metric": "brokerage", "amount": 1}]})
    with pytest.raises(ValidationError):
        business_router.TargetsIn.model_validate({"targets": [{"month": TODAY.isoformat(), "metric": "aum", "amount": -5}]})


# ---------------------------------------------------------------- opening balances are not sales

def test_opening_lots_and_a_change_of_broker_never_count_as_sales(env):
    e = env
    month = mis.month_start(TODAY)
    e.txn(e.fa_eq, e.equity, month, "purchase", 10000)  # a real sale this month
    e.txn(e.fa_eq, e.equity, TODAY - timedelta(days=3), "sip", 2000, source="cas")  # a CAS row on an agent folio
    e.db.flush()

    def figures() -> dict:
        d = e.http.get("/api/dashboard").json()
        s = e.http.get("/api/business/summary").json()
        st = e.http.get("/api/business/statistics").json()["rows"][-1]
        g = e.http.get("/api/business/aum-growth").json()["points"][-1]
        t = next(r for r in e.http.get("/api/business/targets").json()["rows"] if r["current"])
        r = e.http.get("/api/business/redemptions").json()
        return {"flows_30d": d["flows_30d"], "history": d["history"][-1]["net"], "month": s["month"], "fy": s["fy_to_date"],
                "stats": (st["purchase"], st["net"], st["transactions"]), "growth": g["net"],
                "target": t["actual"]["net_sales"], "gross": r["gross_sales"], "aum": s["aum"]}

    before = figures()
    assert before["month"]["purchase"] == 10000 and before["growth"] == before["month"]["net"] == before["history"]
    # a ₹50 L holding that came over by a TICOB: the registrar importer writes a BrokerChange and an OPEN lot
    when = TODAY - timedelta(days=2)
    e.db.add(BrokerChange(firm_id=e.firm.id, client_id=e.b.id, folio_id=e.fb_eq.id, scheme_id=e.equity.id, rta="CAMS",
                          folio_no=e.fb_eq.folio_no, date=when, direction="in", units=D("1000"), amount=D("5000000"),
                          from_arn="ARN-111", to_arn=e.arn1.code, raw_type="TICOB", rta_ref=f"cob-open-{e.firm.id}"))
    e.txn(e.fb_eq, e.equity, when, "purchase", 5000000, raw_type="OPEN", status="ok", ref=f"OPEN:C:{e.firm.id}")
    # and an opening balance for history older than the first file
    e.txn(e.fa_debt, e.debt, month, "purchase", 300000, raw_type="OPEN", status="ok", ref=f"OPEN:K:{e.firm.id}")
    e.db.flush()
    after = figures()
    assert after["aum"] > before["aum"] + 5000000 * 0.9  # the holdings are in the book
    after.pop("aum"), before.pop("aum")
    assert after == before


# ---------------------------------------------------------------- the Missing SIP list and the data date

def test_missing_sips_are_checked_only_up_to_the_data_date(env):
    e = env
    # no registrar file yet: the latest business row is the data date
    e.txn(e.fb_eq, e.equity, TODAY, "purchase", 1000)
    cas_paid = e.sip(e.a, e.fa_debt, e.debt, months_ago(8), amount=2000, paid_source="cas")  # paid, seen in a CAS only
    unpaid = e.sip(e.c, e.fc_eq, e.equity, months_ago(8), amount=3000, paid=False)
    e.db.flush()
    book = e.http.get("/api/business/sip-book").json()
    assert book["data_date"] == TODAY.isoformat() and book["data_dates"] == {}
    assert [r["sip_id"] for r in book["missing"]] == [unpaid.id]
    assert book["missing"][0]["missed_count"] >= 2

    # a CAMS file whose last row is two months old: nothing after it is called missed
    upload = RtaUpload(firm_id=e.firm.id, rta="CAMS", filename="wbr2.dbf")
    e.db.add(upload)
    e.db.flush()
    stale = months_ago(2)
    e.txn(e.fc_eq, e.equity, stale, "redemption", 10, upload_id=upload.id)
    e.db.flush()
    book = e.http.get("/api/business/sip-book").json()
    assert book["data_date"] == stale.isoformat() and book["data_dates"] == {"CAMS": stale.isoformat()}
    row = next(r for r in book["missing"] if r["sip_id"] == unpaid.id)
    assert row["checked_to"] == stale.isoformat() and all(d <= stale.isoformat() for d in row["missed"])
    assert cas_paid.id not in {r["sip_id"] for r in book["missing"]}


# ---------------------------------------------------------------- a full exit is read from the whole holding

def test_a_partial_redemption_of_a_holding_partly_from_a_cas_is_not_a_full_exit(env):
    e = env
    e.txn(e.fa_eq, e.equity, months_ago(8), "purchase", 50000, source="cas")
    e.txn(e.fa_eq, e.equity, months_ago(6), "purchase", 50000)
    e.txn(e.fa_eq, e.equity, months_ago(1), "redemption", 60000)
    e.db.flush()
    r = e.http.get("/api/business/redemptions").json()
    assert r["count"] == 1 and r["full_exits"] == 0 and r["rows"][0]["full_exit"] is False
    e.txn(e.fa_eq, e.equity, months_ago(0, 1), "redemption", 40000)  # the rest
    e.db.flush()
    r = e.http.get("/api/business/redemptions").json()
    assert r["count"] == 2 and r["full_exits"] == 1
