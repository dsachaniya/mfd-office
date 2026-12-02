"""Subscription billing through Razorpay (package P21).

- `plans`: what the platform owner sells, priced by the number of clients. Prices are in paise,
  before GST. A NULL limit means no limit. Edited in /admin/plans, never hard-coded in the UI.
- `subscriptions`: one row per firm, the firm's current subscription. `status` mirrors Razorpay's
  subscription states (created, authenticated, active, pending, halted, cancelled, completed,
  paused, expired) plus our own `trial` for the 14 days a new firm gets without a card, and
  `unbilled` for a firm from before billing that has opened a checkout but not paid yet (it keeps
  full access and no limits, exactly like a firm with no row).
  A checkout the agent has opened but Razorpay has not confirmed lives in the `checkout_*`
  columns: status, plan and grace stay as they are until Razorpay says the mandate is set up
  (the authenticated or activated webhook, Checkout's signed handler, or the hourly reconcile).
- `payments`: every charge Razorpay reports, captured or failed; `invoice_status` tracks the GST
  invoice (made by the `invoice.create` job).
- `webhook_events`: each Razorpay webhook once (event id unique), with its raw body.
- `firm_billing_profiles`: who the GST invoice is made out to.

A firm with no `subscriptions` row (firms that existed before billing) is not billed and has no
limits. A firm made after billing gets a trial row as it is inserted (services/billing/limits.py).
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from ..db import Base

# Razorpay's subscription states, then our own: a trial with no Razorpay subscription yet, and a firm
# from before billing that has only opened a checkout (still not billed)
RAZORPAY_STATES = ("created", "authenticated", "active", "pending", "halted", "cancelled", "completed", "paused", "expired")
UNBILLED = "unbilled"
SUBSCRIPTION_STATES = ("trial", UNBILLED, *RAZORPAY_STATES)
CYCLES = ("monthly", "yearly")


class Plan(Base):
    __tablename__ = "plans"
    __table_args__ = (
        CheckConstraint("price_monthly_paise >= 0 AND price_yearly_paise >= 0", name="ck_plans_prices"),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    code: Mapped[str] = mapped_column(String(30), unique=True)
    name: Mapped[str] = mapped_column(String(60))
    description: Mapped[str | None] = mapped_column(String(300))
    # before GST, in paise; yearly is the whole year's price
    price_monthly_paise: Mapped[int] = mapped_column(BigInteger, default=0, server_default="0")
    price_yearly_paise: Mapped[int] = mapped_column(BigInteger, default=0, server_default="0")
    # NULL = no limit
    max_clients: Mapped[int | None] = mapped_column(Integer)
    max_staff: Mapped[int | None] = mapped_column(Integer)  # partner and staff logins
    max_investor_logins: Mapped[int | None] = mapped_column(Integer)
    max_arns: Mapped[int | None] = mapped_column(Integer)
    max_storage_mb: Mapped[int | None] = mapped_column(Integer)
    features: Mapped[dict] = mapped_column(JSON, default=dict)
    # the matching plans in Razorpay (made from /admin/plans)
    razorpay_plan_monthly: Mapped[str | None] = mapped_column(String(40))
    razorpay_plan_yearly: Mapped[str | None] = mapped_column(String(40))
    contact_only: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")  # "talk to us"
    is_public: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    sort_order: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class Subscription(Base):
    __tablename__ = "subscriptions"
    __table_args__ = (Index("ix_subscriptions_status", "status"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), unique=True)
    plan_id: Mapped[int] = mapped_column(ForeignKey("plans.id", ondelete="RESTRICT"), index=True)
    cycle: Mapped[str] = mapped_column(String(8), default="monthly", server_default="monthly")
    status: Mapped[str] = mapped_column(String(14), default="trial", server_default="trial")
    razorpay_subscription_id: Mapped[str | None] = mapped_column(String(40), unique=True)
    razorpay_customer_id: Mapped[str | None] = mapped_column(String(40))
    short_url: Mapped[str | None] = mapped_column(String(300))  # Razorpay's hosted payment page
    trial_ends_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    current_start: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    current_end: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # halted, cancelled, expired (or a trial that ran out) stays writable until then
    grace_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancel_at_period_end: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    # a downgrade waiting for the end of the paid period
    next_plan_id: Mapped[int | None] = mapped_column(ForeignKey("plans.id", ondelete="SET NULL"))
    next_cycle: Mapped[str | None] = mapped_column(String(8))
    # a checkout opened but not yet confirmed by Razorpay; promoted to razorpay_subscription_id
    # (with its plan and cycle) when Razorpay reports the mandate set up
    checkout_subscription_id: Mapped[str | None] = mapped_column(String(40), unique=True)
    checkout_plan_id: Mapped[int | None] = mapped_column(ForeignKey("plans.id", ondelete="SET NULL"))
    checkout_cycle: Mapped[str | None] = mapped_column(String(8))
    checkout_short_url: Mapped[str | None] = mapped_column(String(300))
    checkout_start_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))  # first charge; NULL = at once
    paid_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    last_event_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))  # newest Razorpay event applied
    reconciled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class Payment(Base):
    __tablename__ = "payments"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), index=True)
    subscription_id: Mapped[int | None] = mapped_column(ForeignKey("subscriptions.id", ondelete="SET NULL"), index=True)
    razorpay_payment_id: Mapped[str] = mapped_column(String(40), unique=True)
    razorpay_subscription_id: Mapped[str | None] = mapped_column(String(40))
    razorpay_invoice_id: Mapped[str | None] = mapped_column(String(40))
    plan_id: Mapped[int | None] = mapped_column(ForeignKey("plans.id", ondelete="SET NULL"))
    amount_paise: Mapped[int] = mapped_column(BigInteger)  # what was charged, GST included
    currency: Mapped[str] = mapped_column(String(3), default="INR", server_default="INR")
    status: Mapped[str] = mapped_column(String(12))  # captured | failed | authorized | refunded
    method: Mapped[str | None] = mapped_column(String(20))
    error: Mapped[str | None] = mapped_column(String(300))
    period_start: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    period_end: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # none (not captured) | queued (invoice.create enqueued) | done (the GST package made it)
    invoice_status: Mapped[str] = mapped_column(String(8), default="none", server_default="none")
    invoice_job_id: Mapped[int | None] = mapped_column(Integer)
    raw: Mapped[dict | None] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class WebhookEvent(Base):
    __tablename__ = "webhook_events"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    provider: Mapped[str] = mapped_column(String(20), default="razorpay", server_default="razorpay")
    event_id: Mapped[str] = mapped_column(String(80), unique=True)  # x-razorpay-event-id
    event: Mapped[str] = mapped_column(String(60))
    firm_id: Mapped[int | None] = mapped_column(ForeignKey("firms.id", ondelete="SET NULL"), index=True)
    raw_body: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(10), default="applied", server_default="applied")  # applied | ignored | failed
    note: Mapped[str | None] = mapped_column(String(300))
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class FirmBillingProfile(Base):
    __tablename__ = "firm_billing_profiles"
    firm_id: Mapped[int] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), primary_key=True)
    legal_name: Mapped[str] = mapped_column(String(160))
    address: Mapped[str] = mapped_column(Text)
    city: Mapped[str | None] = mapped_column(String(80))
    pincode: Mapped[str | None] = mapped_column(String(6))
    state_code: Mapped[str] = mapped_column(String(2))  # GST state code, "27" for Maharashtra
    gstin: Mapped[str | None] = mapped_column(String(15))
    billing_email: Mapped[str | None] = mapped_column(String(200))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


# The limit and trial listeners live with the billing service; importing them here registers them in
# every process that loads the models (API, worker, seed, CLI), not only where the router is loaded.
from ..services.billing import limits as _limits  # noqa: E402,F401
