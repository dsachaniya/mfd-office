"""Outgoing mail: adapters, the queue and its jobs, suppression, unsubscribe and provider webhooks.

Everything runs against a throwaway firm made here (removed at the end) and local fakes:
an aiosmtpd server for SMTP, httpx.MockTransport for Resend and Postmark, botocore's
Stubber for SES and a self-signed certificate for SNS. Nothing reaches a real provider."""

from __future__ import annotations

import base64
import email
import hashlib
import hmac
import json
import secrets
import socket
import ssl
import time
from datetime import UTC, datetime, timedelta
from email import policy

import httpx
import pytest
from fastapi.testclient import TestClient
from mail_helpers import drain, marks, remove_after
from sqlalchemy import delete, func, insert, select, text

from app.db import SessionLocal, engine
from app.integrations import channels
from app.integrations.mail import (
    MockMail,
    OutgoingEmail,
    PostmarkMail,
    ResendMail,
    SendResult,
    SesMail,
    SmtpMail,
    build_mime,
    mail_settings,
)
from app.main import app
from app.model_parts.jobs import Job
from app.model_parts.mail import MailOutbox, MailSuppression
from app.models import Campaign, Client, Firm, Message, User
from app.security import hash_password
from app.services import mailer
from app.services.email_templates import UNSUBSCRIBE_MARK, render_text_email

PASSWORD = "mail-test-" + secrets.token_hex(6)


class Fake:
    """An adapter that answers as a named provider would."""

    simulated = False

    def __init__(self, name: str, results: list[SendResult] | None = None):
        self.name, self.results, self.sent = name, list(results or []), []

    def send(self, mail: OutgoingEmail) -> SendResult:
        self.sent.append(mail)
        if self.results:
            return self.results.pop(0)
        return SendResult("sent", provider_id=f"{self.name}-{secrets.token_hex(6)}")


@pytest.fixture(scope="module")
def firm():
    """A firm of our own with a partner login; removed with everything it owns."""
    tag = secrets.token_hex(4)
    with SessionLocal() as db:
        f = Firm(name=f"Mail Test {tag} & Co", slug=f"mailtest-{tag}", contact_email=f"office-{tag}@firm.test",
                 brand_color="#123456", phone="+91 98000 00000")
        db.add(f)
        db.flush()
        db.add(User(firm_id=f.id, email=f"partner-{tag}@firm.test", name="Mail Partner",
                    password_hash=hash_password(PASSWORD), role="partner"))
        people = [Client(firm_id=f.id, name=f"Client {i}", email=f"client{i}-{tag}@inbox.test") for i in range(3)]
        db.add_all(people)
        db.commit()
        info = {"id": f.id, "tag": tag, "email": f"partner-{tag}@firm.test", "reply_to": f.contact_email,
                "name": f.name, "clients": [p.id for p in people]}
    yield info
    with SessionLocal() as db:
        db.execute(delete(Job).where(Job.firm_id == info["id"]))
        db.execute(delete(Firm).where(Firm.id == info["id"]))
        db.commit()


@pytest.fixture(scope="module")
def office(firm) -> TestClient:
    client = TestClient(app)
    r = client.post("/api/auth/login", json={"email": firm["email"], "password": PASSWORD})
    assert r.status_code == 200, r.text
    return client


@pytest.fixture
def tidy():
    m = marks()
    yield
    remove_after(m)


@pytest.fixture
def no_throttle(monkeypatch):
    monkeypatch.setattr(mailer, "provider_rate", lambda name: 0.0)


def queue(firm_id, to, category="marketing", **kw) -> int:
    with SessionLocal() as db:
        firm = db.get(Firm, firm_id)
        html, body = render_text_email(firm, "Hello", "Dear client,\n\nA note from us.", category=category)
        row = mailer.send_email(db, firm_id, to, "Hello", html, body, category, **kw)
        db.commit()
        return row.id


def outbox(outbox_id: int) -> MailOutbox:
    with SessionLocal() as db:
        return db.get(MailOutbox, outbox_id)


def send_with(adapter, ids: list[int]) -> dict:
    with SessionLocal() as db:
        return mailer.deliver(db, ids, mailer=adapter)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# ---------------------------------------------------------------- SMTP


class Catch:
    def __init__(self, refuse: str | None = None):
        self.envelopes, self.refuse = [], refuse

    async def handle_RCPT(self, server, session, envelope, address, rcpt_options):
        if self.refuse:
            return self.refuse
        envelope.rcpt_tos.append(address)
        return "250 OK"

    async def handle_DATA(self, server, session, envelope):
        self.envelopes.append(envelope)
        return "250 Message accepted"


def self_signed(host: str = "127.0.0.1"):
    """(cert PEM, key PEM) for `host`."""
    import ipaddress

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, host)])
    cert = (
        x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(datetime.now(UTC) - timedelta(days=1)).not_valid_after(datetime.now(UTC) + timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address(host)), x509.DNSName("localhost")]),
                       critical=False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    pem = cert.public_bytes(serialization.Encoding.PEM)
    key_pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
                                serialization.NoEncryption())
    return pem, key_pem, key


@pytest.fixture
def smtp_server(tmp_path):
    from aiosmtpd.controller import Controller

    started = []

    def start(handler, tls: bool = False):
        kw = {}
        client_ctx = None
        if tls:
            pem, key_pem, _ = self_signed()
            (tmp_path / "cert.pem").write_bytes(pem)
            (tmp_path / "key.pem").write_bytes(key_pem)
            server_ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
            server_ctx.load_cert_chain(tmp_path / "cert.pem", tmp_path / "key.pem")
            kw = {"tls_context": server_ctx, "require_starttls": True}
            client_ctx = ssl.create_default_context(cafile=str(tmp_path / "cert.pem"))
        port = free_port()
        ctrl = Controller(handler, hostname="127.0.0.1", port=port, **kw)
        ctrl.start()
        started.append(ctrl)
        return port, client_ctx

    yield start
    for ctrl in started:
        ctrl.stop()


@pytest.mark.parametrize("tls", [False, True], ids=["plain", "starttls"])
def test_smtp_adapter_delivers_with_from_reply_to_and_list_unsubscribe(firm, tidy, smtp_server, tls):
    handler = Catch()
    port, ctx = smtp_server(handler, tls=tls)
    adapter = SmtpMail("127.0.0.1", port, "starttls" if tls else "none", timeout=10, ssl_context=ctx)
    to = f"reader-{firm['tag']}@inbox.test"
    oid = queue(firm["id"], to, "marketing")
    counts = send_with(adapter, [oid])
    assert counts["sent"] == 1, counts
    assert len(handler.envelopes) == 1
    env = handler.envelopes[0]
    assert env.rcpt_tos == [to]
    msg = email.message_from_bytes(env.content, policy=policy.default)
    s = mail_settings()
    assert msg["From"].addresses[0].display_name == firm["name"]
    assert msg["From"].addresses[0].addr_spec == f"{s.from_local}@{s.from_domain}"
    assert msg["Reply-To"] == firm["reply_to"]
    assert msg["List-Unsubscribe"] == f"<{mailer.one_click_url(oid)}>"
    assert msg["List-Unsubscribe-Post"] == "List-Unsubscribe=One-Click"
    html = msg.get_body(("html",)).get_content()
    assert mailer.unsubscribe_page_url(oid) in html and UNSUBSCRIBE_MARK not in html and "#123456" in html
    assert mailer.unsubscribe_page_url(oid) in msg.get_body(("plain",)).get_content()
    row = outbox(oid)
    assert row.status == "sent" and row.provider == "smtp" and row.provider_message_id and row.attempts == 1


def test_transactional_mail_has_no_unsubscribe_header(firm, tidy, smtp_server):
    handler = Catch()
    port, _ = smtp_server(handler)
    oid = queue(firm["id"], f"t-{firm['tag']}@inbox.test", "transactional")
    send_with(SmtpMail("127.0.0.1", port, "none", timeout=10), [oid])
    msg = email.message_from_bytes(handler.envelopes[0].content, policy=policy.default)
    assert msg["List-Unsubscribe"] is None and "Unsubscribe" not in msg.get_body(("html",)).get_content()


def test_smtp_refusals_fail_or_retry(firm, tidy, smtp_server):
    port, _ = smtp_server(Catch(refuse="550 5.1.1 No such user"))
    hard = queue(firm["id"], f"gone-{firm['tag']}@inbox.test", "transactional")
    assert send_with(SmtpMail("127.0.0.1", port, "none", timeout=10), [hard])["failed"] == 1
    assert outbox(hard).status == "failed" and "550" in outbox(hard).error

    port, _ = smtp_server(Catch(refuse="451 4.3.0 Try later"))
    soft = queue(firm["id"], f"busy-{firm['tag']}@inbox.test", "transactional")
    assert send_with(SmtpMail("127.0.0.1", port, "none", timeout=10), [soft])["retry"] == 1
    row = outbox(soft)
    assert row.status == "queued" and row.attempts == 1 and "try again" in row.error.lower()

    closed = free_port()  # nothing listens here
    assert SmtpMail("127.0.0.1", closed, "none", timeout=2).send(
        OutgoingEmail(to="a@b.test", from_="x <x@y.test>", subject="s", text="t")).transient is True


# ---------------------------------------------------------------- HTTP providers


def test_resend_adapter_request_and_errors():
    seen = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        to = json.loads(request.content)["to"][0]
        if to.startswith("slow"):
            return httpx.Response(429, json={"message": "Too many requests"})
        if to.startswith("bad"):
            return httpx.Response(422, json={"message": "Invalid `to` field"})
        return httpx.Response(200, json={"id": "re_123"})

    adapter = ResendMail("re_test_key", client=httpx.Client(transport=httpx.MockTransport(answer)))
    mail = OutgoingEmail(to="ok@inbox.test", from_="Firm <no-reply@mail.test>", subject="Hi", html="<p>x</p>", text="x",
                         reply_to="office@firm.test", headers={"List-Unsubscribe": "<https://u>"}, idempotency_key="outbox-9",
                         category="marketing")
    assert adapter.send(mail) == SendResult("sent", provider_id="re_123")
    body = json.loads(seen[0].content)
    assert seen[0].headers["Authorization"] == "Bearer re_test_key" and seen[0].headers["Idempotency-Key"] == "outbox-9"
    assert body["reply_to"] == "office@firm.test" and body["headers"]["List-Unsubscribe"] == "<https://u>"
    slow = adapter.send(OutgoingEmail(to="slow@inbox.test", from_="F <f@m.test>", subject="s", text="t"))
    assert slow.status == "failed" and slow.transient
    bad = adapter.send(OutgoingEmail(to="bad@inbox.test", from_="F <f@m.test>", subject="s", text="t"))
    assert bad.status == "failed" and not bad.transient and "422" in bad.error


def test_postmark_adapter_streams_and_errors():
    seen = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        if seen[-1]["To"].startswith("inactive"):
            return httpx.Response(422, json={"ErrorCode": 406, "Message": "Inactive recipient"})
        if seen[-1]["To"].startswith("down"):
            return httpx.Response(503, text="unavailable")
        return httpx.Response(200, json={"ErrorCode": 0, "MessageID": "pm-1"})

    adapter = PostmarkMail("pm-token", client=httpx.Client(transport=httpx.MockTransport(answer)))
    base = {"from_": "F <f@m.test>", "subject": "s", "text": "t", "headers": {"List-Unsubscribe": "<https://u>"}}
    assert adapter.send(OutgoingEmail(to="a@inbox.test", category="marketing", **base)).provider_id == "pm-1"
    assert adapter.send(OutgoingEmail(to="b@inbox.test", category="transactional", **base)).status == "sent"
    assert seen[0]["MessageStream"] == "broadcast" and seen[1]["MessageStream"] == "outbound"
    assert {"Name": "List-Unsubscribe", "Value": "<https://u>"} in seen[0]["Headers"]
    assert adapter.send(OutgoingEmail(to="inactive@inbox.test", **base)).transient is False
    assert adapter.send(OutgoingEmail(to="down@inbox.test", **base)).transient is True


def test_ses_adapter_sends_raw_mime_with_our_headers():
    import boto3
    from botocore.stub import ANY, Stubber

    client = boto3.client("sesv2", region_name="ap-south-1", aws_access_key_id="x", aws_secret_access_key="y")
    adapter = SesMail("ap-south-1", configuration_set="events", client=client)
    mail = OutgoingEmail(to="a@inbox.test", from_="Firm <no-reply@mail.test>", subject="s", text="t", html="<p>t</p>",
                         reply_to="office@firm.test", headers={"List-Unsubscribe": "<https://u>"})
    with Stubber(client) as stub:
        stub.add_response("send_email", {"MessageId": "ses-1"},
                          {"FromEmailAddress": mail.from_, "Destination": {"ToAddresses": [mail.to]},
                           "Content": ANY, "ConfigurationSetName": "events"})
        stub.add_client_error("send_email", service_error_code="TooManyRequestsException", http_status_code=429)
        stub.add_client_error("send_email", service_error_code="MessageRejected", http_status_code=400)
        assert adapter.send(mail) == SendResult("sent", provider_id="ses-1")
        assert adapter.send(mail).transient is True
        assert adapter.send(mail).transient is False
    raw = build_mime(mail).as_bytes()
    assert b"List-Unsubscribe: <https://u>" in raw and b"Reply-To: office@firm.test" in raw


# ---------------------------------------------------------------- queue, retries, throttle, mock


def test_send_email_queues_a_job_and_mock_marks_simulated(firm, tidy):
    oid = queue(firm["id"], f"q-{firm['tag']}@inbox.test", "transactional")
    with SessionLocal() as db:
        job = db.scalars(select(Job).where(Job.kind == "mail.send", Job.firm_id == firm["id"]).order_by(Job.id.desc())).first()
        assert job.payload == {"ids": [oid]} and job.status == "queued"
    assert outbox(oid).status == "queued"
    drain(firm["id"])
    row = outbox(oid)
    assert row.status == "simulated" and row.provider == "mock" and row.sent_at is not None
    with SessionLocal() as db:
        assert db.get(Job, job.id).status == "succeeded"
    # sending again (a retried job) does nothing
    assert send_with(MockMail(), [oid]) == {"sent": 0, "simulated": 0, "failed": 0, "suppressed": 0, "skipped": 1, "retry": 0}


def test_send_email_rejects_bad_input(firm):
    with SessionLocal() as db:
        with pytest.raises(mailer.MailInputError):
            mailer.send_email(db, firm["id"], "not-an-address", "s", None, "t", "transactional")
        with pytest.raises(mailer.MailInputError):
            mailer.send_email(db, firm["id"], "a@b.test", "s", None, "t", "newsletter")
        with pytest.raises(mailer.MailInputError):
            mailer.send_email(db, firm["id"], "a@b.test", "s", None, "t", "transactional",
                              attachments=[{"filename": "x.pdf", "content": b"0" * (10 * 1024 * 1024 + 1)}])
        db.rollback()


def test_attachments_go_out(firm, tidy, no_throttle):
    oid = queue(firm["id"], f"att-{firm['tag']}@inbox.test", "transactional",
                attachments=[{"filename": "statement.pdf", "content_type": "application/pdf", "content": b"%PDF-1.4 x"}])
    fake = Fake("resend")
    send_with(fake, [oid])
    a = fake.sent[0].attachments[0]
    assert (a.filename, a.content_type, a.content) == ("statement.pdf", "application/pdf", b"%PDF-1.4 x")


def test_transient_failures_retry_then_give_up(firm, tidy, no_throttle, monkeypatch):
    oid = queue(firm["id"], f"r-{firm['tag']}@inbox.test", "transactional")
    flaky = Fake("resend", [SendResult("failed", error="429 slow down", transient=True)])
    assert send_with(flaky, [oid])["retry"] == 1 and outbox(oid).status == "queued"
    assert send_with(flaky, [oid])["sent"] == 1 and outbox(oid).status == "sent" and outbox(oid).attempts == 2

    monkeypatch.setattr(mail_settings(), "max_attempts", 2)
    other = queue(firm["id"], f"r2-{firm['tag']}@inbox.test", "transactional")
    down = Fake("resend", [SendResult("failed", error="503", transient=True)] * 2)
    send_with(down, [other])
    send_with(down, [other])
    assert outbox(other).status == "failed" and outbox(other).attempts == 2


def test_failing_job_is_retried_by_the_queue(firm, tidy, no_throttle, monkeypatch):
    from app.integrations import mail as mail_mod

    oid = queue(firm["id"], f"j-{firm['tag']}@inbox.test", "transactional")
    monkeypatch.setattr(mail_mod, "_override", Fake("resend", [SendResult("failed", error="503", transient=True)]))
    seen = drain(firm["id"])
    assert seen["failed"] >= 1 and seen["succeeded"] >= 1 and outbox(oid).status == "sent"


def test_throttle_spaces_sends():
    name = f"t{secrets.token_hex(4)}"
    try:
        waits = [mailer.reserve_slot(name, 20.0) for _ in range(5)]  # one every 50 ms
        assert waits[0] < 0.02 and waits[-1] == pytest.approx(0.2, abs=0.06)
        assert all(b > a for a, b in zip(waits, waits[1:]))
        assert mailer.reserve_slot(name, 0) == 0
    finally:
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM mail_throttle WHERE provider = :p"), {"p": name})


def test_channels_registry():
    assert set(channels.names()) >= {"email", "sms", "whatsapp"}
    assert channels.get("sms").simulated and channels.get("whatsapp").simulated
    assert channels.get("email").simulated is (mail_settings().mode == "mock")
    with pytest.raises(KeyError):
        channels.get("pigeon")


def test_base_template_escapes_and_brands(firm):
    with SessionLocal() as db:
        f = db.get(Firm, firm["id"])
        html, body = render_text_email(f, "Hi <b>", "Dear <script>x</script>,\n\nSee https://example.test/a?b=1", category="marketing")
    assert "<script>" not in html and "&lt;script&gt;" in html and "Mail Test" in html and "&amp; Co" in html
    assert '<a href="https://example.test/a?b=1"' in html and UNSUBSCRIBE_MARK in html and UNSUBSCRIBE_MARK in body
    t_html, _ = render_text_email(f, "Hi", "x", category="transactional")
    assert UNSUBSCRIBE_MARK not in t_html


# ---------------------------------------------------------------- suppression and unsubscribe


def test_unsubscribe_stops_marketing_but_not_transactional(firm, office, tidy, no_throttle):
    public = TestClient(app)
    to = f"Unsub-{firm['tag']}@Inbox.test"
    first = queue(firm["id"], to, "marketing")
    token = mailer.unsubscribe_token(first)
    assert mailer.read_unsubscribe_token(token) == first
    assert mailer.read_unsubscribe_token(token[:-2] + "xx") is None
    assert public.get("/api/mail/unsubscribe/not-a-token").status_code == 404

    info = public.get(f"/api/mail/unsubscribe/{token}").json()
    assert info["firm"] == firm["name"] and info["unsubscribed"] is False and to not in info["address"]
    # a mail app without one-click opens the List-Unsubscribe link in a browser: it lands on the page
    opened = public.get(f"/api/mail/unsubscribe/{token}", headers={"Accept": "text/html,application/xhtml+xml,*/*;q=0.8"},
                        follow_redirects=False)
    assert opened.status_code == 303 and opened.headers["location"] == mailer.unsubscribe_page_url(first)
    assert opened.headers["location"].endswith(f"/unsubscribe/{token}") and "/api/" not in opened.headers["location"]
    # RFC 8058 one-click: a form POST with no cookie and no JSON
    r = public.post(f"/api/mail/unsubscribe/{token}", content=b"List-Unsubscribe=One-Click",
                    headers={"Content-Type": "application/x-www-form-urlencoded"})
    assert r.status_code == 200 and r.json()["unsubscribed"] is True
    assert public.post(f"/api/mail/unsubscribe/{token}").status_code == 200  # twice is fine

    # the email queued before the unsubscribe is stopped when the job reaches it
    fake = Fake("resend")
    assert send_with(fake, [first])["suppressed"] == 1 and not fake.sent
    assert queue_status(firm["id"], to.lower(), "marketing") == "suppressed"
    later = queue(firm["id"], to, "transactional")
    assert outbox(later).status == "queued" and send_with(fake, [later])["sent"] == 1

    # through the office: a campaign skips them, a reminder still reaches them
    with SessionLocal() as db:
        c = db.get(Client, firm["clients"][0])
        c.email = to
        db.commit()
    camp = office.post("/api/engage/campaigns", json={"name": "Unsub test", "subject": "News", "body": "Dear {{client_name}}",
                                                    "audience": {"client_ids": firm["clients"][:2]}}).json()
    assert office.post(f"/api/engage/campaigns/{camp['id']}/send").status_code == 202
    drain(firm["id"])
    rows = office.get(f"/api/engage/delivery?campaign_id={camp['id']}").json()["rows"]
    mine = next(r for r in rows if r["client_id"] == firm["clients"][0])
    other = next(r for r in rows if r["client_id"] == firm["clients"][1])
    assert mine["status"] == "suppressed" and "unsubscribed" in mine["error"] and other["status"] == "simulated"
    assert office.get(f"/api/engage/campaigns/{camp['id']}").json()["status"] == "sent"

    tpl = office.post("/api/engage/templates", json={"occasion": "birthday", "name": "Note", "subject": "Account note",
                                                     "body": "Dear {{client_name}}"}).json()
    # a birthday greeting is marketing: refused; resubscribing lets it through
    assert office.post(f"/api/engage/templates/{tpl['id']}/send", json={"client_id": firm["clients"][0]}).status_code == 400
    assert public.post(f"/api/mail/unsubscribe/{token}/undo").json()["unsubscribed"] is False
    assert office.post(f"/api/engage/templates/{tpl['id']}/send", json={"client_id": firm["clients"][0]}).status_code == 200
    office.delete(f"/api/engage/templates/{tpl['id']}")


def queue_status(firm_id, to, category) -> str:
    return outbox(queue(firm_id, to, category)).status


# ---------------------------------------------------------------- webhooks


def sent_row(firm_id: int, provider: str, to: str, client_id: int | None = None) -> tuple[int, str, int]:
    """(outbox id, provider message id, message id) for an email the provider has accepted."""
    with SessionLocal() as db:
        msg = Message(firm_id=firm_id, client_id=client_id, kind="campaign", channel="email", to_address=to,
                      subject="Hello", body="x", status="queued")
        db.add(msg)
        db.flush()
        row = mailer.send_email(db, firm_id, to, "Hello", "<p>x</p>", "x", "marketing", message_id=msg.id, enqueue_job=False)
        db.commit()
        msg_id = msg.id
    send_with(Fake(provider), [row.id])
    return row.id, outbox(row.id).provider_message_id, msg_id


def message_status(message_id: int) -> str:
    with SessionLocal() as db:
        return db.get(Message, message_id).status


def suppressed(firm_id: int, address: str, reason: str) -> bool:
    with SessionLocal() as db:
        return db.scalar(select(func.count()).where(
            MailSuppression.firm_id == firm_id, MailSuppression.address == address.lower(), MailSuppression.reason == reason,
        )) == 1


def svix(secret_raw: bytes, body: bytes, msg_id: str | None = None, stamp: int | None = None) -> dict:
    msg_id = msg_id or f"msg_{secrets.token_hex(8)}"
    stamp = stamp or int(time.time())
    sig = base64.b64encode(hmac.new(secret_raw, f"{msg_id}.{stamp}.".encode() + body, hashlib.sha256).digest()).decode()
    return {"svix-id": msg_id, "svix-timestamp": str(stamp), "svix-signature": f"v1,{sig}",
            "content-type": "application/json"}


def test_resend_bounce_webhook_flips_status_and_suppresses(firm, tidy, no_throttle, monkeypatch):
    raw = secrets.token_bytes(24)
    monkeypatch.setattr(mail_settings(), "resend_webhook_secret", "whsec_" + base64.b64encode(raw).decode())
    to = f"bounce-{firm['tag']}@inbox.test"
    oid, pid, mid = sent_row(firm["id"], "resend", to)
    assert message_status(mid) == "sent"
    public = TestClient(app)
    body = json.dumps({"type": "email.bounced", "created_at": "2026-11-30T10:00:00Z",
                       "data": {"email_id": pid, "to": [to], "bounce": {"type": "Permanent", "message": "No such mailbox"}}}).encode()
    headers = svix(raw, body)

    forged = {**headers, "svix-signature": "v1," + base64.b64encode(b"x" * 32).decode()}
    assert public.post("/api/mail/events/resend", content=body, headers=forged).status_code == 401
    assert public.post("/api/mail/events/resend", content=body, headers={"content-type": "application/json"}).status_code == 401
    old = svix(raw, body, stamp=int(time.time()) - 3600)
    assert public.post("/api/mail/events/resend", content=body, headers=old).status_code == 401
    assert message_status(mid) == "sent"

    r = public.post("/api/mail/events/resend", content=body, headers=headers)
    assert r.status_code == 200 and r.json()["applied"] == 1
    assert message_status(mid) == "bounced" and outbox(oid).status == "bounced" and "No such mailbox" in outbox(oid).error
    assert suppressed(firm["id"], to, "bounce")
    again = public.post("/api/mail/events/resend", content=body, headers=headers).json()
    assert again["duplicate"] == 1 and again["applied"] == 0
    # a bounced address gets no mail of any kind afterwards
    assert queue_status(firm["id"], to, "transactional") == "suppressed"

    # a later "delivered" never moves it back
    late = json.dumps({"type": "email.delivered", "data": {"email_id": pid, "to": [to]}}).encode()
    public.post("/api/mail/events/resend", content=late, headers=svix(raw, late))
    assert outbox(oid).status == "bounced"
    assert public.post("/api/mail/events/carrier-pigeon", content=b"{}").status_code == 404


def test_event_before_the_send_is_committed_is_retried_not_lost(firm, tidy, no_throttle, monkeypatch):
    raw = secrets.token_bytes(24)
    monkeypatch.setattr(mail_settings(), "resend_webhook_secret", "whsec_" + base64.b64encode(raw).decode())
    to = f"early-{firm['tag']}@inbox.test"
    pid = f"re-early-{secrets.token_hex(6)}"
    public = TestClient(app)
    body = json.dumps({"type": "email.bounced", "data": {"email_id": pid, "to": [to],
                                                         "bounce": {"type": "Permanent", "message": "No such mailbox"}}}).encode()
    headers = svix(raw, body)
    early = public.post("/api/mail/events/resend", content=body, headers=headers)
    assert early.status_code == 503 and early.headers["retry-after"] and early.json()["unmatched"] == 1
    with SessionLocal() as db:
        from app.model_parts.mail import MailEvent

        assert db.scalar(select(func.count()).where(MailEvent.event_id == headers["svix-id"])) == 0  # not consumed

    oid = queue(firm["id"], to, "transactional", enqueue_job=False)
    send_with(Fake("resend", [SendResult("sent", provider_id=pid)]), [oid])
    retry = public.post("/api/mail/events/resend", content=body, headers=headers)
    assert retry.status_code == 200 and retry.json()["applied"] == 1
    assert outbox(oid).status == "bounced" and suppressed(firm["id"], to, "bounce")
    # an event naming no email at all is acknowledged and dropped: trying again would never match
    nothing = json.dumps({"type": "contact.created", "data": {"email": to}}).encode()
    r = public.post("/api/mail/events/resend", content=nothing, headers=svix(raw, nothing))
    assert r.status_code == 200 and r.json()["ignored"] == 1


def test_postmark_webhook_needs_its_credentials(firm, tidy, no_throttle, monkeypatch):
    monkeypatch.setattr(mail_settings(), "postmark_webhook_user", "hook")
    monkeypatch.setattr(mail_settings(), "postmark_webhook_password", "s3cret")
    to = f"pm-{firm['tag']}@inbox.test"
    oid, pid, mid = sent_row(firm["id"], "postmark", to)
    public = TestClient(app)
    good = {"Authorization": "Basic " + base64.b64encode(b"hook:s3cret").decode()}
    bad = {"Authorization": "Basic " + base64.b64encode(b"hook:guess").decode()}
    delivered = json.dumps({"RecordType": "Delivery", "MessageID": pid, "Recipient": to}).encode()
    opened = json.dumps({"RecordType": "Open", "MessageID": pid, "Recipient": to}).encode()
    complaint = json.dumps({"RecordType": "SpamComplaint", "MessageID": pid, "Email": to, "ID": 77}).encode()
    assert public.post("/api/mail/events/postmark", content=delivered, headers=bad).status_code == 401
    assert public.post("/api/mail/events/postmark", content=delivered).status_code == 401
    assert public.post("/api/mail/events/postmark", content=opened, headers=good).status_code == 200
    assert public.post("/api/mail/events/postmark", content=delivered, headers=good).status_code == 200
    assert message_status(mid) == "opened" and outbox(oid).delivered_at is not None
    assert public.post("/api/mail/events/postmark", content=complaint, headers=good).json()["applied"] == 1
    assert message_status(mid) == "complained" and suppressed(firm["id"], to, "complaint")


def sns_message(key, inner: dict, version: str = "1", **extra) -> bytes:
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding

    data = {"Type": "Notification", "MessageId": secrets.token_hex(8), "TopicArn": "arn:aws:sns:ap-south-1:1:ses-events",
            "Message": json.dumps(inner), "Timestamp": "2026-11-30T10:00:00.000Z", "SignatureVersion": version,
            "SigningCertURL": "https://sns.ap-south-1.amazonaws.com/SimpleNotificationService-abc.pem", **extra}
    keys = ("Message", "MessageId", "Subject", "Timestamp", "TopicArn", "Type")
    signed = "".join(f"{k}\n{data[k]}\n" for k in keys if k in data).encode()
    algo = hashes.SHA1() if version == "1" else hashes.SHA256()
    data["Signature"] = base64.b64encode(key.sign(signed, padding.PKCS1v15(), algo)).decode()
    return json.dumps(data).encode()


def test_ses_sns_webhook_is_verified(firm, tidy, no_throttle, monkeypatch):
    from app.integrations import mail as mail_mod

    pem, _, key = self_signed()
    fetched = []
    monkeypatch.setattr(mail_mod, "fetch_sns_certificate", lambda url: fetched.append(url) or pem)
    monkeypatch.setattr(mail_settings(), "ses_topic_arn", "arn:aws:sns:ap-south-1:1:ses-events")
    to = f"ses-{firm['tag']}@inbox.test"
    oid, pid, mid = sent_row(firm["id"], "ses", to)
    public = TestClient(app)

    delivery = sns_message(key, {"eventType": "Delivery", "mail": {"messageId": pid, "destination": [to]},
                                 "delivery": {"recipients": [to]}}, version="2")
    assert public.post("/api/mail/events/ses", content=delivery).json()["applied"] == 1
    assert message_status(mid) == "delivered" and fetched[0].startswith("https://sns.ap-south-1.amazonaws.com/")

    bounce = {"eventType": "Bounce", "mail": {"messageId": pid},
              "bounce": {"bounceType": "Permanent", "bounceSubType": "General", "bouncedRecipients": [{"emailAddress": to}]}}
    forged = json.loads(sns_message(key, bounce))
    forged["Message"] = forged["Message"].replace("Permanent", "Transient")  # changed after signing
    assert public.post("/api/mail/events/ses", content=json.dumps(forged).encode()).status_code == 401
    elsewhere = sns_message(key, bounce, SigningCertURL="https://evil.example.com/cert.pem")
    assert public.post("/api/mail/events/ses", content=elsewhere).status_code == 401
    other_topic = sns_message(key, bounce, TopicArn="arn:aws:sns:ap-south-1:2:someone-else")
    assert public.post("/api/mail/events/ses", content=other_topic).status_code == 401
    # with no topic set, a genuinely signed message from anyone's topic would pass; so nothing is accepted
    monkeypatch.setattr(mail_settings(), "ses_topic_arn", "")
    assert public.post("/api/mail/events/ses", content=sns_message(key, bounce)).status_code == 401
    monkeypatch.setattr(mail_settings(), "ses_topic_arn", "arn:aws:sns:ap-south-1:1:ses-events")
    # an event that names another address than the email went to suppresses nobody
    victim = f"victim-{firm['tag']}@inbox.test"
    aimed = {**bounce, "bounce": {**bounce["bounce"], "bouncedRecipients": [{"emailAddress": victim}]}}
    r = public.post("/api/mail/events/ses", content=sns_message(key, aimed))
    assert r.status_code == 200 and r.json()["ignored"] == 1 and r.json()["applied"] == 0
    assert message_status(mid) == "delivered" and not suppressed(firm["id"], victim, "bounce")

    assert public.post("/api/mail/events/ses", content=sns_message(key, bounce)).json()["applied"] == 1
    assert message_status(mid) == "bounced" and suppressed(firm["id"], to, "bounce")

    # a transient bounce is recorded but changes nothing
    soft_to = f"ses-soft-{firm['tag']}@inbox.test"
    soft_oid, soft_pid, soft_mid = sent_row(firm["id"], "ses", soft_to)
    soft = {"eventType": "Bounce", "mail": {"messageId": soft_pid},
            "bounce": {"bounceType": "Transient", "bouncedRecipients": [{"emailAddress": soft_to}]}}
    assert public.post("/api/mail/events/ses", content=sns_message(key, soft)).status_code == 200
    assert message_status(soft_mid) == "sent" and not suppressed(firm["id"], soft_to, "bounce")


# ---------------------------------------------------------------- a big campaign


def test_five_thousand_recipient_campaign_returns_at_once_and_jobs_send_it(firm, office, tidy):
    with SessionLocal() as db:
        db.execute(insert(Client), [{"firm_id": firm["id"], "name": f"Bulk {i:04d}", "email": f"bulk{i}-{firm['tag']}@inbox.test",
                                     "city": f"Bulkpur {firm['tag']}"} for i in range(5000)])
        db.commit()
    audience = {"city": f"Bulkpur {firm['tag']}"}
    camp = office.post("/api/engage/campaigns", json={"name": "Big one", "subject": "Hello {{client_name}}",
                                                    "body": "Dear {{client_name}},\n\n{{firm_name}}", "audience": audience}).json()
    started = time.monotonic()
    r = office.post(f"/api/engage/campaigns/{camp['id']}/send")
    took = time.monotonic() - started
    assert r.status_code == 202 and r.json()["queued"] == 5000 and r.json()["status"] == "sending", r.text
    assert took < 2.0, took
    with SessionLocal() as db:
        assert db.scalar(select(func.count()).where(Message.campaign_id == camp["id"])) == 0  # nothing sent in the request
    assert office.post(f"/api/engage/campaigns/{camp['id']}/send").status_code == 400  # goes out once

    seen = drain(firm["id"])
    assert seen["failed"] == 0 and seen["succeeded"] == 1 + 50  # the fan-out, then 50 batches of 100
    with SessionLocal() as db:
        by_status = dict(db.execute(select(Message.status, func.count()).where(Message.campaign_id == camp["id"])
                                    .group_by(Message.status)).all())
        assert by_status == {"simulated": 5000}
        assert db.get(Campaign, camp["id"]).status == "sent"
    report = office.get(f"/api/engage/delivery?campaign_id={camp['id']}").json()
    line = next(c for c in report["campaigns"] if c["id"] == camp["id"])
    assert line["simulated"] == 5000 and line["delivered"] == 0 and line["sent"] == 0 and report["simulated"] is True
    status = office.get("/api/engage/status").json()
    assert status["simulated"] is True and status["mail_mode"] == "mock"


def test_campaign_is_not_sent_while_its_recipients_are_still_being_written(firm, office, tidy, monkeypatch):
    from app.services import engage

    monkeypatch.setattr(engage, "CHUNK", 1)
    camp = office.post("/api/engage/campaigns", json={"name": "Fan-out order", "subject": "Hi", "body": "Dear {{client_name}}",
                                                    "audience": {"client_ids": firm["clients"]}}).json()
    assert office.post(f"/api/engage/campaigns/{camp['id']}/send").status_code == 202

    def batches() -> int:
        with SessionLocal() as db:
            return db.scalar(select(func.count()).where(Job.firm_id == firm["id"], Job.kind == "mail.send",
                                                        Job.status.in_(("queued", "running", "failed")))) or 0

    calls = []

    def dies_part_way():
        calls.append(batches())
        if len(calls) == 2:
            raise RuntimeError("worker lost")

    with SessionLocal() as db, pytest.raises(RuntimeError):
        engage.fan_out_campaign(db, firm["id"], camp["id"], check=dies_part_way)
    assert calls == [0, 0]  # one recipient written, yet no batch queued that could finish the campaign early
    with SessionLocal() as db:
        assert db.get(Campaign, camp["id"]).status == "sending"
        assert db.scalar(select(func.count()).where(Message.campaign_id == camp["id"])) == 1

    # the job's retry writes the rest and queues every email, the earlier one included
    seen = drain(firm["id"])
    assert seen["failed"] == 0
    with SessionLocal() as db:
        statuses = list(db.scalars(select(Message.status).where(Message.campaign_id == camp["id"])))
        assert sorted(statuses) == ["simulated"] * len(firm["clients"])
        assert db.get(Campaign, camp["id"]).status == "sent"


def test_live_mode_hides_sample_data(partner, monkeypatch):
    """With a real provider, the seeded sample campaign (statuses no provider ever reported) is left out."""
    monkeypatch.setattr(mail_settings(), "mode", "postmark")
    monkeypatch.setattr(mail_settings(), "postmark_server_token", "pm-token")
    report = partner.get("/api/engage/delivery").json()
    assert report["simulated"] is False
    assert not any(c["name"] == "Year-end tax planning" for c in report["campaigns"])
    assert not any(r["sample"] for r in report["rows"])
    assert not any(c["name"] == "Year-end tax planning" for c in partner.get("/api/engage/campaigns").json())
    assert partner.get("/api/engage/status").json()["simulated"] is False
