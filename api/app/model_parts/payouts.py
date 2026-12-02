"""Sub-broker payouts, RM incentives and commission invoices to AMCs (package P45).

Payouts
- `payout_categories`  named groups of brokerage line types (Trail = trail; Upfront = upfront and
                       clawback; Incentive = incentive), so a rule can say "40 % of trail".
- `payout_rules`       the rule master: what share of the brokerage goes to a sub-broker, for a
                       sub-broker (or all), a category (or all) and an AMC (or all), from
                       `effective_from` to `effective_to` (open when empty). `basis` is gross or net
                       brokerage; `strip_gst` takes the GST out first (× 100/118) when the fund house
                       paid the brokerage with GST included.
- `rm_incentive_rules` a relationship manager's share of the brokerage on their clients: one rate for
                       business dated before the client was assigned to them, another for business
                       after. For one client, for one RM (all their clients) or for every RM.
- `payout_runs`        one processed month: draft → verified → posted. A posted month is reversed
                       (kept, marked reversed) before it can be processed again. At most one run per
                       firm and month that is not reversed.
- `payout_payees`      a run's total per sub-broker or RM, with TDS and the payment made.
- `payout_lines`       every brokerage line's share in a run, copied in so a posted run never changes
                       when brokerage lines are re-imported or deleted.
- `payout_rm_starts`   the day each client's current RM took the client, for the before/after split of
                       RM incentives. Kept here because `client_assignments.assigned_at` moves on every
                       update of the row (a new sub-broker, branch or source) even when the RM stays.
                       Written by the after_flush listener below whenever an assignment row is saved
                       with a different RM, so no other package has to call it.

Commission invoices
- `commission_invoice_profiles` the firm's own GST details for invoicing AMCs and its invoice series prefix.
- `amc_gst_details`             each AMC's GSTIN, state and address, as the firm bills it.
- `commission_invoice_sequences` the last number used per firm, series and financial year (no gaps).
- `commission_invoices`         one tax invoice per AMC and month, its parties and amounts copied in
                                when it is issued.
"""

from __future__ import annotations

import logging
from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo
from decimal import Decimal

from sqlalchemy import (
    JSON, Boolean, CheckConstraint, Date, DateTime, ForeignKey, Index, Integer, Numeric, String, Text, UniqueConstraint,
    func,
)
from sqlalchemy import event, inspect
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Mapped, Session, mapped_column

from app.db import Base
from app.model_parts.hierarchy import ClientAssignment

Money = Numeric(18, 2)
Rate = Numeric(7, 4)

RUN_STATUSES = ("draft", "verified", "posted", "reversed")
PAYEE_KINDS = ("subbroker", "rm")
BASES = ("gross", "net")
INVOICE_STATUSES = ("issued", "cancelled")


class PayoutCategory(Base):
    __tablename__ = "payout_categories"
    __table_args__ = (UniqueConstraint("firm_id", "name", name="uq_payout_categories_firm_name"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(60))
    line_types: Mapped[list] = mapped_column(JSON, default=list)  # ["trail"], ["upfront", "clawback"] ...
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class PayoutRule(Base):
    __tablename__ = "payout_rules"
    __table_args__ = (
        CheckConstraint("percent >= 0 AND percent <= 100", name="ck_payout_rules_percent"),
        CheckConstraint("basis IN ('gross', 'net')", name="ck_payout_rules_basis"),
        CheckConstraint("effective_to IS NULL OR effective_to >= effective_from", name="ck_payout_rules_dates"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), index=True)
    sub_broker_id: Mapped[int | None] = mapped_column(ForeignKey("sub_brokers.id", ondelete="CASCADE"), index=True)
    category_id: Mapped[int | None] = mapped_column(ForeignKey("payout_categories.id", ondelete="CASCADE"), index=True)
    amc_id: Mapped[int | None] = mapped_column(ForeignKey("amcs.id", ondelete="CASCADE"))
    percent: Mapped[Decimal] = mapped_column(Rate)
    basis: Mapped[str] = mapped_column(String(5), default="gross", server_default="gross")
    strip_gst: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    effective_from: Mapped[date] = mapped_column(Date)
    effective_to: Mapped[date | None] = mapped_column(Date)
    note: Mapped[str | None] = mapped_column(String(200))
    created_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class RmIncentiveRule(Base):
    __tablename__ = "rm_incentive_rules"
    __table_args__ = (
        CheckConstraint("rate_before >= 0 AND rate_before <= 100 AND rate_after >= 0 AND rate_after <= 100",
                        name="ck_rm_incentive_rules_rates"),
        CheckConstraint("basis IN ('gross', 'net')", name="ck_rm_incentive_rules_basis"),
        CheckConstraint("effective_to IS NULL OR effective_to >= effective_from", name="ck_rm_incentive_rules_dates"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), index=True)
    rm_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    # a rate for one client goes with the client
    client_id: Mapped[int | None] = mapped_column(ForeignKey("clients.id", ondelete="CASCADE"), index=True)
    rate_before: Mapped[Decimal] = mapped_column(Rate)  # per cent of the brokerage on business dated before assignment
    rate_after: Mapped[Decimal] = mapped_column(Rate)  # ... and on or after the day the client was assigned
    basis: Mapped[str] = mapped_column(String(5), default="gross", server_default="gross")
    strip_gst: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    effective_from: Mapped[date] = mapped_column(Date)
    effective_to: Mapped[date | None] = mapped_column(Date)
    note: Mapped[str | None] = mapped_column(String(200))
    created_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class PayoutRun(Base):
    __tablename__ = "payout_runs"
    __table_args__ = (
        CheckConstraint("status IN ('draft', 'verified', 'posted', 'reversed')", name="ck_payout_runs_status"),
        # one live run per month: a posted month must be reversed before it is processed again
        Index("uq_payout_runs_firm_month_live", "firm_id", "month", unique=True, postgresql_where="status <> 'reversed'"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), index=True)
    month: Mapped[date] = mapped_column(Date)  # first of the month the brokerage is for
    status: Mapped[str] = mapped_column(String(10), default="draft", server_default="draft")
    gst_percent: Mapped[Decimal] = mapped_column(Rate)  # what "strip GST" divided by (100 + this)
    tds_percent: Mapped[Decimal] = mapped_column(Rate)  # deducted from sub-broker payouts (section 194H)
    line_count: Mapped[int] = mapped_column(Integer, default=0)
    brokerage: Mapped[Decimal] = mapped_column(Money, default=0)  # gross brokerage of the lines read
    subbroker_payout: Mapped[Decimal] = mapped_column(Money, default=0)
    rm_incentive: Mapped[Decimal] = mapped_column(Money, default=0)
    tds: Mapped[Decimal] = mapped_column(Money, default=0)
    # paid on runs for this month since reversed (carried onto the payees); net_payable is after it
    already_paid: Mapped[Decimal] = mapped_column(Money, default=0, server_default="0")
    net_payable: Mapped[Decimal] = mapped_column(Money, default=0)
    # lines left out and why: {"unpaid": {"lines": 2, "amount": 75.0}, "no_rule": ..., "no_subbroker": ...}
    skipped: Mapped[dict | None] = mapped_column(JSON)
    processed_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    processed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    verified_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    posted_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    posted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reversed_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    reversed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reversal_reason: Mapped[str | None] = mapped_column(String(300))


class PayoutPayee(Base):
    __tablename__ = "payout_payees"
    __table_args__ = (CheckConstraint("kind IN ('subbroker', 'rm')", name="ck_payout_payees_kind"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("payout_runs.id", ondelete="CASCADE"), index=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(String(10))
    sub_broker_id: Mapped[int | None] = mapped_column(ForeignKey("sub_brokers.id", ondelete="SET NULL"), index=True)
    rm_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), index=True)
    payee_name: Mapped[str] = mapped_column(String(160))  # copied in: the run reads the same after a rename
    payee_code: Mapped[str | None] = mapped_column(String(30))
    lines: Mapped[int] = mapped_column(Integer, default=0)
    brokerage: Mapped[Decimal] = mapped_column(Money, default=0)  # gross brokerage of their lines
    payout: Mapped[Decimal] = mapped_column(Money, default=0)
    tds_percent: Mapped[Decimal] = mapped_column(Rate, default=0)
    tds: Mapped[Decimal] = mapped_column(Money, default=0)
    net: Mapped[Decimal] = mapped_column(Money, default=0)  # payout - TDS
    # paid to this payee for the same month on runs since reversed; net_payable = net - already_paid
    already_paid: Mapped[Decimal] = mapped_column(Money, default=0, server_default="0")
    net_payable: Mapped[Decimal] = mapped_column(Money, default=0, server_default="0")
    paid_on: Mapped[date | None] = mapped_column(Date)
    payment_mode: Mapped[str | None] = mapped_column(String(20))  # NEFT, IMPS, cheque ...
    payment_ref: Mapped[str | None] = mapped_column(String(60))


class PayoutLine(Base):
    __tablename__ = "payout_lines"
    __table_args__ = (
        CheckConstraint("kind IN ('subbroker', 'rm')", name="ck_payout_lines_kind"),
        Index("ix_payout_lines_run_payee", "run_id", "payee_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("payout_runs.id", ondelete="CASCADE"))
    payee_id: Mapped[int] = mapped_column(ForeignKey("payout_payees.id", ondelete="CASCADE"), index=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(String(10))
    brokerage_line_id: Mapped[int | None] = mapped_column(ForeignKey("brokerage_lines.id", ondelete="SET NULL"), index=True)
    client_id: Mapped[int | None] = mapped_column(ForeignKey("clients.id", ondelete="SET NULL"), index=True)
    category_id: Mapped[int | None] = mapped_column(ForeignKey("payout_categories.id", ondelete="SET NULL"))
    rule_id: Mapped[int | None] = mapped_column(ForeignKey("payout_rules.id", ondelete="SET NULL"), index=True)
    rm_rule_id: Mapped[int | None] = mapped_column(ForeignKey("rm_incentive_rules.id", ondelete="SET NULL"), index=True)
    amc_id: Mapped[int | None] = mapped_column(ForeignKey("amcs.id", ondelete="SET NULL"))
    scheme_name: Mapped[str | None] = mapped_column(String(300))
    line_type: Mapped[str] = mapped_column(String(10))
    line_date: Mapped[date | None] = mapped_column(Date)  # the transaction date, else the brokerage month
    amount: Mapped[Decimal] = mapped_column(Money)  # the line's gross or net, as the rule's basis says
    gst_stripped: Mapped[bool] = mapped_column(Boolean, default=False)
    base: Mapped[Decimal] = mapped_column(Money)  # amount, less GST when stripped
    percent: Mapped[Decimal] = mapped_column(Rate)
    phase: Mapped[str | None] = mapped_column(String(6))  # RM lines: before | after the client was assigned
    payout: Mapped[Decimal] = mapped_column(Money)


# ---------------------------------------------------------------- commission invoices

class CommissionInvoiceProfile(Base):
    __tablename__ = "commission_invoice_profiles"

    firm_id: Mapped[int] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), primary_key=True)
    legal_name: Mapped[str] = mapped_column(String(160))
    address: Mapped[str] = mapped_column(Text)
    gstin: Mapped[str] = mapped_column(String(15))
    state_code: Mapped[str] = mapped_column(String(2))
    prefix: Mapped[str] = mapped_column(String(5), default="CI", server_default="CI")  # the firm's own series
    sac: Mapped[str] = mapped_column(String(8), default="997152", server_default="997152")
    # True when the registrar's gross brokerage already includes GST: the invoice then works the tax back
    amounts_include_gst: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    signatory: Mapped[str | None] = mapped_column(String(120))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class AmcGstDetail(Base):
    __tablename__ = "amc_gst_details"
    __table_args__ = (UniqueConstraint("firm_id", "amc_id", name="uq_amc_gst_details_firm_amc"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), index=True)
    amc_id: Mapped[int] = mapped_column(ForeignKey("amcs.id", ondelete="CASCADE"))
    legal_name: Mapped[str | None] = mapped_column(String(200))
    gstin: Mapped[str | None] = mapped_column(String(15))
    state_code: Mapped[str] = mapped_column(String(2))
    address: Mapped[str | None] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class CommissionInvoiceSequence(Base):
    __tablename__ = "commission_invoice_sequences"

    firm_id: Mapped[int] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), primary_key=True)
    series: Mapped[str] = mapped_column(String(5), primary_key=True)
    fy: Mapped[str] = mapped_column(String(5), primary_key=True)  # "26-27"
    last_value: Mapped[int] = mapped_column(Integer, default=0, server_default="0")


class CommissionInvoice(Base):
    __tablename__ = "commission_invoices"
    __table_args__ = (
        CheckConstraint("status IN ('issued', 'cancelled')", name="ck_commission_invoices_status"),
        CheckConstraint("total = taxable + cgst + sgst + igst", name="ck_commission_invoices_total"),
        UniqueConstraint("firm_id", "number", name="uq_commission_invoices_firm_number"),
        UniqueConstraint("firm_id", "series", "fy", "seq", name="uq_commission_invoices_firm_seq"),
        Index("uq_commission_invoices_amc_month_issued", "firm_id", "amc_id", "month", unique=True,
              postgresql_where="status = 'issued'"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), index=True)
    amc_id: Mapped[int | None] = mapped_column(ForeignKey("amcs.id", ondelete="SET NULL"))
    month: Mapped[date] = mapped_column(Date)
    number: Mapped[str] = mapped_column(String(16))
    series: Mapped[str] = mapped_column(String(5))
    fy: Mapped[str] = mapped_column(String(5))
    seq: Mapped[int] = mapped_column(Integer)
    issued_on: Mapped[date] = mapped_column(Date)
    status: Mapped[str] = mapped_column(String(10), default="issued", server_default="issued")

    supplier_name: Mapped[str] = mapped_column(String(160))
    supplier_address: Mapped[str] = mapped_column(Text)
    supplier_gstin: Mapped[str] = mapped_column(String(15))
    supplier_state_code: Mapped[str] = mapped_column(String(2))
    signatory: Mapped[str | None] = mapped_column(String(120))
    buyer_name: Mapped[str] = mapped_column(String(200))
    buyer_address: Mapped[str | None] = mapped_column(Text)
    buyer_gstin: Mapped[str | None] = mapped_column(String(15))
    buyer_state_code: Mapped[str] = mapped_column(String(2))
    place_of_supply: Mapped[str] = mapped_column(String(2))

    sac: Mapped[str] = mapped_column(String(8))
    rate_percent: Mapped[Decimal] = mapped_column(Rate)
    amounts_include_gst: Mapped[bool] = mapped_column(Boolean, default=False)
    taxable: Mapped[Decimal] = mapped_column(Money)
    cgst: Mapped[Decimal] = mapped_column(Money, default=0)
    sgst: Mapped[Decimal] = mapped_column(Money, default=0)
    igst: Mapped[Decimal] = mapped_column(Money, default=0)
    total: Mapped[Decimal] = mapped_column(Money)
    lines_total: Mapped[Decimal] = mapped_column(Money)  # the brokerage lines' gross, summed
    line_count: Mapped[int] = mapped_column(Integer)
    items: Mapped[list] = mapped_column(JSON)  # [{"type": "trail", "label": "Trail", "lines": 12, "amount": 1234.5}]

    issued_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    cancelled_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancel_reason: Mapped[str | None] = mapped_column(String(300))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class PayoutRmStart(Base):
    """The day the client's current RM took the client (India time). Goes with the client."""

    __tablename__ = "payout_rm_starts"

    client_id: Mapped[int] = mapped_column(ForeignKey("clients.id", ondelete="CASCADE"), primary_key=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), index=True)
    rm_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    since: Mapped[date] = mapped_column(Date)
    # seen: written when the RM was set; assigned_at: taken from client_assignments.assigned_at the first
    # time a payout run met the client (rows that predate this table), so it may be later than the truth
    source: Mapped[str] = mapped_column(String(12), default="seen", server_default="seen")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


log = logging.getLogger("app.payouts")
_IST = ZoneInfo("Asia/Kolkata")
_INDIA_TODAY = func.timezone("Asia/Kolkata", func.now()).cast(Date)
_OLD_KEY = "payouts.rm_start.old_assigned_at"


def _india_day(when: datetime | None) -> date | None:
    if when is None:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return when.astimezone(_IST).date()


@event.listens_for(Session, "before_flush")
def _keep_old_assigned_at(session: Session, flush_context, instances) -> None:
    """Before an assignment row is updated (which moves its assigned_at), keep the old value: for a row
    older than this table it is the best known day the RM took the client."""
    for o in session.dirty:
        if isinstance(o, ClientAssignment):
            st = inspect(o)
            old = st.committed_state.get("assigned_at", st.dict.get("assigned_at"))
            if isinstance(old, datetime) and o.client_id:
                session.info.setdefault(_OLD_KEY, {})[o.client_id] = old


@event.listens_for(Session, "after_flush")
def _note_rm_changes(session: Session, flush_context) -> None:
    """Start the RM's clock when an assignment row is saved with a different RM; the same RM keeps its
    day however often the rest of the row (sub-broker, branch, source) changes."""
    old_days = session.info.pop(_OLD_KEY, {})
    stmts = []
    for o in list(session.new) + list(session.dirty):
        if not isinstance(o, ClientAssignment):
            continue
        st = inspect(o)
        client_id, firm_id = st.dict.get("client_id"), st.dict.get("firm_id")
        if not client_id or not firm_id or "rm_user_id" not in st.dict:
            continue
        rm = st.dict["rm_user_id"]
        if o in session.new or st.attrs.rm_user_id.history.has_changes():
            # today, unless the caller set assigned_at itself (an import that knows the real day)
            given = [x for x in st.attrs.assigned_at.history.added or () if isinstance(x, datetime)]
            ins = pg_insert(PayoutRmStart).values(client_id=client_id, firm_id=firm_id, rm_user_id=rm,
                                                  since=_india_day(given[0]) if given else _INDIA_TODAY, source="seen")
            stmts.append(ins.on_conflict_do_update(
                index_elements=["client_id"],
                set_={"rm_user_id": ins.excluded.rm_user_id, "firm_id": ins.excluded.firm_id,
                      "since": ins.excluded.since, "source": "seen", "updated_at": func.now()},
                where=PayoutRmStart.rm_user_id.is_distinct_from(ins.excluded.rm_user_id)))
        elif rm is not None and old_days.get(client_id) is not None:
            # same RM, row older than this table: freeze the day before assigned_at moves on
            stmts.append(pg_insert(PayoutRmStart).values(
                client_id=client_id, firm_id=firm_id, rm_user_id=rm, since=_india_day(old_days[client_id]),
                source="assigned_at").on_conflict_do_nothing(index_elements=["client_id"]))
    if not stmts:
        return
    conn = session.connection()
    try:
        with conn.begin_nested():
            for stmt in stmts:
                conn.execute(stmt)
    except Exception:  # never let payouts' bookkeeping fail someone's assignment change
        log.exception("Could not note RM assignment days for payouts")
