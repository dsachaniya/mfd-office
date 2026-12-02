"""Brokerage files from the registrars (CAMS WBR77, KFintech MFSD205-208). Office only.

- POST   /brokerage-files/upload                   one or more files; each is kept and read by a `brokerage.ingest` job
- GET    /brokerage-files/batches                  this firm's files, newest first (`fy` or `month` narrows them)
- GET    /brokerage-files/batches/{id}             one file: totals, per-table results, the mapping it waits for
- POST   /brokerage-files/batches/{id}/mapping     say which column is which, for a layout seen for the first time
- POST   /brokerage-files/batches/{id}/reprocess   read a failed file again
- DELETE /brokerage-files/batches/{id}             remove a file's lines and rebuild the months they were in
- GET    /brokerage-files/lines                    the lines, by month, file, type or status
- GET    /brokerage-files/months                   month-by-month totals for a financial year
- GET    /brokerage-files/catalogue                the fields a column can be mapped to, and the layouts
- GET    /brokerage-files/profiles                 the firm's saved layouts; DELETE one to be asked again

Everything is limited to the caller's firm: another firm's file, batch or layout is a 404.
"""

from __future__ import annotations

from datetime import date
from typing import Annotated

from fastapi import APIRouter, File, HTTPException, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy import exists, func, select

from ..deps import Db, Partner
from ..integrations.filestore import SIZE_CAPS, FileRejected, save_file
from ..model_parts.brokerage_files import BrokerageBatch, BrokerageLayoutProfile, BrokerageLine
from ..model_parts.jobs import Job
from ..models import Amc, Client, Scheme, User
from ..services.portfolio import financial_year, fy_bounds
from ..services.rta import brokerage as svc

router = APIRouter(prefix="/brokerage-files", tags=["brokerage"])

MAX_FILE = SIZE_CAPS["rta_raw"]
MAX_FILES = 10
MB = 1024 * 1024


def money(value) -> float:
    return round(float(value or 0), 2)


def refused(e: svc.BrokerageError) -> HTTPException:
    text = str(e)
    return HTTPException(404 if "not found" in text.lower() else 400, text)


def mine(db, user: User, batch_id: int) -> BrokerageBatch:
    try:
        return svc.batch_of(db, user.firm_id, batch_id)
    except svc.BrokerageError as e:
        raise refused(e) from None


def job_brief(job: Job | None) -> dict | None:
    return {"id": job.id, "status": job.status, "attempts": job.attempts, "error": job.last_error} if job else None


def batch_row(b: BrokerageBatch, job: Job | None = None, by: str | None = None) -> dict:
    return {
        "id": b.id, "filename": b.filename, "source": b.source, "rta": b.rta, "layout": b.layout,
        "layout_name": svc.LAYOUTS[b.layout].name if b.layout in svc.LAYOUTS else None, "status": b.status,
        "total_rows": b.total_rows, "imported": b.imported, "updated": b.updated, "duplicates": b.duplicates,
        "set_aside": b.set_aside, "unmatched": b.unmatched, "not_counted": b.not_counted, "errors": b.errors,
        "gross": money(b.gross), "tds": money(b.tds), "gst": money(b.gst), "net": money(b.net),
        "period_from": b.period_from, "period_to": b.period_to, "months": b.months or [],
        "pending": len(b.pending or []), "stored_file_id": b.stored_file_id, "rta_upload_id": b.rta_upload_id,
        "job_id": b.job_id, "job": job_brief(job), "uploaded_by": by, "created_at": b.created_at,
        "finished_at": b.finished_at,
    }


def rows_for(db, batches: list[BrokerageBatch]) -> list[dict]:
    jobs = {j.id: j for j in db.scalars(select(Job).where(Job.id.in_({b.job_id for b in batches if b.job_id})))}
    users = {b.uploaded_by for b in batches if b.uploaded_by}
    names = dict(db.execute(select(User.id, User.name).where(User.id.in_(users))).all()) if users else {}
    return [batch_row(b, jobs.get(b.job_id), names.get(b.uploaded_by)) for b in batches]


def month_range(fy: str | None, month: date | None) -> tuple[date | None, date | None]:
    if month is not None:
        return month.replace(day=1), month.replace(day=1)
    if fy:
        try:
            start, end = fy_bounds(fy)
        except (ValueError, IndexError):
            raise HTTPException(400, "A financial year looks like 2025-26") from None
        return start, end
    return None, None


# ---------------------------------------------------------------- upload

@router.post("/upload", max_body_size=MAX_FILES * (MAX_FILE + 64 * 1024))
def upload(
    db: Db,
    user: Partner,
    files: Annotated[list[UploadFile] | None, File()] = None,
    file: Annotated[UploadFile | None, File()] = None,
):
    """Keep each file and queue the job that reads it. The answer lists, per file, the batch and the
    job to poll, or why the file was refused."""
    given = [f for f in [*(files or []), *([file] if file else [])] if f is not None]
    if not given:
        raise HTTPException(400, "Choose at least one file")
    if len(given) > MAX_FILES:
        raise HTTPException(400, f"Upload at most {MAX_FILES} files at a time")
    out = []
    for f in given:
        data = f.file.read(MAX_FILE + 1)
        name = f.filename or "brokerage"
        if len(data) > MAX_FILE:
            out.append({"filename": name, "error": f"The file is larger than {MAX_FILE // MB} MB. Split it by month "
                                                  "and upload the parts.", "status": 413})
            continue
        try:
            saved = save_file(db, firm_id=user.firm_id, kind="rta_raw", data=data, original_name=name, source="upload",
                              created_by=user.id)
        except FileRejected as e:
            out.append({"filename": name, "error": str(e), "status": e.status})
            continue
        batch, job = svc.queue_stored_file(db, user.firm_id, saved.file.id, user_id=user.id)
        out.append({
            "filename": batch.filename, "batch_id": batch.id, "job_id": job.id, "stored_file_id": saved.file.id,
            "duplicate": saved.duplicate,
            "message": f"The same file was uploaded before ({saved.duplicate_of.original_name}); lines already held "
                       "come back as duplicates." if saved.duplicate else None,
        })
    db.commit()
    if not any("batch_id" in r for r in out):
        status = out[0]["status"] if len(out) == 1 else 400
        raise HTTPException(status, out[0]["error"] if len(out) == 1 else "None of the files could be kept: "
                            + "; ".join(f"{r['filename']}: {r['error']}" for r in out))
    return {"files": out, "batch_ids": [r["batch_id"] for r in out if "batch_id" in r],
            "job_ids": [r["job_id"] for r in out if "job_id" in r]}


# ---------------------------------------------------------------- batches

@router.get("/batches")
def batches(db: Db, user: Partner, fy: str | None = None, month: date | None = None, limit: int = 200):
    """Newest first. With `fy` or `month`: the files whose own period (the months their rows fall
    in, duplicates included) meets it or that own lines in it, plus every file with no period and
    no lines whatever its status (waiting, failed, or read with every row set aside or empty)."""
    q = select(BrokerageBatch).where(BrokerageBatch.firm_id == user.firm_id)
    start, end = month_range(fy, month)
    if start is not None:
        B = BrokerageBatch
        has_lines = exists().where(BrokerageLine.batch_id == B.id, BrokerageLine.firm_id == user.firm_id,
                                   BrokerageLine.month >= start, BrokerageLine.month <= end)
        in_period = B.period_from.is_not(None) & (B.period_from <= svc.month_end(end)) & (
            func.coalesce(B.period_to, B.period_from) >= start)
        no_period = B.period_from.is_(None) & ~exists().where(BrokerageLine.batch_id == B.id)
        q = q.where(in_period | has_lines | no_period)
    rows = list(db.scalars(q.order_by(BrokerageBatch.created_at.desc(), BrokerageBatch.id.desc())
                           .limit(min(max(limit, 1), 1000))))
    return rows_for(db, rows)


@router.get("/batches/{batch_id}")
def batch_detail(batch_id: int, db: Db, user: Partner):
    b = mine(db, user, batch_id)
    result = b.result or {}
    return {
        **rows_for(db, [b])[0],
        "tables": result.get("tables") or [],
        "log": result.get("log") or [],
        "unmatched_schemes": result.get("unmatched") or [],
        "error": result.get("error"),
        "needs_password": bool(result.get("needs_password")),
        "mapping_requests": b.pending or [],
        "catalogue": svc.catalogue() if b.pending else None,
    }


class MappingIn(BaseModel):
    table: int = 0
    rta: str = Field(min_length=3, max_length=10)
    layout: str = Field(min_length=3, max_length=20)
    mapping: dict[str, str | None]


@router.post("/batches/{batch_id}/mapping")
def save_mapping(batch_id: int, body: MappingIn, db: Db, user: Partner):
    """Keep the firm's column mapping for a layout seen for the first time. Once every table of the
    file is mapped, the file is queued to be read; later files of the same layout need nothing."""
    mine(db, user, batch_id)
    try:
        batch, profile, job, others = svc.save_mapping(db, user.firm_id, batch_id, body.table, body.rta, body.layout,
                                                       dict(body.mapping), user.id)
    except svc.BrokerageError as e:
        raise refused(e) from None
    db.commit()
    return {"batch_id": batch.id, "status": batch.status, "profile_id": profile.id, "job_id": job.id if job else None,
            "pending": len(batch.pending or []), "also_queued": others}


@router.post("/batches/{batch_id}/reprocess")
def reprocess(batch_id: int, db: Db, user: Partner):
    mine(db, user, batch_id)
    try:
        batch, job = svc.requeue(db, user.firm_id, batch_id, user.id)
    except svc.BrokerageError as e:
        raise refused(e) from None
    db.commit()
    return {"batch_id": batch.id, "job_id": job.id}


@router.delete("/batches/{batch_id}")
def delete_batch(batch_id: int, db: Db, user: Partner):
    mine(db, user, batch_id)
    try:
        out = svc.delete_batch(db, user.firm_id, batch_id)
    except svc.BrokerageError as e:
        raise refused(e) from None
    db.commit()
    return out


# ---------------------------------------------------------------- lines and months

@router.get("/lines")
def lines(db: Db, user: Partner, month: date | None = None, fy: str | None = None, batch_id: int | None = None,
          type: str | None = None, status: str | None = None, arn_id: int | None = None, limit: int = 500):
    L = BrokerageLine
    q = (select(L, Scheme.name, Amc.name, Client.name)
         .outerjoin(Scheme, Scheme.id == L.scheme_id).outerjoin(Amc, Amc.id == L.amc_id)
         .outerjoin(Client, (Client.id == L.client_id) & (Client.firm_id == user.firm_id))
         .where(L.firm_id == user.firm_id))
    start, end = month_range(fy, month)
    if start is not None:
        q = q.where(L.month >= start, L.month <= end)
    if batch_id is not None:
        q = q.where(L.batch_id == mine(db, user, batch_id).id)
    if arn_id is not None:
        q = q.where(L.arn_id == arn_id)
    if type:
        q = q.where(L.type == type)
    if status:
        q = q.where(L.status == status)
    out = []
    for line, scheme, amc, client in db.execute(q.order_by(L.month.desc(), L.id).limit(min(max(limit, 1), 5000))):
        out.append({
            "id": line.id, "batch_id": line.batch_id, "month": line.month, "rta": line.rta, "layout": line.layout,
            "arn": line.arn, "arn_id": line.arn_id, "sub_broker": line.sub_broker, "euin": line.euin,
            "amc": amc or line.amc, "amc_id": line.amc_id, "scheme": scheme or line.scheme_name,
            "scheme_id": line.scheme_id, "scheme_code": line.scheme_code, "folio": line.folio,
            "client": client or line.investor_name, "client_id": line.client_id, "txn_no": line.txn_no,
            "txn_date": line.txn_date, "type": line.type, "raw_type": line.raw_type,
            "rate": float(line.rate) if line.rate is not None else None,
            "aum": money(line.aum) if line.aum is not None else None, "gross": money(line.gross), "tds": money(line.tds),
            "gst": money(line.gst), "net": money(line.net), "period_from": line.period_from,
            "period_to": line.period_to, "paid_on": line.paid_on, "payment_ref": line.payment_ref,
            "status": line.status, "counted": line.status == "paid" and line.amc_id is not None, "raw": line.raw or {},
        })
    return out


@router.get("/months")
def months(db: Db, user: Partner, fy: str | None = None, arn_id: int | None = None):
    """Month by month for a financial year (the latest with lines, or this one, by default), and
    the years that have lines, for the picker."""
    firsts = db.scalars(select(BrokerageLine.month).where(BrokerageLine.firm_id == user.firm_id).distinct())
    years = sorted({financial_year(m) for m in firsts}, reverse=True)
    fy = fy or (years[0] if years else financial_year(date.today()))
    start, end = month_range(fy, None)
    rows = svc.month_totals(db, user.firm_id, start, end, arn_id)
    keys = ("lines", "upfront", "trail", "incentive", "clawback", "gross", "tds", "gst", "net", "unpaid", "forfeited",
            "not_counted", "counted", "in_brokerage")
    total = {k: round(sum(r[k] for r in rows), 2) for k in keys}
    return {"fy": fy, "years": years, "start": start, "end": end, "months": rows, "total": total}


@router.get("/catalogue")
def catalogue(user: Partner):
    return svc.catalogue()


# ---------------------------------------------------------------- saved layouts

@router.get("/profiles")
def profiles(db: Db, user: Partner):
    rows = list(db.scalars(select(BrokerageLayoutProfile).where(BrokerageLayoutProfile.firm_id == user.firm_id)
                           .order_by(BrokerageLayoutProfile.rta, BrokerageLayoutProfile.layout, BrokerageLayoutProfile.id)))
    used = dict(db.execute(select(BrokerageLine.layout, func.count()).where(BrokerageLine.firm_id == user.firm_id)
                           .group_by(BrokerageLine.layout)).all())
    return [{
        "id": p.id, "rta": p.rta, "layout": p.layout,
        "layout_name": svc.LAYOUTS[p.layout].name if p.layout in svc.LAYOUTS else p.layout,
        "columns": p.columns, "mapping": p.mapping, "created_at": p.created_at, "updated_at": p.updated_at,
        "used_at": p.used_at, "layout_lines": used.get(p.layout, 0),
    } for p in rows]


@router.delete("/profiles/{profile_id}")
def delete_profile(profile_id: int, db: Db, user: Partner):
    p = db.get(BrokerageLayoutProfile, profile_id)
    if p is None or p.firm_id != user.firm_id:
        raise HTTPException(404, "Layout not found")
    db.delete(p)
    db.commit()
    return {"deleted": profile_id}
