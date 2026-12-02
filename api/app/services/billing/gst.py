"""GST tax invoices and credit notes for subscription charges, and the monthly GSTR-1 file.

Every captured Razorpay payment gets one tax invoice (`create_invoice`, run by the `invoice.create`
job that billing queues; the hourly `invoice.sweep` job picks up any payment still waiting). Every
refund gets a credit note (`create_credit_note`; `credit_refunds` in the sweep issues one for each
refund Razorpay reports, and the platform owner can issue one by hand).

Numbers: `<prefix>/<yy-yy>/<serial>` (MO/26-27/000123, credit notes MOC/26-27/000012), at most 16
characters, consecutive within each series and financial year (April to March, in India's time).
The serial comes from `gst_invoice_sequences` through an upsert whose row lock lasts until the
caller commits, so documents made at the same time take turns and a rolled-back one gives its number
back: no gaps and no duplicates.

Tax: the charge Razorpay took includes GST at BILLING_GST_PERCENT (18). The taxable value is worked
back from it and the tax is the rest, so the invoice adds up to exactly what was paid. The place of
supply is the buyer's state (`firm_billing_profiles.state_code`; the supplier's state when a firm
has no billing details): the same state as the supplier is CGST + SGST, half the rate each; another
state is IGST at the full rate.

Supplier details come from INVOICE_SUPPLIER_* settings, the buyer's from the firm's billing profile;
both are copied into the row when it is made, so an issued document never changes.

Test documents: only a payment taken while BILLING_MODE is live, with the supplier GSTIN set, gets a
real tax invoice. Anything else (Razorpay test mode, the mock, no GSTIN) gets a test document
(`practice=True`) numbered in its own series ("T" before the prefix: TMO/26-27/000001, TMOC/...),
which the PDF and the email say is a test payment and not a tax invoice. Test documents never take a
number from the real series and are left out of the GSTR-1 file and the month's totals.

Invoices are emailed to the firm's partners and billing address, kept INVOICE_RETENTION_MONTHS (72)
from the due date of that year's annual return, and survive the firm's deletion (`firm_id` is set
NULL; data_erasure.retain_billing_records also copies them out).
"""

from __future__ import annotations

import csv
import io
import logging
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from zoneinfo import ZoneInfo

from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import and_, false, func, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from ...integrations.razorpay import billing_settings
from ...integrations.storage import NotStored, get_storage, make_key
from ...model_parts.billing import FirmBillingProfile, Payment
from ...model_parts.invoices import GstInvoice, GstInvoiceSequence
from ...models import Firm
from . import gstin as gstin_rules
from . import invoice_pdf

log = logging.getLogger("app.billing.gst")
IST = ZoneInfo("Asia/Kolkata")
MAX_NUMBER = 16  # characters, the GST rule for invoice numbers
PREFIX = re.compile(r"^[A-Z0-9]{1,5}$")


class InvoiceSettings(BaseSettings):
    """INVOICE_* settings: who the platform is on its invoices, and how they are numbered."""

    model_config = SettingsConfigDict(env_file=".env", env_prefix="INVOICE_", extra="ignore")

    supplier_legal_name: str = "MFD Office"  # INVOICE_SUPPLIER_LEGAL_NAME
    supplier_address: str = ""  # INVOICE_SUPPLIER_ADDRESS (one line, or several with \n)
    supplier_gstin: str = ""  # INVOICE_SUPPLIER_GSTIN; empty = test documents only
    supplier_state_code: str = "27"  # INVOICE_SUPPLIER_STATE_CODE (GST state code, 27 = Maharashtra)
    supplier_email: str = ""  # INVOICE_SUPPLIER_EMAIL, printed on the invoice
    signatory: str = "Authorised signatory"  # INVOICE_SIGNATORY
    sac: str = "998315"  # INVOICE_SAC: hosting and IT infrastructure provisioning (software as a service)
    description: str = "MFD Office subscription"  # INVOICE_DESCRIPTION, before the plan's name
    prefix: str = "MO"  # INVOICE_PREFIX, tax invoices
    credit_prefix: str = "MOC"  # INVOICE_CREDIT_PREFIX, credit notes
    retention_months: int = 72  # INVOICE_RETENTION_MONTHS
    email: bool = True  # INVOICE_EMAIL: email each document to the firm
    b2cl_limit_rupees: int = 100_000  # INVOICE_B2CL_LIMIT_RUPEES: GSTR-1 B2C large, inter-state above this

    @property
    def gstin_missing(self) -> bool:
        return not self.supplier_gstin.strip()

    def problems(self, env: str, billing_mode: str | None = None) -> list[str]:
        """What production must set before live charges are invoiced. In test mode every document is
        a test one in its own series, so the supplier details are only demanded for live mode."""
        found = []
        for name, value in (("INVOICE_PREFIX", self.prefix), ("INVOICE_CREDIT_PREFIX", self.credit_prefix)):
            if not PREFIX.match(value or ""):
                found.append(f"{name} must be 1 to 5 capital letters or digits")
        series = [self.prefix, self.credit_prefix, practice_series(self.prefix), practice_series(self.credit_prefix)]
        if self.prefix == self.credit_prefix:
            found.append("INVOICE_PREFIX and INVOICE_CREDIT_PREFIX must differ: credit notes have their own series")
        elif len(set(series)) < 4:
            found.append("INVOICE_PREFIX and INVOICE_CREDIT_PREFIX must not match each other's test series (T before the prefix)")
        if not re.fullmatch(r"[0-9]{4,8}", self.sac or ""):
            found.append("INVOICE_SAC must be a SAC code of 4 to 8 digits")
        if self.supplier_state_code not in gstin_rules.STATES:
            found.append(f"INVOICE_SUPPLIER_STATE_CODE {self.supplier_state_code} is not a GST state code")
        if env.lower() != "prod" or (billing_mode or billing_settings.mode) != "live":
            return found
        if not self.supplier_gstin.strip():
            found.append("INVOICE_SUPPLIER_GSTIN is not set: live payments would get test documents, not tax invoices")
        else:
            problem = gstin_rules.problem(self.supplier_gstin, self.supplier_state_code)
            if problem:
                found.append(f"INVOICE_SUPPLIER_GSTIN: {problem}")
        if not self.supplier_address.strip():
            found.append("INVOICE_SUPPLIER_ADDRESS is not set")
        if not self.supplier_legal_name.strip() or self.supplier_legal_name == "MFD Office":
            found.append("INVOICE_SUPPLIER_LEGAL_NAME is not set to the registered legal name")
        return found


invoice_settings = InvoiceSettings()


def practice_series(series: str) -> str:
    """The test series beside a real one: MO -> TMO, MOC -> TMOC (at most 5 characters)."""
    return f"T{series}"[:5]


def practice_reason(mode: str | None = None) -> str | None:
    """Why documents made now would be test ones, or None when they are real tax invoices."""
    mode = mode or billing_settings.mode
    if mode != "live":
        return f"Payments run in Razorpay's {mode} mode, so each one gets a test document in its own series, not a tax invoice."
    if invoice_settings.gstin_missing:
        return "The platform's GSTIN is not set, so each payment gets a test document in its own series, not a tax invoice."
    return None


def is_practice() -> bool:
    return practice_reason() is not None


class InvoiceError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


# ---------------------------------------------------------------- dates, numbers, words

def now_utc() -> datetime:
    return datetime.now(UTC)


def india_date(when: datetime | None = None) -> date:
    when = when or now_utc()
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return when.astimezone(IST).date()


def fy_of(day: date) -> str:
    """The financial year (April to March) as "26-27"."""
    start = day.year if day.month >= 4 else day.year - 1
    return f"{start % 100:02d}-{(start + 1) % 100:02d}"


def retain_until(day: date, months: int | None = None) -> date:
    """72 months from the due date of the year's annual return (31 December after the year ends)."""
    months = invoice_settings.retention_months if months is None else months
    start = day.year if day.month >= 4 else day.year - 1
    due = date(start + 1, 12, 31)  # FY 26-27 ends 31 March 2027; its annual return is due 31 December 2027
    years, extra = divmod(months, 12)
    month = due.month + extra
    year = due.year + years + (month - 1) // 12
    month = (month - 1) % 12 + 1
    return date(year, month, 28 if month == 2 else (30 if month in (4, 6, 9, 11) else 31))


def format_number(prefix: str, fy: str, seq: int) -> str:
    digits = min(6, MAX_NUMBER - len(prefix) - len(fy) - 2)
    if digits < 4 or not PREFIX.match(prefix):
        raise InvoiceError(f"The invoice prefix {prefix!r} must be 1 to 5 capital letters or digits", 500)
    number = f"{prefix}/{fy}/{seq:0{digits}d}"
    if len(number) > MAX_NUMBER:
        raise InvoiceError(f"The {prefix} series for {fy} has run out of numbers: choose a new prefix", 500)
    return number


def next_number(db: Session, series: str, fy: str) -> tuple[int, str]:
    """The next serial in the series. Holds the sequence row's lock until the caller commits or
    rolls back (a rollback gives the number back)."""
    stmt = (pg_insert(GstInvoiceSequence).values(series=series, fy=fy, last_value=1)
            .on_conflict_do_update(index_elements=["series", "fy"],
                                   set_={"last_value": GstInvoiceSequence.last_value + 1, "updated_at": func.now()})
            .returning(GstInvoiceSequence.last_value))
    seq = int(db.execute(stmt).scalar_one())
    return seq, format_number(series, fy, seq)


_ONES = ["", "One", "Two", "Three", "Four", "Five", "Six", "Seven", "Eight", "Nine", "Ten", "Eleven", "Twelve",
         "Thirteen", "Fourteen", "Fifteen", "Sixteen", "Seventeen", "Eighteen", "Nineteen"]
_TENS = ["", "", "Twenty", "Thirty", "Forty", "Fifty", "Sixty", "Seventy", "Eighty", "Ninety"]


def _below_hundred(n: int) -> str:
    if n < 20:
        return _ONES[n]
    return _TENS[n // 10] + (f"-{_ONES[n % 10]}" if n % 10 else "")


def _below_thousand(n: int) -> str:
    hundreds, rest = divmod(n, 100)
    parts = []
    if hundreds:
        parts.append(f"{_ONES[hundreds]} Hundred")
    if rest:
        parts.append(_below_hundred(rest))
    return " ".join(parts)


def number_words(n: int) -> str:
    """Indian numbering: 1,23,45,678 is One Crore Twenty-Three Lakh Forty-Five Thousand Six Hundred Seventy-Eight."""
    if n == 0:
        return "Zero"
    parts = []
    crore, n = divmod(n, 10_000_000)
    if crore:
        parts.append(f"{number_words(crore)} Crore")
    lakh, n = divmod(n, 100_000)
    if lakh:
        parts.append(f"{_below_hundred(lakh)} Lakh")
    thousand, n = divmod(n, 1000)
    if thousand:
        parts.append(f"{_below_hundred(thousand)} Thousand")
    if n:
        parts.append(_below_thousand(n))
    return " ".join(parts)


def amount_in_words(paise: int) -> str:
    rupees, p = divmod(abs(int(paise)), 100)
    words = f"Rupees {number_words(rupees)}"
    if p:
        words += f" and {number_words(p)} Paise"
    return words + " Only"


def rupees(paise: int | None) -> float:
    return round((paise or 0) / 100, 2)


# ---------------------------------------------------------------- tax

@dataclass(frozen=True)
class Tax:
    taxable: int
    cgst: int
    sgst: int
    igst: int

    @property
    def total(self) -> int:
        return self.taxable + self.cgst + self.sgst + self.igst


def split_tax(total_paise: int, rate: int, intra_state: bool) -> Tax:
    """A GST-inclusive amount split into taxable value and tax, adding up to exactly `total_paise`."""
    total = int(total_paise)
    taxable = int((Decimal(total) * 100 / (100 + rate)).quantize(Decimal(1), rounding=ROUND_HALF_UP))
    tax = total - taxable
    if intra_state:
        cgst = tax - tax // 2
        return Tax(taxable, cgst, tax - cgst, 0)
    return Tax(taxable, 0, 0, tax)


def supplier() -> dict:
    s = invoice_settings
    gstin = s.supplier_gstin.strip().upper() or None
    return {"name": s.supplier_legal_name.strip() or "MFD Office", "address": s.supplier_address.replace("\\n", "\n").strip(),
            "gstin": gstin, "state_code": s.supplier_state_code, "email": s.supplier_email.strip() or None}


def buyer_of(db: Session, firm: Firm) -> dict:
    """Who the invoice is made out to: the firm's billing profile, else the firm itself (unregistered)."""
    profile = db.get(FirmBillingProfile, firm.id)
    if profile is None:
        return {"name": firm.name, "address": firm.address, "gstin": None, "state_code": None, "email": firm.contact_email}
    address = "\n".join(x for x in [profile.address, " ".join(y for y in [profile.city, profile.pincode] if y)] if x)
    gstin = (profile.gstin or "").strip().upper() or None
    if gstin and gstin_rules.problem(gstin):
        log.warning("firm %s: billing GSTIN %s fails the checks; invoiced as unregistered", firm.id, gstin)
        gstin = None
    state = profile.state_code if profile.state_code in gstin_rules.STATES else (gstin[:2] if gstin else None)
    return {"name": profile.legal_name or firm.name, "address": address, "gstin": gstin, "state_code": state,
            "email": profile.billing_email or firm.contact_email}


def place_of_supply(buyer: dict, supplier_state: str) -> str:
    """The buyer's state; for a buyer with no state on record, the supplier's (IGST Act s.12(2)(b))."""
    return buyer.get("state_code") or (buyer.get("gstin") or "")[:2] or supplier_state


# ---------------------------------------------------------------- making documents

def _period(payment: Payment) -> tuple[date | None, date | None]:
    start = india_date(payment.period_start) if payment.period_start else None
    end = india_date(payment.period_end) if payment.period_end else None
    return start, end


def _description(db: Session, payment: Payment) -> str:
    from ...model_parts.billing import Plan

    plan = db.get(Plan, payment.plan_id) if payment.plan_id else None
    base = invoice_settings.description.strip() or "Subscription"
    return f"{base}: {plan.name} plan" if plan else base


def _store_pdf(db: Session, inv: GstInvoice) -> bytes:
    pdf = invoice_pdf.render(document(inv))
    storage = get_storage()
    key = make_key(0, "gst_invoice", inv.issued_at or now_utc())  # the platform's prefix: a firm's deletion never reaches it
    storage.put(key, pdf, "application/pdf")
    inv.pdf_backend, inv.pdf_key = storage.name, key
    return pdf


def create_invoice(db: Session, payment_id: int, *, at: datetime | None = None, email: bool | None = None) -> GstInvoice | None:
    """The tax invoice for one captured payment, made once. Safe to repeat: a payment that already
    has one gets it back. Returns None for a payment that is not invoiced (nothing charged). The
    caller commits (the number is held until then)."""
    payment = db.execute(select(Payment).where(Payment.id == payment_id).with_for_update()).scalar_one_or_none()
    if payment is None:
        raise InvoiceError("The payment no longer exists", 404)
    existing = db.scalar(select(GstInvoice).where(GstInvoice.payment_id == payment.id, GstInvoice.kind == "invoice"))
    if existing is not None:
        payment.invoice_status = "done"
        return existing
    if payment.status not in ("captured", "refunded"):
        raise InvoiceError(f"Only a captured payment is invoiced; this one is {payment.status}", 409)
    if (payment.amount_paise or 0) <= 0:
        payment.invoice_status = "skipped"
        return None
    firm = db.get(Firm, payment.firm_id)
    if firm is None:
        raise InvoiceError("The firm no longer exists", 404)

    at = at or now_utc()
    day = india_date(at)
    sup = supplier()
    buyer = buyer_of(db, firm)
    pos = place_of_supply(buyer, sup["state_code"])
    rate = billing_settings.billing_gst_percent
    tax = split_tax(payment.amount_paise, rate, pos == sup["state_code"])
    fy = fy_of(day)
    practice = is_practice()  # Razorpay test mode or no GSTIN: a test document, never a number from the real series
    series = practice_series(invoice_settings.prefix) if practice else invoice_settings.prefix
    seq, number = next_number(db, series, fy)
    start, end = _period(payment)
    inv = GstInvoice(
        kind="invoice", number=number, series=series, fy=fy, seq=seq, issued_on=day, issued_at=at,
        firm_id=firm.id, buyer_firm_id=firm.id, payment_id=payment.id, razorpay_payment_id=payment.razorpay_payment_id,
        supplier_name=sup["name"][:160], supplier_address=sup["address"], supplier_gstin=sup["gstin"],
        supplier_state_code=sup["state_code"], buyer_name=(buyer["name"] or firm.name)[:160], buyer_address=buyer["address"],
        buyer_gstin=buyer["gstin"], buyer_state_code=buyer["state_code"], buyer_email=(buyer["email"] or None),
        place_of_supply=pos, sac=invoice_settings.sac, description=_description(db, payment)[:300],
        period_start=start, period_end=end, rate_percent=rate, taxable_paise=tax.taxable, cgst_paise=tax.cgst,
        sgst_paise=tax.sgst, igst_paise=tax.igst, total_paise=tax.total, practice=practice,
        retain_until=retain_until(day),
    )
    db.add(inv)
    db.flush()
    pdf = _store_pdf(db, inv)
    payment.invoice_status = "done"
    _audit(db, inv, "invoice.issued")
    if invoice_settings.email if email is None else email:
        send(db, inv, pdf)
    return inv


def credited_paise(db: Session, invoice_id: int) -> int:
    return int(db.scalar(select(func.coalesce(func.sum(GstInvoice.total_paise), 0))
                         .where(GstInvoice.original_invoice_id == invoice_id, GstInvoice.kind == "credit_note")) or 0)


def _credited_parts(db: Session, invoice_id: int) -> Tax:
    done = db.execute(select(func.coalesce(func.sum(GstInvoice.taxable_paise), 0), func.coalesce(func.sum(GstInvoice.cgst_paise), 0),
                             func.coalesce(func.sum(GstInvoice.sgst_paise), 0), func.coalesce(func.sum(GstInvoice.igst_paise), 0))
                      .where(GstInvoice.original_invoice_id == invoice_id, GstInvoice.kind == "credit_note")).one()
    return Tax(*(int(x) for x in done))


def _share(part: int, amount: int, whole: int) -> int:
    return int((Decimal(part) * amount / whole).quantize(Decimal(1), rounding=ROUND_HALF_UP)) if whole else 0


def split_credit(amount: int, left: Tax, intra_state: bool) -> Tax:
    """`amount` (GST included) taken out of what is left of an invoice, part by part. Each part is
    its share of what is left of that part, kept between 0 and what is left of it, so no part of a
    later note can go below zero, and the note that takes the rest takes exactly the rest."""
    left_total = left.total
    left_tax = left_total - left.taxable
    taxable = _share(left.taxable, amount, left_total)
    taxable = min(max(taxable, amount - left_tax, 0), left.taxable, amount)
    tax = amount - taxable
    if not intra_state:
        return Tax(taxable, 0, 0, tax)
    cgst = _share(left.cgst, tax, left_tax)
    cgst = min(max(cgst, tax - left.sgst, 0), left.cgst, tax)
    return Tax(taxable, cgst, tax - cgst, 0)


def create_credit_note(db: Session, invoice_id: int, amount_paise: int | None, reason: str, *, up_to: int | None = None,
                       at: datetime | None = None, email: bool | None = None, actor_id: int | None = None) -> GstInvoice | None:
    """A credit note against a tax invoice for `amount_paise` (GST included), for a refund. Several
    may be made against one invoice (partial refunds) up to its total. The caller commits.

    With `up_to` instead of an amount, the note brings the invoice's credited total up to `up_to`
    (a refund Razorpay reported): what is still to credit is worked out after the invoice row is
    locked, so two sweeps at once make one note between them. Returns None when nothing is left."""
    original = db.execute(select(GstInvoice).where(GstInvoice.id == invoice_id).with_for_update()).scalar_one_or_none()
    if original is None:
        raise InvoiceError("No such invoice", 404)
    if original.kind != "invoice":
        raise InvoiceError("A credit note is made against a tax invoice, not another credit note")
    done = _credited_parts(db, original.id)  # read after the lock: sees every note committed before it
    remaining = Tax(original.taxable_paise - done.taxable, original.cgst_paise - done.cgst,
                    original.sgst_paise - done.sgst, original.igst_paise - done.igst)
    left = remaining.total
    if up_to is not None:
        amount = min(int(up_to), original.total_paise) - done.total
        if amount <= 0:
            return None
    else:
        amount = int(amount_paise or 0)
    if amount <= 0:
        raise InvoiceError("The amount must be more than zero")
    if amount > left:
        raise InvoiceError(f"Only Rs. {invoice_pdf._money(left)} of this invoice is left to credit")
    tax = split_credit(amount, remaining, original.igst_paise == 0)
    at = at or now_utc()
    day = india_date(at)
    day = max(day, original.issued_on)
    fy = fy_of(day)
    series = practice_series(invoice_settings.credit_prefix) if original.practice else invoice_settings.credit_prefix
    seq, number = next_number(db, series, fy)
    note = GstInvoice(
        kind="credit_note", number=number, series=series, fy=fy, seq=seq, issued_on=day, issued_at=at,
        firm_id=original.firm_id, buyer_firm_id=original.buyer_firm_id, payment_id=original.payment_id,
        razorpay_payment_id=original.razorpay_payment_id, original_invoice_id=original.id,
        reason=(reason or "Refund").strip()[:300],
        supplier_name=original.supplier_name, supplier_address=original.supplier_address,
        supplier_gstin=original.supplier_gstin, supplier_state_code=original.supplier_state_code,
        buyer_name=original.buyer_name, buyer_address=original.buyer_address, buyer_gstin=original.buyer_gstin,
        buyer_state_code=original.buyer_state_code, buyer_email=original.buyer_email,
        place_of_supply=original.place_of_supply, sac=original.sac, description=original.description,
        period_start=original.period_start, period_end=original.period_end, rate_percent=original.rate_percent,
        taxable_paise=tax.taxable, cgst_paise=tax.cgst, sgst_paise=tax.sgst, igst_paise=tax.igst, total_paise=tax.total,
        practice=original.practice, retain_until=retain_until(day),
    )
    db.add(note)
    db.flush()
    pdf = _store_pdf(db, note)
    _audit(db, note, "invoice.credit_note", actor_id=actor_id)
    if invoice_settings.email if email is None else email:
        send(db, note, pdf)
    return note


def _as_paise(value) -> int:
    try:
        return max(int(value or 0), 0)
    except (TypeError, ValueError):
        return 0


REFUND_EVENT_DAYS = 400  # how far back the sweep reads stored refund webhooks


def webhook_refunds(db: Session, *, since: datetime | None = None) -> dict[str, int]:
    """What the stored Razorpay refund webhooks say was refunded, by payment id. The payment row's
    own `raw` can be overwritten later (the hourly reconcile stores a made-up captured entity), so
    the sweep also reads the signed webhook bodies, which never change. Per payment: the larger of
    the newest event's `amount_refunded` and the sum of its refunds that did not fail."""
    import json

    from ...model_parts.billing import WebhookEvent

    since = since or (now_utc() - timedelta(days=REFUND_EVENT_DAYS))
    rows = db.execute(select(WebhookEvent.event, WebhookEvent.raw_body).where(
        WebhookEvent.provider == "razorpay", WebhookEvent.event.like("refund.%"), WebhookEvent.received_at >= since,
    ).order_by(WebhookEvent.received_at, WebhookEvent.id))
    latest: dict[str, int] = {}
    refunds: dict[str, dict[str, tuple[int, bool]]] = {}
    for event, body in rows:
        try:
            payload = (json.loads(body) or {}).get("payload") or {}
        except (ValueError, AttributeError):
            continue
        if not isinstance(payload, dict):
            continue
        pay = (payload.get("payment") or {}).get("entity") if isinstance(payload.get("payment"), dict) else None
        ref = (payload.get("refund") or {}).get("entity") if isinstance(payload.get("refund"), dict) else None
        if isinstance(pay, dict) and pay.get("id"):
            latest[str(pay["id"])] = _as_paise(pay.get("amount_refunded"))
        if isinstance(ref, dict) and ref.get("id") and ref.get("payment_id"):
            failed = event == "refund.failed" or ref.get("status") == "failed"
            refunds.setdefault(str(ref["payment_id"]), {})[str(ref["id"])] = (_as_paise(ref.get("amount")), failed)
    out = dict(latest)
    for pay_id, items in refunds.items():
        out[pay_id] = max(out.get(pay_id, 0), sum(amount for amount, failed in items.values() if not failed))
    return {k: v for k, v in out.items() if v > 0}


def refunded_paise(payment: Payment, reported: int = 0) -> int:
    """What Razorpay says was refunded of a payment: its amount_refunded (all of it once "refunded"),
    or what a stored refund webhook reported (`reported`), whichever is more."""
    raw = payment.raw if isinstance(payment.raw, dict) else {}
    refunded = max(_as_paise(raw.get("amount_refunded")), int(reported or 0))
    if payment.status == "refunded" and refunded <= 0:
        refunded = payment.amount_paise or 0
    return min(refunded, payment.amount_paise or 0)


def credit_refunds(db: Session, *, at: datetime | None = None, check=lambda: None, firm_id: int | None = None) -> int:
    """A credit note for every refund not yet credited (a webhook sets the payment's amount_refunded
    or status "refunded", and the webhook itself is kept). Commits after each; one payment that
    fails is logged and skipped, never stopping the rest. Returns how many notes were made."""
    reported = webhook_refunds(db)
    refunded_raw = Payment.raw["amount_refunded"].as_string()
    query = select(Payment.id).where(
        Payment.invoice_status == "done", Payment.status.in_(("captured", "refunded")),
        or_(Payment.status == "refunded", and_(refunded_raw.is_not(None), refunded_raw.not_in(("0", ""))),
            Payment.razorpay_payment_id.in_(list(reported)) if reported else false()),
    )
    if firm_id is not None:
        query = query.where(Payment.firm_id == firm_id)
    ids = list(db.scalars(query.order_by(Payment.id)))
    made = 0
    for pid in ids:
        check()
        try:
            payment = db.get(Payment, pid)
            refunded = refunded_paise(payment, reported.get(payment.razorpay_payment_id or "", 0)) if payment else 0
            if refunded <= 0:
                continue
            inv_id = db.scalar(select(GstInvoice.id).where(GstInvoice.payment_id == pid, GstInvoice.kind == "invoice"))
            if inv_id is None:
                continue
            note = create_credit_note(db, inv_id, None, f"Refund of payment {payment.razorpay_payment_id}", up_to=refunded, at=at)
            db.commit()
            made += note is not None
        except (InvoiceError, SQLAlchemyError) as exc:
            db.rollback()
            log.warning("credit note for payment %s not made: %s", pid, exc)
    return made


def invoice_waiting(db: Session, *, at: datetime | None = None, check=lambda: None, limit: int = 500,
                    firm_id: int | None = None) -> dict:
    """Invoice every captured payment still marked queued (also those the placeholder handler left).
    Commits after each; one that fails is logged and skipped. Returns counts."""
    query = select(Payment.id).where(Payment.invoice_status == "queued")
    if firm_id is not None:
        query = query.where(Payment.firm_id == firm_id)
    ids = list(db.scalars(query.order_by(Payment.paid_at, Payment.id).limit(limit)))
    out = {"invoiced": 0, "skipped": 0, "failed": 0}
    for pid in ids:
        check()
        try:
            inv = create_invoice(db, pid, at=at)
            db.commit()
            out["invoiced" if inv else "skipped"] += 1
        except (InvoiceError, SQLAlchemyError) as exc:
            db.rollback()
            out["failed"] += 1
            log.warning("invoice for payment %s not made: %s", pid, exc)
    return out


# ---------------------------------------------------------------- reading, sending

def document(inv: GstInvoice, original: GstInvoice | None = None) -> dict:
    """Everything the PDF and the API show about one document."""
    from sqlalchemy.orm import object_session

    if inv.kind == "credit_note" and original is None and inv.original_invoice_id:
        session = object_session(inv)
        original = session.get(GstInvoice, inv.original_invoice_id) if session else None
    states = gstin_rules.STATES
    period = None
    if inv.period_start and inv.period_end:
        period = f"{inv.period_start:%d %b %Y} to {inv.period_end:%d %b %Y}"
    return {
        "id": inv.id, "kind": inv.kind, "number": inv.number, "date": inv.issued_on.isoformat(),
        "date_text": f"{inv.issued_on:%d %b %Y}", "created": inv.issued_at,
        "supplier": {"name": inv.supplier_name, "address": inv.supplier_address, "gstin": inv.supplier_gstin,
                     "state_code": inv.supplier_state_code, "state": states.get(inv.supplier_state_code, ""),
                     "email": invoice_settings.supplier_email.strip() or None, "signatory": invoice_settings.signatory},
        "buyer": {"name": inv.buyer_name, "address": inv.buyer_address, "gstin": inv.buyer_gstin,
                  "state_code": inv.buyer_state_code, "state": states.get(inv.buyer_state_code or "", "")},
        "place_of_supply": inv.place_of_supply, "place_of_supply_name": states.get(inv.place_of_supply, inv.place_of_supply),
        "sac": inv.sac, "description": inv.description, "period_text": period, "reason": inv.reason,
        "rate_percent": inv.rate_percent, "taxable_paise": inv.taxable_paise, "cgst_paise": inv.cgst_paise,
        "sgst_paise": inv.sgst_paise, "igst_paise": inv.igst_paise, "total_paise": inv.total_paise,
        "amount_words": amount_in_words(inv.total_paise),
        "payment_ref": f"Paid through Razorpay, payment {inv.razorpay_payment_id}" if inv.razorpay_payment_id and inv.kind == "invoice" else None,
        "original": {"number": original.number, "date_text": f"{original.issued_on:%d %b %Y}"} if original else None,
        "practice": inv.practice,
        "practice_note": practice_note(inv) if inv.practice else None,
        "footer": "GST is charged on the subscription only. MFD Office does not sell or transact mutual funds.",
    }


def practice_note(inv: GstInvoice) -> str:
    """Why a test document is one (the PDF's second line under "Test payment")."""
    if not inv.supplier_gstin:
        return "It was made while the platform's GSTIN was not set. No GST is charged or claimed on it."
    return "It was made for a payment in Razorpay's test mode. No GST is charged or claimed on it."


def invoice_json(inv: GstInvoice, *, admin: bool = False) -> dict:
    out = {
        "id": inv.id, "kind": inv.kind, "number": inv.number, "date": inv.issued_on.isoformat(),
        "description": inv.description, "taxable": rupees(inv.taxable_paise), "cgst": rupees(inv.cgst_paise),
        "sgst": rupees(inv.sgst_paise), "igst": rupees(inv.igst_paise), "total": rupees(inv.total_paise),
        "rate_percent": inv.rate_percent, "place_of_supply": inv.place_of_supply,
        "place_of_supply_name": gstin_rules.STATES.get(inv.place_of_supply, inv.place_of_supply),
        "buyer_name": inv.buyer_name, "buyer_gstin": inv.buyer_gstin, "original_invoice_id": inv.original_invoice_id,
        "reason": inv.reason, "period_start": inv.period_start, "period_end": inv.period_end,
        "emailed_at": inv.emailed_at, "practice": inv.practice, "razorpay_payment_id": inv.razorpay_payment_id,
    }
    if admin:
        out.update(firm_id=inv.firm_id, buyer_firm_id=inv.buyer_firm_id, firm_deleted=inv.firm_id is None,
                   retain_until=inv.retain_until, emailed_to=inv.emailed_to)
    return out


def pdf_bytes(inv: GstInvoice) -> bytes:
    """The stored PDF; drawn again from the row if its bytes are missing."""
    if inv.pdf_key:
        try:
            return get_storage(inv.pdf_backend).get(inv.pdf_key)
        except NotStored:
            log.warning("invoice %s: stored PDF missing, drawing it again", inv.number)
    return invoice_pdf.render(document(inv))


def file_name(inv: GstInvoice) -> str:
    return f"{'credit-note' if inv.kind == 'credit_note' else 'invoice'}-{inv.number.replace('/', '-')}.pdf"


def recipients(db: Session, inv: GstInvoice) -> list[str]:
    from .subscriptions import notice_recipients

    if inv.firm_id is not None:
        found = notice_recipients(db, inv.firm_id)
        if found:
            return found
    return [inv.buyer_email] if inv.buyer_email else []


def send(db: Session, inv: GstInvoice, pdf: bytes | None = None) -> list[str]:
    """Queue the document by email (the outbox; the worker sends it). Returns the addresses."""
    from ..email_templates import render_text_email
    from ..mailer import MailInputError, send_email

    pdf = pdf if pdf is not None else pdf_bytes(inv)
    credit = inv.kind == "credit_note"
    if inv.practice:
        what = "Test credit note" if credit else "Test invoice"
        subject = f"{what} {inv.number} from {inv.supplier_name} (test payment, not a tax invoice)"
    else:
        what = "Credit note" if credit else "Tax invoice"
        subject = f"{what} {inv.number} from {inv.supplier_name}"
    lines = [f"Dear {inv.buyer_name},", ""]
    if inv.practice:
        lines += ["This was a test payment. The attached document is not a tax invoice and no GST is charged on it.", ""]
    if credit:
        lines.append(f"We have issued {'test ' if inv.practice else ''}credit note {inv.number} for Rs. {invoice_pdf._money(inv.total_paise)}"
                     f"{f' ({inv.reason})' if inv.reason else ''}.")
    elif inv.practice:
        lines.append(f"Test invoice {inv.number} for Rs. {invoice_pdf._money(inv.total_paise)} ({inv.description}) is attached.")
    else:
        lines.append(f"Thank you for your payment of Rs. {invoice_pdf._money(inv.total_paise)}. "
                     f"Tax invoice {inv.number} for your {inv.description} is attached.")
    lines += ["", "You can also download it any time in Settings, Billing, Invoices.", "", inv.supplier_name]
    html, text = render_text_email(None, subject, "\n".join(lines))
    sent = []
    for to in recipients(db, inv):
        try:
            send_email(db, None, to, subject, html, text, "transactional",
                       attachments=[{"filename": file_name(inv), "content_type": "application/pdf", "content": pdf}])
            sent.append(to)
        except MailInputError as exc:
            log.warning("invoice %s not emailed to %s: %s", inv.number, to, exc)
    if sent:
        inv.emailed_at = now_utc()
        inv.emailed_to = ", ".join(sent)[:500]
    return sent


def _audit(db: Session, inv: GstInvoice, action: str, actor_id: int | None = None) -> None:
    from ... import audit

    db.add(audit.build(action=action, firm_id=inv.firm_id, actor_user_id=actor_id, entity="gst_invoice", entity_id=inv.id,
                       after={"number": inv.number, "total": rupees(inv.total_paise), "kind": inv.kind}))


# ---------------------------------------------------------------- GSTR-1

GSTR1_COLUMNS = [
    "Section", "GSTIN of recipient", "Receiver name", "Number", "Date", "Note type", "Original number", "Original date",
    "Place of supply", "Reverse charge", "Type", "Rate", "Value", "Taxable value", "IGST", "CGST", "SGST", "Cess",
    "Documents",
]
_SUM = ("total_paise", "taxable_paise", "igst_paise", "cgst_paise", "sgst_paise")


def month_bounds(month: str) -> tuple[date, date]:
    """'2026-11' -> (1 Nov 2026, 1 Dec 2026)."""
    m = re.fullmatch(r"(\d{4})-(\d{2})", month or "")
    if not m or not 1 <= int(m.group(2)) <= 12:
        raise InvoiceError("Give the month as YYYY-MM")
    year, mon = int(m.group(1)), int(m.group(2))
    start = date(year, mon, 1)
    end = date(year + (mon == 12), 1 if mon == 12 else mon + 1, 1)
    return start, end


def month_documents(db: Session, month: str) -> list[GstInvoice]:
    """The month's real tax invoices and credit notes (test documents are not supplies: left out)."""
    start, end = month_bounds(month)
    return list(db.scalars(select(GstInvoice).where(GstInvoice.issued_on >= start, GstInvoice.issued_on < end,
                                                    GstInvoice.practice.is_(False))
                           .order_by(GstInvoice.kind, GstInvoice.series, GstInvoice.seq)))


def month_practice_count(db: Session, month: str) -> int:
    start, end = month_bounds(month)
    return int(db.scalar(select(func.count()).select_from(GstInvoice).where(
        GstInvoice.issued_on >= start, GstInvoice.issued_on < end, GstInvoice.practice.is_(True))) or 0)


def _pos(code: str) -> str:
    return f"{code}-{gstin_rules.STATES.get(code, '')}"


def _amounts(paise: dict[str, int]) -> dict:
    return {"Value": rupees(paise["total_paise"]), "Taxable value": rupees(paise["taxable_paise"]),
            "IGST": rupees(paise["igst_paise"]), "CGST": rupees(paise["cgst_paise"]), "SGST": rupees(paise["sgst_paise"]),
            "Cess": 0.0}


def _parts(inv: GstInvoice, sign: int = 1) -> dict[str, int]:
    return {k: sign * int(getattr(inv, k)) for k in _SUM}


def _add(into: dict[str, int], parts: dict[str, int]) -> None:
    for k in _SUM:
        into[k] = into.get(k, 0) + parts[k]


def _is_b2cl(inv: GstInvoice, supplier_state: str) -> bool:
    return (not inv.buyer_gstin and inv.place_of_supply != supplier_state
            and inv.total_paise > invoice_settings.b2cl_limit_rupees * 100)


def gstr1_rows(db: Session, month: str) -> list[dict]:
    """The month's documents in GSTR-1's sections: B2B, B2CL, B2CS (net of its credit notes), CDNR,
    CDNUR, HSN (net), DOCS, and TOTAL rows (invoices, credit notes, net) that tie back to the documents."""
    docs = month_documents(db, month)
    invoices = [d for d in docs if d.kind == "invoice"]
    notes = [d for d in docs if d.kind == "credit_note"]
    originals = {i.id: i for i in db.scalars(select(GstInvoice).where(
        GstInvoice.id.in_([n.original_invoice_id for n in notes if n.original_invoice_id])))} if notes else {}
    rows: list[dict] = []

    def row(section: str, **values) -> None:
        rows.append({c: "" for c in GSTR1_COLUMNS} | {"Section": section, "Reverse charge": "N"} | values)

    b2cs: dict[tuple[str, int], dict[str, int]] = {}
    for inv in invoices:
        if inv.buyer_gstin:
            row("B2B", **{"GSTIN of recipient": inv.buyer_gstin, "Receiver name": inv.buyer_name, "Number": inv.number,
                          "Date": inv.issued_on.strftime("%d-%b-%Y"), "Place of supply": _pos(inv.place_of_supply),
                          "Type": "Regular B2B", "Rate": inv.rate_percent, **_amounts(_parts(inv))})
        elif _is_b2cl(inv, inv.supplier_state_code):
            row("B2CL", **{"Receiver name": inv.buyer_name, "Number": inv.number, "Date": inv.issued_on.strftime("%d-%b-%Y"),
                           "Place of supply": _pos(inv.place_of_supply), "Rate": inv.rate_percent, **_amounts(_parts(inv))})
        else:
            _add(b2cs.setdefault((inv.place_of_supply, inv.rate_percent), {}), _parts(inv))
    for note in notes:
        orig = originals.get(note.original_invoice_id)
        base = {"Number": note.number, "Date": note.issued_on.strftime("%d-%b-%Y"), "Note type": "C",
                "Original number": orig.number if orig else "", "Original date": orig.issued_on.strftime("%d-%b-%Y") if orig else "",
                "Place of supply": _pos(note.place_of_supply), "Rate": note.rate_percent, **_amounts(_parts(note))}
        if note.buyer_gstin:
            row("CDNR", **{"GSTIN of recipient": note.buyer_gstin, "Receiver name": note.buyer_name, "Type": "Regular B2B", **base})
        elif orig is not None and _is_b2cl(orig, note.supplier_state_code):
            row("CDNUR", **{"Receiver name": note.buyer_name, "Type": "B2CL", **base})
        else:  # a refund to a small unregistered buyer lowers B2CS in the month it is issued
            _add(b2cs.setdefault((note.place_of_supply, note.rate_percent), {}), _parts(note, -1))
    for (pos, rate), parts in sorted(b2cs.items()):
        row("B2CS", **{"Place of supply": _pos(pos), "Type": "OE", "Rate": rate, **_amounts(parts)})

    # HSN/SAC summary, net of credit notes
    hsn: dict[tuple[str, int], dict[str, int]] = {}
    counts: dict[tuple[str, int], int] = {}
    for d in docs:
        key = (d.sac, d.rate_percent)
        _add(hsn.setdefault(key, {}), _parts(d, -1 if d.kind == "credit_note" else 1))
        counts[key] = counts.get(key, 0) + 1
    for (sac, rate), parts in sorted(hsn.items()):
        row("HSN", **{"Number": sac, "Type": "Services", "Rate": rate, "Documents": counts[(sac, rate)], **_amounts(parts)})

    # documents issued, per series
    series: dict[tuple[str, str], list[GstInvoice]] = {}
    for d in docs:
        series.setdefault((d.kind, d.series), []).append(d)
    for (kind, _s), items in sorted(series.items()):
        items.sort(key=lambda d: (d.fy, d.seq))
        row("DOCS", **{"Type": "Invoices for outward supply" if kind == "invoice" else "Credit note",
                       "Number": f"{items[0].number} to {items[-1].number}", "Documents": len(items), "Reverse charge": ""})

    totals = {"invoices": {k: 0 for k in _SUM}, "credit_notes": {k: 0 for k in _SUM}}
    for inv in invoices:
        _add(totals["invoices"], _parts(inv))
    for note in notes:
        _add(totals["credit_notes"], _parts(note))
    net = {k: totals["invoices"][k] - totals["credit_notes"][k] for k in _SUM}
    row("TOTAL", **{"Type": "Tax invoices", "Documents": len(invoices), "Reverse charge": "", **_amounts(totals["invoices"])})
    row("TOTAL", **{"Type": "Credit notes", "Documents": len(notes), "Reverse charge": "", **_amounts(totals["credit_notes"])})
    row("TOTAL", **{"Type": "Net", "Documents": len(docs), "Reverse charge": "", **_amounts(net)})
    return rows


def csv_cell(value) -> str | int:
    """A cell safe to open in a spreadsheet: text starting = + - @ tab or CR (a firm's own legal name
    can say anything) gets a leading apostrophe so it never runs as a formula. Numbers stay numbers."""
    if value is None:
        return ""
    if isinstance(value, float):
        return f"{value:.2f}"
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    text = str(value)
    if text[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + text
    return text


def gstr1_csv(db: Session, month: str) -> str:
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=GSTR1_COLUMNS, lineterminator="\n")
    writer.writeheader()
    for r in gstr1_rows(db, month):
        writer.writerow({k: csv_cell(v) for k, v in r.items()})
    return buf.getvalue()


def month_totals(db: Session, month: str) -> dict:
    docs = month_documents(db, month)
    out = {}
    for kind in ("invoice", "credit_note"):
        items = [d for d in docs if d.kind == kind]
        out[kind] = {"count": len(items), **{k.removesuffix("_paise"): rupees(sum(getattr(d, k) for d in items)) for k in _SUM}}
    out["practice_count"] = month_practice_count(db, month)  # test documents, left out of the sums
    return out
