"""Trailing returns from a NAV series. Pure: no database.

A series is a list of (date, nav) sorted by date. The end point is the last
NAV in the series; the start point for a period is the NAV on, or just before,
the date that period ago. When the series does not reach back that far the
return is None, never a guess.
"""

from __future__ import annotations

import bisect
import calendar
from datetime import date, timedelta

Series = list[tuple[date, float]]

# key, months, annualised
PERIODS: list[tuple[str, int, bool]] = [
    ("1m", 1, False), ("3m", 3, False), ("6m", 6, False), ("1y", 12, False), ("3y", 36, True), ("5y", 60, True),
]
# A start NAV older than this many days before the start date is a hole in the data, not a price.
MAX_GAP_DAYS = 15


def months_back(d: date, months: int) -> date:
    """Same day `months` earlier; the day is pulled back when that month is shorter."""
    index = d.year * 12 + (d.month - 1) - months
    year, month = divmod(index, 12)
    month += 1
    return date(year, month, min(d.day, calendar.monthrange(year, month)[1]))


def nav_on_or_before(series: Series, d: date) -> tuple[date, float] | None:
    i = bisect.bisect_right(series, d, key=lambda p: p[0])
    return series[i - 1] if i else None


def point_return(start: float, end: float, years: float | None = None) -> float | None:
    """Percent change; annualised (CAGR) when `years` is given."""
    if start <= 0 or end <= 0:
        return None
    growth = end / start
    if years is not None:
        if years <= 0:
            return None
        growth = growth ** (1 / years)
    return round((growth - 1) * 100, 2)


def period_return(series: Series, months: int, annualised: bool) -> float | None:
    if len(series) < 2:
        return None
    end_date, end_nav = series[-1]
    start_date = months_back(end_date, months)
    start = nav_on_or_before(series, start_date)
    if start is None or (start_date - start[0]).days > MAX_GAP_DAYS:
        return None
    return point_return(start[1], end_nav, months / 12 if annualised else None)


def trailing_returns(series: Series) -> dict:
    """1M/3M/6M/1Y absolute, 3Y/5Y annualised, and since the first NAV held
    (annualised once that is more than a year)."""
    series = [(d, float(n)) for d, n in series]
    out: dict = {key: period_return(series, months, annual) for key, months, annual in PERIODS}
    out.update(since=None, since_date=None, since_annualised=False)
    if len(series) >= 2:
        (first_date, first_nav), (end_date, end_nav) = series[0], series[-1]
        years = (end_date - first_date).days / 365.25
        out["since_date"] = first_date
        out["since_annualised"] = years > 1
        out["since"] = point_return(first_nav, end_nav, years if years > 1 else None)
    return out


def high_low(series: Series, days: int = 365) -> dict:
    """Highest and lowest NAV in the last `days` up to the series' last date."""
    if not series:
        return {"high": None, "high_date": None, "low": None, "low_date": None}
    window = [p for p in series if p[0] >= series[-1][0] - timedelta(days=days)]
    hi = max(window, key=lambda p: p[1])
    lo = min(window, key=lambda p: p[1])
    return {"high": round(float(hi[1]), 4), "high_date": hi[0], "low": round(float(lo[1]), 4), "low_date": lo[0]}


def rebased(all_series: dict[int, Series], max_points: int = 400) -> tuple[date | None, list[dict]]:
    """Each series rebased to 100 at the latest common start date, one row per
    date: {"date": d, "<id>": value}. A day one series has no NAV for carries
    its previous NAV forward."""
    filled = {k: s for k, s in all_series.items() if s}
    if len(filled) < 2 or len(filled) != len(all_series):
        return None, []
    start = max(s[0][0] for s in filled.values())
    end = min(s[-1][0] for s in filled.values())
    if start >= end:
        return None, []
    dates = sorted({d for s in filled.values() for d, _ in s if start <= d <= end})
    if len(dates) > max_points:
        step = len(dates) / max_points
        picked = sorted({dates[int(i * step)] for i in range(max_points)} | {dates[-1]})
    else:
        picked = dates
    base = {k: nav_on_or_before(s, start)[1] for k, s in filled.items()}  # type: ignore[index]
    rows = []
    for d in picked:
        row: dict = {"date": d}
        for k, s in filled.items():
            point = nav_on_or_before(s, d)
            if point and base[k] > 0:
                row[str(k)] = round(float(point[1]) / float(base[k]) * 100, 2)
        rows.append(row)
    return start, rows


# ---------------------------------------------------------------- rolling returns

def rolling_returns(series: Series, years: int, max_points: int = 240) -> dict:
    """Every `years`-long holding period that ends on a NAV day in the series, as a yearly
    return (CAGR; plain change for one year). The start NAV is the one on or just before
    the start date, and a period whose start falls in a hole of more than MAX_GAP_DAYS is
    left out. Summary figures plus a thinned-out line for a chart."""
    months = years * 12
    values: list[tuple[date, float]] = []
    for end_date, end_nav in series:
        start_date = months_back(end_date, months)
        if start_date < series[0][0]:
            continue
        start = nav_on_or_before(series, start_date)
        if start is None or (start_date - start[0]).days > MAX_GAP_DAYS:
            continue
        r = point_return(start[1], end_nav, years if years > 1 else None)
        if r is not None:
            values.append((end_date, r))
    out: dict = {"years": years, "count": len(values), "min": None, "max": None, "mean": None, "median": None,
                 "positive_pct": None, "from": None, "to": None, "points": []}
    if not values:
        return out
    nums = sorted(v for _, v in values)
    n = len(nums)
    median = nums[n // 2] if n % 2 else (nums[n // 2 - 1] + nums[n // 2]) / 2
    step = max(1, -(-n // max_points))
    out.update(
        min=round(nums[0], 2), max=round(nums[-1], 2), mean=round(sum(nums) / n, 2), median=round(median, 2),
        positive_pct=round(sum(1 for v in nums if v > 0) / n * 100, 1), **{"from": values[0][0], "to": values[-1][0]},
        points=[[d, v] for i, (d, v) in enumerate(values) if i % step == 0 or i == n - 1],
    )
    return out


# ---------------------------------------------------------------- monthly returns and risk

def month_ends(series: Series) -> Series:
    """The last NAV of each calendar month. The series' last month counts only when its last
    NAV is within three days of the month's end (an unfinished month is not a month)."""
    out: Series = []
    for d, nav in series:
        if out and (out[-1][0].year, out[-1][0].month) == (d.year, d.month):
            out[-1] = (d, nav)
        else:
            out.append((d, nav))
    if out:
        last = out[-1][0]
        month_end = date(last.year, last.month, calendar.monthrange(last.year, last.month)[1])
        if (month_end - last).days > 3:
            out.pop()
    return out


def monthly_returns(series: Series) -> list[tuple[str, float]]:
    """("YYYY-MM", simple return as a fraction) from one month end to the next. A month whose
    previous month end is missing (a hole in the history) is left out."""
    ends = month_ends(series)
    out = []
    for (d0, n0), (d1, n1) in zip(ends, ends[1:], strict=False):
        if (d1.year * 12 + d1.month) - (d0.year * 12 + d0.month) != 1 or n0 <= 0:
            continue
        out.append((f"{d1.year:04d}-{d1.month:02d}", n1 / n0 - 1))
    return out


def _mean(xs: list[float]) -> float:
    return sum(xs) / len(xs)


def _sample_var(xs: list[float]) -> float:
    m = _mean(xs)
    return sum((x - m) ** 2 for x in xs) / (len(xs) - 1)


def max_drawdown(series: Series) -> dict:
    """The deepest fall from a peak, in %, with the peak and trough dates and the date the NAV
    first got back to the peak (None when it has not yet)."""
    out: dict = {"max_drawdown": None, "peak_date": None, "trough_date": None, "recovered_date": None}
    if len(series) < 2:
        return out
    peak_d, peak = series[0]
    worst, at = 0.0, None
    for d, nav in series:
        if nav > peak:
            peak_d, peak = d, nav
        elif peak > 0 and (nav / peak - 1) < worst:
            worst, at = nav / peak - 1, (peak_d, d, peak)
    if at is None:
        out["max_drawdown"] = 0.0
        return out
    pd, td, pv = at
    out.update(max_drawdown=round(worst * 100, 2), peak_date=pd, trough_date=td,
               recovered_date=next((d for d, nav in series if d > td and nav >= pv), None))
    return out


RISK_MIN_MONTHS = 12


def risk_ratios(series: Series, *, months: int = 36, risk_free: float = 6.5,
                category: dict[str, float] | None = None) -> dict:
    """Risk over the last `months` monthly returns (month end to month end):

    - sd: standard deviation of monthly returns (sample, n-1), times √12, in %
    - mean: average monthly return times 12, in %
    - sharpe: (mean − risk-free) / sd, both a year
    - sortino: (mean − risk-free) / downside deviation, where the downside deviation is
      √(Σ min(0, r − rf/12)² / n) × √12 over all n months
    - max_drawdown: the deepest fall in the daily NAVs over the same window, in %
    - beta: cov(scheme, category) / var(category) over the months both have (12 at least),
      where `category` maps "YYYY-MM" to the category's average monthly return; alpha is
      (scheme mean − rf/12) − beta × (category mean − rf/12), times 12, in %

    Fewer than RISK_MIN_MONTHS monthly returns give None everywhere; never a guess."""
    rets = monthly_returns(series)[-months:]
    out: dict = {"months": len(rets), "from": None, "to": None, "risk_free": risk_free, "sd": None, "mean": None,
                 "sharpe": None, "sortino": None, "beta": None, "alpha": None, "beta_months": 0,
                 "max_drawdown": None, "peak_date": None, "trough_date": None, "recovered_date": None}
    if len(rets) < RISK_MIN_MONTHS:
        return out
    r = [x for _, x in rets]
    rf_m = risk_free / 100 / 12
    sd_m = _sample_var(r) ** 0.5
    mean_m = _mean(r)
    downside = (sum(min(0.0, x - rf_m) ** 2 for x in r) / len(r)) ** 0.5
    excess_a = (mean_m - rf_m) * 12
    first_month = rets[0][0]
    window_start = date(int(first_month[:4]), int(first_month[5:]), 1)
    # the drawdown window starts at the month end before the first return
    prior = nav_on_or_before(series, window_start - timedelta(days=1))
    daily = [p for p in series if p[0] >= (prior[0] if prior else window_start)]
    out.update(
        {"from": rets[0][0], "to": rets[-1][0]},
        sd=round(sd_m * 12**0.5 * 100, 2), mean=round(mean_m * 12 * 100, 2),
        sharpe=round(excess_a / (sd_m * 12**0.5), 2) if sd_m > 0 else None,
        sortino=round(excess_a / (downside * 12**0.5), 2) if downside > 0 else None,
        **max_drawdown(daily),
    )
    if category:
        pairs = [(x, category[m]) for m, x in rets if m in category]
        if len(pairs) >= RISK_MIN_MONTHS:
            xs, cs = [p[0] for p in pairs], [p[1] for p in pairs]
            mx, mc = _mean(xs), _mean(cs)
            var_c = sum((c - mc) ** 2 for c in cs)
            if var_c > 0:
                beta = sum((x - mx) * (c - mc) for x, c in pairs) / var_c
                out.update(beta=round(beta, 2), beta_months=len(pairs),
                           alpha=round(((mx - rf_m) - beta * (mc - rf_m)) * 12 * 100, 2))
    return out


# ---------------------------------------------------------------- SIP returns

SIP_PERIODS = (12, 36, 60)


def sip_return(series: Series, months: int, amount: float = 10_000) -> dict:
    """A monthly SIP of `amount` for the last `months` months: one instalment a month, on the
    first NAV on or after the same day of the month as the series' last NAV, starting
    `months` months before it; valued at the last NAV. The yearly return is the XIRR."""
    from .portfolio import xirr  # the one XIRR in the app

    out: dict = {"months": months, "amount": amount, "instalments": 0, "invested": None, "value": None,
                 "xirr": None, "absolute": None}
    if len(series) < 2:
        return out
    end_date, end_nav = series[-1]
    start = months_back(end_date, months)
    if series[0][0] > start + timedelta(days=MAX_GAP_DAYS):
        return out
    units, flows = 0.0, []
    for k in range(months):
        due = months_back(end_date, months - k)
        i = bisect.bisect_left(series, due, key=lambda p: p[0])
        if i >= len(series) or (series[i][0] - due).days > MAX_GAP_DAYS or series[i][0] >= end_date:
            continue
        d, nav = series[i]
        units += amount / nav
        flows.append((d, -amount))
    if not flows:
        return out
    invested = amount * len(flows)
    value = units * end_nav
    out.update(instalments=len(flows), invested=round(invested, 2), value=round(value, 2),
               xirr=xirr([*flows, (end_date, value)]), absolute=round((value / invested - 1) * 100, 2))
    return out


def sip_returns(series: Series) -> list[dict]:
    return [sip_return(series, m) for m in SIP_PERIODS]
