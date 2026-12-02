"""Risk profiling, model portfolios and drift (package P40).

Acceptance: scores map to the right profile; an expired profile raises a review-due alert; the
variance of a fixture portfolio is correct. The engine and alert tests run on a firm of their own
(deleted at the end, which removes every row under it); the API tests use the seeded demo firm
and put back what they change."""

from __future__ import annotations

import secrets
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import delete, select

from app.config import settings
from app.db import SessionLocal
from app.model_parts.alerts import Alert
from app.model_parts.mail import MailOutbox
from app.model_parts.risk import RiskAssessment, RiskModel, RiskQuestionnaire
from app.models import Arn, Client, Firm, Folio, Scheme, Transaction, User
from app.services import risk
from app.services.alerts import engine

TODAY = engine.today_ist()


# ---------------------------------------------------------------- helpers

def answers_for(total: int, questions: list[dict] | None = None) -> dict[str, int]:
    """Answers to the questionnaire that add up to `total` points (lowest options first)."""
    questions = questions or risk.DEFAULT_QUESTIONS
    picks = {q["key"]: 0 for q in questions}
    left = total - sum(q["options"][0]["score"] for q in questions)
    for q in questions:
        while left > 0 and picks[q["key"]] < len(q["options"]) - 1:
            step = q["options"][picks[q["key"]] + 1]["score"] - q["options"][picks[q["key"]]]["score"]
            if step > left:
                break
            picks[q["key"]] += 1
            left -= step
    assert left == 0, f"cannot make {total}"
    return picks


def scheme(**kw) -> Scheme:
    return Scheme(amfi_code=0, amc_id=0, name=kw.pop("name", "Test fund"), category=kw.pop("category", "Equity"), **kw)


# ---------------------------------------------------------------- acceptance: scores and profiles

@pytest.mark.parametrize("total,profile", [
    (8, "Conservative"), (14, "Conservative"),
    (15, "Moderately conservative"), (20, "Moderately conservative"),
    (21, "Moderate"), (27, "Moderate"),
    (28, "Moderately aggressive"), (33, "Moderately aggressive"),
    (34, "Aggressive"), (40, "Aggressive"),
])
def test_scores_map_to_the_right_profile(total, profile):
    score, clean = risk.score_answers(risk.DEFAULT_QUESTIONS, answers_for(total))
    assert score == total
    assert risk.profile_for(score, risk.DEFAULT_BANDS) == profile


def test_default_questionnaire_covers_every_score():
    lo, hi = risk.score_range(risk.DEFAULT_QUESTIONS)
    assert (lo, hi) == (8, 40)
    assert [b["profile"] for b in risk.DEFAULT_BANDS] == list(risk.PROFILES)
    # the default passes the builder's own checks
    cleaned = risk.clean_questionnaire(risk.DEFAULT_TITLE, risk.DEFAULT_QUESTIONS, risk.DEFAULT_BANDS, 12)
    assert cleaned["bands"] == risk.DEFAULT_BANDS


def test_custom_bands_and_unanswered_questions():
    qs = [{"text": f"Question {i}", "options": [{"label": "No", "score": 0}, {"label": "Yes", "score": 10}]} for i in range(3)]
    bands = [{"profile": p, "min": m} for p, m in zip(risk.PROFILES, (0, 5, 10, 20, 30), strict=True)]
    cleaned = risk.clean_questionnaire("Short form", qs, bands, 24)
    keys = [q["key"] for q in cleaned["questions"]]
    assert len(set(keys)) == 3
    assert risk.profile_for(risk.score_answers(cleaned["questions"], {k: 1 for k in keys})[0], cleaned["bands"]) == "Aggressive"
    assert risk.profile_for(risk.score_answers(cleaned["questions"], {keys[0]: 1, keys[1]: 0, keys[2]: 0})[0], cleaned["bands"]) == "Moderate"
    with pytest.raises(risk.RiskInputError):
        risk.score_answers(cleaned["questions"], {keys[0]: 1})
    with pytest.raises(risk.RiskInputError):
        risk.score_answers(cleaned["questions"], {k: 5 for k in keys})


@pytest.mark.parametrize("mins,why", [
    ((1, 5, 10, 20, 30), "lowest score"),       # nobody could score 0 into a profile
    ((0, 5, 5, 20, 30), "must start above"),    # not rising
    ((0, 5, 10, 20, 31), "highest score"),      # Aggressive out of reach
])
def test_builder_refuses_bands_that_leave_a_gap(mins, why):
    qs = [{"text": f"Question {i}", "options": [{"label": "No", "score": 0}, {"label": "Yes", "score": 10}]} for i in range(3)]
    bands = [{"profile": p, "min": m} for p, m in zip(risk.PROFILES, mins, strict=True)]
    with pytest.raises(risk.RiskInputError, match=why):
        risk.clean_questionnaire("Short form", qs, bands, 12)


def test_free_text_profiles_are_read():
    assert risk.normal_profile("Growth") == "Moderately aggressive"
    assert risk.normal_profile("moderately  CONSERVATIVE") == "Moderately conservative"
    assert risk.normal_profile("Aggressive") == "Aggressive"
    assert risk.normal_profile("something else") is None and risk.normal_profile(None) is None


# ---------------------------------------------------------------- acceptance: variance

def test_variance_of_a_fixture_portfolio():
    # ₹1,00,000: half in large cap, 30% debt, 20% liquid, against the default Moderate model
    actual = {"large_cap": Decimal(50000), "debt": Decimal(30000), "liquid": Decimal(20000)}
    v = risk.variance(actual, risk.DEFAULT_MODELS["Moderate"])
    rows = {r["key"]: r for r in v["rows"]}
    assert v["total"] == 100000
    assert {k: r["actual_pct"] for k, r in rows.items()} == {
        "large_cap": 50, "mid_small": 0, "flexi_multi": 0, "hybrid": 0, "debt": 30, "liquid": 20, "other": 0}
    assert {k: r["diff_pct"] for k, r in rows.items()} == {
        "large_cap": 30, "mid_small": -10, "flexi_multi": -15, "hybrid": -15, "debt": 0, "liquid": 15, "other": -5}
    assert {k: r["change"] for k, r in rows.items()} == {
        "large_cap": -30000, "mid_small": 10000, "flexi_multi": 15000, "hybrid": 15000, "debt": 0, "liquid": -15000,
        "other": 5000}
    assert sum(r["change"] for r in v["rows"]) == 0
    assert v["drift"] == 45 and v["largest"] == 30
    assert "sectoral" not in rows  # neither held nor in the model
    # on the model: no drift
    exact = {k: Decimal(w * 1000) for k, w in risk.DEFAULT_MODELS["Moderate"].items()}
    assert risk.variance(exact, risk.DEFAULT_MODELS["Moderate"])["drift"] == 0
    # nothing held: targets only
    empty = risk.variance({}, risk.DEFAULT_MODELS["Moderate"])
    assert empty["drift"] is None and all(r["diff_pct"] is None for r in empty["rows"])


def test_default_models_add_up_and_buckets_are_known():
    for profile in risk.PROFILES:
        assert risk.clean_weights(risk.DEFAULT_MODELS[profile]) == {k: float(v) for k, v in risk.DEFAULT_MODELS[profile].items()}
    with pytest.raises(risk.RiskInputError, match="add up to 100"):
        risk.clean_weights({"large_cap": 60, "debt": 30})
    with pytest.raises(risk.RiskInputError, match="Unknown"):
        risk.clean_weights({"crypto": 100})


@pytest.mark.parametrize("kw,bucket", [
    ({"sub_category": "Large Cap Fund"}, "large_cap"),
    ({"sub_category": "Large & Mid Cap Fund"}, "flexi_multi"),
    ({"sub_category": "Mid Cap Fund"}, "mid_small"),
    ({"sub_category": "Small Cap Fund"}, "mid_small"),
    ({"sub_category": "Flexi Cap Fund"}, "flexi_multi"),
    ({"sub_category": "ELSS"}, "flexi_multi"),
    ({"sub_category": "Sectoral/ Thematic"}, "sectoral"),
    ({"category": "Hybrid", "sub_category": "Arbitrage Fund"}, "hybrid"),
    ({"category": "Debt", "sub_category": "Liquid Fund"}, "liquid"),
    ({"category": "Debt", "sub_category": "Overnight Fund"}, "liquid"),
    ({"category": "Debt", "sub_category": "Corporate Bond Fund"}, "debt"),
    ({"category": "Other", "sub_category": "Index Funds", "name": "Test Nifty 50 Index Fund"}, "large_cap"),
    ({"category": "Other", "sub_category": "Index Funds", "name": "Test Nifty Midcap 150 Index Fund"}, "mid_small"),
    ({"category": "Other", "sub_category": "Index Funds", "name": "Test Nifty SDL Apr 2027 Index Fund"}, "debt"),
    ({"category": "Other", "sub_category": "Gold ETF", "name": "Test Gold ETF"}, "other"),
    ({"category": "Other", "sub_category": "FoF Overseas", "name": "Test US Equity FoF"}, "other"),
    ({"category": "Other", "sub_category": "Retirement Fund"}, "other"),
    # equity PSU index funds and ETFs are equity, not debt
    ({"category": "Other", "sub_category": "Other  ETFs", "name": "Nippon India ETF Nifty PSU Bank BeES"}, "sectoral"),
    ({"category": "Other", "sub_category": "Index Funds",
      "name": "kotak BSE PSU Index Fund - Direct Plan - Growth"}, "sectoral"),
    ({"category": "Other", "sub_category": "Other ETF", "name": "Groww Nifty India Railways PSU ETF"}, "sectoral"),
    ({"category": "Other", "sub_category": "Other  ETFs", "name": "CPSE ETF"}, "sectoral"),
    # fixed-income index funds still go to debt, including PSU bond and CRISIL-IBX financial services ones
    ({"category": "Other", "sub_category": "Index Funds",
      "name": "Nippon India Nifty AAA CPSE Bond Plus SDL - Apr 2027 Maturity 60:40 Index Fund"}, "debt"),
    ({"category": "Other", "sub_category": "Index Funds",
      "name": "HDFC CRISIL-IBX Financial Services 3-6 Months Debt Index Fund - Direct Plan"}, "debt"),
    ({"category": "Other", "sub_category": "Index Funds",
      "name": "Nippon India CRISIL - IBX AAA Financial Services - Dec 2026 Index Fund"}, "debt"),
    ({"category": "Other", "sub_category": "Other  ETFs", "name": "BHARAT Bond ETF - April 2032"}, "debt"),
    ({"category": "Other", "sub_category": "Index Funds", "name": "HDFC Nifty G-Sec Apr 2029 Index Fund"}, "debt"),
    ({"category": "Other", "sub_category": "Other  ETFs", "name": "Nippon India ETF Nifty 1D Rate Liquid BeES"}, "liquid"),
    ({"category": "Other", "sub_category": "Index Funds",
      "name": "Edelweiss Nifty LargeMidcap250 Plus 8-13yr G-Sec 70:30 Index Fund"}, "hybrid"),
    # index funds AMFI files as Equity / "Equity Funds" are read from the name
    ({"sub_category": "Equity Funds", "name": "Aditya Birla Sun Life Nifty Midcap 150 Index Fund"}, "mid_small"),
    ({"sub_category": "Equity Funds", "name": "UTI Nifty 50 Index Fund - Direct Plan"}, "large_cap"),
    ({"sub_category": "Equity Funds", "name": "HDFC NIFTY Realty Index Fund"}, "sectoral"),
    ({"sub_category": "Equity Funds", "name": "Motilal Oswal Nifty India Defence Index Fund"}, "sectoral"),
    ({"sub_category": "Equity Funds", "name": "Axis BSE India Infrastructure Index Fund"}, "sectoral"),
    ({"sub_category": "Equity Funds", "name": "DSP Nifty 500 Index Fund"}, "flexi_multi"),
    ({"sub_category": "Equity Funds", "name": "HDFC NIFTY LargeMidcap 250 Index Fund"}, "flexi_multi"),
    # sector and theme ETFs are sectoral, not large cap
    ({"category": "Other", "sub_category": "Other  ETFs", "name": "Kotak Nifty Bank ETF"}, "sectoral"),
    ({"category": "Other", "sub_category": "Other  ETFs", "name": "Nippon India ETF Nifty IT"}, "sectoral"),
    ({"category": "Other", "sub_category": "Index Funds", "name": "Navi NiftyIT Index Fund"}, "sectoral"),
    ({"category": "Other", "sub_category": "Other  ETFs", "name": "Axis NIFTY Healthcare ETF"}, "sectoral"),
    ({"category": "Other", "sub_category": "Other  ETFs", "name": "Motilal Oswal BSE Top 10 Banks ETF"}, "sectoral"),
    ({"category": "Other", "sub_category": "Other  ETFs", "name": "Mirae Asset Nifty Metal ETF"}, "sectoral"),
    ({"category": "Other", "sub_category": "Other  ETFs", "name": "Groww BSE Hospitals ETF"}, "sectoral"),
    ({"category": "Other", "sub_category": "Index Funds",
      "name": "Motilal Oswal Nifty MidSmall Healthcare Index Fund"}, "sectoral"),
    ({"category": "Other", "sub_category": "Other  ETFs", "name": "Nippon India ETF Nifty 50 BeES"}, "large_cap"),
    ({"category": "Other", "sub_category": "Other  ETFs", "name": "Nippon India ETF Nifty Next 50 Junior BeES"},
     "large_cap"),
    ({"category": "Other", "sub_category": "Other  ETFs", "name": "Nippon India ETF Hang Seng BeES"}, "other"),
    # active funds are still placed by their SEBI category, whatever their name says
    ({"sub_category": "Large Cap Fund", "name": "Test Bluechip Bank Fund"}, "large_cap"),
    ({"sub_category": "Flexi Cap Fund", "name": "Test Digital India Fund"}, "flexi_multi"),
])
def test_schemes_fall_into_buckets(kw, bucket):
    assert risk.bucket_for(scheme(**kw)) == bucket


# ---------------------------------------------------------------- a firm of our own

class World:
    firm_id: int
    partner_id: int
    arn_id: int
    a: int
    b: int
    folio_a: int
    equity_id: int


@pytest.fixture
def world():
    tag = secrets.token_hex(4)
    w = World()
    with SessionLocal() as db:
        equity = db.scalar(select(Scheme).where(Scheme.nav.is_not(None), Scheme.category == "Equity",
                                                Scheme.sub_category == "Large Cap Fund", Scheme.is_elss.is_(False))
                           .order_by(Scheme.id).limit(1))
        firm = Firm(name=f"Risk Test {tag}", slug=f"risk-test-{tag}", contact_email="office@example.test")
        db.add(firm)
        db.flush()
        arn = Arn(firm_id=firm.id, code=f"ARN-8{tag[:5].translate(str.maketrans('abcdef', '123456'))}",
                  holder_name="Risk Test", is_primary=True)
        partner = User(firm_id=firm.id, email=f"risk-partner-{tag}@example.test", name="Ravi Partner",
                       password_hash="x", role="partner")
        db.add_all([arn, partner])
        db.flush()
        a = Client(firm_id=firm.id, arn_id=arn.id, name="Asha Rao", email=f"asha-{tag}@example.test")
        b = Client(firm_id=firm.id, arn_id=arn.id, name="Bina Shah", email=None)
        db.add_all([a, b])
        db.flush()
        db.add(User(firm_id=firm.id, email=f"asha-login-{tag}@example.test", name="Asha Rao", password_hash="x",
                    role="client", client_id=a.id))
        fa = Folio(client_id=a.id, amc_id=equity.amc_id, arn_id=arn.id, folio_no=f"R{tag}")
        db.add(fa)
        db.commit()
        w.firm_id, w.partner_id, w.arn_id, w.a, w.b, w.folio_a, w.equity_id = (
            firm.id, partner.id, arn.id, a.id, b.id, fa.id, equity.id)
    yield w
    with SessionLocal() as db:
        db.execute(delete(Firm).where(Firm.id == w.firm_id))
        db.commit()


def run_alerts(firm_id: int, today: date = TODAY) -> None:
    with SessionLocal() as db:
        engine.run_firm(db, firm_id, today)
        db.commit()


def alerts(firm_id: int, kind: str) -> list[Alert]:
    with SessionLocal() as db:
        return list(db.scalars(select(Alert).where(Alert.firm_id == firm_id, Alert.kind == kind).order_by(Alert.id)))


def submit(w: World, client_id: int, total: int, on: date) -> int:
    with SessionLocal() as db:
        client = db.get(Client, client_id)
        row = risk.submit(db, w.firm_id, client, answers_for(total), db.get(User, w.partner_id), "office", today=on)
        db.commit()
        return row.id


# ---------------------------------------------------------------- acceptance: review-due alert

def test_an_expired_profile_raises_a_review_due_alert(world):
    first = submit(world, world.a, 30, TODAY - timedelta(days=400))  # 12-month review: lapsed ~35 days ago
    with SessionLocal() as db:
        row = db.get(RiskAssessment, first)
        assert row.profile == "Moderately aggressive" and row.valid_until < TODAY
        assert db.get(Client, world.a).risk_profile == "Moderately aggressive"
        assert risk.status_report(db, world.firm_id, today=TODAY)["counts"]["expired"] == 1
    run_alerts(world.firm_id)
    (alert,) = alerts(world.firm_id, "risk_review_due")
    assert alert.client_id == world.a and alert.state == "open" and alert.severity == "warning"
    assert alert.due_on == row.valid_until and "expired" in alert.title

    # answered again: the profile is current and the alert closes by itself
    submit(world, world.a, 30, TODAY)
    run_alerts(world.firm_id)
    (alert,) = alerts(world.firm_id, "risk_review_due")
    assert alert.state == "done" and alert.resolution == "auto"


def test_a_profile_lapsing_soon_is_an_early_warning(world):
    submit(world, world.a, 20, TODAY - timedelta(days=350))  # lapses in about two weeks
    run_alerts(world.firm_id)
    (alert,) = alerts(world.firm_id, "risk_review_due")
    assert alert.severity == "info" and "due for review" in alert.title


def test_drift_alert_when_the_mix_leaves_the_model(world):
    with SessionLocal() as db:
        db.get(Client, world.a).risk_profile = "Conservative"
        db.add(Transaction(firm_id=world.firm_id, client_id=world.a, folio_id=world.folio_a, scheme_id=world.equity_id,
                           date=TODAY - timedelta(days=200), type="purchase", amount=Decimal(100000),
                           units=Decimal(1000), nav=Decimal(100)))
        db.commit()
        client = db.get(Client, world.a)
        fit = risk.client_fit(db, world.firm_id, client, TODAY)["fit"]
    # all in large cap against Conservative's 10%: 90 points too much there, 90% would have to move
    assert fit["drift"] == 90 and fit["over"]
    run_alerts(world.firm_id)
    (alert,) = alerts(world.firm_id, "model_drift")
    assert alert.client_id == world.a and "Conservative" in alert.title and "90%" in alert.title

    # a firm whose model says all large cap: no drift, the alert closes
    with SessionLocal() as db:
        risk.save_model(db, world.firm_id, "Conservative", {"large_cap": 100}, None, db.get(User, world.partner_id))
        db.commit()
    run_alerts(world.firm_id)
    (alert,) = alerts(world.firm_id, "model_drift")
    assert alert.state == "done" and alert.resolution == "auto"


def test_status_report_moves_through_pending_link_sent_submitted(world):
    with SessionLocal() as db:
        report = risk.status_report(db, world.firm_id, today=TODAY)
        assert report["counts"] == {"pending": 2, "link_sent": 0, "submitted": 0, "expired": 0}
        firm = db.get(Firm, world.firm_id)
        out = risk.send_requests(db, firm, list(db.scalars(select(Client).where(Client.firm_id == world.firm_id))),
                                 db.get(User, world.partner_id))
        db.commit()
        assert out["sent"] == 1 and [s["client_id"] for s in out["skipped"]] == [world.b]  # Bina has no email
        mail = db.scalar(select(MailOutbox).where(MailOutbox.firm_id == world.firm_id))
        assert "/my/risk-profile" in (mail.text or "")
        report = risk.status_report(db, world.firm_id, today=TODAY)
        assert report["counts"] == {"pending": 1, "link_sent": 1, "submitted": 0, "expired": 0}
    submit(world, world.a, 25, TODAY)
    with SessionLocal() as db:
        report = risk.status_report(db, world.firm_id, today=TODAY)
        assert report["counts"] == {"pending": 1, "link_sent": 0, "submitted": 1, "expired": 0}
        row = next(r for r in report["items"] if r["client_id"] == world.a)
        assert row["profile"] == "Moderate" and row["score"] == 25 and row["valid_until"] == risk.add_months(TODAY, 12)
        # the request became the submission: one row, no open request left
        rows = list(db.scalars(select(RiskAssessment).where(RiskAssessment.client_id == world.a)))
        assert [r.status for r in rows] == ["submitted"]


# ---------------------------------------------------------------- the API, on the demo firm

@pytest.fixture
def demo_client(investor):
    """The seeded investor's client row, put back as it was afterwards."""
    with SessionLocal() as db:
        client_id = db.scalar(select(User.client_id).where(User.email == settings.seed_client_email))
        c = db.get(Client, client_id)
        before = c.risk_profile
        firm_id = c.firm_id
        start = datetime.now(UTC)
    yield client_id
    with SessionLocal() as db:
        db.execute(delete(RiskAssessment).where(RiskAssessment.client_id == client_id, RiskAssessment.created_at >= start))
        db.get(Client, client_id).risk_profile = before
        db.execute(delete(RiskQuestionnaire).where(RiskQuestionnaire.firm_id == firm_id))
        db.execute(delete(RiskModel).where(RiskModel.firm_id == firm_id))
        db.commit()


def test_office_and_investor_flows(partner, investor, demo_client):
    q = partner.get("/api/risk/questionnaire").json()
    assert q["is_default"] and q["max_score"] == 40 and len(q["profiles"]) == 5

    # the office fills it in with the client
    r = partner.post(f"/api/risk/clients/{demo_client}/assessments", json={"answers": answers_for(16), "notes": "Met at home"})
    assert r.status_code == 200, r.text
    assert r.json()["profile"] == "Moderately conservative" and r.json()["notes"] == "Met at home"
    view = partner.get(f"/api/risk/clients/{demo_client}").json()
    assert view["status"] == "submitted" and view["profile"] == "Moderately conservative"
    assert view["fit"] is None or view["fit"]["profile"] == "Moderately conservative"
    assert len(view["current"]["answers"]) == 8

    # the investor sees the questions without points, and answers them
    me = investor.get("/api/risk/me").json()
    assert me["status"] == "submitted" and "notes" not in me["current"]
    assert all(isinstance(o, str) for qq in me["questionnaire"]["questions"] for o in qq["options"])
    r = investor.post("/api/risk/me", json={"answers": answers_for(36)})
    assert r.status_code == 200 and r.json()["profile"] == "Aggressive"
    assert investor.post("/api/risk/me", json={"answers": {"age": 0}}).status_code == 422
    rows = {i["client_id"]: i for i in partner.get("/api/risk/status").json()["items"]}
    assert rows[demo_client]["profile"] == "Aggressive" and rows[demo_client]["filled_by"] == "investor"

    # the investor cannot reach the office's side
    assert investor.get("/api/risk/status").status_code == 403
    assert investor.put("/api/risk/models/Moderate", json={"weights": {"debt": 100}}).status_code == 403
    assert partner.get("/api/risk/me").status_code == 403


def test_builder_and_models_api(partner, demo_client):
    qs = [{"text": f"Question {i}", "options": [{"label": "No", "score": 0}, {"label": "Yes", "score": 10}]} for i in range(3)]
    bands = [{"profile": p, "min": m} for p, m in zip(risk.PROFILES, (0, 5, 10, 20, 30), strict=True)]
    r = partner.put("/api/risk/questionnaire", json={"title": "Short form", "questions": qs, "bands": bands, "review_months": 6})
    assert r.status_code == 200, r.text
    assert not r.json()["is_default"] and r.json()["version"] == 1 and r.json()["max_score"] == 30
    bad = [{**b, "min": 99} if b["profile"] == "Aggressive" else b for b in bands]
    assert partner.put("/api/risk/questionnaire", json={"title": "Short form", "questions": qs, "bands": bad,
                                                        "review_months": 6}).status_code == 422
    assert partner.delete("/api/risk/questionnaire").json()["is_default"]

    m = partner.get("/api/risk/models").json()
    assert [x["profile"] for x in m["models"]] == list(risk.PROFILES) and len(m["buckets"]) == len(risk.BUCKETS)
    r = partner.put("/api/risk/models/Moderate", json={"weights": {"large_cap": 40, "debt": 60}})
    assert r.status_code == 200
    mod = next(x for x in r.json()["models"] if x["profile"] == "Moderate")
    assert mod["weights"] == {"large_cap": 40, "debt": 60} and not mod["is_default"]
    assert partner.put("/api/risk/models/Moderate", json={"weights": {"large_cap": 40}}).status_code == 422
    assert partner.put("/api/risk/models/Reckless", json={"weights": {"large_cap": 100}}).status_code == 404
    r = partner.delete("/api/risk/models/Moderate")
    assert next(x for x in r.json()["models"] if x["profile"] == "Moderate")["is_default"]


def test_another_firms_client_is_out_of_reach(partner, world):
    assert partner.get(f"/api/risk/clients/{world.a}").status_code == 404
    assert partner.post(f"/api/risk/clients/{world.a}/assessments", json={"answers": answers_for(20)}).status_code == 404
    assert partner.post("/api/risk/requests", json={"client_ids": [world.a]}).status_code == 404
    assert all(i["client_id"] not in (world.a, world.b) for i in partner.get("/api/risk/status").json()["items"])
