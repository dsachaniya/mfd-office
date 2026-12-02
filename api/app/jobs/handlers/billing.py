"""Billing jobs.

- billing.reconcile  hourly (schedule "billing-reconcile"): fetch every open Razorpay subscription
                     and apply what the webhooks missed, charges included. {"firm_id": n} for one firm.
- billing.notify     {"notice": pending | halted | cancelled | restored}: email the firm's partners.
- invoice.create     {"payment_id": n}: a placeholder until the GST invoice package registers its own
                     handler for this kind (it then takes over: this one is only registered when no
                     other module has the kind). It leaves the payment's invoice_status at "queued",
                     so the GST package can pick up every payment still waiting.
"""

from __future__ import annotations

import importlib
import pkgutil
import sys

from ...model_parts.billing import Payment
from ...services.billing import subscriptions as billing
from ...services.email_templates import render_text_email
from ...services.mailer import MailInputError, send_email
from .. import registry
from ..registry import Fatal, JobContext, handler


@handler("billing.reconcile", timeout=1800, max_attempts=3)
def reconcile(ctx: JobContext) -> dict:
    """Safe to repeat: applying the same Razorpay state twice changes nothing."""
    firm_id = ctx.payload.get("firm_id") or ctx.firm_id
    return billing.reconcile(ctx.db, firm_id=int(firm_id) if firm_id else None, check=ctx.check)


@handler("billing.notify", timeout=120, max_attempts=5)
def notify(ctx: JobContext) -> dict:
    notice = ctx.payload.get("notice")
    if ctx.firm_id is None or notice not in billing.NOTICES:
        raise Fatal("A billing notice needs a firm and a known notice")
    subject, body = billing.NOTICES[notice]
    html, text = render_text_email(None, subject, body)
    sent = 0
    for to in billing.notice_recipients(ctx.db, ctx.firm_id):
        try:
            send_email(ctx.db, None, to, subject, html, text, "transactional")
            sent += 1
        except MailInputError:
            continue
    return {"queued": sent}


def _invoice_placeholder(ctx: JobContext) -> dict:
    payment = ctx.db.get(Payment, int(ctx.payload.get("payment_id") or 0))
    if payment is None:
        raise Fatal("The payment no longer exists")
    return {"skipped": "GST invoices are not built yet; the payment stays queued for them",
            "payment_id": payment.id}


# Load the other handler modules first, so a real invoice.create (the GST package) wins over the placeholder.
for _module in pkgutil.iter_modules(sys.modules[__package__].__path__):
    if _module.name != __name__.rsplit(".", 1)[-1]:
        importlib.import_module(f"{__package__}.{_module.name}")
if billing.INVOICE_JOB not in registry._handlers:
    handler(billing.INVOICE_JOB, timeout=300, max_attempts=10)(_invoice_placeholder)
