"""Alerts: the engine, its providers, the morning email, investor mail and the API.

Most tests run on a firm of their own made here (deleted again at the end, which removes every row
under it). The API tests use the seeded demo firm and remove the alerts and settings they add."""

from __future__ import annotations

import html
import secrets
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import delete, func, select

from app.config import settings
from app.db import SessionLocal
from app.jobs import registry
from app.jobs.registry import JobContext
from app.model_parts.alerts import Alert, AlertPref, AlertRule
from app.model_parts.inbound_mail import InboundSettings
from app.model_parts.investor_master import FolioNominee, SipEvent
from app.model_parts.mail import MailOutbox
from app.model_parts.rta_credentials import MailbackRequest
from app.models import Amc, Arn, Client, Firm, Folio, RtaUpload, Scheme, Sip, Transaction, User
from app.services.alerts import engine

TODAY = engine.today_ist()


# ---------------------------------------------------------------- a firm of our own

class World:
    def __init__(self, firm_id: int, partner_id: int, staff_id: int, a: int, b: int, folio_a: int, folio_b: int,
                 scheme_id: int, arn_id: int):
        self.firm_id, self.partner_id, self.staff_id = firm_id, partner_id, staff_id
        self.a, self.b, self.folio_a, self.folio_b = a, b, folio_a, folio_b
        self.scheme_id, self.arn_id = scheme_id, arn_id


@pytest.fixture
def world():
    tag = secrets.token_hex(4)
    with SessionLocal() as db:
        scheme = db.scalar(select(Scheme).where(Scheme.nav.is_not(None), Scheme.is_elss.is_(False),
                                                Scheme.is_closed_ended.is_(False)).order_by(Scheme.id).limit(1))
        firm = Firm(name=f"Alert Test {tag}", slug=f"alert-test-{tag}", contact_email="office@example.test")
        db.add(firm)
        db.flush()
        arn = Arn(firm_id=firm.id, code=f"ARN-9{tag[:5].translate(str.maketrans('abcdef', '123456'))}",
                  holder_name="Alert Test", valid_till=TODAY + timedelta(days=900), is_primary=True)
        db.add(arn)
        partner = User(firm_id=firm.id, email=f"alerts-partner-{tag}@example.test", name="Priya Partner",
                       password_hash="x", role="partner")
        staff = User(firm_id=firm.id, email=f"alerts-staff-{tag}@example.test", name="Sam Staff",
                     password_hash="x", role="staff")
        db.add_all([partner, staff])
        db.flush()
        a = Client(firm_id=firm.id, arn_id=arn.id, name="Asha Rao", email=f"asha-{tag}@example.test", kyc_status="verified")
        b = Client(firm_id=firm.id, arn_id=arn.id, name="Bina Shah", email=f"bina-{tag}@example.test", kyc_status="verified")
        db.add_all([a, b])
        db.flush()
        fa = Folio(client_id=a.id, amc_id=scheme.amc_id, arn_id=arn.id, folio_no=f"A{tag}")
        fb = Folio(client_id=b.id, amc_id=scheme.amc_id, arn_id=arn.id, folio_no=f"B{tag}")
        db.add_all([fa, fb])
        # fresh registrar files, so the stale-data rule is quiet unless a test says otherwise
        for rta in ("CAMS", "KFINTECH"):
            db.add(RtaUpload(firm_id=firm.id, rta=rta, filename=f"{rta}.dbf", status="processed",
                             uploaded_at=datetime.now(UTC) - timedelta(days=1)))
        db.commit()
        w = World(firm.id, partner.id, staff.id, a.id, b.id, fa.id, fb.id, scheme.id, arn.id)
    yield w
    with SessionLocal() as db:
        db.execute(delete(Firm).where(Firm.id == w.firm_id))
        db.commit()


def run(firm_id: int, today: date | None = None, digest: bool = False) -> dict:
    """One alerts.run job, as the worker would run it."""
    with SessionLocal() as db:
        payload = {"digest": digest, **({"date": today.isoformat()} if today else {})}
        ctx = JobContext(job_id=0, kind="alerts.run", firm_id=firm_id, payload=payload, attempt=1, db=db)
        result = registry.get("alerts.run").fn(ctx)
        db.commit()
        return result


def alerts(firm_id: int, kind: str | None = None) -> list[Alert]:
    with SessionLocal() as db:
        q = select(Alert).where(Alert.firm_id == firm_id)
        if kind:
            q = q.where(Alert.kind == kind)
        return list(db.scalars(q.order_by(Alert.id)))


def add_sip(db, w: World, client_id: int, folio_id: int, start: date, **kw) -> Sip:
    sip = Sip(firm_id=w.firm_id, client_id=client_id, folio_id=folio_id, scheme_id=w.scheme_id, kind="SIP",
              amount=Decimal(5000), frequency=kw.pop("frequency", "Monthly"), day=start.day, start_date=start,
              status=kw.pop("status", "active"), **kw)
    db.add(sip)
    db.flush()
    return sip


def add_txn(db, w: World, client_id: int, folio_id: int, when: date, kind: str = "sip", scheme_id: int | None = None,
            amount: int = 5000, upload_id: int | None = None) -> None:
    db.add(Transaction(firm_id=w.firm_id, client_id=client_id, folio_id=folio_id, scheme_id=scheme_id or w.scheme_id,
                       date=when, type=kind, amount=Decimal(amount), units=Decimal(amount) / 100, nav=Decimal(100),
                       source="rta" if upload_id else "manual", upload_id=upload_id))


def set_rule(firm_id: int, kind: str, enabled: bool = True, **params) -> None:
    with SessionLocal() as db:
        row = db.scalar(select(AlertRule).where(AlertRule.firm_id == firm_id, AlertRule.kind == kind))
        if row is None:
            row = AlertRule(firm_id=firm_id, kind=kind)
            db.add(row)
        row.enabled, row.params = enabled, params
        db.commit()


# ---------------------------------------------------------------- acceptance

def test_bounce_event_yields_exactly_one_open_alert_after_two_runs(world):
    with SessionLocal() as db:
        sip = add_sip(db, world, world.a, world.folio_a, TODAY - timedelta(days=200))
        add_txn(db, world, world.a, world.folio_a, TODAY - timedelta(days=5))
        db.add(SipEvent(firm_id=world.firm_id, sip_id=sip.id, client_id=world.a, kind="bounce",
                        event_date=TODAY - timedelta(days=2), reason="Insufficient funds", amount=Decimal(5000),
                        rta="CAMS", folio_no="A1", event_ref=f"test-bounce-{sip.id}"))
        db.commit()
    first = run(world.firm_id)
    second = run(world.firm_id)
    rows = alerts(world.firm_id, "sip_bounce")
    assert len(rows) == 1
    assert rows[0].state == "open" and rows[0].client_id == world.a and rows[0].severity == "warning"
    assert "bounced" in rows[0].title and "Insufficient funds" in rows[0].detail
    assert first["opened"] >= 1 and second["by_kind"]["sip_bounce"] == 1
    assert second["opened"] == 0  # found again, not added again
    # still one after the office closes it and the job runs again
    with SessionLocal() as db:
        db.get(Alert, rows[0].id).state = "done"
        db.commit()
    run(world.firm_id)
    rows = alerts(world.firm_id, "sip_bounce")
    assert len(rows) == 1 and rows[0].state == "done"


def test_monthly_sip_with_no_instalment_for_45_days_raises_missed_sip(world):
    with SessionLocal() as db:
        late = add_sip(db, world, world.a, world.folio_a, TODAY - timedelta(days=300))
        add_txn(db, world, world.a, world.folio_a, TODAY - timedelta(days=45))
        on_time = add_sip(db, world, world.b, world.folio_b, TODAY - timedelta(days=300))
        add_txn(db, world, world.b, world.folio_b, TODAY - timedelta(days=12))
        db.commit()
        late_id, on_time_id = late.id, on_time.id
    run(world.firm_id)
    rows = alerts(world.firm_id, "sip_missed")
    assert [r.payload["sip_id"] for r in rows] == [late_id]
    assert rows[0].state == "open" and rows[0].client_id == world.a and rows[0].payload["days"] == 45
    assert on_time_id not in [r.payload["sip_id"] for r in rows]
    # the instalment arrives: the alert closes itself
    with SessionLocal() as db:
        add_txn(db, world, world.a, world.folio_a, TODAY - timedelta(days=1))
        db.commit()
    run(world.firm_id)
    rows = alerts(world.firm_id, "sip_missed")
    assert len(rows) == 1 and rows[0].state == "done" and rows[0].resolution == "auto"


def test_cams_file_8_days_old_with_threshold_7_raises_stale_alert(world):
    with SessionLocal() as db:
        db.execute(delete(RtaUpload).where(RtaUpload.firm_id == world.firm_id, RtaUpload.rta == "CAMS"))
        db.add(RtaUpload(firm_id=world.firm_id, rta="CAMS", filename="cams.dbf", status="processed",
                         uploaded_at=datetime.now(UTC) - timedelta(days=8, hours=1)))
        db.commit()
    set_rule(world.firm_id, "stale_rta", True, days=7)
    run(world.firm_id)
    rows = alerts(world.firm_id, "stale_rta")
    assert len(rows) == 1 and rows[0].dedupe_key == "stale_rta:CAMS" and rows[0].state == "open"
    assert rows[0].title == "No CAMS file for 8 days" and rows[0].payload["threshold_days"] == 7
    # a firm that allows ten days is not warned; the alert closes itself
    set_rule(world.firm_id, "stale_rta", True, days=10)
    run(world.firm_id)
    rows = alerts(world.firm_id, "stale_rta")
    assert len(rows) == 1 and rows[0].state == "done" and rows[0].resolution == "auto"
    # a rule switched off finds nothing
    set_rule(world.firm_id, "stale_rta", False, days=1)
    assert "stale_rta" not in run(world.firm_id)["by_kind"]


def test_snoozed_alert_reappears_after_the_snooze_date(world):
    with SessionLocal() as db:
        sip = add_sip(db, world, world.a, world.folio_a, TODAY - timedelta(days=100))
        add_txn(db, world, world.a, world.folio_a, TODAY - timedelta(days=3))
        db.add(SipEvent(firm_id=world.firm_id, sip_id=sip.id, client_id=world.a, kind="rejected",
                        event_date=TODAY - timedelta(days=1), rta="KFINTECH", event_ref=f"test-reject-{sip.id}"))
        db.commit()
    run(world.firm_id)
    (alert,) = alerts(world.firm_id, "sip_bounce")
    with SessionLocal() as db:
        a = db.get(Alert, alert.id)
        a.state, a.snoozed_until = "snoozed", TODAY + timedelta(days=3)
        db.commit()
        open_ids = set(db.scalars(select(Alert.id).where(Alert.firm_id == world.firm_id, engine.is_open(TODAY))))
        assert alert.id not in open_ids
        # from the snooze date on, the lists show it as open even before the run
        later = TODAY + timedelta(days=3)
        assert alert.id in set(db.scalars(select(Alert.id).where(Alert.firm_id == world.firm_id, engine.is_open(later))))
        assert engine.effective_state(db.get(Alert, alert.id), later) == "open"
    run(world.firm_id, today=TODAY + timedelta(days=1))
    assert alerts(world.firm_id, "sip_bounce")[0].state == "snoozed"
    run(world.firm_id, today=TODAY + timedelta(days=3))
    (alert,) = alerts(world.firm_id, "sip_bounce")
    assert alert.state == "open" and alert.snoozed_until is None


def test_digest_lists_the_open_alerts_once_a_day_by_preference(world):
    with SessionLocal() as db:
        sip = add_sip(db, world, world.a, world.folio_a, TODAY - timedelta(days=300))
        add_txn(db, world, world.a, world.folio_a, TODAY - timedelta(days=60))
        db.add(SipEvent(firm_id=world.firm_id, sip_id=sip.id, client_id=world.a, kind="bounce",
                        event_date=TODAY - timedelta(days=1), rta="CAMS", event_ref=f"test-digest-{sip.id}"))
        arn = db.get(Arn, world.arn_id)
        arn.valid_till = TODAY + timedelta(days=5)
        # one closed alert, which the email must leave out
        db.add(Alert(firm_id=world.firm_id, kind="sip_ending", dedupe_key="sip_ending:closed", title="Closed one",
                     state="done", severity="info"))
        db.commit()
    result = run(world.firm_id, digest=True)
    assert result["digest"]["sent"] == 2
    with SessionLocal() as db:
        open_titles = list(db.scalars(select(Alert.title).where(Alert.firm_id == world.firm_id, Alert.state == "open")))
        mails = db.scalars(select(MailOutbox).where(MailOutbox.firm_id == world.firm_id).order_by(MailOutbox.id)).all()
        to = sorted(m.to_address for m in mails)
        partner_email = db.get(User, world.partner_id).email
    assert len(open_titles) >= 3  # the bounce, the missed SIP, the ARN
    assert to == sorted([partner_email, partner_email.replace("partner", "staff")])
    digest = mails[0]
    assert digest.category == "transactional" and f"{len(open_titles)} alerts" in digest.subject
    assert "urgent" in digest.subject  # the ARN 5 days from expiry
    for title in open_titles:
        assert title in digest.text and html.escape(title) in digest.html
    assert "Closed one" not in digest.text and "/alerts" in digest.text
    # once a day
    assert run(world.firm_id, digest=True)["digest"]["already_sent"] == 2
    # tomorrow: the staff member who chose "off" gets none, "mine" gets only what is theirs (nothing)
    with SessionLocal() as db:
        db.get(AlertPref, world.staff_id).digest = "off"
        db.get(AlertPref, world.partner_id).digest = "mine"
        db.commit()
        out = engine.send_digests(db, world.firm_id, today=TODAY + timedelta(days=1))
        db.commit()
    assert out["sent"] == 0 and out["switched_off"] == 1 and out["nothing_open"] == 1
    with SessionLocal() as db:
        a = db.scalar(select(Alert).where(Alert.firm_id == world.firm_id, Alert.kind == "sip_bounce"))
        a.assignee_id = world.partner_id
        db.commit()
        out = engine.send_digests(db, world.firm_id, today=TODAY + timedelta(days=1))
        db.commit()
        mail = db.scalars(select(MailOutbox).where(MailOutbox.firm_id == world.firm_id).order_by(MailOutbox.id.desc())).first()
    assert out["sent"] == 1 and "1 alert to look at" in mail.subject and a.title in mail.text


# ---------------------------------------------------------------- more rules

def test_investor_mail_is_off_by_default_and_sent_once_when_on(world):
    with SessionLocal() as db:
        sip = add_sip(db, world, world.a, world.folio_a, TODAY - timedelta(days=100))
        add_txn(db, world, world.a, world.folio_a, TODAY - timedelta(days=3))
        db.add(SipEvent(firm_id=world.firm_id, sip_id=sip.id, client_id=world.a, kind="bounce",
                        event_date=TODAY - timedelta(days=1), rta="CAMS", event_ref=f"test-mail-{sip.id}"))
        db.commit()
    assert run(world.firm_id)["investor_mail"]["mailed"] == 0
    set_rule(world.firm_id, "sip_bounce", True, mail_investor=True)
    assert run(world.firm_id)["investor_mail"]["mailed"] == 1
    assert run(world.firm_id)["investor_mail"]["mailed"] == 0
    with SessionLocal() as db:
        mail = db.scalar(select(MailOutbox).where(MailOutbox.firm_id == world.firm_id))
        client_email = db.get(Client, world.a).email
    assert mail.to_address == client_email and "did not go through" in mail.subject


def test_arn_warnings_move_through_their_marks(world):
    with SessionLocal() as db:
        db.get(Arn, world.arn_id).valid_till = TODAY + timedelta(days=45)
        db.commit()
    run(world.firm_id)
    (first,) = alerts(world.firm_id, "arn_expiry")
    assert first.severity == "info" and first.payload["mark"] == 60 and first.arn_id == world.arn_id
    with SessionLocal() as db:
        db.get(Arn, world.arn_id).valid_till = TODAY + timedelta(days=20)
        db.commit()
    run(world.firm_id)
    rows = alerts(world.firm_id, "arn_expiry")
    assert [(r.payload["mark"], r.state) for r in rows] == [(60, "done"), (30, "open")]
    assert rows[1].severity == "warning"
    with SessionLocal() as db:  # renewed: nothing left open
        db.get(Arn, world.arn_id).valid_till = TODAY + timedelta(days=1000)
        db.commit()
    run(world.firm_id)
    assert all(r.state == "done" for r in alerts(world.firm_id, "arn_expiry"))


def test_minor_turning_18_and_kyc_missing(world):
    with SessionLocal() as db:
        c = db.get(Client, world.b)
        c.dob = engine_add_years(TODAY + timedelta(days=20), -18)  # turns 18 in 20 days
        db.get(Client, world.a).kyc_status = "pending"
        db.commit()
    run(world.firm_id)
    minor = alerts(world.firm_id, "minor_major")
    assert len(minor) == 1 and minor[0].client_id == world.b and "18" in minor[0].title
    kyc = alerts(world.firm_id, "kyc_nominee")
    assert [(k.client_id, k.title) for k in kyc] == [(world.a, "KYC not verified")]
    with SessionLocal() as db:
        db.get(Client, world.a).kyc_status = "verified"
        db.commit()
    run(world.firm_id)
    assert alerts(world.firm_id, "kyc_nominee")[0].state == "done"


def test_elss_lockin_and_closed_ended_maturity(world):
    with SessionLocal() as db:
        amc = db.scalar(select(Amc).limit(1))
        top = db.scalar(select(func.max(Scheme.amfi_code))) or 0
        elss = Scheme(amfi_code=top + 1, amc_id=amc.id, name="Test ELSS Tax Saver", category="Equity", is_elss=True,
                      nav=Decimal(100), nav_date=TODAY)
        fmp = Scheme(amfi_code=top + 2, amc_id=amc.id, name="Test Fixed Maturity Plan", category="Debt",
                     is_closed_ended=True, maturity_date=TODAY + timedelta(days=12), nav=Decimal(11), nav_date=TODAY)
        db.add_all([elss, fmp])
        db.flush()
        three_years_ago = engine_add_years(TODAY + timedelta(days=10), -3)
        add_txn(db, world, world.a, world.folio_a, three_years_ago, "purchase", elss.id, 20000)
        add_txn(db, world, world.b, world.folio_b, TODAY - timedelta(days=400), "purchase", fmp.id, 50000)
        db.commit()
        ids = (elss.id, fmp.id)
    try:
        run(world.firm_id)
        (lock,) = alerts(world.firm_id, "elss_lockin")
        assert lock.client_id == world.a and lock.due_on == TODAY + timedelta(days=10) and "₹20,000" in lock.detail
        (mat,) = alerts(world.firm_id, "maturity")
        assert mat.client_id == world.b and mat.due_on == TODAY + timedelta(days=12) and "Fixed Maturity" in mat.title
    finally:
        with SessionLocal() as db:
            db.execute(delete(Firm).where(Firm.id == world.firm_id))  # the transactions first
            db.execute(delete(Scheme).where(Scheme.id.in_(ids)))
            db.commit()


def engine_add_years(day: date, years: int) -> date:
    from app.services.alerts.providers.maturity import add_years

    return add_years(day, years)


def test_a_failing_provider_leaves_the_rest_running(world, monkeypatch):
    from app.services.alerts.providers import sips

    def broken(ctx):
        raise RuntimeError("boom")
        yield  # pragma: no cover

    monkeypatch.setattr(sips, "check", broken)
    with SessionLocal() as db:
        db.get(Arn, world.arn_id).valid_till = TODAY + timedelta(days=5)
        db.commit()
    result = run(world.firm_id)
    assert result["failures"] and result["failures"][0]["provider"] == "sips"
    assert alerts(world.firm_id, "arn_expiry")


def set_uploads(firm_id: int, age: timedelta) -> None:
    with SessionLocal() as db:
        for u in db.scalars(select(RtaUpload).where(RtaUpload.firm_id == firm_id)):
            u.uploaded_at = datetime.now(UTC) - age
        db.commit()


def test_missed_sip_is_measured_to_the_registrar_data_date(world):
    set_uploads(world.firm_id, timedelta(days=20))  # no registrar file for 20 days
    with SessionLocal() as db:
        add_sip(db, world, world.a, world.folio_a, TODAY - timedelta(days=300))
        add_txn(db, world, world.a, world.folio_a, TODAY - timedelta(days=45))
        db.commit()
    result = run(world.firm_id)
    assert "sip_missed" not in result["by_kind"]  # 25 days behind the data: within a month and the grace days
    assert alerts(world.firm_id, "stale_rta")  # the lag shows as stale data instead
    set_uploads(world.firm_id, timedelta(days=1))  # fresh files and still no instalment: missed
    run(world.firm_id)
    (missed,) = alerts(world.firm_id, "sip_missed")
    assert missed.state == "open" and missed.payload["days"] == 45 and missed.payload["data_as_of"]


def test_date_based_alerts_close_once_their_date_has_passed(world):
    with SessionLocal() as db:
        amc = db.scalar(select(Amc).limit(1))
        top = db.scalar(select(func.max(Scheme.amfi_code))) or 0
        elss = Scheme(amfi_code=top + 1, amc_id=amc.id, name="Test ELSS Pass", category="Equity", is_elss=True,
                      nav=Decimal(100), nav_date=TODAY)
        db.add(elss)
        db.flush()
        add_txn(db, world, world.a, world.folio_a, engine_add_years(TODAY + timedelta(days=10), -3), "purchase",
                elss.id, 20000)
        sip = add_sip(db, world, world.b, world.folio_b, TODAY - timedelta(days=300), end_date=TODAY + timedelta(days=20))
        add_txn(db, world, world.b, world.folio_b, TODAY - timedelta(days=3))
        db.commit()
        elss_id, sip_id = elss.id, sip.id
    try:
        run(world.firm_id)
        assert [a.state for a in alerts(world.firm_id, "elss_lockin")] == ["open"]
        (ending,) = alerts(world.firm_id, "sip_ending")
        assert ending.state == "open" and ending.payload["sip_id"] == sip_id
        set_uploads(world.firm_id, timedelta(days=0))
        run(world.firm_id, today=TODAY + timedelta(days=60))
        rows = alerts(world.firm_id, "elss_lockin") + alerts(world.firm_id, "sip_ending")
        assert rows and all(a.state == "done" and a.resolution == "auto" for a in rows)
    finally:
        with SessionLocal() as db:
            db.execute(delete(Firm).where(Firm.id == world.firm_id))
            db.execute(delete(Scheme).where(Scheme.id == elss_id))
            db.commit()


def test_a_rule_switched_off_closes_its_open_alerts(world):
    with SessionLocal() as db:
        db.get(Client, world.a).kyc_status = "pending"
        db.commit()
    run(world.firm_id)
    (kyc,) = alerts(world.firm_id, "kyc_nominee")
    assert kyc.state == "open"
    set_rule(world.firm_id, "kyc_nominee", False)
    assert run(world.firm_id)["switched_off"] == 1
    (kyc,) = alerts(world.firm_id, "kyc_nominee")
    assert kyc.state == "done" and kyc.resolution == "off"
    with SessionLocal() as db:
        assert not db.scalars(select(Alert).where(Alert.firm_id == world.firm_id, engine.is_open(TODAY),
                                                  Alert.kind == "kyc_nominee")).all()
    set_rule(world.firm_id, "kyc_nominee", True)  # on again, still pending: the same row opens again
    run(world.firm_id)
    (again,) = alerts(world.firm_id, "kyc_nominee")
    assert again.id == kyc.id and again.state == "open" and again.resolution is None


def test_switching_a_rule_off_in_settings_closes_its_alerts_at_once(partner, demo):
    with SessionLocal() as db:
        before = db.scalar(select(AlertRule.enabled).where(AlertRule.firm_id == demo["firm_id"],
                                                           AlertRule.kind == "kyc_nominee"))
    aid = make(demo["firm_id"], "kyc_nominee", demo["other"], "KYC not verified (rule going off)")
    try:
        r = partner.put("/api/alerts/settings/rules/kyc_nominee", json={"enabled": False})
        assert r.status_code == 200, r.text
        with SessionLocal() as db:
            a = db.get(Alert, aid)
            assert a.state == "done" and a.resolution == "off"
    finally:
        if before is not None:  # a row the demo firm had: put it back (a new one goes with the fixture)
            set_rule(demo["firm_id"], "kyc_nominee", before)


def test_nominee_check_covers_only_registrars_whose_master_came_in(world):
    with SessionLocal() as db:
        cams_up = db.scalar(select(RtaUpload.id).where(RtaUpload.firm_id == world.firm_id, RtaUpload.rta == "CAMS"))
        kfin_up = db.scalar(select(RtaUpload.id).where(RtaUpload.firm_id == world.firm_id, RtaUpload.rta == "KFINTECH"))
        base = db.get(Scheme, world.scheme_id)
        firsts = select(func.min(Scheme.id)).where(Scheme.amc_id != base.amc_id, Scheme.is_elss.is_(False),
                                                   Scheme.is_closed_ended.is_(False)).group_by(Scheme.amc_id)
        same_rta, other_rta = db.scalars(select(Scheme).where(Scheme.id.in_(firsts)).order_by(Scheme.id).limit(2)).all()
        fc = Folio(client_id=world.a, amc_id=same_rta.amc_id, arn_id=world.arn_id, folio_no=f"C{world.firm_id}")
        fk = Folio(client_id=world.b, amc_id=other_rta.amc_id, arn_id=world.arn_id, folio_no=f"K{world.firm_id}")
        db.add_all([fc, fk])
        db.flush()
        # the firm's files show the registrars: the world's AMC and the second are CAMS, the third KFintech
        add_txn(db, world, world.a, world.folio_a, TODAY - timedelta(days=5), "purchase", upload_id=cams_up)
        add_txn(db, world, world.a, fc.id, TODAY - timedelta(days=5), "purchase", same_rta.id, upload_id=cams_up)
        add_txn(db, world, world.b, fk.id, TODAY - timedelta(days=5), "purchase", other_rta.id, upload_id=kfin_up)
        # a CAMS investor master named a nominee on folio A only
        db.add(FolioNominee(firm_id=world.firm_id, client_id=world.a, folio_id=world.folio_a,
                            folio_no=db.get(Folio, world.folio_a).folio_no, position=1, name="Ravi Rao", source="rta"))
        db.commit()
        fb_no, fc_no, fk_no = db.get(Folio, world.folio_b).folio_no, fc.folio_no, fk.folio_no
    run(world.firm_id)
    flagged = {f for a in alerts(world.firm_id, "kyc_nominee") for f in a.payload["folios"]}
    assert fb_no in flagged and fc_no in flagged  # CAMS folios with no nominee
    assert fk_no not in flagged  # KFintech's master was never loaded


def test_mailback_overdue_and_inbound_errors(world):
    with SessionLocal() as db:
        db.add(MailbackRequest(firm_id=world.firm_id, rta="CAMS", report="WBR2", period_from=TODAY - timedelta(days=7),
                               period_to=TODAY, mode="mock", status="overdue", dedupe_key=f"alerts-test-{world.firm_id}"))
        db.add(InboundSettings(firm_id=world.firm_id, imap_enabled=True, imap_host="imap.example.test",
                               imap_last_error="Login failed", imap_last_polled_at=datetime.now(UTC)))
        db.commit()
    run(world.firm_id)
    (mb,) = alerts(world.firm_id, "mailback_overdue")
    assert mb.state == "open" and mb.payload["count"] == 1 and "CAMS WBR2" in mb.detail
    (inbound,) = alerts(world.firm_id, "inbound_errors")
    assert inbound.state == "open" and "Login failed" in inbound.detail and inbound.payload["last_polled_at"]
    with SessionLocal() as db:  # the next poll works and the file arrives: both close
        db.get(InboundSettings, world.firm_id).imap_last_error = None
        db.add(MailbackRequest(firm_id=world.firm_id, rta="CAMS", report="WBR2", period_from=TODAY - timedelta(days=7),
                               period_to=TODAY, mode="mock", status="arrived",
                               requested_at=datetime.now(UTC) + timedelta(seconds=1),
                               dedupe_key=f"alerts-test-{world.firm_id}-2"))
        db.commit()
    run(world.firm_id)
    assert alerts(world.firm_id, "inbound_errors")[0].state == "done"
    assert alerts(world.firm_id, "mailback_overdue")[0].state == "done"


# ---------------------------------------------------------------- API

@pytest.fixture
def demo():
    """The demo firm's ids, and clean-up of the alerts and settings a test adds to it."""
    with SessionLocal() as db:
        investor = db.scalar(select(User).where(User.email == settings.seed_client_email))
        me = db.get(Client, investor.client_id)
        other = db.scalar(select(Client).where(Client.firm_id == investor.firm_id,
                                               (Client.family_id != me.family_id) | Client.family_id.is_(None)).limit(1))
        partner = db.scalar(select(User).where(User.email == settings.seed_partner_email))
        last = db.scalar(select(func.max(Alert.id))) or 0
        pref = db.get(AlertPref, partner.id)
        pref_before = (pref.digest, pref.last_digest_on) if pref else None
        rules_before = {r.kind for r in db.scalars(select(AlertRule).where(AlertRule.firm_id == investor.firm_id))}
    info = {"firm_id": investor.firm_id, "me": me.id, "other": other.id, "partner_id": partner.id}
    yield info
    with SessionLocal() as db:
        db.execute(delete(Alert).where(Alert.id > last))
        db.execute(delete(AlertRule).where(AlertRule.firm_id == investor.firm_id, AlertRule.kind.not_in(rules_before or {"-"})))
        if pref_before is None:
            db.execute(delete(AlertPref).where(AlertPref.user_id == partner.id))
        else:
            p = db.get(AlertPref, partner.id)
            p.digest, p.last_digest_on = pref_before
        db.commit()


def make(firm_id: int | None, kind: str, client_id: int | None, title: str, severity: str = "warning") -> int:
    with SessionLocal() as db:
        a = Alert(firm_id=firm_id, kind=kind, client_id=client_id, title=title, severity=severity, state="open",
                  dedupe_key=f"{kind}:test:{secrets.token_hex(6)}", detail="Test detail", payload={"internal": "x"})
        db.add(a)
        db.commit()
        return a.id


def test_investors_see_only_their_own_alerts(investor, partner, demo):
    mine = make(demo["firm_id"], "sip_bounce", demo["me"], "Mine: SIP instalment bounced")
    theirs = make(demo["firm_id"], "sip_bounce", demo["other"], "Someone else's bounce")
    internal = make(demo["firm_id"], "kyc_nominee", demo["me"], "KYC not verified (office only)")
    r = investor.get("/api/alerts/mine")
    assert r.status_code == 200, r.text
    ids = {a["id"] for a in r.json()["items"]}
    assert mine in ids and theirs not in ids and internal not in ids
    row = next(a for a in r.json()["items"] if a["id"] == mine)
    assert "payload" not in row and "assignee" not in row
    count = investor.get("/api/alerts/count").json()
    assert all(a["id"] != theirs for a in count["latest"]) and count["open"] >= 1
    # investors cannot use the office's list or act on alerts
    assert investor.get("/api/alerts").status_code == 403
    assert investor.post(f"/api/alerts/{mine}/done").status_code == 403
    # the office sees both
    office = {a["id"] for a in partner.get("/api/alerts", params={"state": "all", "limit": 500}).json()["items"]}
    assert {mine, theirs, internal} <= office
    # once done, the investor no longer sees it
    assert partner.post(f"/api/alerts/{mine}/done").status_code == 200
    assert mine not in {a["id"] for a in investor.get("/api/alerts/mine").json()["items"]}


def test_office_actions_and_tenancy(partner, owner, demo, world):
    aid = make(demo["firm_id"], "sip_ending", demo["other"], "SIP ends soon: test")
    r = partner.post(f"/api/alerts/{aid}/snooze", json={"days": 3})
    assert r.status_code == 200 and r.json()["state"] == "snoozed"
    assert r.json()["snoozed_until"] == (TODAY + timedelta(days=3)).isoformat()
    listed = partner.get("/api/alerts", params={"state": "open", "limit": 500}).json()
    assert aid not in {a["id"] for a in listed["items"]}
    assert aid in {a["id"] for a in partner.get("/api/alerts", params={"state": "snoozed"}).json()["items"]}
    assert partner.post(f"/api/alerts/{aid}/snooze", json={"days": 0}).status_code == 400
    assert partner.post(f"/api/alerts/{aid}/assign", json={"user_id": demo["partner_id"]}).json()["assignee_id"] == demo["partner_id"]
    assert aid in {a["id"] for a in partner.get("/api/alerts", params={"state": "all", "assignee": "me"}).json()["items"]}
    assert partner.post(f"/api/alerts/{aid}/assign", json={"user_id": world.staff_id}).status_code == 400  # another firm
    assert partner.post(f"/api/alerts/{aid}/done").json()["state"] == "done"
    assert partner.post(f"/api/alerts/{aid}/reopen").json()["state"] == "open"
    assert partner.post("/api/alerts/bulk", json={"ids": [aid], "action": "done"}).json() == {"changed": 1}
    # another firm's alert is not found
    foreign = make(world.firm_id, "sip_ending", world.a, "Another firm's")
    assert partner.post(f"/api/alerts/{foreign}/done").status_code == 404
    assert partner.post("/api/alerts/bulk", json={"ids": [foreign], "action": "done"}).status_code == 404
    assert foreign not in {a["id"] for a in partner.get("/api/alerts", params={"state": "all", "limit": 500}).json()["items"]}
    # the platform owner's alerts are the owner's alone
    platform = make(None, "platform_dead_jobs", None, "Jobs gave up (test)", "critical")
    assert partner.post(f"/api/alerts/{platform}/done").status_code == 404
    assert partner.get("/api/alerts/platform").status_code == 403
    r = owner.get("/api/alerts/platform")
    assert r.status_code == 200 and platform in {a["id"] for a in r.json()["items"]}
    assert owner.get("/api/alerts/count").json()["open"] >= 1
    assert owner.post(f"/api/alerts/{platform}/done").json()["state"] == "done"
    assert owner.post(f"/api/alerts/{aid}/done").status_code == 404
    with SessionLocal() as db:
        db.execute(delete(Alert).where(Alert.id == platform))
        db.commit()


def test_rule_settings_and_digest_choice(partner, demo):
    r = partner.get("/api/alerts/settings")
    assert r.status_code == 200
    rules = {x["kind"]: x for x in r.json()["rules"]}
    assert {"sip_bounce", "sip_missed", "stale_rta", "arn_expiry", "elss_lockin", "maturity", "minor_major",
            "kyc_nominee", "nav_stale"} <= set(rules)
    assert rules["sip_bounce"]["params"]["mail_investor"] is False and rules["stale_rta"]["params"]["days"] == 7
    assert partner.put("/api/alerts/settings/rules/stale_rta", json={"params": {"days": 0}}).status_code == 400
    assert partner.put("/api/alerts/settings/rules/stale_rta", json={"params": {"nope": 1}}).status_code == 400
    assert partner.put("/api/alerts/settings/rules/arn_expiry", json={"params": {"last_days": 90}}).status_code == 400
    assert partner.put("/api/alerts/settings/rules/nope", json={"enabled": False}).status_code == 404
    r = partner.put("/api/alerts/settings/rules/stale_rta", json={"enabled": False, "params": {"days": 10}})
    assert r.status_code == 200 and r.json()["enabled"] is False and r.json()["params"]["days"] == 10
    assert partner.put("/api/alerts/settings/prefs", json={"digest": "weekly"}).status_code == 400
    assert partner.put("/api/alerts/settings/prefs", json={"digest": "mine"}).json() == {"digest": "mine"}
    assert partner.get("/api/alerts/settings").json()["digest"] == "mine"


def test_platform_watchdog_runs(owner):
    r = owner.post("/api/alerts/platform/run")
    assert r.status_code == 200 and r.json()["failures"] == []
