"""GST tax invoices and credit notes for subscription charges (package P33).

- `gst_invoices`: one row per document the platform issues, a tax invoice for every captured
  payment and a credit note for every refund. Supplier and buyer details are copied in when the
  document is made, so it never changes after issue. The row outlives the firm: `firm_id` is SET
  NULL when the firm is deleted and `buyer_firm_id` keeps the number it had, because tax law needs
  the invoice kept for 72 months (`retain_until`). The PDF is stored under the platform's own
  storage prefix (`0/gst_invoice/...`), which a firm's deletion never touches.
- `gst_invoice_sequences`: the last number used, per series (the prefix, MO or MOC) and financial
  year. A number is taken with an upsert that holds the row's lock until the caller commits, so two
  documents made at once wait for each other and a rolled-back one gives its number back: no gaps,
  no duplicates (a database SEQUENCE would leave gaps).
"""

from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Date,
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

DOC_KINDS = ("invoice", "credit_note")


class GstInvoiceSequence(Base):
    __tablename__ = "gst_invoice_sequences"
    series: Mapped[str] = mapped_column(String(8), primary_key=True)  # the number's prefix: MO, MOC
    fy: Mapped[str] = mapped_column(String(5), primary_key=True)  # "26-27"
    last_value: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class GstInvoice(Base):
    __tablename__ = "gst_invoices"
    __table_args__ = (
        CheckConstraint("kind IN ('invoice', 'credit_note')", name="ck_gst_invoices_kind"),
        CheckConstraint("taxable_paise >= 0 AND cgst_paise >= 0 AND sgst_paise >= 0 AND igst_paise >= 0",
                        name="ck_gst_invoices_amounts"),
        CheckConstraint("total_paise = taxable_paise + cgst_paise + sgst_paise + igst_paise", name="ck_gst_invoices_total"),
        CheckConstraint("kind = 'invoice' OR original_invoice_id IS NOT NULL", name="ck_gst_invoices_credit_original"),
        # one tax invoice per payment; credit notes may be several (partial refunds)
        Index("uq_gst_invoices_payment_invoice", "payment_id", unique=True,
              postgresql_where="kind = 'invoice' AND payment_id IS NOT NULL"),
        Index("uq_gst_invoices_series_seq", "series", "fy", "seq", unique=True),
        Index("ix_gst_invoices_issued_on", "issued_on"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    kind: Mapped[str] = mapped_column(String(12), default="invoice", server_default="invoice")
    number: Mapped[str] = mapped_column(String(16), unique=True)  # MO/26-27/000123
    series: Mapped[str] = mapped_column(String(8))
    fy: Mapped[str] = mapped_column(String(5))
    seq: Mapped[int] = mapped_column(Integer)
    issued_on: Mapped[date] = mapped_column(Date)  # the date in India
    issued_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    # NULL once the firm is deleted; the invoice stays (excluded from tenant deletion)
    firm_id: Mapped[int | None] = mapped_column(ForeignKey("firms.id", ondelete="SET NULL"), index=True)
    buyer_firm_id: Mapped[int] = mapped_column(Integer, index=True)  # no foreign key: kept after the firm goes
    payment_id: Mapped[int | None] = mapped_column(ForeignKey("payments.id", ondelete="SET NULL"))
    razorpay_payment_id: Mapped[str | None] = mapped_column(String(40), index=True)
    original_invoice_id: Mapped[int | None] = mapped_column(ForeignKey("gst_invoices.id", ondelete="RESTRICT"), index=True)
    reason: Mapped[str | None] = mapped_column(String(300))  # a credit note's reason

    supplier_name: Mapped[str] = mapped_column(String(160))
    supplier_address: Mapped[str] = mapped_column(Text)
    supplier_gstin: Mapped[str | None] = mapped_column(String(15))
    supplier_state_code: Mapped[str] = mapped_column(String(2))

    buyer_name: Mapped[str] = mapped_column(String(160))
    buyer_address: Mapped[str | None] = mapped_column(Text)
    buyer_gstin: Mapped[str | None] = mapped_column(String(15))  # NULL = unregistered (B2C)
    buyer_state_code: Mapped[str | None] = mapped_column(String(2))
    buyer_email: Mapped[str | None] = mapped_column(String(200))
    place_of_supply: Mapped[str] = mapped_column(String(2))  # GST state code

    sac: Mapped[str] = mapped_column(String(8))
    description: Mapped[str] = mapped_column(String(300))
    period_start: Mapped[date | None] = mapped_column(Date)
    period_end: Mapped[date | None] = mapped_column(Date)
    rate_percent: Mapped[int] = mapped_column(Integer)  # 18
    taxable_paise: Mapped[int] = mapped_column(BigInteger)
    cgst_paise: Mapped[int] = mapped_column(BigInteger, default=0, server_default="0")
    sgst_paise: Mapped[int] = mapped_column(BigInteger, default=0, server_default="0")
    igst_paise: Mapped[int] = mapped_column(BigInteger, default=0, server_default="0")
    total_paise: Mapped[int] = mapped_column(BigInteger)

    # the PDF, under the platform's prefix 0/
    pdf_backend: Mapped[str | None] = mapped_column(String(8))
    pdf_key: Mapped[str | None] = mapped_column(String(400))
    emailed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    emailed_to: Mapped[str | None] = mapped_column(String(500))
    # a test document (Razorpay test mode, the mock, or no supplier GSTIN): own "T" series, not in GSTR-1
    practice: Mapped[bool] = mapped_column(default=False, server_default="false")
    retain_until: Mapped[date] = mapped_column(Date)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
