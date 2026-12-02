"""Brokerage files (CAMS WBR77, KFintech MFSD205-208): upload, the column-mapping step, the
`brokerage.ingest` job, lines, the monthly roll-up the business pages read, re-import and delete.

Every test runs inside one database transaction that is rolled back at the end, and files are kept
in a temporary folder, so nothing these tests make is committed or seen by anyone else reading the
seeded database. Jobs are run by calling their handler with the test's session."""

from __future__ import annotations

import importlib.util
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db import engine, get_db
from app.integrations.storage import LocalDisk, use_storage
from app.jobs import registry
from app.jobs.registry import JobContext
from app.main import app
from app.model_parts.brokerage_files import BrokerageBatch, BrokerageLayoutProfile, BrokerageLine
from app.model_parts.jobs import Job
from app.models import Arn, Brokerage, Client, Firm, Folio, Scheme, Transaction, User
from app.services.rta import brokerage as svc
from app.services.rta import detect_feed, open_upload

_spec = importlib.util.spec_from_file_location("rta_make_fixtures_p14", Path(__file__).parent / "fixtures" / "rta_files" / "make_fixtures.py")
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


def holdings(db: Session, firm_id: int, n: int = 3) -> list[tuple[Folio, Scheme]]:
    """Folios of the firm, each with a scheme (with an ISIN) of the folio's AMC that it holds."""
    rows = db.execute(
        select(Folio, Scheme).join(Client, Client.id == Folio.client_id).join(Transaction, Transaction.folio_id == Folio.id)
        .join(Scheme, Scheme.id == Transaction.scheme_id)
        .where(Client.firm_id == firm_id, Scheme.isin.is_not(None), Scheme.amc_id == Folio.amc_id)
        .group_by(Folio.id, Scheme.id).order_by(Folio.id, Scheme.id).limit(40)
    ).all()
    seen, out = set(), []
    for folio, scheme in rows:
        if folio.id not in seen:
            seen.add(folio.id)
            out.append((folio, scheme))
    assert len(out) >= n
    return out[:n]


def arn_code(db: Session, firm_id: int) -> str:
    return db.scalar(select(Arn.code).where(Arn.firm_id == firm_id).order_by(Arn.is_primary.desc(), Arn.id).limit(1))


def seeded_month(db: Session, firm_id: int) -> date:
    """A month the seed filled with brokerage, so the import is seen replacing it."""
    return db.scalar(select(func.max(Brokerage.month)).where(Brokerage.firm_id == firm_id)) or date(2025, 10, 1)


WBR77_FIELDS = [
    ("AMC_CODE", "C", 6, 0), ("BROK_CODE", "C", 15, 0), ("FOLIO_NO", "C", 20, 0), ("INV_NAME", "C", 40, 0),
    ("PAN", "C", 10, 0), ("PRODCODE", "C", 10, 0), ("SCHEME", "C", 60, 0), ("ISIN", "C", 12, 0),
    ("TRXNNO", "C", 15, 0), ("TRADDATE", "D", 8, 0), ("AMOUNT", "N", 14, 2), ("BROK_TYPE", "C", 12, 0),
    ("BROK_PERC", "N", 8, 4), ("BROKAMT", "N", 12, 2), ("PROCESS_DT", "D", 8, 0), ("REMARKS", "C", 20, 0),
]


def wbr77_rows(db: Session, firm_id: int, month: date, serial: str = "1") -> list[dict]:
    """Two upfront lines (the second twice, as a file can repeat a line), a trail line, a clawback,
    and one line under another broker code."""
    (f1, s1), (f2, s2), (f3, s3) = holdings(db, firm_id)
    arn = arn_code(db, firm_id)
    paid = (month + timedelta(days=9)).isoformat()
    traded = (month + timedelta(days=3)).isoformat()

    def row(folio, scheme, txn, kind, amount, rate, brok, broker=arn):
        return {"AMC_CODE": "", "BROK_CODE": broker, "FOLIO_NO": folio.folio_no, "INV_NAME": "Synthetic investor",
                "PAN": "ABCDE1234F", "PRODCODE": "", "SCHEME": scheme.name[:60], "ISIN": scheme.isin,
                "TRXNNO": txn, "TRADDATE": traded, "AMOUNT": amount, "BROK_TYPE": kind, "BROK_PERC": rate,
                "BROKAMT": brok, "PROCESS_DT": paid, "REMARKS": f"batch {serial}"}

    return [
        row(f1, s1, f"77{serial}01", "UPFRONT", "50000", "1.0", "500.00"),
        row(f2, s2, f"77{serial}02", "UPFRONT", "25000", "1.0", "250.00"),
        row(f2, s2, f"77{serial}02", "UPFRONT", "25000", "1.0", "250.00"),
        row(f3, s3, f"77{serial}03", "TRAIL", "0", "0.5", "300.00"),
        row(f1, s1, f"77{serial}04", "CLAWBACK", "50000", "1.0", "200.00"),
        row(f3, s3, f"77{serial}05", "UPFRONT", "10000", "1.0", "100.00", broker="ARN-999999"),
    ]


def wbr77_dbf(db: Session, firm_id: int, month: date, serial: str = "1") -> bytes:
    return mf.write_dbf(WBR77_FIELDS, wbr77_rows(db, firm_id, month, serial))


MFSD206_HEADER = ["Agent Code", "Folio Number", "Investor Name", "Mobile", "Scheme Code", "Scheme Name", "ISIN",
                  "Brokerage Type", "Average Assets", "Brokerage Rate", "Brokerage Amount", "TDS", "Net Amount",
                  "Brokerage Period", "Sub Broker", "EUIN", "Remarks"]


def mfsd206_xlsx(db: Session, firm_id: int, month: date) -> bytes:
    (f1, s1), (f2, s2), _ = holdings(db, firm_id)
    arn = arn_code(db, firm_id)
    period = month.strftime("%b-%Y")
    rows = [
        [arn, f1.folio_no, "Synthetic investor", "9999999999", "", s1.name, s1.isin, "Trail", 1200000, 0.8, 800.0, 40.0,
         760.0, period, "", "E123456", "synthetic"],
        [arn, f2.folio_no, "Synthetic investor", "9999999999", "", s2.name, s2.isin, "Trail", 600000, 0.8, 400.0, 20.0,
         380.0, period, "", "E123456", "synthetic"],
        [arn, f2.folio_no, "Synthetic investor", "9999999999", "", s2.name, s2.isin, "Trail Recovery", 0, 0.8, 50.0, 2.5,
         47.5, period, "", "E123456", "synthetic"],
    ]
    return mf.xlsx_bytes([MFSD206_HEADER, *rows], title="MFSD206")


def send(client, *files: tuple[str, bytes]):
    return client.post("/api/brokerage-files/upload",
                       files=[("files", (name, data, "application/octet-stream")) for name, data in files])


def run_job(db: Session, job_id: int) -> dict:
    job = db.get(Job, job_id)
    assert job.status == "queued"
    ctx = JobContext(job_id=job.id, kind=job.kind, firm_id=job.firm_id, payload=job.payload, attempt=1, db=db)
    return registry.get(job.kind).fn(ctx)


def upload_and_run(client, db: Session, name: str, data: bytes) -> dict:
    r = send(client, (name, data))
    assert r.status_code == 200, r.text
    body = r.json()["files"][0]
    run_job(db, body["job_id"])
    detail = client.get(f"/api/brokerage-files/batches/{body['batch_id']}")
    assert detail.status_code == 200, detail.text
    return detail.json()


def map_and_run(client, db: Session, detail: dict, **changes) -> dict:
    """Confirm the suggested mapping of every waiting table (with `changes`), then run the job."""
    assert detail["status"] == "needs_mapping", detail
    job_id = None
    for req in detail["mapping_requests"]:
        body = {"table": req["table"], "rta": req["rta"], "layout": req["layout"], "mapping": {**req["suggested"], **changes}}
        r = client.post(f"/api/brokerage-files/batches/{detail['id']}/mapping", json=body)
        assert r.status_code == 200, r.text
        job_id = r.json()["job_id"]
    assert job_id
    run_job(db, job_id)
    return client.get(f"/api/brokerage-files/batches/{detail['id']}").json()


def business_total(client, month: date) -> float:
    r = client.get("/api/business/brokerage", params={"start": month.isoformat(), "end": month.isoformat()})
    assert r.status_code == 200, r.text
    return r.json()["total"]


def counted_lines(db: Session, firm_id: int, month: date) -> Decimal:
    return db.scalar(select(func.coalesce(func.sum(BrokerageLine.gross), 0)).where(
        BrokerageLine.firm_id == firm_id, BrokerageLine.month == month, BrokerageLine.status == "paid",
        BrokerageLine.amc_id.is_not(None)))


# ---------------------------------------------------------------- acceptance

def test_wbr77_dbf_and_mfsd206_xlsx_import_and_business_brokerage_matches_the_lines(partner, sandbox):
    db = sandbox
    firm_id = firm_of(db)
    month = seeded_month(db, firm_id)
    seeded = business_total(partner, month)

    dbf = wbr77_dbf(db, firm_id, month)
    assert detect_feed(open_upload(dbf, "WBR77.dbf")[0]).kind == "cams_wbr77"
    first = upload_and_run(partner, db, "WBR77_ARN.dbf", dbf)
    req = first["mapping_requests"][0]
    assert first["status"] == "needs_mapping" and req["rta"] == "CAMS" and req["layout"] == "WBR77"
    assert req["suggested"]["folio"] == "FOLIO_NO" and req["suggested"]["gross"] == "BROKAMT"
    assert req["suggested"]["arn"] == "BROK_CODE" and req["suggested"]["paid_on"] == "PROCESS_DT"
    assert len(req["sample"]) == 3 and first["catalogue"]["fields"]
    assert not db.scalar(select(func.count()).select_from(BrokerageLine).where(BrokerageLine.batch_id == first["id"]))

    cams = map_and_run(partner, db, first)
    assert cams["status"] == "processed", cams
    assert (cams["total_rows"], cams["imported"], cams["duplicates"], cams["set_aside"], cams["errors"]) == (6, 5, 0, 1, 0)
    assert cams["unmatched"] == 0 and cams["not_counted"] == 0 and cams["months"] == [month.isoformat()]

    xlsx = mfsd206_xlsx(db, firm_id, month)
    second = upload_and_run(partner, db, "MFSD206_trail.xlsx", xlsx)
    assert second["mapping_requests"][0]["layout"] == "MFSD206" and second["mapping_requests"][0]["rta"] == "KFINTECH"
    assert second["mapping_requests"][0]["suggested"]["period"] == "Brokerage Period"
    kfin = map_and_run(partner, db, second)
    assert kfin["status"] == "processed" and kfin["imported"] == 3 and kfin["layout"] == "MFSD206", kfin

    lines = partner.get("/api/brokerage-files/lines", params={"month": month.isoformat()}).json()
    assert len(lines) == 8 and all(line["counted"] and line["client_id"] and line["scheme_id"] for line in lines)
    trail = [line for line in lines if line["layout"] == "MFSD206" and line["type"] == "trail"]
    assert {line["aum"] for line in trail} == {1200000.0, 600000.0} and trail[0]["euin"] == "E123456"
    # columns not mapped are kept in raw, personal ones are not
    assert all(line["raw"].get("Remarks") == "synthetic" and "Mobile" not in line["raw"] for line in lines if line["rta"] == "KFINTECH")
    assert all("PAN" not in line["raw"] for line in lines)
    assert {line["raw"].get("REMARKS") for line in lines if line["rta"] == "CAMS"} == {"batch 1"}

    expected = 500 + 250 + 250 + 300 - 200 + 800 + 400 - 50
    assert float(counted_lines(db, firm_id, month)) == pytest.approx(expected)
    assert business_total(partner, month) == pytest.approx(expected)
    assert expected != pytest.approx(seeded)  # the seeded figures for the month were replaced
    by_scheme = partner.get("/api/business/brokerage", params={"start": month.isoformat(), "end": month.isoformat()}).json()
    assert sum(r["amount"] for r in by_scheme["by_scheme"]) == pytest.approx(expected)

    months = partner.get("/api/brokerage-files/months").json()
    row = next(m for m in months["months"] if m["month"] == month.isoformat())
    assert row["counted"] == row["in_brokerage"] == pytest.approx(expected)
    assert row["trail"] == pytest.approx(300 + 800 + 400) and row["clawback"] == pytest.approx(-250)
    assert row["upfront"] == pytest.approx(1000) and row["tds"] == pytest.approx(40 + 20 - 2.5)

    listed = partner.get("/api/brokerage-files/batches", params={"month": month.isoformat()}).json()
    assert {b["id"] for b in listed} >= {cams["id"], kfin["id"]}
    fy_start_year = month.year if month.month >= 4 else month.year - 1
    fy = f"{fy_start_year}-{str(fy_start_year + 1)[2:]}"
    assert {cams["id"], kfin["id"]} <= {b["id"] for b in partner.get("/api/brokerage-files/batches", params={"fy": fy}).json()}
    other_fy = f"{fy_start_year - 5}-{str(fy_start_year - 4)[2:]}"
    assert not {cams["id"], kfin["id"]} & {b["id"] for b in partner.get("/api/brokerage-files/batches", params={"fy": other_fy}).json()}


def test_importing_the_same_file_again_adds_nothing(partner, sandbox):
    db = sandbox
    firm_id = firm_of(db)
    month = seeded_month(db, firm_id)
    dbf = wbr77_dbf(db, firm_id, month)
    done = map_and_run(partner, db, upload_and_run(partner, db, "WBR77.dbf", dbf))
    assert done["imported"] == 5
    total = business_total(partner, month)
    rows = db.scalar(select(func.count()).select_from(BrokerageLine).where(BrokerageLine.firm_id == firm_id))

    again = upload_and_run(partner, db, "WBR77.dbf", dbf)
    assert again["status"] == "processed", again  # the layout is known now: no mapping step
    assert (again["imported"], again["duplicates"], again["set_aside"]) == (0, 5, 1)
    assert again["stored_file_id"] == done["stored_file_id"]
    assert db.scalar(select(func.count()).select_from(BrokerageLine).where(BrokerageLine.firm_id == firm_id)) == rows
    assert business_total(partner, month) == pytest.approx(total)

    # running the same job again (a retry) is harmless too
    job = db.get(Job, again["job_id"])
    ctx = JobContext(job_id=job.id, kind=job.kind, firm_id=job.firm_id, payload=job.payload, attempt=2, db=db)
    assert registry.get(job.kind).fn(ctx)["imported"] == 0

    # the re-upload owns no lines, but it is still listed for its year and month
    fy_start_year = month.year if month.month >= 4 else month.year - 1
    fy = f"{fy_start_year}-{str(fy_start_year + 1)[2:]}"
    for params in ({"fy": fy}, {"month": month.isoformat()}):
        assert {done["id"], again["id"]} <= {b["id"] for b in partner.get("/api/brokerage-files/batches", params=params).json()}

    # deleting the first upload keeps the lines the re-upload holds too, and hands them to it
    r = partner.delete(f"/api/brokerage-files/batches/{done['id']}")
    assert r.status_code == 200 and (r.json()["lines"], r.json()["kept"]) == (0, 5)
    assert business_total(partner, month) == pytest.approx(total)
    assert set(db.scalars(select(BrokerageLine.batch_id).where(BrokerageLine.firm_id == firm_id))) == {again["id"]}
    r = partner.delete(f"/api/brokerage-files/batches/{again['id']}")
    assert (r.json()["lines"], r.json()["kept"]) == (5, 0)
    assert business_total(partner, month) == 0


def test_a_new_layout_asks_for_a_mapping_once_and_remembers_it(partner, sandbox):
    db = sandbox
    firm_id = firm_of(db)
    month = seeded_month(db, firm_id)
    before = db.scalar(select(func.count()).select_from(BrokerageLayoutProfile).where(BrokerageLayoutProfile.firm_id == firm_id))

    first = upload_and_run(partner, db, "cams_brokerage_oct.dbf", wbr77_dbf(db, firm_id, month, "1"))
    assert first["status"] == "needs_mapping"
    # a mapping that leaves out what is needed, or uses a column twice, is refused
    req = first["mapping_requests"][0]
    bad = partner.post(f"/api/brokerage-files/batches/{first['id']}/mapping",
                       json={"table": 0, "rta": "CAMS", "layout": "WBR77", "mapping": {"folio": "FOLIO_NO"}})
    assert bad.status_code == 400 and "brokerage amount" in bad.json()["detail"]
    twice = partner.post(f"/api/brokerage-files/batches/{first['id']}/mapping",
                         json={"table": 0, "rta": "CAMS", "layout": "WBR77",
                               "mapping": {**req["suggested"], "net": "BROKAMT"}})
    assert twice.status_code == 400 and "both" in twice.json()["detail"]
    wrong_rta = partner.post(f"/api/brokerage-files/batches/{first['id']}/mapping",
                             json={"table": 0, "rta": "KFINTECH", "layout": "WBR77", "mapping": req["suggested"]})
    assert wrong_rta.status_code == 400
    assert map_and_run(partner, db, first)["status"] == "processed"

    profiles = partner.get("/api/brokerage-files/profiles").json()
    assert len(profiles) == before + 1
    saved = next(p for p in profiles if p["layout"] == "WBR77")
    assert saved["rta"] == "CAMS" and saved["mapping"]["gross"] == "BROKAMT"

    # the next file of the layout (new lines, a different name) is read without asking
    later = upload_and_run(partner, db, "brokerage_nov.dbf", wbr77_dbf(db, firm_id, month, "2"))
    assert later["status"] == "processed" and later["imported"] == 5 and later["mapping_requests"] == []
    assert later["tables"][0]["profile_id"] == saved["id"]
    assert db.scalar(select(func.count()).select_from(BrokerageLayoutProfile).where(BrokerageLayoutProfile.firm_id == firm_id)) == before + 1

    # a KFintech file is a new layout: it asks once for itself
    assert upload_and_run(partner, db, "MFSD206.xlsx", mfsd206_xlsx(db, firm_id, month))["status"] == "needs_mapping"

    # forgetting a layout makes the next file ask again
    assert partner.delete(f"/api/brokerage-files/profiles/{saved['id']}").status_code == 200
    assert upload_and_run(partner, db, "brokerage_dec.dbf", wbr77_dbf(db, firm_id, month, "3"))["status"] == "needs_mapping"


def test_clawbacks_reduce_net(partner, sandbox):
    db = sandbox
    firm_id = firm_of(db)
    month = seeded_month(db, firm_id)
    done = map_and_run(partner, db, upload_and_run(partner, db, "WBR77.dbf", wbr77_dbf(db, firm_id, month)))
    claw = db.scalars(select(BrokerageLine).where(BrokerageLine.batch_id == done["id"], BrokerageLine.type == "clawback")).all()
    assert len(claw) == 1 and claw[0].gross == Decimal("-200.00") and claw[0].net == Decimal("-200.00")
    assert claw[0].raw_type == "CLAWBACK"
    assert done["gross"] == pytest.approx(500 + 250 + 250 + 300 - 200) == done["net"]
    assert business_total(partner, month) == pytest.approx(1100)
    month_row = next(m for m in partner.get("/api/brokerage-files/months").json()["months"] if m["month"] == month.isoformat())
    assert month_row["net"] == pytest.approx(1100) and month_row["clawback"] == pytest.approx(-200)
    # a recovery in the KFintech file (a positive figure in the file) is taken off as well
    kfin = map_and_run(partner, db, upload_and_run(partner, db, "MFSD206.xlsx", mfsd206_xlsx(db, firm_id, month)))
    recovered = db.scalars(select(BrokerageLine).where(BrokerageLine.batch_id == kfin["id"], BrokerageLine.type == "clawback")).one()
    assert (recovered.gross, recovered.tds, recovered.net) == (Decimal("-50.00"), Decimal("-2.50"), Decimal("-47.50"))
    assert kfin["net"] == pytest.approx(760 + 380 - 47.5)
    assert business_total(partner, month) == pytest.approx(1100 + 800 + 400 - 50)


# ---------------------------------------------------------------- the rest

def test_deleting_a_batch_removes_its_lines_and_rebuilds_the_month(partner, sandbox):
    db = sandbox
    firm_id = firm_of(db)
    month = seeded_month(db, firm_id)
    cams = map_and_run(partner, db, upload_and_run(partner, db, "WBR77.dbf", wbr77_dbf(db, firm_id, month)))
    kfin = map_and_run(partner, db, upload_and_run(partner, db, "MFSD206.xlsx", mfsd206_xlsx(db, firm_id, month)))
    assert business_total(partner, month) == pytest.approx(1100 + 1150)

    r = partner.delete(f"/api/brokerage-files/batches/{cams['id']}")
    assert r.status_code == 200 and r.json()["lines"] == 5 and r.json()["months"] == [month.isoformat()]
    assert db.get(BrokerageBatch, cams["id"]) is None
    assert business_total(partner, month) == pytest.approx(1150)
    assert partner.get(f"/api/brokerage-files/batches/{cams['id']}").status_code == 404

    assert partner.delete(f"/api/brokerage-files/batches/{kfin['id']}").status_code == 200
    assert business_total(partner, month) == 0
    assert not db.scalar(select(func.count()).select_from(BrokerageLine).where(BrokerageLine.firm_id == firm_id,
                                                                               BrokerageLine.month == month))


def test_the_rta_import_sends_a_brokerage_file_to_the_brokerage_job(partner, sandbox):
    db = sandbox
    firm_id = firm_of(db)
    month = seeded_month(db, firm_id)
    r = partner.post("/api/rta/upload", files=[("files", ("WBR77.dbf", wbr77_dbf(db, firm_id, month), "application/octet-stream"))])
    assert r.status_code == 200, r.text
    upload_id, rta_job = r.json()["upload_ids"][0], r.json()["job_ids"][0]
    run_job(db, rta_job)
    detail = partner.get(f"/api/rta/uploads/{upload_id}").json()
    table = detail["tables"][0]
    assert table["kind"] == "cams_wbr77" and table["status"] == "sent", table
    job = db.get(Job, table["job_id"])
    assert job.kind == "brokerage.ingest" and job.firm_id == firm_id

    run_job(db, job.id)
    batch = db.scalars(select(BrokerageBatch).where(BrokerageBatch.firm_id == firm_id,
                                                    BrokerageBatch.rta_upload_id == upload_id)).one()
    assert batch.source == "rta" and batch.status == "needs_mapping"
    done = map_and_run(partner, db, partner.get(f"/api/brokerage-files/batches/{batch.id}").json())
    assert done["status"] == "processed" and done["imported"] == 5


def test_another_firms_batches_and_lines_are_not_seen(partner, sandbox):
    db = sandbox
    other = Firm(name="Second brokerage firm")
    db.add(other)
    db.flush()
    theirs = BrokerageBatch(firm_id=other.id, filename="theirs.dbf", status="processed", source="upload")
    db.add(theirs)
    db.flush()
    db.add(BrokerageLine(firm_id=other.id, batch_id=theirs.id, rta="CAMS", type="upfront", gross=Decimal("1"),
                         net=Decimal("1"), month=date(2025, 4, 1), status="paid", dedupe_key="x" * 64))
    db.flush()
    assert partner.get(f"/api/brokerage-files/batches/{theirs.id}").status_code == 404
    assert partner.delete(f"/api/brokerage-files/batches/{theirs.id}").status_code == 404
    assert partner.post(f"/api/brokerage-files/batches/{theirs.id}/reprocess").status_code == 404
    assert theirs.id not in {b["id"] for b in partner.get("/api/brokerage-files/batches").json()}
    assert all(line["batch_id"] != theirs.id for line in partner.get("/api/brokerage-files/lines", params={"limit": 5000}).json())
    assert partner.get("/api/brokerage-files/lines", params={"batch_id": theirs.id}).status_code == 404


def test_a_file_with_no_brokerage_table_fails_and_investors_cannot_use_the_import(partner, investor, sandbox):
    db = sandbox
    done = upload_and_run(partner, db, "WBR2.csv", mf.layout_file("cams_wbr2")[1])
    assert done["status"] == "failed" and "no brokerage table" in done["error"].lower()
    assert done["tables"][0]["status"] == "skipped"
    assert investor.get("/api/brokerage-files/batches").status_code == 403
    assert investor.post("/api/brokerage-files/upload", files=[("files", ("x.csv", b"a,b\n1,2\n", "text/csv"))]).status_code == 403


def test_reading_values():
    assert svc.parse_period("Apr-2025") == (date(2025, 4, 1), date(2025, 4, 30))
    assert svc.parse_period("FEB 24") == (date(2024, 2, 1), date(2024, 2, 29))
    assert svc.parse_period("04/2025") == (date(2025, 4, 1), date(2025, 4, 30))
    assert svc.parse_period("202503") == (date(2025, 3, 1), date(2025, 3, 31))
    assert svc.parse_period("01/04/2025 - 30/04/2025") == (date(2025, 4, 1), date(2025, 4, 30))
    assert svc.parse_period("") == (None, None) and svc.parse_period("soon") == (None, None)
    assert svc.classify_type("Trail Recovery", Decimal("5"), "trail") == "clawback"
    assert svc.classify_type("TRAIL", Decimal("5"), "upfront") == "trail"
    assert svc.classify_type("B30 Incentive", Decimal("5"), "upfront") == "incentive"
    assert svc.classify_type("", Decimal("-5"), "upfront") == "clawback"
    assert svc.classify_type("", Decimal("5"), "trail") == "trail"
    assert svc.classify_status("Unpaid", "paid") == "unpaid"
    assert svc.classify_status("Forfeited", "paid") == "forfeited"
    assert svc.classify_status("Paid", "unpaid") == "paid"
    assert svc.classify_status("", "unpaid") == "unpaid"
    for text in ("Not Processed", "Unprocessed", "Under Process", "Credit Failed", "Payment Failed", "Returned",
                 "Cheque Bounced", "Not yet paid", "Pending", "On Hold"):
        assert svc.classify_status(text, "unpaid") == "unpaid", text
        assert svc.classify_status(text, "paid") == "unpaid", text
    for text in ("Processed", "Payment Processed", "Credited", "PAID", "Settled"):
        assert svc.classify_status(text, "unpaid") == "paid", text
    assert svc.classify_status("Rejected", "paid") == "forfeited"
    assert svc.classify_status("Prepaid card", "unpaid") == "unpaid"  # 'paid' only as a whole word
    with pytest.raises(svc.BrokerageError):
        svc.check_mapping({"folio": "Nope"}, ["Folio"])
    assert svc.check_mapping({"folio": "folio no", "gross": "Brokerage", "isin": "ISIN", "paid_on": "Paid Date"},
                             ["Folio No", "Brokerage", "ISIN", "Paid Date"]) == {
        "folio": "Folio No", "gross": "Brokerage", "isin": "ISIN", "paid_on": "Paid Date"}


# ---------------------------------------------------------------- mappings across files

def test_files_uploaded_before_the_first_mapping_are_all_read_once_it_is_saved(partner, sandbox):
    db = sandbox
    firm_id = firm_of(db)
    month = seeded_month(db, firm_id)
    r = send(partner, ("cams_apr.dbf", wbr77_dbf(db, firm_id, month, "1")), ("cams_may.dbf", wbr77_dbf(db, firm_id, month, "2")))
    assert r.status_code == 200, r.text
    first, second = r.json()["files"]
    for f in (first, second):
        run_job(db, f["job_id"])
        assert db.get(BrokerageBatch, f["batch_id"]).status == "needs_mapping"

    detail = partner.get(f"/api/brokerage-files/batches/{first['batch_id']}").json()
    req = detail["mapping_requests"][0]
    saved = partner.post(f"/api/brokerage-files/batches/{first['batch_id']}/mapping",
                         json={"table": req["table"], "rta": req["rta"], "layout": req["layout"], "mapping": req["suggested"]})
    assert saved.status_code == 200 and saved.json()["also_queued"] == [second["batch_id"]], saved.text
    assert db.get(BrokerageBatch, second["batch_id"]).status == "queued"
    run_job(db, saved.json()["job_id"])
    run_job(db, db.get(BrokerageBatch, second["batch_id"]).job_id)
    for f in (first, second):
        done = partner.get(f"/api/brokerage-files/batches/{f['batch_id']}").json()
        assert done["status"] == "processed" and done["imported"] == 5, done


UNKNOWN_FIELDS = [("ACCT", "C", 20, 0), ("AGNT", "C", 15, 0), ("FUND_ISIN", "C", 12, 0), ("COMMN", "N", 12, 2),
                  ("PAYDT", "D", 8, 0)]


def unknown_dbf(db: Session, firm_id: int, month: date, amount: str) -> bytes:
    (f1, s1), (f2, s2), _ = holdings(db, firm_id)
    arn = arn_code(db, firm_id)
    paid = (month + timedelta(days=12)).isoformat()
    return mf.write_dbf(UNKNOWN_FIELDS, [
        {"ACCT": f1.folio_no, "AGNT": arn, "FUND_ISIN": s1.isin, "COMMN": amount, "PAYDT": paid},
        {"ACCT": f2.folio_no, "AGNT": arn, "FUND_ISIN": s2.isin, "COMMN": amount, "PAYDT": paid},
    ])


def test_an_unrecognised_dbf_mapped_as_kfintech_is_read_and_remembered(partner, sandbox):
    db = sandbox
    firm_id = firm_of(db)
    month = seeded_month(db, firm_id)
    first = upload_and_run(partner, db, "mailback_one.dbf", unknown_dbf(db, firm_id, month, "120.00"))
    req = first["mapping_requests"][0]
    assert first["status"] == "needs_mapping" and req["rta"] == "CAMS" and not req["rta_sure"] and not req["from_name"]
    mapping = {"folio": "ACCT", "arn": "AGNT", "isin": "FUND_ISIN", "gross": "COMMN", "paid_on": "PAYDT"}
    r = partner.post(f"/api/brokerage-files/batches/{first['id']}/mapping",
                     json={"table": 0, "rta": "KFINTECH", "layout": "MFSD205", "mapping": mapping})
    assert r.status_code == 200, r.text
    run_job(db, r.json()["job_id"])
    done = partner.get(f"/api/brokerage-files/batches/{first['id']}").json()
    assert done["status"] == "processed" and done["imported"] == 2 and done["rta"] == "KFINTECH", done

    # the next file with these columns is read with the KFintech layout without asking
    later = upload_and_run(partner, db, "mailback_two.dbf", unknown_dbf(db, firm_id, month, "130.00"))
    assert later["status"] == "processed" and later["imported"] == 2 and later["layout"] == "MFSD205", later


def test_a_layout_is_chosen_by_the_report_the_file_looks_like(partner, sandbox):
    db = sandbox
    firm_id = firm_of(db)
    header = ["Agent Code", "Folio Number", "Scheme Name", "ISIN", "Brokerage Amount", "Payment Date"]
    mapping = {"arn": "Agent Code", "folio": "Folio Number", "scheme_name": "Scheme Name", "isin": "ISIN",
               "gross": "Brokerage Amount", "paid_on": "Payment Date"}
    made = {}
    for layout in ("MFSD205", "MFSD207"):
        made[layout] = BrokerageLayoutProfile(firm_id=firm_id, rta="KFINTECH", layout=layout, header_key=svc.header_key(header),
                                              columns=header, mapping=mapping)
        db.add(made[layout])
    db.flush()

    def guess(layout, from_name=False):
        return svc.Guess("KFINTECH", layout, from_name, True, None, True)

    assert svc.find_profile(db, firm_id, header, guess("MFSD205")) is made["MFSD205"]
    assert svc.find_profile(db, firm_id, header, guess("MFSD207", from_name=True)) is made["MFSD207"]
    # the guess names neither: ask which report it is rather than read an upfront file as clawbacks
    assert svc.find_profile(db, firm_id, header, guess("MFSD206")) is None
    assert svc.find_profile(db, firm_id, header, guess("MFSD206", from_name=True)) is None
    # a CAMS file (by its name) never takes a KFintech layout
    assert svc.find_profile(db, firm_id, header, svc.Guess("CAMS", "WBR77", True, True, None, True)) is None


KFIN_208 = ["Agent Code", "Folio Number", "Scheme Name", "ISIN", "Transaction Number", "Transaction Date",
            "Brokerage Amount", "Brokerage Period", "Remarks"]
KFIN_205 = ["Agent Code", "Folio Number", "Scheme Name", "ISIN", "Transaction Number", "Transaction Date",
            "Brokerage Amount", "TDS", "Net Amount", "Payment Date", "Payment Reference"]


def test_a_line_not_paid_and_later_paid_is_counted_once(partner, sandbox):
    db = sandbox
    firm_id = firm_of(db)
    month = seeded_month(db, firm_id)
    (f1, s1), (f2, s2), _ = holdings(db, firm_id)
    arn = arn_code(db, firm_id)
    traded = month + timedelta(days=3)
    not_paid = mf.xlsx_bytes([KFIN_208, [arn, f1.folio_no, s1.name, s1.isin, "T208001", traded, 500.0,
                                         month.strftime("%b-%Y"), "held for KYC"]], title="MFSD208")
    paid = mf.xlsx_bytes([KFIN_205,
                          [arn, f1.folio_no, s1.name, s1.isin, "T208001", traded, 500.0, 25.0, 475.0,
                           month + timedelta(days=20), "UTR001"],
                          [arn, f2.folio_no, s2.name, s2.isin, "T205002", traded, 100.0, 5.0, 95.0,
                           month + timedelta(days=20), "UTR001"]], title="MFSD205")

    first = upload_and_run(partner, db, "MFSD208_notpaid.xlsx", not_paid)
    req = first["mapping_requests"][0]
    assert req["layout"] == "MFSD208" and req["from_name"]
    # the file's name says which report it is: another one is refused
    wrong = partner.post(f"/api/brokerage-files/batches/{first['id']}/mapping",
                         json={"table": 0, "rta": "KFINTECH", "layout": "MFSD205", "mapping": req["suggested"]})
    assert wrong.status_code == 400 and "name says" in wrong.json()["detail"]
    unpaid = map_and_run(partner, db, first)
    assert unpaid["status"] == "processed" and unpaid["imported"] == 1
    row = next(m for m in partner.get("/api/brokerage-files/months").json()["months"] if m["month"] == month.isoformat())
    assert row["unpaid"] == pytest.approx(500) and row["counted"] == 0

    second = map_and_run(partner, db, upload_and_run(partner, db, "MFSD205_paid.xlsx", paid))
    assert (second["status"], second["imported"], second["updated"]) == ("processed", 1, 1), second
    lines = db.scalars(select(BrokerageLine).where(BrokerageLine.firm_id == firm_id, BrokerageLine.month == month)).all()
    assert len(lines) == 2 and {line.status for line in lines} == {"paid"}
    one = next(line for line in lines if line.txn_no == "T208001")
    assert (one.batch_id, one.net, one.payment_ref) == (second["id"], Decimal("475.00"), "UTR001")
    row = next(m for m in partner.get("/api/brokerage-files/months").json()["months"] if m["month"] == month.isoformat())
    assert row["unpaid"] == 0 and row["counted"] == pytest.approx(600) and row["net"] == pytest.approx(570)
    assert business_total(partner, month) == pytest.approx(600)

    # the not-paid report again adds nothing and does not undo the payment
    again = upload_and_run(partner, db, "MFSD208_notpaid.xlsx", not_paid)
    assert (again["status"], again["imported"], again["duplicates"]) == ("processed", 0, 1), again
    assert business_total(partner, month) == pytest.approx(600)

    # removing the not-paid reports leaves the paid lines where they are
    for batch_id in (first["id"], again["id"]):
        assert partner.delete(f"/api/brokerage-files/batches/{batch_id}").json()["lines"] == 0
    assert business_total(partner, month) == pytest.approx(600)
    assert partner.delete(f"/api/brokerage-files/batches/{second['id']}").json()["lines"] == 2
    assert business_total(partner, month) == 0
