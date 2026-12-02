"""Public mail endpoints: provider webhooks and unsubscribing. No sign-in.

- POST /mail/events/{provider}       resend | postmark | ses. The request must verify
                                     (signature, or Postmark's basic auth); otherwise 401.
                                     Each event is applied once, however often it arrives. An
                                     event that matches no email of ours is not recorded and
                                     is answered 503 with Retry-After, so the provider tries
                                     it again (it may have come before the send was committed).
- GET  /mail/unsubscribe/{token}     what the unsubscribe page shows (firm, masked address). A
                                     browser (Accept: text/html), as when a mail app opens the
                                     List-Unsubscribe link, is sent on to the unsubscribe page.
- POST /mail/unsubscribe/{token}     unsubscribe from the firm's marketing mail. This is also the
                                     RFC 8058 one-click target named in List-Unsubscribe, so it
                                     accepts any body ("List-Unsubscribe=One-Click") and no cookie.
- POST /mail/unsubscribe/{token}/undo  subscribe again
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy import select
from starlette.concurrency import run_in_threadpool

from ..services import consent
from ..db import SessionLocal
from ..deps import Db
from ..integrations.mail import WEBHOOKS, WebhookError
from ..model_parts.mail import MailOutbox, MailSuppression
from ..models import Firm
from ..services import mailer

log = logging.getLogger("app.mail")

router = APIRouter(prefix="/mail", tags=["mail"])

MAX_BODY = 256 * 1024
RETRY_AFTER = 60  # seconds before a provider should send an unmatched event again


@router.post("/events/{provider}")
async def provider_events(provider: str, request: Request):
    hook_type = WEBHOOKS.get(provider)
    if hook_type is None:
        raise HTTPException(404, "Unknown mail provider")
    body = await request.body()
    if len(body) > MAX_BODY:
        raise HTTPException(413, "Too large")
    headers = dict(request.headers)
    hook = hook_type()
    try:
        # SNS verification may fetch Amazon's signing certificate, so it runs off the event loop
        await run_in_threadpool(hook.verify, headers, body)
    except WebhookError as exc:
        log.warning("mail webhook %s refused: %s", provider, exc)
        raise HTTPException(401, "The request could not be verified") from None
    events = hook.parse(headers, body)
    out = await run_in_threadpool(_apply, provider, events, body, headers)
    if out["unmatched"]:
        return JSONResponse(out, status_code=503, headers={"Retry-After": str(RETRY_AFTER)})
    return out


def _apply(provider: str, events, body: bytes, headers: dict) -> dict:
    out = {"received": len(events), "applied": 0, "duplicate": 0, "unmatched": 0, "ignored": 0}
    if provider == "ses":
        import json

        data = json.loads(body)
        if data.get("Type") == "SubscriptionConfirmation":
            # confirm by opening SubscribeURL once (the deploy notes say how); it is never fetched from here
            log.warning("SNS subscription for %s waits for confirmation: %s", data.get("TopicArn"), data.get("SubscribeURL"))
            return {**out, "confirm": "Open the SubscribeURL from this message once to confirm the subscription"}
    with SessionLocal() as db:
        for ev in events:
            result = mailer.apply_event(db, provider, ev)
            out[result] += 1
        db.commit()
    return out


# ---------------------------------------------------------------- unsubscribe

def mask(address: str) -> str:
    local, _, domain = address.partition("@")
    shown = local[:2] if len(local) > 3 else local[:1]
    return f"{shown}{'•' * max(2, len(local) - len(shown))}@{domain}"


def _target(db, token: str) -> tuple[MailOutbox, Firm]:
    outbox_id = mailer.read_unsubscribe_token(token)
    row = db.get(MailOutbox, outbox_id) if outbox_id else None
    firm = db.get(Firm, row.firm_id) if row and row.firm_id else None
    if row is None or firm is None:
        raise HTTPException(404, "This unsubscribe link is not valid")
    return row, firm


def _state(db, row: MailOutbox, firm: Firm) -> dict:
    unsubscribed = db.scalar(select(MailSuppression.id).where(
        MailSuppression.firm_id == firm.id, MailSuppression.address == mailer.normal_address(row.to_address),
        MailSuppression.reason == "unsubscribe",
    ).limit(1)) is not None
    return {"firm": firm.name, "brand_color": firm.brand_color, "address": mask(row.to_address),
            "unsubscribed": unsubscribed}


@router.get("/unsubscribe/{token}")
def unsubscribe_info(token: str, db: Db, request: Request):
    row, firm = _target(db, token)
    if "text/html" in request.headers.get("accept", ""):
        # a mail app without RFC 8058 one-click opens the List-Unsubscribe link in a browser
        return RedirectResponse(mailer.unsubscribe_page_url(row.id), status_code=303)
    return _state(db, row, firm)


@router.post("/unsubscribe/{token}")
def unsubscribe(token: str, db: Db):
    row, firm = _target(db, token)
    mailer.suppress(db, firm.id, row.to_address, "unsubscribe", row.id, "Unsubscribe link")
    # the marketing consent of every investor at this address ends too (undo does not give it back)
    consent.withdraw_marketing_by_address(db, firm.id, row.to_address)
    db.commit()
    return _state(db, row, firm)


@router.post("/unsubscribe/{token}/undo")
def resubscribe(token: str, db: Db):
    row, firm = _target(db, token)
    mailer.unsuppress(db, firm.id, row.to_address, "unsubscribe")
    db.commit()
    return _state(db, row, firm)
