"""The client document vault: KYC papers, policies, property papers and statements per client.

    GET    /documents/limits                 size and type limits, categories (for the upload form)
    GET    /documents?client_id=&family_id=  the documents the caller may see (an investor: shared or their own)
    POST   /documents                        upload one (multipart: client_id, category, title, expires_on,
                                             shared_with_investor, file)
    GET    /documents/expiring?within_days=  the expiry reminder list, expired ones first
    GET    /documents/{id}                   one document
    PATCH  /documents/{id}                   title, category, expiry date; sharing (office only)
    DELETE /documents/{id}                   delete (the office, or the investor who uploaded it)
    GET    /documents/{id}/link              a short-lived download link (none in a support session: on S3 it is a
                                             presigned URL, whose PANs the API could not mask)

Every read goes through `services.documents.visible_query`, so another firm's document, or one the
office has not shared, is a plain 404. The body of an upload is capped before it is read.
"""

from __future__ import annotations

from datetime import date
from typing import Annotated

from fastapi import APIRouter, File, Form, HTTPException, Query, Request, Response, UploadFile
from pydantic import BaseModel, Field

from .. import audit
from ..deps import ClientScope, CurrentUser, Db, get_client
from ..integrations.filestore import FileRejected, no_direct_links_in_support
from ..services import access
from ..services import documents as vault

router = APIRouter(prefix="/documents", tags=["documents"])

# the multipart wrapping and the other form fields around the file
MULTIPART_ROOM = 64 * 1024
UPLOAD_BODY_LIMIT = vault.max_bytes() + MULTIPART_ROOM
AUDIT_FIELDS = ("client_id", "category", "title", "expires_on", "shared_with_investor", "stored_file_id", "source")


def _who(user) -> None:
    if user.firm_id is None or user.role not in (*access.OFFICE_ROLES, "client"):
        raise HTTPException(404, "Document not found")


@router.get("/limits")
def limits(user: CurrentUser):
    return vault.limits()


@router.get("")
def list_documents(
    db: Db,
    user: CurrentUser,
    scope: ClientScope,
    category: Annotated[str | None, Query()] = None,
):
    _who(user)
    return [vault.row_json(r, user) for r in vault.list_documents(db, user, client_ids=scope.client_ids, category=category)]


@router.get("/expiring")
def expiring(
    db: Db,
    user: CurrentUser,
    scope: ClientScope,
    within_days: Annotated[int | None, Query(ge=0, le=366)] = None,
):
    _who(user)
    days = vault.vault_settings().reminder_days if within_days is None else within_days
    rows = vault.expiring(db, user, within_days=days, client_ids=scope.client_ids, arn_id=scope.arn_id)
    return {"within_days": days, "today": vault.today().isoformat(), "documents": [vault.row_json(r, user) for r in rows]}


@router.post("", status_code=201, max_body_size=UPLOAD_BODY_LIMIT)
def upload(
    request: Request,
    db: Db,
    user: CurrentUser,
    file: Annotated[UploadFile, File()],
    category: Annotated[str, Form()] = "other",
    client_id: Annotated[int | None, Form()] = None,
    title: Annotated[str | None, Form(max_length=400)] = None,
    expires_on: Annotated[date | None, Form()] = None,
    shared_with_investor: Annotated[bool, Form()] = False,
):
    _who(user)
    if client_id is None:
        if user.role != "client" or user.client_id is None:
            raise HTTPException(400, "Pick the client this document belongs to")
        client_id = user.client_id
    client = get_client(db, user, client_id)
    cap = vault.max_bytes()
    data = file.file.read(cap + 1)
    try:
        doc = vault.create(
            db, user, client, data=data, filename=file.filename, category=category, title=title,
            expires_on=expires_on, shared_with_investor=shared_with_investor,
        )
    except FileRejected as e:
        db.rollback()
        raise HTTPException(e.status, str(e)) from None
    audit.record(db, request, "document.upload", "document", doc.id, None, audit.snapshot(doc, *AUDIT_FIELDS))
    db.commit()
    return vault.row_json(vault.one(db, user, doc.id), user)


@router.get("/{document_id}")
def one(document_id: int, db: Db, user: CurrentUser):
    return vault.row_json(vault.one(db, user, document_id), user)


class DocumentChange(BaseModel):
    title: str | None = Field(default=None, max_length=400)
    category: str | None = None
    expires_on: date | None = None
    shared_with_investor: bool | None = None


@router.patch("/{document_id}")
def change(document_id: int, body: DocumentChange, request: Request, db: Db, user: CurrentUser):
    doc = vault.visible_document(db, user, document_id)
    if not vault.can_change(user, doc):
        raise HTTPException(403, "Only the firm's team can change this document")
    changes = body.model_dump(exclude_unset=True)
    # a null clears the expiry date; on the other fields it means "leave it"
    changes = {k: v for k, v in changes.items() if v is not None or k == "expires_on"}
    before = audit.snapshot(doc, *AUDIT_FIELDS)
    vault.update(user, doc, changes)
    db.flush()
    audit.record(db, request, "document.update", "document", doc.id, before, audit.snapshot(doc, *AUDIT_FIELDS))
    db.commit()
    return vault.row_json(vault.one(db, user, doc.id), user)


@router.delete("/{document_id}", status_code=204)
def remove(document_id: int, request: Request, db: Db, user: CurrentUser):
    doc = vault.visible_document(db, user, document_id)
    if not vault.can_change(user, doc):
        raise HTTPException(403, "Only the firm's team can delete this document")
    before = audit.snapshot(doc, *AUDIT_FIELDS)
    doc_id = doc.id
    vault.remove(db, user, doc)
    audit.record(db, request, "document.delete", "document", doc_id, before, None)
    db.commit()
    return Response(status_code=204)


@router.get("/{document_id}/link")
def link(document_id: int, request: Request, db: Db, user: CurrentUser):
    no_direct_links_in_support(request)
    r = vault.one(db, user, document_id)
    url, expires = vault.download_link(r.doc, r.file, user)
    return {"url": url, "expires_at": expires}
