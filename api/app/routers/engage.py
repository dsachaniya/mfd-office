"""Client engagement: library, greetings and reminders, campaigns, delivery report.

Office only. Nothing is sent inside a request: messages are written and handed to their
channel, and email goes out from the `mail.send` job through the adapter MAIL_MODE names
(with MAIL_MODE=mock it is recorded as "simulated" and nothing leaves this machine).
A campaign send queues a `mail.campaign` job and answers at once.
"""

from collections import defaultdict
from datetime import date, datetime, time, timedelta

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel
from sqlalchemy import and_, case, exists, func, literal, not_, or_, select

from ..deps import Db, Partner, get_client
from ..integrations import channels
from ..integrations.mail import get_mailer, is_simulated, mail_mode, mail_settings, render
from ..model_parts.mail import MailOutbox
from ..models import Article, Campaign, Client, Firm, Message, MessageTemplate, User
from ..services import engage as svc
from ..services import mailer as mail_svc

router = APIRouter(prefix="/engage", tags=["engage"])

STATUSES = ("queued", "simulated", "sent", "delivered", "opened", "bounced", "complained", "suppressed", "failed")
KINDS = ("campaign", "greeting", "reminder", "report")
PROVIDER_LABELS = {"mock": "Simulated (mock)", "smtp": "SMTP server", "resend": "Resend", "postmark": "Postmark",
                   "ses": "Amazon SES"}


def text(value: str | None, label: str, max_len: int, min_len: int = 1) -> str:
    value = (value or "").strip()
    if len(value) < min_len:
        raise HTTPException(400, f"{label} is needed")
    if len(value) > max_len:
        raise HTTPException(400, f"{label} is too long (at most {max_len} characters)")
    return value


def check_mailer() -> None:
    """Refuse to queue email when the adapter MAIL_MODE names is not set up (a missing key)."""
    try:
        get_mailer()
    except RuntimeError as exc:
        raise HTTPException(503, f"Email is not set up: {exc}") from None


@router.get("/status")
def status(user: Partner):
    """What the screens need to say honestly about sending."""
    mode = mail_mode()
    return {
        "mail_mode": mode, "simulated": is_simulated(), "provider": PROVIDER_LABELS.get(mode, mode),
        "from_domain": mail_settings().from_domain,
        "channels": [{"name": c.name, "label": c.label, "simulated": c.simulated} for c in channels.all_channels()],
    }


# ---------------------------------------------------------------- library

class ArticleIn(BaseModel):
    category: str | None = None
    title: str | None = None
    summary: str | None = None
    body: str | None = None


def article_row(a: Article, full: bool = False) -> dict:
    row = {"id": a.id, "category": a.category, "title": a.title, "summary": a.summary, "shipped": a.firm_id is None,
           "created_at": a.created_at}
    if full:
        row["body"] = a.body
    return row


def get_article(db, user: User, article_id: int, own: bool = False) -> Article:
    a = db.get(Article, article_id)
    if not a or (a.firm_id is not None and a.firm_id != user.firm_id):
        raise HTTPException(404, "Article not found")
    if own and a.firm_id is None:
        raise HTTPException(400, "This article ships with the product and cannot be changed. Use Customise to make your own copy")
    return a


def article_values(body: ArticleIn, partial: bool = False) -> dict:
    data = body.model_dump(exclude_unset=partial)
    out = {}
    if "category" in data:
        out["category"] = text(data["category"], "Category", 60)
    if "title" in data:
        out["title"] = text(data["title"], "Title", 200, 3)
    if "summary" in data:
        out["summary"] = (data["summary"] or "").strip()[:400] or None
    if "body" in data:
        out["body"] = text(data["body"], "Article text", 50_000, 10)
    return out


@router.get("/articles")
def list_articles(db: Db, user: Partner, category: str | None = None, q: str | None = None):
    query = select(Article).where(or_(Article.firm_id.is_(None), Article.firm_id == user.firm_id))
    if category:
        query = query.where(Article.category == category)
    for word in (q or "").split():
        like = f"%{word}%"
        query = query.where(or_(Article.title.ilike(like), Article.summary.ilike(like), Article.body.ilike(like)))
    rows = list(db.scalars(query.order_by(Article.category, Article.title)))
    categories = sorted(set(db.scalars(
        select(Article.category).where(or_(Article.firm_id.is_(None), Article.firm_id == user.firm_id)).distinct()
    )))
    return {"categories": categories, "rows": [article_row(a) for a in rows]}


@router.get("/articles/{article_id}")
def read_article(article_id: int, db: Db, user: Partner):
    return article_row(get_article(db, user, article_id), full=True)


@router.post("/articles", status_code=201)
def create_article(body: ArticleIn, db: Db, user: Partner):
    a = Article(firm_id=user.firm_id, **article_values(body))
    db.add(a)
    db.commit()
    return article_row(a, full=True)


@router.patch("/articles/{article_id}")
def update_article(article_id: int, body: ArticleIn, db: Db, user: Partner):
    a = get_article(db, user, article_id, own=True)
    for key, value in article_values(body, partial=True).items():
        setattr(a, key, value)
    db.commit()
    return article_row(a, full=True)


@router.delete("/articles/{article_id}", status_code=204)
def delete_article(article_id: int, db: Db, user: Partner):
    db.delete(get_article(db, user, article_id, own=True))
    db.commit()


@router.post("/articles/{article_id}/customise", status_code=201)
def customise_article(article_id: int, db: Db, user: Partner):
    """Copy a shipped article into the firm's own library so it can be edited."""
    src = get_article(db, user, article_id)
    copy = Article(firm_id=user.firm_id, category=src.category, title=src.title, summary=src.summary, body=src.body)
    db.add(copy)
    db.commit()
    return article_row(copy, full=True)


@router.post("/articles/{article_id}/campaign", status_code=201)
def campaign_from_article(article_id: int, db: Db, user: Partner):
    """A draft campaign pre-filled from an article; nothing is sent."""
    a = get_article(db, user, article_id)
    c = Campaign(
        firm_id=user.firm_id, name=a.title[:160], subject=a.title, channel="email", audience={"all": True},
        body="Dear {{client_name}},\n\n" + a.body + "\n\n{{firm_name}}", article_id=a.id,
    )
    db.add(c)
    db.commit()
    return campaign_row(db, c)


# ---------------------------------------------------------------- greetings and reminders

class TemplateIn(BaseModel):
    occasion: str | None = None
    name: str | None = None
    channel: str | None = None
    subject: str | None = None
    body: str | None = None
    auto_send: bool | None = None
    days_before: int | None = None
    festival_date: date | None = None


class SendOne(BaseModel):
    client_id: int


def template_row(t: MessageTemplate) -> dict:
    return {"id": t.id, "occasion": t.occasion, "name": t.name, "channel": t.channel, "subject": t.subject, "body": t.body,
            "auto_send": t.auto_send, "days_before": t.days_before, "festival_date": t.festival_date,
            "kind": svc.kind_for(t.occasion), "fields": sorted(svc.allowed_fields(t.occasion))}


def get_template(db, user: User, template_id: int) -> MessageTemplate:
    t = db.get(MessageTemplate, template_id)
    if not t or t.firm_id != user.firm_id:
        raise HTTPException(404, "Template not found")
    return t


def check_template(t: MessageTemplate) -> None:
    if t.occasion not in svc.OCCASIONS:
        raise HTTPException(400, "Occasion must be one of: " + ", ".join(svc.OCCASIONS))
    if t.channel not in svc.CHANNELS:
        raise HTTPException(400, "Channel must be one of: " + ", ".join(svc.CHANNELS))
    t.name = text(t.name, "Name", 120)
    t.subject = text(t.subject, "Subject", 200)
    t.body = text(t.body, "Message", 10_000)
    if t.days_before is None or not 0 <= t.days_before <= 60:
        raise HTTPException(400, "Days before must be between 0 and 60")
    if t.occasion == "festival" and not t.festival_date:
        raise HTTPException(400, "A festival greeting needs the festival's date")
    if t.occasion != "festival":
        t.festival_date = None
    svc.check_fields(t.occasion, t.subject, t.body)


@router.get("/templates")
def list_templates(db: Db, user: Partner):
    rows = db.scalars(select(MessageTemplate).where(MessageTemplate.firm_id == user.firm_id).order_by(MessageTemplate.id))
    return [template_row(t) for t in rows]


@router.post("/templates", status_code=201)
def create_template(body: TemplateIn, db: Db, user: Partner):
    data = body.model_dump()
    t = MessageTemplate(
        firm_id=user.firm_id, occasion=data["occasion"] or "", name=data["name"] or "", channel=data["channel"] or "email",
        subject=data["subject"] or "", body=data["body"] or "", auto_send=bool(data["auto_send"]),
        days_before=data["days_before"] or 0, festival_date=data["festival_date"],
    )
    check_template(t)
    db.add(t)
    db.commit()
    return template_row(t)


@router.patch("/templates/{template_id}")
def update_template(template_id: int, body: TemplateIn, db: Db, user: Partner):
    t = get_template(db, user, template_id)
    for key, value in body.model_dump(exclude_unset=True).items():
        if value is None and key != "festival_date":
            continue
        setattr(t, key, value)
    try:
        check_template(t)
    except HTTPException:
        db.rollback()
        raise
    db.commit()
    return template_row(t)


@router.delete("/templates/{template_id}", status_code=204)
def delete_template(template_id: int, db: Db, user: Partner):
    db.delete(get_template(db, user, template_id))
    db.commit()


@router.get("/upcoming")
def upcoming(db: Db, user: Partner, days: int = 30):
    """Birthdays, anniversaries, SIP instalments, ELSS lock-ins ending and festivals in the next `days` days."""
    days = max(0, min(days, 366))
    dues = svc.upcoming(db, user.firm_id, days)
    counts: dict[str, int] = defaultdict(int)
    rows = []
    festivals: dict[int, dict] = {}
    for d in dues:
        if d.occasion == "festival":  # one line per festival, not one per client
            f = festivals.setdefault(d.template_id, {"occasion": "festival", "template_id": d.template_id, "label": d.label,
                                                     "date": d.date, "days": d.days, "clients": 0})
            f["clients"] += 1
            continue
        counts[d.occasion] += 1
        rows.append(d.row())
    counts["festival"] = len(festivals)
    return {"days": days, "counts": {o: counts.get(o, 0) for o in svc.OCCASIONS}, "rows": rows,
            "festivals": list(festivals.values())}


@router.post("/greetings/run")
def run_greetings(db: Db, user: Partner):
    """Send today's automatic greetings and reminders. A daily scheduler would
    call this in production; running it again the same day sends nothing twice."""
    check_mailer()
    return {**svc.run_greetings(db, None, db.get(Firm, user.firm_id)), "simulated": is_simulated()}


@router.post("/templates/{template_id}/send")
def send_template(template_id: int, body: SendOne, db: Db, user: Partner):
    """Send one greeting or reminder to one client by hand."""
    t = get_template(db, user, template_id)
    client = get_client(db, user, body.client_id)
    firm = db.get(Firm, user.firm_id)
    due = None
    if t.occasion in ("sip_due", "maturity"):
        # the reminder names a scheme, an amount and a date, so there has to be one coming up
        due = next((d for d in svc.upcoming(db, user.firm_id, 90, occasions={t.occasion}) if d.client.id == client.id), None)
        if not due:
            what = "SIP instalment" if t.occasion == "sip_due" else "ELSS lock-in ending"
            raise HTTPException(400, f"{client.name} has no {what} in the next 90 days")
    if t.channel == "email":
        check_mailer()
    msg, _ = svc.queue_message(db, firm, client, kind=svc.kind_for(t.occasion), channel=t.channel, subject=t.subject,
                               body=t.body, fields=svc.fields_for(firm, client, due))
    db.commit()
    if msg.status in ("failed", "suppressed"):
        raise HTTPException(400, msg.error or "Could not send")
    return message_row(msg, full=True)


# ---------------------------------------------------------------- campaigns

class CampaignIn(BaseModel):
    name: str | None = None
    subject: str | None = None
    body: str | None = None
    channel: str | None = None
    audience: dict | None = None
    article_id: int | None = None


def stats_of(counts: dict[str, int]) -> dict:
    """Totals for a set of messages. "sent" counts only what a real provider accepted;
    "simulated" is what the mock recorded; "delivered" includes opened (and complained) ones."""
    total = sum(counts.values())
    failed = counts.get("failed", 0)
    bounced = counts.get("bounced", 0)
    opened = counts.get("opened", 0)
    complained = counts.get("complained", 0)
    delivered = counts.get("delivered", 0) + opened + complained  # opened or complained means it arrived
    sent = counts.get("sent", 0) + delivered + bounced
    return {
        "recipients": total, "queued": counts.get("queued", 0), "simulated": counts.get("simulated", 0), "sent": sent,
        "delivered": delivered, "opened": opened, "bounced": bounced, "complained": complained,
        "suppressed": counts.get("suppressed", 0), "failed": failed,
        "delivery_rate": round(delivered / sent * 100, 1) if sent else None,
        "open_rate": round(opened / delivered * 100, 1) if delivered else None,
        "bounce_rate": round(bounced / sent * 100, 1) if sent else None,
    }


def is_sample():
    """Messages showing a status only a connected provider can report, yet never sent through the
    outbox: the seeded sample campaign. Shown only while mail is simulated."""
    has_outbox = exists().where(MailOutbox.message_id == Message.id)
    return and_(Message.status.in_(mail_svc.PROVIDER_STATUSES), not_(has_outbox))


def shown_status():
    """The status the office sees. While mail is simulated a sample message is shown as simulated,
    like every other message then: nothing was delivered, so nothing says delivered."""
    if is_simulated():
        return case((is_sample(), literal("simulated")), else_=Message.status)
    return Message.status


def _sample_campaign_ids(db, firm_id: int) -> set[int]:
    return set(db.scalars(
        select(Message.campaign_id).where(Message.firm_id == firm_id, Message.campaign_id.is_not(None), is_sample())
        .distinct()
    ))


def sample_campaigns(db, firm_id: int) -> set[int]:
    """Campaigns holding sample messages, flagged while mail is simulated (empty otherwise)."""
    return _sample_campaign_ids(db, firm_id) if is_simulated() else set()


def visible(db, firm_id: int) -> list:
    """Live mail hides the sample data (its messages and whole campaigns); the mock shows it, marked as a sample."""
    if is_simulated():
        return []
    hidden = _sample_campaign_ids(db, firm_id)
    out = [not_(is_sample())]
    if hidden:
        out.append(or_(Message.campaign_id.is_(None), Message.campaign_id.not_in(hidden)))
    return out


def campaign_stats(db, firm_id: int) -> dict[int, dict]:
    counts: dict[int, dict[str, int]] = defaultdict(dict)
    shown = select(Message.campaign_id, shown_status().label("st")).where(
        Message.firm_id == firm_id, Message.campaign_id.is_not(None), *visible(db, firm_id)
    ).subquery()
    for cid, st, n in db.execute(select(shown.c.campaign_id, shown.c.st, func.count()).group_by(shown.c.campaign_id, shown.c.st)):
        counts[cid][st] = n
    return {cid: stats_of(c) for cid, c in counts.items()}


def campaign_row(db, c: Campaign, stats: dict | None = None, sample: bool = False) -> dict:
    return {"id": c.id, "name": c.name, "subject": c.subject, "body": c.body, "channel": c.channel, "audience": c.audience,
            "audience_label": svc.audience_label(db, c.audience), "article_id": c.article_id, "status": c.status,
            "created_at": c.created_at, "sent_at": c.sent_at, "stats": stats, "sample": sample}


def get_campaign(db, user: User, campaign_id: int, lock: bool = False) -> Campaign:
    c = db.get(Campaign, campaign_id, with_for_update=lock)
    if not c or c.firm_id != user.firm_id:
        raise HTTPException(404, "Campaign not found")
    return c


def check_campaign(db, user: User, c: Campaign) -> None:
    c.name = text(c.name, "Campaign name", 160)
    c.subject = text(c.subject, "Subject", 200)
    c.body = text(c.body, "Message", 50_000)
    if c.channel not in svc.CHANNELS:
        raise HTTPException(400, "Channel must be one of: " + ", ".join(svc.CHANNELS))
    c.audience = svc.clean_audience(db, user.firm_id, c.audience)
    svc.check_fields(None, c.subject, c.body)
    if c.article_id is not None:
        get_article(db, user, c.article_id)


def preview_of(db, user: User, c: Campaign) -> dict:
    people = svc.recipients(db, user.firm_id, c.audience)
    reachable = [p for p in people if svc.address_for(p, c.channel)]
    firm = db.get(Firm, user.firm_id)
    first = (reachable or people or [None])[0]
    sample = None
    if first:
        fields = svc.fields_for(firm, first)
        sample = {"client_id": first.id, "client": first.name, "to": svc.address_for(first, c.channel),
                  "subject": render(c.subject, fields), "body": render(c.body, fields)}
    return {"recipients": len(people), "reachable": len(reachable), "no_address": len(people) - len(reachable),
            "audience_label": svc.audience_label(db, c.audience), "sample": sample}


@router.get("/audience/options")
def audience_options(db: Db, user: Partner):
    cities = db.execute(
        select(Client.city, func.count()).where(Client.firm_id == user.firm_id, Client.city.is_not(None), Client.city != "")
        .group_by(Client.city).order_by(Client.city)
    )
    return {"cities": [{"city": c, "clients": n} for c, n in cities]}


@router.get("/campaigns")
def list_campaigns(db: Db, user: Partner):
    stats = campaign_stats(db, user.firm_id)
    samples = _sample_campaign_ids(db, user.firm_id)
    rows = db.scalars(select(Campaign).where(Campaign.firm_id == user.firm_id).order_by(Campaign.created_at.desc(), Campaign.id.desc()))
    if not is_simulated():  # live mail: the sample campaign is not shown
        return [campaign_row(db, c, stats.get(c.id)) for c in rows if c.id not in samples]
    return [campaign_row(db, c, stats.get(c.id), c.id in samples) for c in rows]


@router.post("/campaigns/preview")
def preview_draft(body: CampaignIn, db: Db, user: Partner):
    """Recipient count and the merged message for the first recipient, before saving."""
    c = Campaign(firm_id=user.firm_id, name=body.name or "Preview", subject=body.subject or "", body=body.body or "",
                 channel=body.channel or "email", audience=body.audience)
    check_campaign(db, user, c)
    return preview_of(db, user, c)


@router.post("/campaigns", status_code=201)
def create_campaign(body: CampaignIn, db: Db, user: Partner):
    c = Campaign(firm_id=user.firm_id, name=body.name or "", subject=body.subject or "", body=body.body or "",
                 channel=body.channel or "email", audience=body.audience, article_id=body.article_id)
    check_campaign(db, user, c)
    db.add(c)
    db.commit()
    return campaign_row(db, c)


@router.get("/campaigns/{campaign_id}")
def read_campaign(campaign_id: int, db: Db, user: Partner):
    c = get_campaign(db, user, campaign_id)
    return campaign_row(db, c, campaign_stats(db, user.firm_id).get(c.id), c.id in sample_campaigns(db, user.firm_id))


@router.get("/campaigns/{campaign_id}/preview")
def preview_campaign(campaign_id: int, db: Db, user: Partner):
    c = get_campaign(db, user, campaign_id)
    c.audience = svc.clean_audience(db, user.firm_id, c.audience)
    out = preview_of(db, user, c)
    db.rollback()
    return out


@router.patch("/campaigns/{campaign_id}")
def update_campaign(campaign_id: int, body: CampaignIn, db: Db, user: Partner):
    c = get_campaign(db, user, campaign_id)
    if c.status != "draft":
        raise HTTPException(400, "This campaign has been sent and can no longer be changed")
    for key, value in body.model_dump(exclude_unset=True).items():
        if value is not None or key == "article_id":
            setattr(c, key, value)
    try:
        check_campaign(db, user, c)
    except HTTPException:
        db.rollback()
        raise
    db.commit()
    return campaign_row(db, c)


@router.delete("/campaigns/{campaign_id}", status_code=204)
def delete_campaign(campaign_id: int, db: Db, user: Partner):
    c = get_campaign(db, user, campaign_id)
    if c.status != "draft":
        raise HTTPException(400, "A sent campaign stays on record for the delivery report")
    db.delete(c)
    db.commit()


@router.post("/campaigns/{campaign_id}/send", status_code=202)
def send_campaign(campaign_id: int, db: Db, user: Partner):
    """Queue the campaign and answer at once: the `mail.campaign` job writes one Message per
    recipient and the `mail.send` jobs send them. A campaign goes out once."""
    c = get_campaign(db, user, campaign_id, lock=True)  # the row lock stops two sends racing
    if c.status != "draft":
        db.rollback()
        raise HTTPException(400, "This campaign has already been sent")
    try:
        check_campaign(db, user, c)
        total = svc.count_recipients(db, user.firm_id, c.audience)
        if not total:
            raise HTTPException(400, "Nobody matches this audience")
        if c.channel == "email":
            check_mailer()
    except HTTPException:
        db.rollback()
        raise
    job_id = svc.start_campaign(db, c, created_by=user.id)
    db.commit()
    return {**campaign_row(db, c, stats_of({"queued": total})), "queued": total, "job_id": job_id,
            "simulated": channels.get(c.channel).simulated}


# ---------------------------------------------------------------- delivery report

def message_row(m: Message, full: bool = False, campaigns: dict[int, str] | None = None, sample: bool = False) -> dict:
    shown_sample = sample and is_simulated()  # as shown_status(); its made-up bounce reason goes too
    row = {"id": m.id, "campaign_id": m.campaign_id, "campaign": (campaigns or {}).get(m.campaign_id),
           "client_id": m.client_id, "client": m.client.name if m.client else None, "kind": m.kind, "channel": m.channel,
           "to_address": m.to_address, "subject": m.subject,
           "status": "simulated" if shown_sample else m.status, "error": None if shown_sample else m.error,
           "created_at": m.created_at, "sent_at": m.sent_at, "sample": sample}
    if full:
        row["body"] = m.body
    return row


@router.get("/delivery")
def delivery(
    db: Db, user: Partner, campaign_id: int | None = None, kind: str | None = None, status: str | None = None,
    date_from: date | None = None, date_to: date | None = None, limit: int = 500,
):
    """Message rows with filters, totals by status for the same filters, and a line per campaign."""
    if kind and kind not in KINDS:
        raise HTTPException(400, "Kind must be one of: " + ", ".join(KINDS))
    if status and status not in STATUSES:
        raise HTTPException(400, "Status must be one of: " + ", ".join(STATUSES))
    when = func.coalesce(Message.sent_at, Message.created_at)
    where = [Message.firm_id == user.firm_id, *visible(db, user.firm_id)]
    if campaign_id:
        where.append(Message.campaign_id == campaign_id)
    if kind:
        where.append(Message.kind == kind)
    if date_from:
        where.append(when >= datetime.combine(date_from, time.min).astimezone())
    if date_to:
        where.append(when < datetime.combine(date_to + timedelta(days=1), time.min).astimezone())
    shown = shown_status()
    counted = select(shown.label("st")).where(*where).subquery()
    by_status = dict(db.execute(select(counted.c.st, func.count()).group_by(counted.c.st)).all())
    if status:
        where.append(shown == status)
    rows = list(db.scalars(select(Message).where(*where).order_by(when.desc(), Message.id.desc()).limit(max(1, min(limit, 2000)))))
    sample_ids: set[int] = set()
    if is_simulated() and rows:
        sample_ids = set(db.scalars(select(Message.id).where(Message.id.in_([m.id for m in rows]), is_sample())))
    names = dict(db.execute(select(Campaign.id, Campaign.name).where(Campaign.firm_id == user.firm_id)).all())
    stats = campaign_stats(db, user.firm_id)
    samples = sample_campaigns(db, user.firm_id)
    sent = db.scalars(
        select(Campaign).where(Campaign.firm_id == user.firm_id, Campaign.status.in_(("sending", "sent")))
        .order_by(Campaign.sent_at.desc())
    )
    lines = []
    for c in sent:
        if c.id not in stats and not is_simulated() and c.status == "sent":
            continue  # only sample messages, hidden while mail is live
        lines.append({"id": c.id, "name": c.name, "channel": c.channel, "sent_at": c.sent_at, "status": c.status,
                      "sample": c.id in samples, **(stats.get(c.id) or stats_of({}))})
    return {
        "totals": {**{s: by_status.get(s, 0) for s in STATUSES}, "all": sum(by_status.values())},
        "summary": stats_of(by_status),
        "matching": by_status.get(status, 0) if status else sum(by_status.values()),
        "rows": [message_row(m, campaigns=names, sample=m.id in sample_ids) for m in rows],
        "campaigns": lines,
        "simulated": is_simulated(),
        "mail_mode": mail_mode(),
    }


@router.get("/messages/{message_id}")
def read_message(message_id: int, db: Db, user: Partner):
    m = db.get(Message, message_id)
    if not m or m.firm_id != user.firm_id:
        raise HTTPException(404, "Message not found")
    sample = db.scalar(select(Message.id).where(Message.id == m.id, is_sample())) is not None
    if sample and not is_simulated():
        raise HTTPException(404, "Message not found")
    return message_row(m, full=True, sample=sample)
