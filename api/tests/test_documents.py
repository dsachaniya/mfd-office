"""The client document vault. Database work runs in one transaction that is rolled back and files go to
a temporary folder, so nothing here is kept."""

from __future__ import annotations

import secrets
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import settings
from app.db import engine, get_db
from app.integrations import filestore, storage
from app.integrations.filestore import MB, FileRejected
from app.integrations.storage import LocalDisk
from app.main import app
from app.model_parts.documents import Document
from app.model_parts.files import StoredFile
from app.models import Client, Firm, User
from app.security import hash_password
from app.services import documents as vault

PDF = b"%PDF-1.7\n1 0 obj << /Type /Catalog >> endobj\ntrailer\n%%EOF\n"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + b"\x00" * 64


def pdf(tag: str) -> bytes:
    """A distinct small PDF, so uploads are not taken for duplicates."""
    return PDF + f"% {tag} {secrets.token_hex(8)}\n".encode()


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


@pytest.fixture(autouse=True)
def disk(tmp_path):
    store = LocalDisk(tmp_path / "files")
    storage.use_storage(store)
    yield store
    storage.use_storage(None)


def sign_in(email: str, password: str) -> TestClient:
    client = TestClient(app)
    r = client.post("/api/auth/login", json={"email": email, "password": password})
    assert r.status_code == 200, r.text
    return client


@pytest.fixture
def office(sandbox) -> TestClient:
    return sign_in(settings.seed_partner_email, settings.seed_password)


@pytest.fixture
def investor(sandbox) -> TestClient:
    return sign_in(settings.seed_client_email, settings.seed_password)


@pytest.fixture
def me(sandbox) -> User:
    return sandbox.scalar(select(User).where(User.email == settings.seed_client_email))


@pytest.fixture
def family(sandbox, me) -> list[int]:
    head = sandbox.get(Client, me.client_id)
    ids = [head.id]
    if head.family_id:
        ids += [i for i in sandbox.scalars(select(Client.id).where(Client.family_id == head.family_id)) if i != head.id]
    return ids


@pytest.fixture
def other_firm(sandbox):
    """A second firm with one partner and one client; it lives only inside the sandbox transaction."""
    password = secrets.token_urlsafe(12)
    email = f"vault-{secrets.token_hex(4)}@other.test"
    firm = Firm(name="Other Vault Firm")
    sandbox.add(firm)
    sandbox.flush()
    sandbox.add(User(firm_id=firm.id, email=email, name="Other", role="partner", password_hash=hash_password(password)))
    client = Client(firm_id=firm.id, name="Other Firm Investor")
    sandbox.add(client)
    sandbox.flush()
    return sign_in(email, password), client


def upload(http: TestClient, data: bytes, name: str = "kyc.pdf", **form):
    fields = {k: str(v).lower() if isinstance(v, bool) else str(v) for k, v in form.items() if v is not None}
    return http.post("/api/documents", data=fields, files={"file": (name, data, "application/octet-stream")})


# ---------------------------------------------------------------- acceptance

def test_investor_sees_only_documents_shared_with_them(office, investor, me, family):
    hidden = upload(office, pdf("hidden"), client_id=me.client_id, category="kyc", title="PAN card copy")
    shared = upload(office, pdf("shared"), "policy.pdf", client_id=me.client_id, category="insurance",
                    title="Term policy", shared_with_investor=True)
    assert hidden.status_code == 201, hidden.text
    assert shared.status_code == 201, shared.text
    hidden_id, shared_id = hidden.json()["id"], shared.json()["id"]
    assert hidden.json()["shared_with_investor"] is False and hidden.json()["source"] == "office"

    # the office sees both
    office_ids = {d["id"] for d in office.get("/api/documents", params={"client_id": me.client_id}).json()}
    assert {hidden_id, shared_id} <= office_ids

    # the investor sees the shared one only, in the list, by id, as a link and on the expiry list
    mine = investor.get("/api/documents").json()
    ids = {d["id"] for d in mine}
    assert shared_id in ids and hidden_id not in ids
    assert all(d["shared_with_investor"] or d["uploaded_by_me"] for d in mine)
    assert all(d["client_id"] in family for d in mine)
    assert "uploaded_by_name" not in mine[0]
    assert investor.get(f"/api/documents/{hidden_id}").status_code == 404
    assert investor.get(f"/api/documents/{hidden_id}/link").status_code == 404
    assert investor.patch(f"/api/documents/{hidden_id}", json={"title": "x"}).status_code == 404
    assert investor.delete(f"/api/documents/{hidden_id}").status_code == 404
    assert investor.get(f"/api/documents/{shared_id}").status_code == 200

    # the investor can read the shared one but not change or delete the office's document
    assert investor.patch(f"/api/documents/{shared_id}", json={"title": "Mine now"}).status_code == 403
    assert investor.delete(f"/api/documents/{shared_id}").status_code == 403

    # once the office shares it, the investor sees it; unsharing hides it again
    assert office.patch(f"/api/documents/{hidden_id}", json={"shared_with_investor": True}).status_code == 200
    assert investor.get(f"/api/documents/{hidden_id}").status_code == 200
    assert office.patch(f"/api/documents/{hidden_id}", json={"shared_with_investor": False}).status_code == 200
    assert investor.get(f"/api/documents/{hidden_id}").status_code == 404


def test_shared_document_downloads_for_the_investor(office, investor, me):
    body = pdf("download")
    doc = upload(office, body, client_id=me.client_id, category="statement", shared_with_investor=True).json()
    link = investor.get(f"/api/documents/{doc['id']}/link")
    assert link.status_code == 200, link.text
    got = investor.get(link.json()["url"])
    assert got.status_code == 200 and got.content == body
    assert got.headers["content-disposition"].startswith("attachment;")


def test_another_firm_gets_404(office, other_firm, me):
    other, other_client = other_firm
    doc = upload(office, pdf("firm"), client_id=me.client_id, category="kyc", shared_with_investor=True).json()
    doc_id = doc["id"]
    assert other.get(f"/api/documents/{doc_id}").status_code == 404
    assert other.get(f"/api/documents/{doc_id}/link").status_code == 404
    assert other.patch(f"/api/documents/{doc_id}", json={"title": "taken"}).status_code == 404
    assert other.delete(f"/api/documents/{doc_id}").status_code == 404
    assert other.get(f"/api/files/{doc['file']['id']}").status_code == 404
    # listing or uploading for the first firm's client is refused as unknown
    assert other.get("/api/documents", params={"client_id": me.client_id}).status_code == 404
    assert upload(other, pdf("intrude"), client_id=me.client_id, category="kyc").status_code == 404
    # its own list and expiry list never include the first firm's document
    assert doc_id not in {d["id"] for d in other.get("/api/documents").json()}
    assert doc_id not in {d["id"] for d in other.get("/api/documents/expiring", params={"within_days": 366}).json()["documents"]}
    # and the first firm cannot reach the second firm's client either
    assert office.get("/api/documents", params={"client_id": other_client.id}).status_code == 404
    assert upload(office, pdf("cross"), client_id=other_client.id, category="kyc").status_code == 404


def test_a_30_mb_file_is_refused(office, sandbox, me):
    before = sandbox.scalar(select(func.count()).select_from(StoredFile))
    big = PDF + b"0" * (30 * MB)
    r = upload(office, big, "big.pdf", client_id=me.client_id, category="kyc")
    assert r.status_code == 413
    assert sandbox.scalar(select(func.count()).select_from(StoredFile)) == before
    # the vault's own check, below the body cap, says why in plain words
    with pytest.raises(FileRejected) as e:
        vault.check_upload(PDF + b"0" * (vault.max_bytes()))
    assert e.value.status == 413 and "at most" in str(e.value)


# ---------------------------------------------------------------- limits and rules

def test_only_pdfs_and_images(office, me):
    word = b"PK\x03\x04" + b"\x00" * 40
    assert upload(office, b"name,amount\nA,1\n", "list.csv", client_id=me.client_id).status_code == 415
    r = upload(office, b"<html><script>alert(1)</script></html>", "page.pdf", client_id=me.client_id)
    assert r.status_code == 415 and "PDF or an image" in r.json()["detail"]
    assert upload(office, word, "letter.docx", client_id=me.client_id).status_code == 415
    assert upload(office, b"", "empty.pdf", client_id=me.client_id).status_code == 400
    png = upload(office, PNG + secrets.token_bytes(8), "aadhaar.png", client_id=me.client_id, category="kyc")
    assert png.status_code == 201 and png.json()["file"]["type_label"] == "PNG"
    assert png.json()["title"] == "aadhaar"
    assert upload(office, pdf("cat"), client_id=me.client_id, category="passport").status_code == 400


def test_the_same_file_twice_is_refused(office, me):
    body = pdf("twice")
    assert upload(office, body, client_id=me.client_id, title="First").status_code == 201
    again = upload(office, body, client_id=me.client_id, title="Second")
    assert again.status_code == 409 and "First" in again.json()["detail"]


def test_investor_uploads_their_own(office, investor, me, family):
    r = upload(investor, pdf("mine"), "home-loan.pdf", category="property", title="Sale deed")
    assert r.status_code == 201, r.text
    doc = r.json()
    assert doc["client_id"] == me.client_id and doc["source"] == "investor" and doc["can_change"]
    assert doc["shared_with_investor"] is True
    # the office sees it and who sent it
    seen = office.get(f"/api/documents/{doc['id']}").json()
    assert seen["source"] == "investor" and seen["uploaded_by_name"]
    # the investor may not unshare, but may rename and delete their own
    assert investor.patch(f"/api/documents/{doc['id']}", json={"shared_with_investor": False}).status_code == 403
    assert investor.patch(f"/api/documents/{doc['id']}", json={"title": "Flat sale deed"}).json()["title"] == "Flat sale deed"
    # a family head may file a document for a member, never for someone outside the family
    if len(family) > 1:
        member = upload(investor, pdf("member"), client_id=family[1], category="kyc")
        assert member.status_code == 201 and member.json()["client_id"] == family[1]
    assert investor.delete(f"/api/documents/{doc['id']}").status_code == 204
    assert office.get(f"/api/documents/{doc['id']}").status_code == 404


def test_investor_cannot_delete_an_office_file_through_the_vault(office, investor, sandbox, me):
    """The same bytes the office stored through /api/files get a copy of their own in the vault, so
    deleting the investor's document never deletes the office's file."""
    body = pdf("office-file")
    r = office.post(
        "/api/files", data={"kind": "document", "client_id": str(me.client_id)},
        files={"file": ("office.pdf", body, "application/pdf")},
    )
    assert r.status_code == 201, r.text
    office_file = r.json()["file"]["id"]
    assert investor.delete(f"/api/files/{office_file}").status_code == 403
    doc = upload(investor, body, "mine.pdf").json()
    assert doc["file"]["id"] != office_file
    assert investor.delete(f"/api/documents/{doc['id']}").status_code == 204
    f = sandbox.get(StoredFile, office_file)
    sandbox.refresh(f)
    assert f.deleted_at is None


def test_investor_upload_does_not_reveal_an_unshared_document(office, investor, me):
    body = pdf("unshared-twin")
    hidden = upload(office, body, client_id=me.client_id, title="Private note").json()
    r = upload(investor, body, "copy.pdf")
    assert r.status_code == 201 and "Private note" not in r.text
    assert r.json()["file"]["id"] != hidden["file"]["id"]
    # deleting their copy leaves the office's document and file alone
    assert investor.delete(f"/api/documents/{r.json()['id']}").status_code == 204
    assert office.get(f"/api/documents/{hidden['id']}").status_code == 200


def test_delete_removes_the_file_too(office, sandbox, me):
    doc = upload(office, pdf("delete"), client_id=me.client_id).json()
    assert office.delete(f"/api/documents/{doc['id']}").status_code == 204
    f = sandbox.get(StoredFile, doc["file"]["id"])
    sandbox.refresh(f)
    assert f.deleted_at is not None and f.retention_until is not None
    assert office.get(f"/api/documents/{doc['id']}").status_code == 404


def test_a_file_deleted_elsewhere_drops_out_of_the_vault(office, me):
    doc = upload(office, pdf("elsewhere"), client_id=me.client_id).json()
    assert office.delete(f"/api/files/{doc['file']['id']}").status_code == 204
    assert office.get(f"/api/documents/{doc['id']}").status_code == 404


# ---------------------------------------------------------------- expiry reminders

def test_expiry_dates_feed_the_reminder_list(office, investor, me):
    today = vault.today()
    soon = upload(office, pdf("soon"), client_id=me.client_id, category="insurance", title="Health cover",
                  expires_on=(today + timedelta(days=10)).isoformat(), shared_with_investor=True).json()
    past = upload(office, pdf("past"), client_id=me.client_id, category="kyc", title="Old KYC",
                  expires_on=(today - timedelta(days=3)).isoformat()).json()
    later = upload(office, pdf("later"), client_id=me.client_id, category="insurance", title="Car cover",
                   expires_on=(today + timedelta(days=200)).isoformat(), shared_with_investor=True).json()
    undated = upload(office, pdf("undated"), client_id=me.client_id, category="other").json()

    r = office.get("/api/documents/expiring", params={"within_days": 30})
    assert r.status_code == 200
    rows = {d["id"]: d for d in r.json()["documents"]}
    assert soon["id"] in rows and past["id"] in rows
    assert later["id"] not in rows and undated["id"] not in rows
    assert rows[past["id"]]["expiry_state"] == "expired" and rows[past["id"]]["days_left"] == -3
    assert rows[soon["id"]]["expiry_state"] == "due" and rows[soon["id"]]["days_left"] == 10
    order = [d["id"] for d in r.json()["documents"]]
    assert order.index(past["id"]) < order.index(soon["id"])  # soonest (most overdue) first
    assert later["id"] in {d["id"] for d in office.get("/api/documents/expiring", params={"within_days": 366}).json()["documents"]}

    # the investor's list holds only what they may see
    theirs = {d["id"] for d in investor.get("/api/documents/expiring", params={"within_days": 30}).json()["documents"]}
    assert soon["id"] in theirs and past["id"] not in theirs

    # clearing the date takes it off the list
    assert office.patch(f"/api/documents/{soon['id']}", json={"expires_on": None}).json()["expires_on"] is None
    ids = {d["id"] for d in office.get("/api/documents/expiring", params={"within_days": 30}).json()["documents"]}
    assert soon["id"] not in ids


def test_limits_for_the_form(office):
    r = office.get("/api/documents/limits").json()
    assert r["max_mb"] == vault.max_bytes() // MB <= 20
    assert {c["value"] for c in r["categories"]} == {"kyc", "insurance", "property", "statement", "other"}


# ---------------------------------------------------------------- the general files list

def test_filter_for_the_files_list_hides_unshared_documents(office, sandbox, me):
    hidden = upload(office, pdf("f-hidden"), client_id=me.client_id).json()
    shared = upload(office, pdf("f-shared"), client_id=me.client_id, shared_with_investor=True).json()
    q = filestore.visible_query(sandbox, me).where(vault.investor_file_filter(me.id))
    ids = set(sandbox.scalars(q.with_only_columns(StoredFile.id)))
    assert shared["file"]["id"] in ids and hidden["file"]["id"] not in ids


def test_files_list_does_not_leak_unshared_documents(office, investor, me):
    hidden = upload(office, pdf("leak"), client_id=me.client_id).json()
    assert investor.get(f"/api/files/{hidden['file']['id']}").status_code == 404
    assert hidden["file"]["id"] not in {f["id"] for f in investor.get("/api/files", params={"kind": "document"}).json()}


def test_documents_go_with_the_client(sandbox, office):
    """Erasing a client removes their stored files; the vault rows go with them (ON DELETE CASCADE)."""
    firm_id = sandbox.scalar(select(User.firm_id).where(User.email == settings.seed_partner_email))
    client = Client(firm_id=firm_id, name="Vault Erase Test")
    sandbox.add(client)
    sandbox.flush()
    doc = upload(office, pdf("erase"), client_id=client.id).json()
    sandbox.execute(StoredFile.__table__.delete().where(StoredFile.id == doc["file"]["id"]))
    sandbox.flush()
    sandbox.expire_all()
    assert sandbox.get(Document, doc["id"]) is None
