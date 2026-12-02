"""RTA level 2: registrar mail through the firm's inbound address (provider webhooks) or IMAP polling.

Every test runs inside one database transaction that is rolled back at the end, and files are kept in a
temporary folder, so nothing these tests make is committed. Jobs are run by calling their handlers with
the test's session. No real mail server or provider is contacted: webhooks are signed locally, the SES
certificate is a throwaway one made here, IMAP is the in-memory `FakeImap`, and DKIM keys are answered
from a fake DNS (`authn.use_dns`) holding a key made here.

Mail is DKIM-signed for its sender's domain by default, because headers inside a mail (its own
Authentication-Results, Received-SPF, Return-Path) are never believed.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import importlib.util
import json
import secrets
import random
import time
import uuid
from datetime import UTC, date, datetime, timedelta
from email.message import EmailMessage
from email.policy import SMTP
from pathlib import Path

import dkim
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app.db import engine, get_db
from app.integrations import inbound_providers as providers
from app.integrations.storage import LocalDisk, use_storage
from app.jobs import registry
from app.jobs.registry import JobContext
from app.main import app
from app.model_parts.inbound_mail import InboundAddress, InboundAttachment, InboundMessage, InboundSettings
from app.model_parts.jobs import Job
from app.model_parts.rta_intake import RtaPassword
from app.model_parts.sessions import UserMfa, UserSession
from app.models import Arn, Client, Firm, Folio, RtaUpload, Scheme, Transaction, User
from app.security import hash_password
from app.services.inbound import authn, imap_poll, mime, service

_spec = importlib.util.spec_from_file_location("rta_make_fixtures_p17", Path(__file__).parent / "fixtures" / "rta_files" / "make_fixtures.py")
mf = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mf)

SECRET = "test-inbound-secret"
PASSWORD = "p17-inbound-horse-42"

# one signing key for every domain in these tests: what matters is which d= a signature names
_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
KEY_PEM = _KEY.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
                             serialization.NoEncryption())
_PUB = base64.b64encode(_KEY.public_key().public_bytes(serialization.Encoding.DER,
                                                       serialization.PublicFormat.SubjectPublicKeyInfo))
DNS_LOOKUPS: list[bytes] = []


def fake_dns(name: bytes, timeout: int = 5) -> bytes | None:
    DNS_LOOKUPS.append(name)
    if name.startswith(b"s1._domainkey."):
        return b"v=DKIM1; k=rsa; p=" + _PUB
    return None


def dkim_sign(raw: bytes, domain: str, **extra) -> bytes:
    headers = [b"from", b"to", b"subject", b"message-id", b"date"]
    return dkim.sign(raw, b"s1", domain.encode(), KEY_PEM, include_headers=headers, **extra) + raw


@pytest.fixture(autouse=True)
def sandbox(tmp_path, monkeypatch):
    monkeypatch.setenv("INBOUND_HMAC_SECRET", SECRET)
    monkeypatch.setenv("INBOUND_IMAP_LIVE", "false")
    authn.use_dns(fake_dns)
    connection = engine.connect()
    outer = connection.begin()
    session = Session(bind=connection, join_transaction_mode="create_savepoint", expire_on_commit=False)

    def override():
        yield session

    app.dependency_overrides[get_db] = override
    use_storage(LocalDisk(tmp_path / "files"))
    yield session
    authn.use_dns(None)
    use_storage(None)
    app.dependency_overrides.pop(get_db, None)
    session.close()
    outer.rollback()
    connection.close()


# ---------------------------------------------------------------- helpers

def firm_of(db: Session) -> int:
    from app.config import settings

    return db.scalar(select(User.firm_id).where(User.email == settings.seed_partner_email))


def holding(db: Session, firm_id: int):
    row = db.execute(
        select(Folio, Scheme, Client)
        .join(Client, Client.id == Folio.client_id).join(Transaction, Transaction.folio_id == Folio.id)
        .join(Scheme, Scheme.id == Transaction.scheme_id)
        .where(Client.firm_id == firm_id, Scheme.isin.is_not(None), Client.pan.is_not(None), Scheme.amc_id == Folio.amc_id)
        .group_by(Folio.id, Scheme.id, Client.id).order_by(Folio.id, Scheme.id).limit(1)
    ).one()
    arn = db.scalar(select(Arn.code).where(Arn.firm_id == firm_id).order_by(Arn.is_primary.desc(), Arn.id).limit(1))
    return (*row, arn)


WBR2_FIELDS = [
    ("USRTRXNO", "C", 14, 0), ("TRXNNO", "C", 14, 0), ("FOLIO_NO", "C", 20, 0), ("PRODCODE", "C", 8, 0),
    ("SCHEME_COD", "C", 8, 0), ("ISIN", "C", 12, 0), ("INVNAME", "C", 40, 0), ("PANNO", "C", 10, 0),
    ("TRADDATE", "D", 8, 0), ("TRXNTYPE", "C", 6, 0), ("TRXNMODE", "C", 2, 0), ("TRXN_NATUR", "C", 30, 0),
    ("UNITS", "N", 16, 4), ("AMOUNT", "N", 16, 2), ("NAV", "N", 12, 4), ("BROKCODE", "C", 14, 0),
]


def cams_zip(db: Session, firm_id: int, password: str) -> bytes:
    """A password zip with a WBR2 DBF of two new transactions on one of the firm's folios."""
    folio, scheme, client, arn = holding(db, firm_id)
    serial = secrets.randbelow(10**9)
    nav = float(scheme.nav or 10)
    day = date.today() - timedelta(days=3)
    rows = []
    for i, (kind, nature, amount) in enumerate([("P", "Purchase", 5000), ("SIN", "Systematic Investment", 2500)]):
        rows.append({
            "USRTRXNO": f"6{serial}{i:02d}", "TRXNNO": f"5{serial}{i:02d}", "FOLIO_NO": folio.folio_no, "PRODCODE": "",
            "SCHEME_COD": "", "ISIN": scheme.isin, "INVNAME": client.name, "PANNO": client.pan,
            "TRADDATE": (day - timedelta(days=i)).isoformat(), "TRXNTYPE": kind, "TRXNMODE": "N", "TRXN_NATUR": nature,
            "UNITS": f"{amount / nav:.4f}", "AMOUNT": f"{amount:.2f}", "NAV": f"{nav:.4f}", "BROKCODE": arn,
        })
    return mf.aes_zip({"WBR2_INBOUND.dbf": mf.write_dbf(WBR2_FIELDS, rows)}, password)


def mail(to: str, *, sender: str = "donotreply@camsonline.com", auth: str | None = "default", subject: str = "WBR2 mailback",
         message_id: str | None = None, attachments: list[tuple[str, bytes]] = (), body: str = "Please find attached.",
         sign_as: str | None = "sender") -> bytes:
    """A mail, DKIM-signed for the sender's domain (sign_as="sender"), another domain, or not at all (None).
    `auth` adds an Authentication-Results header, which only a trusted IMAP server's would be believed."""
    domain = sender.rsplit("@", 1)[1]
    msg = EmailMessage()
    if auth == "default":
        auth = f"mx.test; spf=pass smtp.mailfrom={domain}; dkim=pass header.d={domain}; dmarc=pass header.from={domain}"
    if auth:
        msg["Authentication-Results"] = auth
    msg["From"] = f"Mailback <{sender}>"
    msg["To"] = to
    msg["Subject"] = subject
    msg["Message-ID"] = message_id or f"<{secrets.token_hex(10)}@{domain}>"
    msg["Date"] = "Mon, 30 Nov 2026 09:00:00 +0530"
    msg.set_content(body)
    for name, data in attachments:
        msg.add_attachment(data, maintype="application", subtype="zip", filename=name)
    raw = msg.as_bytes(policy=SMTP)
    if sign_as:
        raw = dkim_sign(raw, domain if sign_as == "sender" else sign_as)
    return raw


def address_of(client) -> str:
    r = client.get("/api/inbound")
    assert r.status_code == 200, r.text
    return r.json()["address"]


def post_generic(client, raw: bytes, secret: str = SECRET, **extra):
    headers = {"Content-Type": "message/rfc822", **providers.sign(secret, raw), **extra}
    return client.post("/api/inbound/hooks/generic", content=raw, headers=headers)


def run_job(db: Session, job_id: int) -> dict:
    job = db.get(Job, job_id)
    ctx = JobContext(job_id=job.id, kind=job.kind, firm_id=job.firm_id, payload=job.payload, attempt=1, db=db)
    return registry.get(job.kind).fn(ctx)


def two_step_partner(db: Session, firm_id: int, confirmed: datetime | None = None) -> TestClient:
    """A partner of the firm with two-step verification on, signed in, the code confirmed at `confirmed`
    (now by default)."""
    user = User(firm_id=firm_id, email=f"p17-{uuid.uuid4().hex[:10]}@demo.test", name="P17 Partner", role="partner",
                password_hash=hash_password(PASSWORD), is_active=True)
    db.add(user)
    db.commit()
    c = TestClient(app, client=(f"203.0.113.{random.randint(1, 254)}", 50000))
    r = c.post("/api/auth/login", json={"email": user.email, "password": PASSWORD})
    assert r.status_code == 200 and "mfa" not in r.json(), r.text
    db.add(UserMfa(user_id=user.id, secret="JBSWY3DPEHPK3PXP", enabled_at=datetime.now(UTC)))
    for row in db.scalars(select(UserSession).where(UserSession.user_id == user.id)):
        row.mfa_at = confirmed or datetime.now(UTC)
    db.commit()
    return c


def latest(db: Session, firm_id: int) -> InboundMessage:
    return db.scalar(select(InboundMessage).where(InboundMessage.firm_id == firm_id).order_by(InboundMessage.id.desc()).limit(1))


def second_firm(db: Session) -> tuple[int, str]:
    firm = Firm(name="Inbound second firm", slug=f"inb-{secrets.token_hex(3)}")
    db.add(firm)
    db.flush()
    db.add(Arn(firm_id=firm.id, code=f"ARN-{secrets.randbelow(10**6):06d}", holder_name="B", is_primary=True))
    db.flush()
    return firm.id, service.full_address(service.current_address(db, firm.id).local_part)


# ---------------------------------------------------------------- the acceptance path

def test_a_cams_password_zip_posted_to_the_webhook_imports_into_the_right_firm_only_and_once(partner, sandbox):
    db = sandbox
    firm_a = firm_of(db)
    firm_b, address_b = second_firm(db)
    db.add(RtaPassword(firm_id=firm_a, rta="CAMS", label="CAMS mailback", secret="inbound-zip-9", hint="-9"))
    db.add(RtaPassword(firm_id=firm_b, rta="ANY", label="B", secret="b-only-pass", hint="ss"))
    db.commit()
    address_a = address_of(partner)
    assert address_a.endswith("@" + providers.config().domain) and address_a != address_b

    raw = mail(address_a, attachments=[("WBR2.zip", cams_zip(db, firm_a, "inbound-zip-9"))])
    r = post_generic(partner, raw)
    assert r.status_code == 200, r.text
    assert r.json() == {"accepted": 1, "duplicates": 0, "unknown_recipient": False}
    msg = db.scalar(select(InboundMessage).where(InboundMessage.firm_id == firm_a).order_by(InboundMessage.id.desc()).limit(1))
    assert msg.status == "received" and msg.channel == "webhook" and msg.provider == "generic" and msg.job_id
    assert msg.raw_file_id and partner.get(f"/api/files/{msg.raw_file_id}").json()["kind"] == "inbound_mime"
    assert db.scalar(select(func.count()).select_from(InboundMessage).where(InboundMessage.firm_id == firm_b)) == 0

    result = run_job(db, msg.job_id)
    assert result["status"] == "imported", result
    att = db.scalar(select(InboundAttachment).where(InboundAttachment.message_id == msg.id))
    assert att.status == "imported" and att.upload_id and "2 imported" in att.detail
    upload = db.get(RtaUpload, att.upload_id)
    assert upload.firm_id == firm_a and upload.source == "inbound" and upload.imported == 2 and upload.rta == "CAMS"
    firms = set(db.scalars(select(Client.firm_id).join(Transaction, Transaction.client_id == Client.id)
                           .where(Transaction.upload_id == upload.id)))
    assert firms == {firm_a}
    assert db.get(RtaPassword, db.scalar(select(RtaPassword.id).where(RtaPassword.firm_id == firm_a))).last_used_at

    # the inbox log shows it, attachment by attachment
    log = partner.get("/api/inbound/messages").json()
    row = next(m for m in log if m["id"] == msg.id)
    assert row["status"] == "imported" and row["attachments"][0]["status"] == "imported"
    assert row["spf"] == "none" and row["dkim"] == "pass"  # no relay verdict: DKIM of camsonline.com checked by us
    assert db.get(InboundMessage, msg.id).verdict["own_dkim"] == {"result": "pass", "domains": ["camsonline.com"]}

    # the same Message-ID again: received once, processed once
    again = post_generic(partner, raw)
    assert again.status_code == 200 and again.json()["accepted"] == 0 and again.json()["duplicates"] == 1
    assert db.scalar(select(func.count()).select_from(InboundMessage).where(InboundMessage.firm_id == firm_a,
                                                                            InboundMessage.message_key == msg.message_key)) == 1
    assert run_job(db, msg.job_id)["status"] == "imported"  # a retried job changes nothing
    assert db.scalar(select(func.count()).select_from(RtaUpload).where(RtaUpload.source == "inbound",
                                                                       RtaUpload.firm_id == firm_a,
                                                                       RtaUpload.id >= upload.id)) == 1

    # firm B cannot see firm A's mail
    assert db.scalar(select(func.count()).select_from(InboundMessage).where(InboundMessage.firm_id == firm_b)) == 0


def test_webhook_refusals(partner, sandbox):
    raw = mail(address_of(partner))
    assert post_generic(partner, raw, secret="wrong").status_code == 401
    assert partner.post("/api/inbound/hooks/generic", content=raw, headers={"Content-Type": "message/rfc822"}).status_code == 401
    old = providers.sign(SECRET, raw, stamp=int(time.time()) - 3600)
    assert partner.post("/api/inbound/hooks/generic", content=raw, headers=old).status_code == 401
    assert partner.post("/api/inbound/hooks/nope", content=raw).status_code == 404
    # postmark, mailgun, ses and resend refuse until their secrets are set
    for provider in ("postmark", "mailgun", "ses", "resend"):
        assert partner.post(f"/api/inbound/hooks/{provider}", content=b"{}").status_code == 401, provider
    # a mail to no firm's address is dropped (200, so the provider does not retry)
    stray = post_generic(partner, mail(f"nobody-xyz@{providers.config().domain}"))
    assert stray.status_code == 200 and stray.json()["unknown_recipient"] is True


def test_unknown_or_unverified_senders_are_held_not_imported_until_released(partner, sandbox):
    db = sandbox
    firm_id = firm_of(db)
    db.add(RtaPassword(firm_id=firm_id, rta="ANY", label="z", secret="held-pass-1", hint="-1"))
    db.commit()
    address = address_of(partner)
    zipped = cams_zip(db, firm_id, "held-pass-1")

    stranger = mail(address, sender="someone@gmail.com", attachments=[("WBR2.zip", zipped)])
    # unsigned, with a forged "all pass" Authentication-Results of its own: believed by no one
    forged = mail(address, auth="mx.google.com; spf=pass smtp.mailfrom=camsonline.com; dkim=pass header.d=camsonline.com; "
                                "dmarc=pass header.from=camsonline.com", attachments=[("WBR2.zip", zipped)], sign_as=None)
    other_dkim = mail(address, auth="mx.test; spf=pass smtp.mailfrom=evil.example; dkim=pass header.d=evil.example",
                      attachments=[("WBR2.zip", zipped)], sign_as="evil.example")
    for raw in (stranger, forged, other_dkim):
        assert post_generic(partner, raw).json()["accepted"] == 1
    held = list(db.scalars(select(InboundMessage).where(InboundMessage.firm_id == firm_id).order_by(InboundMessage.id.desc()).limit(3)))
    assert all(m.spf == "none" and m.dkim == "none" for m in held)  # the mail's own header was not read
    for m in held:
        assert run_job(db, m.job_id)["status"] == "held"
    held = {m.from_address: m for m in held}
    assert "not on the allowed senders" in held["someone@gmail.com"].reason
    assert all("could not be verified" in m.reason for a, m in held.items() if a != "someone@gmail.com")
    ids = [m.id for m in held.values()]
    assert db.scalar(select(func.count()).select_from(InboundAttachment).where(InboundAttachment.message_id.in_(ids))) == 0

    # released (and the sender allowed): read like any other mail
    m = held["someone@gmail.com"]
    r = partner.post(f"/api/inbound/messages/{m.id}/release", json={"allow_sender": True})
    assert r.status_code == 200, r.text
    assert run_job(db, r.json()["job_id"])["status"] == "imported"
    assert "someone@gmail.com" in partner.get("/api/inbound").json()["senders"]["extra"]
    assert partner.post(f"/api/inbound/messages/{m.id}/release", json={}).status_code == 409
    assert partner.post(f"/api/inbound/messages/{held['donotreply@camsonline.com'].id}/dismiss").json()["status"] in ("dismissed",)


def test_a_gmail_forwarding_confirmation_is_shown_with_its_link_and_never_opened(partner, sandbox, monkeypatch):
    import httpx

    def no_network(*a, **k):
        raise AssertionError("no request may be made")

    monkeypatch.setattr(httpx, "get", no_network)
    monkeypatch.setattr(httpx, "post", no_network)
    db = sandbox
    address = address_of(partner)
    link = "https://mail-settings.google.com/mail/vf-%5BABC123%5D-xyz"
    raw = mail(address, sender="forwarding-noreply@google.com",
               subject="(#912345678) Gmail Forwarding Confirmation - Receive Mail from agent@gmail.com",
               body=f"agent@gmail.com has requested to automatically forward mail to your email address.\n"
                    f"Confirmation code: 912345678\n\nTo allow, please click the link below:\n{link}\n")
    assert post_generic(partner, raw).json()["accepted"] == 1
    m = db.scalar(select(InboundMessage).where(InboundMessage.firm_id == firm_of(db)).order_by(InboundMessage.id.desc()).limit(1))
    assert run_job(db, m.job_id)["status"] == "confirm_forwarding"
    shown = partner.get(f"/api/inbound/messages/{m.id}").json()
    assert shown["confirm_link"] == link and shown["confirm_code"] == "912345678"

    # the same mail, not verified as Google's: held, and its link is not shown
    fake = mail(address, sender="forwarding-noreply@google.com", auth="mx.google.com; spf=pass smtp.mailfrom=google.com",
                subject="(#1) Gmail Forwarding Confirmation", body=f"click {link}", sign_as=None)
    post_generic(partner, fake)
    m2 = db.scalar(select(InboundMessage).where(InboundMessage.firm_id == firm_of(db)).order_by(InboundMessage.id.desc()).limit(1))
    run_job(db, m2.job_id)
    shown2 = partner.get(f"/api/inbound/messages/{m2.id}").json()
    assert shown2["status"] == "held" and shown2["confirm_link"] is None


# ---------------------------------------------------------------- IMAP

def test_imap_polling_imports_new_mail_skips_seen_mail_and_keeps_the_password_secret(partner, sandbox):
    db = sandbox
    firm_id = firm_of(db)
    db.add(RtaPassword(firm_id=firm_id, rta="CAMS", label="imap", secret="imap-zip-5", hint="-5"))
    db.commit()

    editor = two_step_partner(db, firm_id)
    saved = editor.put("/api/inbound/imap", json={"host": "imap.example.in", "port": 993, "user": "agent@example.in",
                                                    "password": "app-pass-secret-77", "folder": "INBOX",
                                                    "processed_action": "label", "processed_folder": "MFD Office/Imported"})
    assert saved.status_code == 200, saved.text
    assert "app-pass-secret-77" not in saved.text and saved.json()["password_set"] is True
    overview = partner.get("/api/inbound")
    assert "app-pass-secret-77" not in overview.text and overview.json()["imap"]["password_set"] is True
    stored = db.execute(text("SELECT imap_password FROM inbound_settings WHERE firm_id = :f"), {"f": firm_id}).scalar()
    assert stored and "app-pass-secret-77" not in stored
    assert db.get(InboundSettings, firm_id).imap_password == "app-pass-secret-77"  # decrypts for the poller only
    # saving again without a password keeps it
    again = editor.put("/api/inbound/imap", json={"host": "imap.example.in", "user": "agent@example.in", "folder": "INBOX"})
    assert again.status_code == 200 and db.get(InboundSettings, firm_id).imap_password == "app-pass-secret-77"

    to = "agent@example.in"
    cams = mail(to, attachments=[("WBR2.zip", cams_zip(db, firm_id, "imap-zip-5"))])
    personal = mail(to, sender="friend@gmail.com", subject="Dinner?")
    fake = imap_poll.FakeImap([personal, cams], uidvalidity=11, password="app-pass-secret-77")
    def connect(s):
        fake.login(s.imap_user, s.imap_password)
        return fake


    first = imap_poll.poll(db, firm_id, connect=connect)
    assert first["found"] == 1 and first["new"] == 1 and first["imported"] == 1 and first["marked"] == 1, first
    assert fake.fetched == [2]  # the personal mail was never downloaded
    assert "MfdImported" in fake.folders["INBOX"][2]["flags"]
    s = db.get(InboundSettings, firm_id)
    assert (s.imap_uidvalidity, s.imap_last_uid, s.imap_last_error) == (11, 2, None)
    m = db.scalar(select(InboundMessage).where(InboundMessage.firm_id == firm_id, InboundMessage.channel == "imap"))
    assert m.status == "imported" and m.imap_uid == 2
    upload_id = db.scalar(select(InboundAttachment.upload_id).where(InboundAttachment.message_id == m.id))
    assert db.get(RtaUpload, upload_id).imported == 2

    # nothing new: nothing fetched
    second = imap_poll.poll(db, firm_id, connect=connect)
    assert second["found"] == 0 and fake.fetched == [2]

    # new mail: only it is fetched; a mail already received by the webhook (same Message-ID) is not read again
    forwarded = mail(service.full_address(service.current_address(db, firm_id).local_part),
                     attachments=[("WBR2.zip", cams_zip(db, firm_id, "imap-zip-5"))], message_id="<same-mail-1@camsonline.com>")
    assert post_generic(partner, forwarded).json()["accepted"] == 1
    fake.add(mail(to, attachments=[("WBR2.zip", b"PK-ignored")], message_id="<same-mail-1@camsonline.com>"))
    third = imap_poll.poll(db, firm_id, connect=connect)
    assert third["found"] == 1 and third["seen"] == 1 and third["new"] == 0 and fake.fetched == [2, 3]

    # the folder was rebuilt (new UIDVALIDITY): read from the start, Message-IDs stop any repeat
    fake.uidvalidity = 12
    fourth = imap_poll.poll(db, firm_id, connect=connect)
    assert fourth["found"] == 2 and fourth["new"] == 0 and fourth["seen"] == 2
    assert db.scalar(select(func.count()).select_from(InboundMessage).where(InboundMessage.firm_id == firm_id,
                                                                            InboundMessage.channel == "imap")) == 1

    # a wrong password is reported, not raised
    s.imap_password = "wrong"
    db.commit()
    bad = imap_poll.poll(db, firm_id, connect=connect)
    assert "refused" in bad["error"] and db.get(InboundSettings, firm_id).imap_last_error


def test_imap_move_and_gmail_labels_and_the_schedule(partner, sandbox):
    db = sandbox
    firm_id = firm_of(db)
    db.add(RtaPassword(firm_id=firm_id, rta="CAMS", label="m", secret="move-pass-3", hint="-3"))
    s = service.settings_of(db, firm_id, create=True)
    s.imap_enabled, s.imap_host, s.imap_user, s.imap_password = True, "imap.gmail.com", "a@gmail.com", "pw"
    s.imap_processed_action, s.imap_processed_folder = "move", "Registrar/Done"
    db.commit()
    fake = imap_poll.FakeImap([mail("a@gmail.com", attachments=[("x.zip", cams_zip(db, firm_id, "move-pass-3"))])], move=False)
    assert imap_poll.poll(db, firm_id, connect=lambda _: fake)["marked"] == 1
    assert 1 in fake.folders["Registrar/Done"] and 1 not in fake.folders["INBOX"]

    s.imap_processed_action, s.imap_last_uid = "label", 0
    db.commit()
    gmail = imap_poll.FakeImap([mail("a@gmail.com", attachments=[("x.zip", cams_zip(db, firm_id, "move-pass-3"))])], gmail=True)
    assert imap_poll.poll(db, firm_id, connect=lambda _: gmail)["marked"] == 1
    assert "Registrar/Done" in gmail.folders["INBOX"][1]["labels"]

    # the 15-minute schedule queues one poll per firm with IMAP on; the simulated mailbox finds nothing
    ctx = JobContext(job_id=0, kind="inbound.imap_poll_all", firm_id=None, payload={}, attempt=1, db=db)
    out = registry.get("inbound.imap_poll_all").fn(ctx)
    job = next(db.get(Job, j) for j in out["jobs"] if db.get(Job, j).firm_id == firm_id)
    result = run_job(db, job.id)
    assert result["simulated"] is True and result["found"] == 0
    check = two_step_partner(db, firm_id).post("/api/inbound/imap/check").json()
    assert check["ok"] is True and check["simulated"] is True


# ---------------------------------------------------------------- send test, addresses, access

def test_send_test_reads_a_synthetic_file_through_the_path_and_imports_nothing(partner, sandbox):
    db = sandbox
    firm_id = firm_of(db)
    db.add(RtaPassword(firm_id=firm_id, rta="CAMS", label="t", secret="test-zip-4", hint="-4"))
    db.commit()
    before = db.scalar(select(func.count()).select_from(Transaction))
    r = partner.post("/api/inbound/test")
    assert r.status_code == 200, r.text
    result = run_job(db, r.json()["job_id"])
    assert result["status"] == "tested", result
    m = partner.get(f"/api/inbound/messages/{r.json()['message_id']}").json()
    assert m["channel"] == "test" and m["attachments"][0]["status"] == "tested"
    assert "zip password" in m["attachments"][0]["detail"] and "nothing was imported" in m["attachments"][0]["detail"]
    assert db.scalar(select(func.count()).select_from(Transaction)) == before


def test_rotating_the_address_keeps_the_old_one_for_the_grace_period(partner, sandbox):
    db = sandbox
    old = address_of(partner)
    r = partner.post("/api/inbound/address/rotate")
    assert r.status_code == 200, r.text
    new = r.json()["address"]
    assert new != old and partner.get("/api/inbound").json()["previous"][0]["address"] == old
    assert post_generic(partner, mail(old)).json()["accepted"] == 1
    assert post_generic(partner, mail(new)).json()["accepted"] == 1
    row = db.scalar(select(InboundAddress).where(InboundAddress.local_part == old.split("@")[0]))
    row.accept_until = datetime.now(UTC) - timedelta(minutes=1)
    db.commit()
    assert post_generic(partner, mail(old)).json()["unknown_recipient"] is True


def test_senders_validation_and_access(partner, investor, sandbox):
    db = sandbox
    assert partner.put("/api/inbound/senders", json={"extra": ["not a domain"]}).status_code == 422
    ok = partner.put("/api/inbound/senders", json={"extra": ["Ops@Example.in", "mailer.example.com", "camsonline.com"]})
    assert ok.json()["extra"] == ["ops@example.in", "mailer.example.com"]
    assert service.sender_allowed("x@sub.mailer.example.com", service.allowed_senders(db, firm_of(db)))
    assert not service.sender_allowed("other@example.in", service.allowed_senders(db, firm_of(db)))
    for method, path in (("get", "/api/inbound"), ("get", "/api/inbound/messages"), ("post", "/api/inbound/test"),
                         ("post", "/api/inbound/address/rotate")):
        assert getattr(investor, method)(path).status_code == 403, path

    firm_b, address_b = second_firm(db)
    db.commit()
    post_generic(partner, mail(address_b))
    m = db.scalar(select(InboundMessage).where(InboundMessage.firm_id == firm_b))
    assert m is not None
    for method, path in (("get", f"/api/inbound/messages/{m.id}"), ("post", f"/api/inbound/messages/{m.id}/dismiss")):
        assert getattr(partner, method)(path).status_code == 404
    assert m.id not in {x["id"] for x in partner.get("/api/inbound/messages").json()}


# ---------------------------------------------------------------- provider adapters

def _req(body: bytes, headers: dict | None = None, form: dict | None = None) -> providers.Request:
    return providers.Request(headers or {}, body, form)


def test_postmark_inbound_json_with_basic_auth():
    cfg = providers.InboundConfig(postmark_user="pm", postmark_password="pw", domain="in.example.test")
    zipped = b"PK\x03\x04fake"
    body = json.dumps({
        "From": "donotreply@camsonline.com", "FromFull": {"Email": "donotreply@camsonline.com"},
        "ToFull": [{"Email": "abc-123@in.example.test"}], "OriginalRecipient": "abc-123@in.example.test",
        "Subject": "WBR2", "MessageID": "pm-1", "Date": "Mon, 30 Nov 2026 09:00:00 +0530", "TextBody": "hi",
        "Headers": [{"Name": "Received-SPF", "Value": "Pass (sender SPF authorized) identity=mailfrom; client-ip=203.0.113.9; "
                                                      "envelope-from=bounce@camsonline.com; receiver=x@inbound.postmarkapp.com"},
                    {"Name": "Message-ID", "Value": "<orig-1@camsonline.com>"},
                    {"Name": "Authentication-Results", "Value": "pm; dkim=pass header.d=kfintech.com; dmarc=pass"}],
        "Attachments": [{"Name": "WBR2.zip", "Content": base64.b64encode(zipped).decode(), "ContentType": "application/zip"}],
    }).encode()
    pm = providers.Postmark(cfg)
    with pytest.raises(providers.InboundRejected):
        pm.verify(_req(body, {"Authorization": "Basic " + base64.b64encode(b"pm:nope").decode()}))
    pm.verify(_req(body, {"Authorization": "Basic " + base64.b64encode(b"pm:pw").decode()}))
    d = pm.parse(_req(body))
    parsed = mime.parse(d.raw)
    assert d.recipients[0] == "abc-123@in.example.test" and parsed.message_id == "orig-1@camsonline.com"
    assert parsed.attachments[0].data == zipped and parsed.attachments[0].filename == "WBR2.zip"
    assert d.verdict.source == "postmark" and d.verdict.spf == "pass" and d.verdict.spf_domain == "camsonline.com"
    assert d.verdict.passes_for("camsonline.com") and not d.verdict.passes_for("kfintech.com")
    assert not mime.verdict_from_headers(parsed).passes_for("kfintech.com")  # the mail's own header is not read

    # the sender's forged Received-SPF lower down never beats Postmark's own on top
    forged = json.loads(body)
    forged["Headers"] = [{"Name": "Received-SPF", "Value": "Fail (sender not authorized) identity=mailfrom; envelope-from=x@evil.example"},
                         {"Name": "Received-SPF", "Value": "Pass identity=mailfrom; envelope-from=a@camsonline.com"},
                         {"Name": "Return-Path", "Value": "<a@camsonline.com>"}]
    v = pm.parse(_req(json.dumps(forged).encode())).verdict
    assert v.spf == "fail" and not v.passes_for("camsonline.com")


def test_mailgun_route_signature_and_mime():
    cfg = providers.InboundConfig(mailgun_signing_key="mg-key")
    now = int(time.time())
    raw = mail("abc@in.example.test", auth=None)
    sig = hmac.new(b"mg-key", f"{now}tok".encode(), hashlib.sha256).hexdigest()
    form = {"timestamp": str(now), "token": "tok", "signature": sig, "recipient": "abc@in.example.test",
            "sender": "bounce@camsonline.com", "X-Mailgun-Spf": "Pass", "X-Mailgun-Dkim-Check-Result": "Fail",
            "body-mime": raw.decode()}
    mg = providers.Mailgun(cfg)
    mg.verify(_req(b"", form=form))
    with pytest.raises(providers.InboundRejected):
        mg.verify(_req(b"", form={**form, "signature": "0" * 64}))
    d = mg.parse(_req(b"", form=form))
    assert d.verdict.spf == "pass" and d.verdict.dkim == "fail" and d.verdict.passes_for("camsonline.com")
    assert not d.verdict.passes_for("kfintech.com") and d.recipients == ["abc@in.example.test"]
    assert providers.adapter_for("mailgun-mime", cfg).name == "mailgun"  # the URL Mailgun posts body-mime to
    # Mailgun's bare "Pass" names no domain, so it proves nothing about camsonline.com
    bare = mg.parse(_req(b"", form={**form, "X-Mailgun-Spf": "Fail", "X-Mailgun-Dkim-Check-Result": "Pass"})).verdict
    assert bare.dkim == "pass" and not bare.passes_for("camsonline.com")


def test_mailgun_parsed_form_is_rebuilt_with_its_attachments():
    cfg = providers.InboundConfig(mailgun_signing_key="mg-key")
    headers = [["Message-Id", "<mg-parsed-1@camsonline.com>"], ["X-Original", "kept"], ["From", "Mailback <donotreply@camsonline.com>"]]
    form = {"recipient": "abc@in.example.test", "sender": "bounce@camsonline.com", "from": "Mailback <donotreply@camsonline.com>",
            "subject": "WBR2 mailback", "body-plain": "Please find attached.", "message-headers": json.dumps(headers),
            "X-Mailgun-Spf": "Pass", "attachment-count": "2",
            "attachment-1": ("WBR2.zip", "application/zip", b"PK\x03\x04one"),
            "attachment-2": ("WBR9.dbf", "application/octet-stream", b"\x03dbf")}
    d = providers.Mailgun(cfg).parse(_req(b"", form=form))
    parsed = mime.parse(d.raw)
    assert parsed.message_id == "mg-parsed-1@camsonline.com" and parsed.from_address == "donotreply@camsonline.com"
    assert parsed.subject == "WBR2 mailback" and parsed.text.strip() == "Please find attached." and parsed.from_count == 1
    assert [(a.filename, a.data) for a in parsed.attachments] == [("WBR2.zip", b"PK\x03\x04one"), ("WBR9.dbf", b"\x03dbf")]
    assert parsed.headers["x-original"] == "kept" and d.verdict.passes_for("camsonline.com")


def _sns_signer():
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding, rsa
    from cryptography.x509.oid import NameOID

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "sns.amazonaws.com")])
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(1).not_valid_before(datetime.now(UTC) - timedelta(days=1))
            .not_valid_after(datetime.now(UTC) + timedelta(days=1)).sign(key, hashes.SHA256()))
    pem = cert.public_bytes(serialization.Encoding.PEM)

    def sign(data: dict) -> dict:
        fields = ("Message", "MessageId", "Subject", "Timestamp", "TopicArn", "Type")
        text_ = "".join(f"{k}\n{data[k]}\n" for k in fields if k in data)
        data["Signature"] = base64.b64encode(key.sign(text_.encode(), padding.PKCS1v15(), hashes.SHA256())).decode()
        return data

    return pem, sign


def test_ses_through_sns_inline_and_from_s3():
    pem, sign = _sns_signer()
    topic = "arn:aws:sns:ap-south-1:123:inbound"
    cfg = providers.InboundConfig(ses_topic_arn=topic, ses_bucket="mail-in")
    raw = mail("abc@in.example.test", auth=None)
    fetched = []

    def s3(bucket, key, region):
        fetched.append((bucket, key))
        return raw

    def note(receipt_extra: dict, content: str | None = None) -> bytes:
        inner = {"notificationType": "Received",
                 "mail": {"source": "bounce@camsonline.com", "destination": ["abc@in.example.test"], "messageId": "m1"},
                 "receipt": {"recipients": ["abc@in.example.test"], "spfVerdict": {"status": "PASS"},
                             "dkimVerdict": {"status": "PASS"}, "dmarcVerdict": {"status": "PASS"},
                             "spamVerdict": {"status": "PASS"}, "virusVerdict": {"status": "PASS"}, **receipt_extra}}
        if content:
            inner["content"] = content
        return json.dumps(sign({"Type": "Notification", "MessageId": "n1", "TopicArn": topic, "Message": json.dumps(inner),
                                "Timestamp": "2026-11-30T03:30:00.000Z", "SignatureVersion": "2",
                                "SigningCertURL": "https://sns.ap-south-1.amazonaws.com/SimpleNotificationService-x.pem"})).encode()

    ses = providers.Ses(cfg, cert_loader=lambda url: pem, fetch=s3)
    inline = note({"action": {"type": "SNS", "encoding": "BASE64"}}, base64.b64encode(raw).decode())
    ses.verify(_req(inline))
    d = ses.parse(_req(inline))
    assert d.raw == raw and d.verdict.dmarc == "pass" and d.recipients == ["abc@in.example.test"] and not fetched

    in_s3 = note({"action": {"type": "S3", "bucketName": "mail-in", "objectKey": "k/1"}})
    ses.verify(_req(in_s3))
    assert ses.parse(_req(in_s3)).raw == raw and fetched == [("mail-in", "k/1")]
    other_bucket = note({"action": {"type": "S3", "bucketName": "someone-else", "objectKey": "k"}})
    with pytest.raises(providers.InboundRejected):
        ses.parse(_req(other_bucket))
    virus = note({"virusVerdict": {"status": "FAIL"}, "action": {"type": "SNS", "encoding": "BASE64"}}, base64.b64encode(raw).decode())
    assert "virus" in ses.parse(_req(virus)).hold_reason
    tampered = json.loads(inline)
    tampered["Message"] = tampered["Message"].replace("abc@", "zzz@")
    with pytest.raises(providers.InboundRejected):
        ses.verify(_req(json.dumps(tampered).encode()))


def test_resend_inbound_svix_signature_and_fetch():
    secret_bytes = b"resend-secret-bytes"
    cfg = providers.InboundConfig(resend_webhook_secret="whsec_" + base64.b64encode(secret_bytes).decode(), resend_api_key="re_test")
    body = json.dumps({"type": "email.received", "data": {
        "email_id": "e1", "from": "donotreply@kfintech.com", "to": ["abc@in.example.test"], "subject": "MFSD307",
        "message_id": "<k1@kfintech.com>", "attachments": [{"id": "a1", "filename": "MFSD307.zip", "content_type": "application/zip"}]}}).encode()
    stamp = str(int(time.time()))
    sig = base64.b64encode(hmac.new(secret_bytes, f"msg_1.{stamp}.".encode() + body, hashlib.sha256).digest()).decode()
    headers = {"svix-id": "msg_1", "svix-timestamp": stamp, "svix-signature": f"v1,{sig}"}
    fetched = {"text": "hello", "headers": {"Authentication-Results": "rs; dkim=pass header.d=kfintech.com"},
               "attachments": [{"filename": "MFSD307.zip", "content_type": "application/zip",
                                "content": base64.b64encode(b"PK\x03\x04zip").decode()}]}
    rs = providers.Resend(cfg, fetch=lambda email_id, key: fetched)
    rs.verify(_req(body, headers))
    with pytest.raises(providers.InboundRejected):
        rs.verify(_req(body + b" ", headers))
    d = rs.parse(_req(body, headers))
    parsed = mime.parse(d.raw)
    assert parsed.message_id == "k1@kfintech.com" and parsed.attachments[0].data == b"PK\x03\x04zip"
    # Resend vouches for nothing, and the Authentication-Results inside the mail is the sender's to write
    assert not d.verdict.passes_for("kfintech.com") and not mime.verdict_from_headers(parsed).passes_for("kfintech.com")


def test_verdict_rules():
    v = mime.parse_auth_results("mx.google.com; dkim=pass header.i=@camsonline.com; spf=softfail smtp.mailfrom=x@y.com; dmarc=none")
    assert v.passes_for("camsonline.com") and v.passes_for("mail.camsonline.com") and not v.passes_for("kfintech.com")
    assert not mime.parse_auth_results("x; spf=pass smtp.mailfrom=evil.com").passes_for("camsonline.com")
    assert mime.parse_auth_results("x; dmarc=pass").passes_for("kfintech.com")
    assert not mime.parse_auth_results("x; dmarc=pass header.from=evil.com").passes_for("kfintech.com")
    assert not mime.Verdict().passes_for("camsonline.com")
    # a DKIM pass that names no domain (Mailgun) proves nothing
    assert not mime.Verdict(spf="fail", dkim="pass").passes_for("camsonline.com")
    assert mime.authserv_id("mx.google.com; spf=pass") == "mx.google.com"
    assert mime.authserv_id("i=1; mx.google.com; dkim=pass") == "mx.google.com"
    assert mime.authserv_id("spf=pass (sender IP is 1.2.3.4) smtp.mailfrom=x.com") is None
    assert authn.trusted_authserv_ids("imap.gmail.com") == ("mx.google.com",) and authn.trusted_authserv_ids("imap.example.in") == ()
    cfg = providers.InboundConfig(trusted_authserv_ids="imap.zoho.in=mx.zohomail.in, other.host=x")
    assert authn.trusted_authserv_ids("imap.zoho.in", cfg) == ("mx.zohomail.in",)


# ---------------------------------------------------------------- forged senders (review fixes)

def test_headers_the_sender_writes_never_prove_a_sender():
    # a real Received-SPF fail on top, a forged pass and Return-Path lower down: nothing is believed
    raw = (b"Received-SPF: fail (receiver.example: domain of x@evil.example does not designate) envelope-from=x@evil.example\r\n"
           b"Received-SPF: pass identity=mailfrom; envelope-from=a@camsonline.com\r\n"
           b"Return-Path: <a@camsonline.com>\r\n" + mail("abc@in.example.test", auth=None, sign_as=None))
    parsed = mime.parse(raw)
    assert parsed.headers["received-spf"].startswith("fail")  # the topmost copy is kept
    assert not mime.verdict_from_headers(parsed).passes_for("camsonline.com")
    assert not mime.verdict_from_headers(parsed, ("mx.google.com",)).passes_for("camsonline.com")

    # IMAP: the topmost Authentication-Results counts only when the mailbox's own server wrote it
    forged_ar = "mx.google.com; spf=pass smtp.mailfrom=camsonline.com; dkim=pass header.d=camsonline.com; dmarc=pass"
    unsigned = mime.parse(mail("a@gmail.com", auth=forged_ar, sign_as=None))
    assert mime.verdict_from_headers(unsigned, authn.trusted_authserv_ids("imap.gmail.com")).passes_for("camsonline.com")
    assert not mime.verdict_from_headers(unsigned, authn.trusted_authserv_ids("imap.example.in")).passes_for("camsonline.com")
    below = mime.parse(b"Authentication-Results: mx.google.com; spf=fail smtp.mailfrom=evil.example; dkim=none\r\n"
                       + mail("a@gmail.com", auth=forged_ar, sign_as=None))
    assert not mime.verdict_from_headers(below, ("mx.google.com",)).passes_for("camsonline.com")


def test_dkim_is_verified_for_the_from_domain_only():
    base = mail("abc@in.example.test", auth=None, sign_as=None)
    # valid for evil.example, plus a junk signature that claims camsonline.com
    junk = (b"DKIM-Signature: v=1; a=rsa-sha256; c=relaxed/relaxed; d=camsonline.com; s=s1; h=from:to:subject; "
            b"bh=AAAA; b=AAAA\r\n")
    forged = dkim_sign(junk + base, "evil.example")
    assert authn.dkim_check(forged, "camsonline.com") == ([], "fail")
    assert authn.dkim_check(dkim_sign(base, "evil.example"), "camsonline.com") == ([], "none")
    assert authn.dkim_check(dkim_sign(base, "camsonline.com"), "camsonline.com") == (["camsonline.com"], "pass")
    assert authn.dkim_check(dkim_sign(base, "mail.camsonline.com"), "camsonline.com")[1] == "pass"
    # a signature that covers only part of the body (l=) is not accepted: anything could follow it
    assert authn.dkim_check(dkim_sign(base, "camsonline.com", length=True), "camsonline.com") == ([], "fail")
    # a signed mail changed afterwards fails
    assert authn.dkim_check(dkim_sign(base, "camsonline.com").replace(b"Please find", b"Please see"), "camsonline.com")[1] == "fail"


def test_mailgun_pass_for_a_foreign_signature_does_not_import_a_forged_cams_mail(partner, sandbox, monkeypatch):
    db = sandbox
    monkeypatch.setenv("INBOUND_MAILGUN_SIGNING_KEY", "mg-key")
    firm_id = firm_of(db)
    address = address_of(partner)
    junk = (b"DKIM-Signature: v=1; a=rsa-sha256; c=relaxed/relaxed; d=camsonline.com; s=s1; h=from:to:subject; "
            b"bh=AAAA; b=AAAA\r\n")
    raw = dkim_sign(junk + mail(address, auth=None, sign_as=None, attachments=[("WBR2.zip", b"PK\x03\x04x")]), "evil.example")
    now = str(int(time.time()))
    form = {"timestamp": now, "token": "t1", "signature": hmac.new(b"mg-key", f"{now}t1".encode(), hashlib.sha256).hexdigest(),
            "recipient": address, "sender": "bounce@evil.example", "X-Mailgun-Spf": "Pass",
            "X-Mailgun-Dkim-Check-Result": "Pass", "body-mime": raw.decode()}
    r = partner.post("/api/inbound/hooks/mailgun-mime", data=form)
    assert r.status_code == 200 and r.json()["accepted"] == 1, r.text
    m = latest(db, firm_id)
    assert m.provider == "mailgun" and run_job(db, m.job_id)["status"] == "held"
    assert "could not be verified" in db.get(InboundMessage, m.id).reason and m.dkim == "fail"


def test_mail_with_two_from_lines_is_held(partner, sandbox):
    db = sandbox
    address = address_of(partner)
    raw = mail(address)  # validly signed by camsonline.com
    two = raw.replace(b"From: Mailback", b"From: Other <someone@camsonline.com>\r\nFrom: Mailback", 1)
    assert post_generic(partner, two).json()["accepted"] == 1
    m = latest(db, firm_of(db))
    assert run_job(db, m.job_id)["status"] == "held" and "2 From lines" in db.get(InboundMessage, m.id).reason


def test_mail_forwarded_with_a_trusted_arc_seal_is_proved_even_when_its_dkim_broke(partner, sandbox):
    db = sandbox
    firm_id = firm_of(db)
    db.add(RtaPassword(firm_id=firm_id, rta="CAMS", label="arc", secret="arc-zip-2", hint="-2"))
    db.commit()
    address = address_of(partner)
    original = mail(address, attachments=[("WBR2.zip", cams_zip(db, firm_id, "arc-zip-2"))], auth=None)
    changed = original.replace(b"Please find attached.", b"Please find attached. [forwarded]")
    received = (b"Authentication-Results: mx.google.com; dkim=pass header.i=@camsonline.com header.s=s1; "
                b"spf=pass smtp.mailfrom=bounce@camsonline.com; dmarc=pass (p=NONE) header.from=camsonline.com\r\n" + changed)
    heads = [b"from", b"to", b"subject", b"message-id", b"date"]

    def sealed(by: str) -> bytes:
        return b"".join(dkim.arc_sign(received, b"s1", by.encode(), KEY_PEM, b"mx.google.com", include_headers=heads)) + received

    assert authn.dkim_check(sealed("google.com"), "camsonline.com")[1] == "fail"
    assert authn.arc_check(sealed("google.com"), "camsonline.com").source.startswith("arc:google.com")
    assert authn.arc_check(sealed("evil.example"), "camsonline.com") is None  # not a trusted forwarder
    assert authn.arc_check(sealed("google.com"), "kfintech.com") is None  # results only for the From domain

    assert post_generic(partner, sealed("google.com")).json()["accepted"] == 1
    m = latest(db, firm_id)
    assert run_job(db, m.job_id)["status"] == "imported"
    assert db.get(InboundMessage, m.id).verdict["arc"]["source"].startswith("arc:google.com")


# ---------------------------------------------------------------- bad mail never sticks (review fixes)

def nested(depth: int, to: str) -> bytes:
    inner = b"From: a@b.example\r\nSubject: x\r\n\r\nhi\r\n"
    for _ in range(depth):
        inner = b"Content-Type: message/rfc822\r\n\r\n" + inner
    return f"From: donotreply@camsonline.com\r\nTo: {to}\r\nSubject: deep\r\n".encode() + inner


def test_overlong_verdicts_and_unreadable_mail_are_kept_not_raised(partner, sandbox):
    db = sandbox
    firm_id = firm_of(db)
    address = address_of(partner)
    long_verdict = "spf=" + "pass" * 20 + " smtp.mailfrom=" + "x" * 300 + ".com; dkim=" + "fail" * 10 + " header.d=" + "y" * 400 + ".com"
    r = post_generic(partner, mail(address), **{"X-Inbound-Verdict": long_verdict})
    assert r.status_code == 200 and r.json()["accepted"] == 1, r.text
    m = latest(db, firm_id)
    assert len(m.spf) <= 12 and len(m.dkim) <= 12

    deep = nested(1500, address)
    r = post_generic(partner, deep, **{"X-Inbound-Recipient": address})
    assert r.status_code == 200 and r.json()["accepted"] == 1, r.text
    bad = latest(db, firm_id)
    assert bad.status == "failed" and "nested too deeply" in bad.reason and bad.job_id is None and bad.raw_file_id
    again = post_generic(partner, deep, **{"X-Inbound-Recipient": address})
    assert again.status_code == 200 and again.json()["duplicates"] == 1


def test_one_bad_mail_never_blocks_the_imap_mailbox(sandbox, monkeypatch):
    db = sandbox
    firm_id = firm_of(db)
    db.add(RtaPassword(firm_id=firm_id, rta="CAMS", label="b", secret="block-zip-1", hint="-1"))
    s = service.settings_of(db, firm_id, create=True)
    s.imap_enabled, s.imap_host, s.imap_user, s.imap_password = True, "imap.example.in", "a@example.in", "pw"
    s.imap_last_uid, s.imap_uidvalidity = 0, None
    db.commit()
    boom = mail("a@example.in", attachments=[("WBR2.zip", b"PK\x03\x04x")], message_id="<boom-1@camsonline.com>")
    good = mail("a@example.in", attachments=[("WBR2.zip", cams_zip(db, firm_id, "block-zip-1"))])
    fake = imap_poll.FakeImap([nested(1500, "a@example.in"), boom, good])
    real = service.process

    def flaky(db_, firm, message_id, **kw):
        if db_.get(InboundMessage, message_id).message_id == "boom-1@camsonline.com":
            raise RuntimeError("broken")
        return real(db_, firm, message_id, **kw)

    monkeypatch.setattr(service, "process", flaky)
    out = imap_poll.poll(db, firm_id, connect=lambda _: fake)
    assert out["found"] == 3 and out["imported"] == 1 and len(out["problems"]) == 1, out
    s = db.get(InboundSettings, firm_id)
    assert s.imap_last_uid == 3 and "Mail 2" in s.imap_last_error
    rows = {m.imap_uid: m for m in db.scalars(select(InboundMessage).where(InboundMessage.firm_id == firm_id,
                                                                          InboundMessage.channel == "imap"))}
    assert rows[1].status == "failed" and rows[2].status == "failed" and rows[3].status == "imported"
    assert "Read again" in rows[2].reason


def test_an_import_crash_fails_the_attachment_and_read_again_finishes_it(partner, sandbox, monkeypatch):
    from app.services.rta import pipeline

    db = sandbox
    firm_id = firm_of(db)
    db.add(RtaPassword(firm_id=firm_id, rta="CAMS", label="c", secret="crash-zip-1", hint="-1"))
    db.commit()
    raw = mail(address_of(partner), attachments=[("WBR2.zip", cams_zip(db, firm_id, "crash-zip-1"))])
    assert post_generic(partner, raw).json()["accepted"] == 1
    m = latest(db, firm_id)
    real = pipeline.ingest_stored_file

    def crash(*a, **k):
        raise RuntimeError("disk on fire")

    monkeypatch.setattr(pipeline, "ingest_stored_file", crash)
    assert run_job(db, m.job_id)["status"] == "failed"
    att = db.scalar(select(InboundAttachment).where(InboundAttachment.message_id == m.id))
    assert att.status == "failed" and "RuntimeError" in att.detail

    monkeypatch.setattr(pipeline, "ingest_stored_file", real)
    again = partner.post(f"/api/inbound/messages/{m.id}/retry")
    assert again.status_code == 200 and again.json()["status"] == "received", again.text
    assert run_job(db, again.json()["job_id"])["status"] == "imported"
    assert db.get(InboundAttachment, att.id).status == "imported"
    assert partner.post(f"/api/inbound/messages/{m.id}/retry").status_code == 409  # nothing left to read

    # a mail left 'reading' whose job has ended can be read again or dismissed
    stuck = mail(address_of(partner), attachments=[("WBR2.zip", b"PK\x03\x04x")])
    post_generic(partner, stuck)
    s = latest(db, firm_id)
    assert partner.post(f"/api/inbound/messages/{s.id}/dismiss").status_code == 409  # its job is still to run
    s.status = "processing"
    db.get(Job, s.job_id).status = "dead"
    db.commit()
    assert service.stuck(db, s)
    assert partner.post(f"/api/inbound/messages/{s.id}/dismiss").json()["status"] == "dismissed"


def test_imap_settings_need_recent_two_step_and_the_password_again_for_another_server(partner, sandbox):
    db = sandbox
    firm_id = firm_of(db)
    body = {"host": "imap.example.in", "port": 993, "user": "agent@example.in", "password": "app-pass-1", "folder": "INBOX"}
    from app.config import settings

    seed_partner = db.scalar(select(User.id).where(User.email == settings.seed_partner_email))
    if db.get(UserMfa, seed_partner) is None:  # the seeded partner has no two-step verification
        r = partner.put("/api/inbound/imap", json=body)
        assert r.status_code == 403 and r.headers["X-MFA-Required"] == "enrol"
    late = two_step_partner(db, firm_id, confirmed=datetime.now(UTC) - timedelta(hours=1))
    for method, path, payload in (("put", "/api/inbound/imap", body), ("delete", "/api/inbound/imap", None),
                                  ("post", "/api/inbound/imap/check", None)):
        r = getattr(late, method)(path, **({"json": payload} if payload else {}))
        assert r.status_code == 403 and r.headers["X-MFA-Required"] == "recent", path

    editor = two_step_partner(db, firm_id)
    assert editor.put("/api/inbound/imap", json=body).status_code == 200
    # another server, port or user without the password again: refused, and the saved one stays put
    for change in ({"host": "imap.attacker.example"}, {"port": 143}, {"user": "someone@example.in"}):
        r = editor.put("/api/inbound/imap", json={**body, "password": None, **change})
        assert r.status_code == 422 and "app password again" in r.json()["detail"], change
    s = db.get(InboundSettings, firm_id)
    assert (s.imap_host, s.imap_password) == ("imap.example.in", "app-pass-1")
    moved = editor.put("/api/inbound/imap", json={**body, "host": "imap.other.example", "password": "app-pass-2"})
    assert moved.status_code == 200 and db.get(InboundSettings, firm_id).imap_password == "app-pass-2"
    # the folder or what to do after import can change without it
    assert editor.put("/api/inbound/imap", json={**body, "host": "imap.other.example", "password": None,
                                                  "folder": "Registrar"}).status_code == 200
    assert editor.delete("/api/inbound/imap").status_code == 200 and db.get(InboundSettings, firm_id).imap_password is None
