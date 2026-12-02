"""RTA level 2: the firm's inbound mailbox for registrar mail.

Public (no sign-in; the provider's signature is the proof):
- POST /inbound/hooks/{provider}       postmark | mailgun-mime (or mailgun) | ses | resend | generic. 401 unless verified;
                                       503 (Retry-After) when the mail cannot be fetched yet. Mail to no
                                       firm's address is answered 200 and dropped, so it is not retried;
                                       so is a mail that cannot be parsed (kept as a failed row).
Office:
- GET  /inbound                         the address, allowed senders, IMAP settings (never the password), counts
- POST /inbound/address/rotate          a new address; the old one keeps working for a few days   (partner)
- PUT  /inbound/senders                 the firm's extra allowed senders                           (partner)
- PUT  /inbound/imap · DELETE           the mailbox to poll; the app password is write-only        (partner, 2-step)
- POST /inbound/imap/check              sign in and open the folder, nothing read                  (partner, 2-step)
- POST /inbound/imap/poll               poll now (a job)
- GET  /inbound/messages[/{id}]         the inbox log: each mail and what each attachment became
- POST /inbound/messages/{id}/release   read a held mail anyway (optionally allow its sender)
- POST /inbound/messages/{id}/dismiss   put a held, failed or stuck mail or a forwarding confirmation away
- POST /inbound/messages/{id}/retry     read a failed, partly imported or stuck mail again
- POST /inbound/test                    a synthetic CAMS mail through the whole path, import skipped

Everything is limited to the caller's firm: another firm's mail is a 404.

The IMAP app password opens the agent's whole mailbox, so changing where it is sent (server, port, user)
needs the password typed again, and every IMAP change or sign-in check needs a partner with two-step
verification confirmed in the last 15 minutes (the same rule as registrar credentials).
"""

from __future__ import annotations

import logging
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import func, select
from starlette.concurrency import run_in_threadpool

from .. import audit
from ..deps import Db, Partner, require_recent_mfa
from ..integrations import inbound_providers as providers
from ..model_parts.inbound_mail import PROCESSED_ACTIONS, InboundAttachment, InboundMessage
from ..model_parts.jobs import Job
from ..model_parts.sessions import UserMfa
from ..models import User
from ..services.inbound import imap_poll, mime, service

log = logging.getLogger("app.inbound")

router = APIRouter(prefix="/inbound", tags=["inbound"])

MB = 1024 * 1024
HOOK_LIMIT = 45 * MB  # INBOUND_MAX_MB (40) plus base64 and form overhead
RETRY_AFTER = 120


def _owner(user: User) -> None:
    if user.role != "partner":
        raise HTTPException(403, "Only the firm's partner can change the inbound mailbox")


def _refused(e: service.InboundError) -> HTTPException:
    return HTTPException(404 if "not found" in str(e).lower() else 409, str(e))


def imap_editor(request: Request, db: Db, user: Partner) -> User:
    """A partner (not staff) with two-step verification on, confirmed in this session recently."""
    _owner(user)
    mfa = db.get(UserMfa, user.id)
    if mfa is None or mfa.enabled_at is None:
        raise HTTPException(403, "Turn on two-step verification (Account → Two-step verification) to change the mailbox.",
                            headers={"X-MFA-Required": "enrol"})
    return require_recent_mfa()(request, db, user)


ImapEditor = Annotated[User, Depends(imap_editor)]


# ---------------------------------------------------------------- the provider webhook

@router.post("/hooks/{provider}", max_body_size=HOOK_LIMIT)
async def hook(provider: str, request: Request, db: Db):
    cfg = providers.config()
    adapter = providers.adapter_for(provider, cfg)
    if adapter is None:
        raise HTTPException(404, "Unknown inbound provider")
    body = await request.body()
    form = None
    ctype = request.headers.get("content-type", "")
    if ctype.startswith(("multipart/form-data", "application/x-www-form-urlencoded")):
        parsed = await request.form(max_part_size=HOOK_LIMIT, max_files=60)
        form = {}
        for key, value in parsed.multi_items():
            if hasattr(value, "read"):
                form[key] = (value.filename or "", value.content_type or "application/octet-stream", await value.read())
            else:
                form[key] = value
    req = providers.Request(dict(request.headers), body, form)
    try:
        # SNS verification may fetch Amazon's certificate and the S3 / Resend fetch is network: off the event loop
        await run_in_threadpool(adapter.verify, req)
        delivery = await run_in_threadpool(adapter.parse, req)
    except providers.InboundRejected as e:
        log.warning("inbound %s webhook refused: %s", provider, e)
        raise HTTPException(401, "The request could not be verified") from None
    except providers.InboundUnavailable as e:
        log.warning("inbound %s mail not fetched yet: %s", provider, e)
        return JSONResponse({"detail": "Try again later"}, status_code=503, headers={"Retry-After": str(RETRY_AFTER)})
    if delivery.note:
        return {"accepted": 0, "note": delivery.note}
    return await run_in_threadpool(_deliver, db, delivery, cfg)


def _deliver(db, delivery: providers.Delivery, cfg: providers.InboundConfig) -> dict:
    if not delivery.raw:
        return {"accepted": 0, "note": "No mail in the request"}
    if len(delivery.raw) > cfg.max_mb * MB:
        return {"accepted": 0, "note": f"The mail is larger than {cfg.max_mb} MB and was dropped"}
    try:
        parsed = mime.parse(delivery.raw)
        recipients, message_id = parsed.recipients, parsed.message_id
    except mime.Unreadable:  # kept as a failed row for the firm the provider says it was for
        recipients, message_id = [], None
    targets = service.firms_for(db, [*delivery.recipients, *recipients], cfg)
    if not targets:
        log.info("inbound mail %s to no firm's address dropped", message_id)
        return {"accepted": 0, "duplicates": 0, "unknown_recipient": True}
    out = {"accepted": 0, "duplicates": 0, "unknown_recipient": False}
    for firm_id, address in targets:
        # the provider's own verdict only; with none, receive reads nothing from the mail's headers
        msg, created = service.receive(db, firm_id, delivery.raw, channel="webhook", provider=delivery.provider,
                                       recipient=address, verdict=delivery.verdict or mime.Verdict(source=delivery.provider),
                                       hold_reason=delivery.hold_reason)
        if created:
            if msg.status == "received":
                service.queue(db, msg)
            out["accepted"] += 1
        else:
            out["duplicates"] += 1
    db.commit()
    return out


# ---------------------------------------------------------------- rows

def _imap(s) -> dict:
    return {
        "enabled": bool(s and s.imap_enabled), "host": s.imap_host if s else None, "port": s.imap_port if s else 993,
        "user": s.imap_user if s else None, "password_set": bool(s and s.imap_password),
        "folder": s.imap_folder if s else "INBOX", "sender_filter": s.imap_sender_filter if s else None,
        "processed_action": s.imap_processed_action if s else "label",
        "processed_folder": s.imap_processed_folder if s else "MFD Office/Imported",
        "last_polled_at": s.imap_last_polled_at if s else None, "last_error": s.imap_last_error if s else None,
        "last_uid": s.imap_last_uid if s else 0,
    }


def _attachment_row(a: InboundAttachment) -> dict:
    return {"id": a.id, "filename": a.filename, "content_type": a.content_type, "size": a.size, "status": a.status,
            "detail": a.detail, "upload_id": a.upload_id, "stored_file_id": a.stored_file_id}


def _message_row(m: InboundMessage, atts: list[InboundAttachment], job: Job | None = None, stuck: bool = False) -> dict:
    return {
        "id": m.id, "channel": m.channel, "provider": m.provider, "recipient": m.recipient, "from": m.from_address,
        "subject": m.subject, "message_id": m.message_id, "sent_at": m.sent_at, "received_at": m.received_at,
        "spf": m.spf, "dkim": m.dkim, "dmarc": m.dmarc, "status": m.status, "reason": m.reason,
        "confirm_link": m.confirm_link if m.status == "confirm_forwarding" else None,
        "confirm_code": m.confirm_code if m.status == "confirm_forwarding" else None,
        "raw_file_id": m.raw_file_id, "released_at": m.released_at, "processed_at": m.processed_at,
        "job": {"id": job.id, "status": job.status} if job else None,
        "stuck": stuck,  # waiting or reading with nothing working on it: can be read again or dismissed
        "attachments": [_attachment_row(a) for a in atts],
    }


def _rows(db, messages: list[InboundMessage]) -> list[dict]:
    ids = [m.id for m in messages]
    atts: dict[int, list[InboundAttachment]] = {}
    if ids:
        for a in db.scalars(select(InboundAttachment).where(InboundAttachment.message_id.in_(ids))
                            .order_by(InboundAttachment.position)):
            atts.setdefault(a.message_id, []).append(a)
    job_ids = [m.job_id for m in messages if m.job_id]
    jobs = {j.id: j for j in db.scalars(select(Job).where(Job.id.in_(job_ids)))} if job_ids else {}
    return [_message_row(m, atts.get(m.id, []), jobs.get(m.job_id), service.stuck(db, m)) for m in messages]


# ---------------------------------------------------------------- the office

@router.get("")
def overview(db: Db, user: Partner):
    cfg = providers.config()
    current = service.current_address(db, user.firm_id, user.id)
    db.commit()
    s = service.settings_of(db, user.firm_id)
    counts = dict(db.execute(select(InboundMessage.status, func.count()).where(InboundMessage.firm_id == user.firm_id)
                             .group_by(InboundMessage.status)).all())
    return {
        "address": service.full_address(current.local_part, cfg),
        "address_created_at": current.created_at,
        "previous": [{"address": service.full_address(a.local_part, cfg), "accept_until": a.accept_until}
                     for a in service.previous_addresses(db, user.firm_id)],
        "domain": cfg.domain, "provider": cfg.provider, "simulated": cfg.provider == "mock",
        "imap_simulated": not cfg.imap_live, "grace_days": cfg.address_grace_days,
        "senders": {"builtin": list(service.BUILTIN_SENDERS), "extra": list((s.extra_senders or []) if s else [])},
        "imap": _imap(s), "counts": counts, "can_edit": user.role == "partner",
        "two_step_on": bool((mfa := db.get(UserMfa, user.id)) and mfa.enabled_at),
    }


@router.post("/address/rotate")
def rotate(db: Db, user: Partner, request: Request):
    _owner(user)
    cfg = providers.config()
    old = service.current_address(db, user.firm_id, user.id)
    old_address = service.full_address(old.local_part, cfg)
    new = service.rotate_address(db, user.firm_id, user.id, cfg)
    audit.record(db, request, "inbound.address_rotated", "inbound_address", new.id,
                 before={"address": old_address}, after={"address": service.full_address(new.local_part, cfg)})
    db.commit()
    return {"address": service.full_address(new.local_part, cfg), "old_accepts_until": old.accept_until}


class SendersIn(BaseModel):
    extra: list[str] = Field(default_factory=list, max_length=service.MAX_EXTRA_SENDERS)


@router.put("/senders")
def put_senders(body: SendersIn, db: Db, user: Partner, request: Request):
    _owner(user)
    before = service.allowed_senders(db, user.firm_id)
    try:
        extra = service.set_extra_senders(db, user.firm_id, body.extra)
    except service.InboundError as e:
        raise HTTPException(422, str(e)) from None
    audit.record(db, request, "inbound.senders_changed", "inbound_settings", user.firm_id,
                 before={"senders": before}, after={"senders": service.allowed_senders(db, user.firm_id)})
    db.commit()
    return {"builtin": list(service.BUILTIN_SENDERS), "extra": extra}


class ImapIn(BaseModel):
    enabled: bool = True
    host: str = Field(min_length=3, max_length=200)
    port: int = Field(993, ge=1, le=65535)
    user: str = Field(min_length=1, max_length=200)
    password: str | None = Field(None, max_length=300)  # leave out to keep the saved one
    folder: str = Field("INBOX", min_length=1, max_length=200)
    sender_filter: str | None = Field(None, max_length=300)
    processed_action: str = "label"
    processed_folder: str = Field("MFD Office/Imported", min_length=1, max_length=200)

    @field_validator("host")
    @classmethod
    def _host(cls, v: str) -> str:
        v = v.strip().lower()
        if not all(c.isalnum() or c in ".-:" for c in v):
            raise ValueError("Use the server's name, for example imap.gmail.com")
        return v

    @field_validator("processed_action")
    @classmethod
    def _action(cls, v: str) -> str:
        if v not in PROCESSED_ACTIONS:
            raise ValueError("Choose label, move or none")
        return v

    @field_validator("folder", "processed_folder")
    @classmethod
    def _folder(cls, v: str) -> str:
        v = v.strip()
        if any(ord(c) < 32 for c in v):
            raise ValueError("A folder name cannot hold control characters")
        return v


@router.put("/imap")
def put_imap(body: ImapIn, db: Db, user: ImapEditor, request: Request):
    s = service.settings_of(db, user.firm_id, create=True)
    before = _imap(s)
    # the saved password goes only to the server and user it was given for
    moved = (s.imap_host, int(s.imap_port or 993), s.imap_user) != (body.host, body.port, body.user.strip())
    if body.password:
        s.imap_password = body.password
    elif not s.imap_password:
        raise HTTPException(422, "Enter the mailbox's app password")
    elif moved:
        raise HTTPException(422, "Enter the app password again: the server, port or user name changed")
    changed_box = (s.imap_host, s.imap_user, s.imap_folder) != (body.host, body.user.strip(), body.folder)
    s.imap_enabled, s.imap_host, s.imap_port, s.imap_user = body.enabled, body.host, body.port, body.user.strip()
    s.imap_folder, s.imap_sender_filter = body.folder, (body.sender_filter or "").strip() or None
    s.imap_processed_action, s.imap_processed_folder = body.processed_action, body.processed_folder
    s.updated_by = user.id
    if changed_box:  # another mailbox or folder: its UIDs mean nothing here
        s.imap_uidvalidity, s.imap_last_uid, s.imap_last_error = None, 0, None
    after = _imap(s)
    audit.record(db, request, "inbound.imap_saved", "inbound_settings", user.firm_id, before=before,
                 after={**after, "password_changed": bool(body.password)})
    db.commit()
    return after


@router.delete("/imap")
def delete_imap(db: Db, user: ImapEditor, request: Request):
    s = service.settings_of(db, user.firm_id)
    if s is not None:
        s.imap_enabled, s.imap_password, s.imap_host, s.imap_user = False, None, None, None
        s.imap_uidvalidity, s.imap_last_uid, s.imap_last_error = None, 0, None
        audit.record(db, request, "inbound.imap_removed", "inbound_settings", user.firm_id)
        db.commit()
    return _imap(s)


@router.post("/imap/check")
def check_imap(db: Db, user: ImapEditor):
    s = service.settings_of(db, user.firm_id)
    if s is None or not (s.imap_host and s.imap_user and s.imap_password):
        raise HTTPException(409, "Save the server, user name and app password first")
    return imap_poll.check_connection(s)


@router.post("/imap/poll")
def poll_now(db: Db, user: Partner):
    from ..jobs import enqueue
    from ..jobs.handlers.inbound import POLL_KIND

    why = imap_poll.ready(service.settings_of(db, user.firm_id))
    if why:
        raise HTTPException(409, why)
    job = enqueue(db, POLL_KIND, {}, firm_id=user.firm_id, dedupe_key=f"inbound-imap:{user.firm_id}", created_by=user.id)
    db.commit()
    return {"job_id": job.id}


@router.get("/messages")
def messages(db: Db, user: Partner, status: Annotated[str | None, Query(max_length=20)] = None,
             limit: Annotated[int, Query(ge=1, le=500)] = 100):
    q = select(InboundMessage).where(InboundMessage.firm_id == user.firm_id)
    if status:
        q = q.where(InboundMessage.status == status)
    rows = list(db.scalars(q.order_by(InboundMessage.received_at.desc(), InboundMessage.id.desc()).limit(limit)))
    return _rows(db, rows)


@router.get("/messages/{message_id}")
def message(message_id: int, db: Db, user: Partner):
    try:
        m = service.message_of(db, user.firm_id, message_id)
    except service.InboundError as e:
        raise _refused(e) from None
    return _rows(db, [m])[0]


class ReleaseIn(BaseModel):
    allow_sender: bool = False


@router.post("/messages/{message_id}/release")
def release(message_id: int, body: ReleaseIn, db: Db, user: Partner, request: Request):
    if body.allow_sender:
        _owner(user)
    try:
        m = service.release(db, user.firm_id, message_id, user.id, body.allow_sender)
    except service.InboundError as e:
        raise _refused(e) from None
    job = service.queue(db, m, user.id)
    audit.record(db, request, "inbound.released", "inbound_message", m.id,
                 after={"from": m.from_address, "subject": m.subject, "allow_sender": body.allow_sender})
    db.commit()
    return _rows(db, [m])[0] | {"job_id": job.id}


@router.post("/messages/{message_id}/dismiss")
def dismiss(message_id: int, db: Db, user: Partner):
    try:
        m = service.dismiss(db, user.firm_id, message_id)
    except service.InboundError as e:
        raise _refused(e) from None
    db.commit()
    return _rows(db, [m])[0]


@router.post("/messages/{message_id}/retry")
def retry(message_id: int, db: Db, user: Partner, request: Request):
    try:
        m = service.read_again(db, user.firm_id, message_id)
    except service.InboundError as e:
        raise _refused(e) from None
    job = service.queue(db, m, user.id)
    audit.record(db, request, "inbound.read_again", "inbound_message", m.id, after={"from": m.from_address, "subject": m.subject})
    db.commit()
    return _rows(db, [m])[0] | {"job_id": job.id}


@router.post("/test")
def send_test(db: Db, user: Partner):
    try:
        m, job = service.send_test(db, user.firm_id, user.id)
    except service.InboundError as e:
        raise _refused(e) from None
    db.commit()
    return {"message_id": m.id, "job_id": job.id}
