"""Who is due a greeting or reminder, who a campaign reaches, and the sending.

A Message row is written for every client a message is meant for, then handed to its
channel (`integrations.channels`): email is queued through `services.mailer` and sent by
the `mail.send` job; SMS and WhatsApp are mocks that record the message as simulated.
Nothing is sent inside a request.
"""

from __future__ import annotations

import calendar
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..deps import Scope
from ..integrations import channels
from ..integrations.mail import merge_fields, render
from ..models import Arn, Campaign, Client, Family, Firm, Message, MessageTemplate, Sip, User
from . import consent, mailer
from .portfolio import build_book

OCCASIONS = ("birthday", "anniversary", "festival", "sip_due", "maturity")
CHANNELS = channels.names()
BASE_FIELDS = {"client_name", "firm_name"}
EVENT_FIELDS = {"scheme", "amount", "date", "days"}
ELSS_LOCK_YEARS = 3


def allowed_fields(occasion: str | None) -> set[str]:
    return BASE_FIELDS | EVENT_FIELDS if occasion in ("sip_due", "maturity") else BASE_FIELDS


def check_fields(occasion: str | None, *texts: str) -> None:
    unknown = set().union(*(merge_fields(t) for t in texts)) - allowed_fields(occasion)
    if unknown:
        names = ", ".join("{{" + n + "}}" for n in sorted(unknown))
        ok = ", ".join("{{" + n + "}}" for n in sorted(allowed_fields(occasion)))
        raise HTTPException(400, f"Unknown merge field {names}. You can use {ok}")


def kind_for(occasion: str) -> str:
    return "reminder" if occasion in ("sip_due", "maturity") else "greeting"


def rupees(amount: Decimal | float | None) -> str:
    """₹1,23,456 in the Indian grouping."""
    if amount is None:
        return ""
    n = int(round(float(amount)))
    s = str(abs(n))
    if len(s) > 3:
        head, tail = s[:-3], s[-3:]
        parts = []
        while len(head) > 2:
            parts.insert(0, head[-2:])
            head = head[:-2]
        s = ",".join([head, *parts, tail]) if head else ",".join([*parts, tail])
    return ("-" if n < 0 else "") + "₹" + s


def next_occurrence(d: date, today: date) -> date:
    """The next time the day and month of `d` come round (29 Feb falls on 28 Feb in other years)."""
    for year in (today.year, today.year + 1):
        day = min(d.day, calendar.monthrange(year, d.month)[1])
        candidate = date(year, d.month, day)
        if candidate >= today:
            return candidate
    return date(today.year + 1, d.month, min(d.day, 28))


def next_sip_date(sip: Sip, today: date) -> date | None:
    """Next instalment date from the SIP's day of month. Monthly and quarterly
    only; other frequencies are left out rather than guessed."""
    if sip.frequency not in ("Monthly", "Quarterly"):
        return None
    year, month = today.year, today.month
    for _ in range(14):
        due = date(year, month, min(sip.day, calendar.monthrange(year, month)[1]))
        on_cycle = sip.frequency == "Monthly" or (month - sip.start_date.month) % 3 == 0
        if due >= today and due >= sip.start_date and on_cycle:
            return None if sip.end_date and due > sip.end_date else due
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    return None


def add_years(d: date, years: int) -> date:
    return date(d.year + years, d.month, min(d.day, calendar.monthrange(d.year + years, d.month)[1]))


@dataclass
class Due:
    occasion: str
    client: Client
    date: date
    days: int
    scheme: str | None = None
    amount: Decimal | None = None
    template_id: int | None = None  # festivals come from a template
    label: str | None = None

    def row(self) -> dict:
        return {
            "occasion": self.occasion, "client_id": self.client.id, "client": self.client.name,
            "email": self.client.email, "mobile": self.client.mobile, "date": self.date, "days": self.days,
            "scheme": self.scheme, "amount": round(float(self.amount), 2) if self.amount is not None else None,
            "template_id": self.template_id, "label": self.label,
        }


def upcoming(db: Session, firm_id: int, days: int, today: date | None = None, occasions: set[str] | None = None) -> list[Due]:
    """Everything due from today to `days` ahead, soonest first."""
    today = today or date.today()
    last = today + timedelta(days=days)
    want = occasions or set(OCCASIONS)
    clients = {c.id: c for c in db.scalars(select(Client).where(Client.firm_id == firm_id))}
    out: list[Due] = []

    for occasion, attr in (("birthday", "dob"), ("anniversary", "anniversary")):
        if occasion not in want:
            continue
        for c in clients.values():
            born = getattr(c, attr)
            if born:
                when = next_occurrence(born, today)
                if when <= last:
                    out.append(Due(occasion, c, when, (when - today).days))

    if "sip_due" in want:
        sips = db.scalars(select(Sip).where(Sip.firm_id == firm_id, Sip.status == "active", Sip.kind == "SIP"))
        for sip in sips:
            when = next_sip_date(sip, today)
            if when and when <= last and sip.client_id in clients:
                out.append(Due("sip_due", clients[sip.client_id], when, (when - today).days, sip.scheme.name, sip.amount))

    if "maturity" in want:
        # ELSS units are locked for three years from each purchase; a lot "matures" when its lock ends.
        book = build_book(db, Scope(firm_id, None, None))
        lots: dict[tuple[int, int, date], Decimal] = {}
        for h in book.open:
            if not book.schemes[h.scheme_id].is_elss or h.client_id not in clients:
                continue
            for lot in h.lots:
                when = add_years(lot.date, ELSS_LOCK_YEARS)
                if today <= when <= last:
                    key = (h.client_id, h.scheme_id, when)
                    lots[key] = lots.get(key, Decimal(0)) + lot.units * h.nav
        for (client_id, scheme_id, when), value in lots.items():
            out.append(Due("maturity", clients[client_id], when, (when - today).days, book.schemes[scheme_id].name, value))

    if "festival" in want:
        templates = db.scalars(
            select(MessageTemplate).where(
                MessageTemplate.firm_id == firm_id, MessageTemplate.occasion == "festival",
                MessageTemplate.festival_date >= today, MessageTemplate.festival_date <= last,
            )
        )
        for t in templates:
            for c in clients.values():
                out.append(Due("festival", c, t.festival_date, (t.festival_date - today).days, template_id=t.id, label=t.name))

    return sorted(out, key=lambda d: (d.date, d.occasion, d.client.name))


def fields_for(firm: Firm, client: Client, due: Due | None = None) -> dict[str, str]:
    fields = {"client_name": client.name, "firm_name": firm.name}
    if due and due.occasion in ("sip_due", "maturity"):
        fields.update(
            scheme=due.scheme or "", amount=rupees(due.amount), date=due.date.strftime("%d %b %Y"), days=str(due.days),
        )
    return fields


def address_for(client: Client, channel: str) -> str | None:
    return channels.get(channel).address(client)


def consent_block(db: Session, client: Client, kind: str) -> str | None:
    """Why a message may not go to this investor under their consent, or None.
    Marketing (campaigns, greetings) to an investor with a login needs their marketing consent while the
    consent gate is on; reminders stop once they said no to communications. Address-level unsubscribes
    are handled separately by the mail suppression list."""
    if kind in ("campaign", "greeting") and consent.consent_settings.enforce:
        has_login = db.scalar(select(User.id).where(User.client_id == client.id).limit(1)) is not None
        # a withdrawal or a no at the gate already suppresses the address (the outbox row says so);
        # this catches an investor with a login who was never asked
        if (has_login and not consent.has_consent(db, client.id, "marketing")
                and not consent.has_withdrawn(db, client.id, "marketing")):
            return "No marketing consent"
    if kind == "reminder" and consent.has_withdrawn(db, client.id, "communications"):
        return "Investor turned off reminders"
    return None


def queue_message(
    db: Session, firm: Firm, client: Client, *, kind: str, channel: str, subject: str, body: str,
    fields: dict[str, str], campaign_id: int | None = None, enqueue_job: bool = True,
) -> tuple[Message, object | None]:
    """Merge, write the Message row the delivery report reads, and hand it to its channel.
    Returns the message and what the channel kept (the MailOutbox row for email). With
    enqueue_job=False an email is left for the caller to queue with `mailer.enqueue_batches`."""
    subject, body = render(subject, fields)[:200], render(body, fields)
    to = address_for(client, channel)
    msg = Message(firm_id=firm.id, campaign_id=campaign_id, client_id=client.id, kind=kind, channel=channel,
                  to_address=to, subject=subject, body=body, created_at=datetime.now(UTC), status="queued")
    db.add(msg)
    why = consent_block(db, client, kind)
    if why:
        msg.status, msg.error = "suppressed", why
        return msg, None
    if not to:
        msg.status = "failed"
        msg.error = "Client has no email address" if channel == "email" else "Client has no mobile number"
        return msg, None
    db.flush()
    kept = channels.get(channel).dispatch(db, firm, msg, category=mailer.category_for(kind), enqueue_job=enqueue_job)
    return msg, kept


def run_greetings(db: Session, mailer_: object | None, firm: Firm, today: date | None = None,
                  check: Callable[[], None] | None = None) -> dict:
    """Queue every auto_send template that is due today (its occasion falls `days_before`
    days from now). Safe to run again: a client who already has today's message from a
    template is skipped, found by the Message rows. Each template is committed on its own,
    and `check` (the job's stop check) is called between templates.

    The second argument is kept for callers written before mail went through jobs; it is not used.
    "sent" counts messages handed over for sending (email is then sent by the mail.send job).
    """
    today = today or date.today()
    templates = list(db.scalars(
        select(MessageTemplate).where(MessageTemplate.firm_id == firm.id, MessageTemplate.auto_send.is_(True))
        .order_by(MessageTemplate.id)
    ))
    start = datetime.combine(today, time.min).astimezone()
    already = {
        (m.client_id, m.kind, m.channel, m.subject, m.body)
        for m in db.scalars(
            select(Message).where(
                Message.firm_id == firm.id, Message.kind.in_(("greeting", "reminder")),
                Message.created_at >= start, Message.created_at < start + timedelta(days=1),
            )
        )
    }
    horizon = max((t.days_before for t in templates), default=0)
    dues = upcoming(db, firm.id, horizon, today, {t.occasion for t in templates}) if templates else []
    totals = {"sent": 0, "already_sent": 0, "failed": 0}
    by_template = []
    for t in templates:
        target = today + timedelta(days=t.days_before)
        mine = [d for d in dues if d.occasion == t.occasion and d.date == target
                and (t.occasion != "festival" or d.template_id == t.id)]
        counts = {"sent": 0, "already_sent": 0, "failed": 0}
        outbox_ids: list[int] = []
        for due in mine:
            fields = fields_for(firm, due.client, due)
            key = (due.client.id, kind_for(t.occasion), t.channel, render(t.subject, fields)[:200], render(t.body, fields))
            if key in already:
                counts["already_sent"] += 1
                continue
            already.add(key)
            msg, kept = queue_message(db, firm, due.client, kind=kind_for(t.occasion), channel=t.channel,
                                      subject=t.subject, body=t.body, fields=fields, enqueue_job=False)
            if kept is not None and getattr(kept, "status", None) == "queued":
                outbox_ids.append(kept.id)
            counts["failed" if msg.status in ("failed", "suppressed") else "sent"] += 1
        if outbox_ids:
            mailer.enqueue_batches(db, firm.id, outbox_ids)
        db.commit()
        for k, v in counts.items():
            totals[k] += v
        by_template.append({"template_id": t.id, "name": t.name, "occasion": t.occasion, "due": len(mine), **counts})
        if check:
            check()
    db.commit()
    return {"date": today, **totals, "templates": by_template}


# ---------------------------------------------------------------- campaign sending

CHUNK = 500  # recipients written per commit while a campaign fans out


def start_campaign(db: Session, campaign: Campaign, created_by: int | None = None) -> int:
    """Mark the campaign as sending and queue the job that writes its messages. Returns the job id.
    The caller has checked the campaign and holds its row lock; the caller commits."""
    from ..jobs import enqueue

    campaign.status, campaign.sent_at = "sending", datetime.now(UTC)
    job = enqueue(db, "mail.campaign", {"campaign_id": campaign.id}, firm_id=campaign.firm_id,
                  dedupe_key=f"mail.campaign:{campaign.id}", created_by=created_by)
    return job.id


def fan_out_campaign(db: Session, firm_id: int, campaign_id: int, check: Callable[[], None] | None = None) -> dict:
    """Write one Message per recipient (CHUNK at a time, each chunk committed), then queue their
    email in `mail.send` batches. Safe to run again: clients who already have a message from
    this campaign are skipped, and their emails still waiting are queued again.

    The batches are queued only in the last transaction, together with the check that may mark
    the campaign sent. So no batch can finish (and mark it sent) while recipients are still being
    written, and a fan-out that dies part-way leaves the campaign "sending" for its retry."""
    from ..model_parts.mail import MailOutbox

    campaign = db.get(Campaign, campaign_id)
    if campaign is None or campaign.firm_id != firm_id:
        return {"skipped": "The campaign no longer exists"}
    if campaign.status not in ("sending", "sent"):
        return {"skipped": f"The campaign is {campaign.status}"}
    firm = db.get(Firm, firm_id)
    done = set(db.scalars(select(Message.client_id).where(Message.campaign_id == campaign_id)))
    people = [p for p in recipients(db, firm_id, campaign.audience or {"all": True}) if p.id not in done]
    counts = {"recipients": len(people) + len(done), "queued": 0, "failed": 0, "simulated": 0, "suppressed": 0,
              "already": len(done), "jobs": 0}
    # emails an earlier, interrupted run wrote but never queued a batch for
    outbox_ids: list[int] = list(db.scalars(
        select(MailOutbox.id).join(Message, Message.id == MailOutbox.message_id)
        .where(Message.campaign_id == campaign_id, MailOutbox.status == "queued").order_by(MailOutbox.id)
    )) if done else []
    for i in range(0, len(people), CHUNK):
        if check:
            check()
        for person in people[i:i + CHUNK]:
            msg, kept = queue_message(db, firm, person, kind="campaign", channel=campaign.channel,
                                      subject=campaign.subject, body=campaign.body, fields=fields_for(firm, person),
                                      campaign_id=campaign.id, enqueue_job=False)
            if kept is not None and getattr(kept, "status", None) == "queued":
                outbox_ids.append(kept.id)
            counts[msg.status if msg.status in counts else "failed"] += 1
        db.commit()
    if outbox_ids:
        counts["jobs"] = len(mailer.enqueue_batches(db, firm_id, outbox_ids))
    mailer.finish_campaigns(db, [campaign.id])
    db.commit()
    return counts


def count_recipients(db: Session, firm_id: int, audience: dict) -> int:
    return db.scalar(select(func.count()).select_from(recipient_query(firm_id, audience).subquery())) or 0


# ---------------------------------------------------------------- campaign audience

AUDIENCE_KEYS = ("all", "client_ids", "city", "family_id", "arn_id", "sip")


def clean_audience(db: Session, firm_id: int, audience: dict | None) -> dict:
    """One of {"all": true} | {"client_ids": [..]} | {"city": ".."} | {"family_id": n}
    | {"arn_id": n} | {"sip": "with" | "without"}, checked against the firm."""
    if not isinstance(audience, dict) or len(audience) != 1 or next(iter(audience)) not in AUDIENCE_KEYS:
        raise HTTPException(400, "Choose who the campaign goes to")
    key, value = next(iter(audience.items()))
    if key == "all":
        return {"all": True}
    if key == "client_ids":
        if not isinstance(value, list) or not value or not all(isinstance(v, int) for v in value):
            raise HTTPException(400, "Choose at least one client")
        ids = sorted(set(value))
        found = set(db.scalars(select(Client.id).where(Client.firm_id == firm_id, Client.id.in_(ids))))
        if found != set(ids):
            raise HTTPException(400, "One of the chosen clients was not found")
        return {"client_ids": ids}
    if key == "city":
        if not isinstance(value, str) or not value.strip():
            raise HTTPException(400, "Choose a city")
        return {"city": value.strip()}
    if key in ("family_id", "arn_id"):
        model, label = (Family, "Family") if key == "family_id" else (Arn, "ARN")
        row = db.get(model, value) if isinstance(value, int) else None
        if not row or row.firm_id != firm_id:
            raise HTTPException(400, f"{label} not found")
        return {key: value}
    if value not in ("with", "without"):
        raise HTTPException(400, "Choose clients with or without an active SIP")
    return {"sip": value}


def recipients(db: Session, firm_id: int, audience: dict) -> list[Client]:
    return list(db.scalars(recipient_query(firm_id, audience).order_by(Client.name, Client.id)))


def recipient_query(firm_id: int, audience: dict):
    q = select(Client).where(Client.firm_id == firm_id)
    key, value = next(iter(audience.items()))
    if key == "client_ids":
        q = q.where(Client.id.in_(value))
    elif key == "city":
        q = q.where(Client.city.ilike(value))
    elif key == "family_id":
        q = q.where(Client.family_id == value)
    elif key == "arn_id":
        q = q.where(Client.arn_id == value)
    elif key == "sip":
        active = select(Sip.client_id).where(Sip.firm_id == firm_id, Sip.status == "active", Sip.kind == "SIP")
        q = q.where(Client.id.in_(active) if value == "with" else Client.id.not_in(active))
    return q


def audience_label(db: Session, audience: dict | None) -> str:
    if not audience:
        return "–"
    key, value = next(iter(audience.items()))
    if key == "all":
        return "All clients"
    if key == "client_ids":
        return f"{len(value)} chosen client{'s' if len(value) != 1 else ''}"
    if key == "city":
        return f"City: {value}"
    if key == "family_id":
        family = db.get(Family, value)
        return f"Family: {family.name}" if family else "Family (removed)"
    if key == "arn_id":
        arn = db.get(Arn, value)
        return f"ARN: {arn.code}" if arn else "ARN (removed)"
    return "Clients with an active SIP" if value == "with" else "Clients without an active SIP"
