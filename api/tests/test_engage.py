"""Engagement: library, greetings, campaigns, delivery report. Everything made here is removed again.

Sending is queued: the tests run the firm's mail jobs themselves with `drain`. They assume
MAIL_MODE=mock (the local default), where email is recorded as "simulated"."""

from datetime import date

import pytest
from mail_helpers import drain, marks, remove_after
from sqlalchemy import delete, func, select

from app.config import settings
from app.db import SessionLocal
from app.integrations.mail import MockMail, OutgoingEmail, get_mailer, render
from app.models import Campaign, Message, MessageTemplate, User
from app.services.engage import next_occurrence, rupees


def unsubscribed(firm_id: int) -> set[str]:
    """Addresses that opted out of the firm's marketing (someone using the demo by hand may have);
    the mailer suppresses them, so the counts below leave them out."""
    from app.model_parts.mail import MailSuppression

    with SessionLocal() as db:
        return {a.lower() for a in db.scalars(select(MailSuppression.address).where(MailSuppression.firm_id == firm_id))}


def firm_of(email: str) -> int:
    with SessionLocal() as db:
        return db.scalar(select(User.firm_id).where(User.email == email))


@pytest.fixture
def cleanup():
    """Removes the campaigns, templates and messages a test leaves behind."""
    with SessionLocal() as db:
        last_message = db.scalar(select(func.max(Message.id))) or 0
        last_campaign = db.scalar(select(func.max(Campaign.id))) or 0
        last_template = db.scalar(select(func.max(MessageTemplate.id))) or 0
    mail = marks()
    yield
    remove_after(mail)
    with SessionLocal() as db:
        db.execute(delete(Message).where(Message.id > last_message))
        db.execute(delete(Campaign).where(Campaign.id > last_campaign))
        db.execute(delete(MessageTemplate).where(MessageTemplate.id > last_template))
        db.commit()


def test_render_replaces_known_fields_only():
    out = render("Hi {{client_name}} / {{ firm_name }} / {{7*7}} / {client_name.__class__} / {{other}} / {% x %}",
                 {"client_name": "{{firm_name}}", "firm_name": "Demo"})
    assert out == "Hi {{firm_name}} / Demo / {{7*7}} / {client_name.__class__} / {{other}} / {% x %}"
    assert render("<b>{{client_name}}</b>", {"client_name": "A & B"}) == "<b>A & B</b>"


def test_mock_mailer_records_and_never_delivers():
    mail = get_mailer()
    assert isinstance(mail, MockMail) and mail.simulated
    result = mail.send(OutgoingEmail(to="a@example.test", from_="Demo <no-reply@x.test>", subject="s", text="b"))
    assert result.status == "simulated" and len(mail.outbox) == 1


def test_small_helpers():
    assert rupees(1234567) == "₹12,34,567" and rupees(5000) == "₹5,000" and rupees(999) == "₹999"
    assert next_occurrence(date(1980, 2, 29), date(2027, 1, 1)) == date(2027, 2, 28)
    assert next_occurrence(date(1980, 3, 1), date(2027, 3, 2)) == date(2028, 3, 1)


def test_investor_is_kept_out(investor):
    for path in ("/api/engage/articles", "/api/engage/templates", "/api/engage/campaigns", "/api/engage/delivery",
                 "/api/engage/upcoming"):
        assert investor.get(path).status_code == 403, path
    assert investor.post("/api/engage/greetings/run").status_code == 403
    assert investor.post("/api/engage/campaigns", json={"name": "x"}).status_code == 403


def test_library(partner):
    data = partner.get("/api/engage/articles").json()
    shipped = next(a for a in data["rows"] if a["shipped"])
    assert len(data["rows"]) >= 12 and shipped["category"] in data["categories"]
    assert all(a["category"] == shipped["category"] for a in partner.get(f"/api/engage/articles?category={shipped['category']}").json()["rows"])
    assert partner.patch(f"/api/engage/articles/{shipped['id']}", json={"title": "Changed"}).status_code == 400
    assert partner.delete(f"/api/engage/articles/{shipped['id']}").status_code == 400
    own = partner.post(f"/api/engage/articles/{shipped['id']}/customise").json()
    try:
        assert own["shipped"] is False and own["body"] == partner.get(f"/api/engage/articles/{shipped['id']}").json()["body"]
        assert partner.patch(f"/api/engage/articles/{own['id']}", json={"title": "Our own take"}).json()["title"] == "Our own take"
        assert partner.patch(f"/api/engage/articles/{own['id']}", json={"title": ""}).status_code == 400
        draft = partner.post(f"/api/engage/articles/{own['id']}/campaign").json()
        assert draft["status"] == "draft" and draft["article_id"] == own["id"] and "{{client_name}}" in draft["body"]
        assert partner.delete(f"/api/engage/campaigns/{draft['id']}").status_code == 204
    finally:
        assert partner.delete(f"/api/engage/articles/{own['id']}").status_code == 204
    assert partner.get(f"/api/engage/articles/{own['id']}").status_code == 404


def test_template_rules(partner, cleanup):
    bad = {"occasion": "birthday", "name": "T", "subject": "Hi", "body": "Your SIP in {{scheme}}"}
    r = partner.post("/api/engage/templates", json=bad)
    assert r.status_code == 400 and "{{scheme}}" in r.json()["detail"]
    assert partner.post("/api/engage/templates", json={**bad, "occasion": "diwali", "body": "x"}).status_code == 400
    assert partner.post("/api/engage/templates", json={**bad, "occasion": "festival", "body": "x"}).status_code == 400
    ok = partner.post("/api/engage/templates", json={**bad, "occasion": "sip_due", "days_before": 2})
    assert ok.status_code == 201 and ok.json()["kind"] == "reminder"
    tid = ok.json()["id"]
    assert partner.patch(f"/api/engage/templates/{tid}", json={"days_before": 99}).status_code == 400
    assert partner.patch(f"/api/engage/templates/{tid}", json={"auto_send": True}).json()["auto_send"] is True
    assert partner.delete(f"/api/engage/templates/{tid}").status_code == 204


def test_upcoming(partner):
    data = partner.get("/api/engage/upcoming?days=366").json()
    clients = partner.get("/api/clients").json()
    assert data["counts"]["birthday"] == sum(1 for c in clients if c["dob"])
    assert data["counts"]["anniversary"] == sum(1 for c in clients if c["anniversary"])
    assert data["counts"]["sip_due"] > 0
    assert all(0 <= r["days"] <= 366 for r in data["rows"])
    sip = next(r for r in data["rows"] if r["occasion"] == "sip_due")
    assert sip["scheme"] and sip["amount"] > 0
    assert len(partner.get("/api/engage/upcoming?days=7").json()["rows"]) <= len(data["rows"])


def test_campaign_preview_send_once(partner, cleanup):
    clients = partner.get("/api/clients").json()
    base = {"name": "Test campaign", "subject": "Hello {{client_name}}", "body": "Dear {{client_name}},\n\n{{firm_name}}"}
    assert partner.post("/api/engage/campaigns", json={**base, "audience": {"nobody": 1}}).status_code == 400
    assert partner.post("/api/engage/campaigns", json={**base, "audience": {"client_ids": [10**9]}}).status_code == 400
    assert partner.post("/api/engage/campaigns", json={**base, "body": "{{pan}}", "audience": {"all": True}}).status_code == 400

    everyone = partner.post("/api/engage/campaigns/preview", json={**base, "audience": {"all": True}}).json()
    assert everyone["recipients"] == len(clients)
    with_sip = partner.post("/api/engage/campaigns/preview", json={**base, "audience": {"sip": "with"}}).json()["recipients"]
    without = partner.post("/api/engage/campaigns/preview", json={**base, "audience": {"sip": "without"}}).json()["recipients"]
    assert with_sip + without == len(clients) and with_sip > 0
    city = next(c["city"] for c in clients if c["city"])
    in_city = partner.post("/api/engage/campaigns/preview", json={**base, "audience": {"city": city}}).json()
    assert in_city["recipients"] == sum(1 for c in clients if c["city"] == city)

    # three chosen clients, one of them without an email for the length of the test
    stopped = unsubscribed(firm_of(settings.seed_partner_email))
    chosen = [c for c in clients if c["email"] and c["email"].lower() not in stopped][:3]
    no_mail = chosen[2]
    assert partner.patch(f"/api/clients/{no_mail['id']}", json={"email": None}).status_code == 200
    try:
        draft = partner.post("/api/engage/campaigns", json={**base, "audience": {"client_ids": [c["id"] for c in chosen]}}).json()
        assert draft["status"] == "draft"
        preview = partner.get(f"/api/engage/campaigns/{draft['id']}/preview").json()
        assert preview["recipients"] == 3 and preview["no_address"] == 1
        assert preview["sample"]["subject"] == f"Hello {preview['sample']['client']}" and "{{" not in preview["sample"]["body"]

        r = partner.post(f"/api/engage/campaigns/{draft['id']}/send")
        sent = r.json()
        assert r.status_code == 202 and sent["status"] == "sending" and sent["sent_at"] and sent["queued"] == 3
        assert sent["simulated"] is True and sent["job_id"]
        drain(firm_of(settings.seed_partner_email))
        assert partner.get(f"/api/engage/campaigns/{draft['id']}").json()["status"] == "sent"
        report = partner.get(f"/api/engage/delivery?campaign_id={draft['id']}").json()
        assert len(report["rows"]) == 3 and report["totals"]["simulated"] == 2 and report["totals"]["failed"] == 1
        assert report["totals"]["delivered"] == 0 and not any(r["status"] == "delivered" for r in report["rows"])
        failed = next(r for r in report["rows"] if r["status"] == "failed")
        assert failed["client_id"] == no_mail["id"] and "no email" in failed["error"]
        assert {r["client_id"] for r in report["rows"]} == {c["id"] for c in chosen}

        again = partner.post(f"/api/engage/campaigns/{draft['id']}/send")
        assert again.status_code == 400 and "already" in again.json()["detail"]
        assert len(partner.get(f"/api/engage/delivery?campaign_id={draft['id']}").json()["rows"]) == 3
        assert partner.patch(f"/api/engage/campaigns/{draft['id']}", json={"name": "x"}).status_code == 400
        assert partner.delete(f"/api/engage/campaigns/{draft['id']}").status_code == 400
    finally:
        assert partner.patch(f"/api/clients/{no_mail['id']}", json={"email": no_mail["email"]}).status_code == 200


def test_greetings_run_sends_once(partner, cleanup):
    clients = partner.get("/api/clients").json()
    festival = partner.post("/api/engage/templates", json={
        "occasion": "festival", "name": "Test festival", "subject": "Greetings from {{firm_name}}",
        "body": "Dear {{client_name}}, test greeting.", "auto_send": True, "festival_date": date.today().isoformat(),
    }).json()
    first = partner.post("/api/engage/greetings/run").json()
    mine = next(t for t in first["templates"] if t["template_id"] == festival["id"])
    stopped = unsubscribed(firm_of(settings.seed_partner_email))
    # clients without an email are due but cannot be sent to; unsubscribed addresses are suppressed
    mailable = [c for c in clients if c["email"] and c["email"].lower() not in stopped]
    assert mine["due"] == len(clients) and mine["sent"] == len(mailable) and first["simulated"] is True
    drain(firm_of(settings.seed_partner_email))
    second = partner.post("/api/engage/greetings/run").json()
    assert second["sent"] == 0 and second["failed"] == 0 and second["already_sent"] == first["sent"] + first["failed"] + first["already_sent"]
    greetings = partner.get(f"/api/engage/delivery?kind=greeting&date_from={date.today()}").json()["rows"]
    mine_rows = [r for r in greetings if r["subject"].startswith("Greetings from")]
    assert len(mine_rows) == len(clients)
    assert sum(1 for r in mine_rows if r["status"] == "simulated") == len(mailable)

    # by hand: one client, as often as asked; queued at once and sent by the job
    first_ok = mailable[0]
    one = partner.post(f"/api/engage/templates/{festival['id']}/send", json={"client_id": first_ok["id"]})
    assert one.status_code == 200 and one.json()["status"] == "queued" and first_ok["name"] in one.json()["body"]
    drain(firm_of(settings.seed_partner_email))
    assert partner.get(f"/api/engage/messages/{one.json()['id']}").json()["status"] == "simulated"
    assert partner.post(f"/api/engage/templates/{festival['id']}/send", json={"client_id": 10**9}).status_code == 404


def test_delivery_report_of_seeded_campaign(partner):
    report = partner.get("/api/engage/delivery").json()
    seeded = next(c for c in report["campaigns"] if c["name"] == "Year-end tax planning")
    # seeded statuses no provider reported: while mail is mocked they are a sample, shown as simulated
    assert seeded["sample"] is True and seeded["simulated"] > 0
    assert seeded["recipients"] == seeded["simulated"] + seeded["failed"] + seeded["suppressed"] + seeded["queued"]
    assert seeded["sent"] == seeded["delivered"] == seeded["opened"] == seeded["bounced"] == 0
    assert seeded["delivery_rate"] is None and seeded["open_rate"] is None
    mine = partner.get(f"/api/engage/delivery?campaign_id={seeded['id']}").json()
    sample_rows = [r for r in mine["rows"] if r["sample"]]
    assert sample_rows and all(r["status"] == "simulated" and r["error"] is None for r in sample_rows)
    assert mine["totals"]["delivered"] == mine["totals"]["opened"] == mine["totals"]["bounced"] == 0
    assert partner.get(f"/api/engage/messages/{sample_rows[0]['id']}").json()["status"] == "simulated"
    only = partner.get(f"/api/engage/delivery?campaign_id={seeded['id']}&status=simulated").json()
    assert only["matching"] == seeded["simulated"] and all(r["status"] == "simulated" for r in only["rows"])
    assert partner.get(f"/api/engage/delivery?campaign_id={seeded['id']}&status=opened").json()["rows"] == []
    assert partner.get("/api/engage/delivery?status=nonsense").status_code == 400
