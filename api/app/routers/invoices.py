"""GST invoices and credit notes (package P33).

The firm (partner or staff):
    GET  /billing/invoices                     its tax invoices and credit notes
    GET  /billing/invoices/{id}/pdf            one of them as a PDF

The platform owner:
    GET  /admin/invoices?month=YYYY-MM&q=      every document, with the month's totals and settings check
    GET  /admin/invoices/{id}/pdf
    GET  /admin/invoices/gstr1.csv?month=      the month's GSTR-1 file (B2B, B2CL, B2CS, CDNR, CDNUR, HSN, DOCS, TOTAL)
    POST /admin/invoices/{id}/credit-note      {amount, reason}: record a refund (two-step verification within 15 min)
    POST /admin/invoices/{id}/resend           email it to the firm again
    POST /admin/invoices/sweep                 invoice every waiting payment and credit every refund now (a job)
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select

from .. import audit
from ..deps import Db, Partner, require_recent_mfa
from ..integrations.razorpay import billing_settings
from ..jobs import queue
from ..model_parts.billing import Payment
from ..model_parts.invoices import GstInvoice
from ..models import User
from ..services.billing import gst
from .admin import Owner

router = APIRouter(tags=["invoices"])


def owner_recent_mfa(user: Annotated[User, Depends(require_recent_mfa())]) -> User:
    if user.role != "owner":
        raise HTTPException(403, "Only the platform owner can do this")
    return user


OwnerMfa = Annotated[User, Depends(owner_recent_mfa)]


def _pdf_response(inv: GstInvoice) -> Response:
    return Response(gst.pdf_bytes(inv), media_type="application/pdf", headers={
        "Content-Disposition": f'attachment; filename="{gst.file_name(inv)}"', "Cache-Control": "private, no-store"})


def _run(fn, *args, **kw):
    try:
        return fn(*args, **kw)
    except gst.InvoiceError as exc:
        raise HTTPException(exc.status, str(exc)) from None


# ---------------------------------------------------------------- the firm

@router.get("/billing/invoices")
def firm_invoices(db: Db, user: Partner):
    rows = db.scalars(select(GstInvoice).where(GstInvoice.firm_id == user.firm_id)
                      .order_by(GstInvoice.issued_on.desc(), GstInvoice.id.desc()).limit(500))
    waiting = db.scalar(select(func.count()).select_from(Payment).where(
        Payment.firm_id == user.firm_id, Payment.invoice_status == "queued")) or 0
    return {"invoices": [gst.invoice_json(r) for r in rows], "waiting": waiting,
            "supplier": {"name": gst.supplier()["name"], "gstin": gst.supplier()["gstin"]},
            "practice": gst.is_practice(), "practice_reason": gst.practice_reason(),
            "retention_months": gst.invoice_settings.retention_months}


@router.get("/billing/invoices/{invoice_id}/pdf")
def firm_invoice_pdf(invoice_id: int, db: Db, user: Partner):
    inv = db.scalar(select(GstInvoice).where(GstInvoice.id == invoice_id, GstInvoice.firm_id == user.firm_id))
    if inv is None:
        raise HTTPException(404, "No such invoice")
    return _pdf_response(inv)


# ---------------------------------------------------------------- the platform owner

@router.get("/admin/invoices")
def admin_invoices(db: Db, user: Owner, month: str | None = None, q: str | None = None, limit: int = 500):
    query = select(GstInvoice).order_by(GstInvoice.issued_on.desc(), GstInvoice.id.desc()).limit(max(1, min(limit, 2000)))
    if month:
        start, end = _run(gst.month_bounds, month)
        query = query.where(GstInvoice.issued_on >= start, GstInvoice.issued_on < end)
    if q and q.strip():
        like = f"%{q.strip()}%"
        query = query.where(or_(GstInvoice.number.ilike(like), GstInvoice.buyer_name.ilike(like),
                                GstInvoice.buyer_gstin.ilike(like), GstInvoice.razorpay_payment_id.ilike(like)))
    rows = list(db.scalars(query))
    credited = dict(db.execute(select(GstInvoice.original_invoice_id, func.sum(GstInvoice.total_paise))
                               .where(GstInvoice.kind == "credit_note",
                                      GstInvoice.original_invoice_id.in_([r.id for r in rows if r.kind == "invoice"]))
                               .group_by(GstInvoice.original_invoice_id)).all()) if rows else {}
    waiting = db.scalar(select(func.count()).select_from(Payment).where(Payment.invoice_status == "queued")) or 0
    out = []
    for r in rows:
        item = gst.invoice_json(r, admin=True)
        if r.kind == "invoice":
            item["credited"] = gst.rupees(credited.get(r.id) or 0)
            item["creditable"] = gst.rupees(r.total_paise - (credited.get(r.id) or 0))
        out.append(item)
    s = gst.invoice_settings
    return {
        "invoices": out, "waiting": waiting, "month": month,
        "totals": _run(gst.month_totals, db, month) if month else None,
        "settings": {"supplier": gst.supplier(), "sac": s.sac, "prefix": s.prefix, "credit_prefix": s.credit_prefix,
                     "gst_percent": billing_settings.billing_gst_percent, "practice": gst.is_practice(),
                     "practice_reason": gst.practice_reason(), "billing_mode": billing_settings.mode,
                     "practice_prefix": gst.practice_series(s.prefix), "practice_credit_prefix": gst.practice_series(s.credit_prefix),
                     "retention_months": s.retention_months, "email": s.email,
                     "problems": s.problems("prod", "live")},
    }


@router.get("/admin/invoices/gstr1.csv")
def gstr1(db: Db, user: Owner, month: str):
    body = _run(gst.gstr1_csv, db, month)
    return Response(body, media_type="text/csv; charset=utf-8", headers={
        "Content-Disposition": f'attachment; filename="gstr1-{month}.csv"', "Cache-Control": "private, no-store"})


@router.get("/admin/invoices/{invoice_id}/pdf")
def admin_invoice_pdf(invoice_id: int, db: Db, user: Owner):
    inv = db.get(GstInvoice, invoice_id)
    if inv is None:
        raise HTTPException(404, "No such invoice")
    return _pdf_response(inv)


class CreditNoteIn(BaseModel):
    amount: float = Field(gt=0, description="Rupees, GST included")
    reason: str = Field(min_length=3, max_length=300)


@router.post("/admin/invoices/{invoice_id}/credit-note", status_code=201)
def credit_note(invoice_id: int, body: CreditNoteIn, db: Db, user: OwnerMfa):
    """Records the credit note (and emails it); against a test invoice it is a test credit note. The money itself is refunded in Razorpay; when its
    refund webhook arrives, the sweep sees this note already covers it and makes no second one."""
    note = _run(gst.create_credit_note, db, invoice_id, round(body.amount * 100), body.reason, actor_id=user.id)
    db.commit()
    return gst.invoice_json(note, admin=True)


@router.post("/admin/invoices/{invoice_id}/resend")
def resend(invoice_id: int, request: Request, db: Db, user: Owner):
    inv = db.get(GstInvoice, invoice_id)
    if inv is None:
        raise HTTPException(404, "No such invoice")
    sent = gst.send(db, inv)
    if not sent:
        raise HTTPException(409, "This firm has no email address to send it to")
    audit.record(db, request, "invoice.resent", entity="gst_invoice", entity_id=inv.id, user=user, firm_id=inv.firm_id)
    db.commit()
    return {"sent_to": sent}


@router.post("/admin/invoices/sweep", status_code=202)
def run_sweep(db: Db, user: Owner):
    # The schedule's keys are per slot (schedule:invoice-sweep:<time>), so no key here could match them.
    # A manual sweep beside a scheduled one is safe: create_credit_note(up_to=...) works out what is left
    # to credit after locking the invoice, and create_invoice locks the payment.
    job = queue.enqueue(db, "invoice.sweep", {}, dedupe_key="invoice.sweep:manual", created_by=user.id)
    db.commit()
    return {"job_id": job.id}
