"""Registrar (CAMS, KFintech) files: upload, the background import, results, passwords. Office only.

- POST /rta/upload                    one or more files (50 MB each); each is kept and read by a job
- GET  /rta/uploads                   this firm's uploads, newest first
- GET  /rta/uploads/{id}              per-table results, quarantined rows, unmatched schemes, reconciliation
- GET  /rta/uploads/{id}/rows         the transactions the upload wrote
- POST /rta/uploads/{id}/reprocess    read the kept file again, as a new upload
- DELETE /rta/uploads/{id}            remove the upload and the rows it wrote
- GET  /rta/summary                   per registrar: last file, last transaction date, counts
- /rta/passwords                      the firm's zip passwords: add, test against a file, delete
- GET  /rta/sample/{rta}              a synthetic file in the registrar's layout, from the firm's own folios

Everything is limited to the caller's firm: another firm's upload, file or password is a 404.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, File, Form, HTTPException, Response, UploadFile
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import func, select

from ..deps import Db, Partner
from ..integrations.filestore import SIZE_CAPS, FileRejected, read_bytes, save_file
from ..integrations.storage import NotStored
from ..model_parts.files import StoredFile
from ..model_parts.jobs import Job
from ..model_parts.rta_intake import PASSWORD_RTAS, RtaPassword, RtaUploadFile
from ..models import Client, Folio, RtaUpload, Scheme, Transaction, User
from ..services.rta import pipeline
from ..services.rta_import import RTAS, sample_file
from .health import nav_check

router = APIRouter(prefix="/rta", tags=["rta"])

MAX_FILE = SIZE_CAPS["rta_raw"]
MAX_FILES = 10
MB = 1024 * 1024
TYPE_LABELS = {"reversal": "Reversal", "reversed": "Reversed", "replaced": "Opening balance, replaced"}


def which_rta(value: str) -> str:
    rta = value.strip().upper()
    if rta in ("KFIN", "KARVY"):
        rta = "KFINTECH"
    if rta not in RTAS:
        raise HTTPException(400, "Choose the registrar: CAMS or KFintech")
    return rta


def refused(e: pipeline.IntakeError) -> HTTPException:
    return HTTPException(404 if "not found" in str(e).lower() else 409, str(e))


# ---------------------------------------------------------------- rows

def job_brief(job: Job | None) -> dict | None:
    if job is None:
        return None
    return {"id": job.id, "status": job.status, "attempts": job.attempts,
            "error": job.last_error.split("\n\n", 1)[0] if job.last_error else None}


def upload_row(u: RtaUpload, link: RtaUploadFile | None = None, job: Job | None = None, by: str | None = None) -> dict:
    return {
        "id": u.id, "rta": u.rta, "file_type": u.file_type, "filename": u.filename, "source": u.source,
        "uploaded_at": u.uploaded_at, "uploaded_by": by, "total_rows": u.total_rows, "imported": u.imported,
        "duplicates": u.duplicates, "errors": u.errors, "new_clients": u.new_clients, "new_folios": u.new_folios,
        "skipped": max(u.total_rows - u.imported - u.duplicates - u.errors - (link.quarantined_count if link else 0), 0),
        "status": u.status, "feed_kind": link.feed_kind if link else None,
        "quarantined": link.quarantined_count if link else 0,
        "stored_file_id": link.stored_file_id if link else None, "job_id": link.job_id if link else None,
        "job": job_brief(job), "finished_at": link.finished_at if link else None,
        # says queued or processing, but nothing will finish it (job gone, dead or cancelled): may be deleted
        "stuck": pipeline.is_stuck(u, link, job),
    }


def rows_for(db, uploads: list[RtaUpload]) -> list[dict]:
    ids = [u.id for u in uploads]
    links = {lk.upload_id: lk for lk in db.scalars(select(RtaUploadFile).where(RtaUploadFile.upload_id.in_(ids)))} if ids else {}
    job_ids = {lk.job_id for lk in links.values() if lk.job_id}
    jobs = {j.id: j for j in db.scalars(select(Job).where(Job.id.in_(job_ids)))} if job_ids else {}
    user_ids = {u.uploaded_by for u in uploads if u.uploaded_by}
    users = dict(db.execute(select(User.id, User.name).where(User.id.in_(user_ids))).all()) if user_ids else {}
    out = []
    for u in uploads:
        link = links.get(u.id)
        out.append(upload_row(u, link, jobs.get(link.job_id) if link and link.job_id else None, users.get(u.uploaded_by)))
    return out


def mine(db, user: User, upload_id: int) -> RtaUpload:
    try:
        return pipeline.upload_of(db, user.firm_id, upload_id)
    except pipeline.IntakeError as e:
        raise refused(e) from None


# ---------------------------------------------------------------- upload

@router.post("/upload", max_body_size=MAX_FILES * (MAX_FILE + 64 * 1024))
def upload(
    db: Db,
    user: Partner,
    files: Annotated[list[UploadFile] | None, File()] = None,
    file: Annotated[UploadFile | None, File()] = None,
):
    """Keep each file and queue the job that reads it. The answer lists, per file, the upload and the
    job to poll, or why the file was refused. Which registrar and report a file is, is read from it."""
    given = [f for f in [*(files or []), *([file] if file else [])] if f is not None]
    if not given:
        raise HTTPException(400, "Choose at least one file")
    if len(given) > MAX_FILES:
        raise HTTPException(400, f"Upload at most {MAX_FILES} files at a time")
    out = []
    for f in given:
        data = f.file.read(MAX_FILE + 1)
        name = f.filename or "upload"
        if len(data) > MAX_FILE:
            out.append({"filename": name, "error": f"The file is larger than {MAX_FILE // MB} MB. Split it by date range "
                                                  "and upload the parts.", "status": 413})
            continue
        try:
            saved = save_file(db, firm_id=user.firm_id, kind="rta_raw", data=data, original_name=name, source="upload",
                              created_by=user.id)
        except FileRejected as e:
            out.append({"filename": name, "error": str(e), "status": e.status})
            continue
        upload, job = pipeline.queue_stored_file(db, user.firm_id, saved.file.id, "upload", user_id=user.id)
        out.append({
            "filename": upload.filename, "upload_id": upload.id, "job_id": job.id, "stored_file_id": saved.file.id,
            "duplicate": saved.duplicate,
            "message": f"The same file was uploaded before ({saved.duplicate_of.original_name}); rows already held "
                       "come back as duplicates." if saved.duplicate else None,
        })
    db.commit()
    if not any("upload_id" in r for r in out):
        status = out[0]["status"] if len(out) == 1 else 400
        raise HTTPException(status, out[0]["error"] if len(out) == 1 else "None of the files could be kept: "
                            + "; ".join(f"{r['filename']}: {r['error']}" for r in out))
    return {"files": out, "job_ids": [r["job_id"] for r in out if "job_id" in r],
            "upload_ids": [r["upload_id"] for r in out if "upload_id" in r]}


@router.get("/uploads")
def uploads(db: Db, user: Partner, rta: str | None = None, limit: int = 200):
    q = select(RtaUpload).where(RtaUpload.firm_id == user.firm_id)
    if rta:
        q = q.where(RtaUpload.rta == which_rta(rta))
    rows = list(db.scalars(q.order_by(RtaUpload.uploaded_at.desc(), RtaUpload.id.desc()).limit(min(max(limit, 1), 1000))))
    return rows_for(db, rows)


@router.get("/uploads/{upload_id}")
def upload_detail(upload_id: int, db: Db, user: Partner):
    u = mine(db, user, upload_id)
    row = rows_for(db, [u])[0]
    link = db.get(RtaUploadFile, u.id)
    result = (link.result if link else None) or {}
    stored = db.get(StoredFile, link.stored_file_id) if link and link.stored_file_id else None
    reconciliation = result.get("reconciliation") or []
    return {
        **row,
        "log": [e for e in (u.log or []) if e.get("level") != "meta"],
        "tables": result.get("tables") or [],
        "skipped_files": result.get("skipped") or [],
        "quarantined_rows": result.get("quarantined") or [],
        "unmatched_schemes": result.get("unmatched") or [],
        "reconciliation": reconciliation,
        "mismatches": sum(1 for r in reconciliation if r.get("status") == "mismatch"),
        "date_order_basis": result.get("date_order_basis"),
        "passwords_used": result.get("passwords_used") or [],
        "needs_password": bool(result.get("needs_password")),
        "error": result.get("error"),
        "reprocess_of": result.get("reprocess_of"),
        "nav_history_job": result.get("nav_history_job"),
        "brokerage_job": result.get("brokerage_job"),
        "file": {"id": stored.id, "name": stored.original_name, "size": stored.size, "content_type": stored.content_type,
                 "kept": stored.deleted_at is None and stored.purged_at is None} if stored and stored.firm_id == user.firm_id else None,
    }


@router.get("/uploads/{upload_id}/rows")
def upload_rows(upload_id: int, db: Db, user: Partner, limit: int = 500):
    """The transactions this upload wrote, reversals and retired opening balances labelled."""
    u = mine(db, user, upload_id)
    q = (select(Transaction, Client.name, Folio.folio_no, Scheme.name)
         .join(Client, Client.id == Transaction.client_id).join(Folio, Folio.id == Transaction.folio_id)
         .join(Scheme, Scheme.id == Transaction.scheme_id)
         .where(Transaction.firm_id == user.firm_id, Transaction.upload_id == u.id)
         .order_by(Transaction.date, Transaction.id).limit(min(max(limit, 1), 2000)))
    out = []
    for t, client, folio_no, scheme in db.execute(q):
        label = TYPE_LABELS.get(t.type) or ("Opening balance" if t.raw_type == "OPEN" else t.type.replace("_", " ").capitalize())
        out.append({"id": t.id, "date": t.date, "client_id": t.client_id, "client": client, "folio_no": folio_no,
                    "scheme": scheme, "type": t.type, "type_label": label, "raw_type": t.raw_type, "status": t.rta_status,
                    "units": float(t.units), "amount": float(t.amount), "nav": float(t.nav),
                    "counts": t.rta_status in (None, "ok")})
    return out


@router.post("/uploads/{upload_id}/reprocess")
def reprocess(upload_id: int, db: Db, user: Partner):
    mine(db, user, upload_id)
    try:
        new, job = pipeline.reprocess(db, user.firm_id, upload_id, user.id)
    except pipeline.IntakeError as e:
        raise refused(e) from None
    db.commit()
    return {"upload_id": new.id, "job_id": job.id}


@router.delete("/uploads/{upload_id}")
def delete_upload(upload_id: int, db: Db, user: Partner):
    mine(db, user, upload_id)
    try:
        out = pipeline.delete_upload(db, user.firm_id, upload_id)
    except pipeline.IntakeError as e:
        raise refused(e) from None
    db.commit()
    return out


# ---------------------------------------------------------------- summary

@router.get("/summary")
def summary(db: Db, user: Partner):
    firm = RtaUpload.firm_id == user.firm_id
    files, imported, duplicates, errors = db.execute(
        select(func.count(), func.coalesce(func.sum(RtaUpload.imported), 0), func.coalesce(func.sum(RtaUpload.duplicates), 0),
               func.coalesce(func.sum(RtaUpload.errors), 0)).where(firm)
    ).one()
    by_status = dict(db.execute(select(RtaUpload.status, func.count()).where(firm).group_by(RtaUpload.status)).all())
    quarantined = db.scalar(select(func.coalesce(func.sum(RtaUploadFile.quarantined_count), 0))
                            .where(RtaUploadFile.firm_id == user.firm_id)) or 0
    per_rta, last = {}, {}
    for rta in RTAS:
        latest = db.scalar(select(RtaUpload).where(firm, RtaUpload.rta == rta)
                           .order_by(RtaUpload.uploaded_at.desc(), RtaUpload.id.desc()).limit(1))
        row = rows_for(db, [latest])[0] if latest else None
        last[rta] = row
        n_files, last_ok = db.execute(select(func.count(), func.max(RtaUpload.uploaded_at)).where(
            firm, RtaUpload.rta == rta, RtaUpload.status.in_(pipeline.DONE))).one()
        txns, last_txn = db.execute(
            select(func.count(Transaction.id), func.max(Transaction.date))
            .join(RtaUpload, RtaUpload.id == Transaction.upload_id)
            .where(Transaction.firm_id == user.firm_id, RtaUpload.firm_id == user.firm_id, RtaUpload.rta == rta)).one()
        per_rta[rta] = {
            "last_file_at": latest.uploaded_at if latest else None, "last_file": row,
            "last_imported_at": last_ok, "files": n_files, "transactions": txns, "last_transaction_date": last_txn,
        }
    by_source = dict(db.execute(
        select(Transaction.source, func.count()).where(Transaction.firm_id == user.firm_id).group_by(Transaction.source)
    ).all())
    imported_at = [v["last_imported_at"] for v in per_rta.values() if v["last_imported_at"]]
    nav = nav_check(db)
    return {
        "files": files, "rows_imported": int(imported), "duplicates": int(duplicates), "errors": int(errors),
        "quarantined": int(quarantined), "by_status": by_status,
        "waiting": by_status.get("queued", 0) + by_status.get("processing", 0),
        "last_import_at": max(imported_at) if imported_at else None,
        "rtas": per_rta, "last_upload": last, "transactions_by_source": by_source,
        "latest_nav_date": nav["data"].get("latest_nav_date"), "nav_stale": nav["stale"],
    }


# ---------------------------------------------------------------- sample files

@router.get("/sample/{rta}")
def sample(rta: str, db: Db, user: Partner):
    """A small synthetic file in the registrar's layout, made from this firm's folios, with fresh transaction numbers."""
    name, text = sample_file(db, user.firm_id, which_rta(rta))
    return Response(text, media_type="text/csv", headers={"Content-Disposition": f'attachment; filename="{name}"'})


# ---------------------------------------------------------------- passwords

class PasswordIn(BaseModel):
    rta: str = "ANY"
    label: str = Field(min_length=1, max_length=80)
    password: str = Field(min_length=1, max_length=200)

    @field_validator("rta")
    @classmethod
    def known_rta(cls, v: str) -> str:
        v = v.strip().upper()
        v = "KFINTECH" if v in ("KFIN", "KARVY") else v
        if v not in PASSWORD_RTAS:
            raise ValueError("CAMS, KFINTECH or ANY")
        return v

    @field_validator("label")
    @classmethod
    def plain_label(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("Give the password a name")
        return v


def password_row(p: RtaPassword, by: str | None = None) -> dict:
    # never the password itself: only its last two characters
    return {"id": p.id, "rta": p.rta, "label": p.label, "hint": p.hint, "created_at": p.created_at, "created_by": by,
            "last_used_at": p.last_used_at}


def my_password(db, user: User, password_id: int) -> RtaPassword:
    p = db.get(RtaPassword, password_id)
    if p is None or p.firm_id != user.firm_id:
        raise HTTPException(404, "Password not found")
    return p


@router.get("/passwords")
def passwords(db: Db, user: Partner):
    rows = list(db.scalars(select(RtaPassword).where(RtaPassword.firm_id == user.firm_id).order_by(RtaPassword.id.desc())))
    ids = {p.created_by for p in rows if p.created_by}
    names = dict(db.execute(select(User.id, User.name).where(User.id.in_(ids))).all()) if ids else {}
    return [password_row(p, names.get(p.created_by)) for p in rows]


@router.post("/passwords", status_code=201)
def add_password(body: PasswordIn, db: Db, user: Partner):
    count = db.scalar(select(func.count()).select_from(RtaPassword).where(RtaPassword.firm_id == user.firm_id))
    if count >= 50:
        raise HTTPException(400, "A firm can keep at most 50 passwords. Delete ones no longer used.")
    p = RtaPassword(firm_id=user.firm_id, rta=body.rta, label=body.label, secret=body.password, hint=body.password[-2:],
                    created_by=user.id)
    db.add(p)
    db.commit()
    return password_row(p, user.name)


@router.delete("/passwords/{password_id}")
def delete_password(password_id: int, db: Db, user: Partner):
    db.delete(my_password(db, user, password_id))
    db.commit()
    return {"deleted": True}


@router.post("/passwords/{password_id}/test", max_body_size=MAX_FILE + 64 * 1024)
def test_password(
    password_id: int,
    db: Db,
    user: Partner,
    file: Annotated[UploadFile | None, File()] = None,
    upload_id: Annotated[int | None, Form()] = None,
):
    """Does this saved password open a file? Give the file, or an upload of this firm whose file is kept."""
    p = my_password(db, user, password_id)
    if file is not None:
        data, name = file.file.read(MAX_FILE + 1), file.filename or "file"
        if len(data) > MAX_FILE:
            raise HTTPException(413, f"The file is larger than {MAX_FILE // MB} MB")
    elif upload_id is not None:
        u = mine(db, user, upload_id)
        link = db.get(RtaUploadFile, u.id)
        try:
            stored = pipeline.stored_file_of(db, user.firm_id, link.stored_file_id if link else None)
            data, name = read_bytes(stored), stored.original_name
        except (pipeline.IntakeError, NotStored):
            raise HTTPException(404, "The file of this upload is not kept") from None
    else:
        raise HTTPException(400, "Choose a file to test the password against")
    return pipeline.try_password(p.secret, data, name)
