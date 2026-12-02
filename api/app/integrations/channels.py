"""The ways a message reaches a client: email, SMS, WhatsApp.

    from app.integrations import channels
    ch = channels.get("email")
    ch.address(client)                      # where it would go, or None
    ch.dispatch(db, firm, message, category="marketing")   # hand it over; sets message.status

Email goes through `services.mailer` (queued, then sent by the `mail.send` job). SMS and
WhatsApp are mocks for now: the message is recorded as "simulated" and nothing leaves
this machine. A later package registers a real channel with `register(MyChannel())`
under the same name, and every screen and job picks it up.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Protocol

from sqlalchemy.orm import Session


class Channel(Protocol):
    name: str  # email | sms | whatsapp
    label: str

    @property
    def simulated(self) -> bool: ...

    def address(self, client) -> str | None: ...

    def dispatch(self, db: Session, firm, message, *, category: str, enqueue_job: bool = True):
        """Hand `message` (a models.Message with to_address set) over for sending and set its status.
        Returns whatever the channel keeps for it (a MailOutbox row for email), or None."""
        ...


class EmailChannel:
    name = "email"
    label = "Email"

    @property
    def simulated(self) -> bool:
        from .mail import is_simulated

        return is_simulated()

    def address(self, client) -> str | None:
        return (client.email or "").strip() or None

    def dispatch(self, db: Session, firm, message, *, category: str, enqueue_job: bool = True):
        from ..services import mailer
        from ..services.email_templates import render_text_email

        html, text = render_text_email(firm, message.subject, message.body or "", category=category)
        try:
            row = mailer.send_email(db, firm.id, message.to_address, message.subject, html, text, category,
                                    message_id=message.id, enqueue_job=enqueue_job)
        except mailer.MailInputError as exc:
            message.status, message.error = "failed", str(exc)[:300]
            return None
        message.status = row.status  # queued, or suppressed
        message.error = (row.error or None) and row.error[:300]
        return row


class MockTextChannel:
    """SMS or WhatsApp without a provider: recorded as simulated."""

    simulated = True

    def __init__(self, name: str, label: str):
        self.name, self.label = name, label

    def address(self, client) -> str | None:
        return (client.mobile or "").strip() or None

    def dispatch(self, db: Session, firm, message, *, category: str, enqueue_job: bool = True):
        message.status, message.error, message.sent_at = "simulated", None, datetime.now(UTC)
        return None


_registry: dict[str, Channel] = {}


def register(channel: Channel) -> None:
    """Add a channel, or replace the one with the same name."""
    _registry[channel.name] = channel


def get(name: str) -> Channel:
    try:
        return _registry[name]
    except KeyError:
        raise KeyError(f"No channel named {name!r}") from None


def names() -> tuple[str, ...]:
    return tuple(_registry)


def all_channels() -> list[Channel]:
    return list(_registry.values())


register(EmailChannel())
register(MockTextChannel("sms", "SMS"))
register(MockTextChannel("whatsapp", "WhatsApp"))
