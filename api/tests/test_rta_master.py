"""Investor master and SIP register imports. Every test runs inside one database transaction that
is rolled back at the end, against a fresh firm made for the test, so nothing is ever committed."""

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app.db import engine
from app.model_parts.investor_master import FolioJointHolder, FolioNominee, SipEvent
from app.models import Arn, BankAccount, Client, Firm, Folio, Scheme, Sip, Transaction
from app.services.rta import investor_master, sip_register
from app.services.rta.detect import signature
from app.services.rta.feed_common import (
    Columns,
    ImportResult,
    Row,
    SchemeKey,
    alias_keys,
    layout_of,
    norm,
    parse_amount,
    parse_date,
    rows_of,
    run_rows,
)
from app.services.rta.investor_master import (
    import_master,
    kyc_status,
    lock_fields,
    record_office_edit,
    tax_status,
    unlock_fields,
)
from app.services.rta.readers import RawTable
from app.services.rta.sip_register import frequency, import_sips, sip_kind, sip_ref, sip_status


@dataclass
class Table:
    """The least a reader has to hand over: a header and rows."""

    header: list[str]
    rows: list[list]
    layout: str | None = None
    extra: dict = field(default_factory=dict)


@pytest.fixture
def db():
    connection = engine.connect()
    outer = connection.begin()
    session = Session(bind=connection, join_transaction_mode="create_savepoint", expire_on_commit=False)
    yield session
    session.close()
    outer.rollback()
    connection.close()


@pytest.fixture
def firm(db):
    f = Firm(name="Feed Test Office", slug=None)
    db.add(f)
    db.flush()
    db.add(Arn(firm_id=f.id, code="ARN-99001", holder_name="Feed Test", is_primary=True))
    db.flush()
    return f


@pytest.fixture
def schemes(db):
    two = list(db.scalars(select(Scheme).where(Scheme.isin.is_not(None)).order_by(Scheme.id).limit(2)))
    assert len(two) == 2, "needs the seeded scheme list"
    return {"P101": two[0], "P202": two[1]}


@pytest.fixture
def resolve(schemes):
    seen: list[SchemeKey] = []

    def resolver(key: SchemeKey):
        seen.append(key)
        scheme = schemes.get(key.product_code)
        return scheme.id if scheme else None

    resolver.seen = seen
    return resolver


WBR9_HEADER = ["FOLIOCHK", "INV_NAME", "PAN_NO", "PRODUCT", "ADDRESS1", "ADDRESS2", "CITY", "PINCODE", "STATE", "INV_DOB",
               "EMAIL", "MOBILE_NO", "TAX_STATUS", "OCCUPATION", "KYC_STATUS", "HOLDING_NA", "GUARD_NAME", "GUARD_PAN",
               "JNT_NAME1", "JOINT1_PAN", "BANK_NAME", "AC_NO", "AC_TYPE", "IFSC_CODE", "NOM_NAME", "RELATION",
               "NOM_PERCEN", "NOM2_NAME", "NOM2_RELAT", "NOM2_PERCE", "BROKCODE"]


def wbr9(**over) -> list:
    base = {"FOLIOCHK": "7781234/56", "INV_NAME": "MEERA KAPOOR", "PAN_NO": "AQZPK4821M", "PRODUCT": "P101",
            "ADDRESS1": "14 Lake View Road", "ADDRESS2": "Kalyani Nagar", "CITY": "Pune", "PINCODE": "411006",
            "STATE": "Maharashtra", "INV_DOB": "12-Mar-1981", "EMAIL": "Meera.K@example.test", "MOBILE_NO": "9822001122",
            "TAX_STATUS": "Individual", "OCCUPATION": "Service", "KYC_STATUS": "KYC Validated", "HOLDING_NA": "SI",
            "GUARD_NAME": "", "GUARD_PAN": "", "JNT_NAME1": "", "JOINT1_PAN": "", "BANK_NAME": "HDFC Bank",
            "AC_NO": "50100012345678", "AC_TYPE": "SB", "IFSC_CODE": "HDFC0001234", "NOM_NAME": "ARJUN KAPOOR",
            "RELATION": "Son", "NOM_PERCEN": "60", "NOM2_NAME": "RIYA KAPOOR", "NOM2_RELAT": "Daughter",
            "NOM2_PERCE": "40", "BROKCODE": "ARN-99001"}
    base.update(over)
    return [base[h] for h in WBR9_HEADER]


def one(db, firm, pan) -> Client:
    return db.scalar(select(Client).where(Client.firm_id == firm.id, Client.pan == pan))


# ---------------------------------------------------------------- small parsers

def test_codes_and_words():
    assert tax_status("On behalf of Minor") == "Minor" and tax_status("02") == "Minor" and tax_status("HUF") == "HUF"
    assert tax_status("Resident Individual") == "Individual" and tax_status("NRI - Repatriable") == "NRI"
    assert kyc_status("KYC Validated") == "verified" and kyc_status("KYC On Hold") == "on_hold"
    assert kyc_status("KYC not registered") == "pending" and kyc_status("Y") == "verified" and kyc_status("") is None
    assert sip_status("Active") == "active" and sip_status("Closed") == "ceased" and sip_status("Inactive") == "ceased"
    assert sip_status("Registration Rejected") == "rejected" and sip_status("Paused") == "paused"
    assert sip_status("Expired") == "expired" and sip_status("C") == "ceased"
    assert sip_kind("STP") == "STP" and sip_kind("Systematic Withdrawal Plan") == "SWP" and sip_kind("XSIP") == "SIP"
    assert frequency("M") == "Monthly" and frequency("Half Yearly") == "Half-yearly" and frequency("QUARTERLY") == "Quarterly"
    assert sip_ref("kfin", " 123 ") == "KFINTECH:123"
    assert parse_date(date(2026, 1, 5)) == date(2026, 1, 5) and parse_date("00/00/0000") is None
    # negative KYC words are never read as verified
    assert kyc_status("Unverified") == "pending" and kyc_status("Non Compliant") == "pending"
    assert kyc_status("non-compliant") == "pending" and kyc_status("KYC Revoked") == "rejected"
    assert kyc_status("Deactivated") == "rejected" and kyc_status("KYC Registered") == "verified"
    assert kyc_status("OK") == "verified" and kyc_status("Broken") is None
    # amounts beyond Numeric(18, 2) are not amounts
    assert parse_amount("99999999999999999999") is None and parse_amount(Decimal("1e20")) is None
    assert parse_amount("1,23,456.789") == Decimal("123456.79")


def test_layout_codes_from_reader_names():
    assert layout_of(RawTable("mailback.zip/MFSD244_1.dbf", [], [])) == "MFSD244"
    assert layout_of(RawTable("WBR9_2026.zip/MFSD229.dbf", [], [])) == "MFSD229"  # the file, not the archive
    assert layout_of(RawTable("x.xlsx", [], [], sheet="WBR49R")) == "WBR49R"
    assert layout_of(RawTable("WBR49Report.xls", [], [])) == "WBR49"
    assert layout_of(RawTable("MFSD2291.csv", [], [])) is None and layout_of(RawTable("WBR1234.csv", [], [])) is None
    assert layout_of(RawTable("upload.csv", [], []), "kfin_sip") == "KFIN_SIP"
    assert layout_of(RawTable("MFSD229.csv", [], []), "kfin_sip") == "MFSD229"  # the precise code wins


def test_rows_can_be_lists_dicts_or_dbf_values():
    t = Table(["Folio No", "AMOUNT"], [["1", Decimal("5.5")], ["", None]])
    rows = rows_of(t)
    assert len(rows) == 1 and rows[0].number == 1 and rows[0].cells == {"foliono": "1", "amount": Decimal("5.5")}
    d = Table([], [{"FOLIO_NO": "9"}])
    assert rows_of(d)[0].cells == {"foliono": "9"}


# ---------------------------------------------------------------- investor master

def test_wbr9_fills_the_profile_and_keeps_office_edits(db, firm, schemes, resolve):
    result = import_master(db, firm.id, "CAMS", Table(WBR9_HEADER, [wbr9()], layout="WBR9"), resolve_scheme=resolve)
    assert (result.created, result.updated, result.unchanged, result.errors) == (1, 0, 0, [])
    assert result.layout == "WBR9" and resolve.seen[0].product_code == "P101"

    c = one(db, firm, "AQZPK4821M")
    assert c.name == "MEERA KAPOOR" and c.address == "14 Lake View Road, Kalyani Nagar" and c.city == "Pune"
    assert (c.pincode, c.state, c.dob) == ("411006", "Maharashtra", date(1981, 3, 12))
    assert (c.email, c.mobile, c.tax_status, c.occupation, c.kyc_status) == (
        "meera.k@example.test", "9822001122", "Individual", "Service", "verified")
    folio = db.scalar(select(Folio).where(Folio.client_id == c.id))
    assert folio.folio_no == "7781234/56" and folio.amc_id == schemes["P101"].amc_id and folio.holding_mode == "Single"
    banks = list(db.scalars(select(BankAccount).where(BankAccount.client_id == c.id)))
    assert [(b.bank_name, b.account_no, b.ifsc, b.is_default) for b in banks] == [("HDFC Bank", "XXXX5678", "HDFC0001234", True)]
    noms = list(db.scalars(select(FolioNominee).where(FolioNominee.client_id == c.id).order_by(FolioNominee.position)))
    assert [(n.position, n.name, n.relation, n.share_pct, n.folio_id) for n in noms] == [
        (1, "ARJUN KAPOOR", "Son", Decimal("60.00"), folio.id), (2, "RIYA KAPOOR", "Daughter", Decimal("40.00"), folio.id)]

    # the same file again changes nothing
    again = import_master(db, firm.id, "CAMS", Table(WBR9_HEADER, [wbr9()]), resolve_scheme=resolve)
    assert (again.created, again.updated, again.unchanged) == (0, 0, 1)

    # the office corrects the email and mobile; a later feed with other values leaves them, but moves the city
    c.email, c.mobile = "meera@office.test", "9000000001"
    lock_fields(c, "email", "mobile", "not_a_field")
    assert c.locked_fields == ["email", "mobile"]
    later = wbr9(EMAIL="old@example.test", MOBILE_NO="9811111111", CITY="Mumbai", NOM2_NAME="", NOM2_RELAT="", NOM2_PERCE="")
    result = import_master(db, firm.id, "CAMS", Table(WBR9_HEADER, [later]), resolve_scheme=resolve)
    assert (result.created, result.updated, result.unchanged) == (0, 1, 0)
    db.refresh(c)
    assert (c.email, c.mobile, c.city) == ("meera@office.test", "9000000001", "Mumbai")
    # the registrar dropped the second nominee
    assert db.scalar(select(func.count()).select_from(FolioNominee).where(FolioNominee.client_id == c.id)) == 1

    # an empty cell never blanks a stored value
    blank = wbr9(ADDRESS1="", ADDRESS2="", CITY="Mumbai", NOM2_NAME="", NOM2_RELAT="", NOM2_PERCE="")
    result = import_master(db, firm.id, "CAMS", Table(WBR9_HEADER, [blank]), resolve_scheme=resolve)
    assert result.unchanged == 1 and c.address == "14 Lake View Road, Kalyani Nagar"


def test_locked_collections_are_left_alone(db, firm, resolve):
    import_master(db, firm.id, "CAMS", Table(WBR9_HEADER, [wbr9()]), resolve_scheme=resolve)
    c = one(db, firm, "AQZPK4821M")
    lock_fields(c, "bank_accounts", "nominees")
    result = import_master(db, firm.id, "CAMS", Table(WBR9_HEADER, [wbr9(AC_NO="00009999", NOM_NAME="SOMEONE ELSE")]),
                           resolve_scheme=resolve)
    assert result.unchanged == 1
    assert [b.account_no for b in db.scalars(select(BankAccount).where(BankAccount.client_id == c.id))] == ["XXXX5678"]
    assert "SOMEONE ELSE" not in {n.name for n in db.scalars(select(FolioNominee).where(FolioNominee.client_id == c.id))}


def test_minor_under_guardian_pan_is_a_separate_linked_client(db, firm, resolve):
    guardian_row = wbr9()
    minor_row = wbr9(FOLIOCHK="7781299", INV_NAME="KABIR KAPOOR", PAN_NO="AQZPK4821M", TAX_STATUS="On behalf of Minor",
                     INV_DOB="04/09/2016", GUARD_NAME="MEERA KAPOOR", GUARD_PAN="AQZPK4821M", EMAIL="", MOBILE_NO="",
                     OCCUPATION="Student", NOM_NAME="", NOM2_NAME="")
    sibling = wbr9(FOLIOCHK="7781300", INV_NAME="TARA KAPOOR", PAN_NO="", TAX_STATUS="02", INV_DOB="2019-01-20",
                   GUARD_NAME="MEERA KAPOOR", GUARD_PAN="AQZPK4821M", NOM_NAME="", NOM2_NAME="")
    result = import_master(db, firm.id, "CAMS", Table(WBR9_HEADER, [guardian_row, minor_row, sibling]),
                           resolve_scheme=resolve)
    assert result.errors == [] and result.created == 3 and result.counts["minors_created"] == 2

    guardian = one(db, firm, "AQZPK4821M")
    kids = list(db.scalars(select(Client).where(Client.guardian_client_id == guardian.id).order_by(Client.dob)))
    assert [(k.name, k.pan, k.dob, k.tax_status) for k in kids] == [
        ("KABIR KAPOOR", None, date(2016, 9, 4), "Minor"), ("TARA KAPOOR", None, date(2019, 1, 20), "Minor")]
    # the guardian's own profile is not overwritten by the minor's row
    assert guardian.occupation == "Service" and guardian.tax_status == "Individual"
    kabir_folio = db.scalar(select(Folio).where(Folio.client_id == kids[0].id))
    assert kabir_folio.folio_no == "7781299"

    # importing again finds the same minors by (guardian PAN, name, DOB)
    again = import_master(db, firm.id, "CAMS", Table(WBR9_HEADER, [minor_row, sibling]), resolve_scheme=resolve)
    assert (again.created, again.updated, again.unchanged) == (0, 0, 2)
    assert db.scalar(select(func.count()).select_from(Client).where(Client.firm_id == firm.id)) == 3


def test_minor_with_new_guardian_creates_both(db, firm, resolve):
    row = wbr9(FOLIOCHK="1001", INV_NAME="ISHAAN RAO", PAN_NO="", TAX_STATUS="Minor", INV_DOB="2018-06-01",
               GUARD_NAME="NIKHIL RAO", GUARD_PAN="BRVPR1234K", NOM_NAME="", NOM2_NAME="")
    result = import_master(db, firm.id, "CAMS", Table(WBR9_HEADER, [row]), resolve_scheme=resolve)
    assert result.created == 1 and result.counts["clients_created"] == 2
    guardian = one(db, firm, "BRVPR1234K")
    assert guardian.name == "NIKHIL RAO"
    minor = db.scalar(select(Client).where(Client.guardian_client_id == guardian.id))
    assert minor.name == "ISHAAN RAO" and minor.pan is None


def test_joint_holders_do_not_collapse(db, firm, resolve):
    first = wbr9()
    second_person = wbr9(FOLIOCHK="5550001", INV_NAME="VIKRAM KAPOOR", PAN_NO="AQZPK7777B", NOM_NAME="", NOM2_NAME="")
    joint = wbr9(FOLIOCHK="5550002", HOLDING_NA="JO", JNT_NAME1="VIKRAM KAPOOR", JOINT1_PAN="AQZPK7777B")
    result = import_master(db, firm.id, "CAMS", Table(WBR9_HEADER, [first, second_person, joint]), resolve_scheme=resolve)
    assert result.errors == [] and result.counts["clients_created"] == 2
    meera, vikram = one(db, firm, "AQZPK4821M"), one(db, firm, "AQZPK7777B")
    holders = list(db.scalars(select(FolioJointHolder).where(FolioJointHolder.firm_id == firm.id)))
    assert [(h.client_id, h.folio_no, h.position, h.name, h.pan, h.holder_client_id) for h in holders] == [
        (meera.id, "5550002", 2, "VIKRAM KAPOOR", "AQZPK7777B", vikram.id)]
    folio = db.scalar(select(Folio).where(Folio.folio_no == "5550002", Folio.client_id == meera.id))
    assert folio.holding_mode == "Joint"
    assert db.scalar(select(func.count()).select_from(Folio).where(Folio.client_id == vikram.id)) == 1


def test_master_row_errors_carry_row_numbers(db, firm, resolve):
    rows = [wbr9(PAN_NO="NOTAPAN"), wbr9(FOLIOCHK=""), wbr9(PAN_NO="", FOLIOCHK="404"), wbr9()]
    result = import_master(db, firm.id, "CAMS", Table(WBR9_HEADER, rows), resolve_scheme=resolve)
    assert [e["row"] for e in result.errors] == [1, 2, 3] and result.created == 1
    assert "not a valid PAN" in result.errors[0]["message"]
    missing = import_master(db, firm.id, "CAMS", Table(["Something"], [["x"]]), resolve_scheme=resolve)
    assert missing.errors[0]["row"] == 0 and "Missing column" in missing.errors[0]["message"]


def test_kfintech_master_with_dict_rows(db, firm, resolve):
    rows = [{"Folio Number": "998877", "Investor Name": "ANITA SHAH", "PAN Number": "CDEPS5566Q", "Product Code": "P202",
             "Address 1": "B-4 Shanti Kunj", "City": "Ahmedabad", "Date of Birth": date(1975, 2, 1),
             "Email ID": "anita@example.test", "Mobile Number": "+919898989898", "Tax Status": "Resident Individual",
             "KYC Status": "On hold", "Bank Name": "State Bank of India", "Bank Account Number": "000031234567",
             "Nominee 1 Name": "ROHAN SHAH", "Nominee 1 Relation": "Son", "Nominee 1 Percentage": "100"}]
    t = Table([], rows, layout="MFSD211 investor master")
    result = import_master(db, firm.id, "KFin", t, resolve_scheme=resolve)
    assert result.created == 1 and result.layout == "MFSD211" and result.errors == []
    c = one(db, firm, "CDEPS5566Q")
    assert (c.city, c.dob, c.mobile, c.kyc_status) == ("Ahmedabad", date(1975, 2, 1), "+919898989898", "on_hold")
    assert db.scalar(select(BankAccount.account_no).where(BankAccount.client_id == c.id)) == "XXXX4567"


# ---------------------------------------------------------------- SIP register

REG_HEADER = ["Product Code", "Folio Number", "Investor Name", "PAN Number", "SIP Reg No", "Transaction Type",
              "Registration Date", "Start Date", "End Date", "Frequency", "SIP Day", "Amount", "Status",
              "To Product Code", "Bank Account Number"]


def reg(**over) -> list:
    base = {"Product Code": "P101", "Folio Number": "7781234/56", "Investor Name": "MEERA KAPOOR",
            "PAN Number": "AQZPK4821M", "SIP Reg No": "40012345", "Transaction Type": "SIP",
            "Registration Date": "20-Dec-2023", "Start Date": "05-Jan-2024", "End Date": "05-Dec-2099",
            "Frequency": "Monthly", "SIP Day": "5", "Amount": "5,000.00", "Status": "Active", "To Product Code": "",
            "Bank Account Number": "50100012345678"}
    base.update(over)
    return [base[h] for h in REG_HEADER]


CLOSED_HEADER = ["Product Code", "Folio Number", "PAN Number", "SIP Reg No", "Terminate Date", "Termination Reason"]


def sips_of(db, firm):
    return list(db.scalars(select(Sip).where(Sip.firm_id == firm.id).order_by(Sip.id)))


def test_register_then_closed_feed_ceases_the_sip(db, firm, schemes, resolve):
    stp = reg(**{"SIP Reg No": "40012346", "Transaction Type": "STP", "To Product Code": "P202", "Amount": "2000",
                 "Frequency": "W", "SIP Day": ""})
    result = import_sips(db, firm.id, "KFINTECH", Table(REG_HEADER, [reg(), stp], layout="MFSD243"), resolve_scheme=resolve)
    assert (result.created, result.updated, result.unchanged, result.errors) == (2, 0, 0, [])
    sip, transfer = sips_of(db, firm)
    assert (sip.rta_ref, sip.kind, sip.status, sip.amount, sip.frequency, sip.day, sip.source) == (
        "KFINTECH:40012345", "SIP", "active", Decimal("5000.00"), "Monthly", 5, "rta")
    assert (sip.registered_on, sip.start_date, sip.end_date) == (date(2023, 12, 20), date(2024, 1, 5), date(2099, 12, 5))
    assert sip.scheme_id == schemes["P101"].id and sip.folio_id is not None
    assert (transfer.kind, transfer.target_scheme_id, transfer.frequency, transfer.day) == (
        "STP", schemes["P202"].id, "Weekly", 5)
    client = db.get(Client, sip.client_id)
    assert client.pan == "AQZPK4821M" and client.firm_id == firm.id
    if hasattr(Sip, "bank_last4"):
        assert sip.bank_last4 == "5678"

    again = import_sips(db, firm.id, "KFINTECH", Table(REG_HEADER, [reg(), stp], layout="MFSD243"), resolve_scheme=resolve)
    assert (again.created, again.updated, again.unchanged) == (0, 0, 2)

    closed = Table(CLOSED_HEADER, [["P101", "7781234/56", "AQZPK4821M", "40012345", "15-Oct-2026", "Investor request"]],
                   layout="MFSD229")
    result = import_sips(db, firm.id, "KFINTECH", closed, resolve_scheme=resolve)
    assert (result.created, result.updated, result.unchanged, result.errors) == (0, 1, 0, [])
    db.refresh(sip)
    assert (sip.status, sip.ceased_on, sip.ceased_reason) == ("ceased", date(2026, 10, 15), "Investor request")
    assert sip.amount == Decimal("5000.00")  # the closed feed has no amount; the stored one stays

    second = import_sips(db, firm.id, "KFINTECH", closed, resolve_scheme=resolve)
    assert (second.created, second.updated, second.unchanged, second.errors) == (0, 0, 1, [])
    assert len(sips_of(db, firm)) == 2


def test_closed_feed_for_an_unknown_registration_needs_the_details(db, firm, resolve):
    closed = Table(CLOSED_HEADER, [["P101", "7781234/56", "AQZPK4821M", "777", "15-Oct-2026", "Investor request"]],
                   layout="MFSD229")
    result = import_sips(db, firm.id, "KFINTECH", closed, resolve_scheme=resolve)
    assert result.errors and result.errors[0]["row"] == 1 and "not in the SIP book" in result.errors[0]["message"]


def test_cams_wbr49_status_words_and_dates(db, firm, resolve):
    header = ["PRODCODE", "FOLIO_NO", "INV_NAME", "PAN", "AUTO_TRXN_NO", "AUTO_TRXN_TYPE", "REG_DATE", "FROM_DATE",
              "TO_DATE", "PERIODICITY", "PERIOD_DAY", "AUTO_AMOUNT", "SIP_STATUS", "CEASE_DATE", "REMARKS"]
    rows = [["P101", "11/22", "MEERA KAPOOR", "AQZPK4821M", "C900", "SIP", date(2022, 1, 2), date(2022, 2, 10),
             date(2025, 1, 10), "OM", 10, Decimal(1500), "Expired", None, ""],
            ["P101", "11/22", "MEERA KAPOOR", "AQZPK4821M", "C901", "SWP", "2024-01-02", "2024-02-01", "", "M", "1",
             "10000", "Registration Rejected", "", "Signature mismatch"],
            ["P999", "11/22", "MEERA KAPOOR", "AQZPK4821M", "C902", "SIP", "2024-01-02", "2024-02-01", "", "M", "1",
             "1000", "Active", "", ""]]
    result = import_sips(db, firm.id, "CAMS", Table(header, rows, layout="WBR49"), resolve_scheme=resolve)
    assert result.created == 2 and [e["row"] for e in result.errors] == [3]
    assert "scheme not found (product code P999)" in result.errors[0]["message"]
    expired, rejected = sips_of(db, firm)
    assert (expired.status, expired.frequency, expired.day, expired.rta_ref) == ("expired", "Monthly", 10, "CAMS:C900")
    assert (rejected.kind, rejected.status, rejected.ceased_reason) == ("SWP", "rejected", "Signature mismatch")


def test_hand_keyed_sip_is_adopted_not_duplicated(db, firm, schemes, resolve):
    client = Client(firm_id=firm.id, name="MEERA KAPOOR", pan="AQZPK4821M")
    db.add(client)
    db.flush()
    folio = Folio(client_id=client.id, amc_id=schemes["P101"].amc_id, folio_no="7781234/56")
    db.add(folio)
    db.flush()
    manual = Sip(firm_id=firm.id, client_id=client.id, folio_id=folio.id, scheme_id=schemes["P101"].id, kind="SIP",
                 amount=Decimal(5000), frequency="Monthly", day=7, start_date=date(2024, 1, 7))
    db.add(manual)
    db.flush()
    result = import_sips(db, firm.id, "KFINTECH", Table(REG_HEADER, [reg()]), resolve_scheme=resolve)
    assert (result.created, result.updated) == (0, 1) and result.counts["manual_sips_matched"] == 1
    assert [s.id for s in sips_of(db, firm)] == [manual.id]
    assert (manual.rta_ref, manual.source, manual.day) == ("KFINTECH:40012345", "rta", 5)


def test_bounce_row_becomes_an_event_linked_to_the_sip(db, firm, resolve):
    import_sips(db, firm.id, "KFINTECH", Table(REG_HEADER, [reg()]), resolve_scheme=resolve)
    sip = sips_of(db, firm)[0]
    header = ["SIP Reg No", "Folio Number", "PAN Number", "Instalment Date", "Amount", "Bounce Reason"]
    bounces = Table(header, [["40012345", "7781234/56", "AQZPK4821M", "05-Nov-2026", "5000", "Insufficient funds"],
                             ["40099999", "7781234/56", "AQZPK4821M", "05-Nov-2026", "800", "Account closed"]],
                    layout="MFSD244")
    result = import_sips(db, firm.id, "KFINTECH", bounces, resolve_scheme=resolve)
    assert (result.created, result.errors) == (2, []) and result.counts["events_created"] == 2
    assert result.warnings[0]["row"] == 2  # the unknown registration is kept without a link
    linked, loose = list(db.scalars(select(SipEvent).where(SipEvent.firm_id == firm.id).order_by(SipEvent.id)))
    assert (linked.sip_id, linked.client_id, linked.kind, linked.event_date, linked.amount, linked.reason) == (
        sip.id, sip.client_id, "bounce", date(2026, 11, 5), Decimal("5000.00"), "Insufficient funds")
    assert (loose.sip_id, loose.client_id, loose.kind) == (None, sip.client_id, "bounce")
    assert db.get(Sip, sip.id).status == "active"  # a bounce is an alert, not a status change

    again = import_sips(db, firm.id, "KFINTECH", bounces, resolve_scheme=resolve)
    assert (again.created, again.updated, again.unchanged) == (0, 0, 2)


def test_rejection_and_pause_rows_by_their_own_words(db, firm, resolve):
    import_sips(db, firm.id, "CAMS", Table(REG_HEADER, [reg(**{"SIP Reg No": "R1"})]), resolve_scheme=resolve)
    header = ["AUTO_TRXN_NO", "FOLIO_NO", "REJ_DATE", "EVENT_TYPE", "REJ_REASON"]
    t = Table(header, [["R1", "7781234/56", "01-Nov-2026", "Rejection", "Mandate not registered"],
                       ["R1", "7781234/56", "02-Nov-2026", "Pause", "Investor asked to pause for 3 months"],
                       ["R1", "7781234/56", "03-Nov-2026", "", ""]])
    result = import_sips(db, firm.id, "CAMS", t, resolve_scheme=resolve)
    assert result.created == 2 and [e["row"] for e in result.errors] == [3]
    kinds = [e.kind for e in db.scalars(select(SipEvent).where(SipEvent.firm_id == firm.id).order_by(SipEvent.id))]
    assert kinds == ["rejected", "paused"]


def test_other_firms_are_never_touched(db, firm, resolve):
    """A SIP registration number another firm already holds is that firm's; this firm gets its own row."""
    other = Firm(name="Other Office")
    db.add(other)
    db.flush()
    import_sips(db, other.id, "KFINTECH", Table(REG_HEADER, [reg()]), resolve_scheme=resolve)
    result = import_sips(db, firm.id, "KFINTECH", Table(REG_HEADER, [reg()]), resolve_scheme=resolve)
    assert result.created == 1
    mine, theirs = sips_of(db, firm), sips_of(db, other)
    assert len(mine) == len(theirs) == 1 and mine[0].client_id != theirs[0].client_id
    assert db.get(Client, mine[0].client_id).firm_id == firm.id


# ---------------------------------------------------------------- review fixes

def test_office_edit_locks_only_what_changed():
    c = Client(name="MEERA KAPOOR", email="meera@example.test", mobile="9822001122", city="Pune", dob=date(1981, 3, 12),
               kyc_status="verified", tax_status="Individual", address=None)
    form = {"name": "MEERA K", "email": "meera@example.test", "mobile": "9822001122", "city": "Pune ",
            "dob": date(1981, 3, 12), "address": "", "kyc_status": None, "tax_status": None, "notes": "x"}
    assert record_office_edit(c, form) == [] and not c.locked_fields  # the whole form, nothing changed
    assert record_office_edit(c, {**form, "email": "new@example.test", "guardian": 5}) == ["email", "guardian_client_id"]
    assert c.locked_fields == ["email", "guardian_client_id"]
    unlock_fields(c, "guardian")
    assert c.locked_fields == ["email"]
    unlock_fields(c)
    assert c.locked_fields == []


def test_minor_with_own_pan_and_no_guardian_pan(db, firm, resolve):
    """GUARD_PAN blank, the row's PAN is the minor's own: it never becomes the guardian's PAN."""
    nikhil = Client(firm_id=firm.id, name="Nikhil  Rao", pan="BRVPR1234K")
    db.add(nikhil)
    db.flush()
    row = wbr9(FOLIOCHK="2001", INV_NAME="KABIR RAO", PAN_NO="ABCPR1234K", TAX_STATUS="Minor", INV_DOB="2012-05-05",
               GUARD_NAME="NIKHIL RAO", GUARD_PAN="", NOM_NAME="", NOM2_NAME="")
    result = import_master(db, firm.id, "CAMS", Table(WBR9_HEADER, [row]), resolve_scheme=resolve)
    assert result.errors == [] and result.counts["clients_created"] == 1
    kabir = one(db, firm, "ABCPR1234K")
    assert (kabir.name, kabir.guardian_client_id, kabir.tax_status) == ("KABIR RAO", nikhil.id, "Minor")
    assert nikhil.pan == "BRVPR1234K"
    again = import_master(db, firm.id, "CAMS", Table(WBR9_HEADER, [row]), resolve_scheme=resolve)
    assert (again.created, again.errors) == (0, [])
    assert db.scalar(select(func.count()).select_from(Client).where(Client.firm_id == firm.id)) == 2

    # guardian not a client and named without a PAN: the minor is kept, unlinked, with a warning
    lone = wbr9(FOLIOCHK="2002", INV_NAME="ANYA SEN", PAN_NO="ABCPS9876L", TAX_STATUS="Minor", INV_DOB="2013-01-01",
                GUARD_NAME="ROHIT SEN", GUARD_PAN="", NOM_NAME="", NOM2_NAME="")
    result = import_master(db, firm.id, "CAMS", Table(WBR9_HEADER, [lone]), resolve_scheme=resolve)
    anya = one(db, firm, "ABCPS9876L")
    assert result.errors == [] and (anya.name, anya.guardian_client_id) == ("ANYA SEN", None)
    assert any("not linked to a guardian" in w["message"] for w in result.warnings)
    assert db.scalar(select(func.count()).select_from(Client).where(Client.firm_id == firm.id, Client.name == "ROHIT SEN")) == 0


def test_minor_folio_held_by_the_guardian_moves_to_the_minor(db, firm, schemes, resolve):
    meera = Client(firm_id=firm.id, name="MEERA KAPOOR", pan="AQZPK4821M")
    db.add(meera)
    db.flush()
    scheme = schemes["P101"]
    folio = Folio(client_id=meera.id, amc_id=scheme.amc_id, folio_no="7781299")
    db.add(folio)
    db.flush()
    db.add(Transaction(firm_id=firm.id, client_id=meera.id, folio_id=folio.id, scheme_id=scheme.id, date=date(2024, 1, 5),
                       type="sip", amount=Decimal(1000), units=Decimal(10), nav=Decimal(100)))
    sip = Sip(firm_id=firm.id, client_id=meera.id, folio_id=folio.id, scheme_id=scheme.id, amount=Decimal(1000),
              start_date=date(2024, 1, 5))
    db.add(sip)
    db.flush()
    row = wbr9(FOLIOCHK="7781299", INV_NAME="KABIR KAPOOR", PAN_NO="AQZPK4821M", TAX_STATUS="Minor", INV_DOB="2016-09-04",
               GUARD_NAME="MEERA KAPOOR", GUARD_PAN="AQZPK4821M", NOM_NAME="", NOM2_NAME="")
    result = import_master(db, firm.id, "CAMS", Table(WBR9_HEADER, [row]), resolve_scheme=resolve)
    assert result.errors == [] and result.counts["folios_moved_to_minor"] == 1
    kabir = db.scalar(select(Client).where(Client.guardian_client_id == meera.id))
    db.expire_all()
    assert db.get(Folio, folio.id).client_id == kabir.id
    assert db.scalar(select(Transaction.client_id).where(Transaction.folio_id == folio.id)) == kabir.id
    assert db.get(Sip, sip.id).client_id == kabir.id
    assert db.scalar(select(func.count()).select_from(Folio).where(Folio.client_id == meera.id)) == 0


def test_minor_turning_adult_and_dob_arriving_later_keep_one_client(db, firm, resolve):
    guardian = wbr9(NOM_NAME="", NOM2_NAME="")
    no_dob = wbr9(FOLIOCHK="3001", INV_NAME="KABIR  KAPOOR", PAN_NO="", TAX_STATUS="Minor", INV_DOB="",
                  GUARD_NAME="MEERA KAPOOR", GUARD_PAN="AQZPK4821M", NOM_NAME="", NOM2_NAME="")
    with_dob = wbr9(FOLIOCHK="3001", INV_NAME="Kabir Kapoor", PAN_NO="", TAX_STATUS="Minor", INV_DOB="2008-01-02",
                    GUARD_NAME="MEERA KAPOOR", GUARD_PAN="AQZPK4821M", NOM_NAME="", NOM2_NAME="")
    import_master(db, firm.id, "CAMS", Table(WBR9_HEADER, [guardian, no_dob, with_dob]), resolve_scheme=resolve)
    kabirs = list(db.scalars(select(Client).where(Client.firm_id == firm.id, Client.guardian_client_id.is_not(None))))
    assert len(kabirs) == 1 and kabirs[0].dob == date(2008, 1, 2)
    kabir = kabirs[0]

    adult = wbr9(FOLIOCHK="3001", INV_NAME="KABIR KAPOOR", PAN_NO="BBBPK1111K", TAX_STATUS="Individual",
                 INV_DOB="2008-01-02", GUARD_NAME="", GUARD_PAN="", NOM_NAME="", NOM2_NAME="")
    result = import_master(db, firm.id, "CAMS", Table(WBR9_HEADER, [adult]), resolve_scheme=resolve)
    assert result.errors == [] and result.counts["minors_now_adults"] == 1 and "clients_created" not in result.counts
    assert (kabir.pan, kabir.guardian_client_id, kabir.tax_status) == ("BBBPK1111K", None, "Individual")
    assert db.scalar(select(func.count()).select_from(Folio).where(Folio.client_id == kabir.id)) == 1
    assert db.scalar(select(func.count()).select_from(Client).where(Client.firm_id == firm.id)) == 2


def test_folio_column_is_never_also_the_bank_account(db, firm, resolve):
    header = ["ACNO", "INV_NAME", "PAN_NO", "PRODUCT", "BANK_NAME"]
    result = import_master(db, firm.id, "KFINTECH", Table(header, [["12345678", "ASHA DEV", "CDEPD1234Q", "P101", "HDFC Bank"]]),
                           resolve_scheme=resolve)
    c = one(db, firm, "CDEPD1234Q")
    assert result.created == 1 and db.scalar(select(Folio.folio_no).where(Folio.client_id == c.id)) == "12345678"
    assert db.scalar(select(func.count()).select_from(BankAccount).where(BankAccount.client_id == c.id)) == 0
    cols = Columns(sip_register.ALIASES, {norm("ACNO"), norm("Bank Name")})
    assert cols.map["folio"] == "acno" and "bank_acno" not in cols


# Our field for each column group of P03's signatures (None: a column we do not read).
SIGNATURE_FIELDS = {
    "cams_wbr9": (investor_master.ALIASES, {"required": ["folio", "name", "address1", "pincode", "pan"],
                                           "any_of": ["jh2_name", "bank_name", "account_no", "broker", "holding_mode",
                                                      "tax_status", "email", "mobile", "dob"]}),
    "kfin_master": (investor_master.ALIASES, {"required": ["folio", "name", "address1", "pincode", "pan"],
                                             "any_of": ["jh2_name", "bank_name", "account_no", "nom1_name", "dob", "mobile",
                                                        "email", "tax_status", "broker"]}),
    "cams_wbr49": (sip_register.ALIASES, {"required": ["folio", "product_code", "kind", "reg_no", "amount", "start", "end"]}),
    "kfin_sip": (sip_register.ALIASES, {"required": ["folio", "product_code", "start", "end", "amount", "frequency"],
                                        "any_of": ["registered", "kind", None, "status", "ceased_on"]}),
}
SCHEME_NAME_COLUMNS = {"Scheme", "SCHEME"}  # a scheme column P03 accepts that holds the name, read as the name
NOT_A_SCHEME = {"Fund Code"}  # KFintech's fund code is the AMC, not the scheme


def test_every_column_name_p03_detects_is_read_here():
    for kind, (aliases, groups) in SIGNATURE_FIELDS.items():
        sig = signature(kind)
        for part, fields in groups.items():
            for group, field_name in zip(getattr(sig, part), fields, strict=True):
                for column in group:
                    if field_name is None or column in NOT_A_SCHEME:
                        continue
                    # a real file always has its folio column too
                    folio = set() if field_name == "folio" else set(alias_keys(sig.required[0][0]))
                    cols = Columns(aliases, set(alias_keys(column)) | folio)
                    want = "scheme_name" if column in SCHEME_NAME_COLUMNS and field_name == "product_code" else field_name
                    assert cols.map.get(want) in alias_keys(column), f"{kind}: {column} is not read as {want}"
    assert Columns(sip_register.ALIASES, {norm("TARGET_SCH")}).map == {"target_code": "targetsch"}


def test_cams_wbr49_with_p03_headers(db, firm, schemes, resolve):
    header = ["FOLIO_NO", "PRODUCT", "AUT_TRNTYP", "AUTO_TRNO", "AUTO_AMOUNT", "FROM_DATE", "TO_DATE", "REG_DATE",
              "TARGET_SCH", "INV_NAME", "PAN"]
    t = RawTable("mailback.zip/WBR49.dbf", header, [dict(zip(header, ["11/22", "P101", "STP", "C77", "2500", "2024-02-01",
                                                                       "2030-02-01", "2024-01-10", "P202", "MEERA KAPOOR",
                                                                       "AQZPK4821M"], strict=True))])
    result = import_sips(db, firm.id, "CAMS", t, resolve_scheme=resolve)
    assert (result.layout, result.created, result.errors) == ("WBR49", 1, [])
    sip = sips_of(db, firm)[0]
    assert (sip.rta_ref, sip.kind, sip.amount, sip.target_scheme_id) == ("CAMS:C77", "STP", Decimal("2500.00"),
                                                                         schemes["P202"].id)


def test_ceased_sip_stays_ceased_when_an_older_register_file_comes_again(db, firm, resolve):
    header = [h for h in REG_HEADER if h != "Status"]
    register = Table(header, [[v for h, v in zip(REG_HEADER, reg(), strict=True) if h != "Status"]], layout="MFSD243")
    import_sips(db, firm.id, "KFINTECH", register, resolve_scheme=resolve)
    closed = Table(CLOSED_HEADER, [["P101", "7781234/56", "AQZPK4821M", "40012345", "15-Oct-2026", "Investor request"]],
                   layout="MFSD229")
    import_sips(db, firm.id, "KFINTECH", closed, resolve_scheme=resolve)
    again = import_sips(db, firm.id, "KFINTECH", register, resolve_scheme=resolve)
    assert (again.updated, again.unchanged, again.errors) == (0, 1, [])
    sip = sips_of(db, firm)[0]
    assert (sip.status, sip.ceased_on, sip.ceased_reason) == ("ceased", date(2026, 10, 15), "Investor request")

    # an old file whose status cell says Active does not bring it back either; it is reported
    stale = import_sips(db, firm.id, "KFINTECH", Table(REG_HEADER, [reg()], layout="MFSD243"), resolve_scheme=resolve)
    assert stale.unchanged == 1 and "kept that way" in stale.warnings[0]["message"]
    assert (sip.status, sip.ceased_on) == ("ceased", date(2026, 10, 15))
    # a registration dated after the stop, saying Active, does
    revived = import_sips(db, firm.id, "KFINTECH", Table(REG_HEADER, [reg(**{"Registration Date": "01-Nov-2026"})],
                                                         layout="MFSD243"), resolve_scheme=resolve)
    assert revived.updated == 1 and (sip.status, sip.ceased_on, sip.ceased_reason) == ("active", None, None)


def test_bounce_file_from_a_reader_is_an_event_not_a_register(db, firm, resolve):
    import_sips(db, firm.id, "KFINTECH", Table(REG_HEADER, [reg()], layout="MFSD243"), resolve_scheme=resolve)
    import_sips(db, firm.id, "KFINTECH", Table(CLOSED_HEADER, [["P101", "7781234/56", "AQZPK4821M", "40012345",
                                                               "15-Oct-2026", "Investor request"]], layout="MFSD229"),
                resolve_scheme=resolve)
    header = ["SIP Reg No", "Folio Number", "Instalment Date", "Amount", "Reason"]
    bounce = RawTable("mailback.zip/MFSD244_1.dbf", header,
                      [dict(zip(header, ["40012345", "7781234/56", "05-Oct-2026", "4999", "Insufficient funds"], strict=True))])
    result = import_sips(db, firm.id, "KFINTECH", bounce, resolve_scheme=resolve)
    assert (result.layout, result.created, result.errors) == ("MFSD244", 1, [])
    sip = sips_of(db, firm)[0]
    event = db.scalar(select(SipEvent).where(SipEvent.firm_id == firm.id))
    assert (event.sip_id, event.kind, event.amount, event.layout) == (sip.id, "bounce", Decimal("4999.00"), "MFSD244")
    assert (sip.amount, sip.status, sip.ceased_on) == (Decimal("5000.00"), "ceased", date(2026, 10, 15))

    # with no report code anywhere and no status or registration columns, nothing is guessed
    unknown = RawTable("upload.csv", header, bounce.rows)
    refused = import_sips(db, firm.id, "KFINTECH", unknown, resolve_scheme=resolve)
    assert refused.errors[0]["row"] == 0 and "Cannot tell" in refused.errors[0]["message"] and refused.total == 0


def test_a_database_refusal_fails_its_row_only(db, firm):
    seen = []

    def handle(row: Row) -> str:
        seen.append(row.number)
        if row.number == 1:
            db.execute(text("SELECT 'not a number'::int"))
        if row.number == 2:
            for _ in range(2):
                db.add(Client(firm_id=firm.id, name="TWICE", pan="ZZZPZ9999Z"))
                db.flush()
        return "created"

    result = ImportResult()
    run_rows(db, [Row(1, {}), Row(2, {}), Row(3, {})], handle, result)
    assert seen == [1, 2, 3] and result.created == 1 and [e["row"] for e in result.errors] == [1, 2]
    assert "does not fit" in result.errors[0]["message"] and "clashes" in result.errors[1]["message"]
    assert db.scalar(select(func.count()).select_from(Client).where(Client.pan == "ZZZPZ9999Z")) == 0


# ---------------------------------------------------------------- folio details for compliance

def test_master_rows_record_folio_details_for_compliance(db, firm, resolve):
    from app.model_parts.compliance import FolioDetail
    from app.services.rta.investor_master import nomination

    header = [*WBR9_HEADER, "NOM_OPTOUT"]
    adult = wbr9() + [""]
    opted = wbr9(FOLIOCHK="7781301", NOM_NAME="", NOM2_NAME="") + ["Y"]
    minor_row = wbr9(FOLIOCHK="7781299", INV_NAME="KABIR KAPOOR", PAN_NO="AQZPK4821M", TAX_STATUS="On behalf of Minor",
                     INV_DOB="04/09/2016", GUARD_NAME="MEERA KAPOOR", GUARD_PAN="AQZPK4821M", EMAIL="", MOBILE_NO="",
                     NOM_NAME="", NOM2_NAME="") + [""]
    result = import_master(db, firm.id, "CAMS", Table(header, [adult, opted, minor_row]), resolve_scheme=resolve,
                           as_on=date(2026, 11, 28))
    assert result.errors == [], result.errors
    rows = {d.folio_no: d for d in db.scalars(select(FolioDetail).where(FolioDetail.firm_id == firm.id))}
    meera = one(db, firm, "AQZPK4821M")
    a = rows["7781234/56"]
    assert (a.client_id, a.pan, a.guardian_pan, a.email, a.mobile, a.nomination, a.as_on, a.source) == (
        meera.id, "AQZPK4821M", None, "meera.k@example.test", "9822001122", "registered", date(2026, 11, 28), "rta")
    assert a.folio_id == db.scalar(select(Folio.id).where(Folio.client_id == meera.id, Folio.folio_no == "7781234/56"))
    assert rows["7781301"].nomination == "opted_out"
    kid = rows["7781299"]
    assert kid.client_id != meera.id and (kid.pan, kid.guardian_pan, kid.nomination) == (None, "AQZPK4821M", None)

    # the flag columns: a bare N says nothing; opt-out words and Y on an opt-out column do
    assert nomination(False, "", "N") is None and nomination(False, "", "Opted Out") == "opted_out"
    assert nomination(False, "N", "") is None and nomination(True, "Y", "") == "registered"
    assert nomination(False, "", "Y") == "registered"


def test_erased_investor_rows_record_no_folio_details(db, firm, resolve):
    from app.model_parts.compliance import FolioDetail
    from app.services import data_erasure

    import_master(db, firm.id, "CAMS", Table(WBR9_HEADER, [wbr9()]), resolve_scheme=resolve)
    meera = one(db, firm, "AQZPK4821M")
    data_erasure.erase_client(db, meera, hold=True)
    db.execute(text("DELETE FROM folio_details WHERE firm_id = :f"), {"f": firm.id})
    result = import_master(db, firm.id, "CAMS", Table(WBR9_HEADER, [wbr9()]), resolve_scheme=resolve)
    assert result.errors == [], result.errors
    assert db.scalar(select(func.count()).select_from(FolioDetail).where(FolioDetail.firm_id == firm.id)) == 0
