"""Inbound mail providers: each turns one verified webhook request into the raw mail, its recipients and
the provider's SPF / DKIM verdict.

    adapter = adapter_for("postmark")
    adapter.verify(req)          # raises InboundRejected (answered 401) unless the request is genuine
    delivery = adapter.parse(req)  # Delivery(raw, recipients, verdict, envelope_from, ...)

Providers
- postmark  Postmark inbound JSON. Postmark does not sign; the webhook URL carries basic-auth
            credentials (INBOUND_POSTMARK_USER / INBOUND_POSTMARK_PASSWORD). RawEmail is used when
            "include raw email" is on; otherwise the mail is rebuilt from the JSON. Postmark passes no
            verdict, so only its own Received-SPF (the first in Headers; Postmark puts it on top) is
            read; DKIM is checked by us (services.inbound.authn).
- mailgun   A Mailgun route forwarding to .../hooks/mailgun-mime. Mailgun posts the raw mail (body-mime)
            only when the URL ends in "mime"; .../hooks/mailgun takes the parsed form, and the mail is
            rebuilt from its fields (its DKIM signatures no longer verify then, so prefer the mime URL).
            Signed with HMAC-SHA256(INBOUND_MAILGUN_SIGNING_KEY, timestamp + token). Mailgun's DKIM
            result names no domain, so it proves nothing on its own; DKIM is checked by us.
- ses       Amazon SES receipt rule → SNS topic (INBOUND_SES_TOPIC_ARN), the mail either inline (SNS
            action, BASE64) or in S3 (S3 action + SNS notification; the bucket must be INBOUND_SES_BUCKET).
            The SNS signature is checked with Amazon's certificate (app.integrations.mail.SesWebhook).
- resend    Resend inbound ("email.received"), Svix-signed with INBOUND_RESEND_WEBHOOK_SECRET. The
            webhook carries only metadata; the content is fetched from Resend's API. LIVE STUB: that
            fetch is written from Resend's documentation and has not been run against Resend. Resend
            passes no verdict: DKIM is checked by us.
- generic   Raw MIME posted by our own relay (Postfix pipe, a Cloudflare Email Worker, a script):
            X-Inbound-Timestamp and X-Inbound-Signature: sha256=<hex HMAC-SHA256(INBOUND_HMAC_SECRET,
            "<timestamp>." + body)>, optional X-Inbound-Recipient and X-Inbound-Verdict
            ("spf=pass smtp.mailfrom=...; dkim=pass header.d=..."), which the relay must take from its
            own checks. Without X-Inbound-Verdict, DKIM is checked by us.

No adapter reads a verdict from headers inside the mail: the sender writes those.

Mock mode (INBOUND_PROVIDER=mock, the default) receives nothing from outside; on a developer machine
(ENV=dev) the generic hook then also accepts the development secret, so a local relay can be tried.
No adapter makes a network call unless its live settings are filled in (SNS certificates, S3, Resend).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from pydantic_settings import BaseSettings, SettingsConfigDict

from ..services.inbound.mime import (
    Attachment,
    Verdict,
    b64,
    build_mime,
    domain_of,
    parse_auth_results,
    received_spf_verdict,
    word,
)

log = logging.getLogger("app.inbound")

DEV_SECRET = "dev-inbound-secret"  # accepted by the generic hook only with ENV=dev and INBOUND_PROVIDER=mock
PROVIDERS = ("postmark", "mailgun", "ses", "resend", "generic")


class InboundConfig(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_prefix="INBOUND_", extra="ignore")

    domain: str = "in.mfd-office.test"  # INBOUND_DOMAIN: addresses are <slug>-<token>@<domain>
    provider: str = "mock"  # INBOUND_PROVIDER: mock | postmark | mailgun | ses | resend | generic
    hmac_secret: str = ""  # INBOUND_HMAC_SECRET: the generic raw-MIME hook
    postmark_user: str = ""  # INBOUND_POSTMARK_USER / _PASSWORD: basic auth in Postmark's inbound URL
    postmark_password: str = ""
    mailgun_signing_key: str = ""  # INBOUND_MAILGUN_SIGNING_KEY
    ses_topic_arn: str = ""  # INBOUND_SES_TOPIC_ARN: SNS topic of the SES receipt rule
    ses_bucket: str = ""  # INBOUND_SES_BUCKET: where the S3 action writes; the only bucket read
    ses_region: str = "ap-south-1"  # INBOUND_SES_REGION
    resend_webhook_secret: str = ""  # INBOUND_RESEND_WEBHOOK_SECRET (whsec_...)
    resend_api_key: str = ""  # INBOUND_RESEND_API_KEY: to fetch the received mail's content
    imap_live: bool = False  # INBOUND_IMAP_LIVE: connect to real IMAP servers; off, polling is simulated
    address_grace_days: int = 7  # INBOUND_ADDRESS_GRACE_DAYS: a rotated-out address keeps working this long
    max_mb: int = 40  # INBOUND_MAX_MB: largest mail accepted
    # INBOUND_TRUSTED_AUTHSERV_IDS: "imap-host=authserv-id" pairs, comma separated, for IMAP mailboxes on
    # servers that always add their own Authentication-Results on top (imap.gmail.com=mx.google.com is
    # built in). Only the topmost header is read, and only when its authserv-id is the one listed.
    trusted_authserv_ids: str = ""
    # INBOUND_TRUSTED_ARC_SEALERS: domains whose ARC seal we believe (mail forwarded by Gmail or Outlook
    # whose own DKIM signature broke on the way)
    trusted_arc_sealers: str = "google.com,microsoft.com"
    dkim_dns_timeout: int = 5  # INBOUND_DKIM_DNS_TIMEOUT: seconds for each DKIM key lookup


def config() -> InboundConfig:
    return InboundConfig()


class InboundRejected(Exception):
    """The request is not a genuine delivery from the provider (401)."""


class InboundUnavailable(Exception):
    """A genuine delivery whose mail cannot be fetched now (503, the provider retries)."""


@dataclass
class Request:
    headers: Mapping[str, str]
    body: bytes
    form: dict[str, Any] | None = None  # parsed form fields; files as (filename, content_type, bytes)

    def header(self, name: str) -> str:
        for k, v in self.headers.items():
            if k.lower() == name.lower():
                return v
        return ""


@dataclass
class Delivery:
    provider: str
    raw: bytes = b""
    recipients: list[str] = field(default_factory=list)
    verdict: Verdict | None = None  # what the provider vouches for; never read from inside the mail
    envelope_from: str | None = None
    hold_reason: str | None = None  # the provider flagged it (a virus), so it is kept but never read
    note: str | None = None  # nothing to receive (an SNS subscription confirmation): say this instead


def _json(body: bytes) -> dict:
    try:
        data = json.loads(body or b"null")
    except ValueError as exc:
        raise InboundRejected("The body is not JSON") from exc
    if not isinstance(data, dict):
        raise InboundRejected("The body is not a JSON object")
    return data


def _addresses(value: Any) -> list[str]:
    from email.utils import getaddresses

    if not value:
        return []
    if isinstance(value, list):
        out = []
        for v in value:
            if isinstance(v, dict):
                v = v.get("Email") or v.get("email") or v.get("address") or ""
            out.extend(_addresses(v))
        return out
    return [a.strip().lower() for _, a in getaddresses([str(value)]) if a.strip()]


# ---------------------------------------------------------------- Postmark

class Postmark:
    name = "postmark"

    def __init__(self, cfg: InboundConfig | None = None):
        self.cfg = cfg or config()

    def verify(self, req: Request) -> None:
        import base64

        if not (self.cfg.postmark_user and self.cfg.postmark_password):
            raise InboundRejected("INBOUND_POSTMARK_USER and INBOUND_POSTMARK_PASSWORD are not set")
        expected = "Basic " + base64.b64encode(f"{self.cfg.postmark_user}:{self.cfg.postmark_password}".encode()).decode()
        if not hmac.compare_digest(req.header("authorization").encode(), expected.encode()):
            raise InboundRejected("The webhook credentials do not match")

    def parse(self, req: Request) -> Delivery:
        data = _json(req.body)
        recipients = _addresses(data.get("OriginalRecipient")) + _addresses(data.get("ToFull") or data.get("To")) \
            + _addresses(data.get("CcFull") or data.get("Cc"))
        headers = [(h.get("Name", ""), h.get("Value", "")) for h in data.get("Headers") or [] if isinstance(h, dict)]
        if data.get("RawEmail"):
            raw = str(data["RawEmail"]).encode("utf-8", "replace")
        else:
            original_id = next((v for k, v in headers if k.lower() == "message-id"), None) or data.get("MessageID")
            when = None
            try:
                from email.utils import parsedate_to_datetime

                when = parsedate_to_datetime(data["Date"]) if data.get("Date") else None
            except (TypeError, ValueError, IndexError):
                when = None
            raw = build_mime(
                from_=(data.get("FromFull") or {}).get("Email") or data.get("From") or "",
                to=recipients[:5] or [data.get("To") or ""], subject=data.get("Subject") or "", message_id=original_id,
                date=when, text=data.get("TextBody") or "", html=data.get("HtmlBody") or "", headers=headers,
                attachments=[Attachment(a.get("Name") or "attachment", a.get("ContentType") or "application/octet-stream",
                                        b64(a.get("Content"))) for a in data.get("Attachments") or [] if isinstance(a, dict)],
            )
        first_spf = next((v for k, v in headers if k.lower() == "received-spf"), None)
        return Delivery(self.name, raw, _dedupe(recipients), received_spf_verdict(first_spf, "postmark"), None)


# ---------------------------------------------------------------- Mailgun

class Mailgun:
    name = "mailgun"
    TOLERANCE = 15 * 60

    def __init__(self, cfg: InboundConfig | None = None, now: Callable[[], float] = time.time):
        self.cfg, self.now = cfg or config(), now

    def verify(self, req: Request) -> None:
        if not self.cfg.mailgun_signing_key:
            raise InboundRejected("INBOUND_MAILGUN_SIGNING_KEY is not set")
        form = req.form or {}
        stamp, token, signature = (str(form.get(k) or "") for k in ("timestamp", "token", "signature"))
        if not (stamp and token and signature):
            raise InboundRejected("Signature fields are missing")
        try:
            if abs(self.now() - int(stamp)) > self.TOLERANCE:
                raise InboundRejected("The signature is too old")
        except ValueError as exc:
            raise InboundRejected("Bad timestamp") from exc
        expected = hmac.new(self.cfg.mailgun_signing_key.encode(), (stamp + token).encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, signature):
            raise InboundRejected("The signature does not match")

    def parse(self, req: Request) -> Delivery:
        form = req.form or {}
        # SPF is judged on the envelope sender Mailgun saw (`sender`). Its DKIM result names no domain, so it
        # is shown but never trusted (dkim_domains stays empty): a valid signature of any domain passes it.
        verdict = Verdict(spf=word(form.get("X-Mailgun-Spf")), dkim=word(form.get("X-Mailgun-Dkim-Check-Result")),
                          spf_domain=(domain_of(str(form.get("sender") or "")) or "")[:200] or None, source="mailgun")
        recipients = _addresses(form.get("recipient"))
        mime = form.get("body-mime")
        if isinstance(mime, tuple):
            mime = mime[2]
        if mime:
            raw = mime.encode("utf-8", "replace") if isinstance(mime, str) else bytes(mime)
        else:
            try:
                headers = [(str(k), str(v)) for k, v in json.loads(form.get("message-headers") or "[]")]
            except (ValueError, TypeError):
                headers = []
            files = [v for k, v in sorted(form.items()) if k.startswith("attachment-") and isinstance(v, tuple)]
            message_id = next((v for k, v in headers if k.lower() == "message-id"), None)
            raw = build_mime(from_=str(form.get("from") or form.get("sender") or ""), to=recipients or [""],
                             subject=str(form.get("subject") or ""), message_id=message_id,
                             text=str(form.get("body-plain") or ""), html=str(form.get("body-html") or ""), headers=headers,
                             attachments=[Attachment(f[0] or "attachment", f[1] or "application/octet-stream", f[2]) for f in files])
        return Delivery(self.name, raw, recipients, verdict, str(form.get("sender") or "") or None)


# ---------------------------------------------------------------- Amazon SES through SNS

def s3_fetch(bucket: str, key: str, region: str) -> bytes:  # pragma: no cover - live AWS only
    """LIVE: read the mail the SES S3 action wrote. Uses boto3's usual credentials (instance role)."""
    import boto3

    return boto3.client("s3", region_name=region).get_object(Bucket=bucket, Key=key)["Body"].read()


class Ses:
    name = "ses"

    def __init__(self, cfg: InboundConfig | None = None, cert_loader: Callable[[str], bytes] | None = None,
                 fetch: Callable[[str, str, str], bytes] | None = None):
        self.cfg = cfg or config()
        self.cert_loader = cert_loader
        self.fetch = fetch or s3_fetch

    def verify(self, req: Request) -> None:
        from .mail import SesWebhook, WebhookError

        if not self.cfg.ses_topic_arn:
            raise InboundRejected("INBOUND_SES_TOPIC_ARN is not set")
        try:
            SesWebhook(topic_arn=self.cfg.ses_topic_arn, cert_loader=self.cert_loader).verify(req.headers, req.body)
        except WebhookError as exc:
            raise InboundRejected(str(exc)) from exc

    def parse(self, req: Request) -> Delivery:
        data = _json(req.body)
        if data.get("Type") == "SubscriptionConfirmation":
            # confirmed by hand, once, by whoever set up the topic; never fetched from here
            log.warning("Inbound SNS subscription for %s waits for confirmation: %s", data.get("TopicArn"), data.get("SubscribeURL"))
            return Delivery(self.name, note="Open the SubscribeURL from this message once to confirm the subscription")
        if data.get("Type") != "Notification":
            return Delivery(self.name, note="Nothing to receive")
        try:
            inner = json.loads(data.get("Message") or "{}")
        except ValueError as exc:
            raise InboundRejected("The SNS message is not JSON") from exc
        if inner.get("notificationType") != "Received":
            return Delivery(self.name, note="Not a received mail")
        mail, receipt = inner.get("mail") or {}, inner.get("receipt") or {}
        def status(k):
            return word((receipt.get(k) or {}).get("status"))

        verdict = Verdict(spf=status("spfVerdict"), dkim=status("dkimVerdict"), dmarc=status("dmarcVerdict"),
                          spf_domain=domain_of(mail.get("source")), source="ses")
        hold = None
        if status("virusVerdict") == "fail":
            hold = "Amazon SES found a virus in this mail"
        elif status("spamVerdict") == "fail":
            hold = "Amazon SES marked this mail as spam"
        action = receipt.get("action") or {}
        if inner.get("content"):
            content = inner["content"]
            raw = b64(content) if str(action.get("encoding", "")).upper() == "BASE64" else str(content).encode("utf-8", "replace")
        elif action.get("type") == "S3":
            bucket, key = action.get("bucketName") or "", action.get("objectKey") or ""
            if not self.cfg.ses_bucket or bucket != self.cfg.ses_bucket:
                raise InboundRejected("The mail is in a bucket other than INBOUND_SES_BUCKET")
            try:
                raw = self.fetch(bucket, key, self.cfg.ses_region)
            except Exception as exc:  # S3 hiccup: SNS retries
                log.warning("Inbound SES: could not read s3://%s/%s: %s", bucket, key, exc)
                raise InboundUnavailable("Could not read the mail from S3") from exc
        else:
            raise InboundRejected("The notification carries no mail and no S3 location")
        recipients = _addresses(receipt.get("recipients")) or _addresses(mail.get("destination"))
        return Delivery(self.name, raw, recipients, verdict, mail.get("source"), hold_reason=hold)


# ---------------------------------------------------------------- Resend

def resend_fetch(email_id: str, api_key: str) -> dict:  # pragma: no cover - LIVE STUB, never run in tests
    """LIVE STUB: the received mail's content from Resend's receiving API. Written from the documentation
    and not yet run against Resend; check the response shape before relying on it."""
    import httpx

    r = httpx.get(f"https://api.resend.com/emails/receiving/{email_id}", headers={"Authorization": f"Bearer {api_key}"},
                  timeout=20)
    r.raise_for_status()
    body = r.json()
    for a in body.get("attachments") or []:
        if a.get("download_url") and not a.get("content"):
            got = httpx.get(a["download_url"], timeout=60)
            got.raise_for_status()
            import base64

            a["content"] = base64.b64encode(got.content).decode()
    return body


class Resend:
    name = "resend"

    def __init__(self, cfg: InboundConfig | None = None, now: Callable[[], float] = time.time,
                 fetch: Callable[[str, str], dict] | None = None):
        self.cfg, self.now = cfg or config(), now
        self.fetch = fetch or resend_fetch

    def verify(self, req: Request) -> None:
        from .mail import ResendWebhook, WebhookError

        if not self.cfg.resend_webhook_secret:
            raise InboundRejected("INBOUND_RESEND_WEBHOOK_SECRET is not set")
        try:
            ResendWebhook(secret=self.cfg.resend_webhook_secret, now=self.now).verify(req.headers, req.body)
        except WebhookError as exc:
            raise InboundRejected(str(exc)) from exc

    def parse(self, req: Request) -> Delivery:
        data = _json(req.body)
        if data.get("type") != "email.received":
            return Delivery(self.name, note="Not a received mail")
        inner = data.get("data") or {}
        if inner.get("raw"):
            return Delivery(self.name, b64(inner["raw"]), _addresses(inner.get("to")), Verdict(source="resend"), None)
        attachments = inner.get("attachments") or []
        if attachments and not all(a.get("content") for a in attachments if isinstance(a, dict)):
            if not self.cfg.resend_api_key:
                raise InboundUnavailable("INBOUND_RESEND_API_KEY is not set, so the mail's content cannot be fetched")
            try:
                inner = {**inner, **self.fetch(str(inner.get("email_id") or ""), self.cfg.resend_api_key)}
            except Exception as exc:
                raise InboundUnavailable("Could not fetch the mail from Resend") from exc
            attachments = inner.get("attachments") or []
        headers = inner.get("headers") or {}
        header_list = list(headers.items()) if isinstance(headers, dict) else [
            (h.get("name", ""), h.get("value", "")) for h in headers if isinstance(h, dict)]
        when = None
        try:
            when = datetime.fromisoformat(str(inner.get("created_at"))) if inner.get("created_at") else None
        except ValueError:
            when = None
        raw = build_mime(
            from_=str(inner.get("from") or ""), to=_addresses(inner.get("to")) or [""], subject=str(inner.get("subject") or ""),
            message_id=inner.get("message_id"), date=when, text=str(inner.get("text") or ""), html=str(inner.get("html") or ""),
            headers=header_list,
            attachments=[Attachment(a.get("filename") or "attachment", a.get("content_type") or "application/octet-stream",
                                    b64(a.get("content"))) for a in attachments if isinstance(a, dict)],
        )
        return Delivery(self.name, raw, _addresses(inner.get("to")), Verdict(source="resend"), None)


# ---------------------------------------------------------------- generic raw MIME + HMAC

def generic_secret(cfg: InboundConfig) -> str:
    if cfg.hmac_secret:
        return cfg.hmac_secret
    from ..config import settings

    if settings.env == "dev" and cfg.provider == "mock":
        return DEV_SECRET
    return ""


def sign(secret: str, body: bytes, stamp: int | None = None) -> dict[str, str]:
    """The headers our relay sends with a raw mail (also used by the tests)."""
    stamp = int(time.time()) if stamp is None else stamp
    mac = hmac.new(secret.encode(), f"{stamp}.".encode() + body, hashlib.sha256).hexdigest()
    return {"X-Inbound-Timestamp": str(stamp), "X-Inbound-Signature": f"sha256={mac}"}


class Generic:
    name = "generic"
    TOLERANCE = 300

    def __init__(self, cfg: InboundConfig | None = None, now: Callable[[], float] = time.time):
        self.cfg, self.now = cfg or config(), now

    def verify(self, req: Request) -> None:
        secret = generic_secret(self.cfg)
        if not secret:
            raise InboundRejected("INBOUND_HMAC_SECRET is not set")
        stamp, given = req.header("x-inbound-timestamp"), req.header("x-inbound-signature")
        if not (stamp and given):
            raise InboundRejected("Signature headers are missing")
        try:
            if abs(self.now() - int(stamp)) > self.TOLERANCE:
                raise InboundRejected("The signature is too old")
        except ValueError as exc:
            raise InboundRejected("Bad timestamp") from exc
        expected = "sha256=" + hmac.new(secret.encode(), f"{stamp}.".encode() + req.body, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, given.strip()):
            raise InboundRejected("The signature does not match")

    def parse(self, req: Request) -> Delivery:
        verdict_header = req.header("x-inbound-verdict")
        verdict = parse_auth_results(verdict_header) if verdict_header else Verdict(source="generic")
        if verdict_header:
            verdict.source = "relay"
        return Delivery(self.name, req.body, _addresses(req.header("x-inbound-recipient")), verdict,
                        req.header("x-inbound-envelope-from") or None)


ADAPTERS: dict[str, type] = {"postmark": Postmark, "mailgun": Mailgun, "mailgun-mime": Mailgun, "ses": Ses,
                             "resend": Resend, "generic": Generic}


def adapter_for(provider: str, cfg: InboundConfig | None = None):
    kind = ADAPTERS.get(provider)
    return kind(cfg) if kind else None


def _dedupe(items: list[str]) -> list[str]:
    seen: list[str] = []
    for i in items:
        if i not in seen:
            seen.append(i)
    return seen
