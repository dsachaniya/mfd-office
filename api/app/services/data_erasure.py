"""Erasing data: one investor on request, a whole firm after it closes, and old files on a timer.

Investor erasure (`erase_client`), carried out by a partner from the office's data request queue:
- the investor's sign-in is deleted (its sessions end first), so the account can no longer sign in;
- the files about them (CAS statements, documents) lose their bytes and rows, and the messages and
  queued emails to them are deleted;
- with a retention hold (`ledger_hold`: an agent-held transaction younger than DATA_LEDGER_HOLD_YEARS,
  8 by default), the client row stays as "Erased investor <id>" with no name, PAN, contacts, address,
  dates or notes, its bank accounts, nominees, joint holders, goals, other assets and every other row
  that belongs only to them are deleted, and the folios, transactions and SIPs stay, anonymised by
  being tied to that blank record (the firm's record-keeping duty);
- with no hold, the client row is deleted and everything hanging off it goes with it;
- either way, what names them outside the client row is cleared: the registrar's brokerage lines
  (investor name and raw columns), the CRM lead they once were, the sender and subject of mail they
  sent the firm (and its raw copy), and the personal columns of any other row that only points at
  them (`_scrub_linked_rows`, read from the database's foreign keys, so later tables are covered);
- their PAN, folio numbers and email addresses go on the firm's suppression list (`erased_subjects`)
  as one-way codes, and a kept record has every profile field locked, so the registrar feeds that
  keep sending their folios do not bring them back (`suppressed` is the check the RTA imports call).
One `client.erased` audit event records what was done, with counts and no personal data.

Firm closure (`request_closure`): a partner asks, the firm's Razorpay subscription is cancelled at
the end of the paid period (`stop_billing`), and the firm turns read-only (`FirmClosingMiddleware`)
for DATA_CLOSURE_GRACE_DAYS (30), during which it may still sign in, export and change its mind
(`cancel_closure`). Then the `data.firm_closures` job calls `hard_delete_firm`: any Razorpay
subscription still live is cancelled at once (or the delete waits and retries), the platform's own
GST invoices, payments and billing details are copied to `retained_billing_records` (kept
DATA_BILLING_RETENTION_YEARS, 8), the firm's Razorpay webhook bodies are deleted, every stored
file's bytes and the firm's whole storage prefix (`<firm_id>/`) go, the firm row is deleted (the
database cascades through every table that names it, sessions included), any row left with that
firm_id is swept, and one `firm.deleted` audit event is written. Audit events themselves are append-only and
are not deleted here; they leave only through the audit retention purge (app/jobs/handlers/audit.py).

Retention (`retention_purge`, the daily `data.retention` job): raw registrar files, CAS PDFs and
inbound mail after DATA_RAW_FILE_DAYS (90), any file past its own `retention_until`, exports whose
link has expired, a deleted firm's billing records once their retention ends, ended sessions after
DATA_SESSION_DAYS and finished jobs after DATA_JOB_DAYS.

Backups: database dumps are kept BACKUP_RETENTION_DAYS (35, deploy/backup/backup.sh, with the newest
BACKUP_KEEP_MIN always kept), so erased or deleted data has left every backup that many days later.
Nothing is restored from a backup into a firm that was deleted.
"""

from __future__ import annotations

import json
import logging
import shutil
from datetime import UTC, date, datetime, timedelta
from typing import Any

from sqlalchemy import delete, func, or_, select, text, update
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool
from starlette.requests import cookie_parser

from .. import audit
from ..crypto import lookup_hash
from ..db import Base, SessionLocal
from ..integrations import filestore
from ..integrations.storage import LocalDisk, NotStored, Storage, get_storage, make_key
from ..model_parts.data_requests import DataExport, DataRequest, ErasedSubject, RetainedBillingRecord
from ..model_parts.files import StoredFile
from ..model_parts.mail import MailOutbox
from ..models import Client, Family, Firm, Folio, Message, Sip, Transaction, User
from . import sessions as session_service
from .data_export import ist, lifecycle_settings, now

log = logging.getLogger("app.data")

# rows an anonymised investor keeps: the ledger, and the records that prove what happened
LEDGER_TABLES = frozenset({"folios", "transactions", "sips", "consents", "data_requests", "brokerage", "sip_events"})


# ---------------------------------------------------------------- one investor

def ledger_hold(db: Session, client: Client, today: date | None = None) -> bool:
    """True while an agent-held transaction of this investor is younger than DATA_LEDGER_HOLD_YEARS."""
    years = lifecycle_settings().ledger_hold_years
    if years <= 0:
        return False
    today = today or date.today()
    try:
        cutoff = today.replace(year=today.year - years)
    except ValueError:  # 29 February
        cutoff = today.replace(year=today.year - years, day=28)
    q = (select(Transaction.id).join(Folio, Folio.id == Transaction.folio_id)
         .where(Transaction.client_id == client.id, Folio.held_via == "agent", Transaction.date >= cutoff).limit(1))
    return db.scalar(q) is not None


ANON_FIELDS = (
    "pan", "email", "mobile", "dob", "anniversary", "address", "city", "state", "pincode", "country", "occupation",
    "risk_profile", "bse_client_code", "nse_iin", "notes", "guardian_client_id", "family_id",
)

# Columns that hold a person's details in a table that only points at a client (SET NULL): they are
# cleared on erasure, so a row that outlives the link no longer names anyone.
PII_COLUMNS = frozenset({
    "name", "investor_name", "holder_name", "email", "mobile", "phone", "pan", "address", "city", "dob",
    "notes", "details", "raw", "from_address", "contact_name", "contact_email", "contact_phone", "source_detail",
})
# Handled one by one in erase_client, so the generic pass leaves them alone.
HANDLED_LINKS = frozenset({"clients", "users", "messages", "stored_files", "data_requests", "data_exports",
                           "brokerage_lines", "crm_leads", "erased_subjects"})


def all_profile_locks() -> list[str]:
    """Every field an import may set on a client, so a kept anonymised record is never refilled."""
    from .rta.investor_master import LOCKABLE

    return [*LOCKABLE, "name", "pan"]


def _owned_by_client_tables() -> list[tuple[Any, Any]]:
    """(table, column) for every table whose rows belong to one client (a CASCADE foreign key to
    clients.id), apart from the ledger and the sign-ins, which are handled on their own. Found from
    the metadata, so tables added by later packages are covered too."""
    out = []
    for table in Base.metadata.sorted_tables:
        if table.name in LEDGER_TABLES or table.name in ("users", "clients"):
            continue
        for fk in table.foreign_keys:
            if fk.column.table.name == "clients" and fk.column.name == "id" and (fk.ondelete or "").upper() == "CASCADE":
                out.append((table, fk.parent))
    return out


def _linked_not_owned(db: Session) -> list[tuple[str, str]]:
    """(table, column) for every foreign key to clients.id that does not delete its rows with the
    client, read from the database itself (the metadata and the migrated schema can differ)."""
    rows = db.execute(text(
        "SELECT c.conrelid::regclass::text, a.attname FROM pg_constraint c "
        "JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = c.conkey[1] "
        "WHERE c.contype = 'f' AND c.confrelid = 'clients'::regclass AND array_length(c.conkey, 1) = 1 "
        "AND c.confdeltype <> 'c' ORDER BY 1, 2"
    ))
    return [(t.split(".")[-1].strip('"'), col) for t, col in rows]


def _scrub_linked_rows(db: Session, client_id: int, label: str) -> dict[str, int]:
    """Clear the personal columns of rows that only point at this client (any table, any package)."""
    out: dict[str, int] = {}
    for table, column in _linked_not_owned(db):
        if table in HANDLED_LINKS:
            continue
        cols = db.execute(text(
            "SELECT column_name, is_nullable, data_type FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = :t"), {"t": table}).all()
        sets, params = [], {"c": client_id, "label": label}
        for name, nullable, data_type in cols:
            if name not in PII_COLUMNS or name == column:
                continue
            if nullable == "YES":
                sets.append(f'"{name}" = NULL')
            elif data_type in ("character varying", "text"):
                sets.append(f'"{name}" = :label')
        if sets:
            n = db.execute(text(f'UPDATE "{table}" SET {", ".join(sets)} WHERE "{column}" = :c'), params).rowcount or 0
            if n:
                out[f"{table}.scrubbed"] = n
    return out


def _delete_family_if_empty(db: Session, family_id: int | None, firm_id: int) -> int:
    if not family_id:
        return 0
    left = db.scalar(select(func.count()).select_from(Client).where(Client.family_id == family_id))
    if left:
        return 0
    return db.execute(delete(Family).where(Family.id == family_id, Family.firm_id == firm_id)).rowcount or 0


# ---------------------------------------------------------------- the suppression list

def _folio_lookup(folio_no: str | None) -> str | None:
    from .rta.folio import folio_key

    key = folio_key(folio_no) if folio_no else ""
    return lookup_hash(key, exact=True) if key else None


def record_subjects(db: Session, client: Client, folios: list[Folio], addresses: set[str], *,
                    keep_client: bool, request_id: int | None = None) -> int:
    """Add the erased investor's PAN, folios and email addresses to the firm's suppression list, as
    one-way codes. Returns how many entries were added."""
    wanted: list[tuple[str, str, int | None]] = []
    if client.pan:
        wanted.append(("pan", lookup_hash(client.pan.strip()), None))
    for f in folios:
        if code := _folio_lookup(f.folio_no):
            wanted.append(("folio", code, f.amc_id))
    for address in sorted(addresses):
        wanted.append(("email", lookup_hash(address), None))
    have = {(r.kind, r.lookup, r.amc_id) for r in db.scalars(select(ErasedSubject).where(
        ErasedSubject.firm_id == client.firm_id, ErasedSubject.lookup.in_([w[1] for w in wanted] or [""])))}
    added = 0
    for kind, code, amc_id in dict.fromkeys(wanted):
        if (kind, code, amc_id) in have:
            continue
        db.add(ErasedSubject(firm_id=client.firm_id, kind=kind, lookup=code, amc_id=amc_id,
                             client_id=client.id if keep_client else None, data_request_id=request_id))
        added += 1
    db.flush()
    return added


def suppressed(db: Session, firm_id: int, *, pan: str | None = None, folio_no: str | None = None,
               amc_id: int | None = None, email: str | None = None) -> ErasedSubject | None:
    """The suppression entry a registrar or CAS row matches, or None. For the RTA imports:
    a match with `client_id` set means "file it under that anonymised record and set no personal
    field"; a match without one means "skip the row: that investor was erased"."""
    conds = []
    if pan and pan.strip():
        conds.append((ErasedSubject.kind == "pan") & (ErasedSubject.lookup == lookup_hash(pan.strip())))
    if code := _folio_lookup(folio_no):
        c = (ErasedSubject.kind == "folio") & (ErasedSubject.lookup == code)
        if amc_id is not None:
            c = c & (ErasedSubject.amc_id.is_(None) | (ErasedSubject.amc_id == amc_id))
        conds.append(c)
    if email and email.strip():
        conds.append((ErasedSubject.kind == "email") & (ErasedSubject.lookup == lookup_hash(email.strip())))
    if not conds:
        return None
    q = select(ErasedSubject).where(ErasedSubject.firm_id == firm_id, or_(*conds)).order_by(ErasedSubject.client_id.is_(None), ErasedSubject.id)
    return db.scalars(q.limit(1)).first()


def lift_suppression(db: Session, firm_id: int, *, pan: str | None = None, folio_no: str | None = None) -> int:
    """For an erased investor who comes back to the firm of their own accord: let imports add them
    again. The caller commits."""
    codes = [c for c in (lookup_hash(pan.strip()) if pan and pan.strip() else None, _folio_lookup(folio_no)) if c]
    if not codes:
        return 0
    return db.execute(delete(ErasedSubject).where(ErasedSubject.firm_id == firm_id, ErasedSubject.lookup.in_(codes))).rowcount or 0


# ---------------------------------------------------------------- erasing one investor

def _scrub_investor_traces(db: Session, firm_id: int, client_id: int, folios: list[Folio], addresses: set[str]) -> dict[str, int]:
    """Personal data about the investor in records that do not hang off the client row."""
    from ..model_parts.brokerage_files import BrokerageLine
    from ..model_parts.crm import Lead
    from ..model_parts.inbound_mail import InboundMessage

    out: dict[str, int] = {}
    # the registrar's brokerage rows name the investor (and keep the file's other columns in raw)
    match = BrokerageLine.client_id == client_id
    numbers = sorted({f.folio_no for f in folios if f.folio_no})
    if numbers:
        amcs = sorted({f.amc_id for f in folios if f.amc_id})
        match = match | (BrokerageLine.folio.in_(numbers) & (BrokerageLine.amc_id.is_(None) | BrokerageLine.amc_id.in_(amcs)))
    out["brokerage_lines"] = db.execute(update(BrokerageLine).where(BrokerageLine.firm_id == firm_id, match)
                                        .values(investor_name=None, raw=None)).rowcount or 0
    # the lead they once were (its notes and tasks go with it)
    lead = Lead.client_id == client_id
    if addresses:
        lead = lead | func.lower(Lead.email).in_(addresses)
    out["crm_leads"] = db.execute(delete(Lead).where(Lead.firm_id == firm_id, lead)).rowcount or 0
    # mail they sent the firm's inbound address: the sender and subject go, and so does the raw mail
    if addresses:
        cond = or_(*[func.lower(InboundMessage.from_address).contains(a, autoescape=True) for a in addresses])
        mails = list(db.scalars(select(InboundMessage).where(InboundMessage.firm_id == firm_id, cond)))
        for m in mails:
            raw = db.get(StoredFile, m.raw_file_id) if m.raw_file_id else None
            if raw is not None and raw.purged_at is None:
                filestore.purge(db, raw)
            m.from_address = None
            m.subject = None
        out["inbound_messages"] = len(mails)
    db.flush()
    return {k: v for k, v in out.items() if v}


def erase_client(db: Session, client: Client, *, hold: bool | None = None, actor: User | None = None,
                 request: Any = None, request_id: int | None = None) -> dict:
    """Erase one investor (see the module docstring). The caller commits. Returns what was done."""
    firm_id, client_id = client.firm_id, client.id
    hold = ledger_hold(db, client) if hold is None else bool(hold)
    removed: dict[str, int] = {}
    label = f"Erased investor {client_id}"

    # the sign-in: sessions end, then the login itself goes (its 2FA, tokens and sessions cascade)
    logins = list(db.scalars(select(User).where(User.client_id == client_id, User.firm_id == firm_id)))
    addresses = {a.strip().lower() for a in [client.email, *(u.email for u in logins)] if a and a.strip()}
    folios = list(db.scalars(select(Folio).where(Folio.client_id == client_id)))
    for user in logins:
        session_service.end_all(db, user, "erased")
    login_ids = [u.id for u in logins]

    # registrar feeds keep sending this investor's folios: remember them (as one-way codes) first
    removed["suppressed"] = record_subjects(db, client, folios, addresses, keep_client=hold, request_id=request_id)

    # exports of their data, and any they made themselves: the ZIPs go with the rows
    q = select(DataExport).where(DataExport.firm_id == firm_id, DataExport.client_id == client_id)
    if login_ids:
        q = select(DataExport).where(DataExport.firm_id == firm_id, (DataExport.client_id == client_id) | DataExport.requested_by.in_(login_ids))
    exports = list(db.scalars(q))
    for export in exports:
        f = db.get(StoredFile, export.stored_file_id) if export.stored_file_id else None
        if f is not None and f.purged_at is None:
            filestore.purge(db, f)
        db.delete(export)
    removed["exports"] = len(exports)

    if logins:
        for user in logins:
            db.expunge(user)
        db.execute(delete(User).where(User.id.in_(login_ids)))
    removed["logins"] = len(logins)

    # files about this investor: bytes first, then rows
    files = list(db.scalars(select(StoredFile).where(StoredFile.firm_id == firm_id, StoredFile.client_id == client_id)))
    for f in files:
        if f.purged_at is None:
            get_storage(f.backend).delete(f.storage_key)
    if files:
        db.execute(delete(StoredFile).where(StoredFile.id.in_([f.id for f in files])))
    removed["files"] = len(files)

    # messages to them and the emails still in the outbox
    removed["messages"] = db.execute(delete(Message).where(Message.firm_id == firm_id, Message.client_id == client_id)).rowcount or 0
    if addresses:
        removed["emails"] = db.execute(
            delete(MailOutbox).where(MailOutbox.firm_id == firm_id, func.lower(MailOutbox.to_address).in_(addresses))
        ).rowcount or 0

    # their requests stay as a record, without the words they or the office typed
    db.execute(update(DataRequest).where(DataRequest.client_id == client_id).values(details=None, response=None))

    # what names them outside the client row: brokerage lines, leads, inbound mail, any linked row
    removed.update(_scrub_investor_traces(db, firm_id, client_id, folios, addresses))
    removed.update(_scrub_linked_rows(db, client_id, label))

    family_id = client.family_id
    if hold:
        for table, col in _owned_by_client_tables():
            n = db.execute(delete(table).where(col == client_id)).rowcount or 0
            if n:
                removed[table.name] = n
        # links from other records to this person
        db.execute(update(Client).where(Client.guardian_client_id == client_id).values(guardian_client_id=None))
        from ..model_parts.investor_master import FolioJointHolder

        db.execute(update(FolioJointHolder).where(FolioJointHolder.holder_client_id == client_id).values(holder_client_id=None))
        db.execute(update(Sip).where(Sip.client_id == client_id).values(bank_last4=None))
        for name in ANON_FIELDS:
            setattr(client, name, None)
        client.name = label
        client.is_family_head = False
        # every profile field locked, so a registrar row that finds this record by its folio sets nothing
        client.locked_fields = all_profile_locks()
        db.flush()
        mode = "anonymised"
    else:
        db.execute(delete(Client).where(Client.id == client_id))
        db.expunge(client)
        mode = "deleted"
    removed["families"] = _delete_family_if_empty(db, family_id, firm_id)

    result = {"mode": mode, "hold": hold, "client_id": client_id, "removed": removed, "at": now().isoformat()}
    audit.record(db, request, "client.erased", "client", client_id, after=result, user=actor, firm_id=firm_id,
                 note="Ledger kept under a retention hold, anonymised" if hold else "Deleted with everything about them")
    db.flush()
    return result


# ---------------------------------------------------------------- firm closure

def firm_recipients(db: Session, firm: Firm) -> list[str]:
    """The firm's partners and its contact address, once each."""
    seen: dict[str, str] = {}
    for email in db.scalars(select(User.email).where(User.firm_id == firm.id, User.role == "partner", User.is_active.is_(True))):
        if email:
            seen.setdefault(email.lower(), email)
    if firm.contact_email:
        seen.setdefault(firm.contact_email.lower(), firm.contact_email)
    return list(seen.values())


def _mail(db: Session, firm: Firm | None, to: list[str], subject: str, body: str) -> int:
    from .email_templates import render_text_email
    from .mailer import MailInputError, send_email

    html, text_ = render_text_email(firm, subject, body)
    sent = 0
    for address in to:
        try:
            send_email(db, firm.id if firm is not None else None, address, subject, html, text_, "transactional")
            sent += 1
        except MailInputError:
            log.warning("could not queue %r to %s", subject, address)
    return sent


def closure_state(firm: Firm, at: datetime | None = None) -> dict:
    at = at or now()
    closing = firm.closing_requested_at is not None
    return {
        "closing": closing,
        "requested_at": firm.closing_requested_at,
        "delete_after": firm.delete_after,
        "days_left": max(0, (firm.delete_after - at).days) if closing and firm.delete_after else None,
        "grace_days": lifecycle_settings().closure_grace_days,
    }


def request_closure(db: Session, firm: Firm, user: User, request: Any = None, rp: Any = None) -> dict:
    """Start the grace period (the caller commits). Asking twice keeps the first date."""
    if firm.closing_requested_at is None:
        firm.closing_requested_at = now()
        firm.delete_after = firm.closing_requested_at + timedelta(days=lifecycle_settings().closure_grace_days)
        db.flush()
        billing = stop_billing(db, firm, rp=rp)
        audit.record(db, request, "firm.closure.requested", "firm", firm.id,
                     after={"delete_after": firm.delete_after.isoformat(), "billing": billing}, user=user, firm_id=firm.id)
        plan_note = {
            "scheduled": "Your subscription was cancelled: it ends with the period already paid for and is not charged again.",
            "now": "Your subscription was stopped before its next charge.",
        }.get(billing, "")
        _mail(db, firm, firm_recipients(db, firm), f"{firm.name} is closing",
              f"{user.name} asked to close {firm.name} on {ist(firm.closing_requested_at)}.\n\n"
              f"Until {ist(firm.delete_after)} the account is read-only: you can still sign in, look at everything "
              f"and export your data from Settings, Data. Changed your mind? Cancel the closure there before then"
              f"{' and choose a plan again in Settings, Billing' if plan_note else ''}.\n\n"
              + (plan_note + "\n\n" if plan_note else "")
              + "After that date every client, file and sign-in of the firm is deleted for good and cannot be brought back. "
              f"Our GST invoices to {firm.name} are kept for {lifecycle_settings().billing_retention_years} years, as tax law requires.")
    return closure_state(firm)


def stop_billing(db: Session, firm: Firm, rp: Any = None) -> str:
    """Cancel the firm's Razorpay subscription at the end of the paid period, so autopay stops.
    Returns "scheduled", "now", "none" (nothing paid to cancel) or "failed" (Razorpay refused;
    the hard delete cancels it at once later, so the closure goes ahead)."""
    from ..integrations.razorpay import RazorpayError
    from .billing.subscriptions import BillingError, cancel

    try:
        with db.begin_nested():
            return cancel(db, firm, rp=rp)["done"]
    except BillingError as exc:
        if exc.status == 409:  # no paid subscription, or it is already cancelled or ended
            return "none"
        log.warning("closing firm %s: billing not cancelled: %s", firm.id, exc)
        return "failed"
    except RazorpayError as exc:
        log.warning("closing firm %s: Razorpay did not cancel the subscription: %s", firm.id, exc)
        return "failed"


def cancel_closure(db: Session, firm: Firm, user: User, request: Any = None) -> dict:
    if firm.closing_requested_at is not None:
        before = {"requested_at": firm.closing_requested_at.isoformat(), "delete_after": firm.delete_after.isoformat() if firm.delete_after else None}
        firm.closing_requested_at = None
        firm.delete_after = None
        db.flush()
        audit.record(db, request, "firm.closure.cancelled", "firm", firm.id, before=before, user=user, firm_id=firm.id)
        _mail(db, firm, firm_recipients(db, firm), f"{firm.name} is no longer closing",
              f"{user.name} cancelled the closure of {firm.name}. Nothing will be deleted and the account works as before.\n\n"
              "If your subscription was cancelled when the closure was asked for, it still ends with the period paid for: "
              "choose a plan again in Settings, Billing to keep paying by autopay.")
    return closure_state(firm)


def due_closures(db: Session, at: datetime | None = None) -> list[int]:
    at = at or now()
    return list(db.scalars(select(Firm.id).where(Firm.closing_requested_at.is_not(None), Firm.delete_after <= at).order_by(Firm.id)))


def firm_tables(db: Session) -> list[str]:
    """Every table in the database with a firm_id column, apart from the append-only audit log."""
    rows = db.execute(text(
        "SELECT table_name FROM information_schema.columns WHERE table_schema = current_schema() "
        "AND column_name = 'firm_id' AND table_name <> 'audit_events' ORDER BY table_name"
    ))
    return [r[0] for r in rows]


def firm_row_counts(db: Session, firm_id: int) -> dict[str, int]:
    out = {}
    for name in firm_tables(db):
        n = db.execute(text(f'SELECT count(*) FROM "{name}" WHERE firm_id = :f'), {"f": firm_id}).scalar_one()
        if n:
            out[name] = n
    return out


def delete_prefix(storage: Storage, firm_id: int) -> int:
    """Remove every object under the firm's own prefix (`<firm_id>/`), recorded or not."""
    folder = f"{int(firm_id)}/"
    if isinstance(storage, LocalDisk):
        target = (storage.root / str(int(firm_id))).resolve()
        if storage.root not in target.parents or not target.exists():
            return 0
        n = sum(1 for p in target.rglob("*") if p.is_file())
        shutil.rmtree(target, ignore_errors=True)
        return n
    client, bucket = getattr(storage, "client", None), getattr(storage, "bucket", None)
    if client is None or bucket is None:
        return 0
    prefix = getattr(storage, "prefix", "") + folder
    n = 0
    for page in client.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix):
        keys = [{"Key": o["Key"]} for o in page.get("Contents", [])]
        for i in range(0, len(keys), 1000):
            client.delete_objects(Bucket=bucket, Delete={"Objects": keys[i:i + 1000], "Quiet": True})
            n += len(keys[i:i + 1000])
    return n


class DeleteBlocked(RuntimeError):
    """The hard delete must wait (Razorpay could not stop the subscription); the job tries again."""


def cancel_razorpay_now(db: Session, firm_id: int, rp: Any = None) -> list[str]:
    """Cancel, at once, every Razorpay subscription the firm still has (its own and an open
    checkout), so nothing is charged after the firm is gone. Raises DeleteBlocked when one cannot
    be stopped. Returns the ids cancelled."""
    from ..integrations.razorpay import RazorpayError, get_razorpay
    from ..model_parts.billing import Subscription
    from .billing.subscriptions import ENDED_STATES

    sub = db.scalars(select(Subscription).where(Subscription.firm_id == firm_id)).first()
    if sub is None:
        return []
    ids = [i for i in (sub.razorpay_subscription_id if sub.status not in ENDED_STATES else None,
                       sub.checkout_subscription_id) if i]
    if not ids:
        return []
    rp = rp or get_razorpay()
    done = []
    for rp_id in ids:
        try:
            rp.cancel_subscription(rp_id, at_cycle_end=False)
        except RazorpayError as exc:
            # already cancelled or ended at Razorpay counts as stopped; anything else waits
            try:
                status = (rp.fetch_subscription(rp_id) or {}).get("status")
            except RazorpayError:
                status = None
            if status not in ENDED_STATES:
                raise DeleteBlocked(f"Razorpay subscription {rp_id} of firm {firm_id} could not be cancelled: {exc}") from exc
        done.append(rp_id)
    return done


def _json_row(obj: Any, skip: tuple[str, ...] = ()) -> dict:
    out = {}
    for col in obj.__table__.columns:
        if col.name in skip:
            continue
        v = getattr(obj, col.key)
        if isinstance(v, datetime | date):
            v = v.isoformat()
        elif v is not None and not isinstance(v, str | int | float | bool | dict | list):
            v = str(v)
        out[col.name] = v
    return out


def retain_billing_records(db: Session, firm: Firm, at: datetime | None = None) -> dict[str, int]:
    """Copy the platform's own billing records for this firm (GST invoices, payments, the billing
    details they were made out to, the subscription) out of the firm, so its hard delete keeps them.
    Invoice PDFs are copied under the platform's prefix `0/`. Safe to repeat (a retry adds a copy
    only for what is not yet kept).

    The GST invoices and credit notes themselves (`gst_invoices`) also stay where they are: their
    firm_id turns NULL with the firm and `buyer_firm_id` keeps its number. The copy here (kind
    "invoice", record["document"] = "gst_invoice") holds each one's row and PDF beside the payments."""
    from ..model_parts.billing import FirmBillingProfile, Payment, Subscription
    from ..model_parts.invoices import GstInvoice
    from .billing import gst

    at = at or now()
    until = at + timedelta(days=round(365.25 * lifecycle_settings().billing_retention_years))
    have = {(r.kind, (r.record or {}).get("document"), (r.record or {}).get("id")) for r in db.scalars(
        select(RetainedBillingRecord).where(RetainedBillingRecord.former_firm_id == firm.id))}
    out = {"billing_profile": 0, "subscription": 0, "payment": 0, "invoice": 0}

    def keep(kind: str, record: dict, *, keep_until: datetime | None = None, **file) -> None:
        if (kind, record.get("document"), record.get("id")) in have:
            return
        db.add(RetainedBillingRecord(former_firm_id=firm.id, firm_name=firm.name[:200], kind=kind, record=record,
                                     retain_until=max(until, keep_until or until), **file))
        out[kind] += 1

    profile = db.get(FirmBillingProfile, firm.id)
    if profile is not None:
        keep("billing_profile", _json_row(profile) | {"id": firm.id})
    for sub in db.scalars(select(Subscription).where(Subscription.firm_id == firm.id)):
        keep("subscription", _json_row(sub, skip=("short_url", "checkout_short_url")))
    for pay in db.scalars(select(Payment).where(Payment.firm_id == firm.id).order_by(Payment.id)):
        keep("payment", _json_row(pay, skip=("raw",)))
    target = get_storage()
    for inv in db.scalars(select(GstInvoice).where(GstInvoice.buyer_firm_id == firm.id).order_by(GstInvoice.id)):
        if ("invoice", "gst_invoice", inv.id) in have:
            continue
        key = make_key(0, "retained_invoice", at)
        target.put(key, gst.pdf_bytes(inv), "application/pdf")
        keep("invoice", _json_row(inv, skip=("pdf_key", "pdf_backend")) | {"document": "gst_invoice"},
             keep_until=datetime.combine(inv.retain_until, datetime.min.time(), UTC), backend=target.name,
             storage_key=key, original_name=gst.file_name(inv))
    invoices = db.scalars(select(StoredFile).where(StoredFile.firm_id == firm.id, StoredFile.kind == "invoice",
                                                   StoredFile.purged_at.is_(None)).order_by(StoredFile.id))
    for f in invoices:
        if ("invoice", None, f.id) in have:
            continue
        try:
            data = get_storage(f.backend).get(f.storage_key)
        except NotStored:
            log.warning("firm %s: invoice file %s has no bytes to keep", firm.id, f.id)
            continue
        key = make_key(0, "retained_invoice", at)
        target.put(key, data, f.content_type or "application/pdf")
        keep("invoice", _json_row(f, skip=("storage_key", "backend")), backend=target.name, storage_key=key,
             original_name=f.original_name)
    db.flush()
    return out


def hard_delete_firm(db: Session, firm_id: int, *, at: datetime | None = None, force: bool = False, rp: Any = None) -> dict:
    """Delete a closed firm for good once its grace period is over (or at once with `force`, for
    the platform owner's tools and tests). The caller commits."""
    from ..model_parts.billing import WebhookEvent

    at = at or now()
    firm = db.get(Firm, firm_id)
    if firm is None:
        return {"firm_id": firm_id, "skipped": "gone"}
    if not force and (firm.closing_requested_at is None or firm.delete_after is None or firm.delete_after > at):
        return {"firm_id": firm_id, "skipped": "not due"}
    name, recipients = firm.name, firm_recipients(db, firm)
    counts = firm_row_counts(db, firm_id)

    # billing first: no charge may follow the firm, and a failure here leaves everything as it was
    cancelled = cancel_razorpay_now(db, firm_id, rp=rp)
    # the platform's own tax records about the firm leave it before it is deleted
    retained = retain_billing_records(db, firm, at)
    # Razorpay's webhook bodies name the firm's contact (email, phone); the records above are enough
    webhooks = db.execute(delete(WebhookEvent).where(WebhookEvent.firm_id == firm_id)).rowcount or 0

    # storage next: it can be repeated, and a database delete that fails leaves the job to retry
    files = db.execute(select(StoredFile.backend, StoredFile.storage_key).where(StoredFile.firm_id == firm_id)).all()
    backends = {b for b, _ in files} | {get_storage().name}
    for backend, key in files:
        get_storage(backend).delete(key)
    swept_objects = sum(delete_prefix(get_storage(b), firm_id) for b in backends)

    db.expunge(firm)
    db.execute(delete(Firm).where(Firm.id == firm_id))
    leftovers = {}
    for name_ in firm_tables(db):
        n = db.execute(text(f'DELETE FROM "{name_}" WHERE firm_id = :f'), {"f": firm_id}).rowcount or 0
        if n:
            leftovers[name_] = n
    result = {"firm_id": firm_id, "rows": counts, "swept": leftovers, "files": len(files),
              "storage_objects_swept": swept_objects, "razorpay_cancelled": len(cancelled),
              "billing_kept": retained, "webhook_events": webhooks, "at": at.isoformat()}
    db.add(audit.build(action="firm.deleted", firm_id=firm_id, entity="firm", entity_id=firm_id,
                       note=f"{name}: deleted after its closure grace period"[:300], after=result))
    _mail(db, None, recipients, f"{name} has been deleted",
          f"As asked, {name} and all of its data (clients, transactions, files and sign-ins) have now been deleted "
          f"from MFD Office. Backups that still hold it expire within {lifecycle_settings().backup_retention_days} days. "
          f"Our GST invoices to {name} and the payments they record are kept for "
          f"{lifecycle_settings().billing_retention_years} years, as tax law requires.")
    db.flush()
    return result


# ---------------------------------------------------------------- read-only while closing

UNSAFE = {"POST", "PUT", "PATCH", "DELETE"}
CLOSING_EXEMPT = ("/api/auth/", "/api/account", "/api/data/", "/api/consent", "/api/mail/events/", "/api/mail/unsubscribe/",
                  "/api/impersonation/", "/api/support-access")


def closing_exempt(path: str) -> bool:
    if not path.startswith("/api/"):
        return True
    return "export" in path.lower() or any(path.startswith(p) for p in CLOSING_EXEMPT)


def closing_lock_for_user(user_id: int) -> dict | None:
    """{"delete_after": ...} when the user's firm is closing, else None."""
    with SessionLocal() as db:
        row = db.execute(
            select(Firm.closing_requested_at, Firm.delete_after).join(User, User.firm_id == Firm.id).where(User.id == user_id)
        ).first()
    if row is None or row.closing_requested_at is None:
        return None
    return {"delete_after": row.delete_after}


class FirmClosingMiddleware:
    """Answers 423 to every change a closing firm's people try, apart from signing in, their own
    account, the data pages (export, cancel the closure) and consent."""

    def __init__(self, app, *, cookie_name: str):
        self.app = app
        self.cookie_name = cookie_name

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] not in UNSAFE or closing_exempt(scope.get("path", "")):
            await self.app(scope, receive, send)
            return
        token = None
        for key, value in scope.get("headers", []):
            if key == b"cookie":
                token = cookie_parser(value.decode("latin-1")).get(self.cookie_name)
                break
        lock = None
        if token:
            from ..security import read_token

            user_id = read_token(token)
            if user_id is not None:
                try:
                    lock = await run_in_threadpool(closing_lock_for_user, user_id)
                except Exception:  # never lock a firm out because the check itself failed
                    log.exception("firm closing check failed")
        if lock is None:
            await self.app(scope, receive, send)
            return
        when = ist(lock["delete_after"]) if lock.get("delete_after") else "the end of the grace period"
        body = json.dumps({
            "detail": f"This firm is closing and is read-only until its data is deleted on {when}. "
                      "Cancel the closure in Settings, Data to make changes again.",
            "code": "firm_closing",
        }).encode()
        await send({"type": "http.response.start", "status": 423,
                    "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode()),
                                (b"x-firm-state", b"closing")]})
        await send({"type": "http.response.body", "body": body})


def install(app) -> None:
    """For app/middleware/: `from ..services.data_erasure import install`."""
    from ..security import COOKIE

    app.add_middleware(FirmClosingMiddleware, cookie_name=COOKIE)


# ---------------------------------------------------------------- retention

RAW_KINDS = ("rta_raw", "cas_pdf", "inbound_mime")


def retention_purge(db: Session, at: datetime | None = None, check=lambda: None, batch: int = 500) -> dict:
    """One pass of the daily retention job. Commits after each batch so a long run keeps its progress."""
    from ..jobs import queue

    s = lifecycle_settings()
    at = at or now()
    out = {"raw_files": 0, "expired_files": 0, "exports": 0, "billing_records": 0, "sessions": 0, "jobs": 0}

    cutoff = at - timedelta(days=s.raw_file_days)
    while True:
        check()
        rows = list(db.scalars(select(StoredFile).where(
            StoredFile.kind.in_(RAW_KINDS), StoredFile.purged_at.is_(None), StoredFile.created_at < cutoff,
        ).order_by(StoredFile.id).limit(batch)))
        for row in rows:
            filestore.purge(db, row, at)
        db.commit()
        out["raw_files"] += len(rows)
        if len(rows) < batch:
            break

    while True:
        check()
        rows = filestore.due_for_purge(db, at, limit=batch)
        for row in rows:
            filestore.purge(db, row, at)
        db.commit()
        out["expired_files"] += len(rows)
        if len(rows) < batch:
            break

    for export in db.scalars(select(DataExport).where(DataExport.status == "ready", DataExport.expires_at <= at)):
        if export.stored_file_id:
            f = db.get(StoredFile, export.stored_file_id)
            if f is not None and f.purged_at is None:
                filestore.purge(db, f, at)
        export.status = "expired"
        out["exports"] += 1
    db.commit()

    for kept in db.scalars(select(RetainedBillingRecord).where(RetainedBillingRecord.retain_until <= at)):
        if kept.storage_key:
            get_storage(kept.backend).delete(kept.storage_key)
        db.delete(kept)
        out["billing_records"] += 1
    db.commit()

    check()
    out["sessions"] = session_service.purge(db, s.session_days)
    db.commit()
    out["jobs"] = queue.purge(db, s.job_days)
    db.commit()
    return out


def as_utc(when: datetime | None) -> datetime | None:
    return when.replace(tzinfo=UTC) if when is not None and when.tzinfo is None else when
