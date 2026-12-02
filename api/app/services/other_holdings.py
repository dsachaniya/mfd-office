"""Insurance, deposits, small savings and other holdings (package P38): the maths and the snapshot.

    from app.services import other_holdings as oh
    oh.value_of(h, today)            # what it is worth today (None: nothing to count)
    oh.accrue(P, rate, start, on, "quarterly")
    oh.next_premium(h, today)        # the premium date to pay next (within the grace period if missed)
    oh.upcoming_premium(h, today)    # the next premium due today or later
    oh.record_payment(h, today)      # "Mark paid": the first premium to pay, and next_due_on moves on
    oh.events(h, today, until)       # premiums, maturities and money-back payouts in a window
    oh.sync_one(db, h, today)        # write its value into the linked other_assets row
    oh.sync_firm(db, firm_id, today) # every holding of a firm (the daily job), under lock_firm

How values are worked out
- Fixed deposits, bonds and small savings with a rate: whole compounding periods counted from the
  start date (a quarter is three calendar months), then simple interest on the days left over,
  365 days to the year. That is how Indian banks quote a cumulative deposit, so ₹1,00,000 at 7%
  compounded quarterly is worth ₹1,07,185.90 after a year. Interest stops at maturity.
- A deposit that pays its interest out ("payout") is worth its principal.
- Recurring deposits: every monthly instalment from the start date (assumed paid) grows the same
  way until today; quarterly compounding unless another is chosen.
- PPF, EPF, NPS, gold, property and "other": the balance or value entered by hand, as on its date.
  Shares and ETFs: quantity times the hand-entered price.
- Insurance counts only a surrender or fund value entered by hand (a term or health cover has none).

The snapshot keeps one `other_assets` row per holding with a value, updated in place so goal
mappings on it survive; a holding that is closed, or has no value, has its row removed.
"""

from __future__ import annotations

import calendar
import logging
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from functools import lru_cache
from zoneinfo import ZoneInfo

from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..model_parts.other_holdings import OtherHolding
from ..models import Client, OtherAsset

log = logging.getLogger("app.other_holdings")
IST = ZoneInfo("Asia/Kolkata")
CENT = Decimal("0.01")


class OtherHoldingsSettings(BaseSettings):
    """OTHER_HOLDINGS_* settings, all with safe defaults."""

    model_config = SettingsConfigDict(env_file=".env", env_prefix="OTHER_HOLDINGS_", extra="ignore")

    # a missed premium stays shown as overdue this long (capped at 15 days for monthly premiums, 30 for others)
    premium_grace_days: int = 30
    max_rows_per_client: int = 300  # holdings one investor may keep


@lru_cache(maxsize=1)
def holdings_settings() -> OtherHoldingsSettings:
    return OtherHoldingsSettings()


def today_ist() -> date:
    return datetime.now(UTC).astimezone(IST).date()


# ---------------------------------------------------------------- vocabulary

KINDS: dict[str, str] = {
    "insurance": "Insurance policy",
    "fd": "Fixed deposit",
    "rd": "Recurring deposit",
    "bond": "Bond",
    "small_savings": "Small savings scheme",
    "ppf": "PPF",
    "epf": "EPF",
    "nps": "NPS",
    "gold": "Gold",
    "real_estate": "Property",
    "shares": "Shares and ETFs",
    "other": "Other",
}
SUBTYPES: dict[str, dict[str, str]] = {
    "insurance": {"life": "Life", "health": "Health", "motor": "Motor", "other": "Other"},
    "small_savings": {"nsc": "NSC", "kvp": "Kisan Vikas Patra", "scss": "Senior Citizens Savings Scheme",
                      "mis": "Monthly Income Scheme", "td": "Post office time deposit", "ssy": "Sukanya Samriddhi",
                      "other": "Other"},
    "shares": {"stock": "Shares", "etf": "ETF"},
    "gold": {"physical": "Physical gold", "sgb": "Sovereign gold bond", "digital": "Digital gold"},
}
# the category the value is filed under in other_assets (and so in /wealth's split by asset class)
CATEGORY: dict[str, str] = {
    "insurance": "Insurance", "fd": "Fixed deposit", "rd": "Recurring deposit", "bond": "Bonds",
    "small_savings": "Small savings", "ppf": "PPF / EPF", "epf": "PPF / EPF", "nps": "NPS", "gold": "Gold",
    "real_estate": "Property", "shares": "Stocks", "other": "Other",
}
FREQ_MONTHS = {"monthly": 1, "quarterly": 3, "half_yearly": 6, "yearly": 12}
PREMIUM_FREQUENCIES = (*FREQ_MONTHS, "single")
COMPOUNDING = (*FREQ_MONTHS, "simple")
PAYOUTS = ("cumulative", "payout")
DEPOSIT_KINDS = ("fd", "rd", "bond", "small_savings")
HAND_VALUE_KINDS = ("ppf", "epf", "nps", "gold", "real_estate", "other")
MATURING_KINDS = ("insurance", *DEPOSIT_KINDS)
# how a small savings scheme usually works, used when the form leaves a field empty
SMALL_SAVINGS_DEFAULTS = {
    "nsc": ("yearly", "cumulative"), "kvp": ("yearly", "cumulative"), "td": ("quarterly", "cumulative"),
    "scss": ("quarterly", "payout"), "mis": ("monthly", "payout"),
}


def category_of(h: OtherHolding) -> str:
    if h.kind == "shares" and h.subtype == "etf":
        return "ETFs"
    return CATEGORY.get(h.kind, "Other")


# ---------------------------------------------------------------- dates and interest

def add_months(day: date, months: int, on_day: int | None = None) -> date:
    """`day` moved on by whole months, on its own day of the month (or `on_day`), kept within the month."""
    m = day.month - 1 + months
    y, m = day.year + m // 12, m % 12 + 1
    return date(y, m, min(on_day or day.day, calendar.monthrange(y, m)[1]))


def whole_months(start: date, end: date) -> int:
    """Complete calendar months from `start` to `end` (0 when end is before start)."""
    if end <= start:
        return 0
    n = (end.year - start.year) * 12 + end.month - start.month
    while n > 0 and add_months(start, n) > end:
        n -= 1
    return n


def money(x: Decimal) -> Decimal:
    return x.quantize(CENT, rounding=ROUND_HALF_UP)


def accrue(principal: Decimal, rate_pct: Decimal, start: date, on: date, compounding: str = "quarterly") -> Decimal:
    """`principal` put in on `start`, worth this on `on` at `rate_pct` a year (not rounded)."""
    principal, r = Decimal(principal), Decimal(rate_pct) / 100
    if on <= start or r == 0:
        return principal
    if compounding == "simple" or compounding not in FREQ_MONTHS:
        return principal * (1 + r * Decimal((on - start).days) / 365)
    step = FREQ_MONTHS[compounding]
    periods = whole_months(start, on) // step
    grown = principal * (1 + r * step / 12) ** periods
    rest = (on - add_months(start, periods * step)).days
    return grown * (1 + r * Decimal(rest) / 365)


def rd_value(instalment: Decimal, rate_pct: Decimal, start: date, maturity: date, on: date,
             compounding: str = "quarterly") -> tuple[Decimal, Decimal]:
    """(value, paid in) of a recurring deposit on `on`: every monthly instalment due by then, grown."""
    on = min(on, maturity)
    tenure = max(whole_months(start, maturity), 1)
    value = paid = Decimal(0)
    for i in range(tenure):
        due = add_months(start, i)
        if due > on:
            break
        value += accrue(instalment, rate_pct, due, on, compounding)
        paid += Decimal(instalment)
    return value, paid


# ---------------------------------------------------------------- one holding

def _compounding(h: OtherHolding) -> str:
    if h.compounding:
        return h.compounding
    if h.kind == "small_savings" and h.subtype in SMALL_SAVINGS_DEFAULTS:
        return SMALL_SAVINGS_DEFAULTS[h.subtype][0]
    return "quarterly"


def _payout(h: OtherHolding) -> str:
    if h.payout:
        return h.payout
    if h.kind == "bond":
        return "payout"  # a bond's coupons are paid out
    if h.kind == "small_savings" and h.subtype in SMALL_SAVINGS_DEFAULTS:
        return SMALL_SAVINGS_DEFAULTS[h.subtype][1]
    return "cumulative"


@dataclass
class Worked:
    value: Decimal | None  # what it is worth on `as_on`; None = nothing to count
    as_on: date
    invested: Decimal | None = None
    maturity_value: Decimal | None = None
    derived: bool = False  # worked out from a rate (True) or entered by hand (False)


def _deposit_on(h: OtherHolding, on: date) -> tuple[Decimal, Decimal] | None:
    """(value, invested) of a deposit-like holding with a principal, on a date."""
    if h.kind == "rd":
        if h.instalment is None or h.rate is None or h.start_on is None or h.maturity_on is None:
            return None
        return rd_value(h.instalment, h.rate, h.start_on, h.maturity_on, on, _compounding(h))
    if h.principal is None:
        return None
    p = Decimal(h.principal)
    if h.start_on is None or h.rate is None or _payout(h) == "payout":
        return p, p
    end = min(on, h.maturity_on) if h.maturity_on else on
    return accrue(p, h.rate, h.start_on, end, _compounding(h)), p


def work_out(h: OtherHolding, today: date) -> Worked:
    """The holding's value today, what went in and what it pays at maturity."""
    hand_on = h.value_as_on or today
    maturity_value = Decimal(h.maturity_amount) if h.maturity_amount is not None else None
    if h.kind == "shares":
        value = Decimal(h.quantity) * Decimal(h.price) if h.quantity is not None and h.price is not None else None
        w = Worked(value, hand_on)
    elif h.kind in HAND_VALUE_KINDS or h.kind == "insurance":
        w = Worked(Decimal(h.current_value) if h.current_value is not None else None, hand_on, maturity_value=maturity_value)
    elif h.kind in ("bond", "small_savings") and h.current_value is not None:
        w = Worked(Decimal(h.current_value), hand_on, Decimal(h.principal) if h.principal is not None else None, maturity_value)
    else:
        now = _deposit_on(h, today)
        if now is None:
            w = Worked(None, today)
        else:
            if maturity_value is None and h.maturity_on is not None:
                maturity_value = _deposit_on(h, h.maturity_on)[0]
            w = Worked(now[0], today, now[1], maturity_value, derived=True)
    if w.value is not None:
        w.value = money(w.value)
    if w.invested is not None:
        w.invested = money(w.invested)
    if w.maturity_value is not None:
        w.maturity_value = money(w.maturity_value)
    return w


def value_of(h: OtherHolding, today: date) -> Decimal | None:
    """What the holding counts for in net worth today; None when nothing is counted."""
    if h.status != "active":
        return None
    v = work_out(h, today).value
    return v if v is not None and v > 0 else None


def grace_for(h: OtherHolding, grace_days: int | None = None) -> int:
    """Days a missed premium stays shown as overdue: the setting, capped at what IRDAI allows
    (15 days for monthly premiums, 30 for others), so it never reaches the next premium."""
    grace = holdings_settings().premium_grace_days if grace_days is None else grace_days
    cap = 15 if h.premium_frequency == "monthly" else 30
    return max(0, min(grace, cap))


def _premium_schedule(h: OtherHolding) -> tuple[date, int, int] | None:
    """(first date, months a step, day of the month) of a policy that still has regular premiums
    to pay. "Mark paid" moves a 31st-of-the-month premium to 28 February; the day paid before it
    (`last_paid_on`) keeps the 31st for March."""
    if (h.kind != "insurance" or h.status != "active" or not h.next_due_on or not h.premium
            or h.premium_frequency not in FREQ_MONTHS):
        return None
    first, day = h.next_due_on, h.next_due_on.day
    month_end = calendar.monthrange(first.year, first.month)[1]
    if h.last_paid_on and day == month_end and h.last_paid_on.day > day:
        day = h.last_paid_on.day
    return first, FREQ_MONTHS[h.premium_frequency], day


def _premium_left(h: OtherHolding, due: date) -> bool:
    """Whether a premium falls on `due` at all (before the paying term and the policy end)."""
    if h.premium_until and due > h.premium_until:
        return False
    return not (h.maturity_on and due >= h.maturity_on)


def premium_dates(h: OtherHolding, after: date | None = None):
    """The policy's premium dates not recorded as paid, from `next_due_on` on (later than `after`)."""
    sched = _premium_schedule(h)
    if sched is None:
        return
    first, step, day = sched
    floor = max(filter(None, (after, h.last_paid_on)), default=None)
    i = 0
    while True:
        due = add_months(first, i * step, day)
        i += 1
        if floor is not None and due <= floor:
            continue
        if not _premium_left(h, due):
            return
        yield due


def next_premium(h: OtherHolding, today: date, grace_days: int | None = None) -> date | None:
    """The first premium to pay: one missed within its grace period (overdue), else the next one
    due. A premium after the last one recorded as paid counts as missed; once its grace period
    is over the policy is taken to have been paid and the next date is shown. None when no
    premium is left to pay."""
    grace = grace_for(h, grace_days)
    for due in premium_dates(h):
        if due >= today - timedelta(days=grace):
            return due
    return None


def upcoming_premium(h: OtherHolding, today: date) -> date | None:
    """The next premium falling due today or later (not yet recorded as paid)."""
    for due in premium_dates(h, after=today - timedelta(days=1)):
        return due
    return None


def record_payment(h: OtherHolding, today: date, due_on: date | None = None) -> date:
    """Record the premium due on `due_on` (default: the first one to pay) as paid, with every
    earlier one, and move `next_due_on` to the premium after it. Returns the date paid for.
    Raises ValueError (plain words) when there is nothing to pay or the date is not a premium date."""
    sched = _premium_schedule(h)
    if sched is None:
        raise ValueError("This policy has no regular premium to mark as paid")
    first, step, day = sched
    if due_on is None:
        due_on = next_premium(h, today)
        if due_on is None:
            raise ValueError("No premium is left to pay on this policy")
    i = 0
    while add_months(first, i * step, day) < due_on:
        i += 1
    if add_months(first, i * step, day) != due_on or not _premium_left(h, due_on):
        raise ValueError("That is not one of this policy's premium dates")
    if h.last_paid_on and due_on <= h.last_paid_on:
        raise ValueError("That premium is already recorded as paid")
    h.next_due_on = add_months(first, (i + 1) * step, day)
    h.last_paid_on = due_on
    return due_on


def annual_premium(h: OtherHolding) -> Decimal:
    if h.kind != "insurance" or not h.premium or h.status != "active" or h.premium_frequency not in FREQ_MONTHS:
        return Decimal(0)
    return Decimal(h.premium) * 12 / FREQ_MONTHS[h.premium_frequency]


def money_back_rows(h: OtherHolding) -> list[tuple[date, Decimal]]:
    out = []
    for item in h.money_back or []:
        try:
            out.append((date.fromisoformat(str(item["on"])), Decimal(str(item["amount"]))))
        except (KeyError, TypeError, ValueError, ArithmeticError):
            continue
    return sorted(out)


@dataclass
class Event:
    what: str  # premium | maturity | money_back
    on: date
    amount: Decimal | None
    overdue: bool = False


def events(h: OtherHolding, today: date, until: date, grace_days: int | None = None) -> list[Event]:
    """Premiums due (a missed one within the grace period, and the next one after it), maturities
    and money-back payouts from today to `until`."""
    if h.status != "active":
        return []
    out: list[Event] = []
    due = next_premium(h, today, grace_days)
    if due is not None and due <= until:
        out.append(Event("premium", due, Decimal(h.premium), overdue=due < today))
    if due is not None and due < today:
        # a missed premium does not hide the next one: warn about it ahead as usual
        coming = upcoming_premium(h, today)
        if coming is not None and coming <= until:
            out.append(Event("premium", coming, Decimal(h.premium)))
    if h.kind in MATURING_KINDS and h.maturity_on and today <= h.maturity_on <= until:
        out.append(Event("maturity", h.maturity_on, work_out(h, today).maturity_value))
    if h.kind == "insurance":
        out += [Event("money_back", on, amount) for on, amount in money_back_rows(h) if today <= on <= until]
    return sorted(out, key=lambda e: e.on)


# ---------------------------------------------------------------- the snapshot into other_assets

def sync_one(db: Session, h: OtherHolding, today: date) -> str:
    """Write the holding's value into its other_assets row: "written", "removed" or "none".
    Flushes; the caller commits."""
    value = value_of(h, today)
    asset = db.get(OtherAsset, h.other_asset_id) if h.other_asset_id else None
    if asset is not None and asset.client_id != h.client_id:
        asset = None  # never write into another investor's row
    if value is None:
        if asset is not None:
            db.delete(asset)
        h.other_asset_id, h.snapshot_on = None, today
        db.flush()
        return "removed" if asset is not None else "none"
    if asset is None:
        asset = OtherAsset(client_id=h.client_id, kind="asset", category=category_of(h), name=h.name[:160],
                           value=value, as_on=today)
        db.add(asset)
        db.flush()
        h.other_asset_id = asset.id
    asset.kind, asset.category, asset.name = "asset", category_of(h), h.name[:160]
    asset.platform = (h.provider or None) and h.provider[:80]
    asset.value = value
    asset.as_on = work_out(h, today).as_on
    h.snapshot_on = today
    db.flush()
    return "written"


def remove_snapshot(db: Session, h: OtherHolding) -> None:
    """Delete the holding's other_assets row (before deleting the holding). Flushes."""
    if h.other_asset_id:
        asset = db.get(OtherAsset, h.other_asset_id)
        if asset is not None and asset.client_id == h.client_id:
            db.delete(asset)
        h.other_asset_id = None
        db.flush()


def lock_firm(db: Session, firm_id: int) -> None:
    """One writer of a firm's holdings at a time, until the transaction ends: the snapshot and
    every API save take it, so a save never lands in the middle of a snapshot (which would write
    back a stale value, or link two other_assets rows to one holding)."""
    db.execute(select(func.pg_advisory_xact_lock(7_430_000_000 + int(firm_id))))


def sync_firm(db: Session, firm_id: int, today: date | None = None) -> dict:
    """Every holding of the firm, closed ones included (their rows are removed). Takes the firm's
    lock; a holding that fails is logged and skipped, the rest still written. Flushes."""
    today = today or today_ist()
    lock_firm(db, firm_id)
    counts = {"written": 0, "removed": 0, "none": 0, "failed": 0}
    rows = db.scalars(
        select(OtherHolding).join(Client, Client.id == OtherHolding.client_id)
        .where(OtherHolding.firm_id == firm_id, Client.firm_id == firm_id).order_by(OtherHolding.id)
    ).all()
    for h in rows:
        hid = h.id
        try:
            with db.begin_nested():
                counts[sync_one(db, h, today)] += 1
        except Exception:  # one bad row must not stop the firm's snapshot
            log.exception("other holding %s: snapshot failed", hid)
            counts["failed"] += 1
    return {**counts, "date": today.isoformat()}


# ---------------------------------------------------------------- checking what was entered

def problems(h: OtherHolding) -> list[str]:
    """What is missing or wrong for the holding's kind, in plain words (empty when fine)."""
    out: list[str] = []
    k = h.kind
    if k not in KINDS:
        return ["Choose what kind of holding this is"]
    if k in SUBTYPES and h.subtype and h.subtype not in SUBTYPES[k]:
        out.append(f"Choose one of: {', '.join(SUBTYPES[k].values())}")
    if k == "insurance" and not h.subtype:
        out.append("Choose the type of policy: life, health, motor or other")
    if h.rate is not None and not (0 <= h.rate <= 30):
        out.append("The interest rate must be between 0% and 30% a year")
    if h.compounding is not None and h.compounding not in COMPOUNDING:
        out.append("Compounding must be monthly, quarterly, half-yearly, yearly or simple")
    if h.payout is not None and h.payout not in PAYOUTS:
        out.append("Interest is either kept in the deposit (cumulative) or paid out")
    if h.start_on and h.maturity_on and h.maturity_on <= h.start_on:
        out.append("The maturity date must come after the start date")
    if k == "insurance":
        if h.premium_frequency is not None and h.premium_frequency not in PREMIUM_FREQUENCIES:
            out.append("Premiums are paid monthly, quarterly, half-yearly, yearly or once")
        if h.premium and h.premium_frequency in FREQ_MONTHS and not h.next_due_on:
            out.append("Enter the date the next premium is due")
        for item in h.money_back or []:
            if not isinstance(item, dict) or "on" not in item or "amount" not in item:
                out.append("Each money-back payout needs a date and an amount")
                break
    elif k == "fd":
        out += _need(h, principal="the amount deposited", rate="the interest rate", start_on="the start date",
                     maturity_on="the maturity date")
    elif k == "rd":
        out += _need(h, instalment="the monthly instalment", rate="the interest rate", start_on="the start date",
                     maturity_on="the maturity date")
    elif k in ("bond", "small_savings"):
        if h.current_value is None:
            out += _need(h, principal="the amount invested", start_on="the date it was bought")
    elif k == "shares":
        out += _need(h, quantity="the number of shares or units", price="the price per share or unit")
    elif k in HAND_VALUE_KINDS:
        out += _need(h, current_value="the current balance or value")
    for field in ("premium", "sum_assured", "maturity_amount", "principal", "instalment", "current_value", "quantity", "price"):
        v = getattr(h, field)
        if v is not None and v < 0:
            out.append("Amounts cannot be negative")
            break
    return out


def _need(h: OtherHolding, **fields: str) -> list[str]:
    missing = [label for name, label in fields.items() if getattr(h, name) in (None, "")]
    return [f"Enter {', '.join(missing[:-1]) + ' and ' + missing[-1] if len(missing) > 1 else missing[0]}"] if missing else []
