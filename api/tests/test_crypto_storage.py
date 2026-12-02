"""Encrypted secrets and file storage. Database work runs inside one transaction that is rolled back,
and files go to a temporary folder (or a moto S3 bucket), so nothing here is kept."""

import io
import secrets
from datetime import UTC, datetime, timedelta

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from sqlalchemy import Column, Integer, MetaData, String, Table, insert, select, text
from sqlalchemy.exc import StatementError
from sqlalchemy.orm import Session

from app import crypto
from app.config import settings
from app.crypto import DecryptError, EncryptedString
from app.db import engine, get_db
from app.integrations import filestore, storage
from app.integrations.filestore import FileRejected, check_bytes, save_file, sniff
from app.integrations.storage import LocalDisk, StorageError, make_key
from app.main import app
from app.model_parts.files import StoredFile
from app.models import Firm, User
from app.security import hash_password

LOOKUP = "test-lookup-key-" + "x" * 32
PDF = b"%PDF-1.7\n1 0 obj << /Type /Catalog >> endobj\ntrailer\n%%EOF\n"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + b"\x00" * 64


@pytest.fixture(autouse=True)
def keys():
    """Known keys for each test, then back to the environment's."""
    first = Fernet.generate_key().decode()
    crypto.use_keys([first], LOOKUP)
    yield first
    crypto.use_keys(None)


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


@pytest.fixture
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
def other_firm(sandbox):
    """A second firm with one partner, signed in; it lives only inside the sandbox transaction."""
    password = secrets.token_urlsafe(12)
    email = f"files-{secrets.token_hex(4)}@other.test"
    firm = Firm(name="Other Files Firm")
    sandbox.add(firm)
    sandbox.flush()
    sandbox.add(User(firm_id=firm.id, email=email, name="Other", role="partner", password_hash=hash_password(password)))
    sandbox.flush()
    return sign_in(email, password)


def upload(client, kind: str, name: str, data: bytes, client_id: int | None = None):
    form = {"kind": kind} | ({"client_id": str(client_id)} if client_id else {})
    return client.post("/api/files", data=form, files={"file": (name, data, "application/octet-stream")})


# ---------------------------------------------------------------- crypto

def test_round_trip_survives_rotation_and_reencrypt_moves_to_new_key(keys):
    old_token = crypto.encrypt_str("rta-password-1")
    assert crypto.encrypt_str("rta-password-1") != old_token  # random IV
    assert "rta-password-1" not in old_token

    new = Fernet.generate_key().decode()
    crypto.use_keys([new, keys], LOOKUP)  # rotate: new key first, old still listed
    assert crypto.decrypt_str(old_token) == "rta-password-1"
    assert crypto.needs_rotation(old_token)
    moved = crypto.reencrypt(old_token)
    assert moved != old_token and not crypto.needs_rotation(moved)
    assert crypto.reencrypt(moved) == moved  # already current: unchanged
    fresh = crypto.encrypt_str("imap-secret")
    assert not crypto.needs_rotation(fresh)

    crypto.use_keys([new], LOOKUP)  # old key dropped
    assert crypto.decrypt_str(moved) == "rta-password-1"
    assert crypto.decrypt_str(fresh) == "imap-secret"
    with pytest.raises(DecryptError):
        crypto.decrypt_str(old_token)
    with pytest.raises(DecryptError):
        crypto.decrypt_str(moved[:-4] + "AAAA")  # tampered


def test_lookup_hash_is_keyed_normalised_and_separate():
    h = crypto.lookup_hash("ABCDE1234F")
    assert h == crypto.lookup_hash("  abcde1234f ") and len(h) == 64
    assert crypto.lookup_hash("ABCDE1234F", exact=True) != crypto.lookup_hash("abcde1234f", exact=True)
    assert crypto.lookup_hash(None) is None
    import hashlib

    assert h != hashlib.sha256(b"abcde1234f").hexdigest()
    crypto.use_keys([Fernet.generate_key().decode()], LOOKUP)  # data keys rotate, lookups do not change
    assert crypto.lookup_hash("ABCDE1234F") == h
    crypto.use_keys([Fernet.generate_key().decode()], "another-lookup-key-" + "y" * 32)
    assert crypto.lookup_hash("ABCDE1234F") != h


def test_bad_keys_are_refused():
    with pytest.raises(ValueError):
        crypto.Keyring(["not-a-fernet-key"], LOOKUP)
    with pytest.raises(ValueError):
        crypto.Keyring([], LOOKUP)
    with pytest.raises(ValueError):
        crypto.Keyring([Fernet.generate_key().decode()], "short")


def test_encrypted_column_stores_no_plaintext_and_rotates(sandbox, keys):
    meta = MetaData()
    probe = Table(
        f"crypto_probe_{secrets.token_hex(4)}", meta,
        Column("id", Integer, primary_key=True),
        Column("secret", EncryptedString(200)),
        Column("secret_hash", String(64)),
        prefixes=["TEMPORARY"],
    )
    conn = sandbox.connection()
    meta.create_all(conn)
    values = ["Imap-Pass-42", "JBSWY3DPEHPK3PXP", "Imap-Pass-42"]
    for i, v in enumerate(values, 1):
        sandbox.execute(insert(probe).values(id=i, secret=v, secret_hash=crypto.lookup_hash(v)))
    sandbox.execute(insert(probe).values(id=4, secret=None))

    raw = dict(sandbox.execute(text(f"SELECT id, secret FROM {probe.name}")).all())
    for i, v in enumerate(values, 1):
        assert v not in raw[i] and v.lower() not in raw[i].lower() and raw[i].startswith("gAAAAA")
    assert raw[1] != raw[3]  # same value, different ciphertext
    assert raw[4] is None
    hit = sandbox.execute(text(f"SELECT count(*) FROM {probe.name} WHERE secret LIKE '%Imap%'")).scalar()
    assert hit == 0
    found = sandbox.execute(select(probe.c.id).where(probe.c.secret_hash == crypto.lookup_hash("imap-pass-42"))).scalars()
    assert sorted(found) == [1, 3]
    assert sandbox.execute(select(probe.c.secret).where(probe.c.id == 2)).scalar() == "JBSWY3DPEHPK3PXP"

    with pytest.raises(StatementError, match="longer than 200"):
        sandbox.execute(insert(probe).values(id=9, secret="x" * 201))

    new = Fernet.generate_key().decode()
    crypto.use_keys([new, keys], LOOKUP)
    report = crypto.reencrypt_column(sandbox, probe.c.secret, batch=2)
    assert report == {"checked": 3, "moved": 3, "unreadable": 0}
    assert crypto.reencrypt_column(sandbox, probe.c.secret)["moved"] == 0  # idempotent
    moved = dict(sandbox.execute(text(f"SELECT id, secret FROM {probe.name}")).all())
    assert all(moved[i] != raw[i] for i in (1, 2, 3))
    assert crypto.reencrypt_all(sandbox, metadata=meta) == {f"{probe.name}.secret": {"checked": 3, "moved": 0, "unreadable": 0}}

    crypto.use_keys([new], LOOKUP)
    assert dict(sandbox.execute(select(probe.c.id, probe.c.secret)).all()) == {
        1: "Imap-Pass-42", 2: "JBSWY3DPEHPK3PXP", 3: "Imap-Pass-42", 4: None,
    }
    with pytest.raises(TypeError):
        crypto.reencrypt_column(sandbox, probe.c.secret_hash)


# ---------------------------------------------------------------- sniffing and caps

def _xlsx() -> bytes:
    from openpyxl import Workbook

    wb = Workbook()
    wb.active.append(["Folio", "Amount"])
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def _dbf() -> bytes:
    header = bytearray(32)
    header[0], header[1], header[2], header[3] = 0x03, 126, 11, 3
    header[4:8] = (1).to_bytes(4, "little")
    header[8:10] = (65).to_bytes(2, "little")
    header[10:12] = (11).to_bytes(2, "little")
    field = bytearray(32)
    field[0:5] = b"FOLIO"
    field[11] = ord("C")
    field[16] = 10
    return bytes(header + field + b"\x0d" + b" 1234567890" + b"\x1a")


def test_sniff_reads_bytes_not_names():
    import zipfile

    z = io.BytesIO()
    with zipfile.ZipFile(z, "w") as zf:
        zf.writestr("WBR2.dbf", _dbf())
    email = b"Received: from mx\r\nFrom: cams@example.test\r\nSubject: WBR2\r\nMIME-Version: 1.0\r\n\r\nbody"
    cases = {
        PDF: filestore.PDF, PNG: filestore.PNG, b"\xff\xd8\xff\xe0" + b"\x00" * 20: filestore.JPEG,
        b"RIFF\x00\x00\x00\x00WEBPVP8 ": filestore.WEBP, _xlsx(): filestore.XLSX, z.getvalue(): filestore.ZIP,
        _dbf(): filestore.DBF, b"Folio,PAN,Amount\n123,ABCDE1234F,500\n": filestore.CSV,
        "Folio|Name\n1|Ramé\n".encode("latin-1"): filestore.CSV, email: filestore.EMAIL,
        b"<html><script>alert(1)</script></html>": filestore.HTML, b"<svg onload=alert(1)>": filestore.SVG,
        b"MZ\x90\x00\x03\x00\x00\x00\x04\x00": filestore.EXE,
        b"\x00\x01\x02\x03\xfe\xfd\x00\x10" * 8: filestore.BINARY, b"just some words": filestore.TEXT,
        b'{"a": 1}': filestore.JSON,
    }
    for data, expected in cases.items():
        assert sniff(data) == expected, (data[:20], sniff(data))


def test_sniff_reads_what_registrars_really_send():
    tsv = "Folio\tPAN\tAmount\n123\tABCDE1234F\t500\n"
    head = "<html xmlns:x=\"urn:schemas-microsoft-com:office:excel\"><head><style>" + "td{}" * 4000 + "</style></head>"
    html_xls = (head + "<body><table><tr><td>Folio</td><td>PAN</td></tr></table></body></html>").encode()
    bare_table = b"<table border=1><tr><th>FOLIO_NO</th><th>PAN</th></tr><tr><td>1</td><td>X</td></tr></table>"
    xml_2003 = (
        b'<?xml version="1.0"?>\n<?mso-application progid="Excel.Sheet"?>\n'
        b'<Workbook xmlns="urn:schemas-microsoft-com:office:spreadsheet"><Worksheet ss:Name="WBR2"/></Workbook>'
    )
    sfx = b"MZ\x90\x00\x03\x00\x00\x00\x04\x00\x00\x00\xff\xff" + b"\x00" * 48 + b"PK\x03\x04"
    cases = {
        b"\xff\xfe" + tsv.encode("utf-16-le"): filestore.CSV,  # UTF-16 with a BOM
        tsv.encode("utf-16-le"): filestore.CSV,  # and without one
        "\ufeff".encode("utf-16-be") + tsv.encode("utf-16-be"): filestore.CSV,
        "Statement for the month\n".encode("utf-16"): filestore.TEXT,
        html_xls: filestore.SHEET_MARKUP,  # the table comes after a <head> longer than the first look
        "<html><table><tr><td>x</td></tr></table></html>".encode("utf-16"): filestore.SHEET_MARKUP,
        bare_table: filestore.SHEET_MARKUP,
        xml_2003: filestore.SHEET_MARKUP,
        sfx: filestore.EXE,
        PDF: filestore.PDF,
    }
    for data, expected in cases.items():
        assert sniff(data) == expected, (data[:30], sniff(data))
        assert check_bytes("rta_raw", data) == expected  # all kept as registrar files
    for data in (html_xls, bare_table, xml_2003, sfx):
        with pytest.raises(FileRejected) as e:
            check_bytes("document", data)  # but nowhere else
        assert e.value.status == 415
    assert filestore.served_type(filestore.EXE) == filestore.BINARY
    assert filestore.served_type(filestore.SHEET_MARKUP) == filestore.BINARY
    assert filestore.served_type(filestore.PDF) == filestore.PDF


def test_caps_and_types_by_kind():
    assert check_bytes("cas_pdf", PDF) == filestore.PDF
    with pytest.raises(FileRejected) as e:
        check_bytes("logo", PDF)  # a PDF renamed logo.png
    assert e.value.status == 415 and "PNG" in str(e.value)
    with pytest.raises(FileRejected) as e:
        check_bytes("logo", PNG + b"\x00" * filestore.SIZE_CAPS["logo"])
    assert e.value.status == 413
    with pytest.raises(FileRejected):
        check_bytes("document", b"<html><body>hi</body></html>")
    with pytest.raises(FileRejected):
        check_bytes("cas_pdf", b"")


# ---------------------------------------------------------------- local disk

def test_local_disk_round_trip_and_atomic_write(tmp_path):
    store = LocalDisk(tmp_path / "files")
    key = make_key(7, "rta_raw")
    assert key.startswith("7/rta_raw/") and not store.exists(key)
    store.put(key, b"abc", "text/plain")
    assert store.get(key) == b"abc" and store.exists(key)
    assert b"".join(store.stream(key, chunk=1)) == b"abc"
    assert store.path(key).is_relative_to(tmp_path / "files" / "7" / "rta_raw")
    assert list((tmp_path / "files" / ".tmp").iterdir()) == []  # the temp file was renamed away
    assert store.signed_url(key, filename="a", content_type="text/plain", expires_in=60) is None
    store.delete(key)
    assert not store.exists(key)
    with pytest.raises(storage.NotStored):
        store.get(key)
    for bad in ("../../etc/passwd", "7/rta_raw/2026/11/../../../../x", "/abs/path", ""):
        with pytest.raises(StorageError):
            store.put(bad, b"x", "text/plain")


# ---------------------------------------------------------------- API

def test_upload_download_only_by_own_firm(sandbox, disk, partner, other_firm):
    r = upload(partner, "cas_pdf", "../../Statement Nov.pdf", PDF)
    assert r.status_code == 201, r.text
    body = r.json()
    f = body["file"]
    assert body["duplicate"] is False and f["content_type"] == "application/pdf" and f["size"] == len(PDF)
    assert f["original_name"] == "Statement Nov.pdf"
    row = sandbox.get(StoredFile, f["id"])
    assert row.backend == "local" and disk.exists(row.storage_key) and "Statement" not in row.storage_key
    assert row.storage_key.startswith(f"{row.firm_id}/cas_pdf/")

    got = partner.get(f"/api/files/{f['id']}/download")
    assert got.status_code == 200 and got.content == PDF
    assert got.headers["content-type"] == "application/pdf"
    assert got.headers["x-content-type-options"] == "nosniff"
    assert got.headers["content-disposition"].startswith('attachment; filename="Statement Nov.pdf"')

    link = partner.get(f"/api/files/{f['id']}/link").json()
    assert "token=" in link["url"] and link["expires_at"]
    assert partner.get(link["url"]).content == PDF
    assert partner.get(f"/api/files/{f['id']}/download?token=nonsense").status_code == 403

    # the other firm sees nothing, with or without a token
    for path in (f"/api/files/{f['id']}", f"/api/files/{f['id']}/link", f"/api/files/{f['id']}/download", link["url"]):
        assert other_firm.get(path).status_code == 404, path
    assert other_firm.delete(f"/api/files/{f['id']}").status_code == 404
    assert all(x["id"] != f["id"] for x in other_firm.get("/api/files").json())
    assert any(x["id"] == f["id"] for x in partner.get("/api/files?kind=cas_pdf").json())

    # a token is bound to its user: another firm's user cannot reuse it even on its own session
    assert other_firm.get(link["url"]).status_code == 404

    assert partner.delete(f"/api/files/{f['id']}").status_code == 204
    assert partner.get(f"/api/files/{f['id']}").status_code == 404


def test_same_bytes_twice_is_reported(sandbox, disk, partner, other_firm):
    data = b"Folio,PAN,Amount\n" + secrets.token_hex(16).encode() + b",ABCDE1234F,500\n"
    first = upload(partner, "rta_raw", "WBR2 nov.csv", data)
    assert first.status_code == 201 and first.json()["duplicate"] is False
    again = upload(partner, "rta_raw", "copy of WBR2.csv", data)
    assert again.status_code == 200
    body = again.json()
    assert body["duplicate"] is True and body["duplicate_of"] == first.json()["file"]["id"]
    assert body["file"]["id"] == first.json()["file"]["id"] and "WBR2 nov.csv" in body["message"]
    # the bytes were stored once
    assert sandbox.scalar(select(StoredFile.id).where(StoredFile.sha256 == body["file"]["sha256"]).where(
        StoredFile.firm_id == sandbox.get(StoredFile, body["file"]["id"]).firm_id).order_by(StoredFile.id.desc())
    ) == body["file"]["id"]
    # another kind, or another firm, is not a duplicate
    assert upload(partner, "document", "WBR2.csv", data).json()["duplicate"] is False
    assert upload(other_firm, "rta_raw", "WBR2.csv", data).json()["duplicate"] is False

    # "keep" stores a second copy and still reports it; the firm's duplicate list shows the pair
    firm_id = sandbox.get(StoredFile, body["file"]["id"]).firm_id
    kept = save_file(sandbox, firm_id=firm_id, kind="rta_raw", data=data, original_name="x.csv", on_duplicate="keep")
    assert kept.created and kept.duplicate_of.id == first.json()["file"]["id"]
    groups = partner.get("/api/files/duplicates").json()
    assert any(g["sha256"] == kept.file.sha256 and g["count"] == 2 for g in groups)
    with pytest.raises(FileRejected) as e:
        save_file(sandbox, firm_id=firm_id, kind="rta_raw", data=data, original_name="x.csv", on_duplicate="reject")
    assert e.value.status == 409


def test_uploads_are_checked(sandbox, disk, partner, investor):
    assert upload(partner, "logo", "logo.png", PDF).status_code == 415  # renamed PDF
    assert upload(partner, "export", "x.csv", b"a,b\n").status_code == 400  # system-made kind
    assert upload(partner, "cas_pdf", "big.pdf", PDF + b"\x00" * filestore.SIZE_CAPS["cas_pdf"]).status_code == 413
    assert upload(investor, "rta_raw", "x.csv", b"a,b\n").status_code == 400
    assert upload(partner, "document", "x.pdf", PDF, client_id=10**9).status_code == 404


def test_investor_sees_own_family_files_only(sandbox, disk, partner, investor):
    me = sandbox.scalar(select(User).where(User.email == settings.seed_client_email))
    office_only = upload(partner, "document", "firm notes.pdf", PDF + b"%office").json()["file"]
    theirs = upload(partner, "document", "your statement.pdf", PDF + b"%client", client_id=me.client_id).json()["file"]
    own = upload(investor, "cas_pdf", "my cas.pdf", PDF + b"%mine")
    assert own.status_code == 201 and own.json()["file"]["client_id"] == me.client_id

    assert investor.get(f"/api/files/{office_only['id']}/download").status_code == 404
    assert investor.get(f"/api/files/{theirs['id']}/download").content.endswith(b"%client")
    seen = {x["id"] for x in investor.get("/api/files").json()}
    assert theirs["id"] in seen and own.json()["file"]["id"] in seen and office_only["id"] not in seen
    assert investor.get("/api/files/duplicates").status_code == 403
    assert investor.delete(f"/api/files/{theirs['id']}").status_code == 403
    assert investor.delete(f"/api/files/{own.json()['file']['id']}").status_code == 204


def test_registrar_file_is_never_an_investors(sandbox, disk, partner, investor):
    me = sandbox.scalar(select(User).where(User.email == settings.seed_client_email))
    raw = b"Folio,PAN,Amount\n" + secrets.token_hex(8).encode() + b",ABCDE1234F,500\n"
    # the API refuses to tie a registrar file or a logo to a client
    assert upload(partner, "rta_raw", "WBR2.csv", raw, client_id=me.client_id).status_code == 400
    assert upload(partner, "logo", "logo.png", PNG, client_id=me.client_id).status_code == 400
    # and so does save_file, for every firm-wide kind
    for kind, data in (("rta_raw", raw), ("logo", PNG), ("export", b"a,b\n1,2\n")):
        with pytest.raises(FileRejected):
            save_file(sandbox, firm_id=me.firm_id, kind=kind, data=data, original_name="x", client_id=me.client_id)
    # even a row tagged with the investor's client some other way stays hidden from them
    row = save_file(sandbox, firm_id=me.firm_id, kind="rta_raw", data=raw, original_name="WBR2.csv").file
    row.client_id = me.client_id
    mail = save_file(sandbox, firm_id=me.firm_id, kind="inbound_mime", data=b"From: a@b.test\r\nSubject: x\r\n"
                     b"Message-ID: <1@b>\r\n\r\nhi", original_name="m.eml", source="inbound", client_id=me.client_id).file
    sandbox.flush()
    for f in (row, mail):
        assert investor.get(f"/api/files/{f.id}").status_code == 404
        assert investor.get(f"/api/files/{f.id}/download").status_code == 404
    assert not {row.id, mail.id} & {x["id"] for x in investor.get("/api/files").json()}
    assert partner.get(f"/api/files/{row.id}").status_code == 200


def test_upload_body_is_capped_before_it_is_read(sandbox, disk, partner):
    from app.routers.files import UPLOAD_BODY_LIMIT

    big = b"x" * (UPLOAD_BODY_LIMIT + 1)
    r = partner.post("/api/files", content=big, headers={"content-type": "multipart/form-data; boundary=zz"})
    assert r.status_code == 413

    def chunks():  # no Content-Length: counted as it streams
        for _ in range(UPLOAD_BODY_LIMIT // (1024 * 1024) + 2):
            yield b"x" * (1024 * 1024)

    r = partner.post("/api/files", content=chunks(), headers={"content-type": "multipart/form-data; boundary=zz"})
    assert r.status_code == 413


def test_dev_keys_need_an_explicit_opt_in(monkeypatch):
    s = crypto.CryptoSettings(data_keys="", lookup_key="", jwt_secret="a-jwt-secret-" + "z" * 32, allow_dev_keys=False)
    with pytest.raises(RuntimeError) as e:
        crypto._keyring_from(s)
    assert "ALLOW_DEV_KEYS" in str(e.value)
    ring = crypto._keyring_from(s.model_copy(update={"allow_dev_keys": True}))
    token = ring.encrypt("imap-secret")
    # the printed dev keys, set explicitly, read what was saved under the derived ones
    data, lookup = crypto.dev_keys(s.jwt_secret)
    explicit = crypto._keyring_from(s.model_copy(update={"data_keys": data, "lookup_key": lookup}))
    assert explicit.decrypt(token) == "imap-secret" and explicit.lookup("x") == ring.lookup("x")
    # and the command prints them
    monkeypatch.setattr(crypto, "CryptoSettings", lambda: s)
    import contextlib

    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        assert crypto._main(["dev-keys"]) == 0
    assert f"DATA_KEYS={data}" in out.getvalue() and f"LOOKUP_KEY={lookup}" in out.getvalue()


def test_retention_lists_and_purges(sandbox, disk, partner):
    firm_id = sandbox.scalar(select(User.firm_id).where(User.email == settings.seed_partner_email))
    now = datetime.now(UTC)
    export = save_file(sandbox, firm_id=firm_id, kind="export", data=b"a,b\n1,2\n" + secrets.token_bytes(4).hex().encode(),
                       original_name="aum.csv", source="system").file
    assert export.retention_until is not None and export.retention_until > now + timedelta(days=29)
    kept = save_file(sandbox, firm_id=firm_id, kind="document", data=PDF + secrets.token_hex(4).encode(),
                     original_name="cas.pdf").file
    assert kept.retention_until is None

    later = now + timedelta(days=31)
    due = {f.id for f in filestore.due_for_purge(sandbox, now=later, firm_id=firm_id)}
    assert export.id in due and kept.id not in due

    filestore.soft_delete(sandbox, kept, now=now)
    assert kept.retention_until == now + filestore.DELETE_GRACE
    assert kept.id in {f.id for f in filestore.due_for_purge(sandbox, now=now + timedelta(days=8), firm_id=firm_id)}

    filestore.purge(sandbox, export, now=later)
    assert export.purged_at == later and not disk.exists(export.storage_key)
    assert export.id not in {f.id for f in filestore.due_for_purge(sandbox, now=later, firm_id=firm_id)}
    assert partner.get(f"/api/files/{export.id}").status_code == 404
    assert filestore.orphan_keys(sandbox, [kept.storage_key, "1/export/2026/01/" + "a" * 32]) == ["1/export/2026/01/" + "a" * 32]


# ---------------------------------------------------------------- S3

def test_s3_adapter_against_moto(sandbox, monkeypatch):
    moto = pytest.importorskip("moto")
    import boto3

    for k, v in {"AWS_ACCESS_KEY_ID": "testing", "AWS_SECRET_ACCESS_KEY": "testing", "AWS_DEFAULT_REGION": "ap-south-1"}.items():
        monkeypatch.setenv(k, v)
    with moto.mock_aws():
        client = boto3.client("s3", region_name="ap-south-1")
        client.create_bucket(Bucket="mfd-test", CreateBucketConfiguration={"LocationConstraint": "ap-south-1"})
        s3 = storage.S3Storage("mfd-test", prefix="test/", client=client, sse="AES256")
        key = make_key(3, "cas_pdf")
        assert not s3.exists(key)
        s3.put(key, PDF, "application/pdf")
        assert s3.exists(key) and s3.get(key) == PDF and b"".join(s3.stream(key)) == PDF
        head = client.head_object(Bucket="mfd-test", Key="test/" + key)
        assert head["ContentType"] == "application/pdf" and head["ServerSideEncryption"] == "AES256"
        url = s3.signed_url(key, filename="cas nov.pdf", content_type="application/pdf", expires_in=120)
        assert url.startswith("https://") and "X-Amz-Expires=120" in url and "X-Amz-Signature" in url
        s3.delete(key)
        assert not s3.exists(key)
        with pytest.raises(storage.NotStored):
            s3.get(key)
        with pytest.raises(StorageError):
            s3.put("../escape", b"x", "text/plain")

        # through the file store: the row records the backend, reads come back from S3
        storage.use_storage(s3)
        try:
            firm_id = sandbox.scalar(select(User.firm_id).where(User.email == settings.seed_partner_email))
            saved = save_file(sandbox, firm_id=firm_id, kind="invoice", data=PDF + b"%s3", original_name="inv.pdf",
                              source="system")
            assert saved.file.backend == "s3" and filestore.read_bytes(saved.file) == PDF + b"%s3"
            filestore.purge(sandbox, saved.file)
            assert not s3.exists(saved.file.storage_key)
        finally:
            storage.use_storage(None)
