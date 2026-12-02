"""GST invoice jobs (package P33).

- invoice.create  {"payment_id": n, "razorpay_payment_id": "pay_..."}: queued by billing for every
                  captured payment (subscriptions.record_payment). Makes the tax invoice once, sets
                  the payment's invoice_status to "done" and emails it. Safe to repeat.
- invoice.sweep   hourly (schedule "invoice-sweep"): invoices every payment still "queued" (those
                  the billing placeholder left before this package existed, or whose job gave up),
                  then issues a credit note for every refund Razorpay reported that has none yet.
"""

from __future__ import annotations

from sqlalchemy import select

from ...model_parts.billing import Payment
from ...services.billing import gst
from ..registry import Fatal, JobContext, handler


@handler("invoice.create", timeout=300, max_attempts=10)
def create(ctx: JobContext) -> dict:
    payment_id = ctx.payload.get("payment_id")
    if not payment_id and ctx.payload.get("razorpay_payment_id"):
        payment_id = ctx.db.scalar(select(Payment.id).where(Payment.razorpay_payment_id == ctx.payload["razorpay_payment_id"]))
    if not payment_id:
        raise Fatal("The job names no payment")
    try:
        inv = gst.create_invoice(ctx.db, int(payment_id))
    except gst.InvoiceError as exc:
        if exc.status in (404, 409):
            raise Fatal(str(exc)) from None
        raise
    if inv is None:
        return {"payment_id": int(payment_id), "skipped": "nothing was charged"}
    return {"payment_id": int(payment_id), "invoice": inv.number, "total": gst.rupees(inv.total_paise),
            "emailed_to": inv.emailed_to}


@handler("invoice.sweep", timeout=1800, max_attempts=3)
def sweep(ctx: JobContext) -> dict:
    out = gst.invoice_waiting(ctx.db, check=ctx.check)
    out["credit_notes"] = gst.credit_refunds(ctx.db, check=ctx.check)
    return out
