"""Client management (P36): what investors may read, who manages an investor's login, input rules,
bank accounts, nominees, families, bulk import, tags and segments.

Every test builds its own firms inside one transaction that is rolled back at the end (the API is
pointed at the same session), so nothing here is kept.
"""

from __future__ import annotations

import csv
import io
import secrets
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from openpyxl import Workbook
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.crypto import lookup_hash
from app.db import engine, get_db
from app.main import app
from app.model_parts.auth_tokens import EmailToken
from app.model_parts.client_tags import ClientSegment, ClientTag
from app.model_parts.data_requests import ErasedSubject
from app.model_parts.investor_master import FolioJointHolder, FolioNominee
from app.model_parts.mail import MailOutbox
from app.models import Amc, Arn, BankAccount, Client, Family, Firm, Folio, Scheme, Sip, Transaction, User
from app.security import hash_password
from app.services import segments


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


def sign_in(email: str, password: str) -> TestClient:
    c = TestClient(app)
    r = c.post("/api/auth/login", json={"email": email, "password": password})
    assert r.status_code == 200, r.text
    return c


def pan() -> str:
    return "".join(secrets.choice("ABCDEFGHJK") for _ in range(5)) + f"{secrets.randbelow(10000):04d}" + "Z"


class World:
    """A firm with a partner, a staff member, a family (head with a login, and a spouse) and an
    unrelated client; and a second firm with its own partner and client."""

    def __init__(self, db: Session):
        tag = secrets.token_hex(4)
        self.tag = tag
        self.password = secrets.token_urlsafe(12)
        pw = hash_password(self.password)
        self.firm = Firm(name=f"Clients Test {tag}", contact_email=f"office-{tag}@clients.test")
        self.other_firm = Firm(name=f"Clients Other {tag}")
        db.add_all([self.firm, self.other_firm])
        db.flush()
        f = self.firm.id
        self.arn = Arn(firm_id=f, code=f"ARN-{secrets.randbelow(10**6)}", holder_name="Pat Partner", is_primary=True)
        self.partner = User(firm_id=f, email=f"partner-{tag}@clients.test", name="Pat Partner", role="partner", password_hash=pw)
        self.staff = User(firm_id=f, email=f"staff-{tag}@clients.test", name="Sam Staff", role="staff", password_hash=pw)
        self.family = Family(firm_id=f, name="Mehta family")
        self.other_partner = User(firm_id=self.other_firm.id, email=f"other-{tag}@clients.test", name="Olu Other",
                                  role="partner", password_hash=pw)
        db.add_all([self.arn, self.partner, self.staff, self.family, self.other_partner])
        db.flush()
        self.head = Client(firm_id=f, family_id=self.family.id, name="Asha Mehta", pan=pan(), email=f"asha-{tag}@clients.test",
                           mobile="9800000001", is_family_head=True, city="Surat", dob=date(1970, 5, 1),
                           notes="Prefers calls after 6 pm; brother-in-law is difficult", arn_id=self.arn.id)
        self.spouse = Client(firm_id=f, family_id=self.family.id, name="Ravi Mehta", pan=pan(), city="Surat", dob=date(1999, 1, 1))
        self.stranger = Client(firm_id=f, name="Kiran Rao", pan=pan(), email=f"kiran-{tag}@clients.test", city="Pune")
        self.foreign = Client(firm_id=self.other_firm.id, name="Other Firm Client", pan=pan())
        db.add_all([self.head, self.spouse, self.stranger, self.foreign])
        db.flush()
        self.investor = User(firm_id=f, email=f"login-{tag}@clients.test", name="Asha Mehta", role="client",
                             client_id=self.head.id, password_hash=pw, last_login=datetime.now(UTC))
        db.add(self.investor)
        db.flush()
        self.db = db

    def office(self) -> TestClient:
        return sign_in(self.partner.email, self.password)

    def staffer(self) -> TestClient:
        return sign_in(self.staff.email, self.password)

    def me(self) -> TestClient:
        return sign_in(self.investor.email, self.password)

    def other_office(self) -> TestClient:
        return sign_in(self.other_partner.email, self.password)

    def holding(self, client: Client, units: str = "1000", category: str = "Equity") -> Scheme:
        """Give `client` units of a fund of their own, valued at a NAV of 100 today."""
        amc = Amc(name=f"Test AMC {secrets.token_hex(4)}")
        self.db.add(amc)
        self.db.flush()
        scheme = Scheme(amfi_code=900000 + secrets.randbelow(99999), amc_id=amc.id, name=f"Test {category} Fund {secrets.token_hex(3)}",
                        category=category, sub_category=f"{category} Test Cap", nav=Decimal(100), nav_date=date.today())
        self.db.add(scheme)
        self.db.flush()
        folio = Folio(client_id=client.id, amc_id=amc.id, folio_no=f"F{secrets.randbelow(10**8)}", arn_id=self.arn.id)
        self.db.add(folio)
        self.db.flush()
        self.db.add(Transaction(firm_id=client.firm_id, client_id=client.id, folio_id=folio.id, scheme_id=scheme.id,
                                date=date.today() - timedelta(days=400), type="purchase", amount=Decimal(units) * 50,
                                units=Decimal(units), nav=Decimal(50), source="manual"))
        self.db.flush()
        return scheme


@pytest.fixture
def world(sandbox) -> World:
    return World(sandbox)


def outbox(db: Session, address: str) -> list[MailOutbox]:
    return list(db.scalars(select(MailOutbox).where(func.lower(MailOutbox.to_address) == address.lower()).order_by(MailOutbox.id)))


def open_tokens(db: Session, user_id: int) -> list[EmailToken]:
    return list(db.scalars(select(EmailToken).where(EmailToken.user_id == user_id, EmailToken.used_at.is_(None),
                                                    EmailToken.revoked_at.is_(None))))


def count_clients(db: Session, firm_id: int) -> int:
    return db.scalar(select(func.count()).select_from(Client).where(Client.firm_id == firm_id))


# ---------------------------------------------------------------- acceptance: investors never read notes


def test_investor_reading_own_profile_gets_no_notes_or_tags(world):
    office = world.office()
    assert office.put(f"/api/clients/{world.head.id}/tags", json={"tags": ["Difficult", "HNI"]}).status_code == 200
    mine = world.me().get(f"/api/clients/{world.head.id}")
    assert mine.status_code == 200
    body = mine.json()
    assert "notes" not in body and "tags" not in body and "can_manage_login" not in body
    assert "brother-in-law" not in mine.text and "Difficult" not in mine.text
    assert body["name"] == "Asha Mehta"
    # the head still sees the family's members; the office still has its notes
    assert world.me().get(f"/api/clients/{world.spouse.id}").json().get("notes", "absent") == "absent"
    seen = office.get(f"/api/clients/{world.head.id}").json()
    assert seen["notes"].startswith("Prefers calls") and seen["tags"] == ["Difficult", "HNI"]


def test_no_exchange_or_mandate_fields_anywhere(world):
    office = world.office()
    row = office.get("/api/clients").json()[0]
    detail = office.get(f"/api/clients/{world.head.id}").json()
    picks = office.get("/api/clients/lookup").json()
    for item in (row, detail, picks[0], world.me().get(f"/api/clients/{world.head.id}").json()):
        assert not [k for k in item if k.startswith(("bse_", "nse_")) or k == "mandates"], item.keys()


# ---------------------------------------------------------------- acceptance: portal logins are a partner's


def test_staff_cannot_create_or_reset_a_portal_login(world):
    staff = world.staffer()
    assert staff.post(f"/api/clients/{world.stranger.id}/portal-login", json={"email": f"k-{world.tag}@clients.test"}).status_code == 403
    assert staff.post(f"/api/clients/{world.head.id}/portal-login/reset").status_code == 403
    assert staff.post(f"/api/clients/{world.head.id}/portal-login/invite").status_code == 403
    assert staff.patch(f"/api/clients/{world.head.id}/portal-login", json={"email": f"n-{world.tag}@clients.test"}).status_code == 403
    assert world.db.scalar(select(User.id).where(User.client_id == world.stranger.id)) is None
    # staff still see the client, and are told they cannot manage the login
    assert staff.get(f"/api/clients/{world.head.id}").json()["can_manage_login"] is False


def test_partner_invites_once_then_resends_or_resets(world):
    office = world.office()
    email = f"kiran-own-{world.tag}@clients.test"
    made = office.post(f"/api/clients/{world.stranger.id}/portal-login", json={"email": email})
    assert made.status_code == 200, made.text
    assert made.json()["invited"] == email
    login = world.db.scalar(select(User).where(User.client_id == world.stranger.id))
    assert login.role == "client" and login.firm_id == world.firm.id
    assert [t.purpose for t in open_tokens(world.db, login.id)] == ["invite"]
    assert outbox(world.db, email)
    # a second login for the same client is refused
    assert office.post(f"/api/clients/{world.stranger.id}/portal-login", json={"email": f"x-{world.tag}@clients.test"}).status_code == 409
    detail = office.get(f"/api/clients/{world.stranger.id}").json()
    assert detail["portal_login"] == email and detail["portal_login_state"] == "invited" and detail["can_manage_login"] is True
    # the head has signed in before: resend is refused, reset works and signs them out
    assert office.post(f"/api/clients/{world.head.id}/portal-login/invite").status_code == 400
    reset = office.post(f"/api/clients/{world.head.id}/portal-login/reset")
    assert reset.status_code == 200, reset.text
    assert "reset" in [t.purpose for t in open_tokens(world.db, world.investor.id)]
    # another firm cannot touch either login
    other = world.other_office()
    assert other.post(f"/api/clients/{world.head.id}/portal-login/reset").status_code == 404


def test_changing_a_login_email_needs_it_proved_again(world):
    office = world.office()
    world.investor.email_verified_at = datetime.now(UTC)
    world.db.flush()
    pending = office.post(f"/api/clients/{world.head.id}/portal-login/reset")
    assert pending.status_code == 200
    new = f"asha-new-{world.tag}@clients.test"
    r = office.patch(f"/api/clients/{world.head.id}/portal-login", json={"email": new.upper()})
    assert r.status_code == 200, r.text
    world.db.refresh(world.investor)
    assert world.investor.email == new and world.investor.email_verified_at is None
    # the reset link sent to the old address no longer works; a verify link went to the new one
    assert [t.purpose for t in open_tokens(world.db, world.investor.id)] == ["verify"]
    assert outbox(world.db, new)
    # an address another login uses is refused
    assert office.patch(f"/api/clients/{world.head.id}/portal-login", json={"email": world.partner.email}).status_code == 409


# ---------------------------------------------------------------- acceptance: input rules


def test_a_300_character_email_is_422_not_500(world):
    office = world.office()
    long_email = "a" * 290 + "@example.com"
    assert office.post("/api/clients", json={"name": "Long Mail", "email": long_email}).status_code == 422
    assert office.patch(f"/api/clients/{world.stranger.id}", json={"email": long_email}).status_code == 422
    assert office.post(f"/api/clients/{world.stranger.id}/portal-login", json={"email": long_email}).status_code == 422
    assert office.post("/api/clients", json={"name": "Bad Mail", "email": "not-an-email"}).status_code == 422
    assert office.post("/api/clients", json={"name": "X" * 161}).status_code == 422
    assert office.post("/api/clients", json={"name": "Long City", "city": "C" * 81}).status_code == 422
    assert office.get("/api/clients", params={"q": "q" * 101}).status_code == 422
    ok = office.post("/api/clients", json={"name": "  Neat   Person ", "email": " neat@Example.COM ", "pan": "abcde1234f"})
    assert ok.status_code == 201, ok.text
    assert ok.json()["email"] == "neat@example.com" and ok.json()["pan"] == "ABCDE1234F" and ok.json()["name"] == "Neat Person"


def test_search_treats_wildcards_literally_and_a_full_pan_exactly(world):
    office = world.office()
    world.db.add_all([Client(firm_id=world.firm.id, name="100% Sure Traders", pan=pan()),
                      Client(firm_id=world.firm.id, name="Under_score Ltd", pan=pan())])
    world.db.flush()
    def names(q):
        return sorted(c["name"] for c in office.get("/api/clients", params={"q": q}).json())
    assert names("%") == ["100% Sure Traders"]
    assert names("_") == ["Under_score Ltd"]
    assert names("\\") == []
    # a full PAN finds that one client; its first letters alone would find more
    assert names(world.spouse.pan.lower()) == ["Ravi Mehta"]
    assert [c["name"] for c in office.get("/api/clients/lookup", params={"q": world.spouse.pan}).json()] == ["Ravi Mehta"]
    assert names("Mehta") == ["Asha Mehta", "Ravi Mehta"]


# ---------------------------------------------------------------- bank accounts, nominees, joint holders


def test_bank_accounts_add_edit_delete_and_stay_masked(world):
    office = world.office()
    url = f"/api/clients/{world.stranger.id}/banks"
    first = office.post(url, json={"bank_name": "HDFC Bank", "account_no": "50100012345678", "ifsc": "hdfc0001234"})
    assert first.status_code == 201, first.text
    assert first.json()["account_no"].endswith("5678") and "50100012" not in first.text and first.json()["is_default"]
    second = office.post(url, json={"bank_name": "SBI", "account_no": "3012 3456 789", "ifsc": "SBIN0004321", "is_default": True}).json()
    banks = office.get(f"/api/clients/{world.stranger.id}").json()["bank_accounts"]
    assert [b["is_default"] for b in banks] == [True, False] and banks[0]["id"] == second["id"]
    assert all("•" in b["account_no"] for b in banks)
    edited = office.patch(f"{url}/{first.json()['id']}", json={"bank_name": "HDFC Bank Ltd", "account_type": "Current", "is_default": True})
    assert edited.status_code == 200 and edited.json()["is_default"] and edited.json()["account_type"] == "Current"
    assert office.patch(f"{url}/{first.json()['id']}", json={"ifsc": "BAD"}).status_code == 422
    assert office.delete(f"{url}/{first.json()['id']}").status_code == 204
    left = office.get(f"/api/clients/{world.stranger.id}").json()["bank_accounts"]
    assert [b["id"] for b in left] == [second["id"]] and left[0]["is_default"]
    # not the client's account, or another firm: not found
    assert office.delete(f"/api/clients/{world.head.id}/banks/{second['id']}").status_code == 404
    assert world.other_office().delete(f"{url}/{second['id']}").status_code == 404
    assert world.staffer().post(url, json={"bank_name": "Axis", "account_no": "91701", "ifsc": "UTIB0000001"}).status_code == 422
    assert world.db.scalar(select(func.count()).select_from(BankAccount).where(BankAccount.client_id == world.stranger.id)) == 1


def test_nominees_and_joint_holders_are_shown(world):
    db = world.db
    db.add_all([
        FolioNominee(firm_id=world.firm.id, client_id=world.head.id, folio_no="12345/67", position=1, name="Ravi Mehta",
                     relation="Spouse", share_pct=Decimal(100)),
        FolioJointHolder(firm_id=world.firm.id, client_id=world.head.id, folio_no="12345/67", position=2, name="Ravi Mehta",
                         pan=world.spouse.pan, holder_client_id=world.spouse.id),
    ])
    db.flush()
    office = world.office().get(f"/api/clients/{world.head.id}").json()
    assert office["nominees"][0]["name"] == "Ravi Mehta" and office["nominees"][0]["share_pct"] == 100
    assert office["joint_holders"][0]["pan"] == world.spouse.pan and office["joint_holders"][0]["client_id"] == world.spouse.id
    mine = world.me().get(f"/api/clients/{world.head.id}").json()
    assert mine["nominees"][0]["relation"] == "Spouse"
    assert mine["joint_holders"][0]["pan"].startswith("XXXXX") and mine["joint_holders"][0]["client_id"] is None


# ---------------------------------------------------------------- families


def test_families_create_rename_head_and_move(world):
    office = world.office()
    made = office.post("/api/families", json={"name": "Rao family", "member_ids": [world.stranger.id, world.spouse.id],
                                               "head_id": world.stranger.id})
    assert made.status_code == 201, made.text
    fam = made.json()
    assert fam["head"]["id"] == world.stranger.id and fam["members"] == 2
    # Ravi left the Mehta family; Asha still leads it
    mehta = office.get(f"/api/families/{world.family.id}").json()
    assert [p["id"] for p in mehta["people"]] == [world.head.id] and mehta["head"]["id"] == world.head.id
    assert office.post("/api/families", json={"name": "rao FAMILY"}).status_code == 409
    assert office.patch(f"/api/families/{fam['id']}", json={"name": "Rao household"}).json()["name"] == "Rao household"
    # one head at a time
    office.put(f"/api/families/{fam['id']}/head", json={"client_id": world.spouse.id})
    heads = world.db.scalars(select(Client.id).where(Client.family_id == fam["id"], Client.is_family_head.is_(True))).all()
    assert heads == [world.spouse.id]
    assert office.put(f"/api/families/{fam['id']}/head", json={"client_id": world.head.id}).status_code == 400
    # move Ravi back, then take Kiran out
    back = office.post(f"/api/families/{world.family.id}/members", json={"client_ids": [world.spouse.id]}).json()
    assert back["moved"] == 1 and back["members"] == 2 and back["head"]["id"] == world.head.id
    rao = office.delete(f"/api/families/{fam['id']}/members/{world.stranger.id}").json()
    assert rao["members"] == 0
    assert office.delete(f"/api/families/{fam['id']}").status_code == 204
    # another firm's family or client is not found
    assert office.post(f"/api/families/{world.family.id}/members", json={"client_ids": [world.foreign.id]}).status_code == 404
    assert world.other_office().get(f"/api/families/{world.family.id}").status_code == 404
    listed = {f["name"]: f for f in office.get("/api/families").json()}
    assert listed["Mehta family"]["members"] == 2 and listed["Mehta family"]["head"]["name"] == "Asha Mehta"


def test_editing_a_client_keeps_one_head_per_family(world):
    office = world.office()
    r = office.patch(f"/api/clients/{world.spouse.id}", json={"is_family_head": True})
    assert r.status_code == 200, r.text
    heads = world.db.scalars(select(Client.id).where(Client.family_id == world.family.id, Client.is_family_head.is_(True))).all()
    assert heads == [world.spouse.id]
    made = office.post("/api/clients", json={"name": "Meera Mehta", "family_id": world.family.id, "is_family_head": True}).json()
    heads = world.db.scalars(select(Client.id).where(Client.family_id == world.family.id, Client.is_family_head.is_(True))).all()
    assert heads == [made["id"]]


# ---------------------------------------------------------------- acceptance: bulk import


def sheet(rows: list[list[str]]) -> bytes:
    buf = io.StringIO()
    csv.writer(buf).writerows(rows)
    return buf.getvalue().encode()


HEADER = ["Client Name", "PAN", "Email", "Mobile", "DOB", "City", "Family", "Family head", "Tags", "Shoe size"]


def test_import_with_one_duplicate_pan_shows_it_and_creates_none(world):
    office = world.office()
    data = sheet([HEADER, ["Asha Again", world.head.pan, "asha2@example.com", "9811111111", "01-05-1970", "Surat", "", "", "", "9"]])
    before = count_clients(world.db, world.firm.id)
    preview = office.post("/api/clients/import/preview", files={"file": ("clients.csv", data, "text/csv")})
    assert preview.status_code == 200, preview.text
    p = preview.json()
    assert p["counts"] == {"new": 0, "duplicate": 1, "erased": 0, "error": 0}
    row = p["rows"][0]
    assert row["status"] == "duplicate" and row["existing"] == {"id": world.head.id, "name": "Asha Mehta"}
    assert "Asha Mehta" in row["messages"][0]
    assert p["ignored_columns"] == ["Shoe size"] and p["columns"]["name"] == "Client Name"
    assert count_clients(world.db, world.firm.id) == before  # the preview writes nothing
    done = office.post("/api/clients/import", files={"file": ("clients.csv", data, "text/csv")})
    assert done.status_code == 200, done.text
    assert done.json()["created"] == 0 and done.json()["skipped"]["duplicate"] == 1
    assert count_clients(world.db, world.firm.id) == before


def test_import_creates_new_rows_with_families_tags_and_an_error_report(world):
    office = world.office()
    new_pan = pan()
    data = sheet([
        HEADER,
        ["Nisha Shah", new_pan.lower(), "nisha@example.com", "9822222222", "14/08/1985", "Ahmedabad", "Shah family", "", "HNI; Retired soon", ""],
        ["Nisha Twin", new_pan, "", "", "", "", "", "", "", ""],
        ["Rohan Shah", "", "", "98333 33333", "", "Ahmedabad", "shah family", "yes", "hni", ""],
        ["Bad Row", "NOTAPAN", "nope", "12", "31-31-2000", "", "", "", "", ""],
        ["Old Mehta", world.spouse.pan, "", "", "", "", "", "", "", ""],
        ["", "", "", "", "", "", "", "", "", ""],
        ["Kept Out", "", "gone@example.com", "", "", "", "", "", "", ""],
    ])
    world.db.add(ErasedSubject(firm_id=world.firm.id, kind="email", lookup=lookup_hash("gone@example.com")))
    world.db.flush()
    p = office.post("/api/clients/import/preview", files={"file": ("c.csv", data, "text/csv")}).json()
    by_name = {r["name"]: r for r in p["rows"]}
    assert p["counts"] == {"new": 2, "duplicate": 2, "erased": 1, "error": 1}
    assert by_name["Nisha Twin"]["messages"] == ["Same PAN as row 2"]
    assert by_name["Old Mehta"]["existing"]["id"] == world.spouse.id
    assert by_name["Kept Out"]["status"] == "erased"
    bad = " ".join(by_name["Bad Row"]["messages"])
    assert "PAN" in bad and "Email" in bad and "Mobile" in bad and "Date of birth" in bad
    assert by_name["Rohan Shah"]["messages"] == ["No PAN, so duplicates were checked by name with email, mobile or date of birth"]

    report = office.post("/api/clients/import/preview", params={"format": "csv"}, files={"file": ("c.csv", data, "text/csv")})
    assert report.status_code == 200 and report.headers["content-type"].startswith("text/csv")
    lines = list(csv.reader(io.StringIO(report.text)))
    assert lines[0] == ["Row", "Result", "Name", "PAN", "Email", "Mobile", "What to fix"]
    assert {line[2] for line in lines[1:]} == {"Nisha Twin", "Bad Row", "Old Mehta", "Kept Out"}

    before = count_clients(world.db, world.firm.id)
    done = office.post("/api/clients/import", files={"file": ("c.csv", data, "text/csv")})
    assert done.status_code == 200, done.text
    assert done.json()["created"] == 2 and done.json()["families_created"] == 1
    assert count_clients(world.db, world.firm.id) == before + 2
    nisha = world.db.scalar(select(Client).where(Client.firm_id == world.firm.id, Client.pan == new_pan))
    rohan = world.db.scalar(select(Client).where(Client.firm_id == world.firm.id, Client.name == "Rohan Shah"))
    assert nisha.dob == date(1985, 8, 14) and nisha.arn_id == world.arn.id and nisha.family_id == rohan.family_id
    assert rohan.is_family_head and not nisha.is_family_head  # the row marked head leads the family
    assert rohan.mobile == "98333 33333"
    tags = world.db.scalars(select(ClientTag.tag).where(ClientTag.client_id.in_([nisha.id, rohan.id])).order_by(ClientTag.tag)).all()
    assert tags == ["HNI", "HNI", "Retired soon"]  # "hni" took the firm's spelling
    # importing the same sheet again adds nobody
    again = office.post("/api/clients/import", files={"file": ("c.csv", data, "text/csv")}).json()
    assert again["created"] == 0
    rohan_again = next(r for r in again["rows"] if r["name"] == "Rohan Shah")
    assert rohan_again["status"] == "duplicate" and rohan_again["existing"]["id"] == rohan.id  # no PAN: same name and mobile


def test_import_reads_excel_and_refuses_files_it_cannot_read(world):
    office = world.office()
    wb = Workbook()
    ws = wb.active
    ws.append(["Name", "PAN", "Date of birth", "Mobile"])
    ws.append(["Excel Person", pan(), datetime(1990, 2, 3), 9844444444])
    buf = io.BytesIO()
    wb.save(buf)
    xlsx = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    p = office.post("/api/clients/import/preview", files={"file": ("c.xlsx", buf.getvalue(), xlsx)}).json()
    assert p["counts"]["new"] == 1 and p["rows"][0]["dob"] == "1990-02-03" and p["rows"][0]["mobile"] == "9844444444"
    no_name = office.post("/api/clients/import/preview", files={"file": ("c.csv", sheet([["PAN"], [pan()]]), "text/csv")})
    assert no_name.status_code == 422 and "Name column" in no_name.json()["detail"]
    assert office.post("/api/clients/import/preview", files={"file": ("c.csv", b"", "text/csv")}).status_code == 422
    assert world.me().post("/api/clients/import/preview", files={"file": ("c.csv", sheet([["Name"], ["X Y"]]), "text/csv")}).status_code == 403
    template = office.get("/api/clients/import/template")
    assert template.status_code == 200 and template.text.startswith("Name,PAN,Email")


def test_a_mobile_longer_than_the_column_is_refused_everywhere(world):
    office = world.office()
    long_mobile = "+1" + "2" * 18 + "3"  # 21 characters; clients.mobile holds 20
    made = office.post("/api/clients", json={"name": "Long Mobile", "mobile": long_mobile})
    assert made.status_code == 422 and "at most 20" in made.text
    edit = office.patch(f"/api/clients/{world.stranger.id}", json={"mobile": long_mobile})
    assert edit.status_code == 422
    assert office.patch(f"/api/clients/{world.stranger.id}", json={"mobile": "+91 98000 00001"}).status_code == 200
    data = sheet([["Name", "Mobile"], ["Long Mobile", long_mobile], ["Fine Mobile", "9855555555"]])
    p = office.post("/api/clients/import/preview", files={"file": ("c.csv", data, "text/csv")}).json()
    assert [r["status"] for r in p["rows"]] == ["error", "new"]
    done = office.post("/api/clients/import", files={"file": ("c.csv", data, "text/csv")})
    assert done.status_code == 200 and done.json()["created"] == 1


def test_kyc_and_tax_status_are_read_like_the_registrar_files(world):
    office = world.office()
    data = sheet([
        ["Name", "PAN", "KYC", "Tax status"],
        ["Kyc Words", pan(), "KYC Verified", "Resident Individual"],
        ["Kyc Yes", pan(), "Yes", "NRI - Repatriable"],
        ["Kyc Not", pan(), "Non Compliant", "Minor"],
        ["Kyc Odd", pan(), "maybe later", ""],
    ])
    p = office.post("/api/clients/import/preview", files={"file": ("c.csv", data, "text/csv")}).json()
    by_name = {r["name"]: r for r in p["rows"]}
    assert by_name["Kyc Odd"]["status"] == "error"
    assert by_name["Kyc Odd"]["messages"] == ["KYC must be verified, pending, on hold or rejected"]
    done = office.post("/api/clients/import", files={"file": ("c.csv", data, "text/csv")}).json()
    assert done["created"] == 3
    got = {c.name: (c.kyc_status, c.tax_status) for c in world.db.scalars(
        select(Client).where(Client.firm_id == world.firm.id, Client.name.like("Kyc %")))}
    assert got == {"Kyc Words": ("verified", "Individual"), "Kyc Yes": ("verified", "NRI"), "Kyc Not": ("pending", "Minor")}
    made = office.post("/api/clients", json={"name": "Form Kyc", "kyc_status": "Compliant", "tax_status": "Hindu Undivided Family"})
    assert made.status_code == 201 and made.json()["kyc_status"] == "verified"
    assert world.db.get(Client, made.json()["id"]).tax_status == "HUF"
    assert office.post("/api/clients", json={"name": "Form Kyc", "kyc_status": "whatever"}).status_code == 422
    assert office.patch(f"/api/clients/{world.stranger.id}", json={"kyc_status": "On hold"}).json()["kyc_status"] == "on_hold"


def test_an_excel_file_that_unpacks_to_too_much_is_refused(world):
    import zipfile

    from app.services import client_import

    office = world.office()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr("xl/sharedStrings.xml", b"\0" * 5_000_000)  # packs to a few KB
    xlsx = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    r = office.post("/api/clients/import/preview", files={"file": ("c.xlsx", buf.getvalue(), xlsx)})
    assert r.status_code == 422 and "packed too tightly" in r.json()["detail"]
    # a sheet with a cell far to the right is read only MAX_COLS wide
    wb = Workbook()
    ws = wb.active
    ws.append(["Name", "PAN"])
    ws.append(["Wide Sheet", pan()])
    ws.cell(row=2, column=5000, value="far away")
    out = io.BytesIO()
    wb.save(out)
    rows = client_import.read_table(out.getvalue(), "c.xlsx")
    assert max(len(r) for r in rows) <= client_import.MAX_COLS


def test_an_import_never_takes_the_lead_from_a_family_head_unless_asked(world):
    office = world.office()
    data = sheet([["Name", "PAN", "Family", "Family head"], ["New Member", pan(), "mehta FAMILY", "yes"]])
    p = office.post("/api/clients/import/preview", files={"file": ("c.csv", data, "text/csv")}).json()
    row = p["rows"][0]
    assert row["status"] == "new" and row["family_exists"] and not row["leads"]
    assert row["replaces_head"] == {"id": world.head.id, "name": "Asha Mehta"}
    assert "Asha Mehta already leads" in " ".join(row["messages"])
    [fam] = p["families"]
    assert fam["exists"] and fam["id"] == world.family.id and fam["new_members"] == 1
    assert fam["head"] == {"id": world.head.id, "name": "Asha Mehta", "has_login": True}
    assert fam["head_change_skipped"] and not fam["head_changes"]

    asked = office.post("/api/clients/import/preview", params={"replace_heads": "true"},
                        files={"file": ("c.csv", data, "text/csv")}).json()
    assert asked["rows"][0]["leads"] and asked["families"][0]["head_changes"]
    assert "investor login stops showing the family" in " ".join(asked["rows"][0]["messages"])

    done = office.post("/api/clients/import", files={"file": ("c.csv", data, "text/csv")}).json()
    assert done["created"] == 1 and done["heads_changed"] == 0
    world.db.refresh(world.head)
    member = world.db.get(Client, done["client_ids"][0])
    assert world.head.is_family_head and member.family_id == world.family.id and not member.is_family_head

    data2 = sheet([["Name", "PAN", "Family", "Family head"], ["New Head", pan(), "Mehta family", "yes"]])
    done2 = office.post("/api/clients/import", params={"replace_heads": "true"},
                        files={"file": ("c.csv", data2, "text/csv")}).json()
    assert done2["heads_changed"] == 1
    world.db.refresh(world.head)
    heads = world.db.scalars(select(Client.name).where(Client.family_id == world.family.id, Client.is_family_head.is_(True))).all()
    assert heads == ["New Head"] and not world.head.is_family_head


def test_a_large_import_runs_off_the_event_loop():
    """The import handlers are plain functions, so FastAPI runs them in its threadpool."""
    import inspect

    from app.routers import clients

    assert not inspect.iscoroutinefunction(clients.import_preview)
    assert not inspect.iscoroutinefunction(clients.import_clients)


# ---------------------------------------------------------------- acceptance: segments


def test_segment_rules_return_the_expected_clients(world):
    office = world.office()
    world.holding(world.head, "1000", "Equity")  # ₹1,00,000 today
    world.holding(world.spouse, "10", "Debt")  # ₹1,000
    world.db.add(Sip(firm_id=world.firm.id, client_id=world.spouse.id, scheme_id=world.holding(world.stranger, "1", "Hybrid").id,
                     amount=Decimal(5000), start_date=date.today() - timedelta(days=90), status="active"))
    world.db.flush()
    office.put(f"/api/clients/{world.stranger.id}/tags", json={"tags": ["NRI"]})

    def run(rules):
        r = office.post("/api/segments/run", json={"rules": rules})
        assert r.status_code == 200, r.text
        return sorted(c["name"] for c in r.json()["clients"])

    assert run({"match": "all", "rules": [{"field": "aum", "op": "gte", "value": 50000}]}) == ["Asha Mehta"]
    assert run({"match": "all", "rules": [{"field": "category", "op": "holds", "value": "debt"}]}) == ["Ravi Mehta"]
    assert run({"match": "all", "rules": [{"field": "sip", "op": "is", "value": "active"}]}) == ["Ravi Mehta"]
    assert run({"match": "all", "rules": [{"field": "city", "op": "is", "value": "surat"},
                                          {"field": "age", "op": "gte", "value": 40}]}) == ["Asha Mehta"]
    assert run({"match": "any", "rules": [{"field": "tag", "op": "has", "value": "nri"},
                                          {"field": "aum", "op": "between", "value": [500, 5000]}]}) == ["Kiran Rao", "Ravi Mehta"]
    nested = {"match": "all", "rules": [
        {"field": "city", "op": "in", "value": ["Surat", "Pune"]},
        {"match": "any", "rules": [{"field": "sip", "op": "is", "value": "none"}, {"field": "age", "op": "lte", "value": 30}]},
    ]}
    assert run(nested) == ["Asha Mehta", "Kiran Rao", "Ravi Mehta"]
    assert run({"match": "all", "rules": [{"field": "category", "op": "not_holds", "value": "Equity"},
                                          {"field": "tag", "op": "not_has", "value": "NRI"}]}) == ["Ravi Mehta"]
    # rules that cannot be read are refused in words
    bad = office.post("/api/segments/run", json={"rules": {"match": "all", "rules": [{"field": "salary", "op": "gte", "value": 1}]}})
    assert bad.status_code == 422 and "Unknown field" in bad.json()["detail"]
    assert office.post("/api/segments/run", json={"rules": {"match": "all", "rules": [{"field": "aum", "op": "gte", "value": "lots"}]}}).status_code == 422
    # another firm's clients are never picked
    assert world.other_office().post("/api/segments/run", json={"rules": {"match": "all", "rules": []}}).json()["count"] == 1


def test_saved_segments_bulk_tag_bulk_family_and_export(world):
    office = world.office()
    rules = {"match": "all", "rules": [{"field": "city", "op": "is", "value": "Surat"}]}
    saved = office.post("/api/segments", json={"name": "Surat clients", "rules": rules})
    assert saved.status_code == 201, saved.text
    seg = saved.json()
    assert seg["description"] == "City is Surat"
    assert office.post("/api/segments", json={"name": "surat CLIENTS", "rules": rules}).status_code == 409
    listed = office.get("/api/segments").json()
    assert [(s["name"], s["count"]) for s in listed] == [("Surat clients", 2)]
    got = office.get(f"/api/segments/{seg['id']}").json()
    ids = [c["id"] for c in got["clients"]]
    assert sorted(ids) == sorted([world.head.id, world.spouse.id])

    tagged = office.post("/api/clients/bulk/tag", json={"client_ids": ids, "add": ["Diwali 2026"]}).json()
    assert tagged == {"clients": 2, "added": 2, "removed": 0}
    assert [t["tag"] for t in office.get("/api/clients/tags").json()] == ["Diwali 2026"]
    assert office.post("/api/clients/bulk/tag", json={"client_ids": ids, "remove": ["diwali 2026"]}).json()["removed"] == 2
    assert office.post("/api/clients/bulk/tag", json={"client_ids": [world.foreign.id], "add": ["X"]}).status_code == 404

    moved = office.post("/api/clients/bulk/family", json={"client_ids": [world.stranger.id, world.spouse.id], "new_family_name": "Pune group"})
    assert moved.status_code == 200 and moved.json()["moved"] == 2
    group = world.db.get(Family, moved.json()["family"]["id"])
    world.db.refresh(world.stranger)
    world.db.refresh(world.spouse)
    assert world.stranger.family_id == group.id and world.stranger.is_family_head and not world.spouse.is_family_head
    out = office.post("/api/clients/bulk/family", json={"client_ids": [world.spouse.id]}).json()
    assert out == {"moved": 1, "family": None}

    export = office.get(f"/api/segments/{seg['id']}/export")
    assert export.status_code == 200 and export.headers["content-type"].startswith("text/csv")
    lines = list(csv.reader(io.StringIO(export.text)))
    assert lines[0][:3] == ["Name", "PAN", "Email"] and {line[0] for line in lines[1:]} == {"Asha Mehta", "Ravi Mehta"}

    renamed = office.patch(f"/api/segments/{seg['id']}", json={"name": "Surat", "rules": {"match": "any", "rules": []}}).json()
    assert renamed["name"] == "Surat" and renamed["description"] == "Every client"
    assert world.other_office().get(f"/api/segments/{seg['id']}").status_code == 404
    assert world.me().get("/api/segments").status_code == 403
    assert office.delete(f"/api/segments/{seg['id']}").status_code == 204
    assert world.db.scalar(select(func.count()).select_from(ClientSegment).where(ClientSegment.firm_id == world.firm.id)) == 0


def test_rule_checks():
    with pytest.raises(segments.SegmentError):
        segments.clean_group({"match": "both", "rules": []})
    deep = {"match": "all", "rules": [{"match": "all", "rules": [{"match": "all", "rules": [{"match": "all", "rules": []}]}]}]}
    with pytest.raises(segments.SegmentError, match="deep"):
        segments.clean_group(deep)
    assert segments.clean_group({"rules": [{"field": "aum", "op": "between", "value": [9, 1]}]})["rules"][0]["value"] == [1, 9]
    assert segments.to_csv([{"name": "=HYPERLINK(1)", "tags": ["A", "B"]}]).splitlines()[1].startswith("'=HYPERLINK(1)")
