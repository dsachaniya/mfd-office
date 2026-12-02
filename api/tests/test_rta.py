"""RTA level 1: registrar files uploaded, kept, read by the `rta.ingest_file` job and imported.

Every test runs inside one database transaction that is rolled back at the end, and files are kept
in a temporary folder, so nothing these tests make (uploads, files, jobs, passwords, transactions,
clients, a second firm) is ever committed or seen by anyone else reading the seeded database.
The job is run by calling its handler with the test's session (a worker could not see the
uncommitted rows)."""

from __future__ import annotations

import csv
import importlib.util
import io
import secrets
from datetime import date, timedelta
from pathlib import Path

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db import engine, get_db
from app.integrations.filestore import save_file
from app.integrations.storage import LocalDisk, use_storage
from app.jobs import Fatal, registry
from app.jobs.registry import JobContext
from app.main import app
from app.model_parts.jobs import Job
from app.model_parts.rta_intake import RtaPassword, RtaUploadFile
from app.models import Arn, Client, Firm, Folio, RtaUpload, Scheme, Transaction, User
from app.services import rta_import
from app.services.rta import detect_feed, open_upload, pipeline

API = Path(__file__).resolve().parents[1]
SAMPLES = API / "app" / "sample_data"

_spec = importlib.util.spec_from_file_location("rta_make_fixtures_p07", Path(__file__).parent / "fixtures" / "rta_files" / "make_fixtures.py")
mf = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mf)


@pytest.fixture(autouse=True)
def sandbox(tmp_path):
    connection = engine.connect()
    outer = connection.begin()
    session = Session(bind=connection, join_transaction_mode="create_savepoint", expire_on_commit=False)

    def override():
        yield session

    app.dependency_overrides[get_db] = override
    use_storage(LocalDisk(tmp_path / "files"))
    yield session
    use_storage(None)
    app.dependency_overrides.pop(get_db, None)
    session.close()
    outer.rollback()
    connection.close()


# ---------------------------------------------------------------- helpers

def firm_of(db: Session) -> int:
    from app.config import settings

    return db.scalar(select(User.firm_id).where(User.email == settings.seed_partner_email))


def holding(db: Session, firm_id: int, skip: int = 0):
    """A folio of the firm with a scheme it holds that has an ISIN: (folio, scheme, client, ARN code)."""
    row = db.execute(
        select(Folio, Scheme, Client)
        .join(Client, Client.id == Folio.client_id).join(Transaction, Transaction.folio_id == Folio.id)
        .join(Scheme, Scheme.id == Transaction.scheme_id)
        .where(Client.firm_id == firm_id, Scheme.isin.is_not(None), Client.pan.is_not(None), Scheme.amc_id == Folio.amc_id)
        .group_by(Folio.id, Scheme.id, Client.id).order_by(Folio.id, Scheme.id).offset(skip).limit(1)
    ).one()
    arn = db.scalar(select(Arn.code).where(Arn.firm_id == firm_id).order_by(Arn.is_primary.desc(), Arn.id).limit(1))
    return (*row, arn)


WBR2_FIELDS = [
    ("USRTRXNO", "C", 14, 0), ("TRXNNO", "C", 14, 0), ("FOLIO_NO", "C", 20, 0), ("PRODCODE", "C", 8, 0),
    ("SCHEME_COD", "C", 8, 0), ("ISIN", "C", 12, 0), ("INVNAME", "C", 40, 0), ("PANNO", "C", 10, 0),
    ("TRADDATE", "D", 8, 0), ("TRXNTYPE", "C", 6, 0), ("TRXNMODE", "C", 2, 0), ("TRXN_NATUR", "C", 30, 0),
    ("UNITS", "N", 16, 4), ("AMOUNT", "N", 16, 2), ("NAV", "N", 12, 4), ("BROKCODE", "C", 14, 0),
]


def wbr2_rows(db: Session, firm_id: int, foreign: int = 0) -> list[dict[str, str]]:
    folio, scheme, client, arn = holding(db, firm_id)
    serial = secrets.randbelow(10**9)
    nav = (scheme.nav or 10)
    day = date.today() - timedelta(days=3)
    rows = []
    for i, (kind, nature, amount) in enumerate([("P", "Purchase", 5000), ("SIN", "Systematic Investment", 2500)]
                                               + [("P", "Purchase", 1000)] * foreign):
        units = round(amount / float(nav), 4)
        rows.append({
            "USRTRXNO": f"7{serial}{i:02d}", "TRXNNO": f"8{serial}{i:02d}", "FOLIO_NO": folio.folio_no, "PRODCODE": "",
            "SCHEME_COD": "", "ISIN": scheme.isin, "INVNAME": client.name, "PANNO": client.pan,
            "TRADDATE": (day - timedelta(days=i)).isoformat(), "TRXNTYPE": kind, "TRXNMODE": "N", "TRXN_NATUR": nature,
            "UNITS": f"{units:.4f}", "AMOUNT": f"{amount:.2f}", "NAV": f"{float(nav):.4f}",
            "BROKCODE": arn if i < 2 else "ARN-999999",
        })
    return rows


def send(client, *files: tuple[str, bytes]):
    return client.post("/api/rta/upload", files=[("files", (name, data, "application/octet-stream")) for name, data in files])


def run_job(db: Session, job_id: int) -> dict:
    """Run a queued rta.ingest_file job through its handler, as a worker would."""
    job = db.get(Job, job_id)
    assert job.kind == "rta.ingest_file" and job.status == "queued"
    ctx = JobContext(job_id=job.id, kind=job.kind, firm_id=job.firm_id, payload=job.payload, attempt=1, db=db)
    return registry.get(job.kind).fn(ctx)


def upload_and_run(client, db: Session, name: str, data: bytes) -> dict:
    r = send(client, (name, data))
    assert r.status_code == 200, r.text
    body = r.json()["files"][0]
    run_job(db, body["job_id"])
    detail = client.get(f"/api/rta/uploads/{body['upload_id']}")
    assert detail.status_code == 200, detail.text
    return {**detail.json(), "_upload": body}


# ---------------------------------------------------------------- end to end

def test_password_zip_with_wbr2_dbf_imports_through_the_job_and_again_imports_nothing(partner, sandbox):
    db = sandbox
    firm_id = firm_of(db)
    rows = wbr2_rows(db, firm_id, foreign=1)
    dbf = mf.write_dbf(WBR2_FIELDS, rows)
    zipped = mf.aes_zip({"WBR2_SYNTHETIC.dbf": dbf}, "zip-pass-77")

    saved = partner.post("/api/rta/passwords", json={"rta": "CAMS", "label": "CAMS mailback", "password": "zip-pass-77"})
    assert saved.status_code == 201, saved.text
    assert saved.json()["hint"] == "77" and "zip-pass-77" not in saved.text

    r = send(partner, ("mailback.zip", zipped))
    assert r.status_code == 200, r.text
    first = r.json()
    assert len(first["job_ids"]) == 1 and first["files"][0]["duplicate"] is False
    upload_id, job_id = first["upload_ids"][0], first["job_ids"][0]
    queued = partner.get(f"/api/rta/uploads/{upload_id}").json()
    assert queued["status"] == "queued" and queued["job"]["id"] == job_id and queued["job"]["status"] == "queued"
    assert db.get(Job, job_id).firm_id == firm_id and db.get(Job, job_id).payload == {"upload_id": upload_id}
    stored = db.get(RtaUploadFile, upload_id).stored_file_id
    assert stored and partner.get(f"/api/files/{stored}").json()["kind"] == "rta_raw"

    result = run_job(db, job_id)
    assert result["status"] == "processed" and result["imported"] == 2 and result["quarantined"] == 1

    d = partner.get(f"/api/rta/uploads/{upload_id}").json()
    assert d["status"] == "processed" and d["rta"] == "CAMS" and d["feed_kind"] == "cams_wbr2"
    assert (d["total_rows"], d["imported"], d["duplicates"], d["errors"], d["quarantined"]) == (3, 2, 0, 0, 1)
    assert d["passwords_used"] == ["CAMS mailback"]
    table = d["tables"][0]
    assert table["kind"] == "cams_wbr2" and table["source"].endswith("WBR2_SYNTHETIC.dbf") and table["format"] == "dbf"
    assert table["counts"]["imported"] == 2 and table["date_order_basis"] in ("proven", "checked", "guessed", "none")
    q = d["quarantined_rows"]
    assert len(q) == 1 and q[0]["broker"] == "ARN-999999" and "not one of the firm's ARNs" in q[0]["reason"]
    assert d["reconciliation"] and all(r["status"] in ("no_balance", "match", "opened", "mismatch") for r in d["reconciliation"])
    written = partner.get(f"/api/rta/uploads/{upload_id}/rows").json()
    assert sorted(t["type"] for t in written) == ["purchase", "sip"] and all(t["counts"] for t in written)
    assert db.get(RtaPassword, saved.json()["id"]).last_used_at is not None

    # the job may run again (a retry): a finished upload is left as it is
    assert run_job_again(db, job_id)["imported"] == 2
    assert db.scalar(select(func.count()).select_from(Transaction).where(Transaction.upload_id == upload_id)) == 2

    # the same file once more: kept once, read again, nothing new
    again = send(partner, ("mailback.zip", zipped)).json()["files"][0]
    assert again["duplicate"] is True and again["stored_file_id"] == stored and "uploaded before" in again["message"]
    run_job(db, again["job_id"])
    d2 = partner.get(f"/api/rta/uploads/{again['upload_id']}").json()
    assert d2["status"] == "processed" and d2["imported"] == 0 and d2["duplicates"] == 2 and d2["quarantined"] == 1

    summary = partner.get("/api/rta/summary").json()
    cams = summary["rtas"]["CAMS"]
    assert cams["last_file"]["id"] == again["upload_id"] and cams["transactions"] >= 2
    assert cams["last_transaction_date"] == max(r["TRADDATE"] for r in rows[:2])
    assert summary["last_import_at"] is not None and summary["quarantined"] >= 2


def run_job_again(db: Session, job_id: int) -> dict:
    job = db.get(Job, job_id)
    ctx = JobContext(job_id=job.id, kind=job.kind, firm_id=job.firm_id, payload=job.payload, attempt=2, db=db)
    return registry.get(job.kind).fn(ctx)


def test_a_password_zip_without_its_password_fails_then_reprocess_reads_it(partner, sandbox):
    db = sandbox
    rows = wbr2_rows(db, firm_of(db))
    zipped = mf.aes_zip({"WBR2.dbf": mf.write_dbf(WBR2_FIELDS, rows)}, "later-pass")
    d = upload_and_run(partner, db, "cams.zip", zipped)
    assert d["status"] == "failed" and d["needs_password"] is True and "password" in d["error"]
    assert d["imported"] == 0 and "RTA passwords" in d["log"][0]["message"]

    pw = partner.post("/api/rta/passwords", json={"label": "Later", "password": "later-pass"}).json()
    test = partner.post(f"/api/rta/passwords/{pw['id']}/test", data={"upload_id": str(d["id"])})
    assert test.status_code == 200 and test.json()["opens"] is True
    wrong = partner.post("/api/rta/passwords", json={"label": "Wrong", "password": "nope-nope"}).json()
    assert partner.post(f"/api/rta/passwords/{wrong['id']}/test",
                        files={"file": ("cams.zip", zipped, "application/zip")}).json()["opens"] is False
    plain = partner.post(f"/api/rta/passwords/{wrong['id']}/test", files={"file": ("a.csv", b"a,b\n1,2\n", "text/csv")}).json()
    assert plain["opens"] is None and "not password protected" in plain["message"]

    again = partner.post(f"/api/rta/uploads/{d['id']}/reprocess")
    assert again.status_code == 200, again.text
    run_job(db, again.json()["job_id"])
    d2 = partner.get(f"/api/rta/uploads/{again.json()['upload_id']}").json()
    assert d2["status"] == "processed" and d2["imported"] == 2 and d2["reprocess_of"] == d["id"]

    listed = partner.get("/api/rta/passwords").json()
    assert {p["label"] for p in listed} >= {"Later", "Wrong"} and all("password" not in p and "secret" not in p for p in listed)
    assert partner.delete(f"/api/rta/passwords/{wrong['id']}").status_code == 200
    assert wrong["id"] not in {p["id"] for p in partner.get("/api/rta/passwords").json()}


def test_unknown_layout_shows_the_missing_columns(partner, sandbox):
    d = upload_and_run(partner, sandbox, "mystery.csv", b"FOLIO_NO,SOMETHING,ELSE\n123,a,b\n456,c,d\n")
    assert d["status"] == "failed"
    table = d["tables"][0]
    assert table["status"] == "unknown" and table["kind"] == "unknown" and table["closest"]
    assert table["missing_columns"] and table["missing_columns"][0] in table["message"]
    assert "missing" in d["log"][0]["message"] and table["missing_columns"][0] in d["log"][0]["message"]


def test_a_foreign_arn_is_quarantined_in_a_csv_and_a_master_file(partner, sandbox):
    db = sandbox
    firm_id = firm_of(db)
    folio, _scheme, client, arn = holding(db, firm_id)
    text = partner.get("/api/rta/sample/cams").text
    lines = list(csv.reader(io.StringIO(text)))
    head, body = lines[0], lines[1:]
    assert len(body) >= 2
    body[0][head.index("BROKCODE")] = "ARN-424242"
    buf = io.StringIO()
    csv.writer(buf, lineterminator="\n").writerows([head, *body])
    master_head = ["FOLIO_NO", "INV_NAME", "ADDRESS1", "PINCODE", "PAN_NO", "EMAIL", "BROKER_CODE", "CITY"]
    master = [master_head,
              [folio.folio_no, client.name, "1 Test Road", "400001", client.pan, "", arn, "Mumbai"],
              ["9988776655", "Someone Else", "2 Other Road", "560001", "ZZZPE1234Q", "x@example.test", "ARN-424242", "Pune"]]
    mbuf = io.StringIO()
    csv.writer(mbuf, lineterminator="\n").writerows(master)
    zipped = mf.plain_zip({"WBR2_part.csv": buf.getvalue().encode(), "WBR9_master.csv": mbuf.getvalue().encode()})

    d = upload_and_run(partner, db, "two.zip", zipped)
    assert d["feed_kind"] == "mixed" and d["file_type"] == "mixed", d["tables"]
    kinds = {t["kind"]: t for t in d["tables"]}
    assert set(kinds) == {"cams_wbr2", "cams_wbr9"}
    assert kinds["cams_wbr2"]["counts"]["quarantined"] == 1 and kinds["cams_wbr2"]["counts"]["imported"] == len(body) - 1
    assert kinds["cams_wbr9"]["counts"]["quarantined"] == 1 and kinds["cams_wbr9"]["counts"]["total"] == 1
    assert d["quarantined"] == 2 and {q["feed"] for q in d["quarantined_rows"]} == {"transactions", "master"}
    assert all(q["broker"] == "ARN-424242" for q in d["quarantined_rows"])
    assert db.scalar(select(func.count()).select_from(Client).where(Client.firm_id == firm_id, Client.pan == "ZZZPE1234Q")) == 0
    written = partner.get(f"/api/rta/uploads/{d['id']}/rows").json()
    assert len(written) == len(body) - 1


@pytest.mark.parametrize("rta", ["cams", "kfintech"])
def test_sample_imports_cleanly_then_is_all_duplicates_and_can_be_deleted(partner, sandbox, rta):
    db = sandbox
    got = partner.get(f"/api/rta/sample/{rta}")
    assert got.status_code == 200 and "attachment" in got.headers["content-disposition"] and "SYNTHETIC" in got.headers["content-disposition"]
    rows = list(csv.DictReader(io.StringIO(got.text)))
    assert len(rows) >= 4
    before = db.scalar(select(func.count()).select_from(Transaction))

    a = upload_and_run(partner, db, f"{rta}.csv", got.text.encode())
    assert a["status"] == "processed", a["log"]
    assert a["feed_kind"] == ("cams_wbr2" if rta == "cams" else "kfin_txn_format1")
    assert (a["total_rows"], a["imported"], a["duplicates"], a["errors"], a["quarantined"]) == (len(rows), len(rows), 0, 0, 0)
    assert a["new_clients"] == 0 and a["new_folios"] == 0
    assert db.scalar(select(func.count()).select_from(Transaction)) == before + len(rows)

    b = upload_and_run(partner, db, f"{rta} again.csv", got.text.encode())
    assert b["imported"] == 0 and b["duplicates"] == len(rows) and b["errors"] == 0

    history = partner.get("/api/rta/uploads").json()
    assert [h["id"] for h in history[:2]] == [b["id"], a["id"]]

    gone = partner.delete(f"/api/rta/uploads/{a['id']}")
    assert gone.status_code == 200 and gone.json()["transactions_removed"] == len(rows)
    assert gone.json()["file_deleted"] is False  # the second upload still reads the same file
    assert db.scalar(select(func.count()).select_from(Transaction)) == before
    assert partner.get(f"/api/rta/uploads/{a['id']}").status_code == 404
    assert partner.delete(f"/api/rta/uploads/{b['id']}").json()["file_deleted"] is True


def test_reversal_rows_are_labelled_and_deleting_the_reversal_restores_the_original(partner, sandbox):
    db = sandbox
    rows = wbr2_rows(db, firm_of(db))
    first = upload_and_run(partner, db, "WBR2_a.dbf", mf.write_dbf(WBR2_FIELDS, rows))
    assert first["imported"] == 2
    undo = dict(rows[0], TRXNNO=rows[0]["TRXNNO"] + "9", TRXNTYPE="PR", TRXNMODE="R", TRXN_NATUR="Purchase Reversal",
                TRADDATE=(date.today() - timedelta(days=1)).isoformat())
    second = upload_and_run(partner, db, "WBR2_b.dbf", mf.write_dbf(WBR2_FIELDS, [undo]))
    labels = {t["type"]: t["type_label"] for t in partner.get(f"/api/rta/uploads/{second['id']}/rows").json()}
    assert labels == {"reversal": "Reversal"}
    undone = {t["type"]: t for t in partner.get(f"/api/rta/uploads/{first['id']}/rows").json()}
    assert undone["reversed"]["type_label"] == "Reversed" and undone["reversed"]["counts"] is False

    out = partner.delete(f"/api/rta/uploads/{second['id']}").json()
    assert out["originals_restored"] == 1 and out["transactions_removed"] == 1
    assert sorted(t["type"] for t in partner.get(f"/api/rta/uploads/{first['id']}/rows").json()) == ["purchase", "sip"]


def csv_bytes(rows: list[dict[str, str]]) -> bytes:
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=list(rows[0]), lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    return buf.getvalue().encode()


def new_holding_row(db: Session, firm_id: int, serial: str, day: date, units: str, **more) -> dict[str, str]:
    """A WBR2 row for an invented investor on an invented folio of a scheme the firm holds."""
    _folio, scheme, _client, arn = holding(db, firm_id)
    return {"USRTRXNO": f"6{serial}", "TRXNNO": f"5{serial}", "FOLIO_NO": "SYN4455667", "PRODCODE": "", "SCHEME_COD": "",
            "ISIN": scheme.isin, "INVNAME": "SYNTHETIC INVESTOR", "PANNO": "SYNPQ1234Z", "TRADDATE": day.isoformat(),
            "TRXNTYPE": "P", "TRXNMODE": "N", "TRXN_NATUR": "Purchase", "UNITS": units,
            "AMOUNT": f"{float(units) * 10:.2f}", "NAV": "10.0000", "BROKCODE": arn, "CLOS_BAL": "", **more}


def lot_of(db: Session, firm_id: int) -> Transaction:
    folio = db.scalar(select(Folio).join(Client).where(Client.firm_id == firm_id, Folio.folio_no == "SYN4455667"))
    return db.scalar(select(Transaction).where(Transaction.folio_id == folio.id, Transaction.raw_type == "OPEN"))


def test_deleting_an_upload_puts_back_the_opening_balance_it_shrank_or_replaced(partner, sandbox):
    db = sandbox
    firm_id = firm_of(db)
    today = date.today()
    tag = str(secrets.randbelow(10**8))
    a = upload_and_run(partner, db, "a.csv", csv_bytes([new_holding_row(db, firm_id, tag + "1", today - timedelta(days=5),
                                                                        "10.0000", CLOS_BAL="100.0000")]))
    assert a["status"] == "processed", a["log"]
    lot = lot_of(db, firm_id)
    assert lot.units == 90 and lot.type == "purchase" and lot.upload_id == a["id"]
    amount = lot.amount

    # earlier history explains 30 of the 90 units: the lot shrinks; deleting that upload gives them back
    b = upload_and_run(partner, db, "b.csv", csv_bytes([new_holding_row(db, firm_id, tag + "2", today - timedelta(days=40), "30.0000")]))
    assert b["tables"][0]["counts"]["shrunk_opening_lots"] == 1
    db.refresh(lot)
    assert lot.units == 60
    assert partner.delete(f"/api/rta/uploads/{b['id']}").status_code == 200
    db.refresh(lot)
    assert (lot.units, lot.amount, lot.type, lot.rta_status) == (90, amount, "purchase", "ok")

    # history that explains all of it retires the lot; deleting that upload brings it back
    c = upload_and_run(partner, db, "c.csv", csv_bytes([new_holding_row(db, firm_id, tag + "3", today - timedelta(days=40), "90.0000")]))
    assert c["tables"][0]["counts"]["replaced_opening_lots"] == 1
    db.refresh(lot)
    assert lot.type == "replaced"
    out = partner.delete(f"/api/rta/uploads/{c['id']}").json()
    assert out["originals_restored"] == 1 and out["originals_left_reversed"] == 0
    db.refresh(lot)
    assert (lot.units, lot.type, lot.rta_status) == (90, "purchase", "ok")


def test_an_upload_without_a_record_of_lots_it_changed_is_not_deleted(partner, sandbox):
    db = sandbox
    rows = wbr2_rows(db, firm_of(db))
    d = upload_and_run(partner, db, "WBR2.dbf", mf.write_dbf(WBR2_FIELDS, rows))
    link = db.get(RtaUploadFile, d["id"])
    result = dict(link.result)
    result.pop("restore")  # as imported before changes were recorded
    result["tables"] = [{**result["tables"][0], "counts": {**result["tables"][0]["counts"], "shrunk_opening_lots": 1}}]
    link.result = result
    db.flush()
    r = partner.delete(f"/api/rta/uploads/{d['id']}")
    assert r.status_code == 409 and "opening balances" in r.json()["detail"]


def test_deleting_a_reversal_gives_a_sip_instalment_back_its_own_type(partner, sandbox):
    db = sandbox
    rows = wbr2_rows(db, firm_of(db))
    rows[1].update(TRXNTYPE="P", TRXN_NATUR="Systematic Investment Purchase")  # a CAMS SIP instalment coded P
    first = upload_and_run(partner, db, "WBR2_sip.dbf", mf.write_dbf(WBR2_FIELDS, rows))
    assert sorted(t["type"] for t in partner.get(f"/api/rta/uploads/{first['id']}/rows").json()) == ["purchase", "sip"]
    undo = dict(rows[1], TRXNNO=rows[1]["TRXNNO"] + "9", TRXNTYPE="PR", TRXNMODE="R", TRXN_NATUR="Purchase Rejection",
                TRADDATE=(date.today() - timedelta(days=1)).isoformat())
    second = upload_and_run(partner, db, "WBR2_undo.dbf", mf.write_dbf(WBR2_FIELDS, [undo]))
    assert sorted(t["type"] for t in partner.get(f"/api/rta/uploads/{first['id']}/rows").json()) == ["purchase", "reversed"]
    assert partner.delete(f"/api/rta/uploads/{second['id']}").json()["originals_restored"] == 1
    assert sorted(t["type"] for t in partner.get(f"/api/rta/uploads/{first['id']}/rows").json()) == ["purchase", "sip"]


def test_kfintech_codes_are_read_in_their_places_for_an_old_reversal():
    sip = Transaction(raw_type="P:SIN", rta_ref="K:1:2", units=1)
    assert pipeline._forward_kind(sip) == "sip"
    switch_in = Transaction(raw_type="SI:P:SWIN", rta_ref="K:1:2", units=1)
    assert pipeline._forward_kind(switch_in) == "switch_in"


def test_a_retry_that_waited_for_the_lock_leaves_the_finished_upload_alone(partner, sandbox, monkeypatch):
    db = sandbox
    rows = wbr2_rows(db, firm_of(db))
    r = send(partner, ("WBR2.dbf", mf.write_dbf(WBR2_FIELDS, rows))).json()["files"][0]
    real_lock = pipeline.lock_firm

    def finished_meanwhile(session, firm_id):
        real_lock(session, firm_id)
        # the first run of the job commits while this one waits for the lock
        session.execute(RtaUpload.__table__.update().where(RtaUpload.id == r["upload_id"])
                        .values(status="processed", imported=2, total_rows=2))
        session.commit()

    monkeypatch.setattr(pipeline, "lock_firm", finished_meanwhile)
    out = run_job(db, r["job_id"])
    assert out["status"] == "processed" and out["imported"] == 2 and out["duplicates"] == 0
    assert db.scalar(select(func.count()).select_from(Transaction).where(Transaction.upload_id == r["upload_id"])) == 0


def test_a_stuck_upload_can_be_deleted_and_a_queued_one_stops_its_job(partner, sandbox):
    db = sandbox
    data = mf.write_dbf(WBR2_FIELDS, wbr2_rows(db, firm_of(db)))
    queued = send(partner, ("WBR2.dbf", data)).json()["files"][0]
    assert partner.get(f"/api/rta/uploads/{queued['upload_id']}").json()["stuck"] is False
    gone = partner.delete(f"/api/rta/uploads/{queued['upload_id']}")
    assert gone.status_code == 200, gone.text
    db.expire_all()
    assert db.get(Job, queued["job_id"]).status == "cancelled"

    dead = send(partner, ("WBR2 again.dbf", data)).json()["files"][0]
    upload, job = db.get(RtaUpload, dead["upload_id"]), db.get(Job, dead["job_id"])
    upload.status, job.status = "processing", "running"
    db.flush()
    assert partner.delete(f"/api/rta/uploads/{upload.id}").status_code == 409
    job.status = "dead"  # the worker was killed and the attempts ran out
    db.flush()
    assert partner.get(f"/api/rta/uploads/{upload.id}").json()["stuck"] is True
    assert partner.delete(f"/api/rta/uploads/{upload.id}").status_code == 200


def test_a_firm_without_arn_codes_imports_nothing(partner, sandbox):
    db = sandbox
    firm = Firm(name="Firm with no ARN yet")
    db.add(firm)
    db.flush()
    data = partner.get("/api/rta/sample/cams").content
    stored = save_file(db, firm_id=firm.id, kind="rta_raw", data=data + b"\n\n", original_name="c.csv", source="upload").file
    upload = pipeline.ingest_stored_file(db, firm.id, stored.id, "mailback")
    assert upload.status == "failed" and upload.imported == 0 and "Settings → ARNs" in upload.log[0]["message"]
    assert db.scalar(select(func.count()).select_from(Transaction).where(Transaction.firm_id == firm.id)) == 0


def test_a_master_file_without_broker_codes_reads_only_folios_the_firm_holds(partner, sandbox):
    db = sandbox
    firm_id = firm_of(db)
    folio, _scheme, client, _arn = holding(db, firm_id)
    head = ["FOLIO_NO", "INV_NAME", "ADDRESS1", "PINCODE", "PAN_NO", "EMAIL", "CITY"]
    rows = [head, [folio.folio_no, client.name, "1 Test Road", "400001", client.pan, "", "Mumbai"],
            ["9988771234", "Someone Else", "2 Other Road", "560001", "ZZZPE1234Q", "x@example.test", "Pune"]]
    buf = io.StringIO()
    csv.writer(buf, lineterminator="\n").writerows(rows)
    d = upload_and_run(partner, db, "WBR9.csv", buf.getvalue().encode())
    table = d["tables"][0]
    assert table["kind"] == "cams_wbr9" and table["counts"]["quarantined"] == 1 and table["counts"]["total"] == 1
    assert d["quarantined_rows"][0]["folio"] == "9988771234" and "no broker code" in d["quarantined_rows"][0]["reason"]
    assert db.scalar(select(func.count()).select_from(Client).where(Client.firm_id == firm_id, Client.pan == "ZZZPE1234Q")) == 0

    only_foreign = io.StringIO()
    csv.writer(only_foreign, lineterminator="\n").writerows([head, rows[2]])
    d2 = upload_and_run(partner, db, "WBR9 other.csv", only_foreign.getvalue().encode())
    assert d2["tables"][0]["status"] == "skipped" and "no broker code" in d2["tables"][0]["message"]
    assert d2["imported"] == 0 and d2["quarantined"] == 1


# ---------------------------------------------------------------- tenancy and the old mailback folder

def test_firm_a_cannot_see_reprocess_or_receive_firm_b_files(partner, sandbox):
    db = sandbox
    firm_a = firm_of(db)
    firm_b = Firm(name="Second test firm")
    db.add(firm_b)
    db.flush()
    db.add(Arn(firm_id=firm_b.id, code="ARN-777001", holder_name="B", is_primary=True))
    pw_b = RtaPassword(firm_id=firm_b.id, rta="ANY", label="B's", secret="b-secret-pass", hint="ss")
    db.add(pw_b)
    data = partner.get("/api/rta/sample/cams").content
    stored_b = save_file(db, firm_id=firm_b.id, kind="rta_raw", data=data + b"\n", original_name="b.csv", source="upload").file
    upload_b, job_b = pipeline.queue_stored_file(db, firm_b.id, stored_b.id, "upload")
    db.commit()

    for method, path in (("get", f"/api/rta/uploads/{upload_b.id}"), ("get", f"/api/rta/uploads/{upload_b.id}/rows"),
                         ("post", f"/api/rta/uploads/{upload_b.id}/reprocess"), ("delete", f"/api/rta/uploads/{upload_b.id}"),
                         ("get", f"/api/files/{stored_b.id}"), ("delete", f"/api/rta/passwords/{pw_b.id}")):
        assert getattr(partner, method)(path).status_code == 404, path
    assert partner.post(f"/api/rta/passwords/{pw_b.id}/test", files={"file": ("x.csv", b"a,b\n", "text/csv")}).status_code == 404
    assert upload_b.id not in {u["id"] for u in partner.get("/api/rta/uploads").json()}
    assert pw_b.id not in {p["id"] for p in partner.get("/api/rta/passwords").json()}
    a_test = partner.post("/api/rta/passwords", json={"label": "A", "password": "a-pass-1"}).json()
    assert partner.post(f"/api/rta/passwords/{a_test['id']}/test", data={"upload_id": str(upload_b.id)}).status_code == 404

    # nor can firm A's work reach B's file or upload, and A's files are never opened with B's passwords
    with pytest.raises(pipeline.IntakeError):
        pipeline.queue_stored_file(db, firm_a, stored_b.id, "upload")
    with pytest.raises(pipeline.IntakeError):
        pipeline.ingest_stored_file(db, firm_a, stored_b.id, "mailback")
    with pytest.raises(pipeline.IntakeError):
        pipeline.run_upload(db, firm_a, upload_b.id)
    ctx = JobContext(job_id=job_b.id, kind=job_b.kind, firm_id=firm_a, payload={"upload_id": upload_b.id}, attempt=1, db=db)
    with pytest.raises(Fatal):
        registry.get("rta.ingest_file").fn(ctx)
    assert "b-secret-pass" not in pipeline.firm_passwords(db, firm_a).values()
    assert db.get(RtaUpload, upload_b.id).status == "queued"

    # B's own job reads B's file into B's firm: its rows are under A's ARN, so all quarantined
    run_job(db, job_b.id)
    b = db.get(RtaUpload, upload_b.id)
    assert b.imported == 0 and db.get(RtaUploadFile, b.id).quarantined_count == b.total_rows > 0


def test_the_global_mailback_folder_is_gone(partner, investor):
    assert partner.post("/api/rta/mailback/run").status_code in (404, 405)
    for path in (API / "app").rglob("*.py"):
        assert "mailback_dir" not in path.read_text(), path
        assert "var/mailback" not in path.read_text() and "var\" / \"mailback" not in path.read_text(), path


def test_only_the_office_may_use_rta_files(investor):
    assert send(investor, ("x.csv", b"a,b\n1,2\n")).status_code == 403
    for path in ("/api/rta/uploads", "/api/rta/summary", "/api/rta/sample/cams", "/api/rta/passwords", "/api/rta/uploads/1"):
        assert investor.get(path).status_code == 403, path
    assert investor.post("/api/rta/passwords", json={"label": "x", "password": "y"}).status_code == 403


def test_upload_refusals(partner):
    assert partner.post("/api/rta/upload").status_code in (400, 422)
    assert send(partner, ("empty.csv", b"")).status_code == 400
    big = send(partner, ("big.csv", b"a," * (25 * 1024 * 1024 + 1)))
    assert big.status_code == 413 and "50 MB" in big.json()["detail"]
    mixed = send(partner, ("photo.png", b"\x89PNG\r\n\x1a\n" + b"0" * 100), ("ok.csv", b"FOLIO_NO,X\n1,2\n")).json()
    assert "error" in mixed["files"][0] and len(mixed["job_ids"]) == 1
    assert partner.post("/api/rta/passwords", json={"rta": "NSDL", "label": "x", "password": "y"}).status_code == 422


# ---------------------------------------------------------------- the facade and the sample files

def test_import_file_runs_the_pipeline_at_once(partner, sandbox):
    db = sandbox
    firm_id = firm_of(db)
    text = partner.get("/api/rta/sample/kfintech").text
    upload = rta_import.import_file(db, firm_id, None, "KFINTECH", "MFSD201.csv", text.encode())
    assert upload.status == "processed" and upload.imported == text.count("\n") - 1 and upload.source == "manual"
    again = rta_import.import_file(db, firm_id, None, None, "MFSD201.csv", text.encode(), source="mailback")
    assert again.imported == 0 and again.source == "mailback"
    bad = rta_import.import_file(db, firm_id, None, None, "x.png", b"\x89PNG\r\n\x1a\n0000")
    assert bad.status == "failed" and "registrar file" in rta_import.failure_message(bad)


def test_layout_samples_are_synthetic_and_in_the_registrars_layouts():
    readme = (SAMPLES / "README.txt").read_text()
    assert "SYNTHETIC" in readme.upper()
    expected = {"cams_wbr2_layout.csv": "cams_wbr2", "kfintech_mfsd201_layout.txt": "kfin_txn_format1"}
    for name, kind in expected.items():
        data = (SAMPLES / name).read_bytes()
        assert b"SYNTHETIC" in data and not data.startswith(b"SYNTHETIC")  # marked in its values; the header is line 1
        tables = open_upload(data, name)
        assert len(tables) == 1 and detect_feed(tables[0]).kind == kind, name
        assert len(tables[0].rows) >= 3


# ---------------------------------------------------------------- compliance records from the pipeline

def test_the_pipeline_keeps_every_registrar_balance_and_the_master_folio_details(partner, sandbox):
    from app.model_parts.compliance import FolioDetail, RegistrarBalance, RegistrarBalanceFile

    db = sandbox
    firm_id = firm_of(db)
    tag = str(secrets.randbelow(10**8))
    day = date.today() - timedelta(days=5)
    with_balance = csv_bytes([new_holding_row(db, firm_id, tag, day, "12.5000", CLOS_BAL="12.5000")])
    upload = rta_import.import_file(db, firm_id, None, "CAMS", "WBR2.csv", with_balance)
    assert upload.status == "processed", rta_import.failure_message(upload)
    folio = db.scalar(select(Folio).join(Client).where(Client.firm_id == firm_id, Folio.folio_no == "SYN4455667"))
    kept = db.scalar(select(RegistrarBalance).where(RegistrarBalance.folio_id == folio.id))
    assert (kept.units, kept.as_on, kept.upload_id) == (12.5, day, upload.id)
    assert db.get(RegistrarBalanceFile, upload.id).holdings == 1

    # a table with no balances still marks its upload as recorded
    plain = csv_bytes([new_holding_row(db, firm_id, tag + "1", day, "1.0000")])
    second = rta_import.import_file(db, firm_id, None, "CAMS", "WBR2b.csv", plain)
    assert db.get(RegistrarBalanceFile, second.id).holdings == 0

    _f, _scheme, _client, arn = holding(db, firm_id)
    master = io.StringIO()
    csv.writer(master, lineterminator="\n").writerows([
        ["FOLIO_NO", "INV_NAME", "ADDRESS1", "PINCODE", "PAN_NO", "EMAIL", "MOBILE_NO", "BROKER_CODE", "NOM_OPTOUT"],
        ["SYN4455667", "SYNTHETIC INVESTOR", "1 Test Road", "400001", "SYNPQ1234Z", "syn@example.test", "9800011122", arn,
         "Y"]])
    up = rta_import.import_file(db, firm_id, None, "CAMS", "WBR9_master.csv", master.getvalue().encode())
    assert up.status == "processed", rta_import.failure_message(up)
    detail = db.scalar(select(FolioDetail).where(FolioDetail.firm_id == firm_id, FolioDetail.folio_no == "SYN4455667"))
    assert (detail.folio_id, detail.pan, detail.email, detail.mobile, detail.nomination) == (
        folio.id, "SYNPQ1234Z", "syn@example.test", "9800011122", "opted_out")
    assert detail.as_on is not None
