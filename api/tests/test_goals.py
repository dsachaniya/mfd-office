from datetime import date

import pytest

from app.services import goals as g

TODAY = date(2026, 1, 15)


# ---------------------------------------------------------------- the maths

def test_months_between_counts_whole_months_and_never_goes_negative():
    assert g.months_between(date(2026, 1, 15), date(2027, 1, 15)) == 12
    assert g.months_between(date(2026, 1, 15), date(2027, 1, 14)) == 11
    assert g.months_between(date(2026, 1, 31), date(2026, 3, 31)) == 2
    assert g.months_between(date(2026, 1, 15), date(2020, 1, 1)) == 0
    assert g.add_months(date(2026, 1, 31), 1) == date(2026, 2, 28)
    assert g.add_months(date(2026, 1, 15), -2) == date(2025, 11, 15)


def test_future_cost_inflates_once_a_year():
    assert g.future_cost(100_000, 10, 2) == pytest.approx(121_000)  # 1.1 x 1.1
    assert g.future_cost(100_000, 6, 10) == pytest.approx(179_084.77, abs=0.01)
    assert g.future_cost(100_000, 0, 10) == 100_000
    assert g.future_cost(100_000, 6, 0) == 100_000
    assert g.future_cost(100_000, 6, -3) == 100_000


def test_lump_sum_compounds_monthly():
    assert g.grow(1000, 12, 2) == pytest.approx(1020.10)  # 1000 x 1.01 x 1.01
    assert g.grow(1000, 12, 12) == pytest.approx(1126.83, abs=0.01)
    assert g.grow(1000, 0, 60) == 1000
    assert g.grow(1000, 12, 0) == 1000


def test_sip_future_value_pays_at_the_start_of_each_month():
    # two instalments of 1,000 at 1% a month: 1000 x 1.01^2 + 1000 x 1.01 = 2030.10
    assert g.sip_fv(1000, 12, 2) == pytest.approx(2030.10)
    assert g.sip_fv(1000, 12, 1) == pytest.approx(1010)
    # the textbook figure for 10,000 a month, 10 years, 12%
    assert g.sip_fv(10_000, 12, 120) == pytest.approx(2_323_390.76, abs=0.01)
    assert g.sip_fv(1000, 0, 24) == 24_000  # zero return: just the money put in
    assert g.sip_fv(1000, 12, 0) == 0
    assert g.sip_fv(0, 12, 24) == 0


def test_sip_that_stops_early_is_left_to_grow():
    # one instalment of 1,000 now, then nothing: 1000 x 1.01^3
    assert g.sip_fv_until(1000, 12, 3, 1) == pytest.approx(1030.301)
    assert g.sip_fv_until(1000, 12, 3, None) == g.sip_fv(1000, 12, 3)
    assert g.sip_fv_until(1000, 12, 3, 99) == g.sip_fv(1000, 12, 3)
    assert g.sip_fv_until(1000, 12, 3, 0) == 0


@pytest.mark.parametrize("target,rate,months", [(1_000_000, 12, 120), (5_000_000, 9.5, 37), (250_000, 0, 18), (10_000, 15, 1)])
def test_required_sip_and_lumpsum_round_trip(target, rate, months):
    sip = g.required_sip(target, rate, months)
    assert g.sip_fv(sip, rate, months) == pytest.approx(target, abs=1)
    lump = g.required_lumpsum(target, rate, months)
    assert g.grow(lump, rate, months) == pytest.approx(target, abs=1)


def test_required_sip_edges():
    assert g.required_sip(0, 12, 120) == 0
    assert g.required_sip(-5, 12, 120) == 0
    assert g.required_sip(1000, 12, 0) is None  # no month left to invest in
    assert g.required_sip(24_000, 0, 24) == 1000
    assert g.required_lumpsum(1000, 12, 0) == 1000
    assert g.required_lumpsum(0, 12, 10) == 0


def test_analysis_of_a_goal_that_is_behind():
    # 10 lakh today, 10 years, 6% inflation, 12% return, 2 lakh held, 5,000 a month running
    a = g.analyse(1_000_000, date(2036, 1, 15), 6, 12, 200_000, [(5000, None)], TODAY)
    assert a["months_to_go"] == 120 and a["years_to_go"] == 10
    assert a["future_cost"] == pytest.approx(1_790_847.70, abs=0.01)
    assert a["corpus_projected"] == pytest.approx(200_000 * 1.01**120, abs=0.01)  # 6,60,077.38
    assert a["sip_projected"] == pytest.approx(1_161_695.38, abs=0.01)  # half the 10,000 figure
    assert a["projected"] == pytest.approx(a["corpus_projected"] + a["sip_projected"], abs=0.01)
    assert a["projected"] > a["future_cost"] and a["status"] == "on_track"
    assert a["shortfall"] == 0 and a["additional_sip"] == 0 and a["lumpsum_needed"] == 0
    assert a["surplus"] == pytest.approx(a["projected"] - a["future_cost"], abs=0.01)

    b = g.analyse(1_000_000, date(2036, 1, 15), 6, 12, 200_000, [(2000, None)], TODAY)
    assert b["status"] == "behind"
    assert b["shortfall"] == pytest.approx(b["future_cost"] - b["projected"], abs=0.01)
    assert b["funded_pct"] == pytest.approx(b["projected"] / b["future_cost"] * 100, abs=0.01)
    # paying the extra SIP, or the lump sum, closes the gap to the rupee
    assert b["projected"] + g.sip_fv(b["additional_sip"], 12, 120) == pytest.approx(b["future_cost"], abs=2)
    assert b["projected"] + g.grow(b["lumpsum_needed"], 12, 120) == pytest.approx(b["future_cost"], abs=2)
    # with SIPs that run to the end, what is needed a month = what runs + the extra
    assert b["required_monthly"] == pytest.approx(b["sip_monthly"] + b["additional_sip"], abs=0.02)


def test_analysis_projection_starts_today_and_ends_on_the_cost():
    a = g.analyse(1_000_000, date(2031, 7, 15), 6, 12, 200_000, [(2000, None)], TODAY)
    p = a["projection"]
    assert [x["month"] for x in p] == [0, 12, 24, 36, 48, 60, 66]
    assert p[0]["projected"] == 200_000 and p[0]["required"] == 200_000
    assert p[-1]["projected"] == a["projected"]
    assert p[-1]["required"] == a["future_cost"] == p[0]["target"]
    assert p[-1]["date"] == date(2031, 7, 15)
    assert all(x["required"] >= x["projected"] for x in p)  # behind all the way
    # the path just before the end is one month of growth and one instalment short of the cost
    assert g.grow(200_000, 12, 66) + g.sip_fv(a["required_monthly"], 12, 66) == pytest.approx(a["future_cost"], abs=1)


def test_analysis_when_already_achieved_or_overdue_or_flat():
    done = g.analyse(100_000, date(2028, 1, 15), 5, 10, 500_000, [], TODAY)
    assert done["status"] == "achieved" and done["shortfall"] == 0 and done["additional_sip"] == 0
    assert done["projection"][0]["required"] < done["projection"][0]["projected"]

    late = g.analyse(100_000, date(2020, 1, 1), 6, 12, 40_000, [(5000, None)], TODAY)
    assert late["months_to_go"] == 0 and late["overdue"] is True
    assert late["future_cost"] == 100_000 and late["projected"] == 40_000  # no time left: nothing compounds
    assert late["status"] == "behind" and late["shortfall"] == 60_000
    assert late["additional_sip"] is None and late["required_monthly"] is None and late["lumpsum_needed"] == 60_000
    assert late["projection"] == [{"date": TODAY, "month": 0, "required": 100_000, "projected": 40_000, "target": 100_000}]

    flat = g.analyse(120_000, date(2027, 1, 15), 0, 0, 0, [(4000, None)], TODAY)  # zero rates
    assert flat["future_cost"] == 120_000 and flat["projected"] == 48_000
    assert flat["additional_sip"] == 6000 and flat["lumpsum_needed"] == 72_000 and flat["required_monthly"] == 10_000

    nothing = g.analyse(0, date(2027, 1, 15), 6, 12, 0, [], TODAY)  # a zero cost must not divide by zero
    assert nothing["funded_pct"] == 100 and nothing["status"] == "achieved"


def test_sip_ending_before_the_goal_counts_only_the_instalments_left():
    a = g.analyse(1_000_000, date(2027, 1, 15), 0, 12, 0, [(1000, 3)], TODAY)
    assert a["sip_monthly"] == 1000
    assert a["sip_projected"] == pytest.approx(g.sip_fv(1000, 12, 3) * 1.01**9, abs=0.01)


def test_monthly_buckets():
    rows = g.monthly_buckets([(date(2026, 1, 5), 1000), (date(2026, 1, 20), 500), (date(2025, 2, 28), 700),
                              (date(2025, 1, 31), 999)], TODAY, 12)
    assert len(rows) == 12
    assert rows[0] == {"month": date(2025, 2, 1), "actual": 700}
    assert rows[-1] == {"month": date(2026, 1, 1), "actual": 1500}
    assert sum(r["actual"] for r in rows) == 2200  # January 2025 is outside the window


# ---------------------------------------------------------------- the API (seeded dev database)

def _goal(client, client_id, **over):
    body = {"client_id": client_id, "kind": "car", "name": "pytest goal", "present_cost": 1_000_000,
            "target_date": f"{date.today().year + 5}-06-30", "inflation": 6, "expected_return": 10, **over}
    r = client.post("/api/goals", json=body)
    assert r.status_code == 201, r.text
    return r.json()


@pytest.fixture
def cleanup(partner):
    made: list[int] = []
    yield made
    for goal_id in made:
        partner.delete(f"/api/goals/{goal_id}")


@pytest.fixture(scope="module")
def own(investor):
    """The investor's own client id and family."""
    me = investor.get("/api/auth/me").json()
    return investor.get(f"/api/clients/{me['client_id']}").json()


@pytest.fixture(scope="module")
def outsider(partner, own):
    """A seeded goal and a holding of some other family."""
    goal = next(x for x in partner.get("/api/goals").json() if x["family_id"] != own["family_id"])
    holding = partner.get("/api/portfolio/holdings", params={"client_id": goal["client_id"]}).json()[0]
    return {"goal": goal, "holding": holding}


def test_goal_crud_round_trip(partner, own, cleanup):
    made = _goal(partner, own["id"])
    cleanup.append(made["id"])
    assert made["client"] == own["name"] and made["status"] == "active" and made["mappings"] == []
    a = made["analysis"]
    assert a["current_value"] == 0 and a["status"] == "behind" and a["funded_pct"] == 0
    assert a["future_cost"] == pytest.approx(1_000_000 * 1.06 ** (a["months_to_go"] / 12), abs=0.01)
    assert a["shortfall"] == a["future_cost"]
    assert a["projection"][-1]["required"] == a["future_cost"]

    r = partner.patch(f"/api/goals/{made['id']}", json={"present_cost": 2_000_000, "inflation": 0, "priority": "High"})
    assert r.status_code == 200
    assert r.json()["analysis"]["future_cost"] == 2_000_000 and r.json()["priority"] == "High"
    assert r.json()["name"] == "pytest goal"  # untouched fields stay

    assert any(x["id"] == made["id"] for x in partner.get("/api/goals", params={"client_id": own["id"]}).json())
    assert partner.get(f"/api/goals/{made['id']}").json()["present_cost"] == 2_000_000

    assert partner.delete(f"/api/goals/{made['id']}").status_code == 204
    assert partner.get(f"/api/goals/{made['id']}").status_code == 404
    cleanup.clear()


def test_goal_input_is_validated(partner, own):
    for bad in ({"kind": "yacht"}, {"present_cost": 0}, {"inflation": -1}, {"expected_return": 400}, {"client_id": 999_999_999}):
        body = {"client_id": own["id"], "kind": "car", "name": "pytest bad", "present_cost": 1000, "target_date": "2030-01-01", **bad}
        assert partner.post("/api/goals", json=body).status_code in (404, 422), bad


def test_mapping_adds_value_and_cannot_pass_100_percent(partner, own, cleanup):
    goal = _goal(partner, own["id"])
    cleanup.append(goal["id"])
    options = partner.get(f"/api/goals/{goal['id']}/mappable").json()
    assert options and all(o["client_id"] in {m["id"] for m in own["family_members"]} for o in options)
    h = next(o for o in options if o["free_pct"] == 100)

    r = partner.post(f"/api/goals/{goal['id']}/mappings", json={"folio_id": h["folio_id"], "scheme_id": h["scheme_id"], "allocation_pct": 60})
    assert r.status_code == 201, r.text
    mapped = r.json()
    assert mapped["analysis"]["current_value"] == pytest.approx(h["value"] * 0.6, abs=0.01)
    assert mapped["mappings"][0]["allocated_value"] == mapped["analysis"]["current_value"]
    mapping_id = mapped["mappings"][0]["id"]

    # the same holding twice in one goal
    again = partner.post(f"/api/goals/{goal['id']}/mappings", json={"folio_id": h["folio_id"], "scheme_id": h["scheme_id"], "allocation_pct": 10})
    assert again.status_code == 409

    # a second goal may take the 40% left, not 41%
    other = _goal(partner, own["id"], name="pytest goal 2")
    cleanup.append(other["id"])
    body = {"folio_id": h["folio_id"], "scheme_id": h["scheme_id"], "allocation_pct": 41}
    over = partner.post(f"/api/goals/{other['id']}/mappings", json=body)
    assert over.status_code == 400 and "40%" in over.json()["detail"]
    assert partner.post(f"/api/goals/{other['id']}/mappings", json={**body, "allocation_pct": 40}).status_code == 201
    left = next(o for o in partner.get(f"/api/goals/{goal['id']}/mappable").json() if o["mapping_id"] == mapping_id)
    assert left["used_elsewhere_pct"] == 40 and left["free_pct"] == 60 and left["allocation_pct"] == 60

    # raising the first one past what is free is refused too; within it is fine
    assert partner.patch(f"/api/goals/{goal['id']}/mappings/{mapping_id}", json={"allocation_pct": 61}).status_code == 400
    assert partner.patch(f"/api/goals/{goal['id']}/mappings/{mapping_id}", json={"allocation_pct": 50}).status_code == 200
    assert partner.post(f"/api/goals/{goal['id']}/mappings", json={"folio_id": h["folio_id"], "scheme_id": h["scheme_id"], "allocation_pct": 101}).status_code == 422

    gone = partner.delete(f"/api/goals/{goal['id']}/mappings/{mapping_id}")
    assert gone.status_code == 200 and gone.json()["mappings"] == [] and gone.json()["analysis"]["current_value"] == 0


def test_mapping_another_familys_holding_is_refused(partner, investor, own, outsider, cleanup):
    goal = _goal(partner, own["id"])
    cleanup.append(goal["id"])
    h = outsider["holding"]
    body = {"folio_id": h["folio_id"], "scheme_id": h["scheme_id"], "allocation_pct": 10}
    for who in (partner, investor):
        r = who.post(f"/api/goals/{goal['id']}/mappings", json=body)
        assert r.status_code == 400 and "family" in r.json()["detail"]
    # a scheme that is not held in the folio
    mine = partner.get(f"/api/goals/{goal['id']}/mappable").json()[0]
    assert partner.post(f"/api/goals/{goal['id']}/mappings", json={"folio_id": mine["folio_id"], "scheme_id": 999_999_999}).status_code == 400


def test_investor_is_confined_to_own_family(investor, own, outsider, cleanup):
    family = {m["id"] for m in own["family_members"]}
    listed = investor.get("/api/goals").json()
    assert listed and all(x["client_id"] in family for x in listed)

    theirs = outsider["goal"]
    assert investor.get(f"/api/goals/{theirs['id']}").status_code == 404
    assert investor.patch(f"/api/goals/{theirs['id']}", json={"name": "hijacked"}).status_code == 404
    assert investor.get(f"/api/goals/{theirs['id']}/tracker").status_code == 404
    assert investor.get(f"/api/goals/{theirs['id']}/mappable").status_code == 404
    assert investor.post(f"/api/goals/{theirs['id']}/mappings", json={"folio_id": 1, "scheme_id": 1}).status_code == 404
    assert investor.get("/api/goals", params={"client_id": theirs["client_id"]}).status_code == 404
    assert investor.get("/api/goals/report", params={"client_id": theirs["client_id"]}).status_code == 404
    assert investor.post("/api/goals", json={"client_id": theirs["client_id"], "kind": "car", "name": "pytest x",
                                             "present_cost": 1000, "target_date": "2030-01-01"}).status_code == 404

    # their own: create and edit, but only the office deletes
    made = _goal(investor, own["id"], name="pytest investor goal")
    cleanup.append(made["id"])
    assert investor.patch(f"/api/goals/{made['id']}", json={"name": "pytest renamed"}).json()["name"] == "pytest renamed"
    assert investor.delete(f"/api/goals/{made['id']}").status_code == 403


def test_tracker_shape_and_totals(partner):
    goal = next(x for x in partner.get("/api/goals").json() if x["mappings"])
    t = partner.get(f"/api/goals/{goal['id']}/tracker").json()
    assert len(t["months"]) == 12
    assert t["months"][-1]["month"] == date.today().replace(day=1).isoformat()
    assert t["total_actual"] == pytest.approx(sum(m["actual"] for m in t["months"]), abs=0.01)
    assert t["running_monthly"] == goal["analysis"]["sip_monthly"]
    assert t["required_monthly"] == goal["analysis"]["required_monthly"]
    # the 12 months add up to the purchases and SIPs the transactions report shows for those holdings
    start = t["months"][0]["month"]
    expected = 0.0
    for m in goal["mappings"]:
        txns = partner.get("/api/portfolio/transactions", params={"client_id": m["client_id"], "scheme_id": m["scheme_id"], "start": start}).json()
        expected += sum(x["amount"] for x in txns if x["type"] in ("purchase", "sip") and x["folio_no"] == m["folio_no"]) * m["allocation_pct"] / 100
    assert t["total_actual"] == pytest.approx(expected, abs=0.05)


def test_mapped_value_matches_the_holdings_report(partner):
    goal = next(x for x in partner.get("/api/goals").json() if x["mappings"])
    held = partner.get("/api/portfolio/holdings", params={"family_id": goal["family_id"], "held": "all"}).json()
    by_key = {(h["folio_id"], h["scheme_id"]): h["value"] for h in held}
    for m in goal["mappings"]:
        assert m["value"] == by_key.get((m["folio_id"], m["scheme_id"]), 0)
    assert goal["analysis"]["current_value"] == pytest.approx(sum(m["allocated_value"] for m in goal["mappings"]), abs=0.01)


def test_dashboard_shape_and_totals(partner, investor, own):
    d = partner.get("/api/goals/dashboard").json()
    goals = [x for x in partner.get("/api/goals").json() if x["status"] != "dropped"]
    assert d["goals"] == len(goals) > 0
    assert sum(d["by_status"].values()) == len(partner.get("/api/goals").json())
    assert set(d["by_status"]) == {"achieved", "on_track", "behind", "dropped"}
    assert d["future_cost"] == pytest.approx(sum(x["analysis"]["future_cost"] for x in goals), abs=0.05)
    assert d["funded_today"] == pytest.approx(sum(x["analysis"]["current_value"] for x in goals), abs=0.05)
    assert 0 <= d["avg_funded_pct"] <= 100
    assert len(d["behind"]) == d["by_status"]["behind"]
    assert [x["shortfall"] for x in d["behind"]] == sorted((x["shortfall"] for x in d["behind"]), reverse=True)
    assert all(x["months_to_go"] <= 36 for x in d["due_soon"])
    assert sum(k["goals"] for k in d["by_kind"]) == d["goals"]
    owners = {x["client_id"] for x in goals}
    assert d["clients_without_goal"] and all(c["client_id"] not in owners and c["value"] > 0 for c in d["clients_without_goal"])

    mine = investor.get("/api/goals/dashboard").json()
    assert mine["goals"] == len(investor.get("/api/goals").json())
    family = {m["id"] for m in own["family_members"]}
    assert all(c["client_id"] in family for c in mine["clients_without_goal"])


def test_report_for_a_client_and_a_family(partner, investor, own):
    assert partner.get("/api/goals/report").status_code == 400  # the office must name someone
    r = partner.get("/api/goals/report", params={"client_id": own["id"]}).json()
    assert r["scope"] == "client" and r["client"] == own["name"] and r["goals"]
    assert all(x["client_id"] == own["id"] and "projection" in x["analysis"] for x in r["goals"])
    assert r["totals"]["future_cost"] == pytest.approx(sum(x["analysis"]["future_cost"] for x in r["goals"]), abs=0.05)
    fam = partner.get("/api/goals/report", params={"family_id": own["family_id"]}).json()
    assert fam["scope"] == "family" and fam["title"] == own["family"] and len(fam["goals"]) >= len(r["goals"])
    assert investor.get("/api/goals/report").json()["totals"] == fam["totals"]


# ---------------------------------------------------------------- planning parity (P27)

def test_stepup_sip_offered_to_close_a_shortfall():
    b = g.analyse(1_000_000, date(2036, 1, 15), 6, 12, 200_000, [(2000, None)], TODAY)
    assert b["stepup_pct"] == 10
    assert b["additional_stepup_sip"] < b["additional_sip"]  # starts lower, rises 10% a year
    assert g.sip_stepup_fv(b["additional_stepup_sip"], 12, 120, 10) == pytest.approx(b["shortfall"], abs=2)


def test_other_assets_grow_at_their_own_return():
    # 2 lakh of funds at 12% and a 1 lakh fixed deposit at 7%, 10 years, nothing running
    a = g.analyse(1_000_000, date(2036, 1, 15), 6, 12, 200_000, [], TODAY, assets=[(100_000, 7)])
    assert a["current_value"] == 300_000 and a["funds_value"] == 200_000 and a["assets_value"] == 100_000
    assert a["assets_projected"] == pytest.approx(100_000 * (1 + 7 / 1200) ** 120, abs=0.01)
    assert a["corpus_projected"] == pytest.approx(200_000 * 1.01**120 + a["assets_projected"], abs=0.01)
    assert a["projection"][0]["projected"] == 300_000 and a["projection"][-1]["projected"] == a["projected"]
    assert a["projection"][-1]["required"] == a["future_cost"]
    done = g.analyse(100_000, date(2028, 1, 15), 5, 10, 0, [], TODAY, assets=[(150_000, 6)])
    assert done["status"] == "achieved"


def test_new_goal_kinds(partner, own, cleanup):
    for kind in ("vehicle", "vacation", "general"):
        made = _goal(partner, own["id"], kind=kind, name=f"pytest {kind}")
        cleanup.append(made["id"])
        assert made["kind"] == kind and made["asset_mappings"] == []


def test_goals_filter_by_client(partner, own):
    every = partner.get("/api/goals").json()
    mine = partner.get("/api/goals", params={"client_id": own["id"]}).json()
    assert mine and all(x["client_id"] == own["id"] for x in mine)
    assert len(mine) == sum(1 for x in every if x["client_id"] == own["id"]) < len(every)
    d = partner.get("/api/goals/dashboard", params={"client_id": own["id"]}).json()
    assert d["goals"] == sum(1 for x in mine if x["status"] != "dropped")


def _external(partner, own):
    held = partner.get("/api/portfolio/holdings", params={"family_id": own["family_id"], "held": "external"}).json()
    if not held:
        pytest.skip("the seeded family holds no fund elsewhere")
    return held[0]


def test_an_external_fund_can_be_mapped_to_a_goal(partner, own, cleanup):
    ext = _external(partner, own)
    goal = _goal(partner, own["id"])
    cleanup.append(goal["id"])
    options = partner.get(f"/api/goals/{goal['id']}/mappable").json()
    match = next(o for o in options if (o["folio_id"], o["scheme_id"]) == (ext["folio_id"], ext["scheme_id"]))
    assert match["held_via"] == "external"
    free = match["free_pct"]
    r = partner.post(f"/api/goals/{goal['id']}/mappings", json={"folio_id": ext["folio_id"], "scheme_id": ext["scheme_id"], "allocation_pct": free})
    assert r.status_code == 201, r.text
    row = r.json()["mappings"][0]
    assert row["held_via"] == "external" and row["value"] == ext["value"]
    assert r.json()["analysis"]["current_value"] == pytest.approx(ext["value"] * free / 100, abs=0.01)
    # it shows in the list and on the dashboard totals too
    listed = next(x for x in partner.get("/api/goals", params={"client_id": own["id"]}).json() if x["id"] == goal["id"])
    assert listed["analysis"]["current_value"] == r.json()["analysis"]["current_value"]


def test_other_assets_mapped_by_percent(partner, investor, own, outsider, cleanup):
    goal = _goal(partner, own["id"])
    cleanup.append(goal["id"])
    made = partner.post(f"/api/clients/{own['id']}/assets", json={"kind": "asset", "category": "Fixed deposit", "name": "pytest FD",
                                                                   "value": 200_000}).json()
    loan = partner.post(f"/api/clients/{own['id']}/assets", json={"kind": "liability", "category": "Loan", "name": "pytest loan",
                                                                   "value": 50_000}).json()
    try:
        options = partner.get(f"/api/goals/{goal['id']}/mappable-assets").json()
        assert any(o["other_asset_id"] == made["id"] and o["free_pct"] == 100 for o in options)
        assert all(o["other_asset_id"] != loan["id"] for o in options)  # loans are not assets
        family = {m["id"] for m in own["family_members"]}
        assert all(o["client_id"] in family for o in options)

        r = partner.post(f"/api/goals/{goal['id']}/assets", json={"other_asset_id": made["id"], "allocation_pct": 60, "expected_return": 7})
        assert r.status_code == 201, r.text
        body = r.json()
        am = body["asset_mappings"][0]
        assert am["allocated_value"] == 120_000 and am["expected_return"] == 7 and am["own_return"] is True
        a = body["analysis"]
        assert a["assets_value"] == 120_000 and a["current_value"] == 120_000
        assert a["assets_projected"] == pytest.approx(g.grow(120_000, 7, a["months_to_go"]), abs=0.01)

        assert partner.post(f"/api/goals/{goal['id']}/assets", json={"other_asset_id": made["id"]}).status_code == 409
        other = _goal(partner, own["id"], name="pytest goal 2")
        cleanup.append(other["id"])
        over = partner.post(f"/api/goals/{other['id']}/assets", json={"other_asset_id": made["id"], "allocation_pct": 41})
        assert over.status_code == 400 and "40%" in over.json()["detail"]
        assert partner.post(f"/api/goals/{other['id']}/assets", json={"other_asset_id": made["id"], "allocation_pct": 40}).status_code == 201
        assert partner.post(f"/api/goals/{goal['id']}/assets", json={"other_asset_id": loan["id"]}).status_code == 400

        # back to the goal's own return, then a smaller share
        r = partner.patch(f"/api/goals/{goal['id']}/assets/{am['id']}", json={"expected_return": None})
        assert r.json()["asset_mappings"][0]["expected_return"] == 10 and r.json()["asset_mappings"][0]["own_return"] is False
        assert partner.patch(f"/api/goals/{goal['id']}/assets/{am['id']}", json={"allocation_pct": 61}).status_code == 400
        assert partner.patch(f"/api/goals/{goal['id']}/assets/{am['id']}", json={"allocation_pct": 50}).json()["analysis"]["assets_value"] == 100_000

        # another family's asset, and another family's goal
        theirs = partner.get(f"/api/clients/{outsider['goal']['client_id']}/assets").json()
        theirs = [x for x in theirs if x["kind"] == "asset"]
        if theirs:
            refused = partner.post(f"/api/goals/{goal['id']}/assets", json={"other_asset_id": theirs[0]["id"]})
            assert refused.status_code == 400
        assert investor.get(f"/api/goals/{outsider['goal']['id']}/mappable-assets").status_code == 404

        gone = partner.delete(f"/api/goals/{goal['id']}/assets/{am['id']}")
        assert gone.status_code == 200 and gone.json()["asset_mappings"] == []
    finally:
        # deleting the asset takes its goal shares with it
        partner.delete(f"/api/clients/{own['id']}/assets/{made['id']}")
        partner.delete(f"/api/clients/{own['id']}/assets/{loan['id']}")
    assert partner.get(f"/api/goals/{cleanup[-1]}").json()["asset_mappings"] == []
