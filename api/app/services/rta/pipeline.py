"""One registrar file, start to finish: stored file → tables → feed → importer → upload record.

    upload, job = queue_stored_file(db, firm_id, stored_file_id, "upload", user_id=user.id)
    db.commit()                      # the `rta.ingest_file` job then runs `run_upload`

    upload = ingest_stored_file(db, firm_id, stored_file_id, "mailback")   # now, in this process

What happens to a file
- Its bytes come from `stored_files` (kind rta_raw) of the same firm; anything else is refused.
  A firm with no ARN code imports nothing (the upload fails, asking for one): every row is checked
  against the firm's ARNs and rows of other brokers are set aside, never imported.
- `readers.open_upload` opens it with the firm's own saved passwords (never another firm's) and
  returns every table in it; `detect.detect_feed` names each table's feed.
- Each table goes to its importer, all inside one database transaction under the firm's import lock:
  transactions → `transactions.apply_transactions` (which quarantines rows of other ARNs),
  unit balances (AUM) → the same, as closing balances: opening lots and reconciliation,
  investor master → `investor_master.import_master`, SIP registers → `sip_register.import_sips`
  (rows of other ARNs are taken out first and quarantined; a table with no broker column keeps
  only rows on folios the firm already holds), brokerage → a `brokerage.ingest` job
  when that importer exists, CAS PDFs and unknown layouts → reported, with the missing columns.
- Schemes are matched by one `SchemeMatcher` per file; what it cannot match lands in the firm's
  scheme-mapping queue. Schemes the file brings in that have no NAV history yet get a
  `rta.nav_history` job.
- The outcome is written to `rta_uploads` (totals, status, log) and `rta_upload_files` (per table).
  A file that cannot be read at all leaves a `failed` upload and nothing else. Rows of other uploads
  the import changes (reversed originals, shrunk or replaced opening balances) are recorded before and
  after in `result["restore"]`, so `delete_upload` can put them back.
"""

from __future__ import annotations

import dataclasses
import logging
from collections import Counter
from collections.abc import Callable
from contextvars import ContextVar
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import delete, event, func, select, update
from sqlalchemy.orm import Session

from ...integrations.filestore import read_bytes, soft_delete
from ...integrations.storage import NotStored
from ...jobs import enqueue, registry
from ...jobs.registry import Fatal, Stopped
from ...model_parts.broker_changes import BrokerChange
from ...model_parts.files import StoredFile
from ...model_parts.jobs import Job
from ...model_parts.rta_intake import RtaPassword, RtaUploadFile
from ...model_parts.scheme_codes import NavBackfill
from ...models import Arn, Client, Folio, RtaUpload, Scheme, Transaction
from ..billing.limits import PlanLimitReached
from ..compliance import record_registrar_balances  # compliance imports this module only inside a function
from ..scheme_match import SchemeMatcher
from . import investor_master, sip_register
from .codes import classify_cams, classify_kfin
from .detect import detect_feed
from .feed_common import KIND_LAYOUTS, SchemeKey, layout_of, lock_firm
from .feed_common import Columns as FeedColumns
from .feed_common import header_keys as feed_header_keys
from .feed_common import rows_of as feed_rows
from .folio import folio_key
from .readers import RawTable, RtaFileError, WrongPassword, open_upload
from .transactions import PROFILES, SchemeRef, TxnFileError, apply_transactions, arn_key
from .transactions import norm_header as txn_header

log = logging.getLogger(__name__)

INGEST_KIND = "rta.ingest_file"
NAV_KIND = "rta.nav_history"
BROKERAGE_KIND = "brokerage.ingest"
UPLOAD_SOURCE = {"upload": "manual", "manual": "manual", "mailback": "mailback", "inbound": "inbound", "system": "manual"}
FILE_SOURCE = {"manual": "upload", "upload": "upload", "mailback": "mailback", "inbound": "inbound", "system": "system"}
DONE = ("processed", "partial")
RUNNING = ("queued", "processing")
JOB_FINAL = ("succeeded", "dead", "cancelled")
NO_ARN = "Add your ARN code under Settings → ARNs before importing registrar files, so rows of other brokers can be set aside."
TABLE_LOG_CAP = 200
UPLOAD_LOG_CAP = 500
QUARANTINE_CAP = 500
RECON_CAP = 1000
UNMATCHED_CAP = 200

# The column a unit-balance (AUM) report keeps its units in, and its as-on date, renamed to what the
# transaction importer reads as a closing balance (CLOS_BAL) and a report date (ASONDATE).
AUM_BALANCE = ("Balance Units", "Unit Balance", "Closing Units", "BALUNITS", "Units")
AUM_AS_ON = ("As On Date", "ASONDATE", "Report Date", "NAV Date", "NAVDATE", "Valuation Date")


class IntakeError(Exception):
    """The request is refused (not this firm's file or upload, a file that is no longer kept)."""


class _FileFailed(Exception):
    def __init__(self, message: str, extra: dict | None = None):
        super().__init__(message)
        self.extra = extra or {}


class _AlreadyDone(Exception):
    """Another run of the same upload finished while this one waited for the firm's import lock."""


# ---------------------------------------------------------------- rows of other uploads an import changes
#
# An import changes rows it did not write: a reversal marks its original "reversed", and earlier history
# shrinks or retires ("replaced") an opening-balance lot another upload added. Deleting the import must
# put those rows back exactly as they were, so while a file is imported every first change to such a row
# is recorded (before and after) and kept in rta_upload_files.result["restore"].

_SNAPSHOT = ("type", "rta_status", "units", "amount", "reversed_by_id")
_recording: ContextVar[_Changes | None] = ContextVar("rta_import_changes", default=None)


class _Changes:
    def __init__(self, upload_id: int):
        self.upload_id = upload_id
        self.before: dict[int, dict] = {}
        self.rows: dict[int, Transaction] = {}

    def saved(self) -> dict[str, dict]:
        """{txn id: {"before": {...}, "after": {...}}} for rows whose values really changed."""
        out = {}
        for txn_id, before in self.before.items():
            after = _values(self.rows[txn_id])
            if after != before:
                out[str(txn_id)] = {"before": before, "after": after}
        return out


def _json(value: Any) -> Any:
    return str(value) if isinstance(value, Decimal) else value


def _values(txn: Transaction) -> dict:
    return {f: _json(getattr(txn, f)) for f in _SNAPSHOT}


def _before_change(target: Transaction, value: Any, oldvalue: Any, initiator: Any) -> None:
    rec = _recording.get()
    if rec is None:
        return
    state = target.__dict__
    txn_id = state.get("id")
    if txn_id is None or txn_id in rec.before or state.get("upload_id") == rec.upload_id:
        return  # a row this import is writing, or one already recorded
    rec.before[txn_id] = _values(target)  # the set event fires before the new value is stored
    rec.rows[txn_id] = target


for _attr in (Transaction.type, Transaction.rta_status, Transaction.units, Transaction.amount, Transaction.reversed_by_id):
    event.listen(_attr, "set", _before_change)


def _now() -> datetime:
    return datetime.now(UTC)


# ---------------------------------------------------------------- starting an upload

def stored_file_of(db: Session, firm_id: int, stored_file_id: int | None) -> StoredFile:
    """A live registrar file of this firm, or IntakeError. Never another firm's."""
    row = db.get(StoredFile, stored_file_id) if stored_file_id else None
    if row is None or row.firm_id != firm_id or row.kind != "rta_raw" or row.deleted_at or row.purged_at:
        raise IntakeError("File not found")
    return row


def new_upload(db: Session, firm_id: int, stored: StoredFile, source: str, user_id: int | None = None,
               reprocess_of: int | None = None) -> RtaUpload:
    """An RtaUpload (status queued) and its link to the stored file. Flushes; the caller commits."""
    upload = RtaUpload(firm_id=firm_id, rta="?", file_type="pending", filename=stored.original_name[:200],
                       source=UPLOAD_SOURCE.get(source, "manual"), uploaded_by=user_id, status="queued", log=[])
    db.add(upload)
    db.flush()
    db.add(RtaUploadFile(upload_id=upload.id, firm_id=firm_id, stored_file_id=stored.id,
                         result={"reprocess_of": reprocess_of} if reprocess_of else None))
    db.flush()
    return upload


def queue_stored_file(db: Session, firm_id: int, stored_file_id: int, source: str = "upload", *,
                      user_id: int | None = None, reprocess_of: int | None = None) -> tuple[RtaUpload, Job]:
    """Record an upload for a stored registrar file and queue the `rta.ingest_file` job that reads it.
    Joins the caller's transaction: commit to start it."""
    stored = stored_file_of(db, firm_id, stored_file_id)
    upload = new_upload(db, firm_id, stored, source, user_id, reprocess_of)
    job = enqueue(db, INGEST_KIND, {"upload_id": upload.id}, firm_id=firm_id, dedupe_key=f"rta-ingest:{upload.id}",
                  created_by=user_id)
    db.get(RtaUploadFile, upload.id).job_id = job.id
    db.flush()
    return upload, job


def ingest_stored_file(db: Session, firm_id: int, stored_file_id: int, source: str = "mailback", *,
                       user_id: int | None = None, today: date | None = None,
                       check: Callable[[], None] | None = None) -> RtaUpload:
    """Import one stored registrar file now, in the caller's process (the inbound-mail and mailback
    importers already run inside a job). Commits. Returns the finished upload; a file that cannot
    be read comes back `failed` with the reason in its log."""
    stored = stored_file_of(db, firm_id, stored_file_id)
    upload = new_upload(db, firm_id, stored, source, user_id)
    db.commit()
    run_upload(db, firm_id, upload.id, today=today, check=check)
    return db.get(RtaUpload, upload.id)


def reprocess(db: Session, firm_id: int, upload_id: int, user_id: int | None = None) -> tuple[RtaUpload, Job]:
    """Read an upload's stored file again as a new upload (after adding a password or mapping a
    scheme). Rows already imported come back as duplicates."""
    old = upload_of(db, firm_id, upload_id)
    link = db.get(RtaUploadFile, old.id)
    if link is None or link.stored_file_id is None:
        raise IntakeError("The file of this upload is not kept, so it cannot be read again. Upload it again.")
    stored = stored_file_of(db, firm_id, link.stored_file_id)
    source = FILE_SOURCE.get(old.source, "upload")
    return queue_stored_file(db, firm_id, stored.id, source, user_id=user_id, reprocess_of=old.id)


def upload_of(db: Session, firm_id: int, upload_id: int) -> RtaUpload:
    upload = db.get(RtaUpload, upload_id)
    if upload is None or upload.firm_id != firm_id:
        raise IntakeError("Upload not found")
    return upload


# ---------------------------------------------------------------- passwords

def firm_passwords(db: Session, firm_id: int) -> dict[str, str]:
    """This firm's saved zip passwords by id, newest first. Only ever this firm's."""
    rows = db.scalars(select(RtaPassword).where(RtaPassword.firm_id == firm_id).order_by(RtaPassword.id.desc()))
    return {str(p.id): p.secret for p in rows}


def try_password(secret: str, data: bytes, filename: str) -> dict:
    """Whether `secret` opens `data`: {"opens": True | False | None, "message", "tables"}. None means
    the file needs no password. The password is never part of the answer."""
    try:
        tables = open_upload(data, filename, {"p": secret})
    except WrongPassword:
        return {"opens": False, "message": "This password does not open the file.", "tables": 0}
    except RtaFileError as e:
        return {"opens": None, "message": str(e), "tables": 0}
    if any(t.password_used is not None for t in tables):
        return {"opens": True, "message": f"The password opens the file ({len(tables)} table{'s' if len(tables) != 1 else ''} inside).",
                "tables": len(tables)}
    return {"opens": None, "message": "This file is not password protected, so it says nothing about the password.",
            "tables": len(tables)}


# ---------------------------------------------------------------- running an upload

def run_upload(db: Session, firm_id: int, upload_id: int, *, today: date | None = None,
               check: Callable[[], None] | None = None) -> dict:
    """Read and import one queued upload. Commits. Safe to repeat: an upload already processed is
    left as it is, and one that failed wrote nothing, so it is simply read again."""
    upload = upload_of(db, firm_id, upload_id)
    link = db.get(RtaUploadFile, upload_id)
    if link is None or link.firm_id != firm_id:
        raise IntakeError("Upload not found")
    if upload.status in DONE:
        return outcome(upload, link)
    upload.status = "processing"
    link.started_at, link.finished_at = _now(), None
    db.commit()
    try:
        stored = stored_file_of(db, firm_id, link.stored_file_id)
    except IntakeError:
        return _fail(db, upload_id, "The file of this upload is no longer kept. Upload it again.")
    try:
        _process(db, firm_id, upload, link, stored, today, check)
        db.commit()
    except _AlreadyDone:
        db.rollback()  # nothing of this run is kept; the finished upload stays as the other run left it
    except _FileFailed as e:
        db.rollback()
        return _fail(db, upload_id, str(e), e.extra)
    except Stopped:
        db.rollback()
        _fail(db, upload_id, "Stopped before the end, so nothing from this file was saved. Reprocess it to try again.")
        raise
    except PlanLimitReached as e:
        # the firm's plan is full: retrying cannot help until the plan changes. Feeds refuse only the rows
        # over the limit (feed_common.run_rows, and the transaction feed's per-investor savepoint), so this
        # is the safety net for a limit reached anywhere else in the run
        db.rollback()
        _fail(db, upload_id, str(e.detail))
        raise Fatal(str(e.detail)) from None
    except Exception as e:
        db.rollback()
        log.exception("RTA upload %s failed", upload_id)
        _fail(db, upload_id, f"Could not import the file ({type(e).__name__}). Nothing was saved.")
        raise
    upload, link = db.get(RtaUpload, upload_id), db.get(RtaUploadFile, upload_id)
    return outcome(upload, link)


def outcome(upload: RtaUpload, link: RtaUploadFile | None) -> dict:
    return {"upload_id": upload.id, "status": upload.status, "rta": upload.rta, "feed_kind": link.feed_kind if link else None,
            "total_rows": upload.total_rows, "imported": upload.imported, "duplicates": upload.duplicates,
            "errors": upload.errors, "quarantined": link.quarantined_count if link else 0}


def _fail(db: Session, upload_id: int, message: str, extra: dict | None = None) -> dict:
    upload, link = db.get(RtaUpload, upload_id), db.get(RtaUploadFile, upload_id)
    upload.status, upload.errors = "failed", 1
    upload.total_rows = upload.imported = upload.duplicates = upload.new_clients = upload.new_folios = 0
    upload.log = [{"row": 0, "level": "error", "message": message}]
    if link is not None:
        link.result = {**(link.result or {}), "error": message, **(extra or {})}
        link.finished_at = _now()
    db.commit()
    return outcome(upload, link)


def _process(db: Session, firm_id: int, upload: RtaUpload, link: RtaUploadFile, stored: StoredFile,
             today: date | None, check: Callable[[], None] | None) -> None:
    if not any(arn_key(c) for c in db.scalars(select(Arn.code).where(Arn.firm_id == firm_id))):
        raise _FileFailed(NO_ARN, {"needs_arn": True})
    try:
        data = read_bytes(stored)
    except NotStored:
        raise _FileFailed("The file's contents are missing from storage. Upload it again.") from None
    passwords = firm_passwords(db, firm_id)
    try:
        tables = open_upload(data, stored.original_name, passwords)
    except WrongPassword:
        saved = len(passwords)
        raise _FileFailed(
            "The file is password protected and " + (f"none of the {saved} saved passwords opens it" if saved > 1 else
                                                    "the saved password does not open it" if saved else "no password is saved")
            + ". Add the password under RTA passwords, then reprocess this upload.", {"needs_password": True}) from None
    except RtaFileError as e:
        raise _FileFailed(str(e)) from None
    if not tables:
        raise _FileFailed("Nothing in the file could be read as a table.")

    used = {t.password_used for t in tables if t.password_used is not None}
    labels = []
    for pid in used:
        pw = db.get(RtaPassword, int(pid))
        if pw is not None and pw.firm_id == firm_id:
            pw.last_used_at = _now()
            labels.append(pw.label)

    lock_firm(db, firm_id)  # one import at a time per firm, the same lock the master and SIP importers take
    # A retry of this job may have waited here while the first run finished: read the status again
    db.refresh(upload)
    db.refresh(link)
    if upload.status in DONE:
        raise _AlreadyDone
    run = _Run(db, firm_id, upload, stored, today)
    if labels:
        run.note(0, "info", f"opened with the saved password '{', '.join(sorted(labels))}'")
    for skip in tables.skipped:
        run.note(0, "warning", f"{skip.source_name} inside the file was left out: {skip.reason}")
    changes = _Changes(upload.id)
    token = _recording.set(changes)
    try:
        for i, table in enumerate(tables):
            if check:
                check()
            run.table(i, table)
        run.matcher.flush_learned()
    finally:
        _recording.reset(token)
    run.finish(link, tables, labels, changes.saved())


# ---------------------------------------------------------------- one file's tables

class _Run:
    def __init__(self, db: Session, firm_id: int, upload: RtaUpload, stored: StoredFile, today: date | None):
        self.db, self.firm_id, self.upload, self.stored, self.today = db, firm_id, upload, stored, today
        self.matcher = SchemeMatcher(db, firm_id)
        self.scheme_rows: dict[int, Scheme | None] = {}
        self.unmatched: dict[tuple, dict] = {}
        codes = db.scalars(select(Arn.code).where(Arn.firm_id == firm_id))
        self.firm_keys = {arn_key(c) for c in codes if c and arn_key(c)}
        self.tables: list[dict] = []
        self.quarantined: list[dict] = []
        self.quarantined_count = 0
        self.reconciliation: list[dict] = []
        self.log: list[dict] = []
        self.totals = Counter()
        self.brokerage_job: int | None = None
        self.date_bases: list[str] = []
        self._held: set[str] | None = None

    # -- helpers

    def note(self, row: int, level: str, message: str, table: int | None = None) -> None:
        if len(self.log) < UPLOAD_LOG_CAP:
            entry = {"row": row, "level": level, "message": message}
            if table is not None:
                entry["table"] = table
            self.log.append(entry)

    def scheme(self, scheme_id: int) -> Scheme | None:
        if scheme_id not in self.scheme_rows:
            self.scheme_rows[scheme_id] = self.db.get(Scheme, scheme_id)
        return self.scheme_rows[scheme_id]

    def _missed(self, rta: str, code: str, isin: str, amfi: str, name: str, result) -> None:
        key = (rta, code, isin, amfi, name)
        if key in self.unmatched:
            self.unmatched[key]["rows"] += 1
        elif len(self.unmatched) < UNMATCHED_CAP:
            self.unmatched[key] = {"rta": rta, "code": code or None, "isin": isin or None, "amfi_code": amfi or None,
                                   "name": name or None, "reason": result.reason, "message": result.message, "rows": 1}

    def resolve_ref(self, ref: SchemeRef) -> Scheme | None:
        """Transactions: a row's scheme through the matcher."""
        code = ref.product_code or ref.scheme_code
        found = self.matcher.resolve(ref.rta, ref.amc_code, code, ref.isin, ref.amfi_code, ref.name,
                                     plan=ref.scheme_plan or None)
        if found.matched:
            return self.scheme(found.scheme_id)
        self._missed(ref.rta, code, ref.isin, ref.amfi_code, ref.name, found)
        return None

    def resolve_key(self, key: SchemeKey) -> int | None:
        """Investor master and SIP feeds."""
        found = self.matcher.resolve(key.rta, "", key.product_code, key.isin, key.amfi_code, key.name)
        if found.matched:
            return found.scheme_id
        self._missed(key.rta, key.product_code, key.isin, key.amfi_code, key.name, found)
        return None

    def quarantine(self, entries: list[dict], index: int, table: RawTable, feed: str) -> None:
        self.quarantined_count += len(entries)
        for q in entries:
            if len(self.quarantined) < QUARANTINE_CAP:
                self.quarantined.append({**q, "table": index, "source": table.source_name, "feed": feed})

    def held_folios(self) -> set[str]:
        """Folio numbers (comparison keys) the firm already holds through its own ARNs."""
        if self._held is None:
            nos = self.db.scalars(select(Folio.folio_no).join(Client, Client.id == Folio.client_id)
                                  .where(Client.firm_id == self.firm_id, Folio.held_via == "agent"))
            self._held = {folio_key(n) for n in nos if folio_key(n)}
        return self._held

    def arn_filter(self, table: RawTable, index: int, aliases: list[str], feed: str) -> tuple[Any, int, bool]:
        """Master and SIP tables: rows under a broker code that is not one of the firm's ARNs are taken
        out and quarantined. A table with no broker code column cannot be checked that way, so only rows
        on folios the firm already holds are kept; the rest are quarantined too. Returns the kept table,
        how many rows were set aside and whether the table had a broker column."""
        rows = feed_rows(table)
        cols = FeedColumns({"broker": aliases, "folio": investor_master.ALIASES["folio"]}, feed_header_keys(table, rows))
        has_broker = "broker" in cols
        if not has_broker:
            self.note(0, "warning", "this table has no broker code column, so only rows on folios the firm already "
                                    "holds were read; the others were set aside", index)
        keep_rows, keep_numbers, out = [], [], []
        raw = list(table.rows)
        for row in rows:
            folio = cols.text(row, "folio") if "folio" in cols else ""
            if has_broker:
                broker = cols.text(row, "broker")
                ok = arn_key(broker) in self.firm_keys
                reason = "no broker code" if not broker else f"broker code {broker} is not one of the firm's ARNs"
            else:
                broker = ""
                ok = bool(folio_key(folio)) and folio_key(folio) in self.held_folios()
                reason = "the file has no broker code and this folio is not one the firm holds"
            if ok:
                keep_rows.append(raw[row.number - 1] if 0 < row.number <= len(raw) else row.cells)
                keep_numbers.append(row.number)
            else:
                out.append({"row": row.number, "folio": folio or None, "broker": broker or None, "type": None,
                            "date": None, "reason": reason})
        self.quarantine(out, index, table, feed)
        kept = _Kept(table.source_name, table.header, keep_rows, table.sheet, keep_numbers)
        return kept, len(out), has_broker

    # -- routing

    def table(self, index: int, table: RawTable) -> None:
        found = detect_feed(table)
        entry: dict[str, Any] = {
            "index": index, "source": table.source_name, "sheet": table.sheet, "format": table.format,
            "rows": len(table.rows), "kind": found.kind, "rta": found.rta, "category": found.category,
            "verified": found.verified, "confidence": found.confidence, "status": "processed", "message": None,
            "counts": {}, "log": [],
        }
        self.tables.append(entry)
        if not found.known:
            entry.update(status="unknown", missing_columns=found.missing_columns, closest=found.closest,
                         message="This table does not match any registrar report we know. Closest: "
                                 f"{found.closest or 'none'}; missing: {'; '.join(found.missing_columns) or 'nothing'}.")
            self.totals["total_rows"] += len(table.rows)
            self.note(0, "error", f"{table.source_name}: {entry['message']}", index)
            return
        if found.category == "cas":
            entry.update(status="skipped", message="This is a CAS statement, not a registrar feed. Import it from the "
                                                   "investor's page (Import a CAS).")
            self.note(0, "warning", f"{table.source_name}: {entry['message']}", index)
            return
        if found.category == "brokerage":
            self.brokerage(entry)
            return
        if found.category in ("transactions", "aum"):
            self.transactions(entry, index, table, found.rta, aum=found.category == "aum")
        elif found.category == "master":
            self.feed(entry, index, table, found, "master")
        elif found.category == "sip":
            self.feed(entry, index, table, found, "sip")

    def transactions(self, entry: dict, index: int, table: RawTable, rta: str, aum: bool) -> None:
        table = _dbf_full_names(table, rta)
        if aum:
            table = _aum_as_balances(table)
        try:
            result = apply_transactions(self.db, self.firm_id, rta, table, self.resolve_ref, None, upload_id=self.upload.id,
                                        today=self.today)
        except TxnFileError as e:
            entry.update(status="failed", message=str(e))
            self.note(0, "error", f"{entry['source']}: {e}", index)
            return
        keys = ("total", "imported", "duplicates", "skipped", "errors", "reversals", "reversed", "unmatched_reversals",
                "broker_changes", "opening_lots", "replaced_opening_lots", "shrunk_opening_lots", "new_clients",
                "new_folios", "unnumbered", "replaced_cas_rows", "replaced_hand_rows")
        entry["counts"] = {k: getattr(result, k) for k in keys}
        entry["counts"]["quarantined"] = len(result.quarantined)
        entry.update(status=result.status, date_order=result.date_order, date_order_basis=result.date_order_basis,
                     log=result.log[:TABLE_LOG_CAP])
        if aum:
            opened = sum(1 for r in result.reconciliation if r["status"] == "opened")
            entry["message"] = (f"Unit balances for {len(result.reconciliation)} holdings compared with ours"
                                + (f"; {opened} opening balances added" if opened else "") + ".")
        if result.date_order_basis not in ("none",):
            self.date_bases.append(result.date_order_basis)
        self.quarantine(result.quarantined, index, table, "transactions")
        # every holding's registrar balance, uncapped (the list below is cut to RECON_CAP); for every table,
        # an empty one too, so the upload is marked as recorded
        record_registrar_balances(self.db, self.firm_id, self.upload.id, result.reconciliation)
        for r in result.reconciliation:
            if len(self.reconciliation) < RECON_CAP:
                self.reconciliation.append({**r, "table": index})
        t = self.totals
        t["total_rows"] += result.total
        t["imported"] += result.imported + result.reversals + result.opening_lots
        t["duplicates"] += result.duplicates
        t["errors"] += result.errors
        t["new_clients"] += result.new_clients
        t["new_folios"] += result.new_folios
        for e in result.log[:UPLOAD_LOG_CAP]:
            self.note(e.get("row", 0), e.get("level", "info"), e.get("message", ""), index)

    def file_date(self) -> date:
        """The day the file stands for: the run's today, else the day it was uploaded."""
        if self.today:
            return self.today
        at = self.upload.uploaded_at
        return at.date() if at else date.today()

    def feed(self, entry: dict, index: int, table: RawTable, found, what: str) -> None:
        module = investor_master if what == "master" else sip_register
        kept, out, has_broker = self.arn_filter(table, index, module.ALIASES["broker"], what)
        layout = layout_of(table) or KIND_LAYOUTS.get(found.kind)
        if not kept.rows:
            if not out:
                message = "No rows."
            elif has_broker:
                message = "Every row is under another broker code, so nothing was imported."
            else:
                message = ("This table has no broker code, so its rows cannot be checked against your ARNs, and none of "
                           "its folios is one you already hold. Nothing was imported; the rows are listed under Set aside.")
            entry.update(status="skipped" if out and not has_broker else "processed", counts={"total": 0, "quarantined": out}, layout=layout,
                         message=message)
            self.totals["total_rows"] += out
            return
        importer = investor_master.import_master if what == "master" else sip_register.import_sips
        extra = {"as_on": self.file_date()} if what == "master" else {}
        result = importer(self.db, self.firm_id, found.rta, kept, self.resolve_key, layout=layout, **extra)
        errors = result.counts.get("errors_total", len(result.errors))
        entry["counts"] = {"total": result.total, "created": result.created, "updated": result.updated,
                           "unchanged": result.unchanged, "errors": errors, "quarantined": out, **{
                               k: v for k, v in result.counts.items() if k != "errors_total"}}
        entry["layout"] = result.layout
        entry["log"] = ([{**e, "level": "error"} for e in result.errors] + [{**w, "level": "warning"} for w in result.warnings])[:TABLE_LOG_CAP]
        if errors and not (result.created or result.updated or result.unchanged):
            entry["status"] = "failed"
            entry["message"] = result.errors[0]["message"] if result.errors else "No row could be imported."
        elif errors:
            entry["status"] = "partial"
        word = "investor records" if what == "master" else "SIP registrations"
        entry["message"] = entry["message"] or f"{result.created} {word} added, {result.updated} updated, {result.unchanged} unchanged."
        t = self.totals
        t["total_rows"] += result.total + out
        t["imported"] += result.created + result.updated
        t["duplicates"] += result.unchanged
        t["errors"] += errors
        t["new_clients"] += result.counts.get("clients_created", 0)
        for e in entry["log"]:
            self.note(e.get("row", 0), e["level"], e.get("message", ""), index)

    def brokerage(self, entry: dict) -> None:
        if registry.has(BROKERAGE_KIND):
            if self.brokerage_job is None:
                job = enqueue(self.db, BROKERAGE_KIND, {"stored_file_id": self.stored.id, "upload_id": self.upload.id},
                              firm_id=self.firm_id, dedupe_key=f"brokerage-ingest:{self.firm_id}:{self.stored.id}",
                              created_by=self.upload.uploaded_by)
                self.brokerage_job = job.id
            entry.update(status="sent", job_id=self.brokerage_job,
                         message=f"Brokerage rows go to the brokerage import (job #{self.brokerage_job}).")
        else:
            entry.update(status="skipped", message="This is a brokerage file: use Brokerage import to bring it in.")
        self.note(0, "info", f"{entry['source']}: {entry['message']}", entry["index"])

    # -- the upload record

    def finish(self, link: RtaUploadFile, tables: list[RawTable], labels: list[str], restore: dict) -> None:
        upload, t = self.upload, self.totals
        if self.quarantined_count:
            self.note(0, "warning", f"{self.quarantined_count} rows are under a broker code that is not one of the firm's ARNs; "
                                    "they were set aside and not imported")
        statuses = [e["status"] for e in self.tables]
        bad = ("unknown", "failed")
        if all(s in bad for s in statuses):
            status = "failed"
        elif any(s in (*bad, "partial") for s in statuses) or t["errors"]:
            status = "partial"
        else:
            status = "processed"
        known = [e for e in self.tables if e["kind"] not in ("unknown",)]
        rtas = Counter(e["rta"] for e in known if e["rta"])
        kinds = {e["kind"] for e in known}
        categories = {e["category"] for e in known if e["category"]}
        upload.rta = rtas.most_common(1)[0][0] if rtas else "?"
        upload.file_type = (next(iter(categories)) if len(categories) == 1 else "mixed" if categories else "unknown")[:20]
        upload.total_rows, upload.imported, upload.duplicates = t["total_rows"], t["imported"], t["duplicates"]
        upload.errors, upload.new_clients, upload.new_folios = t["errors"] + sum(s in bad for s in statuses), t["new_clients"], t["new_folios"]
        upload.status = status
        upload.log = self.log
        nav_job = self.nav_history()
        basis = next((b for b in ("mixed", "guessed", "checked", "proven") if b in self.date_bases), None)
        link.feed_kind = (next(iter(kinds)) if len(kinds) == 1 else "mixed" if kinds else "unknown")[:30]
        link.quarantined_count = self.quarantined_count
        link.result = {
            **{k: v for k, v in (link.result or {}).items() if k == "reprocess_of"},
            "tables": self.tables,
            "skipped": [{"source": s.source_name, "reason": s.reason} for s in tables.skipped],
            "quarantined": self.quarantined,
            "unmatched": sorted(self.unmatched.values(), key=lambda u: -u["rows"]),
            "reconciliation": self.reconciliation,
            "passwords_used": sorted(labels),
            "date_order_basis": basis,
            "nav_history_job": nav_job,
            "brokerage_job": self.brokerage_job,
            "restore": restore,
        }
        link.finished_at = _now()
        self.db.flush()

    def nav_history(self) -> int | None:
        """Queue a NAV history download for schemes this file brought in that have none yet."""
        ids = set(self.db.scalars(select(Transaction.scheme_id).where(Transaction.upload_id == self.upload.id).distinct()))
        if not ids:
            return None
        have = set(self.db.scalars(select(NavBackfill.scheme_id).where(NavBackfill.scheme_id.in_(ids))))
        new = sorted(ids - have)
        if not new or not registry.has(NAV_KIND):
            return None
        job = enqueue(self.db, NAV_KIND, {"scheme_ids": new}, firm_id=self.firm_id, dedupe_key=f"rta-nav:{self.upload.id}",
                      created_by=self.upload.uploaded_by)
        self.note(0, "info", f"NAV history will be downloaded for {len(new)} scheme{'s' if len(new) != 1 else ''} new to us")
        return job.id


@dataclasses.dataclass
class _Kept:
    """A master or SIP table with the quarantined rows taken out; keeps the original row numbers."""

    source_name: str
    header: list[str]
    rows: list
    sheet: str | None
    line_numbers: list[int]


def _dbf_full_names(table: RawTable, rta: str) -> RawTable:
    """A DBF field name holds at most 10 characters, so WBR2's TRNSERIALNO arrives as TRNSERIALN and
    SCHEME_CODE as SCHEME_COD. Give such a name back its full spelling when exactly one column name the
    transaction importer knows starts with it, and the cut name is not itself one it knows."""
    if table.format != "dbf":
        return table
    aliases = [a for names in PROFILES.get(rta, {}).values() for a in names]
    known = {txn_header(a) for a in aliases}
    long_names = {a for a in aliases if " " not in a and a.upper() == a and len(a) > 10}
    renames: dict[str, str] = {}
    for h in table.header:
        if len(h) != 10 or txn_header(h) in known:
            continue
        full = {a for a in long_names if a.upper().startswith(h.upper())}
        if len(full) == 1:
            renames[h] = full.pop()
    if not renames:
        return table
    return dataclasses.replace(table, header=[renames.get(h, h) for h in table.header],
                               rows=[{renames.get(k, k): v for k, v in row.items()} for row in table.rows])


def _aum_as_balances(table: RawTable) -> RawTable:
    """A unit-balance report, with its units column named as a closing balance and its date as a report date."""
    def norm(h: str) -> str:
        return "".join(ch for ch in str(h).lower() if ch.isalnum())

    present = {norm(h): h for h in table.header}
    renames: dict[str, str] = {}
    for name in AUM_BALANCE:
        if norm(name) in present:
            renames[present[norm(name)]] = "CLOS_BAL"
            break
    for name in AUM_AS_ON:
        if norm(name) in present:
            renames[present[norm(name)]] = "ASONDATE"
            break
    if not renames:
        return table
    header = [renames.get(h, h) for h in table.header]
    rows = [{renames.get(k, k): v for k, v in row.items()} for row in table.rows]
    return dataclasses.replace(table, header=header, rows=rows)


# ---------------------------------------------------------------- deleting an upload

STUCK_AFTER = timedelta(hours=1)  # an upload read in-process (no job) that has said "processing" this long is dead


def is_stuck(upload: RtaUpload, link: RtaUploadFile | None, job: Job | None) -> bool:
    """An upload that says queued or processing but that nothing will ever finish: its job is gone,
    finished, cancelled or dead, or (read in-process, with no job) it was left half way long ago."""
    if upload.status not in RUNNING:
        return False
    if job is not None:
        return job.status in JOB_FINAL
    if link is not None and link.job_id is not None:
        return True  # the job row was purged
    started = link.started_at if link is not None else None
    return started is None and upload.status == "queued" or started is not None and _now() - started > STUCK_AFTER


def _forward_kind(txn: Transaction) -> str | None:
    """What a row was before a reversal marked it 'reversed', from the registrar's own code alone. Only
    for uploads imported before their changes were recorded (see `_Changes`): the code does not always
    say it all (a CAMS 'P' is a SIP instalment only by its TRXN_NATUR), so a recorded type wins."""
    raw = (txn.raw_type or "").strip().upper()
    if not raw:
        return None
    zero = txn.units == 0
    if (txn.rta_ref or "").startswith("K:"):
        # raw_type is TRFLAG:TD_PURRED:TD_TRTYPE with the empty ones left out; TD_PURRED is one letter
        parts = raw.split(":")
        at = next((i for i, p in enumerate(parts) if p in ("P", "R")), None)
        if at is not None:
            flag, purred, trtype = ":".join(parts[:at]), parts[at], ":".join(parts[at + 1:])
        elif len(parts) >= 2:
            flag, purred, trtype = parts[0], "", ":".join(parts[1:])
        else:
            flag, purred, trtype = "", "", parts[0]
        for args in ((flag, purred, trtype), (trtype, purred, flag)):
            code = classify_kfin(args[0], args[1], args[2], "", "", zero)
            if code.action == "txn" and code.kind:
                return code.kind
        return None
    code = classify_cams(raw, "", "", zero)
    return code.kind if code.action == "txn" else None


def _restore(db: Session, firm_id: int, saved: dict) -> tuple[int, int]:
    """Put back rows of other uploads that an import changed, from what it recorded. A row changed again
    by a later import gets back only this import's share of units and amount, or is left alone (counted)."""
    restored = left = 0
    for key, change in saved.items():
        txn = db.get(Transaction, int(key))
        if txn is None or txn.firm_id != firm_id:
            continue
        before, after, now = change["before"], change["after"], _values(txn)
        flags = ("type", "rta_status", "reversed_by_id")
        if now == after:
            txn.type, txn.rta_status, txn.reversed_by_id = before["type"], before["rta_status"], before["reversed_by_id"]
            txn.units, txn.amount = Decimal(before["units"]), Decimal(before["amount"])
            restored += 1
        elif all(now[f] == after[f] for f in flags) and all(after[f] == before[f] for f in flags):
            txn.units = Decimal(now["units"]) + Decimal(before["units"]) - Decimal(after["units"])
            txn.amount = Decimal(now["amount"]) + Decimal(before["amount"]) - Decimal(after["amount"])
            restored += 1
        else:
            left += 1
    return restored, left


def delete_upload(db: Session, firm_id: int, upload_id: int) -> dict:
    """Remove an upload, every transaction and change of broker it wrote, and (when no other upload
    reads it) its stored file. Rows of other uploads it changed (originals its reversals undid, opening
    balances its earlier history shrank or replaced) are put back as they were. Investor details and SIPs
    it updated are not rolled back. Flushes; the caller commits."""
    upload = upload_of(db, firm_id, upload_id)
    link = db.get(RtaUploadFile, upload_id)
    job = db.get(Job, link.job_id) if link is not None and link.job_id else None
    if upload.status in RUNNING and not is_stuck(upload, link, job):
        if job is None or job.status not in ("queued", "failed"):
            raise IntakeError("This upload is being read now. Wait until it finishes, then delete it.")
        # not started yet (or waiting to try again): stop its job, unless a worker takes it this instant
        stopped = db.execute(update(Job).where(Job.id == job.id, Job.status.in_(("queued", "failed")))
                             .values(status="cancelled", finished_at=func.now(), updated_at=func.now(),
                                     locked_by=None, locked_until=None)
                             .execution_options(synchronize_session=False)).rowcount
        if not stopped:
            raise IntakeError("This upload is being read now. Wait until it finishes, then delete it.")
    result = (link.result if link is not None else None) or {}
    saved = result.get("restore")
    if saved is None and any((t.get("counts") or {}).get("replaced_opening_lots") or (t.get("counts") or {}).get("shrunk_opening_lots")
                             for t in result.get("tables") or []):
        raise IntakeError("This upload changed opening balances that other uploads added, and it was imported before such "
                          "changes were recorded, so deleting it would leave those holdings wrong. Reprocess the other "
                          "uploads instead, or ask support to remove it.")
    restored, left = _restore(db, firm_id, saved or {})
    db.flush()
    # originals still undone by a reversal of this upload with nothing recorded (older uploads): from the code
    mine = select(Transaction.id).where(Transaction.firm_id == firm_id, Transaction.upload_id == upload_id)
    undone = db.scalars(select(Transaction).where(
        Transaction.firm_id == firm_id, Transaction.reversed_by_id.in_(mine), Transaction.upload_id.is_distinct_from(upload_id)))
    for txn in undone:
        kind = _forward_kind(txn)
        if kind:
            txn.type, txn.rta_status, txn.reversed_by_id = kind, "ok", None
            restored += 1
        else:
            left += 1
    db.flush()
    removed = db.execute(delete(Transaction).where(Transaction.firm_id == firm_id, Transaction.upload_id == upload_id)
                         .execution_options(synchronize_session=False)).rowcount or 0
    changes = db.execute(delete(BrokerChange).where(BrokerChange.firm_id == firm_id, BrokerChange.upload_id == upload_id)
                         .execution_options(synchronize_session=False)).rowcount or 0
    file_deleted = False
    if link is not None and link.stored_file_id is not None:
        others = db.scalar(select(func.count()).select_from(RtaUploadFile).where(
            RtaUploadFile.stored_file_id == link.stored_file_id, RtaUploadFile.upload_id != upload_id))
        stored = db.get(StoredFile, link.stored_file_id)
        if not others and stored is not None and stored.firm_id == firm_id:
            soft_delete(db, stored)
            file_deleted = True
    if link is not None:
        db.delete(link)
    db.delete(upload)
    db.flush()
    return {"deleted": True, "transactions_removed": removed, "broker_changes_removed": changes,
            "originals_restored": restored, "originals_left_reversed": left, "file_deleted": file_deleted}


__all__ = [
    "INGEST_KIND", "NAV_KIND", "IntakeError", "delete_upload", "firm_passwords", "ingest_stored_file", "is_stuck", "new_upload",
    "outcome", "queue_stored_file", "reprocess", "run_upload", "stored_file_of", "try_password", "upload_of",
]
