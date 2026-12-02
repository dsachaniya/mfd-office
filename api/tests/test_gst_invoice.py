"""GST tax invoices, credit notes and GSTR-1 (package P33).

Each test numbers its documents in its own series (a random prefix), dates them in a month far
ahead (May 2031) so the GSTR-1 check sees only them, keeps PDFs on a temporary disk, and removes
every row it made.
"""

from __future__ import annotations

import csv
import io
import secrets
import threading
import time
import uuid
from datetime import UTC, datetime

import pypdfium2 as pdfium
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, func, select

from app.db import SessionLocal
from app.integrations import storage
from app.integrations.razorpay import billing_settings
from app.integrations.storage import LocalDisk
from app.jobs import registry
from app.jobs.registry import JobContext
from app.main import app
from app.model_parts.billing import FirmBillingProfile, Payment, WebhookEvent
from app.model_parts.data_requests import RetainedBillingRecord
from app.model_parts.invoices import GstInvoice, GstInvoiceSequence
from app.model_parts.jobs import Job
from app.model_parts.mail import MailOutbox
from app.models import Firm, User
from app.security import hash_password
from app.services import data_erasure
from app.services.billing import gst
from app.services.billing import gstin as gstin_rules
from app.services.billing import subscriptions as billing

PASSWORD = "p33-gst-invoice-otter-71"
MAY_2031 = datetime(2031, 5, 10, 6, 30, tzinfo=UTC)
SUPPLIER_STATE = "27"  # Maharashtra


def make_gstin(state: str) -> str:
    first = f"{state}ABCDE{secrets.randbelow(9000) + 1000}F1Z"
    return first + gstin_rules.check_char(first)


def pdf_text(data: bytes) -> str:
    doc = pdfium.PdfDocument(data)
    try:
        return "\n".join(doc[i].get_textpage().get_text_range() for i in range(len(doc)))
    finally:
        doc.close()


def series_tag(first: str) -> str:
    return first + secrets.token_hex(2).upper()[:3]


class World:
    def __init__(self):
        self.firm_ids: list[int] = []
        self.emails: list[str] = []
        self.series: list[str] = []
        self.webhooks: list[str] = []

    def firm(self, state: str | None = SUPPLIER_STATE, gstin: str | None = None, billing_email: bool = True) -> int:
        tag = uuid.uuid4().hex[:8]
        with SessionLocal() as db:
            firm = Firm(name=f"P33 Test {tag}", slug=f"p33-{tag}", contact_email=f"p33-{tag}@demo.test")
            db.add(firm)
            db.flush()
            self.emails.append(firm.contact_email)
            if state:
                email = f"p33-bill-{tag}@demo.test" if billing_email else None
                if email:
                    self.emails.append(email)
                db.add(FirmBillingProfile(firm_id=firm.id, legal_name=f"P33 Advisers {tag} LLP", address="12 MG Road",
                                          city="Pune", pincode="411001", state_code=state, gstin=gstin, billing_email=email))
            db.commit()
            self.firm_ids.append(firm.id)
            return firm.id

    def partner(self, firm_id: int) -> TestClient:
        email = f"p33-{uuid.uuid4().hex[:10]}@demo.test"
        with SessionLocal() as db:
            db.add(User(firm_id=firm_id, email=email, name="P33 Tester", role="partner", password_hash=hash_password(PASSWORD),
                        is_active=True, email_verified_at=datetime.now(UTC)))
            db.commit()
        self.emails.append(email)
        c = TestClient(app)
        r = c.post("/api/auth/login", json={"email": email, "password": PASSWORD})
        assert r.status_code == 200, r.text
        return c

    def payment(self, firm_id: int, amount: int = 117_900, *, status: str = "captured", raw: dict | None = None) -> int:
        with SessionLocal() as db:
            p = Payment(firm_id=firm_id, razorpay_payment_id=f"pay_p33{secrets.token_hex(6)}", amount_paise=amount,
                        status=status, paid_at=MAY_2031, invoice_status="queued", raw=raw)
            db.add(p)
            db.commit()
            return p.id

    def cleanup(self):
        with SessionLocal() as db:
            mails = list(db.scalars(select(MailOutbox.id).where(MailOutbox.to_address.in_(self.emails)))) if self.emails else []
            if mails:
                for job in db.scalars(select(Job).where(Job.kind == "mail.send", Job.firm_id.is_(None))):
                    if set((job.payload or {}).get("ids") or []) & set(mails):
                        db.delete(job)
                db.execute(delete(MailOutbox).where(MailOutbox.id.in_(mails)))
            if self.firm_ids:
                mine = GstInvoice.buyer_firm_id.in_(self.firm_ids)
                db.execute(delete(GstInvoice).where(mine, GstInvoice.kind == "credit_note"))
                db.execute(delete(GstInvoice).where(mine))
                db.execute(delete(RetainedBillingRecord).where(RetainedBillingRecord.former_firm_id.in_(self.firm_ids)))
                db.execute(delete(User).where(User.firm_id.in_(self.firm_ids)))
                db.execute(delete(Firm).where(Firm.id.in_(self.firm_ids)))
            if self.webhooks:
                db.execute(delete(WebhookEvent).where(WebhookEvent.event_id.in_(self.webhooks)))
            if self.series:
                db.execute(delete(GstInvoice).where(GstInvoice.series.in_(self.series)))
                db.execute(delete(GstInvoiceSequence).where(GstInvoiceSequence.series.in_(self.series)))
            db.commit()


@pytest.fixture
def world(monkeypatch, tmp_path):
    w = World()
    prefix, credit = series_tag("T"), series_tag("C")
    w.series += [prefix, credit, gst.practice_series(prefix), gst.practice_series(credit)]
    monkeypatch.setattr(billing_settings, "billing_mode", "live")  # real tax invoices unless a test says otherwise
    monkeypatch.setattr(gst.invoice_settings, "prefix", prefix)
    monkeypatch.setattr(gst.invoice_settings, "credit_prefix", credit)
    monkeypatch.setattr(gst.invoice_settings, "supplier_state_code", SUPPLIER_STATE)
    monkeypatch.setattr(gst.invoice_settings, "supplier_legal_name", "MFD Office Technologies Private Limited")
    monkeypatch.setattr(gst.invoice_settings, "supplier_address", "4th floor, Baner Road, Pune 411045")
    monkeypatch.setattr(gst.invoice_settings, "supplier_gstin", make_gstin(SUPPLIER_STATE))
    storage.use_storage(LocalDisk(tmp_path / "files"))
    try:
        yield w
    finally:
        storage.use_storage(None)
        w.cleanup()


# ---------------------------------------------------------------- rules

def test_numbers_years_words_and_tax_split():
    from datetime import date

    assert gst.fy_of(date(2027, 3, 31)) == "26-27" and gst.fy_of(date(2027, 4, 1)) == "27-28"
    assert gst.format_number("MO", "26-27", 123) == "MO/26-27/000123"
    assert len(gst.format_number("MOC", "26-27", 999_999)) == 16
    with pytest.raises(gst.InvoiceError):
        gst.format_number("MOC", "26-27", 1_000_000)  # would be 17 characters
    assert gst.amount_in_words(117_900) == "Rupees One Thousand One Hundred Seventy-Nine Only"
    assert gst.amount_in_words(1_234_567_850) == (
        "Rupees One Crore Twenty-Three Lakh Forty-Five Thousand Six Hundred Seventy-Eight and Fifty Paise Only")
    for total in (117_900, 294_900, 1, 99, 707_900):
        intra, inter = gst.split_tax(total, 18, True), gst.split_tax(total, 18, False)
        assert intra.total == inter.total == total
        assert abs(intra.cgst - intra.sgst) <= 1 and intra.igst == 0 and inter.cgst == inter.sgst == 0
    assert gst.retain_until(date(2026, 12, 1)) == date(2033, 12, 31)  # 72 months from the 26-27 annual return


# ---------------------------------------------------------------- numbering under load

def test_numbers_have_no_gaps_or_duplicates_under_concurrent_creation(world):
    firm_id = world.firm()
    payments = [world.payment(firm_id) for _ in range(12)]
    rolled_back = world.payment(firm_id)
    start = threading.Barrier(len(payments) + 1)
    errors: list[BaseException] = []

    def make(pid: int, commit: bool) -> None:
        try:
            start.wait()
            with SessionLocal() as db:
                gst.create_invoice(db, pid, at=MAY_2031, email=False)
                time.sleep(0.02)  # hold the number a moment, so the others queue behind it
                if commit:
                    db.commit()
                else:
                    db.rollback()
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=make, args=(pid, True)) for pid in payments]
    threads.append(threading.Thread(target=make, args=(rolled_back, False)))
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert not errors, errors

    prefix = gst.invoice_settings.prefix
    with SessionLocal() as db:
        rows = list(db.scalars(select(GstInvoice).where(GstInvoice.series == prefix).order_by(GstInvoice.seq)))
        assert [r.seq for r in rows] == list(range(1, len(payments) + 1))  # the rolled-back number was given back
        assert len({r.number for r in rows}) == len(rows) and all(len(r.number) <= 16 for r in rows)
        assert rows[0].number == f"{prefix}/31-32/{1:0{9 - len(prefix)}d}"
        assert db.get(Payment, rolled_back).invoice_status == "queued"
        # a repeat gives the same invoice back, and the waiting payment takes the next number
        again = gst.create_invoice(db, payments[0], at=MAY_2031, email=False)
        assert again.seq == next(r.seq for r in rows if r.payment_id == payments[0])
        late = gst.create_invoice(db, rolled_back, at=MAY_2031, email=False)
        db.commit()
        assert late.seq == len(payments) + 1
        assert db.get(Payment, rolled_back).invoice_status == "done"


# ---------------------------------------------------------------- tax and the PDF

def test_same_state_gets_cgst_and_sgst_and_another_state_gets_igst(world):
    home = world.firm(SUPPLIER_STATE, make_gstin(SUPPLIER_STATE))
    away = world.firm("29", make_gstin("29"))  # Karnataka
    with SessionLocal() as db:
        a = gst.create_invoice(db, world.payment(home, 117_900), at=MAY_2031, email=False)
        b = gst.create_invoice(db, world.payment(away, 117_900), at=MAY_2031, email=False)
        db.commit()
        assert a.place_of_supply == "27" and a.cgst_paise > 0 and a.sgst_paise > 0 and a.igst_paise == 0
        assert b.place_of_supply == "29" and b.igst_paise > 0 and a.cgst_paise + a.sgst_paise == b.igst_paise
        for inv in (a, b):
            assert inv.total_paise == 117_900 == inv.taxable_paise + inv.cgst_paise + inv.sgst_paise + inv.igst_paise
            assert inv.taxable_paise == 99_915 and inv.supplier_gstin and inv.buyer_gstin and not inv.practice

        text = pdf_text(gst.pdf_bytes(a))
        assert "TAX INVOICE" in text and a.number in text and "CGST @ 9%" in text and "SGST @ 9%" in text
        assert "Rupees One Thousand One Hundred Seventy-Nine Only" in text
        assert "Authorised signatory" in text and "For MFD Office Technologies Private Limited" in text
        assert a.buyer_gstin in text and "998315" in text and "Maharashtra (27)" in text
        text_b = pdf_text(gst.pdf_bytes(b))
        assert "IGST @ 18%" in text_b and "CGST" not in text_b and "Karnataka (29)" in text_b


def test_a_firm_with_no_billing_details_is_billed_as_unregistered_in_the_suppliers_state(world, monkeypatch):
    firm_id = world.firm(state=None)
    monkeypatch.setattr(gst.invoice_settings, "supplier_gstin", "")
    with SessionLocal() as db:
        inv = gst.create_invoice(db, world.payment(firm_id, 50_000), at=MAY_2031, email=False)
        db.commit()
        assert inv.buyer_gstin is None and inv.place_of_supply == SUPPLIER_STATE and inv.cgst_paise and inv.practice
        assert inv.series == gst.practice_series(gst.invoice_settings.prefix)  # no GSTIN: a test document
        text = pdf_text(gst.pdf_bytes(inv))
        assert "TEST INVOICE" in text and "not a tax invoice" in text and "GSTIN was not set" in text


# ---------------------------------------------------------------- the job and the email

def test_invoice_create_job_makes_one_invoice_and_emails_it(world):
    firm_id = world.firm()
    with SessionLocal() as db:
        payment = billing.record_payment(db, firm_id, None, {
            "id": f"pay_p33{secrets.token_hex(6)}", "amount": 294_900, "currency": "INR", "status": "captured",
            "method": "upi", "created_at": int(MAY_2031.timestamp())})
        db.commit()
        world_job = db.get(Job, payment.invoice_job_id)
        assert world_job.kind == "invoice.create" and payment.invoice_status == "queued"
        handler = registry.get("invoice.create")
        assert handler.fn.__module__ == "app.jobs.handlers.invoices"  # ours, not billing's placeholder

        ctx = JobContext(job_id=world_job.id, kind="invoice.create", firm_id=firm_id, payload=world_job.payload, attempt=1, db=db)
        first = handler.fn(ctx)
        db.commit()
        second = handler.fn(ctx)  # a retry changes nothing
        db.commit()
        assert first["invoice"] == second["invoice"]
        assert db.scalar(select(func.count()).select_from(GstInvoice).where(GstInvoice.payment_id == payment.id)) == 1
        db.refresh(payment)
        assert payment.invoice_status == "done"
        inv = db.scalar(select(GstInvoice).where(GstInvoice.payment_id == payment.id))
        assert inv.emailed_at is not None and inv.retain_until.year >= 2033
        mail = db.scalar(select(MailOutbox).where(MailOutbox.to_address.like("p33-bill-%"), MailOutbox.subject.contains(inv.number)))
        assert mail is not None and mail.attachments[0]["content_type"] == "application/pdf"
        assert mail.attachments[0]["filename"] == gst.file_name(inv)


def test_sweep_invoices_waiting_payments_and_credits_refunds_once(world):
    firm_id = world.firm()
    pid = world.payment(firm_id, 117_900)
    with SessionLocal() as db:
        out = gst.invoice_waiting(db, at=MAY_2031, firm_id=firm_id)
        assert out == {"invoiced": 1, "skipped": 0, "failed": 0}
        inv = db.scalar(select(GstInvoice).where(GstInvoice.payment_id == pid))
        assert inv is not None

        # Razorpay reports a partial refund, then the rest
        payment = db.get(Payment, pid)
        payment.raw = {"amount_refunded": 50_000, "refund_status": "partial"}
        db.commit()
        assert gst.credit_refunds(db, at=MAY_2031, firm_id=firm_id) == 1
        assert gst.credit_refunds(db, at=MAY_2031, firm_id=firm_id) == 0  # nothing new: no second note
        payment = db.get(Payment, pid)
        payment.status, payment.raw = "refunded", {"amount_refunded": 117_900, "refund_status": "full"}
        db.commit()
        assert gst.credit_refunds(db, at=MAY_2031, firm_id=firm_id) == 1
        notes = list(db.scalars(select(GstInvoice).where(GstInvoice.original_invoice_id == inv.id).order_by(GstInvoice.seq)))
        assert [n.total_paise for n in notes] == [50_000, 67_900]
        assert [n.seq for n in notes] == [1, 2] and notes[0].series == gst.invoice_settings.credit_prefix
        for part in ("taxable_paise", "cgst_paise", "sgst_paise", "igst_paise"):
            assert sum(getattr(n, part) for n in notes) == getattr(inv, part)  # fully credited, to the paisa
        assert "CREDIT NOTE" in pdf_text(gst.pdf_bytes(notes[0])) and inv.number in pdf_text(gst.pdf_bytes(notes[0]))
        with pytest.raises(gst.InvoiceError):
            gst.create_credit_note(db, inv.id, 1, "Nothing left", at=MAY_2031)


# ---------------------------------------------------------------- GSTR-1

def test_gstr1_csv_totals_match_the_invoices(world, owner):
    b2b = world.firm(SUPPLIER_STATE, make_gstin(SUPPLIER_STATE))
    b2b_away = world.firm("07", make_gstin("07"))
    b2c_home = world.firm(SUPPLIER_STATE)
    b2c_away = world.firm("33")
    with SessionLocal() as db:
        made = [gst.create_invoice(db, world.payment(f, amt), at=MAY_2031, email=False)
                for f, amt in ((b2b, 117_900), (b2b_away, 294_900), (b2c_home, 117_900), (b2c_away, 707_900), (b2c_home, 60_000))]
        db.commit()
        gst.create_credit_note(db, made[1].id, 100_000, "Refund", at=MAY_2031, email=False)  # CDNR
        gst.create_credit_note(db, made[2].id, 20_000, "Refund", at=MAY_2031, email=False)  # lowers B2CS
        db.commit()

        docs = gst.month_documents(db, "2031-05")
        sums = {kind: {k: sum(getattr(d, k) for d in docs if d.kind == kind) / 100
                       for k in ("total_paise", "taxable_paise", "igst_paise", "cgst_paise", "sgst_paise")}
                for kind in ("invoice", "credit_note")}

    r = owner.get("/api/admin/invoices/gstr1.csv", params={"month": "2031-05"})
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/csv")
    rows = list(csv.DictReader(io.StringIO(r.text)))
    def by(section):
        return [x for x in rows if x["Section"] == section]
    def money(x, col):
        return float(x[col] or 0)
    totals = {x["Type"]: x for x in by("TOTAL")}

    for kind, label in (("invoice", "Tax invoices"), ("credit_note", "Credit notes")):
        assert money(totals[label], "Value") == pytest.approx(sums[kind]["total_paise"])
        assert money(totals[label], "Taxable value") == pytest.approx(sums[kind]["taxable_paise"])
        assert money(totals[label], "IGST") == pytest.approx(sums[kind]["igst_paise"])
        assert money(totals[label], "CGST") == pytest.approx(sums[kind]["cgst_paise"])
        assert money(totals[label], "SGST") == pytest.approx(sums[kind]["sgst_paise"])
    net_taxable = sums["invoice"]["taxable_paise"] - sums["credit_note"]["taxable_paise"]
    assert money(totals["Net"], "Taxable value") == pytest.approx(net_taxable)

    # the sections add up to the same net, and so does the SAC summary
    sections = (sum(money(x, "Taxable value") for x in by("B2B") + by("B2CL") + by("B2CS"))
                - sum(money(x, "Taxable value") for x in by("CDNR") + by("CDNUR")))
    assert sections == pytest.approx(net_taxable)
    assert sum(money(x, "Taxable value") for x in by("HSN")) == pytest.approx(net_taxable)
    mine = {inv.number for inv in made}
    assert {x["Number"] for x in by("B2B")} >= {made[0].number, made[1].number}
    assert not mine & {x["Number"] for x in by("B2CS")}  # B2CS is by state, not by invoice
    assert any(x["Place of supply"] == "33-Tamil Nadu" for x in by("B2CS"))
    assert any(x["Original number"] == made[1].number for x in by("CDNR"))

    listing = owner.get("/api/admin/invoices", params={"month": "2031-05"}).json()
    assert listing["totals"]["invoice"]["taxable"] == pytest.approx(sums["invoice"]["taxable_paise"])


# ---------------------------------------------------------------- firm deletion

def test_deleting_a_firm_keeps_its_invoices(world):
    firm_id = world.firm()
    with SessionLocal() as db:
        inv = gst.create_invoice(db, world.payment(firm_id), at=MAY_2031, email=False)
        db.commit()
        inv_id, number = inv.id, inv.number
        original_pdf = gst.pdf_bytes(inv)

        result = data_erasure.hard_delete_firm(db, firm_id, force=True)
        db.commit()
        assert result["billing_kept"]["invoice"] >= 1
        assert db.get(Firm, firm_id) is None

        db.expire_all()
        kept = db.get(GstInvoice, inv_id)
        assert kept is not None and kept.number == number  # the invoice itself is not deleted
        assert kept.firm_id is None and kept.buyer_firm_id == firm_id and kept.payment_id is None
        assert gst.pdf_bytes(kept) == original_pdf  # stored under the platform's prefix 0/, not the firm's
        assert kept.pdf_key.startswith("0/gst_invoice/")
        copy = db.scalar(select(RetainedBillingRecord).where(RetainedBillingRecord.former_firm_id == firm_id,
                                                             RetainedBillingRecord.kind == "invoice"))
        assert copy.record["document"] == "gst_invoice" and copy.record["number"] == number
        assert storage.get_storage().get(copy.storage_key) == original_pdf
        # a repeat keeps no second copy
        assert data_erasure.firm_row_counts(db, firm_id) == {}


# ---------------------------------------------------------------- the API

def test_a_firm_sees_and_downloads_only_its_own_invoices(world, owner):
    mine, theirs = world.firm(), world.firm("29")
    office = world.partner(mine)
    with SessionLocal() as db:
        a = gst.create_invoice(db, world.payment(mine), at=MAY_2031, email=False)
        b = gst.create_invoice(db, world.payment(theirs), at=MAY_2031, email=False)
        db.commit()
        a_id, b_id, a_number = a.id, b.id, a.number

    listing = office.get("/api/billing/invoices").json()
    assert [i["number"] for i in listing["invoices"]] == [a_number]
    r = office.get(f"/api/billing/invoices/{a_id}/pdf")
    assert r.status_code == 200 and r.headers["content-type"] == "application/pdf" and r.content.startswith(b"%PDF")
    assert office.get(f"/api/billing/invoices/{b_id}/pdf").status_code == 404
    assert office.get("/api/admin/invoices").status_code == 403
    assert office.get("/api/admin/invoices/gstr1.csv", params={"month": "2031-05"}).status_code == 403
    assert office.post(f"/api/admin/invoices/{a_id}/credit-note", json={"amount": 10, "reason": "Test"}).status_code == 403

    assert owner.get(f"/api/admin/invoices/{b_id}/pdf").status_code == 200
    r = owner.post(f"/api/admin/invoices/{a_id}/credit-note", json={"amount": 100, "reason": "Goodwill refund"})
    assert r.status_code == 201, r.text
    note = r.json()
    assert note["kind"] == "credit_note" and note["total"] == 100 and note["original_invoice_id"] == a_id
    r = owner.post(f"/api/admin/invoices/{a_id}/credit-note", json={"amount": 5000, "reason": "Too much"})
    assert r.status_code == 400
    assert owner.get("/api/admin/invoices/gstr1.csv", params={"month": "2031-13"}).status_code == 400
    found = owner.get("/api/admin/invoices", params={"q": a_number}).json()["invoices"]
    assert found[0]["number"] == a_number and found[0]["credited"] == 100


def test_production_needs_the_supplier_details(monkeypatch):
    s = gst.InvoiceSettings(supplier_gstin="", supplier_address="", supplier_legal_name="MFD Office")
    assert s.problems("dev", "live") == []
    found = " ".join(s.problems("prod", "live"))
    assert "INVOICE_SUPPLIER_GSTIN" in found and "INVOICE_SUPPLIER_ADDRESS" in found and "LEGAL_NAME" in found
    assert gst.InvoiceSettings(supplier_gstin="").problems("prod", "mock") == []
    good = gst.InvoiceSettings(supplier_gstin=make_gstin("27"), supplier_state_code="27", supplier_address="Pune",
                               supplier_legal_name="MFD Office Technologies Private Limited")
    assert good.problems("prod", "live") == []
    assert "INVOICE_SUPPLIER_GSTIN" in " ".join(
        gst.InvoiceSettings(supplier_gstin=make_gstin("29"), supplier_state_code="27", supplier_address="Pune",
                            supplier_legal_name="X Pvt Ltd").problems("prod", "live"))


# ---------------------------------------------------------------- review fixes

def test_razorpay_test_mode_payments_get_test_documents_left_out_of_gstr1(world, owner, monkeypatch):
    monkeypatch.setattr(billing_settings, "billing_mode", "test")
    firm_id = world.firm()
    prefix = gst.invoice_settings.prefix
    with SessionLocal() as db:
        inv = gst.create_invoice(db, world.payment(firm_id, 117_900), at=MAY_2031)
        db.commit()
        assert inv.practice and inv.supplier_gstin  # the GSTIN is set, but the payment was a test one
        assert inv.series == gst.practice_series(prefix) and inv.number.startswith(f"T{prefix}/31-32/")
        assert not db.scalar(select(GstInvoiceSequence).where(GstInvoiceSequence.series == prefix))  # the real series is untouched
        note = gst.create_credit_note(db, inv.id, 10_000, "Refund", at=MAY_2031, email=False)
        db.commit()
        assert note.practice and note.series == gst.practice_series(gst.invoice_settings.credit_prefix)
        text = pdf_text(gst.pdf_bytes(inv))
        assert "TEST INVOICE" in text and "TAX INVOICE" not in text and "Razorpay's test mode" in text
        mail = db.scalar(select(MailOutbox).where(MailOutbox.to_address.like("p33-bill-%"), MailOutbox.subject.contains(inv.number)))
        assert mail is not None and "not a tax invoice" in mail.subject and not mail.subject.startswith("Tax invoice")
        assert all(not d.practice for d in gst.month_documents(db, "2031-05"))
        assert inv.number not in gst.gstr1_csv(db, "2031-05") and note.number not in gst.gstr1_csv(db, "2031-05")
        assert gst.month_totals(db, "2031-05")["practice_count"] >= 2
    assert gst.InvoiceSettings(supplier_gstin="", supplier_address="").problems("prod", "test") == []  # not demanded in test mode
    listing = owner.get("/api/admin/invoices", params={"q": inv.number}).json()
    assert listing["invoices"][0]["practice"] is True and listing["settings"]["practice"] is True


def test_two_sweeps_at_once_make_one_credit_note_for_a_refund(world):
    firm_id = world.firm()
    pid = world.payment(firm_id, 117_900)
    with SessionLocal() as db:
        inv = gst.create_invoice(db, pid, at=MAY_2031, email=False)
        payment = db.get(Payment, pid)
        payment.raw = {"amount_refunded": 50_000}
        db.commit()
        inv_id = inv.id

    holder = SessionLocal()
    try:  # the first sweep holds the invoice's lock with its note not yet committed
        first = gst.create_credit_note(holder, inv_id, None, "Refund", up_to=50_000, at=MAY_2031, email=False)
        assert first is not None and first.total_paise == 50_000
        made: list[int] = []

        def sweep() -> None:
            with SessionLocal() as db:
                made.append(gst.credit_refunds(db, at=MAY_2031, firm_id=firm_id))

        second = threading.Thread(target=sweep)
        second.start()
        time.sleep(0.5)  # the second sweep is now waiting for the lock
        holder.commit()
        second.join(30)
    finally:
        holder.close()
    assert made == [0]
    with SessionLocal() as db:
        notes = list(db.scalars(select(GstInvoice).where(GstInvoice.original_invoice_id == inv_id)))
        assert [n.total_paise for n in notes] == [50_000]


def test_partial_credit_notes_never_take_a_part_below_zero():
    import random

    rng = random.Random(33)
    for total, intra in [(11_800, True), (11_800, False), (117_900, True), (1, True), (3, True), (99, False)]:
        original = gst.split_tax(total, 18, intra)
        for _ in range(300):
            left = original
            notes = []
            while left.total > 0:
                amount = rng.randint(1, left.total) if rng.random() < 0.8 else rng.randint(1, min(3, left.total))
                part = gst.split_credit(amount, left, intra)
                assert part.total == amount
                assert min(part.taxable, part.cgst, part.sgst, part.igst) >= 0
                left = gst.Tax(left.taxable - part.taxable, left.cgst - part.cgst, left.sgst - part.sgst, left.igst - part.igst)
                assert min(left.taxable, left.cgst, left.sgst, left.igst) >= 0, (total, notes, part)
                notes.append(part)
            assert left == gst.Tax(0, 0, 0, 0)


def test_one_failing_payment_does_not_stop_the_sweep(world, monkeypatch):
    from sqlalchemy.exc import IntegrityError

    firm_id = world.firm()
    pids = [world.payment(firm_id, 117_900) for _ in range(2)]
    with SessionLocal() as db:
        assert gst.invoice_waiting(db, at=MAY_2031, firm_id=firm_id)["invoiced"] == 2
        for pid in pids:
            db.get(Payment, pid).raw = {"amount_refunded": 20_000}
        db.commit()
        real = gst.create_credit_note
        bad = db.scalar(select(GstInvoice.id).where(GstInvoice.payment_id == pids[0]))

        def flaky(session, invoice_id, *args, **kw):
            if invoice_id == bad:
                raise IntegrityError("INSERT", {}, Exception("ck_gst_invoices_amounts"))
            return real(session, invoice_id, *args, **kw)

        monkeypatch.setattr(gst, "create_credit_note", flaky)
        assert gst.credit_refunds(db, at=MAY_2031, firm_id=firm_id) == 1  # the second payment is still credited
        assert db.scalar(select(func.count()).select_from(GstInvoice).where(
            GstInvoice.payment_id == pids[1], GstInvoice.kind == "credit_note")) == 1


def test_a_refund_webhook_is_credited_after_reconcile_overwrites_the_payment(world):
    import json

    firm_id = world.firm()
    pid = world.payment(firm_id, 117_900)
    with SessionLocal() as db:
        gst.invoice_waiting(db, at=MAY_2031, firm_id=firm_id)
        payment = db.get(Payment, pid)
        pay_id = payment.razorpay_payment_id
        # the refund webhook was stored, then reconcile wrote a made-up captured entity over the row
        payment.status, payment.raw = "captured", {"id": pay_id, "entity": "payment", "status": "captured", "amount": 117_900}
        event_id = f"evt_p33{secrets.token_hex(6)}"
        world.webhooks.append(event_id)
        body = {"event": "refund.processed", "payload": {
            "refund": {"entity": {"id": f"rfnd_{secrets.token_hex(5)}", "payment_id": pay_id, "amount": 117_900, "status": "processed"}},
            "payment": {"entity": {"id": pay_id, "status": "refunded", "amount": 117_900, "amount_refunded": 117_900}}}}
        db.add(WebhookEvent(provider="razorpay", event_id=event_id, event="refund.processed", firm_id=firm_id,
                            raw_body=json.dumps(body), status="applied"))
        db.commit()
        assert gst.webhook_refunds(db).get(pay_id) == 117_900
        assert gst.credit_refunds(db, at=MAY_2031, firm_id=firm_id) == 1
        assert gst.credit_refunds(db, at=MAY_2031, firm_id=firm_id) == 0
        inv = db.scalar(select(GstInvoice).where(GstInvoice.payment_id == pid, GstInvoice.kind == "invoice"))
        assert gst.credited_paise(db, inv.id) == inv.total_paise


def test_gstr1_csv_never_carries_a_formula(world):
    firm_id = world.firm(SUPPLIER_STATE, make_gstin(SUPPLIER_STATE))
    with SessionLocal() as db:
        db.get(FirmBillingProfile, firm_id).legal_name = '=HYPERLINK("http://example.test","x")'
        db.commit()
        inv = gst.create_invoice(db, world.payment(firm_id), at=MAY_2031, email=False)
        db.commit()
        rows = list(csv.DictReader(io.StringIO(gst.gstr1_csv(db, "2031-05"))))
    mine = next(r for r in rows if r["Number"] == inv.number)
    assert mine["Receiver name"].startswith("'=")
    assert gst.csv_cell("+cmd|x") == "'+cmd|x" and gst.csv_cell("@x") == "'@x" and gst.csv_cell("\tx") == "'\tx"
    assert gst.csv_cell(-12.5) == "-12.50" and gst.csv_cell(18) == 18 and gst.csv_cell("MO/26-27/000001") == "MO/26-27/000001"
