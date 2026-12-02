"""Taking data out: a ZIP of CSV and JSON for a whole firm or for one investor's own scope.

    export = start_export(db, user, scope="firm", include_raw=True)   # a data_exports row + a job
    db.commit()
    # the `data.export` job (app/jobs/handlers/data_lifecycle.py) then calls run_export(db, export.id)

What is in the ZIP (`TABLES`): clients, families, bank accounts, folios, nominees, joint holders,
transactions, SIPs, goals and their mappings, other assets, mandates, orders, consents, service
requests, documents and retirement plans; for a firm also its consent notices, CRM leads, notes and
tasks, brokerage (summary and the registrar's lines), ARNs, the team (name, email and role only)
and the registrar uploads; the files' metadata always; the raw files themselves only when asked
(`include_raw`). Each table is written twice, `csv/<table>.csv` and `json/<table>.json`, and
`manifest.json` lists how many rows each holds, so the counts can be checked against the database.
Money and units are written as exact decimal strings.

An investor's export covers `allowed_client_ids`: themself, plus their family when they are its head.
It never holds brokerage, registrar files or anything firm-wide.

The ZIP is kept as a `stored_files` row of kind "export" for DATA_EXPORT_LINK_HOURS (24) and the
person who asked gets an email with a signed link (`download_url`) valid until then. The link still
needs them signed in as themself (or, for an export the office made, as a partner of the firm), so a
forwarded email opens nothing. The `data.retention` job removes the file once the link has expired.

The settings for the whole data lifecycle live here (`lifecycle_settings`, env prefix DATA_).
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import logging
import os
import shutil
import tempfile
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Any

import jwt
from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import Select, Table, select
from sqlalchemy.orm import Session

from ..config import settings
from ..deps import allowed_client_ids
from ..integrations.filestore import INVESTOR_KINDS, clean_name
from ..integrations.storage import LocalDisk, NotStored, get_storage, make_key
from ..model_parts.client_tags import ClientSegment, ClientTag
from ..model_parts.compliance import FolioDetail
from ..model_parts.invoices import GstInvoice
from ..model_parts.other_holdings import OtherHolding
from ..model_parts.report_schedules import ReportRun, ReportSchedule, StatementSettings
from ..model_parts.risk import RiskAssessment
from ..model_parts.whatsapp import WhatsAppOptIn
from ..model_parts.brokerage_files import BrokerageLine
from ..model_parts.consent import Consent, ConsentNotice
from ..model_parts.crm import Lead, Note, ServiceRequest, Task
from ..model_parts.data_requests import DataExport
from ..model_parts.documents import Document
from ..model_parts.files import StoredFile
from ..model_parts.investor_master import FolioJointHolder, FolioNominee
from ..model_parts.planning import RetirementPlan
from ..models import (
    Arn,
    BankAccount,
    Brokerage,
    Client,
    Family,
    Firm,
    Folio,
    Goal,
    GoalMapping,
    Mandate,
    Order,
    OtherAsset,
    RtaUpload,
    Sip,
    Transaction,
    User,
)

log = logging.getLogger("app.data")

FORMAT_VERSION = 1


class LifecycleSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", env_prefix="DATA_")

    # DATA_EXPORT_LINK_HOURS: how long an export's download link (and the ZIP itself) is kept
    export_link_hours: int = 24
    # DATA_REQUEST_DUE_DAYS: a data request is due this many days after it is made
    request_due_days: int = 90
    # DATA_REQUEST_DUE_SOON_DAYS: the office is reminded once a request is this close to its due date
    request_due_soon_days: int = 7
    # DATA_CLOSURE_GRACE_DAYS: a closing firm stays read-only this long, then everything is deleted
    closure_grace_days: int = 30
    # DATA_RAW_FILE_DAYS: registrar files, CAS PDFs and inbound mail are purged this long after upload
    raw_file_days: int = 90
    # DATA_LEDGER_HOLD_YEARS: an erased investor's transactions are kept, anonymised, while any of
    # them is younger than this (record-keeping duty); 0 deletes the ledger with the investor
    ledger_hold_years: int = 8
    # DATA_SESSION_DAYS / DATA_JOB_DAYS: ended sign-in sessions and finished jobs kept this long
    session_days: int = 30
    job_days: int = 30
    # DATA_BILLING_RETENTION_YEARS: a deleted firm's GST invoices and payments to the platform are kept
    # this long (GST law: 72 months from the year's annual return, so 8 years from the invoice)
    billing_retention_years: int = 8
    # BACKUP_RETENTION_DAYS (deploy/backup/backup.sh): how long database dumps are kept; shown so
    # people know when erased data has left the backups too
    backup_retention_days: int = Field(35, validation_alias=AliasChoices("BACKUP_RETENTION_DAYS", "DATA_BACKUP_RETENTION_DAYS"))


@lru_cache(maxsize=1)
def lifecycle_settings() -> LifecycleSettings:
    return LifecycleSettings()


def now() -> datetime:
    return datetime.now(UTC)


# ---------------------------------------------------------------- what goes in

@dataclass(frozen=True)
class Part:
    name: str  # file name in the ZIP: csv/<name>.csv, json/<name>.json
    table: Table
    where: Callable[[int, list[int] | None], list]  # (firm_id, client_ids or None for the firm) → conditions
    firm_only: bool = False  # left out of an investor's export
    skip_columns: tuple[str, ...] = ()
    only_columns: tuple[str, ...] = ()  # when set, just these columns


def client_ids_query(firm_id: int, client_ids: list[int] | None) -> Select:
    q = select(Client.id).where(Client.firm_id == firm_id)
    return q.where(Client.id.in_(client_ids)) if client_ids is not None else q


def _by_client(col, *, firm_col=None):
    def where(firm_id: int, ids: list[int] | None) -> list:
        conds = [col.in_(client_ids_query(firm_id, ids))]
        if firm_col is not None:
            conds.append(firm_col == firm_id)
        return conds

    return where


def _families(firm_id: int, ids: list[int] | None) -> list:
    conds = [Family.firm_id == firm_id]
    if ids is not None:
        conds.append(Family.id.in_(select(Client.family_id).where(Client.firm_id == firm_id, Client.id.in_(ids))))
    return conds


def _clients(firm_id: int, ids: list[int] | None) -> list:
    return [Client.firm_id == firm_id] + ([Client.id.in_(ids)] if ids is not None else [])


def _goal_mappings(firm_id: int, ids: list[int] | None) -> list:
    return [GoalMapping.goal_id.in_(select(Goal.id).where(Goal.client_id.in_(client_ids_query(firm_id, ids))))]


def _firm_or_clients(table):
    """Rows with both firm_id and client_id: the firm's all, or the investors' own."""
    def where(firm_id: int, ids: list[int] | None) -> list:
        conds = [table.c.firm_id == firm_id]
        if ids is not None:
            conds.append(table.c.client_id.in_(ids))
        return conds

    return where


def _mandates(firm_id: int, ids: list[int] | None) -> list:
    return [Mandate.client_id.in_(client_ids_query(firm_id, ids))]


def _firm_rows(table):
    return lambda firm_id, ids: [table.c.firm_id == firm_id]


def _team(firm_id: int, ids: list[int] | None) -> list:
    return [User.firm_id == firm_id, User.role != "client"]


def _files(firm_id: int, ids: list[int] | None) -> list:
    conds = [StoredFile.firm_id == firm_id, StoredFile.kind != "export"]
    if ids is not None:
        conds += [StoredFile.kind.in_(INVESTOR_KINDS), StoredFile.client_id.in_(ids)]
    return conds


TABLES: list[Part] = [
    Part("clients", Client.__table__, _clients),
    Part("families", Family.__table__, _families),
    Part("bank_accounts", BankAccount.__table__, _by_client(BankAccount.client_id)),
    Part("folios", Folio.__table__, _by_client(Folio.client_id)),
    Part("folio_nominees", FolioNominee.__table__, _by_client(FolioNominee.client_id, firm_col=FolioNominee.firm_id)),
    Part("folio_joint_holders", FolioJointHolder.__table__,
         _by_client(FolioJointHolder.client_id, firm_col=FolioJointHolder.firm_id)),
    Part("transactions", Transaction.__table__, _by_client(Transaction.client_id, firm_col=Transaction.firm_id)),
    Part("sips", Sip.__table__, _by_client(Sip.client_id, firm_col=Sip.firm_id)),
    Part("goals", Goal.__table__, _by_client(Goal.client_id)),
    Part("goal_mappings", GoalMapping.__table__, _goal_mappings),
    Part("other_assets", OtherAsset.__table__, _by_client(OtherAsset.client_id)),
    Part("mandates", Mandate.__table__, _mandates),
    Part("orders", Order.__table__, _firm_or_clients(Order.__table__)),
    Part("consents", Consent.__table__, _firm_or_clients(Consent.__table__)),
    Part("service_requests", ServiceRequest.__table__, _firm_or_clients(ServiceRequest.__table__)),
    Part("documents", Document.__table__, _firm_or_clients(Document.__table__)),
    Part("retirement_plans", RetirementPlan.__table__, _firm_or_clients(RetirementPlan.__table__)),
    Part("other_holdings", OtherHolding.__table__, _by_client(OtherHolding.client_id)),
    Part("risk_assessments", RiskAssessment.__table__, _firm_or_clients(RiskAssessment.__table__)),
    Part("folio_details", FolioDetail.__table__, _firm_or_clients(FolioDetail.__table__)),
    Part("whatsapp_opt_ins", WhatsAppOptIn.__table__, _firm_or_clients(WhatsAppOptIn.__table__)),
    # the firm's own records: never in an investor's export
    Part("consent_notices", ConsentNotice.__table__, _firm_rows(ConsentNotice.__table__), firm_only=True),
    Part("crm_leads", Lead.__table__, _firm_rows(Lead.__table__), firm_only=True),
    Part("client_tags", ClientTag.__table__, _firm_rows(ClientTag.__table__), firm_only=True),
    Part("client_segments", ClientSegment.__table__, _firm_rows(ClientSegment.__table__), firm_only=True),
    Part("gst_invoices", GstInvoice.__table__, lambda f, ids: [GstInvoice.buyer_firm_id == f], firm_only=True),
    Part("statement_settings", StatementSettings.__table__, _firm_rows(StatementSettings.__table__), firm_only=True),
    Part("report_schedules", ReportSchedule.__table__, _firm_rows(ReportSchedule.__table__), firm_only=True),
    Part("report_runs", ReportRun.__table__, _firm_or_clients(ReportRun.__table__)),
    Part("crm_notes", Note.__table__, _firm_rows(Note.__table__), firm_only=True),
    Part("crm_tasks", Task.__table__, _firm_rows(Task.__table__), firm_only=True),
    Part("brokerage", Brokerage.__table__, lambda f, ids: [Brokerage.firm_id == f], firm_only=True),
    Part("brokerage_lines", BrokerageLine.__table__, _firm_rows(BrokerageLine.__table__), firm_only=True),
    Part("arns", Arn.__table__, _firm_rows(Arn.__table__), firm_only=True),
    Part("team", User.__table__, _team, firm_only=True, only_columns=("id", "name", "email", "role")),
    Part("rta_uploads", RtaUpload.__table__, lambda f, ids: [RtaUpload.firm_id == f], firm_only=True),
    # metadata of the kept files; where the bytes sit is internal
    Part("files", StoredFile.__table__, _files, skip_columns=("storage_key", "backend")),
]

# kinds copied into raw/ when the raw files are asked for
RAW_KINDS_FIRM = ("rta_raw", "cas_pdf", "document", "invoice")


def parts_for(scope: str) -> list[Part]:
    return [p for p in TABLES if scope == "firm" or not p.firm_only]


def part_query(part: Part, firm_id: int, ids: list[int] | None) -> Select:
    cols = [c for c in part.table.columns if c.name not in part.skip_columns
            and (not part.only_columns or c.name in part.only_columns)]
    pk = list(part.table.primary_key.columns)
    return select(*cols).where(*part.where(firm_id, ids)).order_by(*pk)


def raw_files_query(firm_id: int, ids: list[int] | None) -> Select:
    q = select(StoredFile).where(StoredFile.firm_id == firm_id, StoredFile.purged_at.is_(None), StoredFile.deleted_at.is_(None))
    if ids is None:
        return q.where(StoredFile.kind.in_(RAW_KINDS_FIRM)).order_by(StoredFile.id)
    return q.where(StoredFile.kind.in_(INVESTOR_KINDS), StoredFile.client_id.in_(ids)).order_by(StoredFile.id)


# ---------------------------------------------------------------- writing

FORMULA_START = ("=", "+", "-", "@", "\t", "\r")


def csv_value(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, datetime | date):
        return v.isoformat()
    if isinstance(v, Decimal):
        return format(v, "f")
    if isinstance(v, dict | list):
        return json.dumps(v, ensure_ascii=False, separators=(",", ":"), default=json_default)
    s = str(v)
    # a cell starting with = + - @ would run as a formula in a spreadsheet
    return "'" + s if isinstance(v, str) and s.startswith(FORMULA_START) else s


def json_default(v: Any) -> Any:
    if isinstance(v, Decimal):
        return format(v, "f")
    if isinstance(v, datetime | date):
        return v.isoformat()
    if isinstance(v, bytes):
        return None
    raise TypeError(f"{type(v).__name__} is not JSON")


@dataclass
class Built:
    path: str  # a temporary file holding the ZIP; the caller removes it
    counts: dict[str, int]
    files: int
    missing_files: int
    size: int


def build_zip(db: Session, firm: Firm, scope: str, client_ids: list[int] | None, include_raw: bool,
              check: Callable[[], None] = lambda: None) -> Built:
    """Write the ZIP to a temporary file (removed again if anything fails). `client_ids` None = the whole firm."""
    with tempfile.NamedTemporaryFile(prefix="data-export-", suffix=".zip", delete=False) as tmp:
        pass  # only the name: the ZIP is written to it below
    try:
        return _write_zip(tmp.name, db, firm, scope, client_ids, include_raw, check)
    except BaseException:
        Path(tmp.name).unlink(missing_ok=True)
        raise


def _write_zip(path: str, db: Session, firm: Firm, scope: str, client_ids: list[int] | None, include_raw: bool,
               check: Callable[[], None]) -> Built:
    counts: dict[str, int] = {}
    raw_listed: list[dict] = []
    missing = 0
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6, allowZip64=True) as zf:
        for part in parts_for(scope):
            check()
            q = part_query(part, firm.id, client_ids)
            names = [c.name for c in q.selected_columns]
            n = 0
            # one write handle on a ZIP at a time: the JSON waits in a temporary file meanwhile
            with tempfile.TemporaryFile() as jraw:
                jt = io.TextIOWrapper(jraw, encoding="utf-8")
                with zf.open(f"csv/{part.name}.csv", "w", force_zip64=True) as cf:
                    ct = io.TextIOWrapper(cf, encoding="utf-8", newline="")
                    writer = csv.writer(ct)
                    writer.writerow(names)
                    jt.write("[")
                    for row in db.execute(q.execution_options(yield_per=2000)):
                        values = list(row)
                        writer.writerow([csv_value(v) for v in values])
                        jt.write(("\n" if n == 0 else ",\n") + json.dumps(dict(zip(names, values, strict=True)),
                                                                         ensure_ascii=False, default=json_default))
                        n += 1
                    jt.write("\n]\n" if n else "]\n")
                    ct.flush()
                    ct.detach()
                jt.flush()
                jraw.seek(0)
                with zf.open(f"json/{part.name}.json", "w", force_zip64=True) as jf:
                    shutil.copyfileobj(jraw, jf, 1024 * 1024)
                jt.detach()
            counts[part.name] = n
        if include_raw:
            used: set[str] = set()
            for f in db.scalars(raw_files_query(firm.id, client_ids)):
                check()
                name = f"raw/{f.kind}/{f.id}-{clean_name(f.original_name, 'file')}"
                if name in used:
                    name = f"raw/{f.kind}/{f.id}-{f.sha256[:8]}"
                used.add(name)
                try:
                    chunks = get_storage(f.backend).stream(f.storage_key, CHUNK)
                except NotStored:
                    missing += 1
                    raw_listed.append({"file_id": f.id, "kind": f.kind, "name": f.original_name, "missing": True})
                    continue
                written = 0
                with zf.open(name, "w", force_zip64=True) as out:  # streamed: a file is never held whole
                    for block in chunks:
                        out.write(block)
                        written += len(block)
                raw_listed.append({"file_id": f.id, "kind": f.kind, "name": f.original_name, "path": name, "size": written})
        manifest = {
            "format_version": FORMAT_VERSION,
            "generated_at": now().isoformat(),
            "firm": {"id": firm.id, "name": firm.name},
            "scope": scope,
            "client_ids": client_ids,
            "tables": counts,
            "raw_files": raw_listed if include_raw else None,
            "notes": [
                "Each table is in csv/<table>.csv and json/<table>.json with the same rows.",
                "Money, units and NAVs are exact decimal strings; dates are ISO 8601.",
                "A CSV cell that would start with = + - or @ has a ' in front so spreadsheets do not run it.",
                "files.csv describes the files kept; raw/ holds the files themselves when they were asked for.",
            ],
        }
        zf.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
        zf.writestr("README.txt", README.format(firm=firm.name, when=manifest["generated_at"]))
    size = os.path.getsize(path)
    return Built(path, counts, len([r for r in raw_listed if not r.get("missing")]), missing, size)


README = """Data export for {firm}, made {when} (UTC).

manifest.json lists every table and how many rows it holds.
csv/ and json/ hold the same tables in two formats; open the CSV files in any spreadsheet.
raw/ (when present) holds the registrar files, CAS statements and documents as they were uploaded.

This copy is yours to keep. The download link it came from stops working after a day.
"""


# ---------------------------------------------------------------- starting and running

class ExportRefused(ValueError):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def scope_ids(db: Session, export: DataExport) -> list[int] | None:
    """The clients an export covers: None for the firm; for an investor's own export their allowed
    clients, worked out again when it runs (a family head may have lost a member meanwhile)."""
    if export.scope == "firm":
        return None
    user = db.get(User, export.requested_by) if export.requested_by else None
    if user is not None and user.role == "client":
        return allowed_client_ids(db, user) or []
    return [export.client_id] if export.client_id else []


# job states in which an export is still on its way (failed = waiting for its next try)
LIVE_JOB_STATES = ("queued", "running", "failed")


def open_export(db: Session, firm_id: int, scope: str, client_id: int | None, user_id: int) -> DataExport | None:
    """The same person's export of the same scope that is still being made. One whose job has ended
    without finishing it (cancelled, dead, purged) is marked failed instead, so a new one can start."""
    from ..model_parts.jobs import Job

    q = select(DataExport).where(
        DataExport.firm_id == firm_id, DataExport.scope == scope, DataExport.status.in_(("queued", "running")),
        DataExport.requested_by == user_id,
    )
    q = q.where(DataExport.client_id.is_(None) if client_id is None else DataExport.client_id == client_id)
    for row in db.scalars(q.order_by(DataExport.id.desc())):
        job_status = db.scalar(select(Job.status).where(Job.id == row.job_id)) if row.job_id else None
        if job_status in LIVE_JOB_STATES:
            return row
        mark_failed(db, row.id, "The export stopped before it was finished. Start a new one.")
    db.flush()
    return None


def start_export(db: Session, user: User, *, scope: str, include_raw: bool = False, client_id: int | None = None) -> tuple[DataExport, bool]:
    """Add a data_exports row and its job (the caller commits). Returns (export, created): an export of the
    same scope by the same person that is still being made is handed back instead of a second one."""
    from ..jobs import enqueue

    if scope not in ("firm", "client"):
        raise ExportRefused("Unknown export scope")
    if scope == "firm" and user.role != "partner":
        raise ExportRefused("Only a partner can export the whole firm's data.", 403)
    if user.role == "client":
        if scope != "client":
            raise ExportRefused("An investor can export only their own data.", 403)
        client_id = user.client_id
    if scope == "client" and client_id is None:
        raise ExportRefused("Choose the investor whose data to export.")
    existing = open_export(db, user.firm_id, scope, client_id, user.id)
    if existing is not None:
        return existing, False
    row = DataExport(firm_id=user.firm_id, scope=scope, client_id=client_id if scope == "client" else None,
                     requested_by=user.id, include_raw=include_raw, status="queued")
    db.add(row)
    db.flush()
    job = enqueue(db, "data.export", {"export_id": row.id}, firm_id=user.firm_id, created_by=user.id,
                  dedupe_key=f"data.export:{row.id}")
    row.job_id = job.id
    db.flush()
    return row, True


CHUNK = 1024 * 1024


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while block := fh.read(CHUNK):
            h.update(block)
    return h.hexdigest()


def put_file(storage, key: str, path: str, content_type: str) -> None:
    """Store a file from disk without reading it into memory: S3 by a multipart upload, the local
    folder by copying into place atomically. Any other backend gets the bytes through `put`."""
    if isinstance(storage, LocalDisk):
        target = storage.path(key)
        target.parent.mkdir(parents=True, exist_ok=True)
        storage.tmp.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(dir=storage.tmp, prefix="put-")
        try:
            with os.fdopen(fd, "wb") as out, open(path, "rb") as src:
                shutil.copyfileobj(src, out, CHUNK)
                out.flush()
                os.fsync(out.fileno())
            os.chmod(tmp_name, 0o600)
            os.replace(tmp_name, target)
        except BaseException:
            Path(tmp_name).unlink(missing_ok=True)
            raise
        return
    client, bucket = getattr(storage, "client", None), getattr(storage, "bucket", None)
    if client is not None and bucket is not None and hasattr(client, "upload_file"):
        extra = {"ContentType": content_type}
        if getattr(storage, "sse", ""):
            extra["ServerSideEncryption"] = storage.sse
        client.upload_file(path, bucket, storage._k(key), ExtraArgs=extra)
        return
    with open(path, "rb") as fh:
        storage.put(key, fh.read(), content_type)


def _store_zip(db: Session, export: DataExport, path: str, expires: datetime) -> StoredFile:
    """Keep the ZIP like any other file, without the upload size cap (a firm's export may be large),
    streamed from disk so a large export is never held in memory."""
    size = os.path.getsize(path)
    digest = sha256_file(path)
    storage = get_storage()
    key = make_key(export.firm_id, "export")
    put_file(storage, key, path, "application/zip")
    stamp = now().astimezone().strftime("%Y-%m-%d")
    name = f"data-export-{'firm' if export.scope == 'firm' else 'investor'}-{stamp}.zip"
    row = StoredFile(
        firm_id=export.firm_id, kind="export", original_name=name, content_type="application/zip", size=size,
        sha256=digest, backend=storage.name, storage_key=key, source="system",
        created_by=export.requested_by, client_id=None, retention_until=expires,
    )
    try:
        db.add(row)
        db.flush()
    except Exception:
        storage.delete(key)
        raise
    return row


def run_export(db: Session, export_id: int, check: Callable[[], None] = lambda: None) -> dict:
    """Build, keep and announce one export. Safe to repeat: a finished export is left alone."""
    export = db.get(DataExport, export_id)
    if export is None:
        return {"skipped": "gone"}
    if export.status in ("ready", "expired"):
        return {"skipped": export.status, "export_id": export.id}
    firm = db.get(Firm, export.firm_id)
    export.status = "running"
    db.commit()
    ids = scope_ids(db, export)
    built = build_zip(db, firm, export.scope, ids, export.include_raw, check)
    try:
        check()
        expires = now() + timedelta(hours=lifecycle_settings().export_link_hours)
        stored = _store_zip(db, export, built.path, expires)
    finally:
        os.unlink(built.path)
    export.stored_file_id = stored.id
    export.counts = built.counts
    export.size = built.size
    export.status = "ready"
    export.error = None
    export.finished_at = now()
    export.expires_at = expires
    db.flush()
    notify_ready(db, export, firm)
    return {"export_id": export.id, "file_id": stored.id, "size": built.size, "tables": built.counts,
            "raw_files": built.files, "missing_files": built.missing_files}


def mark_failed(db: Session, export_id: int, message: str) -> None:
    export = db.get(DataExport, export_id)
    if export is not None and export.status not in ("ready", "expired"):
        export.status = "failed"
        export.error = message[:300]
        export.finished_at = now()


# ---------------------------------------------------------------- links

AUDIENCE = "data-export"


def export_token(export: DataExport, user_id: int) -> str:
    claims = {"x": export.id, "firm": export.firm_id, "u": user_id, "exp": export.expires_at, "aud": AUDIENCE}
    return jwt.encode(claims, settings.jwt_secret, algorithm="HS256")


def check_export_token(token: str, export: DataExport, user: User) -> bool:
    try:
        claims = jwt.decode(token, settings.jwt_secret, algorithms=["HS256"], audience=AUDIENCE)
    except jwt.PyJWTError:
        return False
    return claims.get("x") == export.id and claims.get("firm") == export.firm_id == user.firm_id and claims.get("u") == user.id


def may_download(db: Session, user: User, export: DataExport) -> bool:
    """The person who asked; for an export the office made, any partner of the firm too."""
    if user.firm_id != export.firm_id:
        return False
    if export.requested_by == user.id:
        return True
    if user.role != "partner":
        return False
    asker = db.get(User, export.requested_by) if export.requested_by else None
    return asker is None or asker.role != "client"


def public_url() -> str:
    from ..integrations.mail import mail_settings

    return (mail_settings().public_url or settings.web_origin).rstrip("/")


def download_url(export: DataExport, user_id: int) -> str:
    return f"{public_url()}/api/data/exports/{export.id}/download?token={export_token(export, user_id)}"


def ist(when: datetime | None) -> str:
    from zoneinfo import ZoneInfo

    if when is None:
        return "–"
    return when.astimezone(ZoneInfo("Asia/Kolkata")).strftime("%d %b %Y, %I:%M %p IST")


def notify_ready(db: Session, export: DataExport, firm: Firm) -> None:
    """Email the person who asked: the signed link, valid until the export expires. Queued, never sent here."""
    from ..services.email_templates import render_text_email
    from ..services.mailer import MailInputError, send_email

    user = db.get(User, export.requested_by) if export.requested_by else None
    if user is None or not user.email:
        return
    what = "your firm's data" if export.scope == "firm" else "the investor data you asked for"
    if user.role == "client":
        what = "your data"
    tables = export.counts or {}
    body = (
        f"Hello {user.name},\n\n"
        f"The export of {what} is ready.\n\n"
        f"Download it here: {download_url(export, user.id)}\n\n"
        f"The link works until {ist(export.expires_at)}, and only while you are signed in. After that the file is "
        f"deleted; you can make a new export at any time.\n\n"
        f"It holds {tables.get('clients', 0)} investor record(s), {tables.get('folios', 0)} folio(s) and "
        f"{tables.get('transactions', 0)} transaction(s), as CSV and JSON."
        + (" The raw files are in it too." if export.include_raw else "")
    )
    subject = "Your data export is ready"
    html, text = render_text_email(firm, subject, body)
    try:
        send_email(db, firm.id, user.email, subject, html, text, "transactional")
    except MailInputError:
        log.warning("data export %s: could not email %s", export.id, user.id)


def export_json(export: DataExport, viewer: User | None = None) -> dict:
    live = export.status == "ready" and export.expires_at is not None and export.expires_at > now()
    return {
        "id": export.id, "scope": export.scope, "client_id": export.client_id, "include_raw": export.include_raw,
        "status": "expired" if export.status == "ready" and not live else export.status,
        "counts": export.counts, "size": export.size, "error": export.error, "created_at": export.created_at,
        "finished_at": export.finished_at, "expires_at": export.expires_at, "job_id": export.job_id,
        "requested_by": export.requested_by, "can_download": live,
    }
