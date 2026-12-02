"""Planning calculators. Pure functions, plain floats, no database, so every answer can be
checked by hand (tests/test_planning.py does).

The conventions are those of the goal maths (services/goals.py) and web/src/lib/calc.ts:
  - rates are % a year; money grows monthly at one twelfth of the yearly rate (12% = 1% a month);
  - a SIP instalment, a transfer (STP) and a withdrawal (SWP, retirement spending) happen at the
    START of each month, the first one today;
  - a step-up raises the instalment (or the withdrawal) once every 12 months;
  - costs inflate once a year up to a date; spending in retirement rises every month at the
    monthly equivalent of the yearly inflation.
Every input model here is also what the API takes, so a field's bounds are its validation.
"""

from __future__ import annotations

import math
from typing import Literal

from pydantic import BaseModel, Field

from .goals import (
    future_cost,
    grow,
    monthly_rate,
    required_lumpsum,
    required_sip,
    required_stepup_sip,
    sip_fv,
)

MONEY = Field(ge=0, le=1e13)
RATE = Field(ge=0, le=40)
EPS = 1e-6


def to_months(years: float) -> int:
    return max(int(round(float(years) * 12)), 0)


def _r(x: float | None) -> float | None:
    return None if x is None else round(float(x), 2)


def _year_label(m: int) -> float:
    return round(m / 12, 2)


# ------------------------------------------------------------ SIP with a step-up

class StepUpIn(BaseModel):
    monthly: float = MONEY
    years: float = Field(ge=0, le=60)
    rate: float = RATE
    step_pct: float = Field(default=10, ge=0, le=100)
    step_amount: float = Field(default=0, ge=0, le=1e9)


def sip_stepup(monthly: float, years: float, rate: float, step_pct: float = 10, step_amount: float = 0) -> dict:
    """A SIP whose instalment rises every 12 months, beside the same SIP left flat."""
    months = to_months(years)
    i = monthly_rate(rate)
    value = invested = 0.0
    instalment = float(monthly)
    series = [{"year": 0, "invested": 0.0, "value": 0.0, "instalment": round(instalment, 2)}]
    for m in range(1, months + 1):
        value = (value + instalment) * (1 + i)
        invested += instalment
        if m % 12 == 0 or m == months:
            series.append({"year": _year_label(m), "invested": round(invested, 2), "value": round(value, 2), "instalment": round(instalment, 2)})
        if m % 12 == 0:
            instalment = instalment * (1 + step_pct / 100) + step_amount
    flat = sip_fv(monthly, rate, months)
    last = series[-1]["instalment"] if months else round(float(monthly), 2)
    return {
        "months": months, "invested": round(invested, 2), "value": round(value, 2), "gain": round(value - invested, 2),
        "flat_invested": round(float(monthly) * months, 2), "flat_value": round(flat, 2),
        "extra_from_stepup": round(value - flat, 2), "last_instalment": last, "series": series,
    }


# ------------------------------------------------------------ cost of delaying a SIP

class DelayIn(BaseModel):
    monthly: float = MONEY
    years: float = Field(ge=0, le=60)
    rate: float = RATE
    delay_months: int = Field(default=12, ge=0, le=600)


def sip_delay(monthly: float, years: float, rate: float, delay_months: int = 12) -> dict:
    """Start now, or `delay_months` later and stop on the same date: what the wait costs,
    and the larger SIP that, started late, still reaches what starting now would."""
    months = to_months(years)
    d = min(max(int(delay_months), 0), months)
    now = sip_fv(monthly, rate, months)
    late = sip_fv(monthly, rate, months - d)

    def row(wait: int) -> dict:
        w = min(wait, months)
        v = sip_fv(monthly, rate, months - w)
        return {"delay_months": wait, "value": round(v, 2), "cost": round(now - v, 2),
                "catch_up_sip": _r(required_sip(now, rate, months - w)) if now > 0 else 0.0}

    return {
        "months": months,
        "value_now": round(now, 2), "invested_now": round(float(monthly) * months, 2),
        "value_delayed": round(late, 2), "invested_delayed": round(float(monthly) * (months - d), 2),
        "cost_of_delay": round(now - late, 2),
        "cost_pct": round((now - late) / now * 100, 2) if now > 0 else 0.0,
        # None: the wait uses up the whole period, so no SIP can catch up
        "catch_up_sip": _r(required_sip(now, rate, months - d)) if now > 0 else 0.0,
        "table": [row(w) for w in (0, 6, 12, 24, 36, 60) if w <= months],
    }


# ------------------------------------------------------------ systematic transfer (STP)

class StpIn(BaseModel):
    lumpsum: float = MONEY
    transfer: float = MONEY
    source_rate: float = RATE
    target_rate: float = RATE
    years: float = Field(ge=0, le=60)


def stp(lumpsum: float, transfer: float, source_rate: float, target_rate: float, years: float) -> dict:
    """A lump sum parked in one fund (usually debt) moves a fixed amount a month into another
    (usually equity) until it runs out; both grow until the end of the period."""
    months = to_months(years)
    i_s, i_t = monthly_rate(source_rate), monthly_rate(target_rate)
    source, target, moved, transfers = float(lumpsum), 0.0, 0.0, 0
    series = [{"year": 0, "source": round(source, 2), "target": 0.0, "total": round(source, 2), "transferred": 0.0}]
    for m in range(1, months + 1):
        t = min(float(transfer), source)
        if t > EPS:
            source -= t
            target += t
            moved += t
            transfers += 1
        source *= 1 + i_s
        target *= 1 + i_t
        if m % 12 == 0 or m == months:
            series.append({"year": _year_label(m), "source": round(source, 2), "target": round(target, 2),
                           "total": round(source + target, 2), "transferred": round(moved, 2)})
    total = source + target
    return {
        "months": months, "transfers": transfers, "transferred": round(moved, 2),
        "source_left": round(source, 2), "target_value": round(target, 2), "total": round(total, 2),
        "gain": round(total - lumpsum, 2),
        "all_in_target": round(grow(lumpsum, target_rate, months), 2),
        "all_in_source": round(grow(lumpsum, source_rate, months), 2),
        "series": series,
    }


# ------------------------------------------------------------ systematic withdrawal (SWP)

class SwpIn(BaseModel):
    corpus: float = MONEY
    withdrawal: float = MONEY
    rate: float = RATE
    years: float = Field(ge=0, le=60)
    increase_pct: float = Field(default=0, ge=0, le=50)


def _stepped_pv(rate: float, months: int, increase_pct: float) -> float:
    """Today's value of withdrawing 1 a month at the start of each month for `months`,
    raised by `increase_pct` every 12 months."""
    i = monthly_rate(rate)
    pv, w = 0.0, 1.0
    for m in range(months):
        if m and m % 12 == 0:
            w *= 1 + increase_pct / 100
        pv += w / (1 + i) ** m
    return pv


def swp(corpus: float, withdrawal: float, rate: float, years: float, increase_pct: float = 0) -> dict:
    """Withdraw a fixed amount at the start of every month (raised each year by `increase_pct`)
    while the rest keeps growing. `depleted_month` is the month of the last, possibly partial,
    withdrawal when the money runs out within the period; None when it lasts."""
    months = to_months(years)
    i = monthly_rate(rate)
    balance, out, w = float(corpus), 0.0, float(withdrawal)
    depleted: int | None = None
    series = [{"year": 0, "balance": round(balance, 2), "withdrawn": 0.0, "withdrawal": round(w, 2)}]
    for m in range(1, months + 1):
        if m > 1 and (m - 1) % 12 == 0:
            w *= 1 + increase_pct / 100
        take = min(w, balance)
        balance -= take
        out += take
        if depleted is None and w > 0 and balance <= max(EPS, w * 1e-9):
            balance = 0.0
            depleted = m
        balance *= 1 + i
        if m % 12 == 0 or m == months or m == depleted:
            series.append({"year": _year_label(m), "balance": round(balance, 2), "withdrawn": round(out, 2), "withdrawal": round(w, 2)})
        if depleted is not None:
            break
    pv1 = _stepped_pv(rate, months, increase_pct)
    return {
        "months": months,
        "total_withdrawn": round(out, 2),
        "end_balance": round(balance, 2),
        "depleted_month": depleted,
        # months of withdrawals the money pays for, the last one perhaps in part
        "lasts_months": months if depleted is None else depleted,
        # the first monthly withdrawal that uses the money up exactly at the end of the period
        "sustainable_withdrawal": round(corpus / pv1, 2) if pv1 > 0 else 0.0,
        # the level monthly withdrawal that leaves the money where it started, for ever
        "capital_safe_withdrawal": round(corpus * i / (1 + i), 2) if i > 0 else 0.0,
        "series": series,
    }


# ------------------------------------------------------------ lump sum plus SIP

class LumpSipIn(BaseModel):
    lumpsum: float = MONEY
    monthly: float = MONEY
    years: float = Field(ge=0, le=60)
    rate: float = RATE
    step_pct: float = Field(default=0, ge=0, le=100)


def lumpsum_sip(lumpsum: float, monthly: float, years: float, rate: float, step_pct: float = 0) -> dict:
    months = to_months(years)
    sip = sip_stepup(monthly, years, rate, step_pct)
    series = [
        {**p, "invested": round(lumpsum + p["invested"], 2), "value": round(grow(lumpsum, rate, round(p["year"] * 12)) + p["value"], 2)}
        for p in sip["series"]
    ]
    lump_value = grow(lumpsum, rate, months)
    value = lump_value + sip["value"]
    invested = lumpsum + sip["invested"]
    return {
        "months": months, "invested": round(invested, 2), "value": round(value, 2), "gain": round(value - invested, 2),
        "lumpsum_value": round(lump_value, 2), "sip_value": sip["value"], "sip_invested": sip["invested"], "series": series,
    }


# ------------------------------------------------------------ retirement with a cash flow

class RetirementInputs(BaseModel):
    age: float = Field(ge=0, le=100)
    retire_age: float = Field(ge=0, le=100)
    life_expectancy: float = Field(ge=0, le=110)
    monthly_expense: float = MONEY  # today's rupees
    inflation: float = Field(default=6, ge=0, le=20)
    pre_return: float = Field(default=12, ge=0, le=30)
    post_return: float = Field(default=7, ge=0, le=30)
    existing_corpus: float = Field(default=0, ge=0, le=1e13)
    monthly_sip: float = Field(default=0, ge=0, le=1e10)
    sip_step_pct: float = Field(default=0, ge=0, le=50)
    other_income: float = Field(default=0, ge=0, le=1e10)  # a month in retirement, today's rupees (pension, rent)


def _growing_factor(months: int, inflation: float, post_return: float) -> float:
    """Value at retirement of spending 1 a month (start of month) for `months`, the spending
    rising every month at the monthly equivalent of yearly `inflation`."""
    g = (1 + inflation / 100) ** (1 / 12) - 1
    q = (1 + g) / (1 + monthly_rate(post_return))
    return float(months) if abs(q - 1) < 1e-12 else (1 - q**months) / (1 - q)


def retirement(
    age: float, retire_age: float, life_expectancy: float, monthly_expense: float, inflation: float = 6,
    pre_return: float = 12, post_return: float = 7, existing_corpus: float = 0, monthly_sip: float = 0,
    sip_step_pct: float = 0, other_income: float = 0,
) -> dict:
    """What retirement needs, what the savings and SIPs in place grow to, what closes the gap,
    and the year-by-year cash flow: saving until retirement, then drawing on the corpus."""
    months_to_retire = to_months(max(retire_age - age, 0))
    start_age = max(age, retire_age)
    months_retired = to_months(max(life_expectancy - start_age, 0))
    need_today = max(monthly_expense - other_income, 0.0)
    need_at_retirement = future_cost(need_today, inflation, months_to_retire / 12)
    corpus_needed = need_at_retirement * _growing_factor(months_retired, inflation, post_return)

    # saving years
    i_pre = monthly_rate(pre_return)
    balance, sip = float(existing_corpus), float(monthly_sip)
    rows: list[dict] = []
    year_in = 0.0
    for m in range(1, months_to_retire + 1):
        balance = (balance + sip) * (1 + i_pre)
        year_in += sip
        if m % 12 == 0 or m == months_to_retire:
            rows.append({"age": round(age + m / 12, 2), "phase": "saving", "invested": round(year_in, 2), "withdrawn": 0.0,
                         "monthly_need": None, "balance": round(balance, 2)})
            year_in = 0.0
        if m % 12 == 0:
            sip *= 1 + sip_step_pct / 100
    projected = balance
    gap = max(corpus_needed - projected, 0.0)

    # retired years, drawing on the projected corpus
    g = (1 + inflation / 100) ** (1 / 12) - 1
    i_post = monthly_rate(post_return)
    spend, drawn, runs_out_month = need_at_retirement, 0.0, None
    year_start_need = spend
    for m in range(1, months_retired + 1):
        take = min(spend, balance)
        balance -= take
        drawn += take
        if runs_out_month is None and take + max(EPS, spend * 1e-9) < spend:
            runs_out_month = m
        balance *= 1 + i_post
        spend *= 1 + g
        if m % 12 == 0 or m == months_retired:
            rows.append({"age": round(start_age + m / 12, 2), "phase": "retired", "invested": 0.0, "withdrawn": round(drawn, 2),
                         "monthly_need": round(year_start_need, 2), "balance": round(balance, 2)})
            drawn, year_start_need = 0.0, spend
    return {
        "months_to_retire": months_to_retire,
        "months_retired": months_retired,
        "monthly_need_today": round(need_today, 2),
        "monthly_need_at_retirement": round(need_at_retirement, 2),
        "corpus_needed": round(corpus_needed, 2),
        "projected_corpus": round(projected, 2),
        "gap": round(gap, 2),
        "surplus": round(max(projected - corpus_needed, 0.0), 2),
        "funded_pct": round(projected / corpus_needed * 100, 2) if corpus_needed > 0 else 100.0,
        # what closes the gap on top of the SIP running: a level SIP, a SIP stepped up 10% a year, or a lump sum today
        "additional_sip": _r(required_sip(gap, pre_return, months_to_retire)),
        "additional_stepup_sip": _r(required_stepup_sip(gap, pre_return, months_to_retire, 10)),
        "lumpsum_needed": round(required_lumpsum(gap, pre_return, months_to_retire), 2),
        # the age the projected corpus runs out at; None when it lasts to life expectancy
        "runs_out_at_age": None if runs_out_month is None else round(start_age + (runs_out_month - 1) / 12, 1),
        "cash_flow": rows,
    }


# ------------------------------------------------------------ life insurance need

class InsuranceIn(BaseModel):
    method: Literal["expense", "hlv"] = "expense"
    # expense method: the family's yearly spending without the insured, for so many years
    annual_expenses: float = Field(default=0, ge=0, le=1e11)
    years_of_support: float = Field(default=20, ge=0, le=80)
    inflation: float = Field(default=6, ge=0, le=20)
    return_rate: float = Field(default=7, ge=0, le=30)  # what the payout earns, or the HLV discount rate
    goals: float = Field(default=0, ge=0, le=1e12)  # money still needed for goals, today's rupees
    # human life value: the income the family would lose until retirement
    annual_income: float = Field(default=0, ge=0, le=1e11)
    personal_expenses: float = Field(default=0, ge=0, le=1e11)  # the insured's own yearly spending and taxes
    age: float = Field(default=35, ge=0, le=100)
    retire_age: float = Field(default=60, ge=0, le=100)
    income_growth: float = Field(default=6, ge=0, le=30)
    # both
    liabilities: float = Field(default=0, ge=0, le=1e12)
    existing_cover: float = Field(default=0, ge=0, le=1e12)
    existing_investments: float = Field(default=0, ge=0, le=1e13)


def insurance_need(
    method: str = "expense", annual_expenses: float = 0, years_of_support: float = 20, inflation: float = 6,
    return_rate: float = 7, goals: float = 0, annual_income: float = 0, personal_expenses: float = 0,
    age: float = 35, retire_age: float = 60, income_growth: float = 6, liabilities: float = 0,
    existing_cover: float = 0, existing_investments: float = 0,
) -> dict:
    """Expense method: today's value of the family's spending for the years of support (spent at
    the start of each year, rising with inflation, the rest earning `return_rate`) plus loans and
    goals. HLV method: today's value of the income less the insured's own spending until
    retirement (earned through each year, so discounted from its end, rising with
    `income_growth`) plus loans. Either way the existing cover and investments are taken off."""
    if method == "hlv":
        years = max(int(round(retire_age - age)), 0)
        net = max(annual_income - personal_expenses, 0.0)
        base = sum(net * (1 + income_growth / 100) ** (k - 1) / (1 + return_rate / 100) ** k for k in range(1, years + 1))
        rows = {"human_life_value": round(base, 2), "years": years, "net_income": round(net, 2)}
        need = base + liabilities
    else:
        years = max(int(round(years_of_support)), 0)
        ratio = (1 + inflation / 100) / (1 + return_rate / 100)
        base = sum(annual_expenses * ratio**k for k in range(years))
        rows = {"expenses_value": round(base, 2), "years": years}
        need = base + liabilities + goals
    have = existing_cover + existing_investments
    return {
        "method": method, **rows,
        "liabilities": round(liabilities, 2), "goals": round(goals if method == "expense" else 0.0, 2),
        "total_need": round(need, 2), "existing": round(have, 2),
        "additional_cover": round(max(need - have, 0.0), 2),
    }


# ------------------------------------------------------------ income tax: old regime or new

# Individual income tax, resident, for the financial years these rules cover. An estimate: the
# figures are the Finance Act ones for FY 2025-26 (unchanged for FY 2026-27 as far as we know).
TAX_YEARS = ("2025-26", "2026-27")
NEW_SLABS = [(400_000, 0), (800_000, 5), (1_200_000, 10), (1_600_000, 15), (2_000_000, 20), (2_400_000, 25), (math.inf, 30)]
NEW_STANDARD_DEDUCTION = 75_000
NEW_REBATE_LIMIT, NEW_REBATE_MAX = 1_200_000, 60_000
OLD_STANDARD_DEDUCTION = 50_000
OLD_REBATE_LIMIT, OLD_REBATE_MAX = 500_000, 12_500
CAP_80C, CAP_80D, CAP_80CCD1B, CAP_HOME_LOAN = 150_000, 100_000, 50_000, 200_000
SURCHARGE = [(50_000_000, 37), (20_000_000, 25), (10_000_000, 15), (5_000_000, 10)]  # above the amount, %
NEW_SURCHARGE_CAP = 25
CESS_PCT = 4


def old_slabs(age: float) -> list[tuple[float, float]]:
    exempt = 500_000 if age >= 80 else 300_000 if age >= 60 else 250_000
    return [(exempt, 0), (500_000, 5), (1_000_000, 20), (math.inf, 30)] if exempt < 500_000 else [(500_000, 0), (1_000_000, 20), (math.inf, 30)]


def slab_tax(income: float, slabs: list[tuple[float, float]]) -> float:
    tax, floor = 0.0, 0.0
    for top, rate in slabs:
        if income > floor:
            tax += (min(income, top) - floor) * rate / 100
        floor = top
    return tax


def _surcharge(income: float, tax: float, slabs: list[tuple[float, float]], cap: float | None) -> float:
    """Surcharge with marginal relief: above a threshold, tax plus surcharge may not exceed the
    tax plus surcharge at the threshold by more than the income above it."""
    for i, (threshold, rate) in enumerate(SURCHARGE):
        if income > threshold:
            rate = min(rate, cap) if cap is not None else rate
            lower = SURCHARGE[i + 1][1] if i + 1 < len(SURCHARGE) else 0
            lower = min(lower, cap) if cap is not None else lower
            at_threshold = slab_tax(threshold, slabs) * (1 + lower / 100)
            full = tax * (1 + rate / 100)
            return max(min(full, at_threshold + (income - threshold)) - tax, 0.0)
    return 0.0


class TaxIn(BaseModel):
    year: Literal["2025-26", "2026-27"] = "2025-26"
    age: float = Field(default=35, ge=0, le=120)
    salary: float = Field(default=0, ge=0, le=1e11)  # gross salary, before any exemption
    other_income: float = Field(default=0, ge=0, le=1e11)  # interest, rent after its 30%, other income at slab rates
    # old regime only
    hra_exemption: float = Field(default=0, ge=0, le=1e10)
    professional_tax: float = Field(default=0, ge=0, le=2500)
    sec_80c: float = Field(default=0, ge=0, le=1e10)
    sec_80d: float = Field(default=0, ge=0, le=1e10)
    nps_80ccd1b: float = Field(default=0, ge=0, le=1e10)
    home_loan_interest: float = Field(default=0, ge=0, le=1e10)
    other_deductions: float = Field(default=0, ge=0, le=1e10)
    # both regimes
    employer_nps: float = Field(default=0, ge=0, le=1e10)


def _regime(regime: str, a: TaxIn) -> dict:
    salaried = a.salary > 0
    gross = a.salary + a.other_income
    if regime == "new":
        standard = min(NEW_STANDARD_DEDUCTION, a.salary) if salaried else 0.0
        parts = {"employer_nps": a.employer_nps}
        slabs = NEW_SLABS
    else:
        standard = min(OLD_STANDARD_DEDUCTION, a.salary) if salaried else 0.0
        parts = {
            "hra_exemption": min(a.hra_exemption, a.salary), "professional_tax": min(a.professional_tax, a.salary),
            "sec_80c": min(a.sec_80c, CAP_80C), "sec_80d": min(a.sec_80d, CAP_80D), "nps_80ccd1b": min(a.nps_80ccd1b, CAP_80CCD1B),
            "home_loan_interest": min(a.home_loan_interest, CAP_HOME_LOAN), "other_deductions": a.other_deductions,
            "employer_nps": a.employer_nps,
        }
        slabs = old_slabs(a.age)
    deductions = sum(parts.values())
    taxable = max(gross - standard - deductions, 0.0)
    taxable = math.floor(taxable / 10) * 10  # income is rounded down to the nearest ten rupees
    tax = slab_tax(taxable, slabs)
    rebate = 0.0
    if regime == "new":
        if taxable <= NEW_REBATE_LIMIT:
            rebate = min(tax, NEW_REBATE_MAX)
        elif tax > taxable - NEW_REBATE_LIMIT:  # marginal relief just above the rebate limit
            rebate = tax - (taxable - NEW_REBATE_LIMIT)
    elif taxable <= OLD_REBATE_LIMIT:
        rebate = min(tax, OLD_REBATE_MAX)
    after_rebate = tax - rebate
    surcharge = _surcharge(taxable, after_rebate, slabs, NEW_SURCHARGE_CAP if regime == "new" else None)
    cess = (after_rebate + surcharge) * CESS_PCT / 100
    total = round(after_rebate + surcharge + cess)
    return {
        "regime": regime, "gross_income": round(gross, 2), "standard_deduction": round(standard, 2),
        "deductions": {k: round(v, 2) for k, v in parts.items() if v}, "total_deductions": round(deductions, 2),
        "taxable_income": round(taxable, 2), "slab_tax": round(tax, 2), "rebate": round(rebate, 2),
        "surcharge": round(surcharge, 2), "cess": round(cess, 2), "total_tax": float(total),
        "effective_rate": round(total / gross * 100, 2) if gross > 0 else 0.0,
    }


def income_tax(**inputs) -> dict:
    """Tax under both regimes, the better one, and the deductions the old regime would need to
    match the new one. An estimate for salary and other income taxed at slab rates only:
    capital gains, which have their own rates, and the finer limits of each section are left out."""
    a = TaxIn(**inputs)
    new, old = _regime("new", a), _regime("old", a)
    better = "same" if new["total_tax"] == old["total_tax"] else ("new" if new["total_tax"] < old["total_tax"] else "old")
    # extra old-regime deductions (beyond those entered) at which the old regime costs no more than the new
    breakeven = None
    if better == "new":
        lo, hi = 0.0, a.salary + a.other_income
        if _regime("old", a.model_copy(update={"other_deductions": a.other_deductions + hi}))["total_tax"] <= new["total_tax"]:
            for _ in range(60):
                mid = (lo + hi) / 2
                trial = a.model_copy(update={"other_deductions": a.other_deductions + mid})
                if _regime("old", trial)["total_tax"] <= new["total_tax"]:
                    hi = mid
                else:
                    lo = mid
            breakeven = round(hi, 0)
    return {
        "year": a.year, "estimate": True, "new": new, "old": old, "better": better,
        "saving": round(abs(new["total_tax"] - old["total_tax"]), 2),
        "old_needs_more_deductions": breakeven,
    }
