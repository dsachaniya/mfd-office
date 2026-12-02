"""Branded PDF statements and scheduled report emails (P43).

Acceptance:
- a valuation PDF opens only with the PAN as password and shows the firm's logo;
- a monthly schedule emails the attachment once per period;
- an investor can download only their own statements.
"""

from __future__ import annotations

import base64
import io
import secrets
from datetime import date

import pypdf
import pytest
from PIL import Image
from sqlalchemy import delete, func, select

from app.config import settings
from app.db import SessionLocal
from app.deps import Scope
from app.main import app
from app.model_parts.client_tags import ClientSegment
from app.model_parts.hierarchy import AccessRole, ClientAssignment, TeamProfile
from app.model_parts.jobs import Job
from app.model_parts.mail import MailOutbox
from app.model_parts.report_schedules import ReportRun, ReportSchedule, StatementSettings
from app.models import Arn, Client, Family, Firm, User
from app.security import hash_password
from app.services.pdf import render, schedules, statements


def png_logo() -> bytes:
    img = Image.new("RGB", (80, 40), (200, 30, 30))
    out = io.BytesIO()
    img.save(out, "PNG")
    return out.getvalue()


def images_on(page) -> int:
    xobjects = page.get("/Resources", {}).get("/XObject", {}) or {}
    return sum(1 for x in xobjects.values() if x.get_object().get("/Subtype") == "/Image")


def demo_firm_id() -> int:
    with SessionLocal() as db:
        return db.scalar(select(User.firm_id).where(User.email == settings.seed_client_email))


def head() -> Client:
    """The seeded investor login's own client record: the head of the Mehta family."""
    with SessionLocal() as db:
        client_id = db.scalar(select(User.client_id).where(User.email == settings.seed_client_email))
        return db.get(Client, client_id)


def relative() -> Client:
    """Another member of the investor's family."""
    me = head()
    with SessionLocal() as db:
        return db.scalar(select(Client).where(Client.family_id == me.family_id, Client.id != me.id).order_by(Client.id)
                         .limit(1))


# ---------------------------------------------------------------- dates and money


def test_periods_and_run_dates():
    p = schedules.period_for("monthly", date(2026, 12, 5))
    assert (p.start, p.end, p.label, p.key) == (date(2026, 11, 1), date(2026, 11, 30), "November 2026",
                                               "2026-11-01..2026-11-30")
    p = schedules.period_for("monthly", date(2027, 1, 5))
    assert (p.start, p.end, p.fy) == (date(2026, 12, 1), date(2026, 12, 31), "2026-27")
    p = schedules.period_for("quarterly", date(2026, 10, 5))
    assert (p.start, p.end, p.label) == (date(2026, 7, 1), date(2026, 9, 30), "Jul to Sep 2026")
    p = schedules.period_for("quarterly", date(2027, 1, 5))
    assert (p.start, p.end) == (date(2026, 10, 1), date(2026, 12, 31))
    p = schedules.period_for("yearly", date(2027, 1, 5))
    assert (p.start, p.end, p.label) == (date(2026, 1, 1), date(2026, 12, 31), "2026")
    p = schedules.period_for("fy_end", date(2026, 4, 10))
    assert (p.start, p.end, p.label, p.fy) == (date(2025, 4, 1), date(2026, 3, 31), "FY 2025-26", "2025-26")

    assert schedules.next_run_on("monthly", 5, date(2026, 12, 1)) == date(2026, 12, 5)
    assert schedules.next_run_on("monthly", 5, date(2026, 12, 5)) == date(2026, 12, 5)
    assert schedules.next_run_on("monthly", 5, date(2026, 12, 6)) == date(2027, 1, 5)
    assert schedules.next_run_on("quarterly", 5, date(2026, 12, 1)) == date(2027, 1, 5)
    assert schedules.next_run_on("fy_end", 10, date(2026, 12, 1)) == date(2027, 4, 10)
    assert schedules.latest_run_on("monthly", 5, date(2026, 12, 4)) == date(2026, 11, 5)
    assert schedules.latest_run_on("yearly", 5, date(2026, 12, 4)) == date(2026, 1, 5)

    # "Send now" ignores the run day: the latest period that has ended
    assert schedules.send_now_period("monthly", date(2026, 12, 1)).label == "November 2026"
    assert schedules.send_now_period("monthly", date(2026, 12, 20)).label == "November 2026"
    assert schedules.send_now_period("quarterly", date(2026, 10, 2)).label == "Jul to Sep 2026"
    assert schedules.send_now_period("yearly", date(2027, 1, 2)).label == "2026"
    assert schedules.send_now_period("fy_end", date(2026, 4, 2)).label == "FY 2025-26"
    assert schedules.send_now_period("fy_end", date(2026, 3, 31)).label == "FY 2024-25"


def test_money_and_text_for_the_pdf():
    assert render.inr(12345678.4) == "Rs 1,23,45,678"
    assert render.inr(-1200) == "-Rs 1,200"
    assert render.inr(999) == "Rs 999"
    assert render.inr(100000.5, 2) == "Rs 1,00,000.50"
    assert render.num(1666.01164, 4) == "1,666.0116"
    assert render.clean("₹10 – fund “A”") == 'Rs 10 - fund "A"'
    assert render.clean("日本") == "??"
    assert render.hex_rgb("#1d4ed8") == (29, 78, 216)
    assert render.hex_rgb("not a colour") == render.DEFAULT_COLOUR


# ---------------------------------------------------------------- locked with the PAN, with the logo


@pytest.fixture
def branded_firm():
    """A firm of its own with a logo, an ARN and one investor with a PAN; removed afterwards."""
    tag = secrets.token_hex(4)
    logo = "data:image/png;base64," + base64.b64encode(png_logo()).decode()
    with SessionLocal() as db:
        firm = Firm(name=f"Statement Test {tag}", slug=f"st-{tag}", logo=logo, brand_color="#1d4ed8")
        db.add(firm)
        db.flush()
        db.add(Arn(firm_id=firm.id, code=f"ARN-{tag[:6]}", holder_name="Test", is_primary=True))
        client = Client(firm_id=firm.id, name="Meera Test", pan=f"ABCDE{secrets.randbelow(9000) + 1000}F",
                        email=f"meera-{tag}@example.test")
        db.add(client)
        db.commit()
        ids = (firm.id, client.id, client.pan, f"ARN-{tag[:6]}")
    yield ids
    with SessionLocal() as db:
        db.execute(delete(Firm).where(Firm.id == ids[0]))
        db.commit()


def test_valuation_pdf_opens_only_with_the_pan_and_shows_the_logo(branded_firm):
    firm_id, client_id, pan, arn = branded_firm
    with SessionLocal() as db:
        firm = db.get(Firm, firm_id)
        scope = Scope(firm_id, [client_id], None, "all")
        password = statements.password_for(db, scope)
        assert password == pan
        body = statements.build(db, firm, "valuation", scope, statements.Window(as_on=date.today()), password=password)

    reader = pypdf.PdfReader(io.BytesIO(body))
    assert reader.is_encrypted
    assert reader.decrypt("WRONG1234X") == pypdf.PasswordType.NOT_DECRYPTED
    assert reader.decrypt("") == pypdf.PasswordType.NOT_DECRYPTED
    assert reader.decrypt(pan.lower()) == pypdf.PasswordType.NOT_DECRYPTED

    reader = pypdf.PdfReader(io.BytesIO(body))
    assert reader.decrypt(pan) != pypdf.PasswordType.NOT_DECRYPTED
    page = reader.pages[0]
    text = page.extract_text()
    assert "Statement Test" in text and arn in text and "Valuation statement" in text
    assert "XXXXX" in text and pan not in text  # the PAN is masked on the page
    assert images_on(page) == 1  # the logo
    assert "market risks" in reader.pages[-1].extract_text()  # the disclaimer closes it

    # without a logo there is no image; without a password it opens straight away
    with SessionLocal() as db:
        firm = db.get(Firm, firm_id)
        firm.logo = None
        db.commit()
        plain = statements.build(db, firm, "valuation", Scope(firm_id, [client_id], None, "all"))
    reader = pypdf.PdfReader(io.BytesIO(plain))
    assert not reader.is_encrypted and images_on(reader.pages[0]) == 0


def test_no_pan_no_lock(branded_firm):
    firm_id, client_id, _, _ = branded_firm
    with SessionLocal() as db:
        db.get(Client, client_id).pan = None
        db.commit()
        with pytest.raises(statements.StatementError, match="no PAN"):
            statements.password_for(db, Scope(firm_id, [client_id], None, "all"))
        with pytest.raises(statements.StatementError, match="one investor"):
            statements.build(db, db.get(Firm, firm_id), "tax_package", Scope(firm_id, None, None, "agent"))


def test_every_statement_renders_for_a_family(partner):
    fam = head().family_id
    for kind in statements.KINDS:
        params = {"family_id": fam, "fy": "2025-26"} if kind != "tax_package" else {
            "client_id": head().id, "fy": "2025-26"}
        r = partner.get(f"/api/reports/statements/{kind}.pdf", params=params)
        assert r.status_code == 200, (kind, r.text)
        assert r.headers["content-type"] == "application/pdf" and r.content.startswith(b"%PDF")
        assert pypdf.PdfReader(io.BytesIO(r.content)).pages[0].extract_text()
    # the family head's PAN locks a family statement
    r = partner.get("/api/reports/statements/valuation.pdf", params={"family_id": fam, "protect": "true"})
    reader = pypdf.PdfReader(io.BytesIO(r.content))
    assert reader.is_encrypted and reader.decrypt(head().pan) != pypdf.PasswordType.NOT_DECRYPTED
    assert partner.get("/api/reports/statements/nothing.pdf").status_code == 404
    assert partner.get("/api/reports/statements/capital_gains.pdf", params={"family_id": fam, "fy": "2025"}
                       ).status_code == 422
    # a transaction or capital gains statement for the whole firm is too long for a PDF
    for kind in ("transactions", "capital_gains"):
        r = partner.get(f"/api/reports/statements/{kind}.pdf", params={"fy": "2025-26"})
        assert r.status_code == 422 and "CSV" in r.json()["detail"], kind
    assert partner.get("/api/reports/statements/tax_package.pdf").status_code == 422


def test_disclaimer_setting(partner, investor):
    with SessionLocal() as db:
        had = db.get(StatementSettings, demo_firm_id())
        old = had.disclaimer if had else None
    try:
        r = partner.put("/api/reports/statements/settings", json={"disclaimer": "Our own words for the foot."})
        assert r.status_code == 200 and r.json()["custom_disclaimer"]
        pdf = partner.get("/api/reports/statements/net_worth.pdf", params={"client_id": head().id})
        assert "Our own words" in pypdf.PdfReader(io.BytesIO(pdf.content)).pages[-1].extract_text()
        assert investor.put("/api/reports/statements/settings", json={"disclaimer": "x"}).status_code == 403
        r = partner.put("/api/reports/statements/settings", json={"disclaimer": ""})
        assert r.json()["disclaimer"] == statements.DEFAULT_DISCLAIMER
    finally:
        with SessionLocal() as db:
            row = db.get(StatementSettings, demo_firm_id())
            if had is None and row is not None:
                db.delete(row)
            elif row is not None:
                row.disclaimer = old
            db.commit()


# ---------------------------------------------------------------- monthly, once per period


@pytest.fixture
def cleanup_mail():
    with SessionLocal() as db:
        job_mark = db.scalar(select(func.max(Job.id))) or 0
        run_mark = db.scalar(select(func.max(ReportRun.id))) or 0
    made: list[int] = []
    yield made
    with SessionLocal() as db:
        # runs outlive a deleted schedule (schedule_id NULL), so also the ones this test left orphaned
        ours = (ReportRun.id > run_mark) & (ReportRun.schedule_id.in_(made) | ReportRun.schedule_id.is_(None))
        outbox = list(db.scalars(select(ReportRun.outbox_id).where(ours, ReportRun.outbox_id.is_not(None))))
        db.execute(delete(ReportRun).where(ours))
        db.execute(delete(ReportSchedule).where(ReportSchedule.id.in_(made)))
        if outbox:
            db.execute(delete(MailOutbox).where(MailOutbox.id.in_(outbox)))
        for job in db.scalars(select(Job).where(Job.id > job_mark, Job.kind.in_(("mail.send", "statements.send")))):
            ids = (job.payload or {}).get("ids") or []
            mine = job.kind == "statements.send" and (job.payload or {}).get("schedule_id") in made
            if mine or (ids and set(ids) <= set(outbox)):
                db.delete(job)
        db.commit()


def test_monthly_schedule_emails_the_attachment_once_per_period(cleanup_mail, investor):
    aarav = head()
    firm_id = demo_firm_id()
    with SessionLocal() as db:
        s = ReportSchedule(firm_id=firm_id, name="Monthly test", target="client", client_id=aarav.id,
                           reports=["valuation", "transactions"], frequency="monthly", day=5, held="all", protect=True,
                           next_run_on=date(2026, 12, 5))
        db.add(s)
        db.commit()
        sid = s.id
        cleanup_mail.append(sid)

        assert schedules.run_due(db, firm_id, date(2026, 12, 4), only=[sid])["schedules"] == []  # not yet due
        out = schedules.run_due(db, firm_id, date(2026, 12, 5), only=[sid])["schedules"]
        assert out[0]["sent"] == 1 and out[0]["period"] == "November 2026"
        assert db.get(ReportSchedule, sid).next_run_on == date(2027, 1, 5)

        # the job again the same day, a later day in the month, and "Send now": nothing more goes
        assert schedules.run_due(db, firm_id, date(2026, 12, 5), only=[sid])["schedules"] == []
        assert schedules.run_due(db, firm_id, date(2026, 12, 20), only=[sid])["schedules"] == []
        again = schedules.run_schedule_now(db, db.get(ReportSchedule, sid), date(2026, 12, 20))
        assert (again["sent"], again["already"]) == (0, 1)

        runs = db.scalars(select(ReportRun).where(ReportRun.schedule_id == sid)).all()
        assert [(r.period, r.status) for r in runs] == [("2026-11-01..2026-11-30", "sent")]
        mail = db.get(MailOutbox, runs[0].outbox_id)
        assert mail.to_address == aarav.email and mail.category == "transactional"
        assert "November 2026" in mail.subject and "PAN" in mail.text
        names = [a["filename"] for a in mail.attachments]
        assert len(names) == 2 and all(n.endswith(".pdf") for n in names)
        assert all(a["content_type"] == "application/pdf" for a in mail.attachments)
        pdf = pypdf.PdfReader(io.BytesIO(base64.b64decode(mail.attachments[0]["content_b64"])))
        assert pdf.is_encrypted and pdf.decrypt("WRONG1234X") == pypdf.PasswordType.NOT_DECRYPTED
        assert pdf.decrypt(aarav.pan) != pypdf.PasswordType.NOT_DECRYPTED
        assert "30 Nov 2026" in pdf.pages[0].extract_text()  # valued as on the period's last day

        # the next month is a new period: one more email
        out = schedules.run_due(db, firm_id, date(2027, 1, 5), only=[sid])["schedules"]
        assert out[0]["sent"] == 1 and out[0]["period"] == "December 2026"
        assert db.scalar(select(func.count()).select_from(ReportRun).where(
            ReportRun.schedule_id == sid, ReportRun.status == "sent")) == 2
        run_ids = list(db.scalars(select(ReportRun.id).where(ReportRun.schedule_id == sid)))

        # deleting the schedule keeps what it sent, under its name, and the investor can download it again
        db.delete(db.get(ReportSchedule, sid))
        db.commit()
        db.expire_all()  # the database set schedule_id to NULL, not the ORM
        kept = db.scalars(select(ReportRun).where(ReportRun.id.in_(run_ids))).all()
        assert len(kept) == 2 and all(r.schedule_id is None and r.schedule_name == "Monthly test" for r in kept)
    sent = {x["id"]: x for x in investor.get("/api/reports/statements/sent").json()}
    assert all(i in sent and sent[i]["schedule"] == "Monthly test" for i in run_ids)
    r = investor.get(f"/api/reports/statements/sent/{run_ids[0]}/valuation.pdf")
    assert r.status_code == 200
    assert pypdf.PdfReader(io.BytesIO(r.content)).decrypt(aarav.pan) != pypdf.PasswordType.NOT_DECRYPTED


def test_send_now_sends_the_period_that_just_ended(cleanup_mail):
    """On 1 December a monthly schedule that runs on the 5th sends November, not October."""
    aarav = head()
    with SessionLocal() as db:
        s = ReportSchedule(firm_id=demo_firm_id(), name="Send now test", target="client", client_id=aarav.id,
                           reports=["valuation"], frequency="monthly", day=5, next_run_on=date(2026, 12, 5))
        db.add(s)
        db.commit()
        cleanup_mail.append(s.id)
        out = schedules.run_schedule_now(db, s, date(2026, 12, 1))
        assert out["period"] == "November 2026" and out["sent"] == 1
        assert db.get(ReportSchedule, s.id).next_run_on == date(2026, 12, 5)  # its own date stays


def test_one_bad_schedule_does_not_stop_the_others(cleanup_mail, monkeypatch):
    """A segment whose rules no longer work fails alone; the firm's next schedule still sends. A statement
    that breaks leaves the investor's other statements in the email."""
    aarav = head()
    firm_id = demo_firm_id()
    with SessionLocal() as db:
        seg = ClientSegment(firm_id=firm_id, name=f"Broken {secrets.token_hex(3)}", rules={"match": "neither"})
        db.add(seg)
        db.flush()
        bad = ReportSchedule(firm_id=firm_id, name="Broken segment", target="segment", segment_id=seg.id,
                             reports=["valuation"], frequency="monthly", day=5, next_run_on=date(2026, 12, 5))
        good = ReportSchedule(firm_id=firm_id, name="Still runs", target="client", client_id=aarav.id,
                              reports=["valuation", "transactions"], frequency="monthly", day=5,
                              next_run_on=date(2026, 12, 5))
        db.add_all([bad, good])
        db.commit()
        cleanup_mail.extend([bad.id, good.id])
        seg_id, bad_id, good_id = seg.id, bad.id, good.id

        def broken(*_a, **_k):
            raise RuntimeError("renderer broke")

        monkeypatch.setitem(statements.RENDERERS, "transactions", broken)
        try:
            out = {x["schedule_id"]: x for x in schedules.run_due(db, firm_id, date(2026, 12, 5),
                                                                  only=[bad_id, good_id])["schedules"]}
            assert "segment" in out[bad_id]["error"]
            assert out[good_id]["sent"] == 1
            b = db.get(ReportSchedule, bad_id)
            db.refresh(b)
            assert b.next_run_on == date(2026, 12, 5) and b.last_result["error"]  # tried again tomorrow
            assert db.get(ReportSchedule, good_id).next_run_on == date(2027, 1, 5)
            run = db.scalar(select(ReportRun).where(ReportRun.schedule_id == good_id))
            assert run.status == "sent" and run.reports == ["valuation"] and "could not be made" in run.error
            assert len(db.get(MailOutbox, run.outbox_id).attachments) == 1
        finally:
            db.execute(delete(ReportSchedule).where(ReportSchedule.id == bad_id))
            db.execute(delete(ClientSegment).where(ClientSegment.id == seg_id))
            db.commit()


def test_schedule_skips_who_cannot_get_it(cleanup_mail):
    firm_id = demo_firm_id()
    with SessionLocal() as db:
        no_email = next((c for c in db.scalars(select(Client).where(Client.firm_id == firm_id)) if not c.email), None)
        if no_email is None:
            pytest.skip("the seed has no client without an email")
        s = ReportSchedule(firm_id=firm_id, name="Skip test", target="client", client_id=no_email.id,
                           reports=["valuation"], frequency="quarterly", day=5, next_run_on=date(2027, 1, 5))
        db.add(s)
        db.commit()
        cleanup_mail.append(s.id)
        out = schedules.run_due(db, firm_id, date(2027, 1, 5), only=[s.id])["schedules"][0]
        assert (out["sent"], out["skipped"]) == (0, 1)
        run = db.scalar(select(ReportRun).where(ReportRun.schedule_id == s.id))
        assert run.status == "skipped" and "email" in run.error and run.outbox_id is None


def test_schedules_api(partner, investor, cleanup_mail):
    aarav = head()
    r = partner.post("/api/reports/statements/schedules", json={
        "name": "Mehta monthly", "target": "family", "family_id": aarav.family_id,
        "reports": ["valuation", "sips", "valuation"], "frequency": "monthly", "day": 3})
    assert r.status_code == 201, r.text
    s = r.json()
    cleanup_mail.append(s["id"])
    assert s["reports"] == ["valuation", "sips"] and s["next_run_on"] and s["next_period"]
    assert "every member" in s["target_label"]
    assert any(x["id"] == s["id"] for x in partner.get("/api/reports/statements/schedules").json())

    r = partner.patch(f"/api/reports/statements/schedules/{s['id']}", json={"frequency": "fy_end", "day": 10})
    assert r.json()["frequency"] == "fy_end" and r.json()["next_run_on"].endswith("-04-10")
    r = partner.post(f"/api/reports/statements/schedules/{s['id']}/send")
    assert r.status_code == 202 and r.json()["job_id"]
    assert partner.get(f"/api/reports/statements/schedules/{s['id']}/runs").status_code == 200

    bad = partner.post("/api/reports/statements/schedules", json={
        "name": "x", "target": "client", "client_id": 10**9, "reports": ["valuation"], "frequency": "monthly"})
    assert bad.status_code == 404
    bad = partner.post("/api/reports/statements/schedules", json={
        "name": "x", "target": "client", "client_id": aarav.id, "reports": ["nope"], "frequency": "monthly"})
    assert bad.status_code == 422

    # investors do not manage schedules
    assert investor.get("/api/reports/statements/schedules").status_code == 403
    assert investor.post("/api/reports/statements/schedules", json={}).status_code in (403, 422)
    assert partner.delete(f"/api/reports/statements/schedules/{s['id']}").status_code == 204
    assert partner.get(f"/api/reports/statements/schedules/{s['id']}/runs").status_code == 404


# ---------------------------------------------------------------- an investor sees only their own


def test_investor_downloads_only_their_own(investor, partner, cleanup_mail):
    firm_id = demo_firm_id()
    me, sister = head(), relative()  # the investor heads their family
    with SessionLocal() as db:
        other = db.scalar(select(Client).where(Client.firm_id == firm_id, Client.family_id != me.family_id)
                          .order_by(Client.id).limit(1))
        foreign = db.scalar(select(Client.id).where(Client.firm_id != firm_id).limit(1))
        s = ReportSchedule(firm_id=firm_id, name="Ownership test", target="client", client_id=other.id,
                           reports=["valuation"], frequency="monthly", day=5)
        db.add(s)
        db.flush()
        cleanup_mail.append(s.id)
        theirs = ReportRun(firm_id=firm_id, schedule_id=s.id, client_id=other.id, period="2026-10-01..2026-10-31",
                           period_label="October 2026", status="sent", reports=["valuation"])
        mine = ReportRun(firm_id=firm_id, schedule_id=s.id, client_id=me.id, period="2026-10-01..2026-10-31",
                         period_label="October 2026", status="sent", reports=["valuation"])
        db.add_all([theirs, mine])
        db.commit()
        theirs_id, mine_id = theirs.id, mine.id

    # their own, and their family's as its head
    r = investor.get("/api/reports/statements/valuation.pdf", params={"protect": "true"})
    assert r.status_code == 200
    assert pypdf.PdfReader(io.BytesIO(r.content)).decrypt(me.pan) != pypdf.PasswordType.NOT_DECRYPTED
    assert investor.get("/api/reports/statements/valuation.pdf", params={"client_id": sister.id}).status_code == 200
    # nobody else's: another family of the firm, another firm's client, another family by id
    for params in ({"client_id": other.id}, {"client_id": foreign or 10**9}, {"family_id": other.family_id}):
        assert investor.get("/api/reports/statements/valuation.pdf", params=params).status_code == 404, params
        assert investor.get("/api/reports/statements/sent", params=params).status_code == 404, params

    sent = investor.get("/api/reports/statements/sent").json()
    ids = {x["id"] for x in sent}
    assert mine_id in ids and theirs_id not in ids
    assert investor.get(f"/api/reports/statements/sent/{mine_id}/valuation.pdf").status_code == 200
    assert investor.get(f"/api/reports/statements/sent/{theirs_id}/valuation.pdf").status_code == 404
    assert investor.get(f"/api/reports/statements/sent/{mine_id}/transactions.pdf").status_code == 404
    # the office sees both
    assert partner.get(f"/api/reports/statements/sent/{theirs_id}/valuation.pdf").status_code == 200


# ---------------------------------------------------------------- a login that sees part of the firm


@pytest.fixture
def split_family():
    """A family of two in the demo firm, and an RM (Reports: view, add, delete; no export) who has only one
    of them. Removed afterwards."""
    from fastapi.testclient import TestClient

    tag = secrets.token_hex(3)
    password = "p43-" + secrets.token_urlsafe(10)
    firm_id = demo_firm_id()
    with SessionLocal() as db:
        fam = Family(firm_id=firm_id, name=f"Split {tag}")
        db.add(fam)
        db.flush()
        mine = Client(firm_id=firm_id, name=f"Mine {tag}", family_id=fam.id, is_family_head=True,
                      email=f"mine-{tag}@demo.test", pan=f"MINEA{secrets.randbelow(9000) + 1000}M")
        theirs = Client(firm_id=firm_id, name=f"Theirs {tag}", family_id=fam.id,
                        email=f"theirs-{tag}@demo.test", pan=f"THEIR{secrets.randbelow(9000) + 1000}T")
        rm = User(firm_id=firm_id, email=f"p43-rm-{tag}@demo.test", name="Rita RM", role="rm",
                  password_hash=hash_password(password))
        role = AccessRole(firm_id=firm_id, name=f"P43 no export {tag}", perms={"reports": ["view", "edit", "delete"]})
        db.add_all([mine, theirs, rm, role])
        db.flush()
        db.add(TeamProfile(user_id=rm.id, firm_id=firm_id, access_role_id=role.id))
        db.add(ClientAssignment(client_id=mine.id, firm_id=firm_id, rm_user_id=rm.id))
        db.commit()
        ids = {"firm": firm_id, "family": fam.id, "mine": mine.id, "theirs": theirs.id, "rm": rm.id, "role": role.id}
    client = TestClient(app)
    assert client.post("/api/auth/login", json={"email": f"p43-rm-{tag}@demo.test", "password": password}).status_code == 200
    ids["client"] = client
    yield ids
    with SessionLocal() as db:
        db.execute(delete(ReportSchedule).where(ReportSchedule.family_id == ids["family"]))
        db.execute(delete(ReportSchedule).where(ReportSchedule.client_id.in_([ids["mine"], ids["theirs"]])))
        db.execute(delete(Client).where(Client.id.in_([ids["mine"], ids["theirs"]])))
        db.execute(delete(Family).where(Family.id == ids["family"]))
        db.execute(delete(TeamProfile).where(TeamProfile.user_id == ids["rm"]))
        db.execute(delete(AccessRole).where(AccessRole.id == ids["role"]))
        db.execute(delete(User).where(User.id == ids["rm"]))
        db.commit()


def test_rm_who_sees_part_of_a_family(split_family, partner):
    rm, fam = split_family["client"], split_family["family"]
    body = {"name": "Split family", "target": "family", "family_id": fam, "reports": ["valuation"], "frequency": "monthly"}
    # no family schedule: it would email a member outside the RM's book
    assert rm.post("/api/reports/statements/schedules", json=body).status_code == 404
    # their own client is fine
    r = rm.post("/api/reports/statements/schedules", json={**body, "target": "client", "client_id": split_family["mine"]})
    assert r.status_code == 201, r.text
    assert rm.post("/api/reports/statements/schedules", json={
        **body, "target": "client", "client_id": split_family["theirs"]}).status_code == 404

    # the partner's schedule for the whole family stays out of the RM's reach
    r = partner.post("/api/reports/statements/schedules", json=body)
    assert r.status_code == 201, r.text
    sid = r.json()["id"]
    assert all(x["id"] != sid for x in rm.get("/api/reports/statements/schedules").json())
    assert rm.get(f"/api/reports/statements/schedules/{sid}/runs").status_code == 404
    assert rm.patch(f"/api/reports/statements/schedules/{sid}", json={"day": 9}).status_code == 404
    assert rm.post(f"/api/reports/statements/schedules/{sid}/send").status_code == 404
    assert rm.delete(f"/api/reports/statements/schedules/{sid}").status_code == 404

    # a statement for one client is a view; one for the whole book is an export, which this role lacks
    assert rm.get("/api/reports/statements/valuation.pdf", params={"client_id": split_family["mine"]}).status_code == 200
    assert rm.get("/api/reports/statements/valuation.pdf", params={"family_id": fam}).status_code == 200
    r = rm.get("/api/reports/statements/valuation.pdf")
    assert r.status_code == 403 and "export" in r.json()["detail"]
    assert rm.get("/api/reports/statements/valuation.pdf", params={"client_id": split_family["theirs"]}).status_code == 404
