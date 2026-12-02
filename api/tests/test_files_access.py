"""Who may open which kept file through /api/files, and what a support session may never get.

Database work runs in one transaction that is rolled back and files go to a temporary folder, so nothing
here is kept."""

from __future__ import annotations

import io
import secrets
import zipfile
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import crypto_fields
from app.config import settings
from app.db import engine, get_db
from app.integrations import filestore, storage
from app.integrations.storage import LocalDisk
from app.main import app
from app.model_parts.data_requests import DataExport
from app.model_parts.hierarchy import AccessRole, TeamProfile
from app.models import User
from app.security import hash_password
from app.services import access, data_export

PDF = b"%PDF-1.7\n1 0 obj << /Type /Catalog >> endobj\ntrailer\n%%EOF\n"
CSV = b"folio,scheme,units\n123,Some Fund,10.5\n"
SIGNED = "https://bucket.s3.ap-south-1.amazonaws.com/k?X-Amz-Credential=a&X-Amz-Signature=b"


def zip_bytes() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("manifest.json", '{"bank_accounts": 3}')
    return buf.getvalue()


@pytest.fixture
def sandbox():
    connection = engine.connect()
    outer = connection.begin()
    session = Session(bind=connection, join_transaction_mode="create_savepoint", expire_on_commit=False)

    def override():
        yield session

    app.dependency_overrides[get_db] = override
    yield session
    app.dependency_overrides.pop(get_db, None)
    session.close()
    outer.rollback()
    connection.close()


class Presigning(LocalDisk):
    """Local disk that answers a presigned URL, as S3 does."""

    def signed_url(self, key: str, *, filename: str, content_type: str, expires_in: int) -> str | None:
        return SIGNED


@pytest.fixture
def disk(tmp_path):
    store = LocalDisk(tmp_path / "files")
    storage.use_storage(store)
    yield store
    storage.use_storage(None)


@pytest.fixture
def s3ish(tmp_path):
    store = Presigning(tmp_path / "files")
    storage.use_storage(store)
    yield store
    storage.use_storage(None)


def sign_in(email: str, password: str) -> TestClient:
    client = TestClient(app)
    r = client.post("/api/auth/login", json={"email": email, "password": password})
    assert r.status_code == 200, r.text
    return client


@pytest.fixture
def partner_user(sandbox) -> User:
    return sandbox.scalar(select(User).where(User.email == settings.seed_partner_email))


@pytest.fixture
def office(sandbox) -> TestClient:
    return sign_in(settings.seed_partner_email, settings.seed_password)


def team_login(sandbox, firm_id: int, perms: dict | None) -> tuple[TestClient, User]:
    """A staff login of the demo firm: the built-in preset (perms None) or a custom role with `perms`."""
    password = secrets.token_urlsafe(12)
    user = User(firm_id=firm_id, email=f"files-access-{secrets.token_hex(4)}@demo.test", name="Files Staff", role="staff",
                password_hash=hash_password(password))
    sandbox.add(user)
    sandbox.flush()
    if perms is not None:
        role = AccessRole(firm_id=firm_id, name=f"Files test {secrets.token_hex(3)}", perms=access.clean_perms(perms))
        sandbox.add(role)
        sandbox.flush()
        sandbox.add(TeamProfile(user_id=user.id, firm_id=firm_id, access_role_id=role.id))
        sandbox.flush()
    return sign_in(user.email, password), user


def keep(sandbox, firm_id: int, kind: str, data: bytes, name: str, by: int | None = None):
    saved = filestore.save_file(sandbox, firm_id=firm_id, kind=kind, data=data, original_name=name, source="system",
                                created_by=by)
    sandbox.flush()
    return saved.file


# ---------------------------------------------------------------- exports are never served here

def test_firm_export_zip_is_not_served_through_files(sandbox, disk, office, partner_user):
    """A partner's firm export ZIP: the default staff preset (every right) and a Clients view-only role
    get a 404 on every /api/files route, and so does the partner (the ZIP has its own route)."""
    f = keep(sandbox, partner_user.firm_id, "export", zip_bytes(), "firm-export.zip", partner_user.id)
    staff, _ = team_login(sandbox, partner_user.firm_id, None)
    viewer, _ = team_login(sandbox, partner_user.firm_id, {"clients": ["view"]})
    for who in (staff, viewer, office):
        assert all(x["id"] != f.id for x in who.get("/api/files").json())
        assert who.get("/api/files", params={"kind": "export"}).json() == []
        for path in (f"/api/files/{f.id}", f"/api/files/{f.id}/link", f"/api/files/{f.id}/download"):
            assert who.get(path).status_code == 404, path
        assert who.delete(f"/api/files/{f.id}").status_code == 404


# ---------------------------------------------------------------- rights per kind

def test_opening_a_file_needs_the_export_right(sandbox, disk, office, partner_user):
    f = keep(sandbox, partner_user.firm_id, "cas_pdf", PDF, "statement.pdf", partner_user.id)
    viewer, viewer_user = team_login(sandbox, partner_user.firm_id, {"clients": ["view"]})
    # it is listed and described, but a link or a direct download is an export
    assert any(x["id"] == f.id for x in viewer.get("/api/files").json())
    assert viewer.get(f"/api/files/{f.id}").status_code == 200
    for path in (f"/api/files/{f.id}/link", f"/api/files/{f.id}/download"):
        r = viewer.get(path, follow_redirects=False)
        assert r.status_code == 403 and "export from Clients" in r.json()["detail"], path

    # a token the document vault (or a permitted link) made is still honoured: it was checked when made
    token, _ = filestore.download_token(f, viewer_user)
    got = viewer.get(f"/api/files/{f.id}/download", params={"token": token})
    assert got.status_code == 200 and got.content == PDF

    exporter, _ = team_login(sandbox, partner_user.firm_id, {"clients": ["view", "export"]})
    link = exporter.get(f"/api/files/{f.id}/link")
    assert link.status_code == 200, link.text
    assert exporter.get(link.json()["url"]).content == PDF
    assert office.get(f"/api/files/{f.id}/link").status_code == 200


def test_registrar_files_need_the_rta_rights(sandbox, disk, office, partner_user):
    raw = keep(sandbox, partner_user.firm_id, "rta_raw", CSV, "cams-wbr2.csv", partner_user.id)
    clients_only, _ = team_login(sandbox, partner_user.firm_id, {"clients": ["view", "export"]})
    assert all(x["id"] != raw.id for x in clients_only.get("/api/files").json())
    for path in (f"/api/files/{raw.id}", f"/api/files/{raw.id}/link", f"/api/files/{raw.id}/download"):
        assert clients_only.get(path).status_code == 404, path

    rta_view, _ = team_login(sandbox, partner_user.firm_id, {"clients": ["view", "export"], "rta": ["view"]})
    assert any(x["id"] == raw.id for x in rta_view.get("/api/files", params={"kind": "rta_raw"}).json())
    r = rta_view.get(f"/api/files/{raw.id}/link")
    assert r.status_code == 403 and "export from RTA files" in r.json()["detail"]

    rta_export, _ = team_login(sandbox, partner_user.firm_id, {"clients": ["view"], "rta": ["view", "export"]})
    link = rta_export.get(f"/api/files/{raw.id}/link")
    assert link.status_code == 200 and rta_export.get(link.json()["url"]).content == CSV
    assert office.get(f"/api/files/{raw.id}/link").status_code == 200


# ---------------------------------------------------------------- support sessions get no direct links

@pytest.fixture
def support(monkeypatch):
    """Every request reads as a support session (an owner acting as the signed-in login)."""
    monkeypatch.setattr(filestore, "in_support_session", lambda request: True)


def test_document_link_is_refused_in_a_support_session(sandbox, s3ish, office, partner_user, monkeypatch):
    client_id = sandbox.scalar(select(User.client_id).where(User.email == settings.seed_client_email))
    up = office.post("/api/documents", data={"client_id": str(client_id), "category": "kyc"},
                     files={"file": ("pan.pdf", PDF + secrets.token_hex(4).encode(), "application/octet-stream")})
    assert up.status_code == 201, up.text
    doc_id = up.json()["id"]
    assert office.get(f"/api/documents/{doc_id}/link").json()["url"] == SIGNED  # outside support: the S3 link

    monkeypatch.setattr(filestore, "in_support_session", lambda request: True)
    r = office.get(f"/api/documents/{doc_id}/link")
    assert r.status_code == 403 and r.json()["detail"] == crypto_fields.NOT_IN_SUPPORT and SIGNED not in r.text


def test_export_link_and_download_are_refused_in_a_support_session(sandbox, s3ish, office, partner_user, monkeypatch):
    f = keep(sandbox, partner_user.firm_id, "export", zip_bytes(), "firm-export.zip", partner_user.id)
    row = DataExport(firm_id=partner_user.firm_id, scope="firm", requested_by=partner_user.id, status="ready",
                     stored_file_id=f.id, expires_at=datetime.now(UTC) + timedelta(days=1))
    sandbox.add(row)
    sandbox.flush()
    token = data_export.export_token(row, partner_user.id)
    download = f"/api/data/exports/{row.id}/download"
    assert office.get(f"/api/data/exports/{row.id}/link").status_code == 200
    r = office.get(download, params={"token": token}, follow_redirects=False)
    assert r.status_code == 307 and r.headers["location"] == SIGNED  # outside support: off to S3

    monkeypatch.setattr(filestore, "in_support_session", lambda request: True)
    for path, params in ((f"/api/data/exports/{row.id}/link", None), (download, {"token": token})):
        r = office.get(path, params=params, follow_redirects=False)
        assert r.status_code == 403 and r.json()["detail"] == crypto_fields.NOT_IN_SUPPORT, path
        assert "location" not in r.headers


def test_file_link_is_refused_in_a_support_session(sandbox, s3ish, office, partner_user, support):
    f = keep(sandbox, partner_user.firm_id, "cas_pdf", PDF, "statement.pdf", partner_user.id)
    for path in (f"/api/files/{f.id}/link", f"/api/files/{f.id}/download"):
        r = office.get(path, follow_redirects=False)
        assert r.status_code == 403 and r.json()["detail"] == crypto_fields.NOT_IN_SUPPORT, path


# ---------------------------------------------------------------- uploads and deletes follow the kind's menu

def test_uploading_a_kind_needs_edit_on_that_kinds_menu(sandbox, disk, office, partner_user):
    """Clients 'Add and edit' passes the gate, but a registrar file needs RTA files edit and a logo Settings edit,
    so a role without them never hears of an earlier file of a kind it cannot see (the duplicate's name)."""
    data = CSV + secrets.token_hex(6).encode()
    raw = keep(sandbox, partner_user.firm_id, "rta_raw", data, "hidden-cams.csv", partner_user.id)
    clients_edit, _ = team_login(sandbox, partner_user.firm_id, {"clients": ["view", "edit"]})
    r = clients_edit.post("/api/files", data={"kind": "rta_raw"}, files={"file": ("again.csv", data, "text/csv")})
    assert r.status_code == 403 and "RTA files" in r.json()["detail"], r.text
    assert "hidden-cams.csv" not in r.text and str(raw.id) not in r.text
    r = clients_edit.post("/api/files", data={"kind": "logo"}, files={"file": ("logo.png", b"\x89PNG", "image/png")})
    assert r.status_code == 403 and "Settings" in r.json()["detail"], r.text
    # a kind under Clients still uploads
    pdf = PDF + secrets.token_hex(6).encode()
    r = clients_edit.post("/api/files", data={"kind": "cas_pdf"}, files={"file": ("cas.pdf", pdf, "application/pdf")})
    assert r.status_code == 201, r.text

    rta_edit, _ = team_login(sandbox, partner_user.firm_id, {"clients": ["view", "edit"], "rta": ["view", "edit"]})
    r = rta_edit.post("/api/files", data={"kind": "rta_raw"}, files={"file": ("again.csv", data, "text/csv")})
    assert r.status_code == 200 and r.json()["duplicate_of"] == raw.id, r.text


def test_deleting_a_kind_needs_delete_on_that_kinds_menu(sandbox, disk, office, partner_user):
    raw = keep(sandbox, partner_user.firm_id, "rta_raw", CSV + secrets.token_hex(6).encode(), "keep-me.csv",
               partner_user.id)
    clients_delete, _ = team_login(sandbox, partner_user.firm_id, {"clients": ["view", "delete"], "rta": ["view"]})
    r = clients_delete.delete(f"/api/files/{raw.id}")
    assert r.status_code == 403 and "RTA files" in r.json()["detail"], r.text
    rta_delete, _ = team_login(sandbox, partner_user.firm_id, {"clients": ["view", "delete"], "rta": ["view", "delete"]})
    assert rta_delete.delete(f"/api/files/{raw.id}").status_code == 204


def test_registrar_files_through_files_need_clients_view_too():
    """Documented in routers/files.py: the PermissionGate maps all of /api/files to Clients, so RTA rights alone
    are refused before the router's own per-kind check (the sandbox logins above are not seen by the gate,
    which reads its own session, so the gate's decision is checked directly)."""
    rta_only = access.GateInfo(rights={m: set() for m in access.MENU_KEYS} | {"rta": {"view", "export"}}, limited=False)
    for path in ("/api/files/1/link", "/api/files/1/download", "/api/files"):
        refused = access.gate_decision("GET", path, "", rta_only)
        assert refused is not None and refused["menu"] == "clients", path
    both = access.GateInfo(rights={m: set() for m in access.MENU_KEYS} | {"clients": {"view"}, "rta": {"view", "export"}},
                           limited=False)
    assert access.gate_decision("GET", "/api/files/1/link", "", both) is None
