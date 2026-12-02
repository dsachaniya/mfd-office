"""SMS: the "sms" channel with India's DLT rules.

Every commercial SMS in India goes out under the sender's principal entity id (PE id) and a header
(sender id), and its text must match a template registered on a DLT platform; the operator drops
anything else. So the channel looks for the firm's registered template (`sms_templates`) whose text
matches the message, `{#var#}` standing for up to 30 characters of anything.

SMS_MODE picks the gateway:
- `mock` (the default): nothing leaves this machine; each message is recorded as "simulated", with a
  note when no DLT template matches (a live gateway would refuse it).
- `msg91`, `gupshup`: LIVE STUBS. The request each would make is built (`build_request`), but `send`
  raises LiveNotConnected, so a queued message fails with a plain reason and nothing is sent.

A live gateway also needs SMS_DLT_ENTITY_ID and SMS_SENDER_ID; without them, or without a matching
template, the message fails at once. Marketing consent is checked before this, in
`services.engage.consent_block`.
"""

from __future__ import annotations

import re
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Literal

from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..jobs.registry import JobContext, handler
from ..model_parts.sms import SmsTemplate
from . import channels
from .textmsg import LiveNotConnected, fail, normalise_mobile, queue_live, record_send, run_send_job

if TYPE_CHECKING:
    from ..model_parts.whatsapp import TextSend
    from ..models import Message


class SmsSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", env_prefix="SMS_")

    # SMS_MODE: mock (simulated) | msg91 | gupshup (live stubs: nothing is sent yet)
    mode: Literal["mock", "msg91", "gupshup"] = "mock"
    # SMS_API_KEY: the gateway's key
    api_key: str = ""
    # SMS_DLT_ENTITY_ID: the principal entity id registered on the DLT platform (19 digits)
    dlt_entity_id: str = ""
    # SMS_SENDER_ID: the registered header, six letters (e.g. MFDOFC)
    sender_id: str = ""
    # SMS_COUNTRY_CODE: added to ten-digit mobile numbers
    country_code: str = "91"


sms_settings = SmsSettings()

PROVIDER_LABELS = {"mock": "Simulated (no gateway)", "msg91": "MSG91", "gupshup": "Gupshup SMS"}
VAR = "{#var#}"
VAR_MAX = 30  # DLT: a variable is at most 30 characters


def mode() -> str:
    return sms_settings.mode


def is_simulated() -> bool:
    return sms_settings.mode == "mock"


MAX_TEXT = 2000  # longer text is never matched (no DLT template is that long)
SPACE = re.compile(r"\s+")


def squash(text: str) -> str:
    """Runs of spaces and line breaks as one space, as the operators' scrubbing is lenient about white space."""
    return SPACE.sub(" ", text).strip()


def template_parts(body: str) -> list[str | None]:
    """The registered text as a list: literal pieces (white space squashed) and None for each `{#var#}`.
    A piece that is only white space between two variables is kept as " " and may also be left out."""
    out: list[str | None] = []
    for i, piece in enumerate(body.strip().split(VAR)):
        if i:
            out.append(None)
        if piece:
            out.append(SPACE.sub(" ", piece))
    return out


def matches(body: str, text: str) -> bool:
    """Whether the text fits the registered template, `{#var#}` standing for 1 to 30 characters.

    Linear, with no backtracking: the positions in the text the template can have reached so far are
    kept as the bits of one integer. A literal piece moves on the positions where it occurs; a variable
    spreads each position 1 to 30 places further. So two variables side by side cost the same as one."""
    text = squash(text)
    if len(text) > MAX_TEXT:
        return False
    n = len(text)
    full = (1 << (n + 1)) - 1
    reach = 1  # bit p set: the template so far can end at position p
    for part in template_parts(body):
        if part is None:
            spread = 0
            for k in range(1, VAR_MAX + 1):
                spread |= reach << k
            reach = spread & full
        else:
            at = 0
            start = text.find(part)
            while start != -1:
                at |= 1 << start
                start = text.find(part, start + 1)
            moved = (reach & at) << len(part)
            reach = (moved | reach) & full if part == " " else moved & full
        if not reach:
            return False
    return bool(reach >> n & 1)


def match_template(db: Session, firm_id: int, text: str, kind: str) -> SmsTemplate | None:
    """The firm's registered template for this kind of message whose text the message matches."""
    if len(text) > MAX_TEXT:
        return None
    rows = db.scalars(select(SmsTemplate).where(SmsTemplate.firm_id == firm_id).order_by(SmsTemplate.id))
    return next((t for t in rows if kind in (t.uses or []) and matches(t.body, text)), None)


def segments(text: str) -> int:
    """How many SMS the text takes: 160 / 153 characters in GSM letters, 70 / 67 in Unicode (Hindi, ₹ …)."""
    gsm = all(ord(c) < 128 for c in text)
    single, multi = (160, 153) if gsm else (70, 67)
    return 1 if len(text) <= single else -(-len(text) // multi)


# ---------------------------------------------------------------- gateways

@dataclass
class OutgoingSms:
    to: str
    text: str
    dlt_template_id: str


class MockSms:
    name = "mock"
    simulated = True

    def build_request(self, msg: OutgoingSms) -> dict:
        return {"to": msg.to, "text": msg.text, "dlt_template_id": msg.dlt_template_id}

    def send(self, msg: OutgoingSms) -> str:
        return "mock-" + secrets.token_hex(12)


class Msg91Sms:
    """LIVE STUB: MSG91."""

    name = "msg91"
    simulated = False

    def build_request(self, msg: OutgoingSms) -> dict:
        s = sms_settings
        return {
            "method": "POST", "url": "https://control.msg91.com/api/v5/flow/",
            "headers": {"authkey": "<SMS_API_KEY>", "Content-Type": "application/json"},
            "json": {"template_id": msg.dlt_template_id, "sender": s.sender_id, "DLT_TE_ID": msg.dlt_template_id,
                     "PE_ID": s.dlt_entity_id, "recipients": [{"mobiles": msg.to}], "message": msg.text},
        }

    def send(self, msg: OutgoingSms) -> str:
        raise LiveNotConnected("SMS through MSG91 is not connected yet (live stub), so nothing was sent")


class GupshupSms:
    """LIVE STUB: Gupshup Enterprise SMS."""

    name = "gupshup"
    simulated = False

    def build_request(self, msg: OutgoingSms) -> dict:
        s = sms_settings
        return {
            "method": "POST", "url": "https://enterprise.smsgupshup.com/GatewayAPI/rest",
            "data": {"method": "SendMessage", "send_to": msg.to, "msg": msg.text, "msg_type": "TEXT", "auth_scheme": "plain",
                     "principalEntityId": s.dlt_entity_id, "dltTemplateId": msg.dlt_template_id, "mask": s.sender_id,
                     "password": "<SMS_API_KEY>"},
        }

    def send(self, msg: OutgoingSms) -> str:
        raise LiveNotConnected("SMS through Gupshup is not connected yet (live stub), so nothing was sent")


GATEWAYS = {"mock": MockSms, "msg91": Msg91Sms, "gupshup": GupshupSms}


def get_gateway():
    return GATEWAYS[sms_settings.mode]()


def live_problems() -> list[str]:
    s = sms_settings
    if s.mode == "mock":
        return []
    out = []
    if not s.api_key:
        out.append("SMS_API_KEY is not set")
    if not re.fullmatch(r"\d{19}", s.dlt_entity_id or ""):
        out.append("SMS_DLT_ENTITY_ID is not a 19-digit DLT entity id")
    if not re.fullmatch(r"[A-Za-z]{6}", s.sender_id or ""):
        out.append("SMS_SENDER_ID is not a six-letter header")
    out.append(f"The {PROVIDER_LABELS[s.mode]} adapter is a stub: messages fail until it is written and tested")
    return out


# ---------------------------------------------------------------- the channel

class SmsChannel:
    name = "sms"
    label = "SMS"
    job_kind = "sms.send"

    @property
    def simulated(self) -> bool:
        return is_simulated()

    def address(self, client) -> str | None:
        return normalise_mobile(client.mobile, sms_settings.country_code)

    def dispatch(self, db: Session, firm, message, *, category: str, enqueue_job: bool = True):
        text = (message.body or "").strip()
        template = match_template(db, firm.id, text, message.kind)
        name = f"{template.name} ({template.dlt_template_id})" if template else None
        if is_simulated():
            message.status, message.error, message.sent_at = "simulated", None, datetime.now(UTC)
            note = None if template else "No registered DLT template matches this text: a live gateway would refuse it"
            record_send(db, message, channel="sms", provider="mock", status="simulated", template_name=name,
                        provider_message_id=MockSms().send(OutgoingSms(message.to_address or "", text, "")), note=note)
            return None
        s = sms_settings
        if not s.dlt_entity_id or not s.sender_id:
            fail(message, "SMS is not set up: the DLT entity id and sender id are missing")
        elif template is None:
            fail(message, "This text does not match any of your registered DLT templates")
        if message.status == "failed":
            record_send(db, message, channel="sms", provider=mode(), status="failed", template_name=name, error=message.error)
            return None
        record_send(db, message, channel="sms", provider=mode(), status="queued", template_name=name)
        queue_live(db, message, self.job_kind)
        return None


def send_one(db: Session, message: Message, send: TextSend | None) -> None:
    """Hand one queued SMS to the live gateway (called by the `sms.send` job)."""
    text = (message.body or "").strip()
    template = match_template(db, message.firm_id, text, message.kind)
    if template is None:
        fail(message, "This text does not match any of your registered DLT templates", send)
        return
    gateway = get_gateway()
    try:
        pid = gateway.send(OutgoingSms(message.to_address or "", text, template.dlt_template_id))
    except LiveNotConnected as exc:
        fail(message, str(exc), send)
        return
    message.status, message.error, message.sent_at = ("simulated" if gateway.simulated else "sent"), None, datetime.now(UTC)
    if send is not None:
        send.provider, send.provider_message_id, send.status = gateway.name, pid, message.status


@handler("sms.send", timeout=1800, max_attempts=6)
def send_job(ctx: JobContext) -> dict:
    """Send the firm's queued SMS (all firms' when the job has no firm)."""
    return {**run_send_job(ctx, "sms", send_one), "mode": mode()}


channels.register(SmsChannel())
