"""Insurance, deposits, small savings and other holdings (package P38): the interest maths, the
daily snapshot into net worth (/wealth), the premium and maturity alerts, and the API's scoping.

API tests use the seeded demo firm and delete what they add. The alert tests run on a firm of
their own (deleted at the end, which removes every row under it)."""

from __future__ import annotations

import secrets
from datetime import date, timedelta
from decimal import Decimal as D

import pytest
from sqlalchemy import delete, func, select

from app.db import SessionLocal
from app.jobs import registry
from app.jobs.registry import JobContext
from app.model_parts.alerts import Alert
from app.model_parts.other_holdings import OtherHolding
from app.models import Arn, Client, Firm, OtherAsset, User
from app.services import other_holdings as oh
from app.services.alerts import engine

TODAY = oh.today_ist()


# ---------------------------------------------------------------- the maths

def test_fd_at_7_percent_compounded_quarterly():
    start = date(2024, 4, 1)
    # four whole quarters: 1,00,000 x 1.0175^4
    assert oh.money(oh.accrue(D(100000), D(7), start, date(2025, 4, 1), "quarterly")) == D("107185.90")
    # five years: twenty quarters
    assert oh.money(oh.accrue(D(100000), D(7), start, date(2029, 4, 1), "quarterly")) == D("141477.82")
    # part of a quarter earns simple interest on the grown amount: 45 days after the fourth quarter
    grown = D(100000) * D("1.0175") ** 4
    expect = grown * (1 + D("0.07") * 45 / 365)
    assert oh.money(oh.accrue(D(100000), D(7), start, date(2025, 5, 16), "quarterly")) == oh.money(expect)
    # one quarter in: 1,750 of interest
    assert oh.money(oh.accrue(D(100000), D(7), start, date(2024, 7, 1), "quarterly")) == D("101750.00")
    # before the start, and simple interest
    assert oh.accrue(D(100000), D(7), start, date(2024, 3, 1)) == D(100000)
    assert oh.money(oh.accrue(D(100000), D(7), start, start + timedelta(days=365), "simple")) == D("107000.00")
    # yearly compounding, as an NSC: 1.077^5
    assert oh.money(oh.accrue(D(1000), D("7.7"), start, date(2029, 4, 1), "yearly")) == D("1449.03")


def test_month_ends_and_whole_months():
    assert oh.add_months(date(2024, 1, 31), 1) == date(2024, 2, 29)
    assert oh.whole_months(date(2024, 1, 31), date(2024, 2, 29)) == 1
    assert oh.whole_months(date(2024, 1, 15), date(2024, 2, 14)) == 0
    assert oh.whole_months(date(2024, 1, 15), date(2025, 1, 15)) == 12


def _fd(**kw) -> OtherHolding:
    base = {"kind": "fd", "status": "active", "name": "Bank FD", "principal": D(100000), "rate": D(7),
            "compounding": "quarterly", "start_on": date(2024, 4, 1), "maturity_on": date(2026, 4, 1)}
    return OtherHolding(**{**base, **kw})


def test_fd_value_stops_at_maturity_and_payout_is_principal():
    h = _fd()
    at_maturity = oh.work_out(h, date(2026, 4, 1))
    later = oh.work_out(h, date(2027, 1, 1))
    assert at_maturity.value == later.value == at_maturity.maturity_value == D("114888.18")
    assert at_maturity.invested == D(100000) and at_maturity.derived
    assert oh.work_out(_fd(payout="payout"), date(2025, 4, 1)).value == D(100000)
    assert oh.value_of(_fd(status="closed"), date(2025, 4, 1)) is None


def test_recurring_deposit():
    h = OtherHolding(kind="rd", status="active", name="RD", instalment=D(1000), rate=D(7), start_on=date(2024, 1, 10),
                     maturity_on=date(2025, 1, 10))
    w = oh.work_out(h, date(2025, 1, 10))
    assert w.invested == D(12000)
    # each of the twelve instalments grows quarterly from its own date
    expect = sum(oh.accrue(D(1000), D(7), oh.add_months(date(2024, 1, 10), i), date(2025, 1, 10)) for i in range(12))
    assert w.value == oh.money(expect) == w.maturity_value
    assert D(12000) < w.value < D(12500)
    # three instalments paid by mid-March
    assert oh.work_out(h, date(2024, 3, 15)).invested == D(3000)


def test_hand_values_and_shares():
    assert oh.work_out(OtherHolding(kind="ppf", status="active", name="PPF", current_value=D("512345.5"),
                                    value_as_on=date(2025, 3, 31)), TODAY).value == D("512345.50")
    shares = OtherHolding(kind="shares", subtype="etf", status="active", name="Gold ETF", quantity=D(10), price=D("61.25"))
    assert oh.value_of(shares, TODAY) == D("612.50") and oh.category_of(shares) == "ETFs"
    term = OtherHolding(kind="insurance", subtype="life", status="active", name="Term plan", premium=D(12000),
                        premium_frequency="yearly", next_due_on=TODAY, sum_assured=D(10000000))
    assert oh.value_of(term, TODAY) is None  # a term cover is worth nothing in net worth
    assert oh.annual_premium(term) == D(12000)
    assert oh.problems(OtherHolding(kind="fd", name="FD", principal=D(1))) == [
        "Enter the interest rate, the start date and the maturity date"]


def test_next_premium_moves_on_after_the_grace_period():
    h = OtherHolding(kind="insurance", subtype="health", status="active", name="Health", premium=D(2000),
                     premium_frequency="monthly", next_due_on=date(2025, 1, 5))
    assert oh.next_premium(h, date(2025, 1, 1), grace_days=30) == date(2025, 1, 5)
    assert oh.next_premium(h, date(2025, 1, 20), grace_days=30) == date(2025, 1, 5)  # missed, within grace
    assert oh.next_premium(h, date(2025, 2, 10), grace_days=30) == date(2025, 2, 5)
    assert oh.next_premium(h, date(2025, 6, 1), grace_days=0) == date(2025, 6, 5)
    h.premium_until = date(2025, 3, 5)
    assert oh.next_premium(h, date(2025, 6, 1), grace_days=0) is None
    h.premium_until, h.premium_frequency = None, "single"
    assert oh.next_premium(h, date(2025, 1, 1)) is None


def _monthly(**kw) -> OtherHolding:
    base = {"kind": "insurance", "subtype": "health", "status": "active", "name": "Health", "premium": D(2000),
            "premium_frequency": "monthly", "next_due_on": date(2026, 1, 5)}
    return OtherHolding(**{**base, **kw})


def test_monthly_premium_gets_its_advance_warning():
    """30 days' grace asked for, 15 allowed on a monthly premium: by 1 Feb the January premium is
    past its grace and February's is warned about ahead."""
    h = _monthly()
    assert oh.grace_for(h, 30) == 15 and oh.grace_for(_monthly(premium_frequency="yearly"), 45) == 30
    feb1 = date(2026, 2, 1)
    assert oh.next_premium(h, feb1, grace_days=30) == date(2026, 2, 5)
    assert [(e.on, e.overdue) for e in oh.events(h, feb1, feb1 + timedelta(days=15), 30)] == [(date(2026, 2, 5), False)]
    # inside January's grace period both show: the missed one and the next one ahead
    jan18 = date(2026, 1, 18)
    assert [(e.on, e.overdue) for e in oh.events(h, jan18, jan18 + timedelta(days=20), 30)] == [
        (date(2026, 1, 5), True), (date(2026, 2, 5), False)]


def test_mark_paid_moves_the_premium_on():
    h = _monthly(next_due_on=date(2026, 1, 31))
    feb3 = date(2026, 2, 3)
    assert oh.next_premium(h, feb3) == date(2026, 1, 31)  # missed, within grace
    assert oh.record_payment(h, feb3) == date(2026, 1, 31)
    assert h.last_paid_on == date(2026, 1, 31) and h.next_due_on == date(2026, 2, 28)
    assert oh.next_premium(h, feb3) == date(2026, 2, 28)
    assert [e.on for e in oh.events(h, feb3, feb3 + timedelta(days=60))] == [date(2026, 2, 28)]
    # paying ahead counts the ones before as paid, and keeps the day of the month
    assert oh.record_payment(h, feb3, date(2026, 3, 31)) == date(2026, 3, 31)
    assert h.next_due_on == date(2026, 4, 30)
    assert oh.record_payment(h, feb3) == date(2026, 4, 30) and h.next_due_on == date(2026, 5, 31)
    h.next_due_on, h.last_paid_on = date(2026, 4, 30), date(2026, 3, 31)
    with pytest.raises(ValueError):
        oh.record_payment(h, feb3, date(2026, 4, 29))  # not a premium date
    with pytest.raises(ValueError):
        oh.record_payment(h, feb3, date(2026, 3, 31))  # already paid
    h.premium_until = date(2026, 4, 30)
    oh.record_payment(h, feb3)
    assert oh.next_premium(h, feb3) is None
    with pytest.raises(ValueError):
        oh.record_payment(h, feb3)
    # a date entered before the last one paid is not shown as due again
    h2 = _monthly(last_paid_on=date(2026, 1, 5))
    assert oh.next_premium(h2, date(2026, 1, 10)) == date(2026, 2, 5)


# ---------------------------------------------------------------- the API, on the demo firm

@pytest.fixture
def me(investor) -> int:
    return investor.get("/api/auth/me").json()["client_id"]


@pytest.fixture
def cleanup():
    made: list[int] = []
    yield made
    with SessionLocal() as db:
        for h in db.scalars(select(OtherHolding).where(OtherHolding.id.in_(made or [-1]))):
            if h.other_asset_id:
                db.execute(delete(OtherAsset).where(OtherAsset.id == h.other_asset_id))
            db.delete(h)
        db.commit()


def _assets(client, name: str) -> list[dict]:
    w = client.get("/api/wealth").json()
    return [a for a in w["assets"] if a["name"] == name]


def test_fd_value_appears_in_wealth_after_the_job_runs(investor, me, cleanup):
    """A holding written straight to the table (no API save) reaches /wealth only once the daily
    job runs; the job updates the same other_assets row as interest accrues."""
    name = f"Pytest FD {secrets.token_hex(3)}"
    with SessionLocal() as db:
        client = db.get(Client, me)
        h = OtherHolding(firm_id=client.firm_id, client_id=me, kind="fd", status="active", name=name, provider="Demo Bank",
                         principal=D(100000), rate=D(7), compounding="quarterly", start_on=oh.add_months(TODAY, -12),
                         maturity_on=oh.add_months(TODAY, 24))
        db.add(h)
        db.commit()
        cleanup.append(h.id)
        firm_id = h.firm_id
    before = investor.get("/api/wealth").json()
    assert _assets(investor, name) == []

    def job(day: date | None = None) -> dict:
        with SessionLocal() as db:
            ctx = JobContext(job_id=0, kind="other_holdings.snapshot", firm_id=firm_id,
                             payload={"date": day.isoformat()} if day else {}, attempt=1, db=db)
            out = registry.get("other_holdings.snapshot").fn(ctx)
            db.commit()
            return out

    assert job()["written"] >= 1
    rows = _assets(investor, name)
    assert len(rows) == 1 and rows[0]["value"] == 107185.90
    assert rows[0]["category"] == "Fixed deposit" and rows[0]["platform"] == "Demo Bank"
    after = investor.get("/api/wealth").json()
    assert abs(after["net_worth"] - before["net_worth"] - 107185.90) < 0.02
    assert any(c["name"] == "Fixed deposit" for c in after["by_asset_class"])

    # three months on, one more quarter of interest in the same row
    job(oh.add_months(TODAY, 3))
    later = _assets(investor, name)
    assert later[0]["id"] == rows[0]["id"] and later[0]["value"] == 109061.66
    job()
    assert _assets(investor, name)[0]["value"] == 107185.90

    # the list shows the same figure, worked out
    listed = next(r for r in investor.get("/api/other-holdings").json()["items"] if r["id"] == cleanup[0])
    assert listed["value"] == 107185.90 and listed["invested"] == 100000 and listed["gain"] == 7185.90
    assert listed["in_net_worth"] and listed["derived"]


def test_save_writes_net_worth_and_delete_removes_it(investor, me, cleanup):
    name = f"Pytest PPF {secrets.token_hex(3)}"
    r = investor.post("/api/other-holdings", json={"kind": "ppf", "name": name, "provider": "Post office",
                                                   "current_value": 250000, "value_as_on": "2025-03-31"})
    assert r.status_code == 201, r.text
    h = r.json()
    cleanup.append(h["id"])
    assert h["client_id"] == me and h["value"] == 250000 and h["in_net_worth"]
    assert _assets(investor, name)[0]["value"] == 250000

    r = investor.patch(f"/api/other-holdings/{h['id']}", json={"current_value": 260000})
    assert r.status_code == 200 and r.json()["value"] == 260000
    assert _assets(investor, name)[0]["value"] == 260000

    # closed: leaves net worth
    assert investor.patch(f"/api/other-holdings/{h['id']}", json={"status": "closed"}).json()["in_net_worth"] is False
    assert _assets(investor, name) == []
    investor.patch(f"/api/other-holdings/{h['id']}", json={"status": "active"})
    asset_id = _assets(investor, name)[0]["id"]

    assert investor.delete(f"/api/other-holdings/{h['id']}").status_code == 204
    with SessionLocal() as db:
        assert db.get(OtherAsset, asset_id) is None
    assert investor.get(f"/api/other-holdings/{h['id']}").status_code == 404


def test_checks_and_preview(investor, partner):
    r = investor.post("/api/other-holdings", json={"kind": "fd", "name": "No rate", "principal": 50000})
    assert r.status_code == 422 and "interest rate" in r.json()["detail"]
    r = investor.post("/api/other-holdings", json={"kind": "insurance", "name": "Policy", "premium": 5000,
                                                   "premium_frequency": "yearly"})
    assert r.status_code == 422
    r = partner.post("/api/other-holdings", json={"kind": "ppf", "name": "PPF", "current_value": 1})
    assert r.status_code == 400  # the office must say whose it is
    p = investor.post("/api/other-holdings/preview", json={
        "kind": "fd", "principal": 100000, "rate": 7, "compounding": "quarterly",
        "start_on": oh.add_months(TODAY, -12).isoformat(), "maturity_on": oh.add_months(TODAY, 48).isoformat()}).json()
    assert p["problems"] == [] and p["value"] == 107185.90 and p["maturity_value"] == 141477.82
    assert investor.get("/api/other-holdings/kinds").json()["kinds"][0]["value"] == "insurance"


def test_scoping(partner, investor, me, cleanup):
    with SessionLocal() as db:
        mine = db.get(Client, me)
        other = db.scalar(select(Client.id).where(
            Client.firm_id == mine.firm_id, Client.id != me,
            (Client.family_id != mine.family_id) | Client.family_id.is_(None)).limit(1))
    r = partner.post("/api/other-holdings", json={"client_id": other, "kind": "gold", "subtype": "sgb", "name": "SGB 2021",
                                                 "current_value": 60000})
    assert r.status_code == 201, r.text
    cleanup.append(r.json()["id"])
    # an investor cannot read, change or add to someone outside their family
    assert investor.get(f"/api/other-holdings/{r.json()['id']}").status_code == 404
    assert investor.patch(f"/api/other-holdings/{r.json()['id']}", json={"current_value": 1}).status_code == 404
    assert investor.post("/api/other-holdings", json={"client_id": other, "kind": "gold", "name": "x",
                                                      "current_value": 1}).status_code == 404
    assert all(i["client_id"] != other for i in investor.get("/api/other-holdings").json()["items"])
    # the office book has it, by client and firm-wide
    book = partner.get("/api/other-holdings").json()
    assert any(i["id"] == r.json()["id"] for i in book["items"])
    assert {i["client_id"] for i in partner.get(f"/api/other-holdings?client_id={other}").json()["items"]} == {other}
    assert investor.post("/api/other-holdings/snapshot").status_code == 403


def test_mark_paid_api(investor, cleanup):
    r = investor.post("/api/other-holdings", json={
        "kind": "insurance", "subtype": "health", "name": f"Pytest floater {secrets.token_hex(3)}", "premium": 3000,
        "premium_frequency": "monthly", "next_due_on": (TODAY - timedelta(days=3)).isoformat()})
    assert r.status_code == 201, r.text
    h = r.json()
    cleanup.append(h["id"])
    assert h["premium_overdue"] and h["next_premium_on"] == (TODAY - timedelta(days=3)).isoformat()
    assert h["upcoming_premium_on"] == oh.add_months(TODAY - timedelta(days=3), 1).isoformat()
    assert [e["payable"] for e in h["events"] if e["what"] == "premium"] == [True, True]
    r = investor.post(f"/api/other-holdings/{h['id']}/paid")
    assert r.status_code == 200, r.text
    after = r.json()
    assert not after["premium_overdue"] and after["last_paid_on"] == (TODAY - timedelta(days=3)).isoformat()
    assert after["next_premium_on"] == after["next_due_on"] == oh.add_months(TODAY - timedelta(days=3), 1).isoformat()
    r = investor.post(f"/api/other-holdings/{h['id']}/paid", json={"due_on": "2020-01-01"})
    assert r.status_code == 409


# ---------------------------------------------------------------- alerts, on a firm of our own

@pytest.fixture
def firm():
    tag = secrets.token_hex(4)
    with SessionLocal() as db:
        f = Firm(name=f"Holdings Test {tag}", slug=f"holdings-test-{tag}", contact_email="office@example.test")
        db.add(f)
        db.flush()
        arn = Arn(firm_id=f.id, code=f"ARN-8{tag[:5].translate(str.maketrans('abcdef', '123456'))}",
                  holder_name="Holdings Test", valid_till=TODAY + timedelta(days=900), is_primary=True)
        db.add(arn)
        db.flush()
        db.add(User(firm_id=f.id, email=f"holdings-{tag}@example.test", name="Priya Partner", password_hash="x", role="partner"))
        c = Client(firm_id=f.id, arn_id=arn.id, name="Asha Rao", email=f"asha-{tag}@example.test", kyc_status="verified")
        db.add(c)
        db.commit()
        ids = (f.id, c.id, arn.id)
    yield ids
    with SessionLocal() as db:
        db.execute(delete(Firm).where(Firm.id == ids[0]))
        db.commit()


def _add(firm_id: int, client_id: int, **kw) -> int:
    with SessionLocal() as db:
        h = OtherHolding(firm_id=firm_id, client_id=client_id, status="active", **kw)
        db.add(h)
        db.commit()
        return h.id


def _run(firm_id: int, day: date = TODAY) -> list[Alert]:
    with SessionLocal() as db:
        engine.run_firm(db, firm_id, today=day)
        db.commit()
        return list(db.scalars(select(Alert).where(Alert.firm_id == firm_id, Alert.kind.in_(("premium_due", "holding_maturity")))
                               .order_by(Alert.id)))


def test_premium_due_in_7_days_raises_an_alert(firm):
    firm_id, client_id, arn_id = firm
    hid = _add(firm_id, client_id, kind="insurance", subtype="life", name="Jeevan plan", provider="Demo Life",
               reference="POL-00012345", premium=D(25000), premium_frequency="yearly", next_due_on=TODAY + timedelta(days=7),
               sum_assured=D(1500000))
    found = [a for a in _run(firm_id) if a.kind == "premium_due"]
    assert len(found) == 1
    a = found[0]
    assert a.state == "open" and a.severity == "warning" and a.client_id == client_id and a.arn_id == arn_id
    assert a.due_on == TODAY + timedelta(days=7) and a.title.startswith("Premium due on")
    assert "₹25,000 yearly premium" in a.detail and "ending 2345" in a.detail and "POL-0001" not in a.detail
    assert a.payload["holding_id"] == hid
    assert engine.firm_rules()["premium_due"].investor  # the investor sees it on /my/alerts

    # paid and moved to next year: the alert closes by itself
    with SessionLocal() as db:
        db.get(OtherHolding, hid).next_due_on = TODAY + timedelta(days=372)
        db.commit()
    again = [a for a in _run(firm_id) if a.kind == "premium_due"]
    assert len(again) == 1 and again[0].state == "done" and again[0].resolution == "auto"


def test_premium_far_off_or_missed(firm):
    firm_id, client_id, _ = firm
    _add(firm_id, client_id, kind="insurance", subtype="motor", name="Car cover", premium=D(9000), premium_frequency="yearly",
         next_due_on=TODAY + timedelta(days=40))
    _add(firm_id, client_id, kind="insurance", subtype="health", name="Family floater", premium=D(3000),
         premium_frequency="monthly", next_due_on=TODAY - timedelta(days=3))
    found = [a for a in _run(firm_id) if a.kind == "premium_due"]
    assert [a.title.split(":")[0] for a in found] == [f"Premium overdue since {TODAY - timedelta(days=3):%d %b %Y}"]
    assert found[0].severity == "warning"  # not recorded as paid, but it may well be
    assert "mark it paid" in found[0].detail


def test_marking_a_missed_premium_paid_closes_its_alert(firm):
    firm_id, client_id, _ = firm
    hid = _add(firm_id, client_id, kind="insurance", subtype="health", name="Floater", premium=D(3000),
               premium_frequency="monthly", next_due_on=TODAY - timedelta(days=3))
    assert [a.state for a in _run(firm_id) if a.kind == "premium_due"] == ["open"]
    with SessionLocal() as db:
        h = db.get(OtherHolding, hid)
        assert oh.record_payment(h, TODAY) == TODAY - timedelta(days=3)
        db.commit()
    found = [a for a in _run(firm_id) if a.kind == "premium_due"]
    assert [(a.due_on, a.state) for a in found] == [(TODAY - timedelta(days=3), "done")]


def test_snapshot_skips_a_failing_row_and_holds_the_lock(firm, monkeypatch):
    firm_id, client_id, _ = firm
    good = _add(firm_id, client_id, kind="ppf", name="PPF", current_value=D(1000))
    bad = _add(firm_id, client_id, kind="ppf", name="Bad PPF", current_value=D(2000))
    real = oh.sync_one

    def flaky(db, h, today):
        if h.id == bad:
            db.execute(select(1 / 0))  # a database error inside the row's savepoint
        return real(db, h, today)

    monkeypatch.setattr(oh, "sync_one", flaky)
    with SessionLocal() as db:
        out = oh.sync_firm(db, firm_id)
        # while this transaction holds the firm's lock, nobody else can take it
        with SessionLocal() as other:
            assert other.scalar(select(func.pg_try_advisory_xact_lock(7_430_000_000 + firm_id))) is False
        db.commit()
        assert out["written"] == 1 and out["failed"] == 1
        assert db.get(OtherHolding, good).other_asset_id is not None
        assert db.get(OtherHolding, bad).other_asset_id is None


def test_maturity_and_money_back_alerts(firm):
    firm_id, client_id, _ = firm
    fd = _add(firm_id, client_id, kind="fd", name="Demo Bank FD", provider="Demo Bank", principal=D(100000), rate=D(7),
              compounding="quarterly", start_on=oh.add_months(TODAY, -12), maturity_on=TODAY + timedelta(days=20))
    _add(firm_id, client_id, kind="insurance", subtype="life", name="Money back plan", premium=D(10000),
         premium_frequency="yearly", next_due_on=TODAY + timedelta(days=200),
         money_back=[{"on": (TODAY + timedelta(days=10)).isoformat(), "amount": 50000}])
    _add(firm_id, client_id, kind="fd", name="Far FD", principal=D(1000), rate=D(7), start_on=TODAY,
         maturity_on=TODAY + timedelta(days=400))
    found = [a for a in _run(firm_id) if a.kind == "holding_maturity"]
    assert sorted(a.title.split(":")[0] for a in found) == sorted([
        f"Matures on {TODAY + timedelta(days=20):%d %b %Y}", f"Money-back payout on {TODAY + timedelta(days=10):%d %b %Y}"])
    m = next(a for a in found if a.payload["what"] == "maturity")
    assert m.payload["holding_id"] == fd and m.severity == "info" and "fixed deposit with Demo Bank matures" in m.detail
    assert m.payload["amount"] > 100000
    # the job writes nothing for another firm, and the firm's own holdings reach other_assets
    with SessionLocal() as db:
        out = oh.sync_firm(db, firm_id)
        db.commit()
        assert out["written"] == 2 and out["none"] == 1  # the money-back plan has no value to count
        assert db.scalar(select(OtherAsset.value).join(OtherHolding, OtherHolding.other_asset_id == OtherAsset.id)
                         .where(OtherHolding.id == fd)) > D(100000)
