"""WhatsApp: the business API channel, opt-ins, approved templates and delivery statuses.

Two ways a message reaches an investor on WhatsApp:

1. Click-to-chat (no provider needed): the office opens `https://wa.me/<number>?text=…` on its own
   phone or WhatsApp Web, with the text filled in and, if wanted, a link to a report
   (`integrations.whatsapp_share`). The person presses send in WhatsApp; nothing is sent from here.
2. A business service provider (BSP) for campaigns, greetings and reminders: the "whatsapp" channel in
   `integrations.channels`, which this module replaces with `WhatsAppChannel`.

WHATSAPP_MODE picks the provider:
- `mock` (the default): nothing leaves this machine; each message is recorded as "simulated".
- `meta` (Meta Cloud API), `gupshup`, `aisensy`: LIVE STUBS. The request each would make is built
  (`build_request`), but `send` raises LiveNotConnected, so a queued message fails with a plain reason
  and nothing is sent. Connecting a provider means writing its `send` and checking its webhook payload
  against the provider's documentation and a test number.

Rules the channel keeps whatever the mode:
- An investor must have opted in to WhatsApp for the number the message goes to
  (`whatsapp_opt_ins`); without it the message is "suppressed" with the reason "No WhatsApp opt-in".
- Marketing consent and reminder withdrawals are checked before this, in `services.engage.consent_block`.
- A live provider needs an approved template (`whatsapp_templates`) for the kind of message; without one
  the message fails ("No approved WhatsApp template …"). In mock mode the template the live send would
  use is noted on the send record.

Delivery statuses come back on POST /api/whatsapp/hooks/{provider} (`verify_webhook`, `parse_webhook`):
sent → "sent", delivered → "delivered", read → "opened", failed → "failed", and a reply of STOP withdraws
the opt-in. Only the provider WHATSAPP_MODE names is listened to (in mock mode, none), and never with an
empty secret; outside ENV=dev the development secrets and short ones are refused too.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Literal

from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..jobs.registry import JobContext, handler
from ..model_parts.whatsapp import WhatsAppOptIn, WhatsAppTemplate
from . import channels
from .textmsg import LiveNotConnected, fail, normalise_mobile, queue_live, record_send, run_send_job

if TYPE_CHECKING:
    from ..models import Client, Firm, Message
    from ..model_parts.whatsapp import TextSend

DEV_APP_SECRET = "dev-whatsapp-app-secret"
DEV_VERIFY_TOKEN = "dev-whatsapp-verify"
DEV_HOOK_TOKEN = "dev-whatsapp-hook"


class WhatsAppSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", env_prefix="WHATSAPP_")

    # WHATSAPP_MODE: mock (simulated) | meta | gupshup | aisensy (live stubs: nothing is sent yet)
    mode: Literal["mock", "meta", "gupshup", "aisensy"] = "mock"
    # WHATSAPP_API_KEY: the provider's access token or API key
    api_key: str = ""
    # WHATSAPP_PHONE_NUMBER_ID: Meta Cloud API phone number id (Gupshup: the source number; AiSensy: unused)
    phone_number_id: str = ""
    # WHATSAPP_APP_NAME: Gupshup app name
    app_name: str = ""
    # WHATSAPP_APP_SECRET: Meta app secret; signs the webhook (X-Hub-Signature-256)
    app_secret: str = DEV_APP_SECRET
    # WHATSAPP_VERIFY_TOKEN: what Meta sends back when the webhook is first subscribed
    verify_token: str = DEV_VERIFY_TOKEN
    # WHATSAPP_HOOK_TOKEN: Gupshup / AiSensy webhooks carry it as ?token=… (they do not sign their calls)
    hook_token: str = DEV_HOOK_TOKEN
    # WHATSAPP_COUNTRY_CODE: added to ten-digit mobile numbers
    country_code: str = "91"
    # WHATSAPP_LINK_DAYS: how long a shared report link works
    link_days: int = 7


whatsapp_settings = WhatsAppSettings()

PROVIDER_LABELS = {"mock": "Simulated (no provider)", "meta": "Meta Cloud API", "gupshup": "Gupshup", "aisensy": "AiSensy"}
LIVE_PROVIDERS = ("meta", "gupshup", "aisensy")
# what a template's numbered placeholders can be filled with
PARAM_FIELDS = ("client_name", "firm_name", "message", "subject")
STOP_WORDS = {"stop", "unsubscribe", "stop all", "optout", "opt out"}
MAX_PARAM = 1024


def mode() -> str:
    return whatsapp_settings.mode


def is_simulated() -> bool:
    return whatsapp_settings.mode == "mock"


def wa_number(raw: str | None) -> str | None:
    return normalise_mobile(raw, whatsapp_settings.country_code)


def wa_me_url(number: str | None, text: str) -> str:
    """The click-to-chat link: opens WhatsApp with `text` typed in, to `number` (or a contact the
    person picks, without one). The text is percent-encoded (UTF-8), spaces as %20."""
    from urllib.parse import quote

    return f"https://wa.me/{number or ''}?text={quote(text, safe='')}"


# ---------------------------------------------------------------- opt-ins

def open_opt_in(db: Session, client_id: int) -> WhatsAppOptIn | None:
    return db.scalar(select(WhatsAppOptIn).where(WhatsAppOptIn.client_id == client_id, WhatsAppOptIn.withdrawn_at.is_(None)))


def opt_in_problem(db: Session, client: Client) -> str | None:
    """Why a provider may not message this client on WhatsApp, or None."""
    row = open_opt_in(db, client.id)
    if row is None or row.firm_id != client.firm_id:
        return "No WhatsApp opt-in"
    if row.mobile != wa_number(client.mobile):
        return "WhatsApp opt-in was for another number"
    return None


def record_opt_in(db: Session, firm_id: int, client: Client, *, source: str, note: str | None = None,
                  given_by: int | None = None) -> WhatsAppOptIn:
    """Record an opt-in for the client's current mobile number. An open opt-in for the same number is
    kept as it is; one for another number is closed first."""
    number = wa_number(client.mobile)
    if not number:
        raise ValueError("Add a valid mobile number for this client first")
    db.execute(select(WhatsAppOptIn.id).where(WhatsAppOptIn.client_id == client.id).with_for_update())
    row = open_opt_in(db, client.id)
    if row is not None and row.mobile == number:
        return row
    now = datetime.now(UTC)
    if row is not None:
        row.withdrawn_at, row.withdrawn_reason = now, "Mobile number changed"
        db.flush()
    row = WhatsAppOptIn(firm_id=firm_id, client_id=client.id, mobile=number, source=source,
                        note=(note or "").strip()[:300] or None, given_by=given_by, given_at=now)
    db.add(row)
    db.flush()
    return row


def withdraw_opt_in(db: Session, client_id: int, reason: str) -> WhatsAppOptIn | None:
    row = open_opt_in(db, client_id)
    if row is not None:
        row.withdrawn_at, row.withdrawn_reason = datetime.now(UTC), reason[:120]
    return row


# ---------------------------------------------------------------- templates

PLACEHOLDER = re.compile(r"\{\{\s*(\d+)\s*\}\}")


def placeholders(body: str) -> list[int]:
    """The numbered placeholders in a template body, in order of number."""
    return sorted({int(n) for n in PLACEHOLDER.findall(body)})


def template_for(db: Session, firm_id: int, kind: str) -> WhatsAppTemplate | None:
    """The firm's first approved template that carries this kind of message."""
    rows = db.scalars(select(WhatsAppTemplate).where(WhatsAppTemplate.firm_id == firm_id, WhatsAppTemplate.status == "approved")
                      .order_by(WhatsAppTemplate.id))
    return next((t for t in rows if kind in (t.uses or [])), None)


def flat(value: str) -> str:
    """WhatsApp refuses template values with new lines, tabs or more than four spaces in a row."""
    return re.sub(r"\s{2,}", " ", re.sub(r"[\r\n\t]+", " ", value or "")).strip()[:MAX_PARAM]


def template_values(template: WhatsAppTemplate, message: Message, firm: Firm) -> list[str]:
    client = message.client
    source = {"client_name": client.name if client else "", "firm_name": firm.name, "message": message.body or "",
              "subject": message.subject or ""}
    return [flat(source.get(name, "")) for name in template.params or []]


# ---------------------------------------------------------------- provider adapters

@dataclass
class Outgoing:
    to: str
    template: str
    language: str
    values: list[str] = field(default_factory=list)


class MockWhatsApp:
    name = "mock"
    simulated = True

    def build_request(self, msg: Outgoing) -> dict:
        return {"to": msg.to, "template": msg.template, "language": msg.language, "values": msg.values}

    def send(self, msg: Outgoing) -> str:
        return "mock-" + secrets.token_hex(12)


class MetaCloudApi:
    """LIVE STUB: Meta WhatsApp Cloud API. `build_request` gives the call it would make; `send` does not make it."""

    name = "meta"
    simulated = False
    version = "v21.0"

    def build_request(self, msg: Outgoing) -> dict:
        s = whatsapp_settings
        components = [{"type": "body", "parameters": [{"type": "text", "text": v} for v in msg.values]}] if msg.values else []
        return {
            "method": "POST", "url": f"https://graph.facebook.com/{self.version}/{s.phone_number_id}/messages",
            "headers": {"Authorization": "Bearer <WHATSAPP_API_KEY>", "Content-Type": "application/json"},
            "json": {"messaging_product": "whatsapp", "to": msg.to, "type": "template",
                     "template": {"name": msg.template, "language": {"code": msg.language}, "components": components}},
        }

    def send(self, msg: Outgoing) -> str:
        raise LiveNotConnected("WhatsApp through Meta Cloud API is not connected yet (live stub), so nothing was sent")


class GupshupApi:
    """LIVE STUB: Gupshup WhatsApp template messages."""

    name = "gupshup"
    simulated = False

    def build_request(self, msg: Outgoing) -> dict:
        s = whatsapp_settings
        return {
            "method": "POST", "url": "https://api.gupshup.io/wa/api/v1/template/msg",
            "headers": {"apikey": "<WHATSAPP_API_KEY>", "Content-Type": "application/x-www-form-urlencoded"},
            "data": {"channel": "whatsapp", "source": s.phone_number_id, "destination": msg.to, "src.name": s.app_name,
                     "template": json.dumps({"id": msg.template, "params": msg.values})},
        }

    def send(self, msg: Outgoing) -> str:
        raise LiveNotConnected("WhatsApp through Gupshup is not connected yet (live stub), so nothing was sent")


class AiSensyApi:
    """LIVE STUB: AiSensy campaigns API (an AiSensy "API campaign" stands for an approved template)."""

    name = "aisensy"
    simulated = False

    def build_request(self, msg: Outgoing) -> dict:
        return {
            "method": "POST", "url": "https://backend.aisensy.com/campaign/t1/api/v2",
            "json": {"apiKey": "<WHATSAPP_API_KEY>", "campaignName": msg.template, "destination": msg.to,
                     "userName": msg.values[0] if msg.values else "", "templateParams": msg.values},
        }

    def send(self, msg: Outgoing) -> str:
        raise LiveNotConnected("WhatsApp through AiSensy is not connected yet (live stub), so nothing was sent")


ADAPTERS = {"mock": MockWhatsApp, "meta": MetaCloudApi, "gupshup": GupshupApi, "aisensy": AiSensyApi}


def get_adapter():
    return ADAPTERS[whatsapp_settings.mode]()


def hook_secrets() -> dict[str, str]:
    """The secrets the active provider's webhook is checked with (none in mock mode: no hook is accepted)."""
    s = whatsapp_settings
    if s.mode == "meta":
        return {"WHATSAPP_APP_SECRET": s.app_secret, "WHATSAPP_VERIFY_TOKEN": s.verify_token}
    if s.mode in ("gupshup", "aisensy"):
        return {"WHATSAPP_HOOK_TOKEN": s.hook_token}
    return {}


DEV_SECRETS = {DEV_APP_SECRET, DEV_VERIFY_TOKEN, DEV_HOOK_TOKEN}
MIN_SECRET = 16


def secret_problem(name: str, value: str) -> str | None:
    """Why a webhook secret cannot be trusted: empty, the public development value, or too short."""
    if not value or not value.strip():
        return f"{name} is not set"
    if value in DEV_SECRETS:
        return f"{name} is the development value"
    if len(value) < MIN_SECRET:
        return f"{name} is shorter than {MIN_SECRET} characters"
    return None


def live_problems() -> list[str]:
    """What a live provider still needs (empty in mock mode). For the status screen and settings_guard."""
    s = whatsapp_settings
    if s.mode == "mock":
        return []
    out = []
    if not s.api_key:
        out.append("WHATSAPP_API_KEY is not set")
    if s.mode in ("meta", "gupshup") and not s.phone_number_id:
        out.append("WHATSAPP_PHONE_NUMBER_ID is not set")
    if s.mode == "gupshup" and not s.app_name:
        out.append("WHATSAPP_APP_NAME is not set")
    out += [p for p in (secret_problem(k, v) for k, v in hook_secrets().items()) if p]
    out.append(f"The {PROVIDER_LABELS[s.mode]} adapter is a stub: messages fail until it is written and tested")
    return out


# ---------------------------------------------------------------- the channel

class WhatsAppChannel:
    name = "whatsapp"
    label = "WhatsApp"
    job_kind = "whatsapp.send"

    @property
    def simulated(self) -> bool:
        return is_simulated()

    def address(self, client) -> str | None:
        return wa_number(client.mobile)

    def dispatch(self, db: Session, firm, message, *, category: str, enqueue_job: bool = True):
        """Check the opt-in and the template, then record the message as simulated (mock) or leave it
        queued for the `whatsapp.send` job (live). Returns None: nothing for the email batcher.

        `enqueue_job=False` (a campaign's fan-out, greetings) asks email to wait for the caller's batches.
        The text send job needs no such wait: it is queued here, locked until the caller commits, and
        never marks a campaign sent while its fan-out is still running (see `textmsg`)."""
        client = message.client or (db.get(_client_model(), message.client_id) if message.client_id else None)
        why = opt_in_problem(db, client) if client is not None else "No WhatsApp opt-in"
        if why:
            message.status, message.error = "suppressed", why
            return None
        template = template_for(db, firm.id, message.kind)
        name = f"{template.name} ({template.language})" if template else None
        if is_simulated():
            message.status, message.error, message.sent_at = "simulated", None, datetime.now(UTC)
            note = None if template else f"No approved template for {message.kind} messages: a live provider would refuse it"
            adapter = MockWhatsApp()
            pid = adapter.send(Outgoing(message.to_address or "", template.name if template else "", "en"))
            record_send(db, message, channel="whatsapp", provider="mock", status="simulated", template_name=name,
                        provider_message_id=pid, note=note)
            return None
        if template is None:
            fail(message, f"No approved WhatsApp template for {message.kind} messages. Add one on Engage → WhatsApp")
            record_send(db, message, channel="whatsapp", provider=mode(), status="failed", error=message.error)
            return None
        record_send(db, message, channel="whatsapp", provider=mode(), status="queued", template_name=name)
        queue_live(db, message, self.job_kind)
        return None


def _client_model():
    from ..models import Client

    return Client


def send_one(db: Session, message: Message, send: TextSend | None) -> None:
    """Hand one queued message to the live provider (called by the `whatsapp.send` job)."""
    from ..models import Firm

    firm = db.get(Firm, message.firm_id)
    client = message.client
    why = opt_in_problem(db, client) if client is not None else "No WhatsApp opt-in"
    if why:  # withdrawn since it was queued
        message.status, message.error = "suppressed", why
        if send is not None:
            send.status, send.error = "suppressed", why
        return
    template = template_for(db, message.firm_id, message.kind)
    if template is None:
        fail(message, f"No approved WhatsApp template for {message.kind} messages", send)
        return
    adapter = get_adapter()
    out = Outgoing(message.to_address or "", template.name, template.language, template_values(template, message, firm))
    try:
        pid = adapter.send(out)
    except LiveNotConnected as exc:
        fail(message, str(exc), send)
        return
    message.status, message.error, message.sent_at = ("simulated" if adapter.simulated else "sent"), None, datetime.now(UTC)
    if send is not None:
        send.provider, send.provider_message_id, send.status = adapter.name, pid, message.status


@handler("whatsapp.send", timeout=1800, max_attempts=6)
def send_job(ctx: JobContext) -> dict:
    """Send the firm's queued WhatsApp messages (all firms' when the job has no firm)."""
    return {**run_send_job(ctx, "whatsapp", send_one), "mode": mode()}


channels.register(WhatsAppChannel())


# ---------------------------------------------------------------- delivery-status webhook

class WebhookError(Exception):
    pass


@dataclass
class StatusEvent:
    provider_message_id: str
    status: str
    error: str | None = None


@dataclass
class Reply:
    from_number: str
    text: str


def usable_secret(name: str, value: str) -> str:
    """The secret, or WebhookError when it cannot be trusted. Outside ENV=dev a development or short
    value is refused too; an empty one never works, as anyone could sign or send it."""
    from ..config import settings

    if not value or not value.strip():
        raise WebhookError(f"{name} is not set")
    if settings.env != "dev" and secret_problem(name, value):
        raise WebhookError(secret_problem(name, value))
    return value


def verify_webhook(provider: str, headers: dict[str, str], body: bytes, query: dict[str, str]) -> None:
    """Raise WebhookError unless the call is from the provider WHATSAPP_MODE names: Meta signs the body
    with the app secret (X-Hub-Signature-256); Gupshup and AiSensy carry WHATSAPP_HOOK_TOKEN in the query
    string. In mock mode no call is accepted."""
    s = whatsapp_settings
    if provider not in LIVE_PROVIDERS or provider != s.mode:
        raise WebhookError(f"{provider} is not the WhatsApp provider in use")
    if provider == "meta":
        secret = usable_secret("WHATSAPP_APP_SECRET", s.app_secret)
        given = headers.get("x-hub-signature-256", "")
        want = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
        if not given or not hmac.compare_digest(given, want):
            raise WebhookError("bad signature")
        return
    token = usable_secret("WHATSAPP_HOOK_TOKEN", s.hook_token)
    given = query.get("token") or ""
    if not given or not hmac.compare_digest(given.encode(), token.encode()):
        raise WebhookError("bad token")


def verify_subscription(given: str | None) -> bool:
    """Meta's one-time subscription check (GET hub.verify_token), only when Meta is the provider."""
    if whatsapp_settings.mode != "meta" or not given:
        return False
    try:
        token = usable_secret("WHATSAPP_VERIFY_TOKEN", whatsapp_settings.verify_token)
    except WebhookError:
        return False
    return hmac.compare_digest(given.encode(), token.encode())


def parse_webhook(provider: str, body: bytes) -> tuple[list[StatusEvent], list[Reply]]:
    """Statuses and replies in a provider's webhook call. The Meta shape follows its Cloud API
    documentation; Gupshup's and AiSensy's are from their documentation and not yet checked against
    real calls."""
    try:
        data = json.loads(body or b"{}")
    except ValueError:
        raise WebhookError("not JSON") from None
    events: list[StatusEvent] = []
    replies: list[Reply] = []
    if provider == "meta":
        for entry in data.get("entry") or []:
            for change in entry.get("changes") or []:
                value = change.get("value") or {}
                for st in value.get("statuses") or []:
                    errors = st.get("errors") or []
                    err = errors[0].get("title") or errors[0].get("message") if errors else None
                    if st.get("id") and st.get("status"):
                        events.append(StatusEvent(str(st["id"]), str(st["status"]), err))
                for m in value.get("messages") or []:
                    if m.get("type") == "text" and m.get("from"):
                        replies.append(Reply(str(m["from"]), str((m.get("text") or {}).get("body") or "")))
                    elif m.get("type") == "button" and m.get("from"):
                        replies.append(Reply(str(m["from"]), str((m.get("button") or {}).get("text") or "")))
    elif provider == "gupshup":
        items = data if isinstance(data, list) else [data]
        for item in items:
            payload = item.get("payload") or {}
            if item.get("type") == "message-event":
                pid = payload.get("gsId") or payload.get("id")
                inner = payload.get("payload") or {}
                if pid and payload.get("type"):
                    events.append(StatusEvent(str(pid), str(payload["type"]), inner.get("reason")))
            elif item.get("type") == "message" and payload.get("type") == "text":
                sender = (payload.get("sender") or {}).get("phone") or payload.get("source")
                if sender:
                    replies.append(Reply(str(sender), str((payload.get("payload") or {}).get("text") or "")))
    elif provider == "aisensy":
        items = data if isinstance(data, list) else [data]
        for item in items:
            pid, st = item.get("messageId") or item.get("id"), item.get("status")
            if pid and st:
                events.append(StatusEvent(str(pid), str(st).lower(), item.get("failureReason")))
    return events, replies


def apply_reply(db: Session, reply: Reply) -> int:
    """A STOP reply withdraws the opt-ins for that number, in each firm that messaged it. Returns how many."""
    from ..models import Message

    if reply.text.strip().lower() not in STOP_WORDS:
        return 0
    number = wa_number("+" + reply.from_number.lstrip("+")) or reply.from_number
    firms = set(db.scalars(select(Message.firm_id).where(Message.channel == "whatsapp", Message.to_address == number)))
    if not firms:
        return 0
    rows = list(db.scalars(select(WhatsAppOptIn).where(WhatsAppOptIn.mobile == number, WhatsAppOptIn.withdrawn_at.is_(None),
                                                       WhatsAppOptIn.firm_id.in_(firms))))
    for row in rows:
        row.withdrawn_at, row.withdrawn_reason = datetime.now(UTC), "Replied STOP on WhatsApp"
    return len(rows)
