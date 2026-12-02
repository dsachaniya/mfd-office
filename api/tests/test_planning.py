"""Planning calculators checked against figures worked out by hand, and the saved retirement plans."""

import pytest

from app.services import goals as g
from app.services import planning as p

# twelve start-of-month instalments of 1 at 1% a month: (1.01^12 - 1) / 0.01 x 1.01
A12 = (1.01**12 - 1) / 0.01 * 1.01


# ---------------------------------------------------------------- SIP step-up

def test_stepup_sip_by_percent_matches_the_hand_figure():
    r = p.sip_stepup(1000, 2, 12, step_pct=10)
    # year one: 1,000 a month, then left to grow a year; year two: 1,100 a month
    assert r["value"] == pytest.approx(1000 * A12 * 1.01**12 + 1100 * A12, abs=0.01)  # 28,524.13
    assert r["value"] == pytest.approx(28_524.13, abs=0.01)
    assert r["invested"] == 12 * 1000 + 12 * 1100
    assert r["flat_value"] == pytest.approx(g.sip_fv(1000, 12, 24), abs=0.01)
    assert r["extra_from_stepup"] == pytest.approx(r["value"] - r["flat_value"], abs=0.02)
    assert r["last_instalment"] == 1100
    assert [x["year"] for x in r["series"]] == [0, 1, 2]
    assert r["series"][1]["value"] == pytest.approx(1000 * A12, abs=0.01)


def test_stepup_by_amount_and_no_stepup():
    r = p.sip_stepup(1000, 2, 0, step_pct=0, step_amount=500)
    assert r["value"] == 12 * 1000 + 12 * 1500 and r["invested"] == r["value"]
    flat = p.sip_stepup(10_000, 10, 12, step_pct=0)
    assert flat["value"] == pytest.approx(2_323_390.76, abs=0.01)  # the textbook 10-year figure
    assert flat["extra_from_stepup"] == pytest.approx(0, abs=0.01)
    assert g.sip_stepup_fv(1000, 12, 24, 10) == pytest.approx(p.sip_stepup(1000, 2, 12, 10)["value"], abs=0.01)


def test_required_stepup_sip_round_trips():
    first = g.required_stepup_sip(1_000_000, 12, 120, 10)
    assert g.sip_stepup_fv(first, 12, 120, 10) == pytest.approx(1_000_000, abs=0.5)
    assert first < g.required_sip(1_000_000, 12, 120)  # starts lower than a level SIP
    assert g.required_stepup_sip(0, 12, 120, 10) == 0 and g.required_stepup_sip(5, 12, 0, 10) is None


# ---------------------------------------------------------------- cost of delay

def test_cost_of_delaying_a_sip():
    r = p.sip_delay(5000, 10, 12, 12)
    assert r["value_now"] == pytest.approx(g.sip_fv(5000, 12, 120), abs=0.01)
    assert r["value_delayed"] == pytest.approx(g.sip_fv(5000, 12, 108), abs=0.01)
    assert r["cost_of_delay"] == pytest.approx(r["value_now"] - r["value_delayed"], abs=0.02)
    assert r["invested_delayed"] == 5000 * 108
    # the larger SIP, started a year late, still gets there
    assert g.sip_fv(r["catch_up_sip"], 12, 108) == pytest.approx(r["value_now"], abs=1)
    assert [x["delay_months"] for x in r["table"]] == [0, 6, 12, 24, 36, 60]
    assert r["table"][0]["cost"] == 0
    flat = p.sip_delay(1000, 2, 0, 6)  # zero return: the wait costs just the instalments missed
    assert flat["cost_of_delay"] == 6000 and flat["catch_up_sip"] == pytest.approx(24_000 / 18, abs=0.01)
    assert p.sip_delay(1000, 1, 12, 24)["catch_up_sip"] is None  # the wait uses the whole period


# ---------------------------------------------------------------- STP

def test_stp_moves_the_money_month_by_month():
    # 20,000 parked at 0%, 10,000 a month into a fund at 12%: 10,000 x 1.01^2 + 10,000 x 1.01
    r = p.stp(20_000, 10_000, 0, 12, 2 / 12)
    assert r["transfers"] == 2 and r["transferred"] == 20_000 and r["source_left"] == 0
    assert r["target_value"] == pytest.approx(20_301, abs=0.01)
    # same return on both sides: as if the whole sum had been there from day one
    same = p.stp(20_000, 10_000, 12, 12, 2 / 12)
    assert same["total"] == pytest.approx(20_000 * 1.01**2, abs=0.01) == same["all_in_target"]
    # transfers stop when the source is empty, the rest of the year the target just grows
    r = p.stp(120_000, 10_000, 0, 0, 2)
    assert r["transfers"] == 12 and r["target_value"] == 120_000 and r["series"][-1]["transferred"] == 120_000


# ---------------------------------------------------------------- SWP

def test_swp_depletion_at_zero_return():
    r = p.swp(100_000, 10_000, 0, 5)
    assert r["depleted_month"] == 10 and r["lasts_months"] == 10
    assert r["total_withdrawn"] == 100_000 and r["end_balance"] == 0


def test_swp_depletion_with_growth_matches_the_closed_form():
    # after n start-of-month withdrawals: B0 x 1.01^n - W x 1.01 x (1.01^n - 1) / 0.01
    left_after_10 = 100_000 * 1.01**10 - 10_000 * 1.01 * (1.01**10 - 1) / 0.01  # 4,793.87
    r = p.swp(100_000, 10_000, 12, 5)
    assert r["depleted_month"] == 11  # the eleventh withdrawal takes what is left
    assert r["total_withdrawn"] == pytest.approx(100_000 + 0 + left_after_10 + 10_000 * 10 - 100_000, abs=0.01)
    assert r["total_withdrawn"] == pytest.approx(104_793.87, abs=0.01)


def test_swp_with_a_yearly_increase():
    # 10,000 a month rising 10% a year at 0%: 1,20,000 + 1,32,000 + … uses 9,25,873.20 in six years,
    # leaving 74,126.80 for year seven at 17,715.61 a month: four full months and part of a fifth
    r = p.swp(1_000_000, 10_000, 0, 10, increase_pct=10)
    assert r["depleted_month"] == 72 + 5 and r["total_withdrawn"] == pytest.approx(1_000_000, abs=0.01)


def test_swp_sustainable_and_capital_safe_withdrawals():
    r = p.swp(1_200_000, 1_200_000 * 0.01 / 1.01, 12, 30)
    assert r["capital_safe_withdrawal"] == pytest.approx(1_200_000 * 0.01 / 1.01, abs=0.01)
    assert r["depleted_month"] is None and r["end_balance"] == pytest.approx(1_200_000, abs=0.01)
    s = p.swp(1_000_000, 0, 9, 15)
    used = p.swp(1_000_000, s["sustainable_withdrawal"], 9, 15)
    assert used["lasts_months"] == 180 and used["end_balance"] == pytest.approx(0, abs=1)
    assert s["sustainable_withdrawal"] == pytest.approx(1_000_000 / (g.sip_fv(1, 9, 180) / g.grow(1, 9, 180)), abs=0.01)


# ---------------------------------------------------------------- lump sum + SIP

def test_lumpsum_plus_sip():
    r = p.lumpsum_sip(100_000, 1000, 1, 12)
    assert r["value"] == pytest.approx(100_000 * 1.01**12 + 1000 * A12, abs=0.01)
    assert r["invested"] == 112_000 and r["series"][-1]["value"] == pytest.approx(r["value"], abs=0.01)


# ---------------------------------------------------------------- retirement

def test_retirement_corpus_hand_cases():
    # no inflation, no return: ten years of 10,000 a month
    r = p.retirement(60, 60, 70, 10_000, inflation=0, pre_return=0, post_return=0)
    assert r["corpus_needed"] == 1_200_000 and r["months_retired"] == 120
    # spending rising exactly as fast as the corpus earns: the corpus is just n months of spending
    infl = (1.01**12 - 1) * 100
    r = p.retirement(60, 60, 70, 10_000, inflation=infl, post_return=12)
    assert r["corpus_needed"] == pytest.approx(1_200_000, abs=0.01)
    # spending inflates yearly up to retirement; other income comes off the need
    r = p.retirement(58, 60, 70, 12_000, inflation=10, post_return=0, other_income=2_000)
    assert r["monthly_need_at_retirement"] == pytest.approx(12_100, abs=0.01)


def test_retirement_cash_flow_runs_to_zero_on_the_corpus_needed():
    need = p.retirement(60, 60, 85, 50_000, inflation=6, post_return=7)["corpus_needed"]
    r = p.retirement(60, 60, 85, 50_000, inflation=6, post_return=7, existing_corpus=need)
    assert r["gap"] == 0 and r["runs_out_at_age"] is None
    assert r["cash_flow"][-1]["age"] == 85 and r["cash_flow"][-1]["balance"] == pytest.approx(0, abs=1)
    assert all(row["phase"] == "retired" for row in r["cash_flow"]) and len(r["cash_flow"]) == 25
    short = p.retirement(60, 60, 85, 50_000, inflation=6, post_return=7, existing_corpus=need / 2)
    assert short["runs_out_at_age"] is not None and 60 < short["runs_out_at_age"] < 85


def test_retirement_saving_years_and_what_closes_the_gap():
    r = p.retirement(59, 60, 80, 40_000, monthly_sip=1000, pre_return=12, existing_corpus=50_000)
    assert r["projected_corpus"] == pytest.approx(50_000 * 1.01**12 + 1000 * A12, abs=0.01)
    saving = [x for x in r["cash_flow"] if x["phase"] == "saving"]
    assert len(saving) == 1 and saving[0]["invested"] == 12_000 and saving[0]["balance"] == r["projected_corpus"]
    assert r["gap"] == pytest.approx(r["corpus_needed"] - r["projected_corpus"], abs=0.02)
    assert g.sip_fv(r["additional_sip"], 12, 12) == pytest.approx(r["gap"], abs=1)
    assert g.grow(r["lumpsum_needed"], 12, 12) == pytest.approx(r["gap"], abs=1)


# ---------------------------------------------------------------- insurance

def test_insurance_need_expense_method():
    # spending rising as fast as the payout earns: 20 years x 6 lakh, plus loans and goals, less what is there
    r = p.insurance_need("expense", annual_expenses=600_000, years_of_support=20, inflation=6, return_rate=6,
                         liabilities=2_000_000, goals=1_000_000, existing_cover=5_000_000, existing_investments=1_000_000)
    assert r["expenses_value"] == pytest.approx(12_000_000, abs=0.01)
    assert r["total_need"] == pytest.approx(15_000_000, abs=0.01) and r["additional_cover"] == pytest.approx(9_000_000, abs=0.01)
    r = p.insurance_need("expense", annual_expenses=600_000, years_of_support=2, inflation=0, return_rate=10)
    assert r["expenses_value"] == pytest.approx(600_000 + 600_000 / 1.1, abs=0.01)


def test_insurance_need_hlv_method():
    r = p.insurance_need("hlv", annual_income=1_500_000, personal_expenses=500_000, age=30, retire_age=60, income_growth=0, return_rate=0)
    assert r["human_life_value"] == 30_000_000 and r["years"] == 30
    r = p.insurance_need("hlv", annual_income=1_000_000, age=58, retire_age=60, income_growth=0, return_rate=10,
                         liabilities=100_000, existing_cover=2_000_000)
    assert r["human_life_value"] == pytest.approx(1_000_000 / 1.1 + 1_000_000 / 1.21, abs=0.01)
    assert r["additional_cover"] == 0  # the cover in place is more than enough


# ---------------------------------------------------------------- income tax

def test_new_regime_rebate_and_marginal_relief():
    assert p.income_tax(salary=1_275_000)["new"]["total_tax"] == 0  # 12 lakh taxable after 75,000: rebate
    r = p.income_tax(salary=1_285_000)["new"]  # 12.1 lakh: tax 61,500, but no more than the 10,000 over 12 lakh
    assert r["slab_tax"] == 61_500 and r["rebate"] == 51_500 and r["total_tax"] == 10_400
    r = p.income_tax(salary=2_075_000)["new"]  # 20 lakh: 20,000 + 40,000 + 60,000 + 80,000, plus 4% cess
    assert r["taxable_income"] == 2_000_000 and r["total_tax"] == 208_000


def test_old_regime_and_the_comparison():
    r = p.income_tax(salary=1_050_000, sec_80c=200_000)
    old = r["old"]
    assert old["deductions"]["sec_80c"] == 150_000  # capped
    assert old["taxable_income"] == 850_000 and old["total_tax"] == 85_800  # 12,500 + 70,000, plus cess
    assert r["new"]["total_tax"] == 0 and r["better"] == "new" and r["saving"] == 85_800
    assert r["old_needs_more_deductions"] == pytest.approx(350_000, abs=20)  # to bring old to 5 lakh, under its rebate
    senior = p.income_tax(age=65, other_income=500_000)["old"]
    assert senior["standard_deduction"] == 0 and senior["slab_tax"] == 10_000 and senior["total_tax"] == 0
    assert p.income_tax(salary=0)["better"] == "same"
    assert r["estimate"] is True


def test_surcharge_marginal_relief():
    r = p.income_tax(salary=5_080_000)["new"]  # 50.05 lakh: surcharge no more than the 5,000 over 50 lakh
    assert r["taxable_income"] == 5_005_000 and r["surcharge"] == 3_500 and r["total_tax"] == 1_128_400


# ---------------------------------------------------------------- the API

def test_calculator_endpoints(partner, investor):
    r = partner.get("/api/planning/calc/sip-stepup", params={"monthly": 1000, "years": 2, "rate": 12, "step_pct": 10})
    assert r.status_code == 200 and r.json()["value"] == pytest.approx(28_524.13, abs=0.01)
    assert investor.get("/api/planning/calc/swp", params={"corpus": 100_000, "withdrawal": 10_000, "rate": 0, "years": 5}).json()["depleted_month"] == 10
    for name, params in {
        "sip-delay": {"monthly": 5000, "years": 10, "rate": 12},
        "stp": {"lumpsum": 100_000, "transfer": 10_000, "source_rate": 6, "target_rate": 12, "years": 2},
        "lumpsum-sip": {"lumpsum": 1000, "monthly": 100, "years": 1, "rate": 12},
        "retirement": {"age": 35, "retire_age": 60, "life_expectancy": 85, "monthly_expense": 50_000},
        "insurance": {"method": "hlv", "annual_income": 1_200_000},
        "income-tax": {"salary": 1_500_000, "sec_80c": 150_000},
    }.items():
        assert partner.get(f"/api/planning/calc/{name}", params=params).status_code == 200, name
    assert partner.get("/api/planning/calc/swp", params={"corpus": -1, "withdrawal": 1, "rate": 1, "years": 1}).status_code == 422
    assert partner.get("/api/planning/calc/insurance", params={"method": "guess"}).status_code == 422


@pytest.fixture
def own(investor):
    me = investor.get("/api/auth/me").json()
    return investor.get(f"/api/clients/{me['client_id']}").json()


INPUTS = {"age": 40, "retire_age": 60, "life_expectancy": 85, "monthly_expense": 60_000, "inflation": 6, "pre_return": 11,
          "post_return": 7, "existing_corpus": 1_500_000, "monthly_sip": 20_000, "sip_step_pct": 5, "other_income": 0}


def test_retirement_plan_round_trip(partner, investor, own):
    r = partner.post("/api/planning/retirement-plans", json={"client_id": own["id"], "name": "pytest plan", "inputs": INPUTS})
    assert r.status_code == 201, r.text
    plan = r.json()
    try:
        assert plan["client"] == own["name"] and plan["inputs"]["monthly_sip"] == 20_000
        assert plan["result"] == p.retirement(**INPUTS)
        assert plan["summary"]["corpus_needed"] == plan["result"]["corpus_needed"]
        listed = partner.get("/api/planning/retirement-plans", params={"client_id": own["id"]}).json()
        assert [x["id"] for x in listed if x["id"] == plan["id"]] and all(x["client_id"] == own["id"] for x in listed)

        changed = partner.patch(f"/api/planning/retirement-plans/{plan['id']}", json={"inputs": {**INPUTS, "monthly_sip": 40_000}, "notes": "pytest"})
        assert changed.status_code == 200
        assert changed.json()["result"]["projected_corpus"] > plan["result"]["projected_corpus"]
        assert changed.json()["name"] == "pytest plan" and changed.json()["notes"] == "pytest"
        bad = partner.patch(f"/api/planning/retirement-plans/{plan['id']}", json={"inputs": {**INPUTS, "retire_age": 30}})
        assert bad.status_code == 422

        # the investor reads their own family's plan but cannot change it
        assert investor.get(f"/api/planning/retirement-plans/{plan['id']}").status_code == 200
        assert any(x["id"] == plan["id"] for x in investor.get("/api/planning/retirement-plans").json())
        assert investor.patch(f"/api/planning/retirement-plans/{plan['id']}", json={"name": "pytest x"}).status_code == 403
        assert investor.post("/api/planning/retirement-plans", json={"client_id": own["id"], "inputs": INPUTS}).status_code == 403
    finally:
        assert partner.delete(f"/api/planning/retirement-plans/{plan['id']}").status_code == 204
    assert partner.get(f"/api/planning/retirement-plans/{plan['id']}").status_code == 404


def test_retirement_plans_stay_in_the_family(partner, investor, own):
    other = next(c for c in partner.get("/api/clients").json() if c.get("family_id") != own["family_id"])
    plan = partner.post("/api/planning/retirement-plans", json={"client_id": other["id"], "name": "pytest other", "inputs": INPUTS}).json()
    try:
        assert investor.get(f"/api/planning/retirement-plans/{plan['id']}").status_code == 404
        assert all(x["id"] != plan["id"] for x in investor.get("/api/planning/retirement-plans").json())
        assert investor.get("/api/planning/retirement-plans", params={"client_id": other["id"]}).status_code == 404
    finally:
        partner.delete(f"/api/planning/retirement-plans/{plan['id']}")
    assert partner.post("/api/planning/retirement-plans", json={"client_id": 999_999_999, "inputs": INPUTS}).status_code == 404
