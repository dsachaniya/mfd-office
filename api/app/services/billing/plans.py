"""Plans: priced by the number of clients, edited by the platform owner.

The defaults below are only the first rows written to an empty `plans` table; after that the
owner changes names, prices, limits and flags in /admin/plans and nothing here is read again.
Prices are placeholders the owner sets. Yearly is ten months' price (two months free).

Every charge, GST included, must stay at or under ₹15,000: up to that amount a recurring
e-mandate (UPI AutoPay, cards under the RBI e-mandate rules) charges without the payer having to
approve it. The cap is per charge, so it applies to a yearly price too. A plan whose yearly price
would go over it is sold monthly only: its yearly price is 0 (Growth and Pro by default), and
checkout refuses yearly for it (`cycle_available`).
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import Connection
from sqlalchemy.orm import Session

from ...integrations.razorpay import billing_settings
from ...model_parts.billing import Plan

E_MANDATE_CAP_PAISE = 15_000 * 100  # per charge, GST included
LIMITS = ("max_clients", "max_staff", "max_investor_logins", "max_arns", "max_storage_mb")
LIMIT_LABELS = {
    "max_clients": "clients",
    "max_staff": "team logins",
    "max_investor_logins": "investor logins",
    "max_arns": "ARNs",
    "max_storage_mb": "MB of file storage",
}
FEATURES = {
    "branded_link": "Branded sign-in link",
    "rta_auto_import": "Registrar files read by email",
    "campaigns": "Email campaigns",
    "business_reports": "Business reports",
    "priority_support": "Priority support",
}


def _yearly(monthly_rupees: int) -> int:
    """Ten months' price, or 0 (monthly only) when a year with GST would go over the ₹15,000 cap."""
    paise = monthly_rupees * 10 * 100
    return paise if paise * (100 + billing_settings.billing_gst_percent) // 100 <= E_MANDATE_CAP_PAISE else 0


DEFAULT_PLANS: list[dict[str, Any]] = [
    {"code": "free", "name": "Free", "description": "For a new practice: up to 25 clients.", "sort_order": 10,
     "price_monthly_paise": 0, "price_yearly_paise": 0,
     "max_clients": 25, "max_staff": 1, "max_investor_logins": 25, "max_arns": 1, "max_storage_mb": 500,
     "features": {"branded_link": True, "rta_auto_import": False, "campaigns": False, "business_reports": False,
                  "priority_support": False}},
    {"code": "starter", "name": "Starter", "description": "Up to 150 clients.", "sort_order": 20,
     "price_monthly_paise": 999 * 100, "price_yearly_paise": _yearly(999),
     "max_clients": 150, "max_staff": 3, "max_investor_logins": 150, "max_arns": 2, "max_storage_mb": 2_000,
     "features": {"branded_link": True, "rta_auto_import": True, "campaigns": True, "business_reports": False,
                  "priority_support": False}},
    {"code": "growth", "name": "Growth", "description": "Up to 500 clients.", "sort_order": 30,
     "price_monthly_paise": 2_499 * 100, "price_yearly_paise": _yearly(2_499),
     "max_clients": 500, "max_staff": 10, "max_investor_logins": 500, "max_arns": 5, "max_storage_mb": 10_000,
     "features": {"branded_link": True, "rta_auto_import": True, "campaigns": True, "business_reports": True,
                  "priority_support": False}},
    {"code": "pro", "name": "Pro", "description": "Up to 2,000 clients.", "sort_order": 40,
     "price_monthly_paise": 5_999 * 100, "price_yearly_paise": _yearly(5_999),
     "max_clients": 2_000, "max_staff": 25, "max_investor_logins": 2_000, "max_arns": 10, "max_storage_mb": 50_000,
     "features": {"branded_link": True, "rta_auto_import": True, "campaigns": True, "business_reports": True,
                  "priority_support": True}},
    {"code": "enterprise", "name": "Enterprise", "description": "Above 2,000 clients. Talk to us.", "sort_order": 50,
     "price_monthly_paise": 0, "price_yearly_paise": 0, "contact_only": True,
     "max_clients": None, "max_staff": None, "max_investor_logins": None, "max_arns": None, "max_storage_mb": None,
     "features": {k: True for k in FEATURES}},
]


def ensure_default_plans(bind: Session | Connection) -> int:
    """Write the default plans when the table is empty. Safe to run twice at once. Returns rows added."""
    if bind.execute(select(func.count()).select_from(Plan.__table__)).scalar_one():
        return 0
    added = 0
    for row in DEFAULT_PLANS:
        values = {"contact_only": False, "is_public": True, "is_active": True, **row}
        result = bind.execute(pg_insert(Plan.__table__).values(**values).on_conflict_do_nothing(index_elements=["code"]))
        added += result.rowcount or 0
    return added


def with_gst(paise: int) -> int:
    """A price before GST, with GST added, rounded to the rupee as Razorpay will charge it."""
    total = paise * (100 + billing_settings.billing_gst_percent) / 100
    return int(round(total / 100.0)) * 100


def _cap_before_gst() -> int:
    """The highest price in rupees, before GST, that stays within the cap with GST."""
    return int(E_MANDATE_CAP_PAISE * 100 / (100 + billing_settings.billing_gst_percent) / 100)


def price_problem(monthly_paise: int, yearly_paise: int) -> str | None:
    if monthly_paise < 0 or yearly_paise < 0:
        return "Prices cannot be negative"
    if with_gst(monthly_paise) > E_MANDATE_CAP_PAISE:
        return (f"Keep the monthly price at or under ₹{_cap_before_gst():,} before GST (₹15,000 with GST), "
                "so the monthly auto-debit needs no approval from the agent each month")
    if with_gst(yearly_paise) > E_MANDATE_CAP_PAISE:
        return (f"Keep the yearly price at or under ₹{_cap_before_gst():,} before GST (₹15,000 with GST): a bigger "
                "yearly charge needs the agent to approve it each year, and an unapproved renewal fails. "
                "Set it to 0 to sell this plan monthly only")
    return None


def cycle_available(plan: Plan, cycle: str) -> bool:
    """Whether the plan can be paid for on this cycle: a price above 0 and, with GST, within the cap."""
    price = price_for(plan, cycle) or 0
    return price > 0 and with_gst(price) <= E_MANDATE_CAP_PAISE


def monthly_equivalent(plan: Plan, cycle: str) -> int:
    """What the plan brings in per month, before GST, in paise (for MRR and upgrade checks)."""
    if cycle == "yearly":
        return round((plan.price_yearly_paise or 0) / 12)
    return plan.price_monthly_paise or 0


def price_for(plan: Plan, cycle: str) -> int:
    return plan.price_yearly_paise if cycle == "yearly" else plan.price_monthly_paise


def is_free(plan: Plan) -> bool:
    return not plan.contact_only and (plan.price_monthly_paise or 0) == 0 and (plan.price_yearly_paise or 0) == 0


def by_code(db: Session, code: str) -> Plan | None:
    return db.scalar(select(Plan).where(Plan.code == code))


def for_razorpay(db: Session, razorpay_plan_id: str | None) -> tuple[Plan, str] | None:
    """Our plan and cycle for a Razorpay plan id."""
    if not razorpay_plan_id:
        return None
    plan = db.scalar(select(Plan).where(Plan.razorpay_plan_monthly == razorpay_plan_id))
    if plan is not None:
        return plan, "monthly"
    plan = db.scalar(select(Plan).where(Plan.razorpay_plan_yearly == razorpay_plan_id))
    if plan is not None:
        return plan, "yearly"
    return None


def razorpay_id(plan: Plan, cycle: str) -> str | None:
    """The Razorpay plan id for the cycle. Ids made by the practice (mock) Razorpay do not count
    once BILLING_MODE is test or live."""
    value = plan.razorpay_plan_yearly if cycle == "yearly" else plan.razorpay_plan_monthly
    if value and value.startswith("plan_mock") and not billing_settings.is_mock:
        return None
    return value


def rupees(paise: int | None) -> float | None:
    return None if paise is None else round(paise / 100, 2)


def plan_json(plan: Plan, *, admin: bool = False) -> dict:
    out = {
        "id": plan.id, "code": plan.code, "name": plan.name, "description": plan.description,
        "price_monthly": rupees(plan.price_monthly_paise), "price_yearly": rupees(plan.price_yearly_paise),
        "price_monthly_with_gst": rupees(with_gst(plan.price_monthly_paise)),
        "price_yearly_with_gst": rupees(with_gst(plan.price_yearly_paise)),
        "gst_percent": billing_settings.billing_gst_percent,
        "limits": {k.removeprefix("max_"): getattr(plan, k) for k in LIMITS},
        "features": {k: bool((plan.features or {}).get(k)) for k in FEATURES} | {
            k: v for k, v in (plan.features or {}).items() if k not in FEATURES},
        "contact_only": plan.contact_only, "is_free": is_free(plan), "sort_order": plan.sort_order,
        "monthly_available": cycle_available(plan, "monthly"), "yearly_available": cycle_available(plan, "yearly"),
    }
    if admin:
        out.update(is_public=plan.is_public, is_active=plan.is_active,
                   razorpay_plan_monthly=plan.razorpay_plan_monthly, razorpay_plan_yearly=plan.razorpay_plan_yearly)
    return out


def public_plans(db: Session) -> list[Plan]:
    ensure_default_plans(db)
    return list(db.scalars(select(Plan).where(Plan.is_active.is_(True), Plan.is_public.is_(True)).order_by(Plan.sort_order, Plan.id)))
