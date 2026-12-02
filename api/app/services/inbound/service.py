"""Inbound registrar mail: addresses, the sender allowlist, receiving a mail and importing its files.

    msg, created = receive(db, firm_id, raw, channel="webhook", provider="postmark", recipient=..., verdict=...)
    job = queue(db, msg)          # the `inbound.process` job then runs `process`
    db.commit()

Rules
- A firm's mail is found by its address only: `<local part>@INBOUND_DOMAIN`, current or retired within
  the grace period. A mail to two firms' addresses becomes one row in each firm, read separately.
- One row per (firm, Message-ID): the same mail posted twice, or seen by both the webhook and IMAP, is
  received once and processed once. The raw MIME is kept in stored_files (kind inbound_mime).
- A mail is read only when its From address is on the allowlist (camsonline.com, kfintech.com,
  karvymfs.com and the firm's own additions) AND it is proved to come from that domain: by a verdict a
  trusted party vouches for (SES, Mailgun's SPF, Postmark's own Received-SPF, our relay's
  X-Inbound-Verdict, or the topmost Authentication-Results of a trusted IMAP server), or by a DKIM
  signature of the From domain that we verify ourselves, or by a trusted forwarder's ARC seal (`authn`).
  Headers inside the mail are never taken at their word. Mail with more than one From line is held.
  Anything else is held, kept and shown, and imports nothing until someone in the office releases it.
- A mail that cannot be parsed is kept as a 'failed' row (keyed on its bytes), never raised: a provider
  would otherwise retry it for hours, and an IMAP mailbox would be stuck on it.
- A Gmail or Outlook forwarding confirmation is shown to the agent with its link and code. It is never
  opened from here.
- Each attachment is kept as a registrar file (stored_files, kind rta_raw, source inbound) and read by
  `pipeline.ingest_stored_file`, which applies the firm's ARNs, passwords and quarantine as an upload
  does. Each attachment's status is recorded. A repeat run skips attachments already finished.
- A 'send test' mail is read like a real one up to the import, which it skips: nothing is added to
  the firm's books.
"""

from __future__ import annotations

import hashlib
import io
import logging
import re
import secrets
import string
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ... import audit
from ...integrations.filestore import FileRejected, clean_name, read_bytes, save_file, sniff
from ...integrations.inbound_providers import InboundConfig, config
from ...integrations.storage import NotStored, get_storage, make_key
from ...jobs import enqueue
from ...jobs.registry import Stopped
from ...model_parts.files import StoredFile
from ...model_parts.inbound_mail import InboundAddress, InboundAttachment, InboundMessage, InboundSettings
from ...model_parts.jobs import OPEN_STATUSES, Job
from ...model_parts.rta_intake import RtaPassword, RtaUploadFile
from ...models import Firm, RtaUpload
from ..rta import detect_feed, open_upload, pipeline
from ..rta.readers import RtaFileError, WrongPassword
from . import authn, mime
from .mime import Verdict

log = logging.getLogger("app.inbound")

PROCESS_KIND = "inbound.process"
BUILTIN_SENDERS = ("camsonline.com", "kfintech.com", "karvymfs.com")
FINAL = ("imported", "partial", "failed", "held", "no_files", "confirm_forwarding", "dismissed", "tested")
STALE_AFTER = timedelta(minutes=35)  # longer than the inbound.process job's time limit (30 minutes)
ATTACHMENT_FINAL = ("imported", "duplicate", "partial", "failed", "skipped", "tested")
# never registrar data: pictures in signatures, calendar invites, signatures, covering letters
SKIP_TYPES = ("image/", "text/calendar", "application/pkcs7-signature", "application/x-pkcs7-signature")
SKIP_SNIFFED = ("application/pdf",)
MAX_EXTRA_SENDERS = 30

_SENDER = re.compile(r"^(?:[a-z0-9._%+'-]+@)?(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,24}$")


class InboundError(ValueError):
    """Refused, with a reason that can be shown."""


def _now() -> datetime:
    return datetime.now(UTC)


# ---------------------------------------------------------------- addresses

def _slug(firm: Firm) -> str:
    base = (firm.slug or firm.name or "").lower()
    base = re.sub(r"[^a-z0-9]+", "-", base).strip("-")[:30].strip("-")
    return base or f"firm{firm.id}"


def _token(n: int = 8) -> str:
    alphabet = string.ascii_lowercase + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(n))


def full_address(local_part: str, cfg: InboundConfig | None = None) -> str:
    return f"{local_part}@{(cfg or config()).domain.lower()}"


def current_address(db: Session, firm_id: int, user_id: int | None = None) -> InboundAddress:
    """The firm's current inbound address, made on first use. Flushes; the caller commits."""
    row = db.scalar(select(InboundAddress).where(InboundAddress.firm_id == firm_id, InboundAddress.retired_at.is_(None)))
    if row is None:
        row = _new_address(db, firm_id, user_id)
    return row


def _new_address(db: Session, firm_id: int, user_id: int | None) -> InboundAddress:
    firm = db.get(Firm, firm_id)
    if firm is None:
        raise InboundError("Firm not found")
    for _ in range(5):
        local = f"{_slug(firm)}-{_token()}"
        if db.scalar(select(InboundAddress.id).where(InboundAddress.local_part == local)) is None:
            row = InboundAddress(firm_id=firm_id, local_part=local, created_by=user_id)
            db.add(row)
            db.flush()
            return row
    raise InboundError("Could not make a new address; try again")


def rotate_address(db: Session, firm_id: int, user_id: int | None = None, cfg: InboundConfig | None = None) -> InboundAddress:
    """Retire the current address (it keeps accepting mail for INBOUND_ADDRESS_GRACE_DAYS) and make a new one."""
    cfg = cfg or config()
    now = _now()
    old = db.scalar(select(InboundAddress).where(InboundAddress.firm_id == firm_id, InboundAddress.retired_at.is_(None)))
    if old is not None:
        old.retired_at = now
        old.accept_until = now + timedelta(days=max(cfg.address_grace_days, 0))
        db.flush()
    return _new_address(db, firm_id, user_id)


def previous_addresses(db: Session, firm_id: int) -> list[InboundAddress]:
    return list(db.scalars(select(InboundAddress).where(
        InboundAddress.firm_id == firm_id, InboundAddress.retired_at.is_not(None), InboundAddress.accept_until > _now(),
    ).order_by(InboundAddress.retired_at.desc())))


def firms_for(db: Session, recipients: list[str], cfg: InboundConfig | None = None) -> list[tuple[int, str]]:
    """(firm_id, address) for each recipient that is a live inbound address of a firm, each firm once.
    `name+tag@domain` counts as `name@domain`."""
    cfg = cfg or config()
    domain = cfg.domain.lower()
    wanted: dict[str, str] = {}
    for r in recipients:
        r = (r or "").strip().lower()
        local, at, dom = r.rpartition("@")
        if not at or dom != domain or not local:
            continue
        wanted.setdefault(local.split("+", 1)[0], r)
    if not wanted:
        return []
    now = _now()
    rows = db.scalars(select(InboundAddress).where(InboundAddress.local_part.in_(list(wanted)))).all()
    out: dict[int, str] = {}
    for row in rows:
        live = row.retired_at is None or (row.accept_until is not None and row.accept_until > now)
        firm = db.get(Firm, row.firm_id)
        if live and firm is not None and firm.is_active and row.firm_id not in out:
            out[row.firm_id] = full_address(row.local_part, cfg)
    return list(out.items())


# ---------------------------------------------------------------- settings and the allowlist

def settings_of(db: Session, firm_id: int, create: bool = False) -> InboundSettings | None:
    row = db.get(InboundSettings, firm_id)
    if row is None and create:
        row = InboundSettings(firm_id=firm_id, extra_senders=[])
        db.add(row)
        db.flush()
    return row


def clean_sender(value: str) -> str:
    v = (value or "").strip().lower().lstrip("@")
    if not _SENDER.fullmatch(v):
        raise InboundError(f"“{value}” is not a domain (camsonline.com) or an address (ops@example.in)")
    return v


def set_extra_senders(db: Session, firm_id: int, values: list[str]) -> list[str]:
    out: list[str] = []
    for v in values:
        if not (v or "").strip():
            continue
        c = clean_sender(v)
        if c not in out and c not in BUILTIN_SENDERS:
            out.append(c)
    if len(out) > MAX_EXTRA_SENDERS:
        raise InboundError(f"At most {MAX_EXTRA_SENDERS} extra senders")
    row = settings_of(db, firm_id, create=True)
    row.extra_senders = out
    db.flush()
    return out


def allowed_senders(db: Session, firm_id: int) -> list[str]:
    row = settings_of(db, firm_id)
    return [*BUILTIN_SENDERS, *((row.extra_senders or []) if row else [])]


def sender_allowed(address: str | None, allow: list[str]) -> bool:
    """A full address must match exactly; a domain matches itself and its subdomains."""
    if not address or "@" not in address:
        return False
    address = address.lower()
    domain = address.rsplit("@", 1)[1]
    for entry in allow:
        if "@" in entry:
            if address == entry:
                return True
        elif domain == entry or domain.endswith("." + entry):
            return True
    return False


# ---------------------------------------------------------------- receiving

def find_message(db: Session, firm_id: int, key: str) -> InboundMessage | None:
    return db.scalar(select(InboundMessage).where(InboundMessage.firm_id == firm_id, InboundMessage.message_key == key))


def _keep_raw(db: Session, firm_id: int, raw: bytes, name: str, user_id: int | None) -> StoredFile:
    try:
        return save_file(db, firm_id=firm_id, kind="inbound_mime", data=raw, original_name=name, source="inbound",
                         created_by=user_id).file
    except FileRejected as e:
        if e.status == 413 or not raw:
            raise
        # A mail whose header block is longer than the type sniffer's sample can be judged "CSV" or
        # "binary"; it is still the mail we received, so it is kept as one.
        storage = get_storage()
        key = make_key(firm_id, "inbound_mime")
        storage.put(key, raw, "message/rfc822")
        row = StoredFile(firm_id=firm_id, kind="inbound_mime", original_name=clean_name(name, "email"),
                         content_type="message/rfc822", size=len(raw), sha256=hashlib.sha256(raw).hexdigest(),
                         backend=storage.name, storage_key=key, source="inbound", created_by=user_id,
                         retention_until=_now() + timedelta(days=90))
        db.add(row)
        db.flush()
        return row


def _cut(value: str | None, n: int) -> str | None:
    return (value or "")[:n] or None


def _verdict_json(verdict: Verdict, hold_reason: str | None) -> dict:
    return {"spf": _cut(verdict.spf, 12), "dkim": _cut(verdict.dkim, 12), "dmarc": _cut(verdict.dmarc, 12),
            "spf_domain": _cut(verdict.spf_domain, 200), "dkim_domains": [d[:200] for d in verdict.dkim_domains[:10]],
            "dmarc_domain": _cut(verdict.dmarc_domain, 200), "source": _cut(verdict.source, 80), "hold": hold_reason}


def receive(db: Session, firm_id: int, raw: bytes, *, channel: str, provider: str | None, recipient: str | None = None,
            verdict: Verdict | None = None, hold_reason: str | None = None, imap_uid: int | None = None,
            user_id: int | None = None, trusted_authserv: tuple[str, ...] = ()) -> tuple[InboundMessage, bool]:
    """Keep one mail for one firm. Returns (row, created); a mail already received (same Message-ID)
    comes back with created False and nothing is stored again. `verdict` is what a trusted party vouches
    for; without one, only the topmost Authentication-Results of a `trusted_authserv` server is read.
    A mail that cannot be parsed is kept as a 'failed' row. Flushes; the caller commits."""
    cfg = config()
    if len(raw) > cfg.max_mb * 1024 * 1024:
        raise InboundError(f"The mail is larger than {cfg.max_mb} MB")
    try:
        parsed = mime.parse(raw)
    except mime.Unreadable as e:
        return _receive_unreadable(db, firm_id, raw, str(e), channel=channel, provider=provider, recipient=recipient,
                                   imap_uid=imap_uid, user_id=user_id)
    earlier = find_message(db, firm_id, parsed.message_key)
    if earlier is not None:
        return earlier, False
    verdict = verdict or mime.verdict_from_headers(parsed, trusted_authserv)
    stored = _keep_raw(db, firm_id, raw, f"{parsed.subject or 'mail'}.eml", user_id)
    row = InboundMessage(
        firm_id=firm_id, message_key=parsed.message_key, message_id=_cut(parsed.message_id, 300), channel=channel,
        provider=_cut(provider, 12), recipient=_cut(recipient, 200), from_address=_cut(parsed.from_address, 300),
        from_domain=_cut(parsed.from_domain, 200), subject=_cut(parsed.subject, 500), sent_at=parsed.sent_at,
        spf=_cut(verdict.spf, 12), dkim=_cut(verdict.dkim, 12), dmarc=_cut(verdict.dmarc, 12), status="received",
        verdict=_verdict_json(verdict, hold_reason), raw_file_id=stored.id, imap_uid=imap_uid,
    )
    return _insert(db, row)


def _receive_unreadable(db: Session, firm_id: int, raw: bytes, why: str, *, channel: str, provider: str | None,
                        recipient: str | None, imap_uid: int | None, user_id: int | None) -> tuple[InboundMessage, bool]:
    key = mime.key_of(None, raw)
    earlier = find_message(db, firm_id, key)
    if earlier is not None:
        return earlier, False
    stored = _keep_raw(db, firm_id, raw, "unreadable-mail.eml", user_id)
    row = InboundMessage(
        firm_id=firm_id, message_key=key, channel=channel, provider=_cut(provider, 12), recipient=_cut(recipient, 200),
        status="failed", reason=f"{why}, so nothing in it was imported.", raw_file_id=stored.id, imap_uid=imap_uid,
        processed_at=_now(), verdict={"source": "none", "hold": None},
    )
    return _insert(db, row)


def _insert(db: Session, row: InboundMessage) -> tuple[InboundMessage, bool]:
    try:
        with db.begin_nested():
            db.add(row)
            db.flush()
    except IntegrityError:  # the same mail, received at the same moment by another request
        again = find_message(db, row.firm_id, row.message_key)
        if again is None:
            raise
        return again, False
    return row, True


def queue(db: Session, msg: InboundMessage, user_id: int | None = None) -> Job:
    job = enqueue(db, PROCESS_KIND, {"message_id": msg.id}, firm_id=msg.firm_id, dedupe_key=f"inbound:{msg.id}",
                  created_by=user_id)
    msg.job_id = job.id
    db.flush()
    return job


# ---------------------------------------------------------------- processing

def message_of(db: Session, firm_id: int, message_id: int) -> InboundMessage:
    msg = db.get(InboundMessage, message_id)
    if msg is None or msg.firm_id != firm_id:
        raise InboundError("Message not found")
    return msg


def stored_verdict(msg: InboundMessage) -> Verdict:
    """The verdict judged when the mail came in (the provider's, or the mail's topmost Authentication-Results)."""
    v = msg.verdict or {}
    return Verdict(spf=v.get("spf") or msg.spf or "none", dkim=v.get("dkim") or msg.dkim or "none",
                   dmarc=v.get("dmarc") or msg.dmarc or "none", spf_domain=v.get("spf_domain"),
                   dkim_domains=list(v.get("dkim_domains") or []), source=v.get("source") or "stored")


def process(db: Session, firm_id: int, message_id: int, *, check: Callable[[], None] | None = None) -> dict:
    """Read one received mail. Commits. Safe to repeat: a finished mail is left as it is and finished
    attachments are not read again."""
    msg = message_of(db, firm_id, message_id)
    if msg.status in FINAL:
        return summary(db, msg)
    raw_row = db.get(StoredFile, msg.raw_file_id) if msg.raw_file_id else None
    try:
        if raw_row is None or raw_row.firm_id != firm_id:
            raise NotStored("gone")
        raw = read_bytes(raw_row)
    except NotStored:
        return _finish(db, msg, "failed", "The mail is no longer kept, so it cannot be read.")
    try:
        parsed = mime.parse(raw)
    except mime.Unreadable as e:
        return _finish(db, msg, "failed", f"{e}, so nothing in it was imported.")
    verdict = stored_verdict(msg)
    msg.status = "processing"
    db.commit()

    if msg.channel != "test" and msg.released_at is None:
        hold = _hold_reason(db, msg, parsed, verdict, raw)
        if hold == "confirm":
            return summary(db, msg)
        if hold:
            return _finish(db, msg, "held", hold)

    if not parsed.attachments:
        return _finish(db, msg, "no_files", "The mail has no attachments.")
    rows = _attachment_rows(db, msg, parsed)
    for row, att in zip(rows, parsed.attachments, strict=True):
        if row.status in ATTACHMENT_FINAL:
            continue
        try:
            if check:
                check()
            if msg.channel == "test":
                _dry_run(db, firm_id, row, att)
            else:
                _import(db, firm_id, row, att, check)
            db.commit()
        except Stopped:
            db.rollback()
            _finish(db, msg, "failed", "Stopped before every attachment was read (it ran too long or was cancelled). "
                                       "Use Read again to try the rest.")
            raise
    return _finish(db, msg, *_overall(rows))


def _proof(db: Session, msg: InboundMessage, raw: bytes, parsed: mime.ParsedMail, verdict: Verdict) -> bool:
    """Whether the mail is proved to come from its From domain: the vouched-for verdict, else a DKIM
    signature of that domain we verify ourselves, else a trusted forwarder's ARC seal. What we found
    is recorded on the message (and its DKIM badge then speaks for the From domain)."""
    if verdict.passes_for(parsed.from_domain):
        return True
    domains, dkim_word = authn.dkim_check(raw, parsed.from_domain)
    record = dict(msg.verdict or {})
    record["own_dkim"] = {"result": dkim_word, "domains": domains}
    msg.dkim = dkim_word
    if domains:
        msg.verdict = record
        db.flush()
        return True
    arc = authn.arc_check(raw, parsed.from_domain)
    if arc is not None:
        record["arc"] = {"source": arc.source[:120], "spf": arc.spf, "dkim": arc.dkim, "dmarc": arc.dmarc}
        msg.dkim = "pass" if arc.dkim_domains else msg.dkim
    msg.verdict = record
    db.flush()
    return arc is not None


def _hold_reason(db: Session, msg: InboundMessage, parsed: mime.ParsedMail, verdict: Verdict, raw: bytes) -> str | None:
    provider_hold = (msg.verdict or {}).get("hold")
    if provider_hold:
        return provider_hold
    if parsed.from_count != 1:
        return ("The mail has " + ("no From line" if parsed.from_count == 0 else f"{parsed.from_count} From lines")
                + ", which forged mail uses to fool sender checks. Held.")
    proved: list[bool] = []

    def proven() -> bool:
        if not proved:
            proved.append(_proof(db, msg, raw, parsed, verdict))
        return proved[0]

    conf = mime.confirmation(parsed)
    if conf is not None:
        if not proven():
            return (f"This looks like a {conf.provider.title()} forwarding confirmation, but it could not be verified as "
                    "coming from them, so its link is not shown.")
        msg.confirm_link, msg.confirm_code = (conf.link or "")[:2000] or None, conf.code
        _finish(db, msg, "confirm_forwarding",
                f"{'Gmail' if conf.provider == 'gmail' else 'Outlook'} asks you to confirm forwarding to this address. "
                "Open the link yourself if you set up this forwarding; it is never opened for you.")
        return "confirm"
    if not sender_allowed(parsed.from_address, allowed_senders(db, msg.firm_id)):
        return (f"{parsed.from_address or 'The sender'} is not on the allowed senders list, so nothing was imported. "
                "Release it if you expected it, or add the sender to the list.")
    if not proven():
        return (f"The mail says it is from {parsed.from_domain}, but that could not be verified "
                f"(SPF {verdict.spf}, DKIM {msg.dkim or 'none'} for {parsed.from_domain}). Held in case it is forged.")
    return None


def _attachment_rows(db: Session, msg: InboundMessage, parsed: mime.ParsedMail) -> list[InboundAttachment]:
    have = {a.position: a for a in db.scalars(select(InboundAttachment).where(InboundAttachment.message_id == msg.id))}
    rows = []
    for i, att in enumerate(parsed.attachments):
        row = have.get(i)
        if row is None:
            row = InboundAttachment(message_id=msg.id, firm_id=msg.firm_id, position=i,
                                    filename=clean_name(att.filename, "attachment"), content_type=att.content_type[:120],
                                    size=len(att.data), status="queued")
            db.add(row)
        rows.append(row)
    db.flush()
    db.commit()
    return rows


def _skip_reason(att: mime.Attachment) -> str | None:
    if not att.data:
        return "The attachment is empty."
    if any(att.content_type.startswith(t) for t in SKIP_TYPES):
        return "Not a registrar file (a picture, an invitation or a signature)."
    if sniff(att.data) in SKIP_SNIFFED:
        return "A PDF is not a registrar data file. Add CAS statements on the CAS page."
    return None


def _import(db: Session, firm_id: int, row: InboundAttachment, att: mime.Attachment, check) -> None:
    skip = _skip_reason(att)
    if skip:
        row.status, row.detail = "skipped", skip
        return
    try:
        saved = save_file(db, firm_id=firm_id, kind="rta_raw", data=att.data, original_name=att.filename, source="inbound")
    except FileRejected as e:
        row.status, row.detail = "skipped", str(e)
        return
    row.stored_file_id = saved.file.id
    db.commit()
    try:
        upload = pipeline.ingest_stored_file(db, firm_id, saved.file.id, "inbound", check=check)
    except pipeline.IntakeError as e:
        row.status, row.detail = "failed", str(e)
        return
    except Stopped:
        db.rollback()
        row.status, row.upload_id = "failed", _upload_of(db, saved.file.id)
        row.detail = "Stopped before the end, so nothing from this file was saved. Use Read again to try it."
        db.commit()
        raise
    except Exception as e:
        db.rollback()
        log.exception("Inbound attachment %s could not be imported", row.id)
        row.status, row.upload_id = "failed", _upload_of(db, saved.file.id)
        row.detail = f"Could not import the file ({type(e).__name__}). Nothing from it was saved."
        return
    link = db.get(RtaUploadFile, upload.id)
    result = pipeline.outcome(upload, link)
    row.upload_id, row.result = upload.id, result
    if upload.status == "failed":
        row.status = "failed"
        row.detail = pipeline_failure(upload)
    elif upload.status == "partial":
        row.status, row.detail = "partial", f"{upload.imported} imported, {upload.errors} with errors"
    elif upload.imported == 0 and upload.duplicates > 0:
        row.status, row.detail = "duplicate", f"All {upload.duplicates} rows were imported before"
    else:
        row.status = "imported"
        row.detail = f"{upload.imported} imported" + (f", {upload.duplicates} already there" if upload.duplicates else "") + (
            f", {result['quarantined']} set aside (other ARNs)" if result["quarantined"] else "")


def _upload_of(db: Session, stored_file_id: int) -> int | None:
    return db.scalar(select(RtaUploadFile.upload_id).where(RtaUploadFile.stored_file_id == stored_file_id)
                     .order_by(RtaUploadFile.upload_id.desc()).limit(1))


def pipeline_failure(upload: RtaUpload) -> str:
    for entry in upload.log or []:
        if isinstance(entry, dict) and entry.get("level") == "error" and entry.get("message"):
            return str(entry["message"])[:500]
    return "The file could not be imported."


def _dry_run(db: Session, firm_id: int, row: InboundAttachment, att: mime.Attachment) -> None:
    skip = _skip_reason(att)
    if skip:
        row.status, row.detail = "skipped", skip
        return
    try:
        tables = open_upload(att.data, att.filename, pipeline.firm_passwords(db, firm_id))
    except WrongPassword:
        row.status, row.detail = "failed", "None of your saved zip passwords opens this file. Add it under Zip passwords."
        return
    except RtaFileError as e:
        row.status, row.detail = "failed", str(e)
        return
    found = []
    for t in tables:
        match = detect_feed(t)
        found.append({"feed": match.kind, "rows": len(t.rows), "password": t.password_used is not None})
    used = any(f["password"] for f in found)
    rows = sum(f["rows"] for f in found)
    row.status, row.result = "tested", {"tables": found}
    row.detail = (f"Read {len(found)} table{'s' if len(found) != 1 else ''} ({rows} rows: "
                  f"{', '.join(sorted({f['feed'] for f in found}))})" + (", opened with your saved zip password" if used else "")
                  + ". Test only: nothing was imported.")


def _overall(rows: list[InboundAttachment]) -> tuple[str, str]:
    statuses = [r.status for r in rows]
    if statuses and all(s == "tested" or s == "skipped" for s in statuses) and "tested" in statuses:
        return "tested", "Test mail read. Nothing was imported."
    useful = [s for s in statuses if s != "skipped"]
    if not useful:
        return "no_files", "No attachment is a registrar file."
    if all(s in ("imported", "duplicate") for s in useful):
        return "imported", "Every registrar file in the mail was imported."
    if any(s in ("imported", "duplicate", "partial") for s in useful):
        return "partial", "Some files were imported; see each attachment."
    return "failed", "No file in the mail could be imported; see each attachment."


def _finish(db: Session, msg: InboundMessage, status: str, reason: str | None) -> dict:
    msg.status, msg.reason, msg.processed_at = status, reason, _now()
    audit.record(db, None, f"inbound.{status}", "inbound_message", msg.id, firm_id=msg.firm_id,
                 after={"from": msg.from_address, "subject": msg.subject, "channel": msg.channel})
    db.commit()
    return summary(db, msg)


def summary(db: Session, msg: InboundMessage) -> dict:
    atts = db.scalars(select(InboundAttachment).where(InboundAttachment.message_id == msg.id).order_by(InboundAttachment.position))
    return {"message_id": msg.id, "status": msg.status, "reason": msg.reason,
            "attachments": [{"filename": a.filename, "status": a.status, "upload_id": a.upload_id} for a in atts]}


# ---------------------------------------------------------------- the office's actions

def release(db: Session, firm_id: int, message_id: int, user_id: int, allow_sender: bool = False) -> InboundMessage:
    """A held mail is read as if its sender were allowed. Optionally adds the sender to the list."""
    msg = message_of(db, firm_id, message_id)
    if msg.status != "held":
        raise InboundError("Only a held mail can be released")
    if "virus" in str((msg.verdict or {}).get("hold") or ""):
        raise InboundError("A mail the provider found a virus in cannot be released")
    if allow_sender and msg.from_address:
        row = settings_of(db, firm_id, create=True)
        set_extra_senders(db, firm_id, [*(row.extra_senders or []), msg.from_address])
    msg.status, msg.released_by, msg.released_at, msg.reason = "received", user_id, _now(), None
    db.flush()
    return msg


def stuck(db: Session, msg: InboundMessage) -> bool:
    """A mail left waiting or reading with nothing still working on it: its job ended (or it never had
    one, as IMAP mail is read inside the poll) and it came in longer ago than a job may run."""
    if msg.status not in ("received", "processing"):
        return False
    job = db.get(Job, msg.job_id) if msg.job_id else None
    if job is not None and job.status in OPEN_STATUSES:
        return False
    if job is not None:
        return True
    return msg.received_at is not None and msg.received_at < _now() - STALE_AFTER


def dismiss(db: Session, firm_id: int, message_id: int) -> InboundMessage:
    msg = message_of(db, firm_id, message_id)
    if msg.status not in ("held", "confirm_forwarding", "failed", "no_files") and not stuck(db, msg):
        raise InboundError("This mail cannot be dismissed")
    msg.status = "dismissed"
    db.flush()
    return msg


def read_again(db: Session, firm_id: int, message_id: int) -> InboundMessage:
    """Read a failed, partly imported or stuck mail again (after adding a zip password or an ARN, say).
    Attachments already imported are kept; failed ones are read again. The caller queues the job."""
    msg = message_of(db, firm_id, message_id)
    if msg.status not in ("failed", "partial") and not stuck(db, msg):
        raise InboundError("Only a failed, partly imported or stuck mail can be read again")
    if msg.raw_file_id is None:
        raise InboundError("The mail is no longer kept, so it cannot be read again")
    for a in db.scalars(select(InboundAttachment).where(InboundAttachment.message_id == msg.id,
                                                        InboundAttachment.status == "failed")):
        a.status, a.detail = "queued", None
    msg.status, msg.reason, msg.processed_at = "received", None, None
    db.flush()
    return msg


def mark_failed(db: Session, firm_id: int, message_id: int, reason: str) -> None:
    """After an unexpected error: a mail is never left 'reading'."""
    msg = db.get(InboundMessage, message_id)
    if msg is not None and msg.firm_id == firm_id and msg.status in ("received", "processing"):
        _finish(db, msg, "failed", reason)


def test_mail(db: Session, firm_id: int, user_id: int | None = None) -> bytes:
    """A synthetic CAMS mailback mail to the firm's own address: a WBR2 file made from the firm's own
    folios (invented transactions), zipped with the firm's saved CAMS password when there is one."""
    from ..rta_import import sample_file

    address = full_address(current_address(db, firm_id, user_id).local_part)
    _, text = sample_file(db, firm_id, "CAMS")
    data, filename = text.encode(), "WBR2_TEST.csv"
    pw = db.scalar(select(RtaPassword).where(RtaPassword.firm_id == firm_id, RtaPassword.rta.in_(("CAMS", "ANY")))
                   .order_by(RtaPassword.id.desc()).limit(1))
    if pw is not None:
        import pyzipper

        buf = io.BytesIO()
        with pyzipper.AESZipFile(buf, "w", compression=pyzipper.ZIP_DEFLATED, encryption=pyzipper.WZ_AES) as z:
            z.setpassword(pw.secret.encode())
            z.writestr(filename, data)
        data, filename = buf.getvalue(), "WBR2_TEST.zip"
    domain = config().domain
    auth = f"{domain}; spf=pass smtp.mailfrom=camsonline.com; dkim=pass header.d=camsonline.com; dmarc=pass"
    return mime.build_mime(
        from_="donotreply@camsonline.com", to=[address], subject="[TEST] CAMS mailback WBR2 (synthetic)",
        message_id=f"<test-{secrets.token_hex(8)}@{domain}>", date=_now(),
        text="A test mail made by MFD Office. The transactions in it are invented and are not imported.",
        headers=[("Authentication-Results", auth)],
        attachments=[mime.Attachment(filename, "application/zip" if filename.endswith(".zip") else "text/csv", data)],
    )


def send_test(db: Session, firm_id: int, user_id: int | None = None) -> tuple[InboundMessage, Job]:
    raw = test_mail(db, firm_id, user_id)
    address = full_address(current_address(db, firm_id, user_id).local_part)
    msg, _ = receive(db, firm_id, raw, channel="test", provider="test", recipient=address, user_id=user_id)
    return msg, queue(db, msg, user_id)
