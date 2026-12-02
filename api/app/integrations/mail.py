"""Outgoing email providers, behind one adapter, and their webhooks.

MAIL_MODE picks the adapter `get_mailer()` returns:

- mock      records only. Nothing leaves this machine and every message is marked
            "simulated", never "delivered".
- smtp      any SMTP server, with STARTTLS (port 587), implicit TLS (465) or none (local tests).
- resend    Resend's HTTP API (https://api.resend.com/emails).
- postmark  Postmark's HTTP API (https://api.postmarkapp.com/email).
- ses       Amazon SES v2 through boto3 (raw MIME, so our own headers go out as written).

Every adapter takes an `OutgoingEmail` and gives back a `SendResult`; whether a failure is
worth another try is on the result (`transient`). Nothing here touches the database:
`services.mailer` queues, throttles, retries and records.

Webhooks (`WEBHOOKS`): each provider has a `verify(headers, body)` that checks the request
really came from it, and a `parse(headers, body)` that turns it into `ProviderEvent`s.
- Resend signs with Svix (svix-id, svix-timestamp, svix-signature; MAIL_RESEND_WEBHOOK_SECRET).
- Postmark does not sign; its webhook URL carries basic-auth credentials, checked here
  (MAIL_POSTMARK_WEBHOOK_USER / MAIL_POSTMARK_WEBHOOK_PASSWORD).
- SES posts through Amazon SNS, whose messages are signed with an X.509 certificate that
  is fetched from sns.<region>.amazonaws.com only.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import re
import smtplib
import ssl
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from email.message import EmailMessage
from email.utils import formatdate, make_msgid, parseaddr
from functools import lru_cache
from typing import Protocol
from urllib.parse import urlparse

import httpx
from pydantic_settings import BaseSettings, SettingsConfigDict

log = logging.getLogger("app.mail")

MODES = ("mock", "smtp", "resend", "postmark", "ses")
# requests a second each provider takes by default (Resend's default account limit is 2/s;
# SES gives 14/s once out of the sandbox); MAIL_RATE_PER_SECOND overrides
DEFAULT_RATES = {"mock": 0.0, "smtp": 5.0, "resend": 2.0, "postmark": 20.0, "ses": 14.0}


class MailSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", env_prefix="MAIL_")

    mode: str = "mock"  # MAIL_MODE: mock | smtp | resend | postmark | ses
    from_domain: str = "mail.mfdoffice.test"  # MAIL_FROM_DOMAIN: the platform's sending domain (SPF/DKIM/DMARC set up)
    from_local: str = "no-reply"  # MAIL_FROM_LOCAL: the part before @ in From
    platform_name: str = "MFD Office"  # MAIL_PLATFORM_NAME: From name for mail that belongs to no firm
    public_url: str = ""  # MAIL_PUBLIC_URL: where the web app is reached (unsubscribe links); WEB_ORIGIN when empty
    unsubscribe_secret: str = ""  # MAIL_UNSUBSCRIBE_SECRET: signs unsubscribe links; derived from JWT_SECRET when empty
    rate_per_second: float = 0.0  # MAIL_RATE_PER_SECOND: 0 uses the provider's default
    max_attempts: int = 5  # MAIL_MAX_ATTEMPTS: tries per email before it is marked failed
    batch_size: int = 100  # MAIL_BATCH_SIZE: emails per mail.send job when a campaign fans out

    smtp_host: str = "localhost"  # MAIL_SMTP_HOST
    smtp_port: int = 587  # MAIL_SMTP_PORT
    smtp_security: str = "starttls"  # MAIL_SMTP_SECURITY: starttls | ssl | none
    smtp_username: str = ""  # MAIL_SMTP_USERNAME
    smtp_password: str = ""  # MAIL_SMTP_PASSWORD
    smtp_timeout: float = 30.0  # MAIL_SMTP_TIMEOUT
    smtp_bounce_address: str = ""  # MAIL_SMTP_BOUNCE_ADDRESS: envelope sender (Return-Path); From when empty

    resend_api_key: str = ""  # MAIL_RESEND_API_KEY
    resend_webhook_secret: str = ""  # MAIL_RESEND_WEBHOOK_SECRET: "whsec_…" from the Resend dashboard

    postmark_server_token: str = ""  # MAIL_POSTMARK_SERVER_TOKEN
    postmark_stream: str = "outbound"  # MAIL_POSTMARK_STREAM: transactional message stream
    postmark_broadcast_stream: str = "broadcast"  # MAIL_POSTMARK_BROADCAST_STREAM: marketing message stream
    postmark_webhook_user: str = ""  # MAIL_POSTMARK_WEBHOOK_USER: basic-auth user in the webhook URL
    postmark_webhook_password: str = ""  # MAIL_POSTMARK_WEBHOOK_PASSWORD

    ses_region: str = "ap-south-1"  # MAIL_SES_REGION
    ses_access_key_id: str = ""  # MAIL_SES_ACCESS_KEY_ID: empty uses the instance role
    ses_secret_access_key: str = ""  # MAIL_SES_SECRET_ACCESS_KEY
    ses_configuration_set: str = ""  # MAIL_SES_CONFIGURATION_SET: the set whose events go to SNS
    ses_topic_arn: str = ""  # MAIL_SES_TOPIC_ARN: accept SNS messages from this topic only; unset refuses them all


@lru_cache
def mail_settings() -> MailSettings:
    return MailSettings()


def mail_mode() -> str:
    return mail_settings().mode


def is_simulated() -> bool:
    return mail_mode() == "mock"


# ---------------------------------------------------------------- the message


@dataclass
class Attachment:
    filename: str
    content: bytes
    content_type: str = "application/octet-stream"


@dataclass
class OutgoingEmail:
    to: str
    from_: str  # "Display Name <no-reply@domain>"
    subject: str
    html: str | None = None
    text: str | None = None
    reply_to: str | None = None
    headers: dict[str, str] = field(default_factory=dict)
    attachments: list[Attachment] = field(default_factory=list)
    category: str = "transactional"  # transactional | marketing
    idempotency_key: str | None = None  # the same key never sends twice where the provider supports it


@dataclass
class SendResult:
    status: str  # sent | simulated | failed
    provider_id: str | None = None
    error: str | None = None
    transient: bool = False  # a failure worth another try (rate limit, timeout, 4xx SMTP reply, 5xx HTTP)


class MailAdapter(Protocol):
    name: str
    simulated: bool

    def send(self, email: OutgoingEmail) -> SendResult: ...


def _domain_of(address: str) -> str:
    return (parseaddr(address)[1].rpartition("@")[2] or mail_settings().from_domain).lower()


def build_mime(email: OutgoingEmail) -> EmailMessage:
    """The message as it goes over SMTP (and to SES as raw MIME)."""
    msg = EmailMessage()
    msg["From"] = email.from_
    msg["To"] = email.to
    msg["Subject"] = email.subject
    msg["Date"] = formatdate(localtime=False, usegmt=True)
    msg["Message-ID"] = make_msgid(domain=_domain_of(email.from_))
    if email.reply_to:
        msg["Reply-To"] = email.reply_to
    for name, value in email.headers.items():
        msg[name] = value
    msg.set_content(email.text or "")
    if email.html:
        msg.add_alternative(email.html, subtype="html")
    for a in email.attachments:
        main, _, sub = (a.content_type or "application/octet-stream").partition("/")
        msg.add_attachment(a.content, maintype=main or "application", subtype=sub or "octet-stream", filename=a.filename)
    return msg


# ---------------------------------------------------------------- adapters


class MockMail:
    """Records only. Every message is reported as simulated, never delivered."""

    name = "mock"
    simulated = True

    def __init__(self) -> None:
        self.outbox: list[OutgoingEmail] = []

    def send(self, email: OutgoingEmail) -> SendResult:
        self.outbox.append(email)
        return SendResult("simulated", provider_id=f"mock-{uuid.uuid4().hex}")


class SmtpMail:
    name = "smtp"
    simulated = False

    def __init__(self, host: str, port: int, security: str = "starttls", username: str = "", password: str = "",
                 timeout: float = 30.0, bounce_address: str = "", ssl_context: ssl.SSLContext | None = None):
        if security not in ("starttls", "ssl", "none"):
            raise ValueError("MAIL_SMTP_SECURITY must be starttls, ssl or none")
        self.host, self.port, self.security = host, port, security
        self.username, self.password, self.timeout = username, password, timeout
        self.bounce_address = bounce_address
        self.ssl_context = ssl_context

    def _connect(self) -> smtplib.SMTP:
        context = self.ssl_context or ssl.create_default_context()
        if self.security == "ssl":
            return smtplib.SMTP_SSL(self.host, self.port, timeout=self.timeout, context=context)
        conn = smtplib.SMTP(self.host, self.port, timeout=self.timeout)
        if self.security == "starttls":
            conn.ehlo()
            conn.starttls(context=context)
            conn.ehlo()
        return conn

    def send(self, email: OutgoingEmail) -> SendResult:
        msg = build_mime(email)
        envelope_from = self.bounce_address or parseaddr(email.from_)[1]
        try:
            with self._connect() as conn:
                if self.username:
                    conn.login(self.username, self.password)
                refused = conn.send_message(msg, from_addr=envelope_from, to_addrs=[email.to])
        except smtplib.SMTPRecipientsRefused as exc:
            code, reply = next(iter(exc.recipients.values()), (550, b"refused"))
            return SendResult("failed", error=f"{code} {_text(reply)}"[:300], transient=400 <= code < 500)
        except smtplib.SMTPResponseException as exc:
            return SendResult("failed", error=f"{exc.smtp_code} {_text(exc.smtp_error)}"[:300],
                              transient=400 <= exc.smtp_code < 500)
        except (smtplib.SMTPException, OSError) as exc:  # connection refused, timeout, TLS
            return SendResult("failed", error=f"Could not reach the mail server: {exc}"[:300], transient=True)
        if refused:
            code, reply = next(iter(refused.values()))
            return SendResult("failed", error=f"{code} {_text(reply)}"[:300], transient=400 <= code < 500)
        return SendResult("sent", provider_id=str(msg["Message-ID"]).strip("<>"))


def _text(value) -> str:
    return value.decode(errors="replace") if isinstance(value, bytes) else str(value)


def _http_result(r: httpx.Response, ok_id: Callable[[dict], str | None]) -> SendResult:
    try:
        data = r.json()
    except ValueError:
        data = {}
    if 200 <= r.status_code < 300:
        return SendResult("sent", provider_id=ok_id(data))
    message = data.get("message") or data.get("Message") or r.text[:200] or r.reason_phrase
    transient = r.status_code == 429 or r.status_code >= 500
    return SendResult("failed", error=f"{r.status_code} {message}"[:300], transient=transient)


class ResendMail:
    name = "resend"
    simulated = False

    def __init__(self, api_key: str, base_url: str = "https://api.resend.com", client: httpx.Client | None = None):
        if not api_key:
            raise RuntimeError("MAIL_RESEND_API_KEY is not set")
        self.api_key, self.base_url = api_key, base_url.rstrip("/")
        self.client = client or httpx.Client(timeout=20)

    def send(self, email: OutgoingEmail) -> SendResult:
        body: dict = {"from": email.from_, "to": [email.to], "subject": email.subject}
        if email.html:
            body["html"] = email.html
        if email.text:
            body["text"] = email.text
        if email.reply_to:
            body["reply_to"] = email.reply_to
        if email.headers:
            body["headers"] = dict(email.headers)
        if email.attachments:
            body["attachments"] = [{"filename": a.filename, "content": base64.b64encode(a.content).decode(),
                                    "content_type": a.content_type} for a in email.attachments]
        headers = {"Authorization": f"Bearer {self.api_key}"}
        if email.idempotency_key:
            headers["Idempotency-Key"] = email.idempotency_key
        try:
            r = self.client.post(f"{self.base_url}/emails", json=body, headers=headers)
        except httpx.HTTPError as exc:
            return SendResult("failed", error=f"Could not reach Resend: {exc}"[:300], transient=True)
        return _http_result(r, lambda d: d.get("id"))


class PostmarkMail:
    name = "postmark"
    simulated = False

    def __init__(self, server_token: str, stream: str = "outbound", broadcast_stream: str = "broadcast",
                 base_url: str = "https://api.postmarkapp.com", client: httpx.Client | None = None):
        if not server_token:
            raise RuntimeError("MAIL_POSTMARK_SERVER_TOKEN is not set")
        self.token, self.stream, self.broadcast_stream = server_token, stream, broadcast_stream
        self.base_url = base_url.rstrip("/")
        self.client = client or httpx.Client(timeout=20)

    def send(self, email: OutgoingEmail) -> SendResult:
        body: dict = {
            "From": email.from_, "To": email.to, "Subject": email.subject, "TrackOpens": True,
            "MessageStream": self.broadcast_stream if email.category == "marketing" else self.stream,
        }
        if email.html:
            body["HtmlBody"] = email.html
        if email.text:
            body["TextBody"] = email.text
        if email.reply_to:
            body["ReplyTo"] = email.reply_to
        if email.headers:
            body["Headers"] = [{"Name": k, "Value": v} for k, v in email.headers.items()]
        if email.attachments:
            body["Attachments"] = [{"Name": a.filename, "Content": base64.b64encode(a.content).decode(),
                                    "ContentType": a.content_type} for a in email.attachments]
        headers = {"X-Postmark-Server-Token": self.token, "Accept": "application/json"}
        try:
            r = self.client.post(f"{self.base_url}/email", json=body, headers=headers)
        except httpx.HTTPError as exc:
            return SendResult("failed", error=f"Could not reach Postmark: {exc}"[:300], transient=True)
        result = _http_result(r, lambda d: d.get("MessageID"))
        if result.status == "sent":
            try:
                code = r.json().get("ErrorCode", 0)
            except ValueError:
                code = 0
            if code:
                return SendResult("failed", error=f"Postmark error {code}", transient=False)
        return result


class SesMail:
    name = "ses"
    simulated = False
    TRANSIENT = {"Throttling", "ThrottlingException", "TooManyRequestsException", "ServiceUnavailable",
                 "InternalFailure", "LimitExceededException", "SendingPausedException"}

    def __init__(self, region: str, access_key_id: str = "", secret_access_key: str = "", configuration_set: str = "",
                 client=None):
        if client is None:
            import boto3

            kw = {"region_name": region}
            if access_key_id:
                kw.update(aws_access_key_id=access_key_id, aws_secret_access_key=secret_access_key)
            client = boto3.client("sesv2", **kw)
        self.client, self.configuration_set = client, configuration_set

    def send(self, email: OutgoingEmail) -> SendResult:
        from botocore.exceptions import BotoCoreError, ClientError

        kw: dict = {
            "FromEmailAddress": email.from_, "Destination": {"ToAddresses": [email.to]},
            "Content": {"Raw": {"Data": build_mime(email).as_bytes()}},
        }
        if self.configuration_set:
            kw["ConfigurationSetName"] = self.configuration_set
        try:
            out = self.client.send_email(**kw)
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code", "")
            message = exc.response.get("Error", {}).get("Message", str(exc))
            return SendResult("failed", error=f"{code}: {message}"[:300], transient=code in self.TRANSIENT)
        except BotoCoreError as exc:  # endpoint unreachable, credentials missing
            return SendResult("failed", error=f"Could not reach Amazon SES: {exc}"[:300], transient=True)
        return SendResult("sent", provider_id=out.get("MessageId"))


_warned_topic = False


def make_adapter(mode: str, s: MailSettings | None = None) -> MailAdapter:
    global _warned_topic
    s = s or mail_settings()
    if mode == "mock":
        return MockMail()
    if mode == "smtp":
        return SmtpMail(s.smtp_host, s.smtp_port, s.smtp_security, s.smtp_username, s.smtp_password, s.smtp_timeout,
                        s.smtp_bounce_address)
    if mode == "resend":
        return ResendMail(s.resend_api_key)
    if mode == "postmark":
        return PostmarkMail(s.postmark_server_token, s.postmark_stream, s.postmark_broadcast_stream)
    if mode == "ses":
        if not s.ses_topic_arn and not _warned_topic:
            _warned_topic = True
            log.warning("MAIL_SES_TOPIC_ARN is not set: SES bounces and complaints will be refused until it is")
        return SesMail(s.ses_region, s.ses_access_key_id, s.ses_secret_access_key, s.ses_configuration_set)
    raise RuntimeError(f"MAIL_MODE {mode!r} is not one of: {', '.join(MODES)}")


_override: MailAdapter | None = None


def use_mailer(adapter: MailAdapter | None) -> None:
    """Install an adapter instance for every later `get_mailer()` (tests); None goes back to MAIL_MODE."""
    global _override
    _override = adapter


def get_mailer() -> MailAdapter:
    """The adapter MAIL_MODE names. Raises RuntimeError when it is not set up."""
    if _override is not None:
        return _override
    return make_adapter(mail_mode())


def provider_rate(name: str) -> float:
    """Sends a second for this provider; 0 means no limit."""
    s = mail_settings()
    return s.rate_per_second if s.rate_per_second > 0 else DEFAULT_RATES.get(name, 5.0)


# ---------------------------------------------------------------- webhooks


@dataclass
class ProviderEvent:
    event_id: str
    type: str  # sent | delivered | opened | bounced | soft_bounce | complained | unsubscribed | other
    provider_message_id: str | None
    recipient: str | None = None
    detail: str | None = None


class WebhookError(Exception):
    """The request is not a genuine event from the provider (answered with 401)."""


def _header(headers: Mapping[str, str], name: str) -> str:
    for k, v in headers.items():
        if k.lower() == name.lower():
            return v
    return ""


def _json(body: bytes) -> dict | list:
    try:
        return json.loads(body or b"null")
    except ValueError as exc:
        raise WebhookError("The body is not JSON") from exc


class ResendWebhook:
    """Svix signatures: base64 HMAC-SHA256 of "{id}.{timestamp}.{body}" with the decoded secret."""

    name = "resend"
    TOLERANCE = 300  # seconds

    def __init__(self, secret: str | None = None, now: Callable[[], float] = time.time):
        self.secret = mail_settings().resend_webhook_secret if secret is None else secret
        self.now = now

    def verify(self, headers: Mapping[str, str], body: bytes) -> None:
        if not self.secret:
            raise WebhookError("MAIL_RESEND_WEBHOOK_SECRET is not set")
        msg_id, stamp, sigs = (_header(headers, h) for h in ("svix-id", "svix-timestamp", "svix-signature"))
        if not (msg_id and stamp and sigs):
            raise WebhookError("Signature headers are missing")
        try:
            if abs(self.now() - int(stamp)) > self.TOLERANCE:
                raise WebhookError("The signature is too old")
            key = base64.b64decode(self.secret.removeprefix("whsec_"))
        except ValueError as exc:
            raise WebhookError("Bad signature headers") from exc
        expected = base64.b64encode(hmac.new(key, f"{msg_id}.{stamp}.".encode() + body, hashlib.sha256).digest()).decode()
        given = [part.partition(",")[2] for part in sigs.split() if part.startswith("v1,")]
        if not any(hmac.compare_digest(expected, g) for g in given):
            raise WebhookError("The signature does not match")

    TYPES = {"email.sent": "sent", "email.delivered": "delivered", "email.opened": "opened",
             "email.bounced": "bounced", "email.complained": "complained"}

    def parse(self, headers: Mapping[str, str], body: bytes) -> list[ProviderEvent]:
        data = _json(body)
        if not isinstance(data, dict):
            return []
        inner = data.get("data") or {}
        kind = self.TYPES.get(data.get("type", ""), "other")
        detail = None
        if kind == "bounced":
            bounce = inner.get("bounce") or {}
            detail = bounce.get("message") or bounce.get("subType")
            if str(bounce.get("type", "")).lower() in ("transient", "soft", "undetermined"):
                kind = "soft_bounce"
        to = inner.get("to")
        recipient = to[0] if isinstance(to, list) and to else (to if isinstance(to, str) else None)
        return [ProviderEvent(_header(headers, "svix-id"), kind, inner.get("email_id"), recipient, detail)]


class PostmarkWebhook:
    """Postmark does not sign webhooks; the URL carries basic-auth credentials, compared here."""

    name = "postmark"
    HARD = {"HardBounce", "BadEmailAddress", "ManuallyDeactivated", "Blocked", "SpamNotification", "Unknown"}

    def __init__(self, user: str | None = None, password: str | None = None):
        s = mail_settings()
        self.user = s.postmark_webhook_user if user is None else user
        self.password = s.postmark_webhook_password if password is None else password

    def verify(self, headers: Mapping[str, str], body: bytes) -> None:
        if not (self.user and self.password):
            raise WebhookError("MAIL_POSTMARK_WEBHOOK_USER and MAIL_POSTMARK_WEBHOOK_PASSWORD are not set")
        given = _header(headers, "authorization")
        expected = "Basic " + base64.b64encode(f"{self.user}:{self.password}".encode()).decode()
        if not hmac.compare_digest(given.encode(), expected.encode()):
            raise WebhookError("The webhook credentials do not match")

    def parse(self, headers: Mapping[str, str], body: bytes) -> list[ProviderEvent]:
        data = _json(body)
        if not isinstance(data, dict):
            return []
        record = data.get("RecordType", "")
        msg_id = data.get("MessageID")
        recipient = data.get("Recipient") or data.get("Email")
        detail = None
        if record == "Delivery":
            kind = "delivered"
        elif record == "Open":
            kind = "opened"
        elif record == "Bounce":
            kind = "bounced" if data.get("Type") in self.HARD else "soft_bounce"
            detail = data.get("Description") or data.get("Details")
        elif record == "SpamComplaint":
            kind = "complained"
        elif record == "SubscriptionChange":
            kind = "unsubscribed" if data.get("SuppressSending") else "other"
            detail = data.get("SuppressionReason")
        else:
            kind = "other"
        # Postmark sends no event id; a bounce has its own ID, anything else is named by its content
        ident = str(data.get("ID")) if record == "Bounce" and data.get("ID") else hashlib.sha256(body).hexdigest()[:40]
        return [ProviderEvent(f"{record}:{msg_id}:{ident}", kind, msg_id, recipient, detail)]


SNS_HOST = re.compile(r"^sns\.[a-z0-9-]+\.amazonaws\.com(\.cn)?$")
_certs: dict[str, bytes] = {}
_certs_lock = threading.Lock()


def fetch_sns_certificate(url: str) -> bytes:
    with _certs_lock:
        if url in _certs:
            return _certs[url]
    r = httpx.get(url, timeout=10)
    r.raise_for_status()
    with _certs_lock:
        _certs[url] = r.content
    return r.content


class SesWebhook:
    """SES events reach us through an SNS topic (configuration set → SNS → HTTPS)."""

    name = "ses"
    SIGNED = {
        "Notification": ("Message", "MessageId", "Subject", "Timestamp", "TopicArn", "Type"),
        "SubscriptionConfirmation": ("Message", "MessageId", "SubscribeURL", "Timestamp", "Token", "TopicArn", "Type"),
        "UnsubscribeConfirmation": ("Message", "MessageId", "SubscribeURL", "Timestamp", "Token", "TopicArn", "Type"),
    }

    def __init__(self, topic_arn: str | None = None, cert_loader: Callable[[str], bytes] | None = None):
        self.topic_arn = mail_settings().ses_topic_arn if topic_arn is None else topic_arn
        self.cert_loader = cert_loader or fetch_sns_certificate

    def verify(self, headers: Mapping[str, str], body: bytes) -> None:
        from cryptography import x509
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import padding

        if not self.topic_arn:
            # a genuinely signed SNS message can come from anyone's topic, so the topic is what proves it is ours
            raise WebhookError("MAIL_SES_TOPIC_ARN is not set")
        data = _json(body)
        if not isinstance(data, dict) or data.get("Type") not in self.SIGNED:
            raise WebhookError("Not an SNS message")
        if data.get("TopicArn") != self.topic_arn:
            raise WebhookError("The message is from another SNS topic")
        url = urlparse(str(data.get("SigningCertURL", "")))
        if url.scheme != "https" or not SNS_HOST.match(url.hostname or "") or not url.path.endswith(".pem"):
            raise WebhookError("The signing certificate is not Amazon's")
        version = str(data.get("SignatureVersion", ""))
        if version not in ("1", "2"):
            raise WebhookError("Unknown signature version")
        signed = "".join(f"{k}\n{data[k]}\n" for k in self.SIGNED[data["Type"]] if k in data)
        try:
            cert = x509.load_pem_x509_certificate(self.cert_loader(url.geturl()))
            signature = base64.b64decode(data.get("Signature", ""))
            algorithm = hashes.SHA1() if version == "1" else hashes.SHA256()  # noqa: S303 (SNS version 1 is SHA1)
            cert.public_key().verify(signature, signed.encode(), padding.PKCS1v15(), algorithm)
        except (InvalidSignature, ValueError, TypeError) as exc:
            raise WebhookError("The signature does not match") from exc
        except httpx.HTTPError as exc:
            raise WebhookError("Could not fetch the signing certificate") from exc

    def parse(self, headers: Mapping[str, str], body: bytes) -> list[ProviderEvent]:
        data = _json(body)
        if not isinstance(data, dict) or data.get("Type") != "Notification":
            return []
        try:
            inner = json.loads(data.get("Message") or "{}")
        except ValueError:
            return []
        kind_name = inner.get("eventType") or inner.get("notificationType") or ""
        mail = inner.get("mail") or {}
        msg_id = mail.get("messageId")
        detail = None
        recipients: list[str] = []
        if kind_name == "Send":
            kind, recipients = "sent", mail.get("destination") or []
        elif kind_name == "Delivery":
            kind, recipients = "delivered", (inner.get("delivery") or {}).get("recipients") or []
        elif kind_name == "Open":
            kind = "opened"
        elif kind_name == "Bounce":
            bounce = inner.get("bounce") or {}
            kind = "bounced" if bounce.get("bounceType") == "Permanent" else "soft_bounce"
            detail = f"{bounce.get('bounceType', '')} {bounce.get('bounceSubType', '')}".strip()
            recipients = [r.get("emailAddress") for r in bounce.get("bouncedRecipients") or [] if r.get("emailAddress")]
        elif kind_name == "Complaint":
            kind = "complained"
            recipients = [r.get("emailAddress") for r in (inner.get("complaint") or {}).get("complainedRecipients") or []
                          if r.get("emailAddress")]
        else:
            kind = "other"
        recipient = recipients[0] if recipients else ((mail.get("destination") or [None])[0])
        return [ProviderEvent(str(data.get("MessageId")), kind, msg_id, recipient, detail)]


WEBHOOKS: dict[str, Callable[[], ResendWebhook | PostmarkWebhook | SesWebhook]] = {
    "resend": ResendWebhook,
    "postmark": PostmarkWebhook,
    "ses": SesWebhook,
}


# ---------------------------------------------------------------- merge fields

FIELD = re.compile(r"\{\{\s*([A-Za-z_]+)\s*\}\}")


def merge_fields(text: str) -> set[str]:
    """Names of the {{fields}} a text uses."""
    return set(FIELD.findall(text or ""))


def render(text: str, fields: dict[str, str]) -> str:
    """Fill {{name}} from `fields` by plain replacement. Nothing is evaluated,
    nothing is escaped, and a value is never scanned again for more fields.
    A field that is not in `fields` is left as written."""
    return FIELD.sub(lambda m: str(fields[m.group(1)]) if m.group(1) in fields else m.group(0), text or "")
