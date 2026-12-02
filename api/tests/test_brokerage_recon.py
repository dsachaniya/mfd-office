"""Brokerage reconciliation and rate cards: expected trail from daily AUM and the rate cards, the
difference against received brokerage lines, lost brokerage (TOCOB, redemptions), clawbacks and
unpaid lines, CSV export, rate card CRUD and CSV import, and that all of it stays inside the firm.

Every test runs inside one database transaction that is rolled back at the end, so nothing made
here is committed. The fixture is a made-up fund house with three made-up schemes whose NAV is 100
until January ends and 110 from 1 February 2025, held by a made-up client of the demo firm."""

from __future__ import annotations

import secrets
from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import engine, get_db
from app.main import app
from app.model_parts.broker_changes import BrokerChange
from app.model_parts.brokerage_files import BrokerageBatch, BrokerageLine
from app.model_parts.rate_cards import RateCard
from app.models import Amc, Arn, Client, Firm, Folio, NavHistory, Scheme, Transaction, User
from app.services import brokerage_recon as svc

PERIOD = {"start": "2025-01-01", "end": "2025-03-01"}


@pytest.fixture(autouse=True)
def sandbox():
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


def expected_trail(units: float, segments: list[tuple[float, int]], rate: float) -> float:
    """units × Σ(NAV × days) × rate / 100 / 365."""
    return units * sum(nav * days for nav, days in segments) * rate / 100 / 365


@pytest.fixture
def book(sandbox):
    """A fund house with three equity schemes, one client and three folios of the demo firm, a 1 %
    trail card for the fund house's equity schemes, and paid trail lines for January to March 2025:
    scheme A short-paid in February, scheme B paid in full, scheme C moved away on 15 February."""
    db = sandbox
    firm_id = firm_of(db)
    tag = secrets.token_hex(3)
    arn = db.scalar(select(Arn).where(Arn.firm_id == firm_id).order_by(Arn.is_primary.desc(), Arn.id).limit(1))
    amc = Amc(name=f"Recon Test Mutual Fund {tag}")
    db.add(amc)
    db.flush()
    base = 990_000_000 + secrets.randbelow(9_000_000)
    schemes = []
    for i, letter in enumerate("ABC"):
        s = Scheme(amfi_code=base + i, amc_id=amc.id, name=f"Recon Test {tag} Scheme {letter} - Regular Growth",
                   category="Equity", sub_category="Large Cap Fund", plan="Regular", option="Growth",
                   nav=Decimal("110"), nav_date=date(2025, 3, 31))
        db.add(s)
        schemes.append(s)
    db.flush()
    for s in schemes:
        db.add_all([NavHistory(scheme_id=s.id, date=date(2024, 12, 2), nav=Decimal("100")),
                    NavHistory(scheme_id=s.id, date=date(2025, 2, 1), nav=Decimal("110"))])
    client = Client(firm_id=firm_id, name=f"Recon Test Investor {tag}", arn_id=arn.id)
    db.add(client)
    db.flush()
    folios = []
    units = (1000, 500, 200)
    for i, (s, u) in enumerate(zip(schemes, units)):
        f = Folio(client_id=client.id, amc_id=amc.id, arn_id=arn.id, folio_no=f"RT{tag}{i}/1", held_via="agent")
        db.add(f)
        db.flush()
        folios.append(f)
        db.add(Transaction(firm_id=firm_id, client_id=client.id, folio_id=f.id, scheme_id=s.id, date=date(2024, 12, 2),
                           type="purchase", amount=Decimal(u * 100), units=Decimal(u), nav=Decimal("100"), source="manual",
                           rta_ref=f"RT-{tag}-{i}"))
    db.add(RateCard(firm_id=firm_id, amc_id=amc.id, category="Equity", kind="trail", rate=Decimal("1.0"),
                    effective_from=date(2024, 4, 1), source="manual"))
    batch = BrokerageBatch(firm_id=firm_id, filename=f"recon-{tag}.dbf", status="processed", rta="CAMS")
    db.add(batch)
    db.flush()

    months = [(date(2025, 1, 1), 100, 31), (date(2025, 2, 1), 110, 28), (date(2025, 3, 1), 110, 31)]
    n = 0

    def line(folio: Folio, scheme: Scheme, month: date, gross: float, type_="trail", status="paid"):
        nonlocal n
        n += 1
        db.add(BrokerageLine(firm_id=firm_id, batch_id=batch.id, rta="CAMS", arn=arn.code, arn_id=arn.id, amc_id=amc.id,
                             scheme_id=scheme.id, scheme_name=scheme.name, folio=folio.folio_no.split("/")[0],
                             client_id=client.id, type=type_, gross=Decimal(str(round(gross, 2))),
                             net=Decimal(str(round(gross, 2))), month=month, status=status, dedupe_key=f"rt-{tag}-{n}"))

    for month, nav, days in months:
        due_a = expected_trail(1000, [(nav, days)], 1.0)
        line(folios[0], schemes[0], month, due_a / 2 if month.month == 2 else due_a)  # A: half in February
        line(folios[1], schemes[1], month, expected_trail(500, [(nav, days)], 1.0))  # B: in full
    line(folios[2], schemes[2], date(2025, 1, 1), expected_trail(200, [(100, 31)], 1.0))
    line(folios[2], schemes[2], date(2025, 2, 1), expected_trail(200, [(110, 14)], 1.0))
    line(folios[0], schemes[0], date(2025, 3, 1), -50.0, type_="clawback")
    line(folios[1], schemes[1], date(2025, 3, 1), 75.0, status="unpaid")
    db.add(BrokerChange(firm_id=firm_id, client_id=client.id, folio_id=folios[2].id, scheme_id=schemes[2].id, rta="CAMS",
                        folio_no=folios[2].folio_no, date=date(2025, 2, 15), direction="out", from_arn=arn.code,
                        to_arn="ARN-777777", units=Decimal("200"), rta_ref=f"TOCOB-{tag}"))
    db.flush()
    return {"firm_id": firm_id, "amc": amc, "schemes": schemes, "folios": folios, "client": client, "arn": arn}


# ---------------------------------------------------------------- acceptance

def test_expected_trail_from_a_known_rate_and_aum_is_within_a_rupee(partner, book, sandbox):
    a = book["schemes"][0]
    r = partner.get("/api/brokerage-recon/variance", params={**PERIOD, "scheme_id": a.id})
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["level"] == "folio"
    [row] = data["rows"]
    want = expected_trail(1000, [(100, 31), (110, 59)], 1.0)  # ₹262.74
    assert abs(row["expected_trail"] - want) < 1
    assert row["coverage"] == 100.0
    assert abs(row["average_aum"] - (100_000 * 31 + 110_000 * 59) / 90) < 1

    # month by month, straight from the service
    period = svc.make_period(sandbox, book["firm_id"], None, date(2025, 1, 1), date(2025, 3, 1))
    assert period.days == 90
    recon = svc.reconcile(sandbox, book["firm_id"], None, period)
    [mine] = [x for x in recon.rows if x["scheme_id"] == a.id]
    assert abs(mine["expected_trail"] - want) < 1


def test_a_short_paid_scheme_shows_a_negative_variance(partner, book):
    amc = book["amc"]
    a, b, _c = book["schemes"]
    r = partner.get("/api/brokerage-recon/variance", params={**PERIOD, "amc_id": amc.id})
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["level"] == "scheme"
    rows = {row["id"]: row for row in data["rows"]}
    short = rows[a.id]
    assert short["variance"] < 0
    assert abs(short["variance"] + expected_trail(1000, [(110, 28)], 1.0) / 2) < 1
    assert short["status"] == "short"
    assert rows[b.id]["status"] == "matched"
    assert abs(rows[b.id]["variance"]) < 1
    # short-paid first, and the AMC itself is short overall
    assert data["rows"][0]["id"] == a.id
    top = partner.get("/api/brokerage-recon/variance", params=PERIOD).json()
    mine = next(row for row in top["rows"] if row["id"] == amc.id)
    assert mine["variance"] < 0 and mine["status"] == "short"
    assert {m["source"] for m in top["monthly"]} == {"lines"}
    # clawbacks and unpaid lines are shown apart, never as received
    assert short["clawback"] == -50.0
    assert rows[b.id]["unpaid"] == 75.0


def test_a_tocob_folio_appears_under_lost_brokerage(partner, book):
    c = book["schemes"][2]
    folio = book["folios"][2]
    r = partner.get("/api/brokerage-recon/lost", params=PERIOD)
    assert r.status_code == 200, r.text
    data = r.json()
    [row] = [x for x in data["rows"] if x["scheme_id"] == c.id]
    assert row["reason"] == "moved_away"
    assert row["folio"] == folio.folio_no
    assert row["date"] == "2025-02-15"
    assert row["value"] == pytest.approx(22_000)  # 200 units × NAV 110
    assert row["rate"] == pytest.approx(1.0)
    assert row["trail_a_year"] == pytest.approx(220)
    assert row["in_period"] == pytest.approx(220 * 45 / 365, abs=0.01)  # 15 Feb to 31 Mar
    assert "777777" in row["detail"]
    assert data["summary"]["moved_away"]["count"] >= 1
    # the moved holding earns nothing after the move, so it is not shown short-paid
    folio_rows = partner.get("/api/brokerage-recon/variance", params={**PERIOD, "scheme_id": c.id}).json()["rows"]
    assert abs(folio_rows[0]["expected_trail"] - expected_trail(200, [(100, 31), (110, 14)], 1.0)) < 1
    assert folio_rows[0]["status"] == "matched"


# ---------------------------------------------------------------- more

def test_redemptions_count_as_lost_brokerage(partner, book, sandbox):
    a = book["schemes"][0]
    f = book["folios"][0]
    sandbox.add(Transaction(firm_id=book["firm_id"], client_id=book["client"].id, folio_id=f.id, scheme_id=a.id,
                            date=date(2025, 3, 10), type="redemption", amount=Decimal("11000"), units=Decimal("100"),
                            nav=Decimal("110"), source="manual", rta_ref=f"RT-red-{secrets.token_hex(3)}"))
    sandbox.flush()
    rows = partner.get("/api/brokerage-recon/lost", params=PERIOD).json()["rows"]
    [row] = [x for x in rows if x["reason"] == "redemption" and x["scheme_id"] == a.id]
    assert row["value"] == 11000 and row["trail_a_year"] == pytest.approx(110)
    # and the expected trail drops with the units from that day
    folio = partner.get("/api/brokerage-recon/variance", params={**PERIOD, "scheme_id": a.id}).json()["rows"][0]
    want = expected_trail(1000, [(100, 31), (110, 28 + 9)], 1.0) + expected_trail(900, [(110, 22)], 1.0)
    assert abs(folio["expected_trail"] - want) < 1


def test_clawbacks_and_unpaid_lines_are_listed(partner, book):
    data = partner.get("/api/brokerage-recon/lines", params=PERIOD).json()
    kinds = {(r["kind"], r["gross"]) for r in data["rows"] if r["scheme_id"] in {s.id for s in book["schemes"]}}
    assert ("clawback", -50.0) in kinds and ("unpaid", 75.0) in kinds
    only = partner.get("/api/brokerage-recon/lines", params={**PERIOD, "kind": "unpaid"}).json()
    assert only["rows"] and all(r["kind"] == "unpaid" for r in only["rows"])


def test_csv_exports(partner, book):
    for what, head in (("variance", "AMC,Scheme"), ("lost", "Reason,Date"), ("lines", "Kind,Month")):
        r = partner.get("/api/brokerage-recon/export.csv", params={**PERIOD, "what": what})
        assert r.status_code == 200, r.text
        assert r.headers["content-type"].startswith("text/csv")
        text = r.content.decode("utf-8-sig")
        assert text.startswith(head)
    text = partner.get("/api/brokerage-recon/export.csv", params=PERIOD).content.decode("utf-8-sig")
    assert book["schemes"][0].name in text


def test_no_rate_means_no_expected_amount(partner, book, sandbox):
    sandbox.query(RateCard).filter(RateCard.amc_id == book["amc"].id).delete()
    sandbox.flush()
    rows = partner.get("/api/brokerage-recon/variance", params={**PERIOD, "amc_id": book["amc"].id}).json()["rows"]
    assert rows and all(r["expected"] is None and r["variance"] is None and r["status"] == "no_rate" for r in rows)


def test_the_most_specific_and_latest_card_wins():
    s = svc.SchemeInfo(1, 7, "X", "Equity", "Large Cap Fund")
    cards = [
        RateCard(id=1, amc_id=7, category=None, kind="trail", rate=Decimal("0.5"), effective_from=date(2024, 4, 1)),
        RateCard(id=2, amc_id=7, category="Equity", kind="trail", rate=Decimal("0.8"), effective_from=date(2024, 4, 1)),
        RateCard(id=3, amc_id=7, category="Large Cap Fund", kind="trail", rate=Decimal("0.9"), effective_from=date(2024, 4, 1)),
        RateCard(id=4, scheme_id=1, kind="trail", rate=Decimal("1.2"), effective_from=date(2025, 1, 1),
                 effective_to=date(2025, 6, 30)),
        RateCard(id=5, amc_id=7, category="Large Cap Fund", kind="trail", rate=Decimal("0.7"), effective_from=date(2025, 4, 1)),
        RateCard(id=6, amc_id=8, kind="trail", rate=Decimal("2"), effective_from=date(2020, 1, 1)),
        RateCard(id=7, amc_id=7, arn_id=99, kind="trail", rate=Decimal("3"), effective_from=date(2020, 1, 1)),
    ]
    book = svc.RateBook(cards, {1: s})
    assert book.rate(1, None, date(2024, 3, 1)) is None
    assert book.rate(1, None, date(2024, 12, 1)) == 0.9  # sub-category beats category beats AMC
    assert book.rate(1, None, date(2025, 2, 1)) == 1.2  # the scheme's own card
    assert book.rate(1, None, date(2025, 7, 1)) == 0.7  # the scheme card ended; the newer letter applies
    assert book.rate(1, 99, date(2024, 3, 1)) == 3.0  # an ARN's own card


# ---------------------------------------------------------------- rate cards

def test_rate_card_crud(partner, book, sandbox):
    a = book["schemes"][0]
    r = partner.post("/api/brokerage-recon/rates", json={"kind": "trail", "rate": "1.25", "scheme_id": a.id,
                                                         "effective_from": "2025-02-01", "note": "letter 7"})
    assert r.status_code == 201, r.text
    card = r.json()
    assert card["amc_id"] == book["amc"].id and card["applies_to"] == "scheme" and card["rate"] == 1.25
    again = partner.post("/api/brokerage-recon/rates", json={"rate": "1.0", "scheme_id": a.id, "effective_from": "2025-02-01"})
    assert again.status_code == 409
    assert partner.post("/api/brokerage-recon/rates", json={"rate": "1", "effective_from": "2025-01-01"}).status_code == 400
    assert partner.post("/api/brokerage-recon/rates", json={"rate": "12", "amc_id": book["amc"].id,
                                                            "effective_from": "2025-01-01"}).status_code == 422

    # the new rate changes the expected trail from February
    row = partner.get("/api/brokerage-recon/variance", params={**PERIOD, "scheme_id": a.id}).json()["rows"][0]
    want = expected_trail(1000, [(100, 31)], 1.0) + expected_trail(1000, [(110, 59)], 1.25)
    assert abs(row["expected_trail"] - want) < 1

    r = partner.patch(f"/api/brokerage-recon/rates/{card['id']}", json={"rate": "1.5", "effective_to": "2025-03-31"})
    assert r.status_code == 200, r.text
    assert r.json()["rate"] == 1.5 and r.json()["effective_to"] == "2025-03-31"
    bad = partner.patch(f"/api/brokerage-recon/rates/{card['id']}", json={"effective_to": "2024-01-01"})
    assert bad.status_code == 400
    listed = partner.get("/api/brokerage-recon/rates", params={"on": "2025-02-10"}).json()["rates"]
    assert card["id"] in {c["id"] for c in listed}
    assert partner.delete(f"/api/brokerage-recon/rates/{card['id']}").status_code == 204
    assert sandbox.get(RateCard, card["id"]) is None


def test_another_firms_cards_and_arns_are_not_reachable(partner, book, sandbox):
    other = Firm(name="Recon other firm")
    sandbox.add(other)
    sandbox.flush()
    other_arn = Arn(firm_id=other.id, code=f"ARN-{secrets.randbelow(10**6)}", holder_name="Other")
    sandbox.add(other_arn)
    card = RateCard(firm_id=other.id, amc_id=book["amc"].id, kind="trail", rate=Decimal("1"), effective_from=date(2024, 1, 1))
    sandbox.add(card)
    sandbox.flush()
    assert partner.patch(f"/api/brokerage-recon/rates/{card.id}", json={"rate": "2"}).status_code == 404
    assert partner.delete(f"/api/brokerage-recon/rates/{card.id}").status_code == 404
    assert card.id not in {c["id"] for c in partner.get("/api/brokerage-recon/rates").json()["rates"]}
    assert partner.get("/api/brokerage-recon/variance", params={"arn_id": other_arn.id}).status_code == 404
    assert partner.post("/api/brokerage-recon/rates", json={"rate": "1", "amc_id": book["amc"].id, "arn_id": other_arn.id,
                                                            "effective_from": "2025-01-01"}).status_code == 400
    # the other firm's card does not change this firm's expected trail
    row = partner.get("/api/brokerage-recon/variance", params={**PERIOD, "scheme_id": book["schemes"][1].id}).json()["rows"][0]
    assert abs(row["expected_trail"] - expected_trail(500, [(100, 31), (110, 59)], 1.0)) < 1


def test_investors_cannot_read_reconciliation(investor):
    assert investor.get("/api/brokerage-recon/variance").status_code == 403
    assert investor.get("/api/brokerage-recon/rates").status_code == 403


def test_rate_card_csv_import(partner, book, sandbox):
    amc = book["amc"]
    b = book["schemes"][1]
    csv_text = (
        "AMC Name,Scheme Code,Category,Trail Rate (%),Upfront,Effective From,Valid Till,Remarks\n"
        f"{amc.name},,Debt,0.35,,01-04-2025,,FY26 letter\n"
        f",{b.amfi_code},,1.10%,0.5,2025-04-01,31/03/2026,scheme\n"
        "No Such Fund House,,Equity,0.9,,2025-04-01,,\n"
        f"{amc.name},,Equity,abc,,2025-04-01,,\n"
    )
    files = {"file": ("rates.csv", csv_text.encode(), "text/csv")}
    check = partner.post("/api/brokerage-recon/rates/import", files=files)
    assert check.status_code == 200, check.text
    data = check.json()
    assert data["applied"] is False and data["add"] == 3 and data["errors"] == 2
    errors = [r for r in data["rows"] if r["error"]]
    assert any("not found" in r["error"] for r in errors) and any("not a rate" in r["error"] for r in errors)
    assert not sandbox.scalars(select(RateCard).where(RateCard.firm_id == book["firm_id"], RateCard.source == "csv",
                                                      RateCard.amc_id == amc.id)).all()

    done = partner.post("/api/brokerage-recon/rates/import", params={"apply": "true"}, files=files).json()
    assert done["applied"] is True and done["add"] == 3
    saved = sandbox.scalars(select(RateCard).where(RateCard.firm_id == book["firm_id"], RateCard.source == "csv",
                                                   RateCard.amc_id == amc.id)).all()
    assert len(saved) == 3
    scheme_trail = next(c for c in saved if c.scheme_id == b.id and c.kind == "trail")
    assert scheme_trail.rate == Decimal("1.1") and scheme_trail.effective_to == date(2026, 3, 31)

    # the same file again updates, never duplicates
    again = partner.post("/api/brokerage-recon/rates/import", params={"apply": "true"}, files=files).json()
    assert again["add"] == 0 and again["update"] == 3

    bad = partner.post("/api/brokerage-recon/rates/import", files={"file": ("x.csv", b"name,value\na,b\n", "text/csv")})
    assert bad.status_code == 400
    template = partner.get("/api/brokerage-recon/rates/template.csv")
    assert template.status_code == 200 and "effective_from" in template.text
    exported = partner.get("/api/brokerage-recon/rates/export.csv").content.decode("utf-8-sig")
    assert str(b.amfi_code) in exported


def test_rate_options(partner, book):
    data = partner.get("/api/brokerage-recon/rates/options").json()
    assert any(a["id"] == book["amc"].id and a["held"] for a in data["amcs"])
    assert "Equity" in data["categories"] and data["arns"]


def test_period_checks(partner, book):
    assert partner.get("/api/brokerage-recon/variance", params={"start": "2025-05-01", "end": "2025-01-01"}).status_code == 400
    assert partner.get("/api/brokerage-recon/variance", params={"start": "2020-01-01", "end": "2025-01-01"}).status_code == 400
    default = partner.get("/api/brokerage-recon/variance").json()
    assert len(default["period"]["months"]) == 12


# ---------------------------------------------------------------- review fixes

def _holding(db: Session, book: dict, letter: str, broker_code: str | None = None) -> tuple[Scheme, Folio]:
    """One more made-up scheme of the fixture's fund house (NAV 100, then 110 from 1 February 2025)
    and an empty folio for it."""
    tag = secrets.token_hex(3)
    s = Scheme(amfi_code=980_000_000 + secrets.randbelow(9_000_000), amc_id=book["amc"].id,
               name=f"Recon Test {tag} Scheme {letter} - Regular Growth", category="Equity", sub_category="Large Cap Fund",
               plan="Regular", option="Growth", nav=Decimal("110"), nav_date=date(2025, 3, 31))
    db.add(s)
    db.flush()
    db.add_all([NavHistory(scheme_id=s.id, date=date(2024, 12, 2), nav=Decimal("100")),
                NavHistory(scheme_id=s.id, date=date(2025, 2, 1), nav=Decimal("110"))])
    f = Folio(client_id=book["client"].id, amc_id=book["amc"].id, arn_id=book["arn"].id, folio_no=f"RX{tag}/1",
              held_via="agent", broker_code=broker_code)
    db.add(f)
    db.flush()
    return s, f


def _txn(db: Session, book: dict, f: Folio, s: Scheme, day: date, type_: str, units: float, nav: float, raw_type=None):
    db.add(Transaction(firm_id=book["firm_id"], client_id=book["client"].id, folio_id=f.id, scheme_id=s.id, date=day,
                       type=type_, amount=Decimal(str(units * nav)), units=Decimal(str(units)), nav=Decimal(str(nav)),
                       source="manual", rta_ref=f"RX-{secrets.token_hex(4)}", raw_type=raw_type))


def _line(db: Session, book: dict, f: Folio, s: Scheme, month: date, gross: float):
    batch = BrokerageBatch(firm_id=book["firm_id"], filename=f"rx-{secrets.token_hex(3)}.dbf", status="processed", rta="KFINTECH")
    db.add(batch)
    db.flush()
    db.add(BrokerageLine(firm_id=book["firm_id"], batch_id=batch.id, rta="KFINTECH", arn=book["arn"].code,
                         arn_id=book["arn"].id, amc_id=book["amc"].id, scheme_id=s.id, scheme_name=s.name,
                         folio=f.folio_no.split("/")[0], client_id=book["client"].id, type="trail",
                         gross=Decimal(str(round(gross, 2))), net=Decimal(str(round(gross, 2))), month=month, status="paid",
                         dedupe_key=f"rx-{secrets.token_hex(4)}"))


def test_trail_paid_in_arrears_after_a_full_redemption_still_matches(partner, book, sandbox):
    """Bought 1 January, fully redeemed 20 February; each month's trail is paid on a line dated the
    next month, so February's trail sits in March, when the holding has no AUM."""
    s, f = _holding(sandbox, book, "D")
    _txn(sandbox, book, f, s, date(2025, 1, 1), "purchase", 1000, 100)
    _txn(sandbox, book, f, s, date(2025, 2, 20), "redemption", 1000, 110)
    jan = expected_trail(1000, [(100, 31)], 1.0)
    feb = expected_trail(1000, [(110, 19)], 1.0)
    _line(sandbox, book, f, s, date(2025, 2, 1), jan)
    _line(sandbox, book, f, s, date(2025, 3, 1), feb)
    sandbox.flush()
    [row] = partner.get("/api/brokerage-recon/variance", params={**PERIOD, "scheme_id": s.id}).json()["rows"]
    assert abs(row["expected_trail"] - (jan + feb)) < 1
    assert abs(row["received"] - (jan + feb)) < 0.02
    assert abs(row["variance"]) < 1
    assert row["status"] == "matched"


def test_opening_lots_earn_no_upfront(partner, book, sandbox):
    s, f = _holding(sandbox, book, "E")
    sandbox.add(RateCard(firm_id=book["firm_id"], amc_id=book["amc"].id, kind="upfront", rate=Decimal("1.0"),
                         effective_from=date(2024, 4, 1), source="manual"))
    _txn(sandbox, book, f, s, date(2025, 1, 10), "purchase", 100, 100, raw_type="OPEN")  # a TICOB / missing history lot
    _txn(sandbox, book, f, s, date(2025, 1, 12), "purchase", 50, 100)  # new money
    sandbox.flush()
    [row] = partner.get("/api/brokerage-recon/variance", params={**PERIOD, "scheme_id": s.id}).json()["rows"]
    assert row["expected_upfront"] == pytest.approx(50.0)  # 1 % of ₹5,000 only


def test_a_move_between_the_firms_own_arns_is_not_a_loss(partner, book, sandbox):
    """An "out" change to one of the firm's own ARNs neither stops the expected trail nor counts as lost."""
    b = book["schemes"][1]
    f = book["folios"][1]
    sandbox.add(BrokerChange(firm_id=book["firm_id"], client_id=book["client"].id, folio_id=f.id, scheme_id=b.id, rta="CAMS",
                             folio_no=f.folio_no, date=date(2025, 2, 10), direction="out", from_arn="ARN-777778",
                             to_arn=book["arn"].code, units=Decimal("500"), rta_ref=f"TOCOB-own-{secrets.token_hex(3)}"))
    sandbox.flush()
    [row] = partner.get("/api/brokerage-recon/variance", params={**PERIOD, "scheme_id": b.id}).json()["rows"]
    assert abs(row["expected_trail"] - expected_trail(500, [(100, 31), (110, 59)], 1.0)) < 1
    assert row["status"] == "matched"
    lost = partner.get("/api/brokerage-recon/lost", params=PERIOD).json()["rows"]
    assert not [r for r in lost if r["scheme_id"] == b.id and r["reason"] == "moved_away"]


def test_a_holding_won_by_ticob_is_not_lost_brokerage(partner, book, sandbox):
    """The folio of an incoming TICOB can carry the previous distributor's code; it is the firm's."""
    won_s, won_f = _holding(sandbox, book, "F", broker_code="ARN-555555")
    _txn(sandbox, book, won_f, won_s, date(2024, 12, 2), "purchase", 300, 100, raw_type="OPEN")
    sandbox.add(BrokerChange(firm_id=book["firm_id"], client_id=book["client"].id, folio_id=won_f.id, scheme_id=won_s.id,
                             rta="KFINTECH", folio_no=won_f.folio_no, date=date(2024, 12, 2), direction="in",
                             from_arn="ARN-555555", to_arn=book["arn"].code, units=Decimal("300"),
                             rta_ref=f"TICOB-{secrets.token_hex(3)}"))
    gone_s, gone_f = _holding(sandbox, book, "G", broker_code="ARN-444444")  # another code and nothing explains it
    _txn(sandbox, book, gone_f, gone_s, date(2024, 12, 2), "purchase", 100, 100)
    sandbox.flush()
    rows = partner.get("/api/brokerage-recon/lost", params=PERIOD).json()["rows"]
    assert not [r for r in rows if r["scheme_id"] == won_s.id]
    [gone] = [r for r in rows if r["scheme_id"] == gone_s.id]
    assert gone["reason"] == "arn_change"


def test_a_numeric_amc_code_is_never_read_as_our_id(partner, book, sandbox):
    amc = book["amc"]
    csv_text = (
        "AMC Code,Category,Trail Rate,Effective From\n"
        f"{amc.id},Equity,0.9,2025-04-01\n"
        "P,Equity,0.9,2025-04-01\n"
    )
    data = partner.post("/api/brokerage-recon/rates/import", files={"file": ("r.csv", csv_text.encode(), "text/csv")}).json()
    assert data["errors"] == 2 and data["add"] == 0
    assert all("not recognised" in r["error"] for r in data["rows"])
    lk = svc.Lookups(sandbox, book["firm_id"])
    assert lk.amc(amc.name) == amc.id
    with pytest.raises(svc.ReconError):
        lk.amc(str(amc.id))
