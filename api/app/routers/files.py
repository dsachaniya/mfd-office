"""A firm's kept files: upload, list, download through a short-lived link, delete.

Every read goes through `visible_file`, so another firm's file (or, for an investor, another
family's) is a plain 404. A download is two steps: `GET /files/{id}/link` (or `/download` without
a token, which redirects) makes a link valid for a few minutes, bound to the file and the signed-in
user; on S3 the link is a presigned URL, on local disk it comes back here with `?token=`.
Making a link is a download, so an office login needs Export on the file kind's menu
(`filestore.check_may_open`); a token made by the document vault's link was checked there. Export ZIPs
are never served here (only through /api/data/exports), and a support session gets no links at all.

Every /api/files path also passes the PermissionGate as the Clients menu (access.MENUS maps the whole prefix
there), before the per-kind checks here run: listing or reading needs Clients view, uploading Clients
"Add and edit" and deleting Clients delete, on top of the kind's own menu (`filestore.kind_menu`). So a
custom role with RTA files rights but no Clients view cannot open registrar files here; it reaches them
through the RTA pages instead. An upload also needs "Add and edit" on its kind's menu (a registrar file:
RTA files; a logo: Settings), so nobody learns of a file of a kind their role cannot see, and a delete
needs Delete on it.

An upload's body is capped before it is read (`UPLOAD_BODY_LIMIT`, counted as it streams in, so a
missing or false Content-Length does not help); the reverse proxy should refuse larger bodies too.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, File, Form, HTTPException, Query, Request, Response, UploadFile
from fastapi.responses import RedirectResponse, StreamingResponse
from sqlalchemy import select

from ..deps import CurrentUser, Db, Partner, get_client
from ..integrations.filestore import (
    INVESTOR_KINDS, SIZE_CAPS, FileRejected, check_download_token, check_may_open, download_token, duplicate_groups,
    is_office, kind_menu, no_direct_links_in_support, save_file, served_type, soft_delete, visible_file, visible_query,
)
from ..integrations.storage import NotStored, content_disposition, get_storage, storage_settings
from ..model_parts.files import FILE_KINDS, StoredFile
from ..models import User
from ..services import access

router = APIRouter(prefix="/files", tags=["files"])

# what a person may upload by hand; exports, invoices and inbound mail are made by the system
OFFICE_UPLOADS = ("rta_raw", "cas_pdf", "logo", "document")
INVESTOR_UPLOADS = ("cas_pdf", "document")
# Kinds an upload may tie to one client; the rest (a registrar file, a logo) belong to the firm.
CLIENT_UPLOADS = INVESTOR_KINDS
# The largest file anyone may upload plus room for the multipart wrapping, checked as the body
# streams in, before it is spooled to disk.
MULTIPART_ROOM = 64 * 1024
UPLOAD_BODY_LIMIT = max(SIZE_CAPS[k] for k in OFFICE_UPLOADS + INVESTOR_UPLOADS) + MULTIPART_ROOM


def file_row(f: StoredFile, by: str | None = None) -> dict:
    return {
        "id": f.id, "kind": f.kind, "original_name": f.original_name, "content_type": f.content_type, "size": f.size,
        "sha256": f.sha256, "source": f.source, "client_id": f.client_id, "created_by": f.created_by,
        "created_by_name": by, "created_at": f.created_at, "retention_until": f.retention_until,
    }


@router.post("", status_code=201, max_body_size=UPLOAD_BODY_LIMIT)
def upload(
    db: Db,
    user: CurrentUser,
    response: Response,
    kind: Annotated[str, Form()],
    file: Annotated[UploadFile, File()],
    client_id: Annotated[int | None, Form()] = None,
):
    allowed = OFFICE_UPLOADS if is_office(user) else INVESTOR_UPLOADS if user.role == "client" else ()
    if kind not in allowed:
        raise HTTPException(400, "This kind of file cannot be uploaded here")
    if is_office(user):
        menu = kind_menu(kind)
        if not access.can(db, user, menu, "edit"):
            raise HTTPException(403, access.refusal(menu, "edit"))
    if client_id is not None and kind not in CLIENT_UPLOADS:
        raise HTTPException(400, "Only a CAS statement or a document can be tied to a client")
    if user.role == "client" and client_id is None:
        client_id = user.client_id
    if client_id is not None:
        client_id = get_client(db, user, client_id).id
    cap = SIZE_CAPS[kind]
    data = file.file.read(cap + 1)
    try:
        saved = save_file(
            db, firm_id=user.firm_id, kind=kind, data=data, original_name=file.filename, source="upload",
            created_by=user.id, client_id=client_id,
        )
    except FileRejected as e:
        raise HTTPException(e.status, str(e)) from None
    db.commit()
    if not saved.created:
        response.status_code = 200
    return {
        "file": file_row(saved.file),
        "duplicate": saved.duplicate,
        "duplicate_of": saved.duplicate_of.id if saved.duplicate_of else None,
        "message": (
            f"The same file was already uploaded as {saved.duplicate_of.original_name}." if saved.duplicate else None
        ),
    }


@router.get("")
def list_files(
    db: Db,
    user: CurrentUser,
    kind: Annotated[str | None, Query()] = None,
    client_id: Annotated[int | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=1000)] = 200,
):
    q = visible_query(db, user)
    if kind:
        if kind not in FILE_KINDS:
            raise HTTPException(400, "Unknown file kind")
        q = q.where(StoredFile.kind == kind)
    if client_id is not None:
        q = q.where(StoredFile.client_id == get_client(db, user, client_id).id)
    rows = list(db.scalars(q.order_by(StoredFile.created_at.desc(), StoredFile.id.desc()).limit(limit)))
    ids = {f.created_by for f in rows if f.created_by}
    names = dict(db.execute(select(User.id, User.name).where(User.id.in_(ids))).all()) if ids else {}
    return [file_row(f, names.get(f.created_by)) for f in rows]


@router.get("/duplicates")
def duplicates(db: Db, user: Partner):
    return duplicate_groups(db, user.firm_id)


@router.get("/{file_id}")
def one(file_id: int, db: Db, user: CurrentUser):
    return file_row(visible_file(db, user, file_id))


def _link(f: StoredFile, user: User) -> tuple[str, object]:
    seconds = storage_settings().download_link_seconds
    token, expires = download_token(f, user, seconds)
    url = get_storage(f.backend).signed_url(
        f.storage_key, filename=f.original_name, content_type=served_type(f.content_type), expires_in=seconds
    )
    return url or f"/api/files/{f.id}/download?token={token}", expires


@router.get("/{file_id}/link")
def link(file_id: int, request: Request, db: Db, user: CurrentUser):
    no_direct_links_in_support(request)
    f = visible_file(db, user, file_id)
    check_may_open(db, user, f)
    url, expires = _link(f, user)
    return {"url": url, "expires_at": expires}


@router.get("/{file_id}/download")
def download(file_id: int, request: Request, db: Db, user: CurrentUser, token: Annotated[str | None, Query()] = None):
    f = visible_file(db, user, file_id)
    if token is None:
        no_direct_links_in_support(request)
        check_may_open(db, user, f)
        url, _ = _link(f, user)
        return RedirectResponse(url, status_code=307, headers={"Cache-Control": "no-store"})
    if not check_download_token(token, f, user):
        raise HTTPException(403, "This download link has expired. Open the file again.")
    try:
        body = get_storage(f.backend).stream(f.storage_key)
    except NotStored:
        raise HTTPException(410, "This file is no longer kept") from None
    return StreamingResponse(
        body,
        media_type=served_type(f.content_type),
        headers={
            "Content-Disposition": content_disposition(f.original_name),
            "Content-Length": str(f.size),
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; sandbox",
            "Cache-Control": "private, no-store",
        },
    )


@router.delete("/{file_id}", status_code=204)
def remove(file_id: int, db: Db, user: CurrentUser):
    f = visible_file(db, user, file_id)
    if not is_office(user) and f.created_by != user.id:
        raise HTTPException(403, "Only the firm's team can delete this file")
    if is_office(user):
        menu = kind_menu(f.kind)
        if not access.can(db, user, menu, "delete"):
            raise HTTPException(403, access.refusal(menu, "delete"))
    soft_delete(db, f)
    db.commit()
    return Response(status_code=204)
