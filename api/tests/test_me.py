"""Investor portal (P44): /me/home, /me/sips, /me/transactions, /me/profile, the change request, the tax
package an investor reads, and investor mail for premiums and deposits (alerts engine).

Every test builds its own firms inside one transaction that is rolled back at the end (the API is pointed
at the same session), so nothing here is kept.
"""

from __future__ import annotations

import secrets
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db import engine, get_db
from app.main import app
from app.model_parts.alerts import Alert
from app.model_parts.consent import Consent
from app.model_parts.crm import ServiceRequest
from app.model_parts.investor_master import FolioNominee, SipEvent
from app.model_parts.mail import MailOutbox
from app.models import Amc, Arn, BankAccount, Client, Family, Firm, Folio, Scheme, Sip, Transaction, User
from app.routers import me as me_router
from app.security import hash_password
from app.services import consent as consent_service
from app.services.alerts import engine as alerts_engine

TODAY = date.today()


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
    """A firm with a partner, a family (head with a login, a spouse without one), an unrelated client with
    a login, and a second firm with its own client. The head and the spouse each have a SIP; the stranger
    has one too."""

    def __init__(self, db: Session):
        tag = secrets.token_hex(4)
        self.password = secrets.token_urlsafe(12)
        pw = hash_password(self.password)
        self.firm = Firm(name=f"Portal Test {tag}", contact_email=f"office-{tag}@me.test", phone="+91 98000 00000")
        self.other_firm = Firm(name=f"Portal Other {tag}")
        db.add_all([self.firm, self.other_firm])
        db.flush()
        f = self.firm.id
        self.arn = Arn(firm_id=f, code=f"ARN-{secrets.randbelow(10**6)}", holder_name="Pat Partner", euin="E123456",
                       is_primary=True)
        self.partner = User(firm_id=f, email=f"partner-{tag}@me.test", name="Pat Partner", role="partner", password_hash=pw)
        self.family = Family(firm_id=f, name="Mehta family")
        db.add_all([self.arn, self.partner, self.family])
        db.flush()
        self.head = Client(firm_id=f, family_id=self.family.id, name="Asha Mehta", pan="ABCDE1234F"[:5] + pan()[5:],
                           email=f"asha-{tag}@me.test", mobile="9800000001", is_family_head=True, arn_id=self.arn.id,
                           kyc_status="verified", address="12 Hill Road", city="Pune")
        self.spouse = Client(firm_id=f, family_id=self.family.id, name="Ravi Mehta", pan=pan())
        self.stranger = Client(firm_id=f, name="Kiran Rao", pan=pan(), email=f"kiran-{tag}@me.test")
        self.foreign = Client(firm_id=self.other_firm.id, name="Other Firm Client", pan=pan())
        db.add_all([self.head, self.spouse, self.stranger, self.foreign])
        db.flush()
        self.investor = User(firm_id=f, email=f"login-{tag}@me.test", name="Asha Mehta", role="client",
                             client_id=self.head.id, password_hash=pw)
        self.stranger_login = User(firm_id=f, email=f"kiran-login-{tag}@me.test", name="Kiran Rao", role="client",
                                   client_id=self.stranger.id, password_hash=pw)
        db.add_all([self.investor, self.stranger_login])
        self.amc = Amc(name=f"Test Fund House {tag}")
        db.add(self.amc)
        db.flush()
        self.scheme = Scheme(amfi_code=900_000_000 + secrets.randbelow(90_000_000), amc_id=self.amc.id,
                             name=f"Test Flexi Cap Fund {tag}", category="Equity", nav=D(50), nav_date=TODAY)
        db.add(self.scheme)
        db.flush()
        self.folio_head = Folio(client_id=self.head.id, amc_id=self.amc.id, folio_no=f"H{tag}", arn_id=self.arn.id)
        self.folio_head2 = Folio(client_id=self.head.id, amc_id=self.amc.id, folio_no=f"N{tag}", arn_id=self.arn.id)
        self.folio_spouse = Folio(client_id=self.spouse.id, amc_id=self.amc.id, folio_no=f"S{tag}")
        self.folio_stranger = Folio(client_id=self.stranger.id, amc_id=self.amc.id, folio_no=f"K{tag}")
        db.add_all([self.folio_head, self.folio_head2, self.folio_spouse, self.folio_stranger])
        db.flush()
        start = TODAY - timedelta(days=200)
        self.sip_head = self.sip(db, self.head, self.folio_head, start, "active", bank_last4="4321")
        self.sip_old = self.sip(db, self.head, self.folio_head, start - timedelta(days=800), "ceased",
                                ceased_on=start - timedelta(days=400), amount=D(2000))
        self.sip_spouse = self.sip(db, self.spouse, self.folio_spouse, start, "active")
        self.sip_stranger = self.sip(db, self.stranger, self.folio_stranger, start, "active")
        # three instalments of the head's running SIP, one purchase that is not an instalment, one old SIP instalment
        for k in range(3):
            self.txn(db, self.head, self.folio_head, start + timedelta(days=30 * k + 1), "sip", D(5000))
        self.txn(db, self.head, self.folio_head, start + timedelta(days=10), "purchase", D(20000))
        self.txn(db, self.head, self.folio_head, start - timedelta(days=700), "sip", D(2000))
        self.txn(db, self.stranger, self.folio_stranger, start + timedelta(days=1), "sip", D(5000))
        self.bounce = SipEvent(firm_id=f, sip_id=self.sip_head.id, client_id=self.head.id, kind="bounce",
                               event_date=TODAY - timedelta(days=5), reason="Insufficient funds", amount=D(5000),
                               rta="CAMS", event_ref=f"me-test-{tag}-1")
        self.stranger_bounce = SipEvent(firm_id=f, sip_id=self.sip_stranger.id, client_id=self.stranger.id, kind="bounce",
                                        event_date=TODAY - timedelta(days=5), reason="Mandate not registered",
                                        rta="CAMS", event_ref=f"me-test-{tag}-2")
        db.add_all([self.bounce, self.stranger_bounce])
        db.add(BankAccount(client_id=self.head.id, bank_name="HDFC Bank", account_no="50100123456789", ifsc="HDFC0000001",
                           is_default=True))
        db.add(FolioNominee(firm_id=f, client_id=self.head.id, folio_id=self.folio_head.id, folio_no=self.folio_head.folio_no,
                            position=1, name="Ravi Mehta", relation="Spouse", share_pct=D(100)))
        db.flush()
        self.db = db

    def sip(self, db: Session, client: Client, folio: Folio, start: date, status: str, *, ceased_on: date | None = None,
            amount: D = D(5000), bank_last4: str | None = None) -> Sip:
        s = Sip(firm_id=self.firm.id, client_id=client.id, folio_id=folio.id, scheme_id=self.scheme.id, kind="SIP",
                amount=amount, frequency="Monthly", day=start.day, start_date=start, status=status, ceased_on=ceased_on,
                bank_last4=bank_last4)
        db.add(s)
        db.flush()
        return s

    def txn(self, db: Session, client: Client, folio: Folio, day: date, kind: str, amount: D) -> Transaction:
        t = Transaction(firm_id=self.firm.id, client_id=client.id, folio_id=folio.id, scheme_id=self.scheme.id, date=day,
                        type=kind, amount=amount, units=amount / D(50), nav=D(50), source="manual")
        db.add(t)
        db.flush()
        return t

    def me(self) -> TestClient:
        return sign_in(self.investor.email, self.password)

    def kiran(self) -> TestClient:
        return sign_in(self.stranger_login.email, self.password)

    def office(self) -> TestClient:
        return sign_in(self.partner.email, self.password)


@pytest.fixture
def world(sandbox) -> World:
    return World(sandbox)


# ---------------------------------------------------------------- acceptance: only their own (or family's) data

def test_the_office_cannot_use_investor_routes(world: World):
    office = world.office()
    for path in ("/api/me/home", "/api/me/sips", "/api/me/profile", "/api/me/transactions"):
        assert office.get(path).status_code == 403, path
    assert office.post("/api/me/profile/change-request", json={"topic": "address", "details": "New flat"}).status_code == 403


def test_family_head_sees_the_family_and_nobody_else(world: World):
    me = world.me()
    sips = me.get("/api/me/sips").json()
    ids = {r["id"] for r in sips["active"] + sips["ceased"] + sips["paused"]}
    assert ids == {world.sip_head.id, world.sip_old.id, world.sip_spouse.id}
    assert {m["id"] for m in sips["members"]} == {world.head.id, world.spouse.id}
    # the stranger's bounce is not shown
    assert [b["sip_id"] for b in sips["bounced"]] == [world.sip_head.id]
    # one member at a time
    only = me.get("/api/me/sips", params={"client_id": world.spouse.id}).json()
    assert [r["id"] for r in only["active"]] == [world.sip_spouse.id] and only["bounced"] == []
    # someone outside the family, or another firm's client, is not found
    for cid in (world.stranger.id, world.foreign.id):
        for path in ("/api/me/sips", "/api/me/profile", "/api/me/transactions"):
            assert me.get(path, params={"client_id": cid}).status_code == 404, (path, cid)
    assert me.get("/api/me/transactions", params={"sip_id": world.sip_stranger.id}).status_code == 404
    assert me.get("/api/me/profile", params={"client_id": world.spouse.id}).status_code == 200


def test_someone_without_a_family_sees_only_themself(world: World):
    kiran = world.kiran()
    sips = kiran.get("/api/me/sips").json()
    assert [r["id"] for r in sips["active"]] == [world.sip_stranger.id]
    assert [b["reason"] for b in sips["bounced"]] == ["Mandate not registered"]
    assert kiran.get("/api/me/profile", params={"client_id": world.head.id}).status_code == 404
    assert kiran.get("/api/me/sips", params={"client_id": world.spouse.id}).status_code == 404
    txns = kiran.get("/api/me/transactions").json()
    assert {t["client_id"] for t in txns} == {world.stranger.id}
    assert kiran.get("/api/me/transactions", params={"sip_id": world.sip_head.id}).status_code == 404


def test_tax_package_is_the_investors_own(world: World):
    me = world.me()
    assert me.get("/api/reports/tax-package", params={"client_id": world.head.id}).status_code == 200
    assert me.get("/api/reports/tax-package", params={"client_id": world.spouse.id}).status_code == 200
    assert me.get("/api/reports/tax-package", params={"client_id": world.stranger.id}).status_code == 404
    assert me.get("/api/reports/schedule-112a.csv", params={"client_id": world.stranger.id}).status_code == 404
    r = me.get("/api/reports/schedule-112a.csv", params={"client_id": world.head.id})
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/csv")


# ---------------------------------------------------------------- SIPs and transactions

def test_sips_are_grouped_with_instalments_and_bounces(world: World):
    sips = world.me().get("/api/me/sips", params={"client_id": world.head.id}).json()
    (active,) = sips["active"]
    assert active["instalments"] == 3 and active["invested"] == 15000.0
    assert active["bounces_12m"] == 1 and active["last_bounce"]["reason"] == "Insufficient funds"
    assert active["bank"] == "•••• 4321"
    assert active["next_date"] >= TODAY.isoformat()
    (ceased,) = sips["ceased"]
    assert ceased["id"] == world.sip_old.id and ceased["instalments"] == 1 and ceased["next_date"] is None
    assert sips["totals"]["active"] == 1 and sips["totals"]["sip_monthly"] == 5000.0
    (bounce,) = sips["bounced"]
    assert bounce["kind_label"] == "Bounced" and bounce["amount"] == 5000.0 and bounce["scheme"] == world.scheme.name


def test_transactions_filter_by_sip(world: World):
    me = world.me()
    every = me.get("/api/me/transactions", params={"client_id": world.head.id}).json()
    assert len(every) == 5
    one = me.get("/api/me/transactions", params={"sip_id": world.sip_head.id}).json()
    assert len(one) == 3 and {t["type"] for t in one} == {"sip"} and {t["amount"] for t in one} == {5000.0}
    old = me.get("/api/me/transactions", params={"sip_id": world.sip_old.id}).json()
    assert len(old) == 1 and old[0]["amount"] == 2000.0
    # the dates still apply
    recent = me.get("/api/me/transactions", params={"sip_id": world.sip_head.id,
                                                     "start": (TODAY - timedelta(days=150)).isoformat()}).json()
    assert len(recent) == 1


def test_completed_and_rejected_sips_are_listed_as_stopped(world: World):
    db = world.db
    expired = world.sip(db, world.head, world.folio_head2, TODAY - timedelta(days=900), "expired", amount=D(1000))
    expired.end_date = TODAY - timedelta(days=170)
    rejected = world.sip(db, world.spouse, world.folio_spouse, TODAY - timedelta(days=30), "rejected", amount=D(3000))
    db.flush()
    me = world.me()
    sips = me.get("/api/me/sips").json()
    stopped = {r["id"]: r["status_label"] for r in sips["ceased"]}
    assert stopped == {world.sip_old.id: "Stopped", expired.id: "Completed", rejected.id: "Rejected"}
    assert {r["status_label"] for r in sips["active"]} == {"Running"}
    assert me.get("/api/me/home").json()["sips"]["ceased"] == 3
    assert me.get("/api/me/transactions", params={"sip_id": rejected.id}).json() == []


def test_two_sips_in_one_folio_share_out_their_instalments(world: World):
    """A second SIP in the same folio and scheme, of another amount and day, and an older stopped SIP the
    registrar gave no cease date for: each instalment counts once."""
    db = world.db
    folio = world.folio_head2
    start = TODAY - timedelta(days=200)
    small = world.sip(db, world.head, folio, start, "active", amount=D(1000))
    big = world.sip(db, world.head, folio, start + timedelta(days=14), "active", amount=D(3000))
    undated = world.sip(db, world.head, folio, start - timedelta(days=400), "ceased", amount=D(1000))
    small_paid = [world.txn(db, world.head, folio, start + timedelta(days=30 * k), "sip", D(1000)) for k in range(4)]
    big_paid = [world.txn(db, world.head, folio, start + timedelta(days=14 + 30 * k), "sip", D("2999.85")) for k in range(3)]
    old_paid = [world.txn(db, world.head, folio, start - timedelta(days=400 - 30 * k), "sip", D(1000)) for k in range(2)]
    me = world.me()
    sips = me.get("/api/me/sips", params={"client_id": world.head.id}).json()
    rows = {r["id"]: r for r in sips["active"] + sips["ceased"]}
    assert (rows[small.id]["instalments"], rows[small.id]["invested"]) == (4, 4000.0)
    assert (rows[big.id]["instalments"], rows[big.id]["invested"]) == (3, 8999.55)
    assert (rows[undated.id]["instalments"], rows[undated.id]["invested"]) == (2, 2000.0)
    # the folio's instalments are counted once across all its SIPs
    folio_sips = (small.id, big.id, undated.id)
    assert sum(rows[i]["instalments"] for i in folio_sips) == len(small_paid + big_paid + old_paid)
    for sip, paid in ((small, small_paid), (big, big_paid), (undated, old_paid)):
        got = me.get("/api/me/transactions", params={"sip_id": sip.id}).json()
        assert sorted(t["id"] for t in got) == sorted(t.id for t in paid), sip.id


def test_next_date_follows_the_day_and_the_end():
    s = Sip(kind="SIP", frequency="Monthly", day=31, start_date=date(2025, 1, 31), status="active", amount=D(1))
    assert me_router.next_date(s, date(2025, 2, 10)) == date(2025, 2, 28)
    assert me_router.next_date(s, date(2025, 3, 31)) == date(2025, 3, 31)
    assert me_router.next_date(s, date(2024, 12, 1)) == date(2025, 1, 31)
    q = Sip(kind="SIP", frequency="Quarterly", day=5, start_date=date(2025, 1, 5), status="active", amount=D(1))
    assert me_router.next_date(q, date(2025, 2, 1)) == date(2025, 4, 5)
    s.end_date = date(2025, 3, 1)
    assert me_router.next_date(s, date(2025, 3, 2)) is None
    w = Sip(kind="SIP", frequency="Weekly", day=1, start_date=date(2025, 1, 1), status="active", amount=D(1))
    assert me_router.next_date(w, date(2025, 1, 9)) == date(2025, 1, 15)
    s.status = "ceased"
    assert me_router.next_date(s, date(2025, 2, 1)) is None


# ---------------------------------------------------------------- home and profile

def test_home_has_the_adviser_and_counts(world: World):
    db = world.db
    db.add(Alert(firm_id=world.firm.id, client_id=world.head.id, kind="sip_bounce", severity="critical",
                 dedupe_key=f"sip_bounce:me-{world.sip_head.id}", title="SIP bounced", state="open"))
    db.add(Alert(firm_id=world.firm.id, client_id=world.stranger.id, kind="sip_bounce", severity="warning",
                 dedupe_key=f"sip_bounce:me-{world.sip_stranger.id}", title="SIP bounced", state="open"))
    db.flush()
    home = world.me().get("/api/me/home").json()
    assert home["adviser"]["arn"] == world.arn.code and world.arn.code in home["adviser"]["disclosure"]
    assert "AMFI" in home["adviser"]["disclosure"] and "E123456" in home["adviser"]["disclosure"]
    assert home["alerts"] == {"open": 1, "critical": 1}
    assert home["sips"]["active"] == 2 and home["sips"]["ceased"] == 1 and home["sips"]["bounced_90d"] == 1
    assert home["family"] is True
    # the simulated OTP fetch is never offered from the home page
    assert home["show_otp_fetch"] is (home["otp_fetch"] == "live")
    keys = {g["key"] for g in home["to_check"]}
    assert "nominee" in keys and "kyc" not in keys  # the head's second folio has no nominee on file


def test_profile_masks_and_lists_nominees(world: World):
    p = world.me().get("/api/me/profile").json()
    assert p["client"]["pan"].startswith("XXXXX") and p["client"]["pan"] != world.head.pan
    assert p["client"]["kyc_label"] == "Verified"
    (bank,) = p["banks"]
    assert bank["account"] == "•••• 6789" and "50100123456789" not in str(p)
    (folio,) = [x for x in p["folios"] if x["folio_no"] == world.folio_head.folio_no]
    assert folio["nominees"][0]["name"] == "Ravi Mehta" and folio["nominees"][0]["share_pct"] == 100.0
    assert [x["folio_no"] for x in p["folios_without_nominee"]] == [world.folio_head2.folio_no]
    assert p["contact"]["city"] == "Pune"


def test_change_request_lands_in_the_office_queue(world: World):
    me = world.me()
    r = me.post("/api/me/profile/change-request", json={"topic": "address", "details": "We moved to 4 Lake View, Pune 411001"})
    assert r.status_code == 201, r.text
    made = r.json()
    assert made["kind"] == "update_details" and made["topic"] == "Address" and made["status"] == "open"
    queue = world.office().get("/api/crm/requests").json()
    rows = queue if isinstance(queue, list) else queue.get("requests") or queue.get("items") or []
    assert any(x["id"] == made["id"] and x["client_id"] == world.head.id for x in rows)
    # the same change twice is refused; the profile shows the one waiting
    assert me.post("/api/me/profile/change-request", json={"topic": "address", "details": "again please"}).status_code == 409
    assert [x["id"] for x in me.get("/api/me/profile").json()["pending_changes"]] == [made["id"]]
    # for a family member, and never for someone outside the family
    ok = me.post("/api/me/profile/change-request", json={"topic": "nominee", "details": "Add our son", "client_id": world.spouse.id})
    assert ok.status_code == 201 and ok.json()["client_id"] == world.spouse.id
    bad = me.post("/api/me/profile/change-request", json={"topic": "nominee", "details": "Add", "client_id": world.stranger.id})
    assert bad.status_code == 404
    assert me.post("/api/me/profile/change-request", json={"topic": "salary", "details": "x y z"}).status_code == 422
    rows = world.db.scalars(select(ServiceRequest).where(ServiceRequest.firm_id == world.firm.id)).all()
    assert {(x.client_id, x.topic, x.channel) for x in rows} == {(world.head.id, "Address", "investor"),
                                                                 (world.spouse.id, "Nominee", "investor")}


# ---------------------------------------------------------------- investor mail for premiums and deposits

def _alert(world: World, kind: str, key: str, title: str, payload: dict | None = None) -> Alert:
    a = Alert(firm_id=world.firm.id, client_id=world.head.id, kind=kind, severity="info", dedupe_key=f"{kind}:{key}",
              title=title, detail="Details.", state="open", payload=payload, first_seen_at=datetime.now(UTC))
    world.db.add(a)
    world.db.flush()
    return a


def _mails_to(db: Session, address: str) -> list[MailOutbox]:
    return list(db.scalars(select(MailOutbox).where(func.lower(MailOutbox.to_address) == address.lower())
                           .order_by(MailOutbox.id)))


def test_premiums_and_maturities_are_mailed_to_the_investor_once(world: World):
    assert {"premium_due", "holding_maturity"} <= set(alerts_engine.INVESTOR_MAIL_KINDS)
    premium = _alert(world, "premium_due", "p1", "Premium due on 10 Jan 2027: Term plan")
    maturity = _alert(world, "holding_maturity", "m1", "Matures on 20 Jan 2027: Bank FD", {"what": "maturity"})
    # SIP bounces still wait for the firm's switch
    bounce = _alert(world, "sip_bounce", "b1", "SIP bounced")
    assert alerts_engine.mail_investors(world.db, world.firm.id)["mailed"] == 2
    assert premium.investor_mailed_at and maturity.investor_mailed_at and bounce.investor_mailed_at is None
    subjects = [m.subject for m in _mails_to(world.db, world.head.email)]
    assert "Your insurance premium is due soon" in subjects and "Your deposit or policy is maturing soon" in subjects
    assert alerts_engine.mail_investors(world.db, world.firm.id)["mailed"] == 0


def test_no_mail_after_the_investor_said_no_to_messages(world: World):
    now = datetime.now(UTC)
    notice = consent_service.current_notice(world.db, world.firm)
    world.db.add(Consent(firm_id=world.firm.id, subject_type="client", client_id=world.head.id, notice_id=notice.id,
                         notice_version=str(notice.version),
                         purpose="communications", given_at=now - timedelta(days=2), withdrawn_at=now - timedelta(days=1),
                         channel="web"))
    world.db.flush()
    a = _alert(world, "premium_due", "p2", "Premium due on 10 Jan 2027: Health plan")
    assert alerts_engine.mail_investors(world.db, world.firm.id)["mailed"] == 0
    assert a.investor_mailed_at is None and _mails_to(world.db, world.head.email) == []


def test_mail_switch_is_honoured_where_a_rule_has_one():
    assert alerts_engine.mails_investor({"enabled": True, "params": {"days": 15}}) is True
    assert alerts_engine.mails_investor({"enabled": False, "params": {"days": 15}}) is False
    assert alerts_engine.mails_investor({"enabled": True, "params": {"mail_investor": False}}) is False
    assert alerts_engine.mails_investor({"enabled": True, "params": {"mail_investor": True}}) is True
    assert alerts_engine.mails_investor(None) is False
