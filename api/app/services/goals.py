"""Goal planning maths. Pure functions: no database, plain floats, so every
number can be checked by hand.

Conventions (the calculators in web/src/lib/calc.ts use the same ones):
  - Time to go is counted in whole months from today to the target date; years = months / 12.
  - The cost of a goal inflates once a year: future cost = present cost x (1 + inflation) ^ years.
  - Money invested grows monthly at one twelfth of the yearly return
    (12% a year = 1% a month), both for money already held and for SIPs.
  - A SIP instalment is paid at the START of each month (annuity due), the first
    one today: FV = P x ((1 + i)^n - 1) / i x (1 + i).
  - A SIP with an end date stops paying then; what it has built keeps growing to the target date.
  - A step-up SIP raises its instalment once every 12 instalments (by a % or by a fixed amount).
  - Assets outside mutual funds earmarked for a goal (a fixed deposit, PPF, gold …) grow monthly
    at their own expected return.
Rates are percentages a year (12 means 12%).
"""

from __future__ import annotations

import calendar
from datetime import date

# The yearly step-up assumed when the analysis offers a stepped-up SIP to close a shortfall.
STEP_UP_PCT = 10.0

# One SIP feeding a goal: (rupees a month, instalments left or None when it has no end date).
SipLeg = tuple[float, int | None]


def months_between(start: date, end: date) -> int:
    """Whole months from start to end; 0 when end is not after start."""
    months = (end.year - start.year) * 12 + (end.month - start.month)
    if end.day < start.day:
        months -= 1
    return max(months, 0)


def add_months(d: date, months: int) -> date:
    y, m = divmod(d.year * 12 + d.month - 1 + months, 12)
    return date(y, m + 1, min(d.day, calendar.monthrange(y, m + 1)[1]))


def monthly_rate(annual_pct: float) -> float:
    """12 -> 0.01. Never at or below -100% a month, so powers stay defined."""
    return max(float(annual_pct) / 1200.0, -0.99)


def grow(amount: float, annual_pct: float, months: int) -> float:
    """A lump sum after `months` of monthly compounding."""
    if months <= 0:
        return float(amount)
    return float(amount) * (1 + monthly_rate(annual_pct)) ** months


def future_cost(present_cost: float, inflation_pct: float, years: float) -> float:
    if years <= 0:
        return float(present_cost)
    return float(present_cost) * (1 + max(float(inflation_pct), -99.0) / 100.0) ** years


def sip_fv(monthly: float, annual_pct: float, months: int) -> float:
    """Value after `months` instalments paid at the start of each month."""
    if months <= 0 or not monthly:
        return 0.0
    i = monthly_rate(annual_pct)
    if abs(i) < 1e-12:
        return float(monthly) * months
    return float(monthly) * ((1 + i) ** months - 1) / i * (1 + i)


def sip_fv_until(monthly: float, annual_pct: float, months: int, instalments_left: int | None = None) -> float:
    """Like sip_fv, for a SIP that stops after `instalments_left` payments and is then left to grow."""
    paid = months if instalments_left is None else max(min(months, instalments_left), 0)
    return grow(sip_fv(monthly, annual_pct, paid), annual_pct, months - paid)


def sip_stepup_fv(monthly: float, annual_pct: float, months: int, step_pct: float = 0.0, step_amount: float = 0.0) -> float:
    """Value after `months` start-of-month instalments, the instalment raised after every 12 of them
    by `step_pct` % and then by `step_amount` rupees."""
    i = monthly_rate(annual_pct)
    value, instalment = 0.0, float(monthly)
    for m in range(1, max(months, 0) + 1):
        value = (value + instalment) * (1 + i)
        if m % 12 == 0:
            instalment = instalment * (1 + float(step_pct) / 100) + float(step_amount)
    return value


def required_stepup_sip(gap: float, annual_pct: float, months: int, step_pct: float) -> float | None:
    """First monthly instalment of a SIP stepped up by `step_pct` % a year that grows to `gap`."""
    if gap <= 0:
        return 0.0
    if months <= 0:
        return None
    return gap / sip_stepup_fv(1.0, annual_pct, months, step_pct)


# One earmarked asset outside mutual funds: (rupees counted for the goal today, expected return % a year).
AssetLeg = tuple[float, float]


def assets_fv(assets: list[AssetLeg], months: int) -> float:
    return sum(grow(value, rate, months) for value, rate in assets)


def sips_fv(sips: list[SipLeg], annual_pct: float, months: int) -> float:
    return sum(sip_fv_until(amount, annual_pct, months, left) for amount, left in sips)


def required_sip(gap: float, annual_pct: float, months: int) -> float | None:
    """Monthly SIP (start of month) that grows to `gap`. 0 when there is no gap;
    None when there is a gap but no month left to invest in."""
    if gap <= 0:
        return 0.0
    if months <= 0:
        return None
    return gap / sip_fv(1.0, annual_pct, months)


def required_lumpsum(gap: float, annual_pct: float, months: int) -> float:
    """One investment today that grows to `gap`."""
    if gap <= 0:
        return 0.0
    return gap / grow(1.0, annual_pct, months)


def analyse(
    present_cost: float,
    target_date: date,
    inflation_pct: float,
    return_pct: float,
    corpus: float,
    sips: list[SipLeg],
    today: date,
    series: bool = True,
    assets: list[AssetLeg] | None = None,
    step_pct: float = STEP_UP_PCT,
) -> dict:
    """Everything the goal page shows. `corpus` is today's value of the mapped fund
    holdings; `sips` are the SIPs running into them (already scaled by allocation %);
    `assets` are the other assets earmarked for it, each with its own return."""
    assets = assets or []
    months = months_between(today, target_date)
    years = months / 12
    cost = future_cost(present_cost, inflation_pct, years)
    held_today = corpus + sum(v for v, _ in assets)
    assets_value = assets_fv(assets, months)
    funds_fv = grow(corpus, return_pct, months)
    corpus_fv = funds_fv + assets_value
    sip_value = sips_fv(sips, return_pct, months)
    projected = corpus_fv + sip_value
    gap = cost - projected
    shortfall = max(gap, 0.0)
    # What must go in every month from today, counting only the money already held.
    required_monthly = required_sip(max(cost - corpus_fv, 0.0), return_pct, months)
    if held_today >= cost:
        status = "achieved"
    elif projected >= cost:
        status = "on_track"
    else:
        status = "behind"
    out = {
        "months_to_go": months,
        "years_to_go": round(years, 2),
        "overdue": target_date <= today,
        "future_cost": round(cost, 2),
        "current_value": round(held_today, 2),
        "funds_value": round(corpus, 2),
        "assets_value": round(held_today - corpus, 2),
        "corpus_projected": round(corpus_fv, 2),
        "assets_projected": round(assets_value, 2),
        "sip_monthly": round(sum(a for a, _ in sips), 2),
        "sip_projected": round(sip_value, 2),
        "projected": round(projected, 2),
        "shortfall": round(shortfall, 2),
        "surplus": round(max(-gap, 0.0), 2),
        # share of the future cost that today's holdings and running SIPs are projected to cover
        "funded_pct": round(projected / cost * 100, 2) if cost > 0 else 100.0,
        # share of the future cost already in hand today
        "current_pct": round(held_today / cost * 100, 2) if cost > 0 else 100.0,
        "required_monthly": None if required_monthly is None else round(required_monthly, 2),
        # what closes the shortfall: a further level SIP, a further SIP stepped up every year, or one lump sum today
        "additional_sip": _round(required_sip(shortfall, return_pct, months)),
        "additional_stepup_sip": _round(required_stepup_sip(shortfall, return_pct, months, step_pct)),
        "stepup_pct": float(step_pct),
        "lumpsum_needed": round(required_lumpsum(shortfall, return_pct, months), 2),
        "status": status,
    }
    if series:
        out["projection"] = projection(cost, return_pct, corpus, sips, months, required_monthly or 0.0, today, assets)
    return out


def _round(x: float | None) -> float | None:
    return None if x is None else round(x, 2)


def projection(
    cost: float, return_pct: float, corpus: float, sips: list[SipLeg], months: int, required_monthly: float, today: date,
    assets: list[AssetLeg] | None = None,
) -> list[dict]:
    """One point a year (and one at the target date).
    projected: today's holdings (funds and other assets) plus the running SIPs.
    required : the least that reaches the cost: start from today's holdings (or, when
               they are already more than enough, from the lump sum that would do) and
               add the required monthly investment; it ends exactly on the cost."""
    assets = assets or []

    def held(m: int) -> float:
        return grow(corpus, return_pct, m) + assets_fv(assets, m)

    enough = held(months) >= cost
    lump = required_lumpsum(cost, return_pct, months)
    marks = list(range(0, months, 12)) + [months]
    points = []
    for m in marks:
        if m == months:
            required = cost
        elif enough:
            required = grow(lump, return_pct, m)
        else:
            required = held(m) + sip_fv(required_monthly, return_pct, m)
        points.append({
            "date": add_months(today, m),
            "month": m,
            "required": round(required, 2),
            "projected": round(held(m) + sips_fv(sips, return_pct, m), 2),
            "target": round(cost, 2),
        })
    return points


def monthly_buckets(flows: list[tuple[date, float]], today: date, months: int = 12) -> list[dict]:
    """Money that went in, per calendar month, for the last `months` months ending with this one."""
    first = add_months(today.replace(day=1), -(months - 1))
    totals = {add_months(first, k): 0.0 for k in range(months)}
    for d, amount in flows:
        key = d.replace(day=1)
        if key in totals:
            totals[key] += float(amount)
    return [{"month": k, "actual": round(v, 2)} for k, v in totals.items()]
