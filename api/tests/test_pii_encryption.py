"""Field-level encryption of PANs and bank account numbers (app/crypto_fields.py) and the script that
encrypts the rows already there (app/scripts/encrypt_pii.py).

Two kinds of test:
- The column types and the script on a TEMP table, inside a transaction that is rolled back, so
  they run against any database and leave nothing behind.
- The real clients / bank_accounts tables: the raw rows are ciphertext, the registrar and CAS
  imports still find clients by PAN, a second migration run changes nothing. They need the
  columns to be TEXT and the models to use the types. Once models.py and the migration are in,
  they run on the development database. Before that they run only with TEST_EPHEMERAL_DB=1:
  on that throwaway database this module widens the columns, encrypts the seeded rows and points
  the models at the encrypted types (run it first to get the whole suite on encrypted columns:
  TEST_EPHEMERAL_DB=1 .venv/bin/pytest -q tests/test_pii_encryption.py tests/).
"""

from __future__ import annotations

import importlib.util
import io
import json
import os
import secrets
import sys
from datetime import date
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi import Request as FastRequest
from fastapi.responses import JSONResponse, PlainTextResponse, Response
from fastapi.testclient import TestClient
from openpyxl import Workbook, load_workbook
from sqlalchemy import Column, Integer, MetaData, Table, UniqueConstraint, func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, registry

from app import crypto, crypto_fields
from app.crypto_fields import (
    AccountCipher,
    MaskPiiMiddleware,
    PanCipher,
    account_last4_sql,
    mask_account,
    mask_pan,
    mask_payload,
    new_siv_key,
    stored_last4,
    use_siv_keys,
)
from app.db import engine, get_db
from app.model_parts.compliance import FolioDetail
from app.model_parts.investor_master import FolioJointHolder
from app.models import Arn, BankAccount, Client, Firm, RtaUpload, Scheme, User
from app.scripts import encrypt_pii
from app.scripts.encrypt_pii import LogTarget, NotMigrated, Target, encrypt_existing, mask_logs, rotate, status
from app.security import hash_password

PAN1, PAN2 = "ABCDE1234F", "PQRST6789Z"


# ---------------------------------------------------------------- the real tables, before integration

EPHEMERAL = os.environ.get("TEST_EPHEMERAL_DB", "").strip().lower() in ("1", "true", "yes")
PAN_COLUMNS = (Client.__table__.c.pan, FolioDetail.__table__.c.pan, FolioDetail.__table__.c.guardian_pan,
               FolioJointHolder.__table__.c.pan)
INTEGRATED = (all(isinstance(c.type, PanCipher) for c in PAN_COLUMNS)
              and isinstance(BankAccount.__table__.c.account_no.type, AccountCipher))
SWAPPED = False
if EPHEMERAL and not INTEGRATED:
    # Before anything compiles a statement: what the models.py and model_parts change does (see shared_changes)
    for c in PAN_COLUMNS:
        c.type = PanCipher(10)
    BankAccount.__table__.c.account_no.type = AccountCipher(30)
    SWAPPED = True
REAL = INTEGRATED or SWAPPED
needs_real = pytest.mark.skipif(not REAL, reason="models.py still has plain Client.pan / BankAccount.account_no "
                                                 "(the integrator's change); run with TEST_EPHEMERAL_DB=1 to test them now")


@pytest.fixture(scope="module")
def real_tables(database):
    """The real tables encrypted: on the throwaway database, widen and encrypt here (what the alembic
    revision does); on an integrated database, only check."""
    if not REAL:
        pytest.skip("models not switched to the encrypted types")
    with engine.begin() as conn:
        if SWAPPED:
            encrypt_pii.widen(conn)
        assert encrypt_pii.narrow_columns(conn) == [], "clients.pan / bank_accounts.account_no must be TEXT"
        first = encrypt_existing(conn)
    return first


# ---------------------------------------------------------------- a scratch table

md = MetaData()
probe = Table("pii_probe", md, Column("id", Integer, primary_key=True), Column("firm_id", Integer),
              Column("pan", PanCipher(10)), Column("account_no", AccountCipher(30)), UniqueConstraint("firm_id", "pan"))


class ProbeRow:
    def __init__(self, **kw):
        for k, v in kw.items():
            setattr(self, k, v)


registry().map_imperatively(ProbeRow, probe)
PROBE_TARGETS = (Target("pii_probe", "pan", "pan", unique_with=("firm_id",)), Target("pii_probe", "account_no", "account"))


@pytest.fixture
def conn():
    c = engine.connect()
    tx = c.begin()
    c.execute(text("CREATE TEMP TABLE pii_probe (id serial PRIMARY KEY, firm_id int NOT NULL, pan text, account_no text, "
                   "UNIQUE (firm_id, pan)) ON COMMIT DROP"))
    yield c
    tx.rollback()
    c.close()


@pytest.fixture
def keys():
    """A known PII key for the test, the environment's back afterwards."""
    k1, k2 = new_siv_key(), new_siv_key()
    use_siv_keys([k1])
    yield k1, k2
    use_siv_keys(None)
    crypto.use_keys(None)


def raw(c, column: str) -> list[str | None]:
    return list(c.execute(text(f"SELECT {column} FROM pii_probe ORDER BY id")).scalars())


def add(c, firm_id: int, pan: str | None, account: str | None = None) -> int:
    return c.execute(probe.insert().values(firm_id=firm_id, pan=pan, account_no=account).returning(probe.c.id)).scalar_one()


# ---------------------------------------------------------------- column types

def test_raw_sql_shows_only_ciphertext(conn, keys):
    add(conn, 1, PAN1, "50100012345678")
    add(conn, 2, PAN1, "50100012345678")
    pans, accounts = raw(conn, "pan"), raw(conn, "account_no")
    assert all(p.startswith("pd1:") and PAN1 not in p for p in pans)
    assert pans[0] == pans[1], "deterministic: the same PAN gives the same ciphertext"
    assert all(a.startswith("ac1:5678:") and "50100012" not in a for a in accounts)
    assert accounts[0] != accounts[1], "randomised: the same number never looks the same"
    assert [stored_last4(a) for a in accounts] == ["5678", "5678"]
    # read back through the type: plain again
    assert conn.execute(select(probe.c.pan, probe.c.account_no).order_by(probe.c.id)).all() == [
        (PAN1, "50100012345678"), (PAN1, "50100012345678")]
    assert conn.execute(select(account_last4_sql(probe.c.account_no))).scalars().all() == ["5678", "5678"]


def test_whole_value_lookups_work_and_partial_ones_refuse(conn, keys):
    a = add(conn, 1, PAN1)
    b = add(conn, 1, PAN2)
    add(conn, 1, None)
    assert conn.execute(select(probe.c.id).where(probe.c.pan == PAN1)).scalars().all() == [a]
    assert conn.execute(select(probe.c.id).where(probe.c.pan.in_([PAN1, PAN2, None]))).scalars().all() == [a, b]
    assert conn.execute(select(probe.c.id).where(probe.c.pan != PAN1)).scalars().all() == [b]
    assert conn.execute(select(probe.c.id).where(probe.c.pan.not_in([PAN1]))).scalars().all() == [b]
    assert conn.execute(select(func.count()).where(probe.c.pan.is_(None))).scalar() == 1
    assert conn.execute(select(probe.c.id).where(probe.c.pan == "ABCDE1234X")).scalars().all() == []
    for partial in (lambda: probe.c.pan.ilike("%1234%"), lambda: probe.c.pan.like("ABC%"),
                    lambda: probe.c.pan.contains("1234"), lambda: probe.c.pan > "A",
                    lambda: probe.c.account_no == "50100012345678", lambda: probe.c.account_no.in_(["1"]),
                    lambda: probe.c.account_no.endswith("5678")):
        with pytest.raises(NotImplementedError):
            partial()
    assert len(PanCipher(10).candidates(PAN1)) == 1


def test_the_firm_and_pan_unique_constraint_still_holds(conn, keys):
    add(conn, 1, PAN1)
    add(conn, 2, PAN1)  # another firm may have the same investor
    sp = conn.begin_nested()
    with pytest.raises(IntegrityError):
        add(conn, 1, PAN1)
    sp.rollback()


def test_lengths_types_and_tampering(conn, keys):
    with pytest.raises(Exception, match="longer than 10"):
        add(conn, 1, "ABCDE1234FX")
    with pytest.raises(Exception, match="take str"):
        conn.execute(probe.insert().values(firm_id=1, pan=1234))
    add(conn, 1, PAN1)
    stored = raw(conn, "pan")[0]
    kid, body = stored[4:].split(":", 1)
    flipped = ("A" if body[0] != "A" else "B") + body[1:]
    conn.execute(text("UPDATE pii_probe SET pan = :v"), {"v": f"pd1:{kid}:{flipped}"})
    with pytest.raises(Exception, match="cannot be decrypted"):
        conn.execute(select(probe.c.pan)).all()
    # a PAN ciphertext does not open as another kind of value
    with pytest.raises(crypto.DecryptError):
        crypto_fields.siv_keyring().decrypt(stored, "something-else")


# ---------------------------------------------------------------- migration of existing rows

def test_migration_encrypts_plain_rows_resumes_and_a_second_run_is_a_no_op(conn, keys):
    for i in range(5):
        conn.execute(text("INSERT INTO pii_probe (firm_id, pan, account_no) VALUES (1, :p, :a)"),
                     {"p": f"ABCDE{1000 + i}F", "a": f"9000000000{i}"})
    conn.execute(text("INSERT INTO pii_probe (firm_id, pan, account_no) VALUES (1, NULL, '1234')"))
    # rows written before encryption still read back
    assert conn.execute(select(probe.c.pan).where(probe.c.id == 1)).scalar() == "ABCDE1000F"
    assert status(conn, PROBE_TARGETS)["pii_probe.pan"] == {"plain": 5, "current": 0, "older": 0}

    class Stop(Exception):
        pass

    def stop():
        raise Stop

    with pytest.raises(Stop):  # stopped after the first batch of two
        encrypt_existing(conn, batch=2, targets=PROBE_TARGETS[:1], logs=(), on_batch=stop)
    assert sum(p.startswith("pd1:") for p in raw(conn, "pan") if p) == 2
    first = encrypt_existing(conn, batch=2, targets=PROBE_TARGETS, logs=())  # resumes: only what is left
    assert first["pii_probe.pan"]["changed"] == 3 and first["pii_probe.account_no"]["changed"] == 6
    pans, accounts = raw(conn, "pan"), raw(conn, "account_no")
    assert all(p is None or p.startswith("pd1:") for p in pans)
    assert all(a.startswith("ac1:") for a in accounts) and accounts[-1].startswith("ac1::"), "a short number keeps nothing in clear"
    second = encrypt_existing(conn, batch=2, targets=PROBE_TARGETS, logs=())
    assert all(c["changed"] == 0 and c["checked"] == 0 for c in second.values())
    assert raw(conn, "pan") == pans and raw(conn, "account_no") == accounts
    assert conn.execute(select(probe.c.id).where(probe.c.pan == "ABCDE1003F")).scalars().all() == [4]
    assert conn.execute(select(probe.c.account_no).where(probe.c.id == 6)).scalar() == "1234"


def test_downgrade_puts_the_plain_values_back(conn, keys):
    add(conn, 1, PAN1, "50100012345678")
    conn.execute(text("INSERT INTO pii_probe (firm_id, pan, account_no) VALUES (1, :p, '777')"), {"p": PAN2})
    report = encrypt_pii.decrypt_existing(conn, targets=PROBE_TARGETS)
    assert report["pii_probe.pan"]["changed"] == 1 and report["pii_probe.account_no"]["changed"] == 1
    assert raw(conn, "pan") == [PAN1, PAN2] and raw(conn, "account_no") == ["50100012345678", "777"]


def test_migration_leaves_a_duplicate_alone_and_says_so(conn, keys):
    add(conn, 1, PAN1)  # encrypted by the new code
    conn.execute(text("INSERT INTO pii_probe (firm_id, pan) VALUES (1, :p)"), {"p": PAN1})  # plain, by old code
    report = encrypt_existing(conn, targets=PROBE_TARGETS[:1], logs=(), strict=False)
    assert report["pii_probe.pan"] == {"checked": 1, "changed": 0, "unreadable": 0, "clashes": 1}
    assert raw(conn, "pan")[1] == PAN1
    # the alembic revision's call (strict, the default) does not finish with a PAN left in clear
    with pytest.raises(NotMigrated, match="1 duplicates"):
        encrypt_existing(conn, targets=PROBE_TARGETS[:1], logs=())


def test_migration_refuses_while_the_models_still_use_plain_columns():
    if REAL:
        encrypt_pii.check_models()
    else:
        with pytest.raises(NotMigrated, match="clients.pan"):
            encrypt_pii.check_models()
    encrypt_pii.check_models(PROBE_TARGETS)  # a table the models do not know passes


def test_old_import_logs_are_masked_once(conn, keys):
    conn.execute(text("CREATE TEMP TABLE pii_log_probe (id serial PRIMARY KEY, log json, detail text) ON COMMIT DROP"))
    rows = [({"x": 1, "items": [{"row": 4, "message": f"new client Asha ({PAN1})"}]}, f"PAN {PAN2} is both"),
            ([{"message": "nothing here"}], "XXXXX1234X already masked"),
            (None, None)]
    for log_value, detail in rows:
        conn.execute(text("INSERT INTO pii_log_probe (log, detail) VALUES (CAST(:l AS json), :d)"),
                     {"l": json.dumps(log_value) if log_value is not None else None, "d": detail})
    targets = (LogTarget("pii_log_probe", "log", json=True), LogTarget("pii_log_probe", "detail", json=False))
    first = mask_logs(conn, targets=targets)
    assert first == {"pii_log_probe.log": {"checked": 1, "changed": 1}, "pii_log_probe.detail": {"checked": 1, "changed": 1}}
    stored = conn.execute(text("SELECT log::text, detail FROM pii_log_probe ORDER BY id")).all()
    assert PAN1 not in stored[0][0] and "XXXXX1234X" in stored[0][0] and stored[0][1] == "PAN XXXXX6789X is both"
    assert stored[1][1] == "XXXXX1234X already masked"
    assert all(c == {"checked": 0, "changed": 0} for c in mask_logs(conn, targets=targets).values())
    assert mask_logs(conn, targets=(LogTarget("no_such_table_here", "log", json=True),)) == {
        "no_such_table_here.log": {"checked": 0, "changed": 0}}


def test_import_logs_are_saved_masked():
    connection = engine.connect()
    outer = connection.begin()
    db = Session(bind=connection, join_transaction_mode="create_savepoint")
    try:
        firm = Firm(name="PII log firm")
        db.add(firm)
        db.flush()
        up = RtaUpload(firm_id=firm.id, rta="CAMS", filename="x.dbf", log=[{"row": 3, "message": f"new client A ({PAN1})"}])
        db.add(up)
        db.flush()
        stored = db.execute(text("SELECT log::text FROM rta_uploads WHERE id = :i"), {"i": up.id}).scalar()
        assert PAN1 not in stored and "XXXXX1234X" in stored
        up.log = [{"row": 0, "message": f"guardian PAN {PAN2}"}]
        db.flush()
        assert PAN2 not in db.execute(text("SELECT log::text FROM rta_uploads WHERE id = :i"), {"i": up.id}).scalar()
    finally:
        db.close()
        outer.rollback()
        connection.close()


def test_a_duplicate_pan_under_the_old_key_is_refused_during_rotation(conn, keys):
    k1, k2 = keys
    db = Session(bind=conn, join_transaction_mode="create_savepoint")
    first = ProbeRow(firm_id=1, pan=PAN1)
    other = ProbeRow(firm_id=1, pan=PAN2)
    db.add_all([first, other])
    db.flush()
    use_siv_keys([k2, k1])  # rotation under way: PAN1 is stored under k1, new writes use k2
    sp = db.begin_nested()
    db.add(ProbeRow(firm_id=1, pan=PAN1))
    with pytest.raises(IntegrityError):  # the database alone would have let it in
        db.flush()
    sp.rollback()
    sp = db.begin_nested()
    other.pan = PAN1  # an edit to an existing row too
    with pytest.raises(IntegrityError):
        db.flush()
    sp.rollback()
    db.add(ProbeRow(firm_id=2, pan=PAN1))  # another firm may have the same investor
    first.account_no = "50100012345678"  # a change that leaves the PAN alone
    db.flush()
    assert db.scalar(select(func.count()).select_from(probe).where(probe.c.pan == PAN1)) == 2
    db.close()


# ---------------------------------------------------------------- key rotation

def test_pan_key_rotation_keeps_lookups_working_throughout(conn, keys):
    k1, k2 = keys
    a = add(conn, 1, PAN1)
    old = raw(conn, "pan")[0]
    use_siv_keys([k2, k1])  # new key in front, old one kept
    assert conn.execute(select(probe.c.id).where(probe.c.pan == PAN1)).scalars().all() == [a], "found under the old key"
    b = add(conn, 1, PAN2)  # written under the new key
    assert raw(conn, "pan")[1].startswith(f"pd1:{crypto_fields.siv_keyring().current}:")
    assert conn.execute(select(probe.c.id).where(probe.c.pan.in_([PAN1, PAN2]))).scalars().all() == [a, b]
    assert status(conn, PROBE_TARGETS)["pii_probe.pan"] == {"plain": 0, "current": 1, "older": 1}
    moved = rotate(conn, targets=PROBE_TARGETS)
    assert moved["pii_probe.pan"]["changed"] == 1 and raw(conn, "pan")[0] != old
    assert rotate(conn, targets=PROBE_TARGETS)["pii_probe.pan"]["changed"] == 0
    use_siv_keys([k2])  # old key dropped
    assert conn.execute(select(probe.c.pan).order_by(probe.c.id)).scalars().all() == [PAN1, PAN2]
    assert conn.execute(select(probe.c.id).where(probe.c.pan == PAN1)).scalars().all() == [a]


def test_account_numbers_move_with_the_data_keys(conn, keys):
    old_key, new_key = crypto.new_key(), crypto.new_key()
    crypto.use_keys([old_key], "x" * 32)
    add(conn, 1, None, "50100012345678")
    crypto.use_keys([new_key, old_key], "x" * 32)
    assert status(conn, PROBE_TARGETS)["pii_probe.account_no"] == {"plain": 0, "current": 0, "older": 1}
    assert rotate(conn, targets=PROBE_TARGETS)["pii_probe.account_no"]["changed"] == 1
    crypto.use_keys([new_key], "x" * 32)
    assert conn.execute(select(probe.c.account_no)).scalar() == "50100012345678"
    assert raw(conn, "account_no")[0].startswith("ac1:5678:")


def test_unreadable_rows_are_counted_not_lost(conn, keys):
    add(conn, 1, PAN1)
    use_siv_keys([new_siv_key()])  # a key that never made it
    report = rotate(conn, targets=PROBE_TARGETS[:1])
    assert report["pii_probe.pan"]["unreadable"] == 1 and report["pii_probe.pan"]["changed"] == 0


# ---------------------------------------------------------------- settings

def test_production_needs_its_own_pii_key(monkeypatch):
    assert crypto_fields.problems("dev") == []
    monkeypatch.setenv("PII_SIV_KEYS", "")
    assert any("PII_SIV_KEYS must be set" in p for p in crypto_fields.problems("prod"))
    monkeypatch.setenv("PII_SIV_KEYS", "not-a-key")
    assert any("not a 64-byte" in p for p in crypto_fields.problems("staging"))
    monkeypatch.setenv("PII_SIV_KEYS", f"{new_siv_key()},{new_siv_key()}")
    assert crypto_fields.problems("prod") == []


def test_keys_are_not_derived_without_the_development_opt_in():
    s = crypto_fields.PiiSettings(siv_keys="")
    with pytest.raises(RuntimeError, match="PII_SIV_KEYS unset"):
        crypto_fields._siv_from(s, crypto.CryptoSettings(allow_dev_keys=False, jwt_secret="j" * 40))
    ring = crypto_fields._siv_from(s, crypto.CryptoSettings(allow_dev_keys=True, jwt_secret="j" * 40))
    again = crypto_fields._siv_from(s, crypto.CryptoSettings(allow_dev_keys=True, jwt_secret="j" * 40))
    assert ring.encrypt(PAN1, "pan") == again.encrypt(PAN1, "pan")


# ---------------------------------------------------------------- masking

def test_masks():
    assert mask_pan(PAN1) == "XXXXX1234X" and mask_pan("abcde1234f") == "XXXXX1234X"
    assert mask_pan("SHORT") == "XXXXXXXXXX" and mask_pan(None) is None and mask_pan("") == ""
    assert mask_account("50100012345678") == "•••• 5678" and mask_account("1234") == "••••"
    assert mask_account("•••• 5678") == "•••• 5678" and mask_account("XXXX5678") == "XXXX5678"
    body = {"client": {"pan": PAN1, "has_pan": True, "name": "Asha"},
            "people": [{"guardian_pan": PAN2, "folio_pan": None}],
            "banks": [{"id": 3, "account_no": "50100012345678", "bank_account_id": 7, "account": "3012345678"}],
            "log": f"new client Asha ({PAN1})", "count": 2}
    out = mask_payload(body)
    assert out["client"] == {"pan": "XXXXX1234X", "has_pan": True, "name": "Asha"}
    assert out["people"] == [{"guardian_pan": "XXXXX6789X", "folio_pan": None}]
    assert out["banks"] == [{"id": 3, "account_no": "•••• 5678", "bank_account_id": 7, "account": "•••• 5678"}]
    assert out["log"] == "new client Asha (XXXXX1234X)" and out["count"] == 2
    assert PAN1 not in json.dumps(out)


def test_support_sessions_get_masked_answers(monkeypatch):
    app = FastAPI()
    app.add_middleware(MaskPiiMiddleware)

    @app.get("/api/thing")
    def thing():
        return {"pan": PAN1, "account_no": "50100012345678"}

    @app.get("/api/text")
    def plain():
        return PlainTextResponse(f"PAN {PAN1}")

    @app.get("/api/raw")
    def raw_json():
        return JSONResponse({"items": [{"pan": PAN2}]})

    c = TestClient(app)
    monkeypatch.setattr(crypto_fields, "_is_support", lambda scope: False)
    assert c.get("/api/thing").json() == {"pan": PAN1, "account_no": "50100012345678"}
    monkeypatch.setattr(crypto_fields, "_is_support", lambda scope: True)
    r = c.get("/api/thing")
    assert r.json() == {"pan": "XXXXX1234X", "account_no": "•••• 5678"}
    assert int(r.headers["content-length"]) == len(r.content)
    assert c.get("/api/raw").json() == {"items": [{"pan": "XXXXX6789X"}]}
    assert c.get("/api/text").text == "PAN XXXXX1234X"


def _support_app(monkeypatch) -> TestClient:
    app = FastAPI()
    app.add_middleware(MaskPiiMiddleware)
    sheet = f"Name,PAN,Bank account no,Note\r\nAsha,{PAN1},50100012345678,guardian {PAN2}\r\nRavi,,1234,\r\n"

    @app.get("/api/export.csv")
    def export_csv():
        return Response(sheet, media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": 'attachment; filename="x.csv"'})

    @app.get("/api/package.xlsx")
    def package_xlsx():
        wb = Workbook()
        ws = wb.active
        ws.append(["Tax package"])
        ws.append(["Investor", "PAN", "Account no"])
        ws.append(["Asha", PAN1, 50100012345678])
        buf = io.BytesIO()
        wb.save(buf)
        return Response(buf.getvalue(), media_type=crypto_fields.XLSX)

    @app.get("/api/statement.pdf")
    def statement():
        return Response(b"%PDF-1.7 " + PAN1.encode(), media_type="application/pdf")

    @app.get("/api/files/9/download")
    def stored_scan():
        return Response(b"\x89PNG", media_type="image/png", headers={"Content-Disposition": 'attachment; filename="pan.png"'})

    @app.get("/api/public/brand-icon")
    def icon():
        return Response(b"\x89PNG", media_type="image/png")

    app.state.received = []

    @app.patch("/api/clients/1")
    async def echo(request: FastRequest):
        app.state.received.append(await request.json())
        return {"ok": True}

    monkeypatch.setattr(crypto_fields, "_is_support", lambda scope: True)
    return TestClient(app)


def test_support_sessions_get_downloads_masked_or_refused(monkeypatch):
    c = _support_app(monkeypatch)
    r = c.get("/api/export.csv")
    assert r.status_code == 200 and int(r.headers["content-length"]) == len(r.content)
    assert r.text == "Name,PAN,Bank account no,Note\r\nAsha,XXXXX1234X,•••• 5678,guardian XXXXX6789X\r\nRavi,,••••,\r\n"
    wb = load_workbook(io.BytesIO(c.get("/api/package.xlsx").content))
    assert [list(r) for r in wb.active.iter_rows(values_only=True)][1:] == [["Investor", "PAN", "Account no"],
                                                                            ["Asha", "XXXXX1234X", "•••• 5678"]]
    for path in ("/api/statement.pdf", "/api/files/9/download"):
        r = c.get(path)
        assert r.status_code == 403 and "support access" in r.json()["detail"] and PAN1 not in r.text
    assert c.get("/api/public/brand-icon").content == b"\x89PNG", "an icon is not a download"
    monkeypatch.setattr(crypto_fields, "_is_support", lambda scope: False)
    assert PAN1 in c.get("/api/export.csv").text and c.get("/api/statement.pdf").status_code == 200


def test_a_support_session_never_follows_a_redirect_to_a_signed_file(monkeypatch):
    """The backstop to the routes' own checks: a redirect off-site or to a presigned storage address is refused."""
    from fastapi.responses import RedirectResponse

    app = FastAPI()
    app.add_middleware(MaskPiiMiddleware)
    s3 = "https://bucket.s3.ap-south-1.amazonaws.com/1/export/x.zip?X-Amz-Credential=a&X-Amz-Signature=b"

    @app.get("/api/to-s3")
    def to_s3():
        return RedirectResponse(s3, status_code=307)

    @app.get("/api/to-signed-here")
    def to_signed_here():
        return RedirectResponse("/files/x.zip?x-amz-signature=b", status_code=302)

    @app.get("/api/to-other-site")
    def to_other_site():
        return RedirectResponse("//elsewhere.example/x.zip", status_code=303)

    @app.get("/api/to-login")
    def to_login():
        return RedirectResponse("/login", status_code=303)

    monkeypatch.setattr(crypto_fields, "_is_support", lambda scope: True)
    c = TestClient(app)
    for path in ("/api/to-s3", "/api/to-signed-here", "/api/to-other-site"):
        r = c.get(path, follow_redirects=False)
        assert r.status_code == 403 and r.json()["detail"] == crypto_fields.NOT_IN_SUPPORT, path
        assert "location" not in r.headers and "Signature" not in r.text
    r = c.get("/api/to-login", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login", "a redirect within the site is fine"
    monkeypatch.setattr(crypto_fields, "_is_support", lambda scope: False)
    assert c.get("/api/to-s3", follow_redirects=False).headers["location"] == s3
    assert crypto_fields.leaves_the_api(307, "HTTPS://x.test/a") and not crypto_fields.leaves_the_api(200, "https://x.test")


def test_a_support_session_never_writes_a_mask_back(monkeypatch):
    c = _support_app(monkeypatch)
    sent = {"name": "Asha M", "pan": "XXXXX1234X", "banks": [{"account_no": "•••• 5678", "ifsc": "HDFC0000001"}],
            "guardian_pan": "xxxxxxxxxx"}
    assert c.patch("/api/clients/1", json=sent).status_code == 200
    typed = {"name": "Asha M", "pan": PAN1, "account_no": "50100012345678"}
    assert c.patch("/api/clients/1", json=typed).status_code == 200
    assert c.app.state.received == [{"name": "Asha M", "banks": [{"ifsc": "HDFC0000001"}]}, typed], \
        "masks dropped; values typed again kept"


# ---------------------------------------------------------------- the clients API

@pytest.fixture
def api_db(request):
    from app.main import app

    if REAL:
        request.getfixturevalue("real_tables")  # on the throwaway database: the columns widened first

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


def _family(db: Session):
    from app.models import Family

    tag = secrets.token_hex(4)
    password = secrets.token_urlsafe(12)
    firm = Firm(name=f"PII family {tag}")
    db.add(firm)
    db.flush()
    family = Family(firm_id=firm.id, name="Shah family")
    db.add(family)
    db.flush()
    head = Client(firm_id=firm.id, family_id=family.id, name="Head Shah", pan=_pan(), is_family_head=True)
    member = Client(firm_id=firm.id, family_id=family.id, name="Member Shah", pan=_pan())
    db.add_all([head, member])
    db.flush()
    pw = hash_password(password)
    partner = User(firm_id=firm.id, email=f"pii-partner-{tag}@clients.test", name="P", role="partner", password_hash=pw)
    login = User(firm_id=firm.id, email=f"pii-head-{tag}@clients.test", name="Head Shah", role="client",
                 client_id=head.id, password_hash=pw)
    db.add_all([partner, login])
    db.flush()
    return head, member, partner, login, password


def _sign_in(app, email: str, password: str) -> TestClient:
    c = TestClient(app)
    assert c.post("/api/auth/login", json={"email": email, "password": password}).status_code == 200
    return c


def test_a_family_head_sees_members_pans_masked(api_db):
    from app.main import app

    head, member, _partner, login, password = _family(api_db)
    me = _sign_in(app, login.email, password)
    assert me.get(f"/api/clients/{head.id}").json()["pan"] == head.pan, "their own record in full"
    assert me.get(f"/api/clients/{member.id}").json()["pan"] == mask_pan(member.pan)


def test_a_masked_pan_sent_back_leaves_the_real_one(api_db, monkeypatch):
    from app.main import app

    head, member, partner, _login, password = _family(api_db)
    office = _sign_in(app, partner.email, password)
    r = office.patch(f"/api/clients/{member.id}", json={"name": "Member Shah Jr", "pan": mask_pan(member.pan)})
    assert r.status_code == 200, r.text
    api_db.expire_all()
    assert api_db.get(Client, member.id).pan == member.pan and api_db.get(Client, member.id).name == "Member Shah Jr"
    # through the support-session middleware: shown masked, the form's full save keeps the real PAN
    support = TestClient(MaskPiiMiddleware(app))
    support.cookies = office.cookies
    monkeypatch.setattr(crypto_fields, "_is_support", lambda scope: True)
    shown = support.get(f"/api/clients/{head.id}").json()
    assert shown["pan"] == mask_pan(head.pan)
    r = support.patch(f"/api/clients/{head.id}", json={"name": "Head Shah", "pan": shown["pan"], "email": "h@x.test"})
    assert r.status_code == 200, r.text
    api_db.expire_all()
    assert api_db.get(Client, head.id).pan == head.pan


def test_a_normal_session_is_not_a_support_session():
    assert crypto_fields._is_support({"type": "http", "path": "/api/x", "headers": [], "query_string": b""}) is False


# ---------------------------------------------------------------- the real tables

def _rta_build():
    spec = importlib.util.spec_from_file_location("rta_txn_build_pii", Path(__file__).parent / "fixtures" / "rta_txn" / "build.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def sandbox(real_tables):
    connection = engine.connect()
    outer = connection.begin()
    session = Session(bind=connection, join_transaction_mode="create_savepoint", expire_on_commit=False)
    yield session
    session.close()
    outer.rollback()
    connection.close()


def _pan() -> str:
    return "".join(secrets.choice("ABCDEFGHJK") for _ in range(5)) + f"{secrets.randbelow(10000):04d}" + "Z"


@needs_real
def test_real_rows_are_ciphertext_and_the_second_run_changes_nothing(real_tables, sandbox):
    firm = Firm(name="PII test firm")
    sandbox.add(firm)
    sandbox.flush()
    c = Client(firm_id=firm.id, name="Cipher Person", pan=_pan())
    sandbox.add(c)
    sandbox.flush()
    sandbox.add(BankAccount(client_id=c.id, bank_name="HDFC Bank", account_no="50100012345678", ifsc="HDFC0000001"))
    sandbox.flush()
    plain = sandbox.scalar(text("SELECT count(*) FROM clients WHERE pan IS NOT NULL AND pan NOT LIKE 'pd1:%'"))
    plain_acc = sandbox.scalar(text("SELECT count(*) FROM bank_accounts WHERE account_no NOT LIKE 'ac1:%'"))
    assert (plain, plain_acc) == (0, 0)
    stored = sandbox.scalar(text("SELECT pan FROM clients WHERE id = :i"), {"i": c.id})
    assert stored.startswith("pd1:") and c.pan not in stored
    assert sandbox.scalar(text("SELECT account_no FROM bank_accounts WHERE client_id = :i"), {"i": c.id}).startswith("ac1:5678:")
    sandbox.expire_all()
    assert sandbox.get(Client, c.id).pan == c.pan
    again = encrypt_existing(sandbox.connection())
    assert all(v["changed"] == 0 for v in again.values()), again


@needs_real
def test_registrar_imports_still_find_the_client_by_pan(sandbox):
    from app.services.rta.feed_common import FirmLookups
    from app.services.rta.transactions import apply_transactions

    build = _rta_build()
    firm = Firm(name="PII RTA firm")
    sandbox.add(firm)
    sandbox.flush()
    sandbox.add(Arn(firm_id=firm.id, code=build.ARN, holder_name="Test", is_primary=True))
    known = Client(firm_id=firm.id, name="Known Investor", pan=build.PAN_A)
    sandbox.add(known)
    sandbox.flush()
    scheme = sandbox.scalar(select(Scheme).where(Scheme.amc_id.is_not(None)).order_by(Scheme.id).limit(1))
    table = build.cams(build.cams_row("P1", "71", "01-OCT-2026", "P", "Purchase", "10.0000", "100.00", "10.0000",
                                      name="Someone Else Typed"))
    result = apply_transactions(sandbox, firm.id, "CAMS", table, lambda ref: scheme, (build.ARN,), today=date(2026, 11, 30))
    assert result.errors == 0, result.log
    clients = list(sandbox.scalars(select(Client).where(Client.firm_id == firm.id)))
    assert [c.id for c in clients] == [known.id], "matched by PAN, no second client made"
    # the master and SIP readers' lookup, and a fresh read of the same PAN
    assert FirmLookups(sandbox, firm.id).client_by_pan(build.PAN_A).id == known.id
    assert FirmLookups(sandbox, firm.id).client_by_pan(build.PAN_B) is None


@needs_real
def test_cas_imports_still_match_folios_to_family_members_by_pan(sandbox):
    from app.services.cas_import import import_cas

    firm = Firm(name="PII CAS firm")
    sandbox.add(firm)
    sandbox.flush()
    head = Client(firm_id=firm.id, name="Head", pan=_pan())
    spouse = Client(firm_id=firm.id, name="Spouse", pan=_pan())
    sandbox.add_all([head, spouse])
    sandbox.flush()
    sandbox.expire_all()
    family = list(sandbox.scalars(select(Client).where(Client.firm_id == firm.id).order_by(Client.id)))
    data = {"folios": [{"PAN": spouse.pan, "folio": "123/45", "schemes": []},
                       {"PAN": "ZZZZZ9999Z", "folio": "999/1", "schemes": []}]}
    result = import_cas(sandbox, data, family[0], family)
    assert result.skipped == ["Folio 999/1: belongs to PAN ZZZ…, not this investor or their family"]


@needs_real
def test_office_lookups_by_pan_still_work(sandbox):
    from app.services import client_import

    firm = Firm(name="PII lookup firm")
    sandbox.add(firm)
    sandbox.flush()
    p = _pan()
    c = Client(firm_id=firm.id, name="Lookup Person", pan=p)
    sandbox.add(c)
    sandbox.flush()
    assert sandbox.scalar(select(Client.id).where(Client.firm_id == firm.id, Client.pan == p)) == c.id
    assert sandbox.scalars(select(Client.id).where(Client.firm_id == firm.id, Client.pan.in_([p, _pan()]))).all() == [c.id]
    assert client_import.PAN_RE.match(p)
    sp = sandbox.begin_nested()
    with pytest.raises(IntegrityError):
        sandbox.add(Client(firm_id=firm.id, name="Same PAN", pan=p))
        sandbox.flush()
    sp.rollback()
