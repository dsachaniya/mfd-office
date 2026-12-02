"""Portfolio health: score adds up from its parts, flags and the XIRR workings."""


def test_health_score_is_the_sum_of_its_parts(investor):
    h = investor.get("/api/portfolio/health").json()
    assert not h["empty"] and 0 <= h["score"] <= 100
    assert abs(sum(p["points"] for p in h["parts"]) - h["score"]) <= 1
    assert sum(p["max"] for p in h["parts"]) == 100
    assert h["concentration"]["1"] <= h["concentration"]["3"] <= h["concentration"]["10"] <= 100
    assert abs(sum(m["value"] for m in h["market_cap"]) - sum(t["value"] for t in h["by_type"] if t["name"] == "Equity")) < 1


def test_health_needs_a_client(partner):
    assert partner.get("/api/portfolio/health").status_code == 400


def test_cashflows_explain_the_xirr(investor):
    summary = investor.get("/api/portfolio/summary").json()
    flows = investor.get("/api/portfolio/cashflows").json()
    assert flows["xirr"] == summary["xirr"]
    assert flows["invested"] > 0 and len(flows["flows"]) > 0


# ---------------------------------------------------------------- x-ray, model fit and detected SIPs

def test_xray_buckets_and_fund_houses_add_up(investor):
    h = investor.get("/api/portfolio/health").json()
    assert abs(sum(a["value"] for a in h["allocation"]) - h["value"]) < 1
    assert abs(sum(a["value"] for a in h["amcs"]) - h["value"]) < 1
    assert sum(a["funds"] for a in h["amcs"]) == h["funds"]
    assert [a["share"] for a in h["amcs"]] == sorted((a["share"] for a in h["amcs"]), reverse=True)
    assert [f["level"] for f in h["flags"]] == sorted((f["level"] for f in h["flags"]), key=lambda lv: lv != "warn")


def test_model_fit_is_shown_for_one_client_only(partner, investor):
    from sqlalchemy import select

    from app.config import settings
    from app.db import SessionLocal
    from app.models import Client, User

    with SessionLocal() as db:
        client_id = db.scalar(select(User.client_id).where(User.email == settings.seed_client_email))
        family_id = db.get(Client, client_id).family_id
        before = db.get(Client, client_id).risk_profile
        db.get(Client, client_id).risk_profile = "Moderate"
        db.commit()
    try:
        one = partner.get("/api/portfolio/health", params={"client_id": client_id, "held": "all"}).json()
        if not one["empty"]:
            m = one["model"]
            assert m["profile"] == "Moderate" and m["status"] in ("pending", "link_sent", "submitted", "expired")
            fit = m["fit"]
            assert abs(sum(r["actual_pct"] for r in fit["rows"]) - 100) < 0.1
            assert abs(sum(r["target_pct"] for r in fit["rows"]) - 100) < 0.01
            assert abs(fit["drift"] - sum(abs(r["diff_pct"]) for r in fit["rows"]) / 2) < 0.05
        if family_id:
            fam = partner.get("/api/portfolio/health", params={"family_id": family_id}).json()
            assert fam["empty"] or fam["model"] is None
    finally:
        with SessionLocal() as db:
            db.get(Client, client_id).risk_profile = before
            db.commit()


def test_detected_sips_follow_the_arn():
    """Two folios of one client under two ARNs: an ARN-scoped view counts only its own SIPs,
    and a reversed instalment is not a running SIP."""
    import secrets
    from datetime import date, timedelta
    from decimal import Decimal

    from sqlalchemy import delete, select

    from app.db import SessionLocal
    from app.deps import Scope
    from app.models import Arn, Client, Firm, Folio, Scheme, Transaction
    from app.services.health import detected_sips

    tag = secrets.token_hex(4)
    today = date.today()
    with SessionLocal() as db:
        s = db.scalar(select(Scheme).where(Scheme.nav.is_not(None)).order_by(Scheme.id).limit(1))
        firm = Firm(name=f"Health Test {tag}", slug=f"health-test-{tag}")
        db.add(firm)
        db.flush()
        arns = [Arn(firm_id=firm.id, code=f"ARN-7{tag[:4].translate(str.maketrans('abcdef', '123456'))}{i}",
                    holder_name="Health Test") for i in (1, 2)]
        db.add_all(arns)
        client = Client(firm_id=firm.id, name="Chitra Iyer")
        db.add(client)
        db.flush()
        folios = [Folio(client_id=client.id, amc_id=s.amc_id, arn_id=a.id, folio_no=f"H{tag}{i}") for i, a in enumerate(arns)]
        db.add_all(folios)
        db.flush()
        for f, amount in zip(folios, (3000, 7000), strict=True):
            db.add(Transaction(firm_id=firm.id, client_id=client.id, folio_id=f.id, scheme_id=s.id, type="sip",
                               date=today - timedelta(days=10), amount=Decimal(amount), units=Decimal(amount) / 100,
                               nav=Decimal(100)))
        db.add(Transaction(firm_id=firm.id, client_id=client.id, folio_id=folios[0].id, scheme_id=s.id, type="sip",
                           date=today - timedelta(days=5), amount=Decimal(9999), units=Decimal(99), nav=Decimal(101),
                           rta_status="reversed"))
        db.commit()
        firm_id, arn_ids, client_id = firm.id, [a.id for a in arns], client.id
    try:
        with SessionLocal() as db:
            everything = detected_sips(db, Scope(firm_id, [client_id], None, "all"), today)
            first = detected_sips(db, Scope(firm_id, [client_id], arn_ids[0], "all"), today)
            second = detected_sips(db, Scope(firm_id, None, arn_ids[1], "agent"), today)
        assert sorted(x["amount"] for x in everything) == [3000, 7000]
        assert [x["amount"] for x in first] == [3000]
        assert [x["amount"] for x in second] == [7000]
    finally:
        with SessionLocal() as db:
            db.execute(delete(Firm).where(Firm.id == firm_id))
            db.commit()
