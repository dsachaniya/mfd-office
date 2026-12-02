"""Sub-broker payouts, RM incentives and commission invoices to AMCs (package P45).

Every test runs inside one database transaction that is rolled back at the end, so nothing made here
is committed. The fixture month is July 2019 (no real data there): two made-up fund houses, two
sub-brokers, an RM and brokerage lines whose payouts are worked out by hand below."""

from __future__ import annotations

import secrets
from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import engine, get_db
from app.main import app
from app.model_parts.brokerage_files import BrokerageBatch, BrokerageLine
from app.model_parts.hierarchy import ClientAssignment, SubBroker
from app.model_parts.payouts import PayoutCategory, PayoutRmStart, PayoutRun
from app.models import Amc, Arn, Client, User
from app.services import payouts as svc
from app.services.billing import gstin as gstin_rules

MONTH = date(2019, 7, 1)


@pytest.fixture(autouse=True)
def sandbox(monkeypatch):
    monkeypatch.setattr(svc.settings, "gst_percent", Decimal("18"))
    monkeypatch.setattr(svc.settings, "tds_percent", Decimal("2"))
    connection = engine.connect()
    outer = connection.begin()
    session = Session(bind=connection, join_transaction_mode="create_savepoint", expire_on_commit=False)

    def override():
        yield session

    app.dependency_overrides[get_db] = override
    yield session
    app.dependency_overrides.pop(get_db, None)
    session.close()
    outer.rollback()
    connection.close()


def firm_of(db: Session) -> int:
    from app.config import settings

    return db.scalar(select(User.firm_id).where(User.email == settings.seed_partner_email))


def make_gstin(state: str, pan: str) -> str:
    first = f"{state}{pan}1Z"
    return first + gstin_rules.check_char(first)


@pytest.fixture
def world(sandbox):
    db = sandbox
    firm_id = firm_of(db)
    tag = secrets.token_hex(3)
    arn = db.scalar(select(Arn).where(Arn.firm_id == firm_id).order_by(Arn.id).limit(1))
    amc1, amc2 = Amc(name=f"Payout Test One MF {tag}"), Amc(name=f"Payout Test Two MF {tag}")
    db.add_all([amc1, amc2])
    db.flush()
    sb1 = SubBroker(firm_id=firm_id, code=f"SBA{tag}".upper(), name=f"Asha Sub-broker {tag}")
    sb2 = SubBroker(firm_id=firm_id, code=f"SBB{tag}".upper(), name=f"Bharat Sub-broker {tag}")
    rm = User(firm_id=firm_id, email=f"rm-{tag}@payouts.test", name=f"Ravi RM {tag}", password_hash="!", role="rm")
    c1 = Client(firm_id=firm_id, name=f"Payout Investor One {tag}", arn_id=arn.id if arn else None)
    c2 = Client(firm_id=firm_id, name=f"Payout Investor Two {tag}", arn_id=arn.id if arn else None)
    db.add_all([sb1, sb2, rm, c1, c2])
    db.flush()
    db.add_all([
        ClientAssignment(client_id=c1.id, firm_id=firm_id, sub_broker_id=sb2.id),
        ClientAssignment(client_id=c2.id, firm_id=firm_id, rm_user_id=rm.id,
                         assigned_at=datetime(2019, 7, 15, 6, 0, tzinfo=UTC)),
    ])
    trail = PayoutCategory(firm_id=firm_id, name=f"Trail {tag}", line_types=["trail"])
    upfront = PayoutCategory(firm_id=firm_id, name=f"Upfront {tag}", line_types=["upfront", "clawback"])
    db.add_all([trail, upfront])
    batch = BrokerageBatch(firm_id=firm_id, filename=f"payouts-{tag}.dbf", status="processed", rta="CAMS")
    db.add(batch)
    db.flush()
    n = 0

    def line(amc, gross, type_="trail", sub=None, client=None, status="paid", day=None):
        nonlocal n
        n += 1
        ln = BrokerageLine(firm_id=firm_id, batch_id=batch.id, rta="CAMS", amc_id=amc.id, sub_broker=sub,
                           client_id=client.id if client else None, scheme_name=f"{amc.name} Scheme", type=type_,
                           gross=Decimal(str(gross)), net=Decimal(str(gross)), month=MONTH, txn_date=day,
                           status=status, dedupe_key=f"po-{tag}-{n}")
        db.add(ln)
        return ln

    line(amc1, 1180, sub=sb1.code)                         # general trail 40 %, GST stripped: 1000 → 400
    line(amc1, 500, "upfront", sub=sb1.code)               # SB1 upfront 50 %: 250
    line(amc2, 2360, sub=sb1.code.lower())                 # SB1 trail on AMC2 30 %, stripped: 2000 → 600
    line(amc1, -100, "clawback", sub=sb1.code)             # SB1 upfront rule: -50
    line(amc1, 590, client=c1)                             # no code: SB2 by assignment, trail 40 % stripped: 200
    line(amc2, 1000, client=c2, day=date(2019, 7, 10))     # RM, before assignment 10 %: 100
    line(amc2, 1000, client=c2, day=date(2019, 7, 20))     # RM, after assignment 25 %: 250
    line(amc1, 75, sub=sb1.code, status="unpaid")          # left out of payouts
    line(amc1, 30, sub=sb1.code, status="forfeited")       # left out of payouts and invoices
    db.flush()
    return {"firm_id": firm_id, "tag": tag, "amc1": amc1, "amc2": amc2, "sb1": sb1, "sb2": sb2, "rm": rm,
            "c1": c1, "c2": c2, "trail": trail, "upfront": upfront, "line": line}


def add_rules(partner, w) -> dict:
    def rule(**body):
        r = partner.post("/api/payouts/rules", json=body)
        assert r.status_code == 200, r.text
        return r.json()

    out = {
        "old": rule(category_id=w["trail"].id, percent=20, strip_gst=True, effective_from="2018-01-01", effective_to="2019-06-30"),
        "trail": rule(category_id=w["trail"].id, percent=40, strip_gst=True, effective_from="2019-07-01"),
        "future": rule(category_id=w["trail"].id, percent=90, effective_from="2019-08-01"),
        "sb1_upfront": rule(sub_broker_id=w["sb1"].id, category_id=w["upfront"].id, percent=50, effective_from="2019-01-01"),
        "sb1_amc2": rule(sub_broker_id=w["sb1"].id, category_id=w["trail"].id, amc_id=w["amc2"].id, percent=30,
                         strip_gst=True, effective_from="2019-04-01"),
    }
    r = partner.post("/api/payouts/rm-rules", json={"rm_user_id": w["rm"].id, "rate_before": 10, "rate_after": 25,
                                                   "effective_from": "2019-01-01"})
    assert r.status_code == 200, r.text
    out["rm"] = r.json()
    return out


def process(partner, **extra):
    return partner.post("/api/payouts/runs", json={"month": MONTH.isoformat(), **extra})


# ---------------------------------------------------------------- acceptance

def test_fixture_month_computes_each_payout_by_rule_with_the_gst_strip(partner, world):
    rules = add_rules(partner, world)
    r = process(partner)
    assert r.status_code == 200, r.text
    run = r.json()
    assert run["status"] == "draft"
    payees = {(p["kind"], p["name"]): p for p in run["payees"]}
    sb1 = payees[("subbroker", world["sb1"].name)]
    sb2 = payees[("subbroker", world["sb2"].name)]
    rm = payees[("rm", world["rm"].name)]
    assert sb1["payout"] == 1200.0 and sb1["lines"] == 4 and sb1["brokerage"] == 3940.0
    assert sb1["tds"] == 24.0 and sb1["net"] == 1176.0
    assert sb2["payout"] == 200.0 and sb2["tds"] == 4.0 and sb2["net"] == 196.0
    assert rm["payout"] == 350.0 and rm["tds"] == 0.0 and rm["net"] == 350.0
    assert run["brokerage"] == 6530.0 and run["lines"] == 7
    assert run["subbroker_payout"] == 1400.0 and run["rm_incentive"] == 350.0
    assert run["tds"] == 28.0 and run["net_payable"] == 1722.0
    skipped = {s["reason"]: s for s in run["skipped"]}
    assert skipped["unpaid"] == {"reason": "unpaid", "label": svc.SKIP_LABELS["unpaid"], "lines": 1, "amount": 75.0}
    assert skipped["forfeited"]["amount"] == 30.0

    # line by line: which rule, the GST strip and the RM's before / after rate
    lines = partner.get(f"/api/payouts/runs/{run['id']}/lines", params={"payee_id": sb1["id"]}).json()["rows"]
    by_amount = {ln["amount"]: ln for ln in lines}
    assert by_amount[1180.0]["gst_stripped"] and by_amount[1180.0]["base"] == 1000.0
    assert by_amount[1180.0]["rule_id"] == rules["trail"]["id"] and by_amount[1180.0]["payout"] == 400.0
    assert by_amount[2360.0]["rule_id"] == rules["sb1_amc2"]["id"] and by_amount[2360.0]["payout"] == 600.0
    assert by_amount[500.0]["gst_stripped"] is False and by_amount[500.0]["payout"] == 250.0
    assert by_amount[-100.0]["payout"] == -50.0
    rm_lines = partner.get(f"/api/payouts/runs/{run['id']}/lines", params={"payee_id": rm["id"]}).json()["rows"]
    assert sorted((ln["phase"], ln["percent"], ln["payout"]) for ln in rm_lines) == [("after", 25.0, 250.0), ("before", 10.0, 100.0)]


def test_gst_strip_is_times_100_over_118():
    assert svc.strip_gst(Decimal("1180"), Decimal("18")) == Decimal("1000.00")
    assert svc.strip_gst(Decimal("100"), Decimal("18")) == Decimal("84.75")
    assert svc.share(Decimal("84.75"), Decimal("40")) == Decimal("33.90")


def test_a_posted_month_cannot_be_reprocessed_without_a_reversal(partner, world, sandbox):
    rules = add_rules(partner, world)
    run = process(partner).json()
    # a draft is simply replaced
    again = process(partner)
    assert again.status_code == 200, again.text
    assert again.json()["id"] != run["id"]
    run = again.json()
    assert partner.post(f"/api/payouts/runs/{run['id']}/post").status_code == 409  # not verified yet
    assert partner.post(f"/api/payouts/runs/{run['id']}/verify").json()["status"] == "verified"
    posted = partner.post(f"/api/payouts/runs/{run['id']}/post")
    assert posted.status_code == 200 and posted.json()["status"] == "posted"

    refused = process(partner)
    assert refused.status_code == 409
    assert "Reverse" in refused.json()["detail"]
    assert partner.delete(f"/api/payouts/runs/{run['id']}").status_code == 409
    # a rule a posted payout used cannot be deleted or rewritten, only ended
    assert partner.delete(f"/api/payouts/rules/{rules['trail']['id']}").status_code == 409
    changed = {**{k: rules["trail"][k] for k in ("category_id", "strip_gst", "effective_from")}, "percent": 45}
    assert partner.patch(f"/api/payouts/rules/{rules['trail']['id']}", json=changed).status_code == 409
    # ... and not before the end of the posted month that used it
    too_early = partner.patch(f"/api/payouts/rules/{rules['trail']['id']}", json={**changed, "percent": 40,
                                                                                 "effective_to": "2019-07-15"})
    assert too_early.status_code == 409 and "July 2019" in too_early.json()["detail"]
    rm_early = {k: rules["rm"][k] for k in ("rm_user_id", "rate_before", "rate_after", "effective_from")}
    assert partner.patch(f"/api/payouts/rm-rules/{rules['rm']['id']}",
                         json={**rm_early, "effective_to": "2019-06-30"}).status_code == 409
    assert partner.patch(f"/api/payouts/rm-rules/{rules['rm']['id']}",
                         json={**rm_early, "effective_to": "2019-07-31"}).status_code == 200
    ended = {**changed, "percent": 40, "effective_to": "2019-12-31"}
    assert partner.patch(f"/api/payouts/rules/{rules['trail']['id']}", json=ended).status_code == 200

    # payment details on the posted run, and the report
    payee = posted.json()["payees"][0]
    paid = partner.patch(f"/api/payouts/runs/{run['id']}/payees/{payee['id']}",
                         json={"paid_on": "2019-08-07", "payment_mode": "NEFT", "payment_ref": "UTR123"})
    assert paid.status_code == 200 and paid.json()["payment_ref"] == "UTR123"
    report = partner.get(f"/api/payouts/runs/{run['id']}/payments.csv")
    assert report.status_code == 200 and "UTR123" in report.text and "Net payable" in report.text

    assert partner.post(f"/api/payouts/runs/{run['id']}/reverse", json={"reason": "x"}).status_code == 422
    reversed_ = partner.post(f"/api/payouts/runs/{run['id']}/reverse", json={"reason": "Wrong upfront rate"})
    assert reversed_.status_code == 200 and reversed_.json()["status"] == "reversed"
    fresh = process(partner)
    assert fresh.status_code == 200, fresh.text
    assert fresh.json()["status"] == "draft"
    # what was paid on the reversed run is carried over, so nobody is paid twice
    again = {p["name"]: p for p in fresh.json()["payees"]}[payee["name"]]
    assert again["already_paid"] == payee["net"] and again["net_payable"] == 0.0 and again["paid_on"] is None
    assert fresh.json()["already_paid"] == payee["net"]
    assert fresh.json()["net_payable"] == round(posted.json()["net_payable"] - payee["net"], 2)
    assert "Paid on a reversed run" in partner.get(f"/api/payouts/runs/{fresh.json()['id']}/payments.csv").text
    runs = sandbox.scalars(select(PayoutRun).where(PayoutRun.firm_id == world["firm_id"], PayoutRun.month == MONTH)).all()
    assert sorted(r.status for r in runs) == ["draft", "reversed"]


def _set_up_invoicing(partner, world, include_gst=False) -> str:
    prefix = "T" + secrets.token_hex(2).upper()
    r = partner.put("/api/payouts/invoices/profile", json={
        "legal_name": "Demo Distributors", "address": "1 Fort Street\nMumbai 400001",
        "gstin": make_gstin("27", "ABCDE1234F"), "prefix": prefix, "amounts_include_gst": include_gst})
    assert r.status_code == 200, r.text
    for amc, state in ((world["amc1"], "27"), (world["amc2"], "29")):
        r = partner.put(f"/api/payouts/invoices/amcs/{amc.id}", json={"gstin": make_gstin(state, "AAACP1234Q"),
                                                                     "address": "AMC office"})
        assert r.status_code == 200, r.text
    return prefix


def test_amc_invoice_totals_equal_the_brokerage_lines(partner, world, sandbox):
    prefix = _set_up_invoicing(partner, world)
    month = partner.get("/api/payouts/invoices", params={"month": "2019-07-15"}).json()
    rows = {r["amc_id"]: r for r in month["rows"]}
    a1, a2 = world["amc1"].id, world["amc2"].id
    assert rows[a1]["lines_total"] == 2245.0 and rows[a1]["lines"] == 5  # all but the forfeited line
    assert rows[a2]["lines_total"] == 4360.0

    r = partner.post("/api/payouts/invoices", json={"month": "2019-07-01", "amc_ids": [a1, a2]})
    assert r.status_code == 200, r.text
    issued = {i["amc_id"]: i for i in r.json()["issued"]}
    one, two = issued[a1], issued[a2]
    # the invoice ties to the lines: taxable value = the lines' gross, the items add up to it
    lines = sandbox.scalars(select(BrokerageLine).where(BrokerageLine.amc_id == a1, BrokerageLine.status != "forfeited")).all()
    assert Decimal(str(one["taxable"])) == sum(ln.gross for ln in lines) == Decimal("2245.00")
    assert sum(Decimal(str(i["amount"])) for i in one["items"]) == Decimal("2245.00")
    assert one["lines_total"] == one["taxable"]
    # same state: CGST + SGST; another state: IGST
    assert (one["cgst"], one["sgst"], one["igst"], one["total"]) == (202.05, 202.05, 0.0, 2649.1)
    assert (two["taxable"], two["igst"], two["cgst"], two["total"]) == (4360.0, 784.8, 0.0, 5144.8)
    # the firm's own series, consecutive
    nums = sorted(int(i["number"].split("/")[-1]) for i in issued.values())
    assert nums[1] == nums[0] + 1 and all(i["number"].startswith(prefix + "/") for i in issued.values())

    again = partner.post("/api/payouts/invoices", json={"month": "2019-07-01", "amc_ids": [a1]})
    assert again.status_code == 409
    pdf = partner.get(f"/api/payouts/invoices/{one['id']}.pdf")
    assert pdf.status_code == 200 and pdf.content.startswith(b"%PDF")
    reg = partner.get("/api/payouts/invoices/register.csv", params={"month": "2019-07-01"})
    assert reg.status_code == 200 and one["number"] in reg.text

    cancelled = partner.post(f"/api/payouts/invoices/{one['id']}/cancel", json={"reason": "Wrong address"})
    assert cancelled.json()["status"] == "cancelled"
    reissued = partner.post("/api/payouts/invoices", json={"month": "2019-07-01", "amc_ids": [a1]})
    assert reissued.status_code == 200
    assert int(reissued.json()["issued"][0]["number"].split("/")[-1]) == nums[1] + 1


def test_invoice_when_the_lines_already_include_gst(partner, world):
    _set_up_invoicing(partner, world, include_gst=True)
    r = partner.post("/api/payouts/invoices", json={"month": "2019-07-01", "amc_ids": [world["amc2"].id]})
    inv = r.json()["issued"][0]
    assert inv["total"] == 4360.0 == inv["lines_total"]
    assert inv["taxable"] == 3694.92 and inv["igst"] == 665.08


# ---------------------------------------------------------------- the rest

def test_invoices_need_gst_details_first(partner, world):
    r = partner.post("/api/payouts/invoices", json={"month": "2019-07-01", "amc_ids": [world["amc1"].id]})
    assert r.status_code == 409
    bad = partner.put("/api/payouts/invoices/profile", json={"legal_name": "X", "address": "Y", "gstin": "27ABCDE1234F1ZZ"})
    assert bad.status_code in (400, 422)


def test_category_types_do_not_overlap(partner, world):
    r = partner.post("/api/payouts/categories", json={"name": f"Trail again {world['tag']}", "line_types": ["trail"]})
    assert r.status_code == 409


def test_investors_and_partial_view_logins_cannot_use_payouts(investor, partner, world, sandbox):
    assert investor.get("/api/payouts/runs").status_code == 403
    run = process(partner).json()
    # another firm's run id finds nothing
    assert partner.get(f"/api/payouts/runs/{run['id'] + 10_000_000}").status_code == 404


def test_registrar_code_matches_like_the_team_hierarchy_and_unknown_codes_pay_no_one(partner, world, sandbox):
    add_rules(partner, world)
    arn = str(int(world["tag"], 16) % 90000 + 10000)
    world["sb2"].arn_code = f"ARN-{arn}"
    line = world["line"]
    line(world["amc1"], 1180, sub=f"ARN-0{arn}")                   # SB2 by its own ARN: trail 40 %, stripped: 400
    line(world["amc1"], 590, sub=f" {world['sb2'].code.lower()} ")  # SB2 by code, spaces and case aside: 200
    line(world["amc1"], 1180, sub="ZZ999", client=world["c1"])      # c1 is SB2's, but the registrar names someone else
    sandbox.flush()
    run = process(partner).json()
    sb2 = {p["name"]: p for p in run["payees"]}[world["sb2"].name]
    assert sb2["payout"] == 800.0 and sb2["lines"] == 3  # 200 (c1 by assignment) + 400 + 200; not the ZZ999 line
    skipped = {s["reason"]: s for s in run["skipped"]}
    assert skipped["unknown_code"]["lines"] == 1 and skipped["unknown_code"]["amount"] == 1180.0
    assert skipped["unknown_code"]["codes"] == ["ZZ999"]


def test_rm_phase_stays_put_when_the_assignment_row_is_edited(partner, world, sandbox):
    add_rules(partner, world)
    c2 = world["c2"]
    start = sandbox.get(PayoutRmStart, c2.id)
    assert start is not None and start.since == date(2019, 7, 15) and start.rm_user_id == world["rm"].id

    def rm_phases():
        run = process(partner).json()
        rm = {p["name"]: p for p in run["payees"]}[world["rm"].name]
        rows = partner.get(f"/api/payouts/runs/{run['id']}/lines", params={"payee_id": rm["id"]}).json()["rows"]
        return sorted((ln["phase"], ln["payout"]) for ln in rows)

    assert rm_phases() == [("after", 250.0), ("before", 100.0)]
    # a new sub-broker on the client moves client_assignments.assigned_at, but the RM is the same
    r = partner.post("/api/hierarchy/assignments", json={"client_ids": [c2.id], "sub_broker_id": world["sb1"].id})
    assert r.status_code == 200, r.text
    a = sandbox.get(ClientAssignment, c2.id)
    sandbox.refresh(a)
    assert a.sub_broker_id == world["sb1"].id and a.assigned_at.date() > date(2019, 7, 15)
    assert rm_phases() == [("after", 250.0), ("before", 100.0)]

    # a different RM starts their own day (today), so all of July 2019 is before
    other = User(firm_id=world["firm_id"], email=f"rm2-{world['tag']}@payouts.test", name=f"Rekha RM {world['tag']}",
                 password_hash="!", role="rm")
    sandbox.add(other)
    sandbox.flush()
    a.rm_user_id = other.id
    sandbox.flush()
    sandbox.expire_all()
    start = sandbox.get(PayoutRmStart, c2.id)
    assert start.rm_user_id == other.id and start.since > date(2019, 7, 15)


def test_rm_day_of_an_assignment_older_than_the_table_is_frozen_on_first_sight(sandbox, world):
    c2 = world["c2"]
    sandbox.delete(sandbox.get(PayoutRmStart, c2.id))
    sandbox.flush()
    a = sandbox.get(ClientAssignment, c2.id)
    days = svc.rm_days(sandbox, world["firm_id"], {c2.id: a})
    assert days == {c2.id: date(2019, 7, 15)}
    start = sandbox.get(PayoutRmStart, c2.id)
    assert start.since == date(2019, 7, 15) and start.source == "assigned_at"


def test_editing_an_older_assignment_keeps_its_old_day(partner, sandbox, world):
    c2 = world["c2"]
    sandbox.delete(sandbox.get(PayoutRmStart, c2.id))  # as if assigned before payouts existed
    sandbox.flush()
    r = partner.post("/api/hierarchy/assignments", json={"client_ids": [c2.id], "sub_broker_id": world["sb2"].id})
    assert r.status_code == 200, r.text
    sandbox.expire_all()
    start = sandbox.get(PayoutRmStart, c2.id)
    assert start is not None and start.since == date(2019, 7, 15) and start.source == "assigned_at"


# ---------------------------------------------------------------- money in words on documents: Indian grouping

def test_commission_invoice_lines_use_indian_digit_grouping():
    from types import SimpleNamespace

    inv = SimpleNamespace(
        id=1, number="CI/26-27/0001", issued_on=date(2026, 12, 1), month=date(2026, 11, 1),
        supplier_name="S", supplier_address="A", supplier_gstin=None, supplier_state_code="27", signatory=None,
        buyer_name="B", buyer_address="A", buyer_gstin=None, buyer_state_code="27", place_of_supply="27", sac="997152",
        items=[{"label": "Trail", "amount": 1234567.0}, {"label": "Upfront", "amount": 950.5}], line_count=3,
        rate_percent=Decimal("18"), taxable=Decimal("1235517.50"), cgst=Decimal(0), sgst=Decimal(0), igst=Decimal(0),
        total=Decimal("1235517.50"), status="issued", cancel_reason=None,
    )
    doc = svc.invoice_document(inv)
    assert "trail Rs. 12,34,567.00" in doc["description"] and "upfront Rs. 950.50" in doc["description"]
    assert "1,234,567" not in doc["description"]


def test_gst_invoice_email_uses_indian_digit_grouping(monkeypatch):
    from types import SimpleNamespace

    from app.services import email_templates
    from app.services.billing import gst

    bodies: list[str] = []
    monkeypatch.setattr(email_templates, "render_text_email", lambda _f, _s, body: bodies.append(body) or ("", body))
    monkeypatch.setattr(gst, "recipients", lambda db, inv: [])
    for kind, practice in (("invoice", False), ("invoice", True), ("credit_note", False)):
        inv = SimpleNamespace(kind=kind, practice=practice, number="SI/26-27/0001", supplier_name="S", buyer_name="B",
                              total_paise=123456789, reason=None, description="plan")
        gst.send(None, inv, pdf=b"")
    assert len(bodies) == 3 and all("Rs. 12,34,567.89" in b and "1,234,567" not in b for b in bodies)


def test_a_won_lead_note_uses_indian_digit_grouping(sandbox):
    from app.model_parts.crm import Lead, Note
    from app.services import crm

    firm = firm_of(sandbox)
    user = sandbox.scalar(select(User).where(User.firm_id == firm))
    lead = Lead(firm_id=firm, name="Grouping Test", source="other", stage="new", expected_amount=Decimal("1234567"))
    sandbox.add(lead)
    sandbox.flush()
    client = crm.convert_lead(sandbox, lead, user)
    bodies = list(sandbox.scalars(select(Note.body).where(Note.client_id == client.id)))
    assert any("expected ₹12,34,567)" in b for b in bodies), bodies
