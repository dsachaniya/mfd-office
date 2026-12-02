"""Reports and Business endpoints against the seeded demo firm."""

import csv
import io
import secrets
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D
from types import SimpleNamespace as NS

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import engine
from app.deps import Scope
from app.model_parts.auth_tokens import EmailToken
from app.models import Amc, Client, Firm, Folio, Scheme, Transaction, User
from app.routers import reports as reports_router
from app.services import nav_lookup

REPORTS = ["/api/reports/sips", "/api/reports/maturity", "/api/reports/capital-gains", "/api/reports/notional-gains",
           "/api/reports/net-worth"]
BUSINESS = ["/api/business/summary", "/api/business/aum-growth", "/api/business/aum-breakup",
            "/api/business/statistics", "/api/business/brokerage", "/api/reports/opportunities"]


def get(client, path, **params):
    r = client.get(path, params=params)
    assert r.status_code == 200, f"{path}: {r.status_code} {r.text[:300]}"
    return r.json()


def near(a, b, tol=1.0):
    return abs(a - b) <= tol


def client_ids(payload) -> set[int]:
    """Every client_id anywhere in a JSON answer."""
    found = set()
    if isinstance(payload, dict):
        if payload.get("client_id") is not None:
            found.add(payload["client_id"])
        for v in payload.values():
            found |= client_ids(v)
    elif isinstance(payload, list):
        for v in payload:
            found |= client_ids(v)
    return found


@pytest.fixture(scope="module")
def family(partner, investor):
    """(the investor's own family's client ids, a client id outside it)."""
    me = get(investor, "/api/auth/me")["client_id"]
    mine = {m["id"] for m in get(partner, f"/api/clients/{me}")["family_members"]} | {me}
    everyone = {c["id"] for c in get(partner, "/api/clients/lookup")}
    assert everyone - mine
    return mine, min(everyone - mine)


@pytest.mark.parametrize("path", REPORTS + BUSINESS)
def test_every_endpoint_answers_the_office(partner, path):
    assert get(partner, path)


@pytest.mark.parametrize("path", BUSINESS)
def test_business_is_closed_to_an_investor(investor, path):
    assert investor.get(path).status_code == 403


@pytest.mark.parametrize("path", REPORTS)
def test_reports_never_show_an_investor_another_family(partner, investor, family, path):
    mine, outsider = family
    assert client_ids(get(investor, path)) <= mine
    assert client_ids(get(partner, path)) - mine  # the office does see others, so the check above means something
    if path.endswith("capital-gains"):
        for fy in get(investor, path)["years"]:
            assert client_ids(get(investor, path, fy=fy)) <= mine
    else:
        assert client_ids(get(investor, path))
    assert investor.get(path, params={"client_id": outsider}).status_code == 404


def test_valuation_matches_the_summary_and_the_business_dashboards(partner):
    summary = get(partner, "/api/portfolio/summary")
    holdings = get(partner, "/api/portfolio/holdings")
    assert near(sum(h["value"] for h in holdings), summary["value"])
    assert near(sum(h["cost"] for h in holdings), summary["cost"])
    biz = get(partner, "/api/business/summary")
    assert biz["aum"] == summary["value"] == get(partner, "/api/dashboard")["aum"]
    assert biz["sip_count"] == summary["sip_count"] and biz["sip_monthly"] == summary["sip_monthly"]
    assert biz["folios"] <= biz["holdings"] == len(holdings)
    assert get(partner, "/api/business/aum-growth")["aum"] == summary["value"]


def test_sip_report_has_every_instruction_and_what_went_through_it(partner):
    rows = get(partner, "/api/reports/sips")
    assert {r["id"] for r in rows} == {r["id"] for r in get(partner, "/api/portfolio/sips")}
    assert {"SIP", "STP", "SWP"} >= {r["kind"] for r in rows}
    sips = [r for r in rows if r["kind"] == "SIP"]
    assert any(r["transacted"] > 0 and r["installments"] > 0 and r["value"] > 0 for r in sips)
    only = get(partner, "/api/reports/sips", kind="SIP", status="active")
    assert only and all(r["kind"] == "SIP" and r["status"] == "active" for r in only)


def test_elss_lots_unlock_three_years_after_purchase(partner):
    data = get(partner, "/api/reports/maturity")
    rows, today = data["elss"]["rows"], date.today()
    assert rows
    for r in rows:
        buy, unlock = date.fromisoformat(r["buy_date"]), date.fromisoformat(r["unlock_date"])
        assert (unlock.year, unlock.month) == (buy.year + 3, buy.month)
        assert r["locked"] == (unlock > today)
    assert near(sum(r["value"] for r in rows if r["locked"]), data["elss"]["locked_value"], 0.01)
    assert near(sum(r["value"] for r in rows if not r["locked"]), data["elss"]["free_value"], 0.01)
    elss = [h for h in get(partner, "/api/portfolio/holdings") if h["is_elss"]]
    assert near(data["elss"]["total_value"], sum(h["value"] for h in elss))
    soon = get(partner, "/api/reports/maturity", days=90)["elss"]["rows"]
    assert all(r["locked"] and date.fromisoformat(r["unlock_date"]) <= today + timedelta(days=90) for r in soon)
    assert len(soon) < len(rows)


def test_capital_gain_rows_add_up_to_the_summary(partner):
    current = get(partner, "/api/reports/capital-gains")
    assert len(current["years"]) == 5 and current["fy"] == current["years"][0]
    checked = 0
    for fy in current["years"]:
        data = get(partner, "/api/reports/capital-gains", fy=fy)
        rows, s = data["rows"], data["summary"]
        for r in rows:
            assert data["start"] <= r["sell_date"] <= data["end"] and r["buy_date"] <= r["sell_date"]
        for asset in ("equity", "other"):
            for term in ("short", "long"):
                part = sum(r["gain"] for r in rows if r["asset"] == asset and r["term"] == term)
                assert near(part, s[f"{asset}_{term}"], 0.01)
        assert near(sum(r["gain"] for r in rows), s["gain"], 0.01)
        assert near(s["short"] + s["long"], s["gain"], 0.01)
        assert near(sum(r["proceeds"] for r in rows) - sum(r["cost"] for r in rows), s["gain"], 0.01)
        assert near(sum(c["gain"] for c in data["by_client"]), s["gain"], 0.01)
        checked += len(rows)
    assert checked
    assert partner.get("/api/reports/capital-gains", params={"fy": "nonsense"}).status_code == 422


def test_all_years_of_realised_gain_match_the_book(partner):
    """Rows of every financial year since the first sale add up to the summary's realised gain."""
    years = get(partner, "/api/reports/capital-gains")["years"]
    first = int(years[0][:4])
    total = sum(get(partner, "/api/reports/capital-gains", fy=f"{y}-{str(y + 1)[2:]}")["summary"]["gain"]
                for y in range(first - 14, first + 1))
    assert near(total, get(partner, "/api/portfolio/summary")["realised_gain"], 5)


def test_notional_gains_cover_the_whole_open_book(partner):
    data = get(partner, "/api/reports/notional-gains")
    summary = get(partner, "/api/portfolio/summary")
    s = data["summary"]
    assert near(s["value"], summary["value"]) and near(s["cost"], summary["cost"])
    assert near(sum(r["gain"] for r in data["rows"]), s["gain"], 0.01)
    assert near(s["short"] + s["long"], s["gain"], 0.01)
    assert {r["term"] for r in data["rows"]} <= {"short", "long"}


def test_net_worth_of_a_family_is_the_sum_of_its_members(partner, family):
    mine, _ = family
    head = min(mine)
    fam_id = get(partner, f"/api/clients/{head}")["family_id"]
    whole = get(partner, "/api/reports/net-worth", family_id=fam_id)
    parts = [get(partner, "/api/reports/net-worth", client_id=cid) for cid in sorted(mine)]
    for key in ("mf_total", "other_assets_total", "liabilities_total", "net_worth"):
        assert near(whole[key], sum(p[key] for p in parts), 0.05), key
    assert near(whole["net_worth"], whole["assets_total"] - whole["liabilities_total"], 0.01)
    assert near(sum(m["value"] for m in whole["asset_mix"]), whole["assets_total"], 0.05)
    assert near(whole["mf_total"], get(partner, "/api/portfolio/summary", family_id=fam_id)["value"], 0.01)
    declared = [a for cid in sorted(mine) for a in get(partner, f"/api/clients/{cid}/assets")]
    assert len(declared) == len(whole["assets"]) + len(whole["liabilities"])


def test_aum_breakup_tabs_each_add_up_to_total_aum(partner):
    data = get(partner, "/api/business/aum-breakup")
    assert data["total"] == get(partner, "/api/portfolio/summary")["value"]
    for tab in ("amc", "scheme", "client", "family", "category", "arn"):
        rows = data[tab]
        assert rows, tab
        assert near(sum(r["aum"] for r in rows), data["total"]), tab
        assert near(sum(r["share"] for r in rows), 100, 0.5), tab
    assert sum(r["holdings"] for r in data["scheme"]) == len(get(partner, "/api/portfolio/holdings"))


def test_arn_filter_splits_the_firm(partner):
    arns = get(partner, "/api/arns")
    total = get(partner, "/api/business/summary")
    parts = [get(partner, "/api/business/summary", arn_id=a["id"]) for a in arns]
    if all(r["name"] != "No ARN" for r in get(partner, "/api/business/aum-breakup")["arn"]):
        assert near(sum(p["aum"] for p in parts), total["aum"])
    brok = get(partner, "/api/business/brokerage")
    by_arn = {r["id"]: r["amount"] for r in brok["by_arn"]}
    for a in arns:
        assert near(get(partner, "/api/business/brokerage", arn_id=a["id"])["total"], by_arn.get(a["id"], 0), 0.01)


def test_aum_growth_has_24_months_and_flows_that_match_statistics(partner):
    growth = get(partner, "/api/business/aum-growth")
    points = growth["points"]
    assert len(points) == 24 and points[-1]["date"] == date.today().isoformat()
    assert near(growth["mom"]["change"], points[-1]["aum"] - points[-2]["aum"], 0.01)
    assert near(growth["yoy"]["change"], points[-1]["aum"] - points[-13]["aum"], 0.01)
    stats = get(partner, "/api/business/statistics")["rows"]
    assert len(stats) == 12
    for row in stats:
        assert near(row["net"], row["gross"] - row["redemption"], 0.01)
        assert near(row["gross"], row["purchase"] + row["sip"], 0.01)
    # a closed month: last month's net sales are the same on both pages
    assert near(stats[-2]["net"], points[-2]["net"], 0.01)
    summary = get(partner, "/api/business/summary")
    assert near(summary["month"]["net"], stats[-1]["net"], 0.01)
    fy_rows = [r for r in stats if r["month"] >= summary["fy_start"]]
    if stats[0]["month"] <= summary["fy_start"]:
        assert near(summary["fy_to_date"]["net"], sum(r["net"] for r in fy_rows), 0.05)


def test_brokerage_tables_add_up_and_respect_the_month_range(partner):
    data = get(partner, "/api/business/brokerage")
    assert data["months"] == len(data["monthly"]) > 0
    for key in ("monthly", "by_amc", "by_scheme", "by_client", "by_arn"):
        assert near(sum(r["amount"] for r in data[key]), data["total"], 0.05), key
    assert 0 < data["yield"] < 3
    last = data["last_month"]
    one = get(partner, "/api/business/brokerage", start=last, end=last)
    assert one["months"] == 1 and near(one["total"], data["monthly"][-1]["amount"], 0.01)
    assert near(one["average_aum"], data["monthly"][-1]["aum"], 0.01)


def test_opportunity_lists_count_their_rows(partner):
    data = get(partner, "/api/reports/opportunities")
    keys = [b["key"] for b in data["lists"]]
    assert keys == ["no_sip", "sip_ending", "sip_ceased", "elss_unlock", "big_redemption", "kyc_pending",
                    "no_login", "idle_money", "no_goal"]
    for b in data["lists"]:
        assert b["count"] == len(b["rows"]) and all(r["client_id"] for r in b["rows"])
    lists = {b["key"]: b["rows"] for b in data["lists"]}
    live = {r["client_id"] for r in get(partner, "/api/portfolio/sips", kind="SIP", status="active")}
    assert not live & {r["client_id"] for r in lists["no_sip"]}
    assert len(live) + len(lists["no_sip"]) == len(get(partner, "/api/clients/lookup"))
    assert all(r["debt_value"] > 200000 for r in lists["idle_money"])
    assert all(r["amount"] > 100000 for r in lists["big_redemption"])


def test_no_login_list_names_clients_without_an_investor_login(partner, investor):
    """Replaces the old 'not active on BSE or NSE' list: nothing fills those columns and nothing places orders."""
    lists = {b["key"]: b for b in get(partner, "/api/reports/opportunities")["lists"]}
    assert "not_online" not in lists
    rows = lists["no_login"]["rows"]
    me = get(investor, "/api/auth/me")["client_id"]
    assert me not in {r["client_id"] for r in rows}  # the demo investor signs in
    assert all("bse_status" not in r and "nse_status" not in r for r in rows)
    assert [r["aum"] for r in rows] == sorted((r["aum"] for r in rows), reverse=True)
    # the seeded firm has clients who never had a login; each row's state is the one the client page shows
    assert lists["no_login"]["count"] > 0 and any(r["login"] is None for r in rows)
    for r in [r for r in rows if r["login"]][:5] + rows[:3]:
        assert get(partner, f"/api/clients/{r['client_id']}")["portal_login_state"] == r["login"]


@pytest.fixture
def db_tx(monkeypatch):
    """A session inside one transaction that is rolled back: nothing made here stays in the demo database."""
    monkeypatch.setattr(nav_lookup, "request_backfill", lambda db, ids, reason="": None)
    connection = engine.connect()
    outer = connection.begin()
    session = Session(bind=connection, join_transaction_mode="create_savepoint", expire_on_commit=False)
    yield session
    session.close()
    outer.rollback()
    connection.close()


def test_no_login_lists_invited_and_switched_off_logins_but_not_used_ones(db_tx):
    db = db_tx
    firm = Firm(name="No login test firm")
    db.add(firm)
    db.flush()
    people = {k: Client(firm_id=firm.id, name=f"No Login Test {k}") for k in
              ("none", "invited", "off", "signed_in", "used_link")}
    db.add_all(people.values())
    db.flush()
    tag = secrets.token_hex(4)

    def login(key, **kw):
        u = User(firm_id=firm.id, email=f"nologin-{key}-{tag}@example.test", name=key, password_hash="x", role="client",
                 client_id=people[key].id, **kw)
        db.add(u)
        db.flush()
        return u

    login("invited")
    login("off", is_active=False, last_login=datetime.now(UTC))
    login("signed_in", last_login=datetime.now(UTC))
    used = login("used_link")
    now = datetime.now(UTC)
    db.add(EmailToken(token_hash=secrets.token_hex(32), purpose="invite", user_id=used.id, firm_id=firm.id,
                      email=used.email, expires_at=now + timedelta(days=1), used_at=now))
    db.flush()
    lists = {b["key"]: b for b in reports_router.business_opportunities(db, NS(firm_id=firm.id))["lists"]}
    got = {r["client"]: r["login"] for r in lists["no_login"]["rows"]}
    assert got == {"No Login Test none": None, "No Login Test invited": "invited", "No Login Test off": "off"}
    assert lists["no_login"]["count"] == 3
    hint = lists["no_login"]["hint"]
    assert "resend" in hint and "turn back on" in hint


def test_unexplained_lines_carry_the_isin_when_no_lot_of_the_scheme_was_sold(db_tx):
    """Every unit sold is unexplained: no realised row of the scheme exists, and the ISIN still reaches the files."""
    db = db_tx
    firm = Firm(name="Unexplained ISIN test firm")
    db.add(firm)
    db.flush()
    client = Client(firm_id=firm.id, name="Unexplained Test Investor", pan="ABCPU1234Q")
    db.add(client)
    db.flush()
    amc_id = db.scalar(select(Amc.id).order_by(Amc.id).limit(1))
    scheme = Scheme(amfi_code=990_800_000 + secrets.randbelow(90_000), amc_id=amc_id, name="Unexplained Test Fund - Growth",
                    category="Equity", sub_category="Large Cap Fund", isin="INF0UNEXPL01", nav=D(20), nav_date=date.today())
    db.add(scheme)
    db.flush()
    folio = Folio(client_id=client.id, amc_id=amc_id, folio_no="UNX-1", held_via="agent")
    db.add(folio)
    db.flush()
    db.add(Transaction(firm_id=firm.id, client_id=client.id, folio_id=folio.id, scheme_id=scheme.id,
                       date=date(2025, 9, 1), type="redemption", units=D(100), nav=D(20), amount=D(2000), source="manual"))
    db.flush()
    scope = Scope(firm.id, [client.id], None, "all")
    viewer = NS(role="partner", client_id=None)
    data = reports_router.capital_gains(db, scope, fy="2025-26")
    assert data["rows"] == [] and [g["isin"] for g in data["data_gaps"]] == ["INF0UNEXPL01"]
    (line,) = list(csv.DictReader(io.StringIO(reports_router.tax_package_csv(db, scope, viewer, fy="2025-26").body.decode())))
    assert line["Section"] == reports_router.UNEXPLAINED_SECTION and line["ISIN"] == "INF0UNEXPL01"
    assert float(line["Units"]) == 100 and float(line["Sale value"]) == 2000


# ---------------------------------------------------------------- tax reports (P34)

def test_investor_net_worth_equals_wealth(investor):
    """An investor's own login counts every fund they hold, as /wealth does."""
    me = get(investor, "/api/auth/me")["client_id"]
    for params in ({}, {"client_id": me}):
        report, wealth = get(investor, "/api/reports/net-worth", **params), get(investor, "/api/wealth", **params)
        assert report["held"] == "all"
        assert near(report["net_worth"], wealth["net_worth"], 0.01)
        assert near(report["mf_total"], wealth["mutual_funds"]["value"], 0.01)
        assert near(report["liabilities_total"], wealth["liabilities"], 0.01)


def test_office_can_ask_net_worth_for_everything_held(partner, investor):
    me = get(investor, "/api/auth/me")["client_id"]
    everything = get(partner, "/api/reports/net-worth", client_id=me, held="all")
    assert near(everything["net_worth"], get(partner, "/api/wealth", client_id=me)["net_worth"], 0.01)
    assert get(partner, "/api/reports/net-worth", client_id=me)["held"] == "agent"


def test_investor_sip_report_values_every_fund(investor):
    rows = get(investor, "/api/reports/sips")
    holdings = get(investor, "/api/portfolio/holdings")  # an investor's holdings default to held=all too
    value = {(h["folio_no"], h["scheme"]): h["value"] for h in holdings}
    for r in rows:
        if r["folio_no"] and (r["folio_no"], r["scheme"]) in value:
            assert near(r["value"], value[(r["folio_no"], r["scheme"])], 0.01)


def test_capital_gains_keep_the_not_tax_advice_wording(partner):
    data = get(partner, "/api/reports/capital-gains")
    assert "not tax advice" in data["disclaimer"]
    assert "not tax advice" in get(partner, "/api/reports/notional-gains")["disclaimer"]


def test_taxable_split_and_schedules_agree_for_every_year(partner):
    for fy in get(partner, "/api/reports/capital-gains")["years"]:
        data = get(partner, "/api/reports/capital-gains", fy=fy)
        rows, cg = data["rows"], data["schedule_cg"]
        assert near(sum(r["taxable_gain"] for r in rows), data["taxable"]["gain"], 0.01)
        assert near(sum(x["taxable_gain"] for x in cg["lines"] if x["line"] != "ltcg_exempt"),
                    cg["short_term"] + cg["long_term"], 0.01)
        assert near(sum(x["gain"] for x in cg["lines"]), data["summary"]["gain"], 0.01)
        s112_rows = data["schedule_112a"]
        assert near(sum(r["taxable_gain"] for r in s112_rows), cg["ltcg_112a"], 0.01)
        # the utility's columns are whole rupees: at most a rupee a row away from the lot-by-lot gain
        assert near(sum(r["balance"] for r in s112_rows), cg["ltcg_112a"], len(s112_rows) + 0.01)
        for r in rows:
            assert r["taxable_gain"] <= r["gain"] + 0.01  # grandfathering and indexation only ever lower a gain
        s112 = get(partner, "/api/reports/schedule-112a", fy=fy)
        with_1b = int(fy[:4]) >= 2024  # column 1b (sold before or from 23 Jul 2024) from AY 2025-26
        assert s112["columns"][0] == "Share/Unit acquired(1a)" and len(s112["columns"]) == (15 if with_1b else 14)
        assert (s112["columns"][1] == "Share/Unit Transferred(1b)") == with_1b
        assert near(sum(r["balance"] for r in s112["rows"]), cg["ltcg_112a"], len(s112["rows"]) + 0.01)


def test_schedule_112a_csv_and_tax_package_are_for_one_investor(partner, investor, family):
    mine, outsider = family
    assert partner.get("/api/reports/schedule-112a.csv").status_code == 422
    assert partner.get("/api/reports/tax-package").status_code == 422
    me = get(investor, "/api/auth/me")["client_id"]
    r = investor.get("/api/reports/schedule-112a.csv", params={"client_id": me})
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/csv")
    assert r.text.splitlines()[0].startswith(
        "Share/Unit acquired(1a),Share/Unit Transferred(1b),ISIN Code(2),Name of the Share/Unit(3)")
    pkg = get(investor, "/api/reports/tax-package", client_id=me)
    assert pkg["client"]["id"] == me and pkg["held"] == "all" and "not tax advice" in pkg["disclaimer"]
    x = investor.get("/api/reports/tax-package.xlsx", params={"client_id": me})
    assert x.status_code == 200 and x.content[:2] == b"PK"
    c = investor.get("/api/reports/tax-package.csv", params={"client_id": me})
    assert c.status_code == 200 and c.text.splitlines()[0].startswith("Investor,PAN,Scheme,ISIN")
    for path in ("/api/reports/tax-package", "/api/reports/tax-package.xlsx", "/api/reports/schedule-112a.csv"):
        assert investor.get(path, params={"client_id": outsider}).status_code == 404
    assert client_ids(get(investor, "/api/reports/schedule-112a")) <= mine
    assert partner.get("/api/reports/schedule-112a", params={"fy": "2025-27"}).status_code == 422
