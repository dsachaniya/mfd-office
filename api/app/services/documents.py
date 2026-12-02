"""The client document vault: who may see a document, what may be uploaded, and the expiry list.

- Bytes go in through `app.integrations.filestore.save_file` as a `stored_files` row of kind
  "document", tied to the client, so they are kept by the storage backend like every other file
  (S3 with server-side encryption in production, see deploy/env.prod.example), purged by the
  lifecycle job and erased with the client.
- The vault takes PDFs and images only (`ALLOWED_TYPES`, judged from the bytes) up to
  DOCUMENT_VAULT_MAX_MB (10 MB by default, never above the 20 MB every document is capped at).
- The office (partner, staff) sees every document of its firm. An investor sees documents about
  their own clients (themself, or their family when they are its head) that the office shared with
  them, and those they uploaded themself. Anything else, and anything of another firm, is a 404.
- `expiring` lists documents whose expiry date has passed or falls within the next N days: the
  reminder list for renewing a policy or redoing KYC.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from functools import lru_cache

from fastapi import HTTPException
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import ColumnElement, Select, and_, exists, func, not_, or_, select
from sqlalchemy.orm import Session

from ..deps import allowed_client_ids
from ..integrations import filestore
from ..integrations.filestore import JPEG, MB, PDF, PNG, WEBP, FileRejected
from ..integrations.storage import get_storage, storage_settings
from ..model_parts.documents import DOCUMENT_CATEGORIES, Document
from ..model_parts.files import StoredFile
from ..models import Client, User
from .access import OFFICE_ROLES

CATEGORY_LABELS = {
    "kyc": "KYC",
    "insurance": "Insurance",
    "property": "Property",
    "statement": "Statement",
    "other": "Other",
}
ALLOWED_TYPES = (PDF, PNG, JPEG, WEBP)
TYPE_LABELS = {PDF: "PDF", PNG: "PNG", JPEG: "JPEG", WEBP: "WebP"}
TITLE_MAX = 200


class VaultSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", env_prefix="DOCUMENT_VAULT_")

    max_mb: int = 10  # the largest document anyone may upload, in MB (at most 20)
    reminder_days: int = 60  # how far ahead the expiry list looks by default


@lru_cache(maxsize=1)
def vault_settings() -> VaultSettings:
    return VaultSettings()


def max_bytes() -> int:
    """The vault's size cap: DOCUMENT_VAULT_MAX_MB, kept between 1 MB and the store's own cap."""
    return max(1, min(vault_settings().max_mb, filestore.SIZE_CAPS["document"] // MB)) * MB


def is_office(user: User) -> bool:
    return user.role in OFFICE_ROLES


# ---------------------------------------------------------------- checks

def check_upload(data: bytes) -> str:
    """The sniffed type of an upload, or FileRejected (413 too large, 415 wrong type, 400 empty)."""
    if not data:
        raise FileRejected("The file is empty")
    cap = max_bytes()
    if len(data) > cap:
        raise FileRejected(f"A document can be at most {cap // MB} MB; this one is larger.", 413)
    ctype = filestore.sniff(data)
    if ctype not in ALLOWED_TYPES:
        raise FileRejected(
            f"A document must be a PDF or an image (PNG, JPEG or WebP); this file looks like {filestore.LABELS[ctype]}.",
            415,
        )
    return ctype


def clean_title(title: str | None, filename: str | None) -> str:
    """The title given, or the file's name without its extension."""
    text = " ".join((title or "").split())
    if not text:
        name = filestore.clean_name(filename, "Document")
        stem, dot, _ = name.rpartition(".")
        text = stem if dot and stem else name
    return text[:TITLE_MAX]


def check_category(category: str) -> str:
    value = (category or "").strip().lower()
    if value not in DOCUMENT_CATEGORIES:
        raise HTTPException(400, "Pick a category: KYC, insurance, property, statement or other")
    return value


# ---------------------------------------------------------------- who sees what

def _live_file() -> ColumnElement[bool]:
    return exists().where(
        StoredFile.id == Document.stored_file_id, StoredFile.deleted_at.is_(None), StoredFile.purged_at.is_(None)
    )


def visible_query(db: Session, user: User) -> Select:
    """Documents the caller may see, whose file is still kept."""
    if user.firm_id is None or user.role not in (*OFFICE_ROLES, "client"):
        return select(Document).where(False)
    q = select(Document).where(Document.firm_id == user.firm_id, _live_file())
    if is_office(user):
        return q
    allowed = allowed_client_ids(db, user) or []
    if not allowed:
        return q.where(False)
    return q.where(
        Document.client_id.in_(allowed),
        or_(Document.shared_with_investor.is_(True), Document.uploaded_by == user.id),
    )


def visible_document(db: Session, user: User, document_id: int) -> Document:
    doc = db.scalars(visible_query(db, user).where(Document.id == document_id)).first()
    if doc is None:
        raise HTTPException(404, "Document not found")
    return doc


def can_change(user: User, doc: Document) -> bool:
    """The office may change any document; an investor only one they uploaded."""
    return is_office(user) or (doc.source == "investor" and doc.uploaded_by == user.id)


def hidden_from_investor(user_id: int) -> ColumnElement[bool]:
    """For `filestore.visible_query`: true for a stored file that is a vault document the office has
    not shared and this investor did not upload, so GET /api/files does not show it to them either."""
    return exists().where(
        Document.stored_file_id == StoredFile.id,
        Document.shared_with_investor.is_(False),
        or_(Document.uploaded_by.is_(None), Document.uploaded_by != user_id),
    )


def investor_file_filter(user_id: int) -> ColumnElement[bool]:
    return not_(hidden_from_investor(user_id))


# ---------------------------------------------------------------- changes

def create(
    db: Session,
    user: User,
    client: Client,
    *,
    data: bytes,
    filename: str | None,
    category: str,
    title: str | None,
    expires_on: date | None,
    shared_with_investor: bool,
) -> Document:
    """Check and keep one document for `client` (already checked against the caller). The caller commits."""
    category = check_category(category)
    check_upload(data)
    digest = hashlib.sha256(data).hexdigest()
    same = visible_query(db, user).where(
        Document.client_id == client.id,
        exists().where(StoredFile.id == Document.stored_file_id, StoredFile.sha256 == digest),
    )
    earlier = db.scalars(same.order_by(Document.id)).first()
    if earlier is not None:
        raise FileRejected(f"This file is already in the vault as “{earlier.title}”.", 409)
    # Every document gets a file of its own ("keep"): reusing one stored by someone else (an office
    # upload through /api/files, or a document the caller may not see) would let the caller delete
    # it with the document, and would tell them it exists.
    saved = filestore.save_file(
        db, firm_id=client.firm_id, kind="document", data=data, original_name=filename, source="upload",
        created_by=user.id, client_id=client.id, retention_until=None, on_duplicate="keep",
    )
    office = is_office(user)
    doc = Document(
        firm_id=client.firm_id, client_id=client.id, category=category, title=clean_title(title, filename),
        stored_file_id=saved.file.id, expires_on=expires_on,
        # an investor's own upload is theirs to see; the office decides for its own
        shared_with_investor=bool(shared_with_investor) if office else True,
        source="office" if office else "investor", uploaded_by=user.id,
    )
    db.add(doc)
    db.flush()
    return doc


EDITABLE = ("title", "category", "expires_on", "shared_with_investor")


def update(user: User, doc: Document, changes: dict) -> None:
    """Apply the fields present in `changes`. Only the office may change sharing."""
    if "title" in changes:
        title = " ".join((changes["title"] or "").split())
        if not title:
            raise HTTPException(400, "Give the document a title")
        doc.title = title[:TITLE_MAX]
    if "category" in changes:
        doc.category = check_category(changes["category"])
    if "expires_on" in changes:
        doc.expires_on = changes["expires_on"]
    if "shared_with_investor" in changes:
        if not is_office(user):
            raise HTTPException(403, "Only the firm's team can change who sees a document")
        doc.shared_with_investor = bool(changes["shared_with_investor"])


def remove(db: Session, user: User, doc: Document) -> None:
    """Delete the document. Its file is soft-deleted too (bytes purged after the grace period), but
    only when no other document points at it and the caller could delete it through the files API
    (the office, or whoever stored it). The caller commits."""
    file = db.get(StoredFile, doc.stored_file_id)
    db.delete(doc)
    db.flush()
    if file is None or not (is_office(user) or file.created_by == user.id):
        return
    others = db.scalar(select(func.count()).select_from(Document).where(Document.stored_file_id == file.id))
    if not others:
        filestore.soft_delete(db, file)


def download_link(doc: Document, file: StoredFile, user: User) -> tuple[str, datetime]:
    """A short-lived link to the document's file: a presigned URL on S3, else the files router's
    token download (which checks the caller again)."""
    seconds = storage_settings().download_link_seconds
    token, expires = filestore.download_token(file, user, seconds)
    url = get_storage(file.backend).signed_url(
        file.storage_key, filename=file.original_name, content_type=filestore.served_type(file.content_type),
        expires_in=seconds,
    )
    return url or f"/api/files/{file.id}/download?token={token}", expires


# ---------------------------------------------------------------- reading

@dataclass
class Row:
    doc: Document
    file: StoredFile
    client_name: str
    uploader_name: str | None


def _rows(db: Session, q: Select) -> list[Row]:
    docs = list(db.scalars(q))
    if not docs:
        return []
    files = {f.id: f for f in db.scalars(select(StoredFile).where(StoredFile.id.in_({d.stored_file_id for d in docs})))}
    clients = dict(db.execute(select(Client.id, Client.name).where(Client.id.in_({d.client_id for d in docs}))).all())
    uploader_ids = {d.uploaded_by for d in docs if d.uploaded_by}
    users = dict(db.execute(select(User.id, User.name).where(User.id.in_(uploader_ids))).all()) if uploader_ids else {}
    return [
        Row(d, files[d.stored_file_id], clients.get(d.client_id, ""), users.get(d.uploaded_by))
        for d in docs if d.stored_file_id in files
    ]


def list_documents(
    db: Session, user: User, *, client_ids: list[int] | None = None, category: str | None = None
) -> list[Row]:
    q = visible_query(db, user)
    if client_ids is not None:
        q = q.where(Document.client_id.in_(client_ids))
    if category:
        q = q.where(Document.category == check_category(category))
    return _rows(db, q.order_by(Document.created_at.desc(), Document.id.desc()))


def one(db: Session, user: User, document_id: int) -> Row:
    rows = _rows(db, visible_query(db, user).where(Document.id == document_id))
    if not rows:
        raise HTTPException(404, "Document not found")
    return rows[0]


def today() -> date:
    """Today in India, where every expiry date is meant."""
    return (datetime.now(UTC) + timedelta(hours=5, minutes=30)).date()


def expiring(
    db: Session, user: User, *, within_days: int, client_ids: list[int] | None = None, arn_id: int | None = None,
    on: date | None = None,
) -> list[Row]:
    """Documents with an expiry date on or before `on` + `within_days`, expired ones included,
    soonest first."""
    on = on or today()
    q = visible_query(db, user).where(
        Document.expires_on.is_not(None), Document.expires_on <= on + timedelta(days=within_days)
    )
    if client_ids is not None:
        q = q.where(Document.client_id.in_(client_ids))
    if arn_id is not None:
        q = q.where(exists().where(and_(Client.id == Document.client_id, Client.arn_id == arn_id)))
    return _rows(db, q.order_by(Document.expires_on, Document.id))


def row_json(r: Row, user: User, on: date | None = None) -> dict:
    d, f = r.doc, r.file
    on = on or today()
    days_left = (d.expires_on - on).days if d.expires_on else None
    out = {
        "id": d.id,
        "client_id": d.client_id,
        "client_name": r.client_name,
        "category": d.category,
        "category_label": CATEGORY_LABELS.get(d.category, d.category),
        "title": d.title,
        "expires_on": d.expires_on.isoformat() if d.expires_on else None,
        "days_left": days_left,
        "expiry_state": None if days_left is None else "expired" if days_left < 0 else "due" if days_left <= vault_settings().reminder_days else "ok",
        "shared_with_investor": d.shared_with_investor,
        "source": d.source,
        "uploaded_by_name": r.uploader_name,
        "uploaded_by_me": d.uploaded_by == user.id,
        "created_at": d.created_at,
        "updated_at": d.updated_at,
        "file": {
            "id": f.id, "name": f.original_name, "content_type": f.content_type, "size": f.size,
            "type_label": TYPE_LABELS.get(f.content_type, "File"),
        },
        "can_change": can_change(user, d),
    }
    if not is_office(user):
        out.pop("uploaded_by_name")  # the investor sees who, in plain terms, through `source`
    return out


def limits() -> dict:
    return {
        "max_mb": max_bytes() // MB,
        "types": [TYPE_LABELS[t] for t in ALLOWED_TYPES],
        "accept": ".pdf,.png,.jpg,.jpeg,.webp,application/pdf,image/png,image/jpeg,image/webp",
        "categories": [{"value": c, "label": CATEGORY_LABELS[c]} for c in DOCUMENT_CATEGORIES],
        "reminder_days": vault_settings().reminder_days,
    }
