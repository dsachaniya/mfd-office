"""WhatsApp and SMS: click-to-chat sharing, opt-ins, approved templates, shared links, delivery statuses.

Office (partner or staff):
- GET  /whatsapp/status                     modes, what a live provider still needs, the choices the forms offer
- POST /whatsapp/share                      a wa.me link with the text typed in, optionally with a secret link to
                                            the client's portfolio statement or a vault document. Nothing is sent
                                            from here: the office presses send in WhatsApp.
- GET  /whatsapp/opt-ins                    clients with their WhatsApp opt-in (q, state=in|none, arn_id)
- POST /whatsapp/opt-ins                    record an opt-in the investor gave (office, form or import)
- POST /whatsapp/opt-ins/{client_id}/withdraw
- GET  /whatsapp/opt-ins/{client_id}/history
- GET/POST /whatsapp/templates, PATCH/DELETE /whatsapp/templates/{id}            Meta-approved templates
- GET/POST /whatsapp/sms-templates, PATCH/DELETE /whatsapp/sms-templates/{id}    DLT-registered SMS templates
- POST /whatsapp/sms-templates/check        which registered template a text matches, and how many SMS it takes
- GET  /whatsapp/links, POST /whatsapp/links/{id}/revoke                          links shared on WhatsApp
- GET  /whatsapp/sends                      the latest WhatsApp and SMS messages and what the provider did

Investor: GET/POST /whatsapp/me             their own WhatsApp opt-in.

No sign-in:
- GET  /public/wa/{token}                   what a shared link opens (statement page or the document)
- GET  /whatsapp/hooks/meta                 Meta's subscription check (hub.verify_token)
- POST /whatsapp/hooks/{provider}           delivery statuses (meta: signed body; gupshup, aisensy: ?token=)
"""

from __future__ import annotations

import logging
import re
from datetime import UTC, datetime
from typing import Literal

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy import and_, func, or_, select
from sqlalchemy.exc import IntegrityError
from starlette.concurrency import run_in_threadpool

from .. import audit
from ..db import SessionLocal
from ..deps import CurrentUser, Db, Partner, get_client
from ..integrations import sms as sms_mod
from ..integrations import whatsapp as wa
from ..integrations.mail import render
from ..integrations.textmsg import MESSAGE_KINDS, MARKETING_KINDS, apply_status, masked
from ..integrations.whatsapp_share import create_link, find_link, link_state, link_url, message_page, statement_page
from ..model_parts.documents import Document
from ..model_parts.files import StoredFile
from ..model_parts.sms import DLT_CATEGORIES, SmsTemplate
from ..model_parts.whatsapp import (
    TEMPLATE_CATEGORIES,
    TEMPLATE_STATUSES,
    TextSend,
    WhatsAppOptIn,
    WhatsAppShareLink,
    WhatsAppTemplate,
)
from ..models import Client, Firm, Message, User
from ..services import engage

log = logging.getLogger("app.whatsapp")

router = APIRouter(tags=["whatsapp"])

MAX_TEXT = 1500
MAX_HOOK_BODY = 256 * 1024
RETRY_AFTER = 60
OFFICE_SOURCES = ("office", "form", "import")
PUBLIC_HEADERS = {
    "Cache-Control": "no-store", "X-Robots-Tag": "noindex, nofollow", "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; img-src data:; base-uri 'none'; "
                               "form-action 'none'; frame-ancestors 'none'",
}


def firm_of(db, user: User) -> Firm:
    return db.get(Firm, user.firm_id)


# ---------------------------------------------------------------- status

@router.get("/whatsapp/status")
def status(db: Db, user: Partner):
    s = wa.whatsapp_settings
    approved = db.scalar(select(func.count()).select_from(WhatsAppTemplate).where(
        WhatsAppTemplate.firm_id == user.firm_id, WhatsAppTemplate.status == "approved")) or 0
    opted = db.scalar(select(func.count()).select_from(WhatsAppOptIn).where(
        WhatsAppOptIn.firm_id == user.firm_id, WhatsAppOptIn.withdrawn_at.is_(None))) or 0
    sms_templates = db.scalar(select(func.count()).select_from(SmsTemplate).where(SmsTemplate.firm_id == user.firm_id)) or 0
    missing = [k for k in MESSAGE_KINDS if wa.template_for(db, user.firm_id, k) is None]
    return {
        "whatsapp": {"mode": s.mode, "provider": wa.PROVIDER_LABELS[s.mode], "simulated": wa.is_simulated(),
                     "problems": wa.live_problems(), "link_days": s.link_days, "approved_templates": approved,
                     "kinds_without_template": missing, "opt_ins": opted},
        "sms": {"mode": sms_mod.mode(), "provider": sms_mod.PROVIDER_LABELS[sms_mod.mode()], "simulated": sms_mod.is_simulated(),
                "problems": sms_mod.live_problems(), "sender_id": sms_mod.sms_settings.sender_id or None,
                "entity_id_set": bool(sms_mod.sms_settings.dlt_entity_id), "templates": sms_templates},
        "kinds": list(MESSAGE_KINDS), "param_fields": list(wa.PARAM_FIELDS), "template_categories": list(TEMPLATE_CATEGORIES),
        "template_statuses": list(TEMPLATE_STATUSES), "dlt_categories": list(DLT_CATEGORIES),
        "opt_in_sources": list(OFFICE_SOURCES),
    }


# ---------------------------------------------------------------- click-to-chat

class ShareIn(BaseModel):
    client_id: int | None = None
    text: str = ""
    attach: Literal["none", "portfolio", "document"] = "none"
    document_id: int | None = None
    # a greeting is marketing (needs consent where the gate asks for it); a message or report is service
    kind: Literal["message", "greeting"] = "message"


ATTACH_LABEL = {"portfolio": "Your portfolio statement"}


@router.post("/whatsapp/share")
def share(body: ShareIn, request: Request, db: Db, user: Partner):
    """The wa.me link to open. Merge fields {{client_name}} and {{firm_name}} are filled in."""
    firm = firm_of(db, user)
    text = (body.text or "").strip()
    if not text and body.attach == "none":
        raise HTTPException(400, "Write the message")
    if len(text) > MAX_TEXT:
        raise HTTPException(400, f"The message is too long (at most {MAX_TEXT} characters)")
    engage.check_fields(None, text)
    client = get_client(db, user, body.client_id) if body.client_id is not None else None
    if body.attach != "none" and client is None:
        raise HTTPException(400, "Choose the client the report is for")
    if client is not None:
        why = engage.consent_block(db, client, "greeting" if body.kind == "greeting" else "reminder")
        if why:
            raise HTTPException(400, f"Not shared: {why[0].lower()}{why[1:]}")
    fields = engage.fields_for(firm, client) if client else {"client_name": "", "firm_name": firm.name}
    text = render(text, fields)
    link = None
    if body.attach != "none":
        doc = None
        if body.attach == "document":
            doc = db.get(Document, body.document_id) if body.document_id else None
            if doc is None or doc.firm_id != user.firm_id or doc.client_id != client.id:
                raise HTTPException(404, "Document not found")
            f = db.get(StoredFile, doc.stored_file_id)
            if f is None or f.deleted_at is not None:
                raise HTTPException(400, "This document's file has been removed")
        row, token = create_link(db, firm, client, kind=body.attach, document_id=doc.id if doc else None, created_by=user.id)
        url = link_url(token)
        label = doc.title if doc else ATTACH_LABEL[body.attach]
        text = f"{text}\n\n{label}: {url}" if text else f"{label}: {url}"
        link = {"id": row.id, "url": url, "expires_at": row.expires_at, "kind": row.kind}
        audit.record(db, request, "whatsapp.share_link", "client", client.id, None,
                     {"link_id": row.id, "kind": row.kind, "document_id": row.document_id})
    number = wa.wa_number(client.mobile) if client else None
    db.commit()
    return {"url": wa.wa_me_url(number, text), "text": text, "number": number, "number_masked": masked(number),
            "no_number": client is not None and number is None, "link": link}


# ---------------------------------------------------------------- opt-ins

def opt_in_row(c: Client, row: WhatsAppOptIn | None) -> dict:
    number = wa.wa_number(c.mobile)
    return {
        "client_id": c.id, "client": c.name, "mobile": c.mobile, "number": number, "valid": number is not None,
        "opted_in": row is not None and row.mobile == number, "mismatch": row is not None and row.mobile != number,
        "source": row.source if row else None, "note": row.note if row else None, "given_at": row.given_at if row else None,
    }


def like(q: str) -> str:
    return "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


@router.get("/whatsapp/opt-ins")
def opt_ins(db: Db, user: Partner, q: str | None = None, state: Literal["all", "in", "none"] = "all",
            arn_id: int | None = None, limit: int = 2000):
    """Clients and their WhatsApp opt-in. "Opted in" needs an open opt-in for the client's current number,
    which is worked out from the stored mobile in Python; so the firm's clients are first read as id and
    two numbers only, the state is filtered on that, and the limit is applied after it. The counts are
    over every client the filters (ARN, search) select, not over the rows returned."""
    joined = and_(WhatsAppOptIn.client_id == Client.id, WhatsAppOptIn.withdrawn_at.is_(None))
    where = [Client.firm_id == user.firm_id]
    if arn_id is not None:
        where.append(Client.arn_id == arn_id)
    if q and q.strip():
        pattern = like(q.strip())
        where.append(or_(Client.name.ilike(pattern, escape="\\"), Client.mobile.ilike(pattern, escape="\\")))
    light = db.execute(select(Client.id, Client.mobile, WhatsAppOptIn.mobile).outerjoin(WhatsAppOptIn, joined)
                       .where(*where).order_by(Client.name, Client.id)).all()
    opted, no_number, wanted = 0, 0, []
    for cid, mobile, opt_mobile in light:
        number = wa.wa_number(mobile)
        is_in = opt_mobile is not None and opt_mobile == number
        opted += is_in
        no_number += number is None
        if state == "all" or (state == "in") == is_in:
            wanted.append(cid)
    page = wanted[:max(1, min(limit, 5000))]
    rows = []
    if page:
        query = (select(Client, WhatsAppOptIn).outerjoin(WhatsAppOptIn, joined)
                 .where(Client.firm_id == user.firm_id, Client.id.in_(page)).order_by(Client.name, Client.id))
        rows = [opt_in_row(c, o) for c, o in db.execute(query)]
    return {"rows": rows, "matched": len(wanted), "opted_in": opted, "no_number": no_number}


class OptInIn(BaseModel):
    client_id: int
    source: str = "office"
    note: str | None = None


@router.post("/whatsapp/opt-ins", status_code=201)
def record_opt_in(body: OptInIn, request: Request, db: Db, user: Partner):
    """Record that the investor agreed to WhatsApp messages from the firm on their current number.
    Say how in `note` ("said yes on a call on 2 Dec", "ticked the box on the KYC form")."""
    if body.source not in OFFICE_SOURCES:
        raise HTTPException(400, "Choose how the investor opted in")
    note = (body.note or "").strip()
    if len(note) < 3:
        raise HTTPException(400, "Say how the investor opted in, so the record stands up later")
    client = get_client(db, user, body.client_id)
    try:
        row = wa.record_opt_in(db, user.firm_id, client, source=body.source, note=note, given_by=user.id)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    audit.record(db, request, "whatsapp.opt_in", "client", client.id, None,
                 {"source": row.source, "note": row.note, "mobile": masked(row.mobile)})
    db.commit()
    return opt_in_row(client, row)


class WithdrawIn(BaseModel):
    reason: str | None = None


@router.post("/whatsapp/opt-ins/{client_id}/withdraw")
def withdraw_opt_in(client_id: int, body: WithdrawIn, request: Request, db: Db, user: Partner):
    client = get_client(db, user, client_id)
    row = wa.withdraw_opt_in(db, client.id, (body.reason or "").strip() or "Withdrawn by the office")
    if row is None:
        raise HTTPException(400, "This client has no WhatsApp opt-in")
    audit.record(db, request, "whatsapp.opt_out", "client", client.id, {"source": row.source}, {"reason": row.withdrawn_reason})
    db.commit()
    return opt_in_row(client, None)


@router.get("/whatsapp/opt-ins/{client_id}/history")
def opt_in_history(client_id: int, db: Db, user: Partner):
    client = get_client(db, user, client_id)
    rows = db.scalars(select(WhatsAppOptIn).where(WhatsAppOptIn.client_id == client.id).order_by(WhatsAppOptIn.given_at.desc()))
    names = dict(db.execute(select(User.id, User.name).where(User.firm_id == user.firm_id)).all())
    return [{"id": r.id, "mobile": r.mobile, "source": r.source, "note": r.note, "given_at": r.given_at,
             "given_by": names.get(r.given_by) if r.given_by else None, "withdrawn_at": r.withdrawn_at,
             "withdrawn_reason": r.withdrawn_reason} for r in rows]


# ---------------------------------------------------------------- the investor's own opt-in

def investor(db, user: User) -> Client:
    if user.role != "client" or not user.client_id:
        raise HTTPException(403, "Only an investor can do this")
    client = db.get(Client, user.client_id)
    if client is None or client.firm_id != user.firm_id:
        raise HTTPException(404, "Client not found")
    return client


@router.get("/whatsapp/me")
def my_opt_in(db: Db, user: CurrentUser):
    client = investor(db, user)
    row = wa.open_opt_in(db, client.id)
    number = wa.wa_number(client.mobile)
    return {"opted_in": row is not None and row.mobile == number, "number_masked": masked(number),
            "valid_number": number is not None, "given_at": row.given_at if row else None}


class MyOptIn(BaseModel):
    opt_in: bool


@router.post("/whatsapp/me")
def set_my_opt_in(body: MyOptIn, request: Request, db: Db, user: CurrentUser):
    client = investor(db, user)
    if body.opt_in:
        try:
            wa.record_opt_in(db, user.firm_id, client, source="investor", note="Turned on by the investor", given_by=user.id)
        except ValueError:
            raise HTTPException(400, "Your mobile number is missing or not valid. Ask your distributor to update it") from None
        audit.record(db, request, "whatsapp.opt_in", "client", client.id, None, {"source": "investor"})
    elif wa.withdraw_opt_in(db, client.id, "Turned off by the investor") is not None:
        audit.record(db, request, "whatsapp.opt_out", "client", client.id, None, {"source": "investor"})
    db.commit()
    return my_opt_in(db, user)


# ---------------------------------------------------------------- WhatsApp templates

class WaTemplateIn(BaseModel):
    name: str | None = None
    language: str | None = None
    category: str | None = None
    body: str | None = None
    params: list[str] | None = None
    uses: list[str] | None = None
    status: str | None = None


def wa_template_row(t: WhatsAppTemplate) -> dict:
    return {"id": t.id, "name": t.name, "language": t.language, "category": t.category, "body": t.body,
            "params": t.params or [], "uses": t.uses or [], "status": t.status, "updated_at": t.updated_at}


def check_uses(uses: list[str] | None) -> list[str]:
    out = [u for u in MESSAGE_KINDS if u in set(uses or [])]
    if not out or len(set(uses or [])) != len(out):
        raise HTTPException(400, "Choose which messages it carries: " + ", ".join(MESSAGE_KINDS))
    return out


def clean_wa_template(v: dict) -> dict:
    name = (v.get("name") or "").strip()
    if not re.fullmatch(r"[a-z0-9_]{1,120}", name):
        raise HTTPException(400, "Use the template name exactly as Meta approved it: small letters, digits and _")
    language = (v.get("language") or "en").strip()
    if not re.fullmatch(r"[a-z]{2,3}(_[A-Z]{2})?", language):
        raise HTTPException(400, "Language is a code such as en, en_US or hi")
    if v.get("category") not in TEMPLATE_CATEGORIES:
        raise HTTPException(400, "Category is marketing, utility or authentication")
    if v.get("status") not in TEMPLATE_STATUSES:
        raise HTTPException(400, "Status is approved, pending, rejected or paused")
    body = (v.get("body") or "").strip()
    if not 1 <= len(body) <= 1024:
        raise HTTPException(400, "Paste the approved text (at most 1,024 characters)")
    numbers = wa.placeholders(body)
    if numbers != list(range(1, len(numbers) + 1)):
        raise HTTPException(400, "Number the placeholders {{1}}, {{2}} … with none missing")
    params = list(v.get("params") or [])
    if len(params) != len(numbers):
        raise HTTPException(400, f"Choose what fills each placeholder: the text has {len(numbers)}, you chose {len(params)}")
    bad = [p for p in params if p not in wa.PARAM_FIELDS]
    if bad:
        raise HTTPException(400, "A placeholder can be filled with: " + ", ".join(wa.PARAM_FIELDS))
    uses = check_uses(v.get("uses"))
    if any(u in MARKETING_KINDS for u in uses) and v["category"] != "marketing":
        raise HTTPException(400, "Campaigns and greetings need a template in the marketing category")
    return {"name": name, "language": language, "category": v["category"], "body": body, "params": params,
            "uses": uses, "status": v["status"]}


def get_wa_template(db, user: User, template_id: int) -> WhatsAppTemplate:
    t = db.get(WhatsAppTemplate, template_id)
    if t is None or t.firm_id != user.firm_id:
        raise HTTPException(404, "Template not found")
    return t


def save_or_409(db, what: str) -> None:
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, f"You already have {what}") from None


@router.get("/whatsapp/templates")
def wa_templates(db: Db, user: Partner):
    rows = db.scalars(select(WhatsAppTemplate).where(WhatsAppTemplate.firm_id == user.firm_id).order_by(WhatsAppTemplate.name))
    return [wa_template_row(t) for t in rows]


@router.post("/whatsapp/templates", status_code=201)
def add_wa_template(body: WaTemplateIn, request: Request, db: Db, user: Partner):
    values = clean_wa_template({"category": "marketing", "status": "approved", **body.model_dump(exclude_none=True)})
    t = WhatsAppTemplate(firm_id=user.firm_id, **values)
    db.add(t)
    save_or_409(db, "a template with this name and language")
    audit.record(db, request, "whatsapp.template_add", "whatsapp_template", t.id, None, values)
    db.commit()
    return wa_template_row(t)


@router.patch("/whatsapp/templates/{template_id}")
def change_wa_template(template_id: int, body: WaTemplateIn, request: Request, db: Db, user: Partner):
    t = get_wa_template(db, user, template_id)
    before = wa_template_row(t)
    values = clean_wa_template({**before, **body.model_dump(exclude_unset=True)})
    for k, v in values.items():
        setattr(t, k, v)
    save_or_409(db, "a template with this name and language")
    audit.record(db, request, "whatsapp.template_change", "whatsapp_template", t.id,
                 {k: before[k] for k in values}, values)
    db.commit()
    return wa_template_row(t)


@router.delete("/whatsapp/templates/{template_id}", status_code=204)
def remove_wa_template(template_id: int, request: Request, db: Db, user: Partner):
    t = get_wa_template(db, user, template_id)
    audit.record(db, request, "whatsapp.template_remove", "whatsapp_template", t.id, wa_template_row(t), None)
    db.delete(t)
    db.commit()
    return Response(status_code=204)


# ---------------------------------------------------------------- SMS (DLT) templates

class SmsTemplateIn(BaseModel):
    name: str | None = None
    dlt_template_id: str | None = None
    body: str | None = None
    category: str | None = None
    uses: list[str] | None = None


def sms_template_row(t: SmsTemplate) -> dict:
    return {"id": t.id, "name": t.name, "dlt_template_id": t.dlt_template_id, "body": t.body, "category": t.category,
            "uses": t.uses or [], "variables": t.body.count(sms_mod.VAR), "updated_at": t.updated_at}


def clean_sms_template(v: dict) -> dict:
    name = (v.get("name") or "").strip()
    if not 1 <= len(name) <= 120:
        raise HTTPException(400, "Give the template a name")
    dlt = re.sub(r"\s", "", v.get("dlt_template_id") or "")
    if not re.fullmatch(r"\d{19}", dlt):
        raise HTTPException(400, "The DLT template id is the 19-digit number from your DLT platform")
    body = (v.get("body") or "").strip()
    if not 1 <= len(body) <= 2000 or not body.replace(sms_mod.VAR, "").strip():
        raise HTTPException(400, "Paste the registered text, with {#var#} where a value goes")
    if v.get("category") not in DLT_CATEGORIES:
        raise HTTPException(400, "Category is one of: " + ", ".join(DLT_CATEGORIES))
    uses = check_uses(v.get("uses"))
    if any(u in MARKETING_KINDS for u in uses) and v["category"] not in ("promotional", "service_explicit"):
        raise HTTPException(400, "Campaigns and greetings need a promotional or service-explicit template")
    return {"name": name, "dlt_template_id": dlt, "body": body, "category": v["category"], "uses": uses}


def get_sms_template(db, user: User, template_id: int) -> SmsTemplate:
    t = db.get(SmsTemplate, template_id)
    if t is None or t.firm_id != user.firm_id:
        raise HTTPException(404, "Template not found")
    return t


@router.get("/whatsapp/sms-templates")
def sms_templates(db: Db, user: Partner):
    rows = db.scalars(select(SmsTemplate).where(SmsTemplate.firm_id == user.firm_id).order_by(SmsTemplate.name))
    return [sms_template_row(t) for t in rows]


@router.post("/whatsapp/sms-templates", status_code=201)
def add_sms_template(body: SmsTemplateIn, request: Request, db: Db, user: Partner):
    values = clean_sms_template({"category": "service_implicit", **body.model_dump(exclude_none=True)})
    t = SmsTemplate(firm_id=user.firm_id, **values)
    db.add(t)
    save_or_409(db, "a template with this DLT template id")
    audit.record(db, request, "sms.template_add", "sms_template", t.id, None, values)
    db.commit()
    return sms_template_row(t)


@router.patch("/whatsapp/sms-templates/{template_id}")
def change_sms_template(template_id: int, body: SmsTemplateIn, request: Request, db: Db, user: Partner):
    t = get_sms_template(db, user, template_id)
    before = sms_template_row(t)
    values = clean_sms_template({**before, **body.model_dump(exclude_unset=True)})
    for k, v in values.items():
        setattr(t, k, v)
    save_or_409(db, "a template with this DLT template id")
    audit.record(db, request, "sms.template_change", "sms_template", t.id, {k: before[k] for k in values}, values)
    db.commit()
    return sms_template_row(t)


@router.delete("/whatsapp/sms-templates/{template_id}", status_code=204)
def remove_sms_template(template_id: int, request: Request, db: Db, user: Partner):
    t = get_sms_template(db, user, template_id)
    audit.record(db, request, "sms.template_remove", "sms_template", t.id, sms_template_row(t), None)
    db.delete(t)
    db.commit()
    return Response(status_code=204)


class SmsCheckIn(BaseModel):
    text: str = Field(max_length=sms_mod.MAX_TEXT)
    kind: str = "reminder"


@router.post("/whatsapp/sms-templates/check")
def check_sms(body: SmsCheckIn, db: Db, user: Partner):
    if body.kind not in MESSAGE_KINDS:
        raise HTTPException(400, "Kind must be one of: " + ", ".join(MESSAGE_KINDS))
    text = (body.text or "").strip()
    t = sms_mod.match_template(db, user.firm_id, text, body.kind)
    return {"template": sms_template_row(t) if t else None, "segments": sms_mod.segments(text) if text else 0,
            "characters": len(text)}


# ---------------------------------------------------------------- shared links and sends

@router.get("/whatsapp/links")
def links(db: Db, user: Partner, client_id: int | None = None, limit: int = 200):
    q = (select(WhatsAppShareLink, Client.name, Document.title)
         .join(Client, Client.id == WhatsAppShareLink.client_id)
         .outerjoin(Document, Document.id == WhatsAppShareLink.document_id)
         .where(WhatsAppShareLink.firm_id == user.firm_id))
    if client_id is not None:
        q = q.where(WhatsAppShareLink.client_id == get_client(db, user, client_id).id)
    rows = db.execute(q.order_by(WhatsAppShareLink.created_at.desc(), WhatsAppShareLink.id.desc()).limit(max(1, min(limit, 1000))))
    names = dict(db.execute(select(User.id, User.name).where(User.firm_id == user.firm_id)).all())
    now = datetime.now(UTC)
    return [{"id": r.id, "client_id": r.client_id, "client": name, "kind": r.kind, "document": title,
             "created_at": r.created_at, "created_by": names.get(r.created_by) if r.created_by else None,
             "expires_at": r.expires_at, "state": link_state(r, now), "open_count": r.open_count,
             "last_opened_at": r.last_opened_at} for r, name, title in rows]


@router.post("/whatsapp/links/{link_id}/revoke")
def revoke_link(link_id: int, request: Request, db: Db, user: Partner):
    row = db.get(WhatsAppShareLink, link_id)
    if row is None or row.firm_id != user.firm_id:
        raise HTTPException(404, "Link not found")
    if row.revoked_at is None:
        row.revoked_at = datetime.now(UTC)
        audit.record(db, request, "whatsapp.link_revoke", "client", row.client_id, None, {"link_id": row.id})
        db.commit()
    return {"id": row.id, "state": link_state(row)}


@router.get("/whatsapp/sends")
def sends(db: Db, user: Partner, channel: Literal["whatsapp", "sms"] | None = None, limit: int = 100):
    q = (select(TextSend, Message, Client.name)
         .join(Message, Message.id == TextSend.message_id)
         .outerjoin(Client, Client.id == Message.client_id)
         .where(TextSend.firm_id == user.firm_id))
    if channel:
        q = q.where(TextSend.channel == channel)
    rows = db.execute(q.order_by(TextSend.id.desc()).limit(max(1, min(limit, 500))))
    return [{"id": s.id, "message_id": m.id, "channel": s.channel, "client": name, "kind": m.kind,
             "to": masked(m.to_address), "provider": s.provider, "template": s.template_name, "status": m.status,
             "provider_status": s.status, "error": m.error or s.error, "note": s.note, "created_at": s.created_at}
            for s, m, name in rows]


# ---------------------------------------------------------------- what a shared link opens (no sign-in)

def _html(content: str, status_code: int = 200) -> HTMLResponse:
    return HTMLResponse(content, status_code=status_code, headers=PUBLIC_HEADERS)


@router.get("/public/wa/{token}")
def open_link(token: str, db: Db):
    from ..integrations.filestore import read_bytes, served_type
    from ..integrations.storage import NotStored, content_disposition

    row = find_link(db, token)
    if row is None:
        return _html(message_page(None, "Link not found", "This link is not valid. Ask your distributor for a new one."), 404)
    firm = db.get(Firm, row.firm_id)
    state = link_state(row)
    if state != "active" or firm is None or not firm.is_active or firm.status in ("suspended", "closing"):
        text = (f"This link has {'expired' if state == 'expired' else 'been withdrawn'}. Ask {firm.name if firm else 'your distributor'} "
                "for a new one.")
        return _html(message_page(firm.name if firm else None, "Link no longer works", text,
                                  firm.brand_color if firm else "#0f766e"), 410)
    row.open_count = (row.open_count or 0) + 1
    row.last_opened_at = datetime.now(UTC)
    if row.kind == "portfolio":
        page = statement_page(db, row)
        db.commit()
        return _html(page)
    doc = db.get(Document, row.document_id) if row.document_id else None
    f = db.get(StoredFile, doc.stored_file_id) if doc else None
    if doc is None or f is None or f.deleted_at is not None:
        db.rollback()
        return _html(message_page(firm.name, "Document removed", "This document is no longer available.", firm.brand_color), 410)
    try:
        data = read_bytes(f)
    except NotStored:
        db.rollback()
        return _html(message_page(firm.name, "Document removed", "This document is no longer available.", firm.brand_color), 410)
    db.commit()
    return Response(data, media_type=served_type(f.content_type),
                    headers={**PUBLIC_HEADERS, "Content-Disposition": content_disposition(f.original_name)})


# ---------------------------------------------------------------- provider webhooks (no sign-in)

@router.get("/whatsapp/hooks/meta")
def meta_subscribe(request: Request):
    """Meta calls this once when the webhook is set up and expects hub.challenge back."""
    p = request.query_params
    if wa.mode() != "meta":
        raise HTTPException(404, "Meta is not the WhatsApp provider in use")
    if p.get("hub.mode") == "subscribe" and wa.verify_subscription(p.get("hub.verify_token")):
        return PlainTextResponse(p.get("hub.challenge", ""))
    raise HTTPException(403, "Wrong verify token")


@router.post("/whatsapp/hooks/{provider}")
async def provider_hook(provider: str, request: Request):
    if provider not in wa.LIVE_PROVIDERS or provider != wa.mode():
        # only the provider WHATSAPP_MODE names is listened to; in mock mode, none
        raise HTTPException(404, "Not the WhatsApp provider in use")
    body = await request.body()
    if len(body) > MAX_HOOK_BODY:
        raise HTTPException(413, "Too large")
    try:
        wa.verify_webhook(provider, {k.lower(): v for k, v in request.headers.items()}, body, dict(request.query_params))
        events, replies = wa.parse_webhook(provider, body)
    except wa.WebhookError as exc:
        log.warning("whatsapp webhook %s refused: %s", provider, exc)
        raise HTTPException(401, "The request could not be verified") from None
    out = await run_in_threadpool(_apply_hook, provider, events, replies)
    if out["unmatched"]:
        return JSONResponse(out, status_code=503, headers={"Retry-After": str(RETRY_AFTER)})
    return out


def _apply_hook(provider: str, events, replies) -> dict:
    out = {"received": len(events), "applied": 0, "duplicate": 0, "ignored": 0, "unmatched": 0, "opt_outs": 0}
    with SessionLocal() as db:
        for ev in events:
            out[apply_status(db, provider, ev.provider_message_id, ev.status, ev.error)] += 1
        for reply in replies:
            out["opt_outs"] += wa.apply_reply(db, reply)
        db.commit()
    return out
