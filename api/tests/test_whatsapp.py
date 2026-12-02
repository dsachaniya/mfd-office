"""WhatsApp and SMS (P39): click-to-chat share links, opt-ins, the BSP channel in mock and live-stub
mode, approved and DLT templates, the delivery-status webhook. Everything made here is removed again.

Assumes WHATSAPP_MODE=mock and SMS_MODE=mock (the local defaults); the live-stub tests switch the
mode for this process only."""

from __future__ import annotations

import hashlib
import hmac
import json
from datetime import UTC, datetime, timedelta
from urllib.parse import unquote, urlsplit

import pytest
from mail_helpers import drain
from sqlalchemy import delete, func, select

from app.config import settings
from app.db import SessionLocal
from app.integrations import channels, sms
from app.integrations import whatsapp as wa
from app.integrations.textmsg import apply_status, normalise_mobile
from app.jobs.registry import JobContext
from app.model_parts.jobs import Job
from app.model_parts.sms import SmsTemplate
from app.model_parts.whatsapp import TextSend, WhatsAppOptIn, WhatsAppShareLink, WhatsAppTemplate
from app.models import Campaign, Client, Firm, Message, User
from app.services import engage


def partner_firm() -> int:
    with SessionLocal() as db:
        return db.scalar(select(User.firm_id).where(User.email == settings.seed_partner_email))


def plain_clients(n: int) -> list[dict]:
    """Clients of the partner's firm with a valid mobile and no login (so marketing consent never applies)."""
    firm_id = partner_firm()
    with SessionLocal() as db:
        logins = select(User.client_id).where(User.client_id.isnot(None))
        rows = db.execute(select(Client.id, Client.name, Client.mobile).where(
            Client.firm_id == firm_id, Client.mobile.isnot(None), Client.id.not_in(logins)).order_by(Client.id)).all()
    out = [{"id": r.id, "name": r.name, "mobile": r.mobile, "number": normalise_mobile(r.mobile)} for r in rows]
    out = [c for c in out if c["number"]]
    assert len(out) >= n
    return out[:n]


@pytest.fixture
def cleanup():
    with SessionLocal() as db:
        marks = {
            "message": db.scalar(select(func.max(Message.id))) or 0,
            "campaign": db.scalar(select(func.max(Campaign.id))) or 0,
            "opt_in": db.scalar(select(func.max(WhatsAppOptIn.id))) or 0,
            "link": db.scalar(select(func.max(WhatsAppShareLink.id))) or 0,
            "job": db.scalar(select(func.max(Job.id))) or 0,
            "wa_template": db.scalar(select(func.max(WhatsAppTemplate.id))) or 0,
            "sms_template": db.scalar(select(func.max(SmsTemplate.id))) or 0,
        }
        open_before = set(db.scalars(select(WhatsAppOptIn.id).where(WhatsAppOptIn.withdrawn_at.is_(None))))
    yield
    with SessionLocal() as db:
        db.execute(delete(Message).where(Message.id > marks["message"]))  # text_sends go with them
        db.execute(delete(Campaign).where(Campaign.id > marks["campaign"]))
        db.execute(delete(WhatsAppOptIn).where(WhatsAppOptIn.id > marks["opt_in"]))
        for row in db.scalars(select(WhatsAppOptIn).where(WhatsAppOptIn.id.in_(open_before))):
            row.withdrawn_at = row.withdrawn_reason = None
        db.execute(delete(WhatsAppShareLink).where(WhatsAppShareLink.id > marks["link"]))
        db.execute(delete(WhatsAppTemplate).where(WhatsAppTemplate.id > marks["wa_template"]))
        db.execute(delete(SmsTemplate).where(SmsTemplate.id > marks["sms_template"]))
        db.execute(delete(Job).where(Job.id > marks["job"], Job.kind.in_(("whatsapp.send", "sms.send", "mail.campaign",
                                                                          "mail.send"))))
        db.commit()


def run_text_jobs(kind: str, firm_id: int) -> list[dict]:
    """Run the firm's queued whatsapp.send / sms.send jobs here, like the worker would."""
    fn = wa.send_job if kind == "whatsapp.send" else sms.send_job
    results = []
    with SessionLocal() as db:
        jobs = list(db.scalars(select(Job).where(Job.kind == kind, Job.firm_id == firm_id, Job.status == "queued")))
        for job in jobs:
            results.append(fn(JobContext(job_id=job.id, kind=kind, firm_id=firm_id, payload={}, attempt=1, db=db)))
            job.status = "succeeded"
            db.commit()
    return results


# ---------------------------------------------------------------- helpers


def test_mobile_numbers_and_wa_me():
    assert normalise_mobile("98765 43210") == "919876543210"
    assert normalise_mobile("+91-98765-43210") == "919876543210"
    assert normalise_mobile("09876543210") == "919876543210"
    assert normalise_mobile("919876543210") == "919876543210"
    assert normalise_mobile("+1 415 555 0100") == "14155550100"
    assert normalise_mobile("2212345678") is None  # a landline
    assert normalise_mobile("12345") is None and normalise_mobile(None) is None
    text = "Happy Diwali, Asha & family! ₹ 100% 🎉\nSee you soon?"
    url = wa.wa_me_url("919876543210", text)
    assert url.startswith("https://wa.me/919876543210?text=") and " " not in url and "\n" not in url and "&family" not in url
    assert unquote(url.split("?text=", 1)[1]) == text
    assert wa.wa_me_url(None, "hi").startswith("https://wa.me/?text=hi")


def test_channels_are_registered():
    assert isinstance(channels.get("whatsapp"), wa.WhatsAppChannel) and channels.get("whatsapp").simulated
    assert isinstance(channels.get("sms"), sms.SmsChannel) and channels.get("sms").simulated
    assert {"email", "sms", "whatsapp"} <= set(channels.names())


# ---------------------------------------------------------------- click-to-chat


def test_share_link_opens_wa_me_with_encoded_text(partner, cleanup):
    c = plain_clients(1)[0]
    r = partner.post("/api/whatsapp/share", json={"client_id": c["id"], "text": "Hello {{client_name}} & family 🙏",
                                                  "attach": "portfolio"})
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["number"] == c["number"] and out["url"].startswith(f"https://wa.me/{c['number']}?text=")
    assert unquote(out["url"].split("?text=", 1)[1]) == out["text"]
    assert out["text"].startswith(f"Hello {c['name']} & family 🙏") and "{{" not in out["text"]
    link = out["link"]
    assert link["kind"] == "portfolio" and link["url"] in out["text"] and "/api/public/wa/" in link["url"]

    # what the link opens: a statement page, no sign-in, not cached
    path = urlsplit(link["url"]).path
    anonymous = partner.__class__(partner.app)
    page = anonymous.get(path)
    assert page.status_code == 200 and "text/html" in page.headers["content-type"]
    assert "Portfolio statement" in page.text and c["name"].split()[0] in page.text
    assert page.headers["cache-control"] == "no-store" and "noindex" in page.headers["x-robots-tag"]
    assert "<script" not in page.text
    listed = next(x for x in partner.get("/api/whatsapp/links").json() if x["id"] == link["id"])
    assert listed["open_count"] == 1 and listed["state"] == "active" and listed["client_id"] == c["id"]

    # revoked: gone; a made-up token: not found
    assert partner.post(f"/api/whatsapp/links/{link['id']}/revoke").json()["state"] == "revoked"
    assert anonymous.get(path).status_code == 410
    assert anonymous.get("/api/public/wa/not-a-real-token").status_code == 404
    # expired
    with SessionLocal() as db:
        row = db.get(WhatsAppShareLink, link["id"])
        row.revoked_at, row.expires_at = None, datetime.now(UTC) - timedelta(minutes=1)
        db.commit()
    gone = anonymous.get(path)
    assert gone.status_code == 410 and "expired" in gone.text

    # plain text to no one in particular: WhatsApp asks whom to send it to
    free = partner.post("/api/whatsapp/share", json={"text": "Markets update from {{firm_name}}"}).json()
    assert free["url"].startswith("https://wa.me/?text=") and free["link"] is None and "{{" not in free["text"]
    assert partner.post("/api/whatsapp/share", json={"text": ""}).status_code == 400
    assert partner.post("/api/whatsapp/share", json={"text": "x", "attach": "portfolio"}).status_code == 400
    assert partner.post("/api/whatsapp/share", json={"text": "{{pan}}"}).status_code == 400
    assert partner.post("/api/whatsapp/share", json={"client_id": 10**9, "text": "x"}).status_code == 404


def test_investor_is_kept_out_of_the_office(investor):
    for path in ("/api/whatsapp/status", "/api/whatsapp/opt-ins", "/api/whatsapp/templates", "/api/whatsapp/links",
                 "/api/whatsapp/sends", "/api/whatsapp/sms-templates"):
        assert investor.get(path).status_code == 403, path
    assert investor.post("/api/whatsapp/share", json={"text": "x"}).status_code == 403


def test_investor_turns_their_own_opt_in_on_and_off(investor, cleanup):
    me = investor.get("/api/whatsapp/me").json()
    assert set(me) >= {"opted_in", "number_masked", "valid_number"}
    if not me["valid_number"]:
        assert investor.post("/api/whatsapp/me", json={"opt_in": True}).status_code == 400
        return
    assert investor.post("/api/whatsapp/me", json={"opt_in": True}).json()["opted_in"] is True
    assert investor.post("/api/whatsapp/me", json={"opt_in": False}).json()["opted_in"] is False


# ---------------------------------------------------------------- opt-ins and the BSP channel


def test_campaign_on_whatsapp_in_mock_mode(partner, cleanup):
    """Acceptance: a WhatsApp campaign in mock mode records "simulated"; a client without opt-in is skipped."""
    yes, no = plain_clients(2)
    assert partner.post("/api/whatsapp/opt-ins", json={"client_id": yes["id"], "source": "office", "note": ""}).status_code == 400
    r = partner.post("/api/whatsapp/opt-ins", json={"client_id": yes["id"], "source": "office",
                                                    "note": "Said yes on a call"})
    assert r.status_code == 201 and r.json()["opted_in"] is True and r.json()["number"] == yes["number"]
    # recording it again keeps the one record
    partner.post("/api/whatsapp/opt-ins", json={"client_id": yes["id"], "source": "form", "note": "Again"})
    assert len(partner.get(f"/api/whatsapp/opt-ins/{yes['id']}/history").json()) == 1
    listed = {r["client_id"]: r for r in partner.get("/api/whatsapp/opt-ins").json()["rows"]}
    assert listed[yes["id"]]["opted_in"] and not listed[no["id"]]["opted_in"]
    assert all(r["opted_in"] for r in partner.get("/api/whatsapp/opt-ins?state=in").json()["rows"])

    draft = partner.post("/api/engage/campaigns", json={
        "name": "WA test", "subject": "Hello", "body": "Hello {{client_name}}, a note from {{firm_name}}.",
        "channel": "whatsapp", "audience": {"client_ids": [yes["id"], no["id"]]}}).json()
    sent = partner.post(f"/api/engage/campaigns/{draft['id']}/send")
    assert sent.status_code == 202 and sent.json()["simulated"] is True
    drain(partner_firm())
    report = partner.get(f"/api/engage/delivery?campaign_id={draft['id']}").json()
    by_client = {r["client_id"]: r for r in report["rows"]}
    assert by_client[yes["id"]]["status"] == "simulated" and by_client[yes["id"]]["to_address"] == yes["number"]
    assert by_client[no["id"]]["status"] == "suppressed" and by_client[no["id"]]["error"] == "No WhatsApp opt-in"
    assert partner.get(f"/api/engage/campaigns/{draft['id']}").json()["status"] == "sent"
    sends = [s for s in partner.get("/api/whatsapp/sends?channel=whatsapp").json() if s["message_id"] == by_client[yes["id"]]["id"]]
    assert sends and sends[0]["provider"] == "mock" and sends[0]["status"] == "simulated"
    assert "No approved template" in sends[0]["note"]

    # withdrawn: the next message is skipped too
    assert partner.post(f"/api/whatsapp/opt-ins/{yes['id']}/withdraw", json={}).json()["opted_in"] is False
    assert partner.post(f"/api/whatsapp/opt-ins/{yes['id']}/withdraw", json={}).status_code == 400
    with SessionLocal() as db:
        firm = db.get(Firm, partner_firm())
        msg, _ = engage.queue_message(db, firm, db.get(Client, yes["id"]), kind="reminder", channel="whatsapp",
                                      subject="s", body="b", fields={})
        assert msg.status == "suppressed" and msg.error == "No WhatsApp opt-in"
        db.rollback()


def test_opt_in_is_for_one_number(partner, cleanup):
    c = plain_clients(1)[0]
    partner.post("/api/whatsapp/opt-ins", json={"client_id": c["id"], "source": "office", "note": "On the KYC form"})
    with SessionLocal() as db:
        client = db.get(Client, c["id"])
        assert wa.opt_in_problem(db, client) is None
        client.mobile = "9123456789"
        assert wa.opt_in_problem(db, client) == "WhatsApp opt-in was for another number"
        db.rollback()


def test_live_stub_never_sends(partner, cleanup, monkeypatch):
    """With a live provider named, a message needs an approved template, waits for the send job,
    and the stub fails it with a plain reason: nothing is sent."""
    monkeypatch.setattr(wa.whatsapp_settings, "mode", "meta")
    firm_id = partner_firm()
    c = plain_clients(1)[0]
    partner.post("/api/whatsapp/opt-ins", json={"client_id": c["id"], "source": "office", "note": "Said yes"})
    assert any("stub" in p for p in partner.get("/api/whatsapp/status").json()["whatsapp"]["problems"])
    with SessionLocal() as db:
        firm, client = db.get(Firm, firm_id), db.get(Client, c["id"])
        msg, _ = engage.queue_message(db, firm, client, kind="reminder", channel="whatsapp", subject="s", body="b", fields={})
        assert msg.status == "failed" and "No approved WhatsApp template" in msg.error
        db.rollback()

    t = partner.post("/api/whatsapp/templates", json={
        "name": "sip_reminder", "language": "en", "category": "utility", "body": "Dear {{1}}, {{2}}",
        "params": ["client_name", "message"], "uses": ["reminder"]})
    assert t.status_code == 201, t.text
    with SessionLocal() as db:
        firm, client = db.get(Firm, firm_id), db.get(Client, c["id"])
        msg, _ = engage.queue_message(db, firm, client, kind="reminder", channel="whatsapp", subject="s",
                                      body="Your SIP\nis due", fields={})
        assert msg.status == "queued"
        job = db.scalar(select(Job).where(Job.kind == "whatsapp.send", Job.firm_id == firm_id, Job.status == "queued"))
        assert job is not None
        db.commit()
        message_id = msg.id
        built = wa.MetaCloudApi().build_request(wa.Outgoing(c["number"], "sip_reminder", "en",
                                                            wa.template_values(db.get(WhatsAppTemplate, t.json()["id"]), msg, firm)))
        assert built["json"]["template"]["components"][0]["parameters"][1]["text"] == "Your SIP is due"
    out = run_text_jobs("whatsapp.send", firm_id)
    assert out and out[0]["failed"] == 1 and out[0]["sent"] == 0
    with SessionLocal() as db:
        msg = db.get(Message, message_id)
        assert msg.status == "failed" and "live stub" in msg.error


# ---------------------------------------------------------------- templates


def test_whatsapp_templates(partner, cleanup):
    base = {"name": "diwali_greeting", "language": "en", "category": "marketing", "body": "Happy Diwali {{1}} from {{2}}",
            "params": ["client_name", "firm_name"], "uses": ["greeting", "campaign"]}
    assert partner.post("/api/whatsapp/templates", json={**base, "name": "Diwali Greeting"}).status_code == 400
    assert partner.post("/api/whatsapp/templates", json={**base, "params": ["client_name"]}).status_code == 400
    assert partner.post("/api/whatsapp/templates", json={**base, "body": "Hi {{2}}", "params": ["client_name"]}).status_code == 400
    assert partner.post("/api/whatsapp/templates", json={**base, "params": ["client_name", "pan"]}).status_code == 400
    assert partner.post("/api/whatsapp/templates", json={**base, "category": "utility"}).status_code == 400
    assert partner.post("/api/whatsapp/templates", json={**base, "uses": []}).status_code == 400
    made = partner.post("/api/whatsapp/templates", json=base)
    assert made.status_code == 201 and made.json()["status"] == "approved"
    assert partner.post("/api/whatsapp/templates", json=base).status_code == 409
    tid = made.json()["id"]
    assert partner.patch(f"/api/whatsapp/templates/{tid}", json={"status": "paused"}).json()["status"] == "paused"
    with SessionLocal() as db:
        assert wa.template_for(db, partner_firm(), "greeting") is None  # only approved ones are used
    partner.patch(f"/api/whatsapp/templates/{tid}", json={"status": "approved"})
    with SessionLocal() as db:
        assert wa.template_for(db, partner_firm(), "greeting").id == tid
    assert any(t["id"] == tid for t in partner.get("/api/whatsapp/templates").json())
    assert "greeting" not in partner.get("/api/whatsapp/status").json()["whatsapp"]["kinds_without_template"]
    assert partner.delete(f"/api/whatsapp/templates/{tid}").status_code == 204
    assert partner.patch(f"/api/whatsapp/templates/{tid}", json={"status": "paused"}).status_code == 404


def test_sms_dlt_templates_and_mock_channel(partner, cleanup):
    base = {"name": "SIP reminder", "dlt_template_id": "1107160000000012345", "category": "service_implicit",
            "body": "Dear {#var#}, your SIP of {#var#} is due on {#var#}. - Demo", "uses": ["reminder"]}
    assert partner.post("/api/whatsapp/sms-templates", json={**base, "dlt_template_id": "123"}).status_code == 400
    assert partner.post("/api/whatsapp/sms-templates", json={**base, "uses": ["campaign"]}).status_code == 400
    made = partner.post("/api/whatsapp/sms-templates", json=base)
    assert made.status_code == 201 and made.json()["variables"] == 3
    assert partner.post("/api/whatsapp/sms-templates", json=base).status_code == 409

    ok = partner.post("/api/whatsapp/sms-templates/check", json={
        "text": "Dear Asha Mehta,  your SIP of ₹5,000 is due on 05 Dec 2026. - Demo", "kind": "reminder"}).json()
    assert ok["template"]["id"] == made.json()["id"] and ok["segments"] == 1
    off = partner.post("/api/whatsapp/sms-templates/check", json={"text": "Dear Asha, buy this fund now", "kind": "reminder"}).json()
    assert off["template"] is None
    assert sms.segments("x" * 161) == 2 and sms.segments("₹" * 71) == 2
    # a variable is at most 30 characters
    assert not sms.matches(base["body"], "Dear " + "x" * 31 + ", your SIP of 1 is due on 2. - Demo")

    c = plain_clients(1)[0]
    with SessionLocal() as db:
        firm, client = db.get(Firm, partner_firm()), db.get(Client, c["id"])
        msg, _ = engage.queue_message(db, firm, client, kind="reminder", channel="sms", subject="s",
                                      body="Dear {{client_name}}, your SIP of ₹5,000 is due on 05 Dec. - Demo",
                                      fields={"client_name": client.name})
        send = db.scalar(select(TextSend).where(TextSend.message_id == msg.id))
        assert msg.status == "simulated" and send.provider == "mock" and "1107160000000012345" in send.template_name
        other, _ = engage.queue_message(db, firm, client, kind="reminder", channel="sms", subject="s", body="Free text",
                                        fields={})
        assert other.status == "simulated" and "No registered DLT template" in db.scalar(
            select(TextSend.note).where(TextSend.message_id == other.id))
        db.rollback()


def test_sms_live_stub_needs_dlt_setup(partner, cleanup, monkeypatch):
    monkeypatch.setattr(sms.sms_settings, "mode", "msg91")
    c = plain_clients(1)[0]
    with SessionLocal() as db:
        firm, client = db.get(Firm, partner_firm()), db.get(Client, c["id"])
        msg, _ = engage.queue_message(db, firm, client, kind="reminder", channel="sms", subject="s", body="Hi", fields={})
        assert msg.status == "failed" and "DLT entity id" in msg.error
        db.rollback()
    monkeypatch.setattr(sms.sms_settings, "dlt_entity_id", "1101234567890123456")
    monkeypatch.setattr(sms.sms_settings, "sender_id", "MFDOFC")
    partner.post("/api/whatsapp/sms-templates", json={"name": "Hi", "dlt_template_id": "1107160000000099999",
                                                      "body": "Hi {#var#}", "uses": ["reminder"]})
    with SessionLocal() as db:
        firm, client = db.get(Firm, partner_firm()), db.get(Client, c["id"])
        miss, _ = engage.queue_message(db, firm, client, kind="reminder", channel="sms", subject="s", body="Hello", fields={})
        assert miss.status == "failed" and "does not match" in miss.error
        msg, _ = engage.queue_message(db, firm, client, kind="reminder", channel="sms", subject="s", body="Hi there", fields={})
        assert msg.status == "queued"
        db.commit()
        message_id = msg.id
    out = run_text_jobs("sms.send", partner_firm())
    assert out and out[0]["failed"] == 1
    with SessionLocal() as db:
        assert "live stub" in db.get(Message, message_id).error


# ---------------------------------------------------------------- delivery-status webhook


def meta_body(statuses: list[dict] | None = None, messages: list[dict] | None = None) -> bytes:
    value = {"messaging_product": "whatsapp", "statuses": statuses or [], "messages": messages or []}
    return json.dumps({"object": "whatsapp_business_account", "entry": [{"id": "1", "changes": [{"field": "messages", "value": value}]}]}).encode()


def signed(body: bytes, secret: str | None = None) -> dict:
    sig = hmac.new((secret or wa.whatsapp_settings.app_secret).encode(), body, hashlib.sha256).hexdigest()
    return {"X-Hub-Signature-256": f"sha256={sig}", "Content-Type": "application/json"}


def test_delivery_status_webhook(partner, cleanup, monkeypatch):
    monkeypatch.setattr(wa.whatsapp_settings, "mode", "meta")
    firm_id = partner_firm()
    c = plain_clients(1)[0]
    pid = "wamid.TEST" + datetime.now(UTC).strftime("%H%M%S%f")
    with SessionLocal() as db:
        msg = Message(firm_id=firm_id, client_id=c["id"], kind="reminder", channel="whatsapp", to_address=c["number"],
                      subject="s", body="b", status="sent", sent_at=datetime.now(UTC))
        db.add(msg)
        db.flush()
        db.add(TextSend(firm_id=firm_id, message_id=msg.id, channel="whatsapp", provider="meta",
                        provider_message_id=pid, status="sent"))
        db.commit()
        message_id = msg.id
    web = partner.__class__(partner.app)

    sub = web.get("/api/whatsapp/hooks/meta", params={"hub.mode": "subscribe", "hub.verify_token": wa.whatsapp_settings.verify_token,
                                                      "hub.challenge": "1234"})
    assert sub.status_code == 200 and sub.text == "1234"
    assert web.get("/api/whatsapp/hooks/meta", params={"hub.mode": "subscribe", "hub.verify_token": "no",
                                                       "hub.challenge": "1"}).status_code == 403

    delivered = meta_body([{"id": pid, "status": "delivered", "recipient_id": c["number"]}])
    assert web.post("/api/whatsapp/hooks/meta", content=delivered, headers=signed(delivered, "wrong")).status_code == 401
    assert web.post("/api/whatsapp/hooks/meta", content=delivered).status_code == 401
    r = web.post("/api/whatsapp/hooks/meta", content=delivered, headers=signed(delivered))
    assert r.status_code == 200 and r.json()["applied"] == 1
    assert web.post("/api/whatsapp/hooks/meta", content=delivered, headers=signed(delivered)).json()["duplicate"] == 1
    read = meta_body([{"id": pid, "status": "read"}])
    web.post("/api/whatsapp/hooks/meta", content=read, headers=signed(read))
    late = meta_body([{"id": pid, "status": "delivered"}, {"id": pid, "status": "failed", "errors": [{"title": "x"}]}])
    assert web.post("/api/whatsapp/hooks/meta", content=late, headers=signed(late)).json()["duplicate"] == 2
    with SessionLocal() as db:
        assert db.get(Message, message_id).status == "opened"
        assert db.scalar(select(TextSend.status).where(TextSend.message_id == message_id)) == "read"

    unknown = meta_body([{"id": "wamid.NOPE", "status": "delivered"}])
    r = web.post("/api/whatsapp/hooks/meta", content=unknown, headers=signed(unknown))
    assert r.status_code == 503 and r.headers["retry-after"]
    assert web.post("/api/whatsapp/hooks/nobody", content=b"{}").status_code == 404

    # a failure before delivery is recorded with the provider's reason (Gupshup's shape)
    with SessionLocal() as db:
        other = Message(firm_id=firm_id, client_id=c["id"], kind="reminder", channel="whatsapp", to_address=c["number"],
                        subject="s", body="b", status="sent")
        db.add(other)
        db.flush()
        db.add(TextSend(firm_id=firm_id, message_id=other.id, channel="whatsapp", provider="gupshup",
                        provider_message_id=pid + "-g", status="sent"))
        db.commit()
        other_id = other.id
    monkeypatch.setattr(wa.whatsapp_settings, "mode", "gupshup")
    assert web.post("/api/whatsapp/hooks/gupshup?token=wrong", content=b"{}").status_code == 401
    gs = json.dumps({"type": "message-event", "payload": {"gsId": pid + "-g", "type": "failed",
                                                          "payload": {"reason": "Number not on WhatsApp"}}}).encode()
    r = web.post(f"/api/whatsapp/hooks/gupshup?token={wa.whatsapp_settings.hook_token}", content=gs)
    assert r.status_code == 200 and r.json()["applied"] == 1
    with SessionLocal() as db:
        m = db.get(Message, other_id)
        assert m.status == "failed" and m.error == "Number not on WhatsApp"
        assert apply_status(db, "gupshup", pid + "-g", "delivered") == "duplicate"

    # a STOP reply withdraws the opt-in
    monkeypatch.setattr(wa.whatsapp_settings, "mode", "meta")
    partner.post("/api/whatsapp/opt-ins", json={"client_id": c["id"], "source": "office", "note": "Said yes"})
    stop = meta_body(messages=[{"from": c["number"], "type": "text", "text": {"body": "STOP"}}])
    assert web.post("/api/whatsapp/hooks/meta", content=stop, headers=signed(stop)).json()["opt_outs"] == 1
    with SessionLocal() as db:
        assert wa.open_opt_in(db, c["id"]) is None


def test_webhooks_only_for_the_provider_in_use_and_never_with_an_empty_secret(monkeypatch):
    """In mock mode no hook is listened to; a provider other than WHATSAPP_MODE gets 404; an empty secret
    never passes; outside ENV=dev the development secrets are refused."""
    from fastapi.testclient import TestClient

    from app.main import app

    web = TestClient(app)
    body = meta_body([{"id": "wamid.X", "status": "delivered"}])
    dev_signed = signed(body, wa.DEV_APP_SECRET)
    monkeypatch.setattr(wa.whatsapp_settings, "mode", "mock")
    assert web.post("/api/whatsapp/hooks/meta", content=body, headers=dev_signed).status_code == 404
    assert web.post(f"/api/whatsapp/hooks/gupshup?token={wa.DEV_HOOK_TOKEN}", content=b"{}").status_code == 404
    assert web.get("/api/whatsapp/hooks/meta", params={"hub.mode": "subscribe", "hub.verify_token": wa.DEV_VERIFY_TOKEN,
                                                       "hub.challenge": "1"}).status_code == 404
    with pytest.raises(wa.WebhookError):
        wa.verify_webhook("gupshup", {}, b"{}", {"token": wa.DEV_HOOK_TOKEN})

    monkeypatch.setattr(wa.whatsapp_settings, "mode", "meta")
    assert web.post(f"/api/whatsapp/hooks/gupshup?token={wa.DEV_HOOK_TOKEN}", content=b"{}").status_code == 404
    assert web.post(f"/api/whatsapp/hooks/aisensy?token={wa.DEV_HOOK_TOKEN}", content=b"{}").status_code == 404

    # an empty secret: nothing passes, whatever is sent
    monkeypatch.setattr(wa.whatsapp_settings, "mode", "gupshup")
    monkeypatch.setattr(wa.whatsapp_settings, "hook_token", "")
    for query in ({}, {"token": ""}):
        with pytest.raises(wa.WebhookError):
            wa.verify_webhook("gupshup", {}, b"{}", query)
    assert web.post("/api/whatsapp/hooks/gupshup", content=b"{}").status_code == 401
    assert "WHATSAPP_HOOK_TOKEN is not set" in wa.live_problems()
    monkeypatch.setattr(wa.whatsapp_settings, "mode", "meta")
    monkeypatch.setattr(wa.whatsapp_settings, "app_secret", "")
    monkeypatch.setattr(wa.whatsapp_settings, "verify_token", "")
    with pytest.raises(wa.WebhookError):
        wa.verify_webhook("meta", {k.lower(): v for k, v in signed(body, "").items()}, body, {})
    assert not wa.verify_subscription("")
    assert {"WHATSAPP_APP_SECRET is not set", "WHATSAPP_VERIFY_TOKEN is not set"} <= set(wa.live_problems())

    # outside dev the public development values are refused, a real secret works
    monkeypatch.setattr(settings, "env", "prod")
    monkeypatch.setattr(wa.whatsapp_settings, "app_secret", wa.DEV_APP_SECRET)
    with pytest.raises(wa.WebhookError):
        wa.verify_webhook("meta", {k.lower(): v for k, v in dev_signed.items()}, body, {})
    assert "WHATSAPP_APP_SECRET is the development value" in wa.live_problems()
    real = "s3cret-from-the-meta-app-dashboard"
    monkeypatch.setattr(wa.whatsapp_settings, "app_secret", real)
    wa.verify_webhook("meta", {k.lower(): v for k, v in signed(body, real).items()}, body, {})
    assert not any("WHATSAPP_APP_SECRET" in p for p in wa.live_problems())


def test_sms_matching_is_linear():
    """Variables side by side used to make the pattern backtrack for seconds; the matcher is linear now."""
    import time

    body = " ".join([sms.VAR] * 7)
    started = time.perf_counter()
    assert not sms.matches(body, "x" * 299 + " .")  # one 300-character word cannot be 7 values
    assert not sms.matches(body, "a " * 150)
    assert time.perf_counter() - started < 0.1
    assert sms.matches(body, " ".join(["Rs"] * 7))
    assert sms.matches(f"{sms.VAR}{sms.VAR} due", "ab due") and not sms.matches(f"{sms.VAR}{sms.VAR} due", "a due")
    assert sms.matches(f"Rs {sms.VAR} {sms.VAR} only", "Rs 5,000 per month only")
    assert sms.matches(f"Dear {sms.VAR}, due on {sms.VAR}.", "Dear  Asha\nMehta, due on 5 Dec.")
    assert not sms.matches(f"Dear {sms.VAR}.", "Dear .")  # a value is at least one character
    assert sms.matches(f"Hi {sms.VAR}", "Hi " + "x" * 30) and not sms.matches(f"Hi {sms.VAR}", "Hi " + "x" * 31)
    assert not sms.matches(f"Hi {sms.VAR}", "Hi " + "x" * (sms.MAX_TEXT + 1))


def test_sms_check_text_is_capped(partner):
    r = partner.post("/api/whatsapp/sms-templates/check", json={"text": "x" * (sms.MAX_TEXT + 1), "kind": "reminder"})
    assert r.status_code in (400, 422)


def test_opt_in_list_filters_before_the_limit(partner, cleanup):
    """state=in finds an opted-in client however far down the alphabet; the counts cover the whole firm."""
    c = plain_clients(3)[-1]
    partner.post("/api/whatsapp/opt-ins", json={"client_id": c["id"], "source": "office", "note": "Said yes"})
    everyone = partner.get("/api/whatsapp/opt-ins").json()
    assert everyone["matched"] >= 3
    first = everyone["rows"][0]["client_id"]
    if first != c["id"]:
        none_first = partner.get("/api/whatsapp/opt-ins?limit=1&state=none").json()
        assert none_first["rows"][0]["client_id"] != c["id"]
    got = partner.get("/api/whatsapp/opt-ins?limit=1&state=in").json()
    assert got["rows"] and all(r["opted_in"] for r in got["rows"])
    assert got["opted_in"] == everyone["opted_in"] >= 1 and got["no_number"] == everyone["no_number"]
    assert got["matched"] == everyone["opted_in"]
    assert any(r["client_id"] == c["id"] for r in partner.get("/api/whatsapp/opt-ins?state=in&limit=5000").json()["rows"])
    # % and _ in the search are plain characters
    assert partner.get("/api/whatsapp/opt-ins?q=%25").json()["rows"] == []
    assert partner.get("/api/whatsapp/opt-ins?q=_").json()["rows"] == []


def test_send_job_and_campaign_fan_out_stay_apart(partner, cleanup, monkeypatch):
    """Live mode: the send job gives up its dedupe key when it starts, a writer locks the waiting job, and
    a campaign is not marked sent while its fan-out job is still open."""
    from app.integrations.textmsg import enqueue_send, send_key

    monkeypatch.setattr(wa.whatsapp_settings, "mode", "meta")
    firm_id = partner_firm()
    c = plain_clients(1)[0]
    partner.post("/api/whatsapp/opt-ins", json={"client_id": c["id"], "source": "office", "note": "Said yes"})
    partner.post("/api/whatsapp/templates", json={
        "name": "news_note", "language": "en", "category": "marketing", "body": "Hi {{1}}", "params": ["client_name"],
        "uses": ["campaign"]})
    key = send_key("whatsapp.send", firm_id)
    with SessionLocal() as db:
        camp = Campaign(firm_id=firm_id, name="WA fan-out", subject="s", body="Hi", channel="whatsapp",
                        audience={"client_ids": [c["id"]]}, status="sending", sent_at=datetime.now(UTC))
        db.add(camp)
        db.flush()
        fan_out = Job(kind="mail.campaign", firm_id=firm_id, payload={"campaign_id": camp.id}, status="running",
                      attempts=1, max_attempts=5, dedupe_key=f"mail.campaign:{camp.id}")
        db.add(fan_out)
        msg, _ = engage.queue_message(db, db.get(Firm, firm_id), db.get(Client, c["id"]), kind="campaign",
                                      channel="whatsapp", subject="s", body="Hi", fields={}, campaign_id=camp.id,
                                      enqueue_job=False)
        assert msg.status == "queued"
        # the same transaction queues once, and holds the waiting job
        enqueue_send(db, "whatsapp.send", firm_id)
        waiting = list(db.scalars(select(Job).where(Job.kind == "whatsapp.send", Job.firm_id == firm_id,
                                                    Job.status == "queued")))
        assert len(waiting) == 1 and waiting[0].dedupe_key == key
        db.commit()
        camp_id, fan_out_id, job_id = camp.id, fan_out.id, waiting[0].id

    with SessionLocal() as db:
        job = db.get(Job, job_id)
        job.status = "running"
        db.commit()
        out = wa.send_job(JobContext(job_id=job_id, kind="whatsapp.send", firm_id=firm_id, payload={}, attempt=1, db=db))
        assert out["failed"] == 1 and out["waiting_campaigns"] == [camp_id]
        assert db.get(Job, job_id).dedupe_key is None  # given up when it started
        assert db.get(Campaign, camp_id).status == "sending"  # the fan-out has not ended
        follow = db.scalar(select(Job).where(Job.kind == "whatsapp.send", Job.firm_id == firm_id, Job.status == "queued",
                                             Job.id != job_id))
        assert follow is not None and follow.payload["finish"] == [camp_id] and follow.payload["round"] == 1
        # a message written while that job "runs" gets a job of its own, not the running one
        enqueue_send(db, "whatsapp.send", firm_id)
        fresh = db.scalar(select(Job).where(Job.dedupe_key == key, Job.status == "queued"))
        assert fresh is not None and fresh.id not in (job_id, follow.id)
        db.get(Job, job_id).status = "succeeded"
        db.get(Job, fan_out_id).status = "succeeded"
        db.commit()
        follow_id, payload = follow.id, dict(follow.payload)

    with SessionLocal() as db:
        out = wa.send_job(JobContext(job_id=follow_id, kind="whatsapp.send", firm_id=firm_id, payload=payload, attempt=1,
                                     db=db))
        assert out["waiting_campaigns"] == []
        assert db.get(Campaign, camp_id).status == "sent"
