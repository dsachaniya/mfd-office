"""DPDP notice and consent.

Investors (role `client`) see their firm's privacy notice and choose, purpose by purpose, what
their data may be used for; the firm's partners accept the platform's Terms of Service and Data
Processing Agreement for the firm before the office opens.

    from app.services import consent

    consent.current_notice(db, firm)                    # the notice in force (version 1 is built on first use)
    consent.has_consent(db, client_id, "cas")           # an open consent for that purpose
    consent.has_withdrawn(db, client_id, "communications")  # the investor said no (never asked is not a no)
    consent.require(db, user, "cas")                    # 403 for an investor without that consent
    consent.withdraw_marketing_by_address(db, firm_id, address)  # e.g. from an unsubscribe link

Notices are versioned per firm and built from the platform template (TEMPLATE_VERSION) with the
firm's name, grievance contact and the four purposes. A new version asks every investor again:
the gate on /my shows until they have agreed to "portfolio" under the current version.

A purpose left unticked at the gate is recorded as a refusal (a row whose withdrawn_at equals
given_at, shown as "declined"), so "said no" and "never asked" stay apart. Saying no to marketing,
or withdrawing it, puts the investor's addresses on the firm's mail suppression list (reason
"unsubscribe", marketing mail only); giving it again takes them off, unless another investor of the
firm at the same address (family folios often share one) has said no.

Writes for one investor, and new notice versions for one firm, run under a transaction-level
advisory lock, so a double click or parallel first loads cannot make two open rows or two versions.

`ConsentGate` (install(app)) refuses the API to a partner or staff member whose firm has not
accepted the current Terms and DPA, and to an investor who has not agreed to the current notice,
with 403 and `X-Consent-Required: terms | notice`. CONSENT_ENFORCE=0 turns it off.
"""

from __future__ import annotations

import csv
import io
import json
import logging
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session
from starlette.requests import cookie_parser

from .. import audit
from ..model_parts.consent import NOTICE_PURPOSES, TERMS_PURPOSES, Consent, ConsentNotice
from ..models import Client, Firm, User
from . import access

log = logging.getLogger("app.consent")

IST = ZoneInfo("Asia/Kolkata")
# every office login (partner, staff, RM, sub-broker) faces the firm's Terms gate
OFFICE_ROLES = access.OFFICE_ROLES
# the platform template the notices are built from; a new value builds a new version for every firm
TEMPLATE_VERSION = "2026-11-30"


class ConsentSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", env_prefix="CONSENT_")

    # CONSENT_TERMS_VERSION / CONSENT_DPA_VERSION: the documents partners must accept (the date on /terms and /dpa)
    terms_version: str = "2026-11-30"
    dpa_version: str = "2026-11-30"
    # CONSENT_ENFORCE: refuse the API until the Terms (office) or the notice (investors) are agreed to
    enforce: bool = True


consent_settings = ConsentSettings()


# ---------------------------------------------------------------- the template

PURPOSE_TEXT: dict[str, dict[str, Any]] = {
    "portfolio": {
        "label": "Show your investments",
        "description": "Use your folios, holdings and transactions, from the registrar files fund houses send {firm} "
                       "and anything you add, to show your portfolio, reports and statements in this app.",
        "required": True,
    },
    "communications": {
        "label": "Messages about your account",
        "description": "Reminders about SIPs, renewals and reviews, and statements and messages from {firm} by email.",
        "required": False,
    },
    "cas": {
        "label": "Read CAS statements you upload",
        "description": "Read the Consolidated Account Statement PDFs you upload, to add funds you hold elsewhere.",
        "required": False,
    },
    "marketing": {
        "label": "News and offers",
        "description": "Newsletters, greetings and campaign emails from {firm}. You can stop them at any time.",
        "required": False,
    },
}
TERMS_LABEL = {"terms": "Terms of Service", "dpa": "Data Processing Agreement"}


def purpose_label(code: str) -> str:
    return PURPOSE_TEXT.get(code, {}).get("label") or TERMS_LABEL.get(code, code)


def build_purposes(firm_name: str) -> list[dict]:
    return [
        {"code": code, "label": PURPOSE_TEXT[code]["label"],
         "description": PURPOSE_TEXT[code]["description"].format(firm=firm_name),
         "required": PURPOSE_TEXT[code]["required"]}
        for code in NOTICE_PURPOSES
    ]


def build_content(firm_name: str, grievance_name: str | None, grievance_email: str | None,
                  grievance_phone: str | None, purposes: list[dict]) -> list[dict]:
    """The notice's words, as sections. Body items are paragraphs (str) or {"list": [str]}."""
    f = firm_name
    contact = [x for x in (
        grievance_name and f"Name: {grievance_name}",
        grievance_email and f"Email: {grievance_email}",
        grievance_phone and f"Phone: {grievance_phone}",
    ) if x] or [f"Ask your relationship manager at {f}."]
    return [
        {"id": "who", "heading": "Who is responsible for your data", "body": [
            (f"{f} is your mutual fund distributor. {f} decides why and how your personal data is used in this app, "
             "so it is the Data Fiduciary for your data under the Digital Personal Data Protection Act, 2023."),
            (f"The app is run for {f} by MFD Office as its Data Processor: it handles your data only as {f} "
             "instructs, and never for its own purposes."),
        ]},
        {"id": "data", "heading": "What data is used", "body": [{"list": [
            "who you are: name, PAN, date of birth, and the family members, joint holders and nominees on your folios;",
            "how to reach you: email address, mobile number and address;",
            ("your mutual fund folios, holdings and transactions, from the registrar files (CAMS, KFintech) "
             "that fund houses send your distributor;"),
            "anything you add yourself: a CAS statement, funds held elsewhere, other assets, loans and goals;",
            "sign-in records: when you signed in, from which device and IP address.",
        ]}]},
        {"id": "purposes", "heading": "What it is used for, and your choices", "body": [
            ("You choose each purpose below. The first is needed for the app to show you anything; the others are "
             "up to you. You can change any of them later under Privacy in your account."),
            {"list": [f"{p['label']}{' (needed to use the app)' if p['required'] else ''}: {p['description']}"
                      for p in purposes]},
            "Your data is not sold, and it is not used to market other businesses' products to you.",
        ]},
        {"id": "withdraw", "heading": "Taking your consent back", "body": [
            ("You can withdraw any consent at any time, as easily as you gave it: under Privacy in your account, "
             "or by writing to the contact below. Withdrawing does not affect anything done before."),
            (f"If you withdraw consent to show your investments, the app stops showing them until you agree again. "
             f"{f} may still keep records the law requires it to keep, for as long as the law requires."),
        ]},
        {"id": "rights", "heading": "Your rights", "body": [
            "You can ask to:",
            {"list": [
                "see a summary of the personal data held about you and how it is used;",
                "correct, complete or update it;",
                "have it erased, unless it must be kept by law;",
                "nominate someone to act for you if you die or cannot act;",
                "have a complaint heard and resolved.",
            ]},
        ]},
        {"id": "contact", "heading": "Questions and complaints", "body": [
            f"Write to {f}'s contact for privacy questions and complaints:",
            {"list": contact},
            "If your complaint about personal data is not resolved, you may approach the Data Protection Board of India.",
        ]},
    ]


def default_grievance(firm: Firm) -> dict:
    return {"grievance_name": None, "grievance_email": firm.contact_email or None, "grievance_phone": firm.phone or None}


def notice_json(n: ConsentNotice, *, content: bool = True) -> dict:
    out = {
        "id": n.id, "version": n.version, "template_version": n.template_version, "firm_name": n.firm_name,
        "grievance_name": n.grievance_name, "grievance_email": n.grievance_email, "grievance_phone": n.grievance_phone,
        "purposes": n.purposes, "published_at": n.published_at.isoformat() if n.published_at else None,
    }
    if content:
        out["content"] = n.content
    return out


# ---------------------------------------------------------------- notices

def latest_notice(db: Session, firm_id: int) -> ConsentNotice | None:
    return db.scalars(
        select(ConsentNotice).where(ConsentNotice.firm_id == firm_id).order_by(ConsentNotice.version.desc()).limit(1)
    ).first()


def _lock(db: Session, kind: str, key: int) -> None:
    """Serialise writes for one firm's notices or one investor's consents until the transaction ends."""
    db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:kind), :key)"), {"kind": f"consent.{kind}", "key": key})


def _insert_notice(db: Session, firm: Firm, user: User | None, grievance: dict, version: int) -> ConsentNotice:
    purposes = build_purposes(firm.name)
    row = ConsentNotice(
        firm_id=firm.id, version=version, template_version=TEMPLATE_VERSION,
        firm_name=firm.name, grievance_name=grievance.get("grievance_name"),
        grievance_email=grievance.get("grievance_email"), grievance_phone=grievance.get("grievance_phone"),
        purposes=purposes,
        content=build_content(firm.name, grievance.get("grievance_name"), grievance.get("grievance_email"),
                              grievance.get("grievance_phone"), purposes),
        published_at=datetime.now(UTC), published_by=user.id if user else None,
    )
    db.add(row)
    db.flush()
    _forget_firm(firm.id)
    return row


def _is_current(n: ConsentNotice | None) -> bool:
    return n is not None and n.template_version == TEMPLATE_VERSION


def current_notice(db: Session, firm: Firm) -> ConsentNotice:
    """The notice in force. Version 1 is built on first use, and a new version whenever the platform
    template changes (keeping the firm's grievance contact). Parallel first loads wait on the firm's
    lock and take the version the first one built. The caller commits."""
    last = latest_notice(db, firm.id)
    if _is_current(last):
        return last
    _lock(db, "notice", firm.id)
    last = latest_notice(db, firm.id)  # read again: a build we waited for has committed by now
    if _is_current(last):
        return last
    grievance = ({"grievance_name": last.grievance_name, "grievance_email": last.grievance_email,
                  "grievance_phone": last.grievance_phone} if last else default_grievance(firm))
    return _insert_notice(db, firm, None, grievance, (last.version + 1) if last else 1)


def publish_notice(db: Session, firm: Firm, user: User, grievance_name: str | None, grievance_email: str | None,
                   grievance_phone: str | None) -> ConsentNotice:
    """A new version with the firm's current name and this grievance contact. Every investor is asked again."""
    def clean(v, n):
        return (v or "").strip()[:n] or None

    _lock(db, "notice", firm.id)
    last = latest_notice(db, firm.id)
    return _insert_notice(db, firm, user, {
        "grievance_name": clean(grievance_name, 160), "grievance_email": clean(grievance_email, 200),
        "grievance_phone": clean(grievance_phone, 30),
    }, (last.version + 1) if last else 1)


# ---------------------------------------------------------------- investors

def _now() -> datetime:
    return datetime.now(UTC)


def _ctx(request: Any) -> tuple[str | None, str | None]:
    ctx = audit.context(request)
    return (ctx.ip, (ctx.user_agent or "")[:300] or None) if ctx else (None, None)


def _open(db: Session, client_id: int, purpose: str | None = None) -> list[Consent]:
    """Open (not withdrawn) rows, oldest first, read fresh from the database."""
    q = select(Consent).where(
        Consent.subject_type == "client", Consent.client_id == client_id, Consent.withdrawn_at.is_(None),
    )
    if purpose is not None:
        q = q.where(Consent.purpose == purpose)
    return list(db.scalars(q.order_by(Consent.given_at, Consent.id).execution_options(populate_existing=True)))


def open_rows(db: Session, client_id: int) -> dict[str, Consent]:
    """The open (not withdrawn) consent per purpose, the latest when there are several."""
    return {r.purpose: r for r in _open(db, client_id)}


def has_consent(db: Session, client_id: int, purpose: str) -> bool:
    """An open consent for the purpose, under any notice version."""
    return db.scalar(select(Consent.id).where(
        Consent.subject_type == "client", Consent.client_id == client_id, Consent.purpose == purpose,
        Consent.withdrawn_at.is_(None),
    ).limit(1)) is not None


def _last(db: Session, client_id: int, purpose: str) -> Consent | None:
    return db.scalars(select(Consent).where(
        Consent.subject_type == "client", Consent.client_id == client_id, Consent.purpose == purpose,
    ).order_by(Consent.given_at.desc(), Consent.id.desc()).limit(1).execution_options(populate_existing=True)).first()


def has_withdrawn(db: Session, client_id: int, purpose: str) -> bool:
    """True when the investor's last word on the purpose was no: they withdrew it, or left it unticked
    at the gate. Never asked is not a no."""
    if has_consent(db, client_id, purpose):
        return False
    last = _last(db, client_id, purpose)
    return last is not None and last.withdrawn_at is not None


def is_declined(r: Consent) -> bool:
    """A refusal: recorded with withdrawn_at equal to given_at."""
    return r.withdrawn_at is not None and r.given_at is not None and r.withdrawn_at == r.given_at


def require(db: Session, user: User, purpose: str) -> None:
    """For an investor's own action (say, uploading a CAS PDF): refuse without that consent."""
    if user.role == "client" and user.client_id and not has_consent(db, user.client_id, purpose):
        raise HTTPException(403, f"Turn on “{purpose_label(purpose)}” under Privacy in your account first.",
                            headers={"X-Consent-Required": purpose})


def needs_notice(db: Session, user: User) -> bool:
    """An investor who has not agreed to show their investments under the current notice."""
    if user.role != "client" or not user.client_id or user.firm_id is None:
        return False
    firm = db.get(Firm, user.firm_id)
    if firm is None:
        return False
    notice = current_notice(db, firm)
    return db.scalar(select(Consent.id).where(
        Consent.subject_type == "client", Consent.client_id == user.client_id, Consent.purpose == "portfolio",
        Consent.notice_id == notice.id, Consent.withdrawn_at.is_(None),
    ).limit(1)) is None


def _marketing_addresses(db: Session, client: Client, user: User | None) -> list[str]:
    from .mailer import normal_address, valid_address

    out: list[str] = []
    for a in (client.email, user.email if user else None,
              *db.scalars(select(User.email).where(User.client_id == client.id, User.firm_id == client.firm_id))):
        a = normal_address(a)
        if a and valid_address(a) and a not in out:
            out.append(a)
    return out


def clients_at(db: Session, firm_id: int, address: str) -> set[int]:
    """The firm's investors at this address: on the client record or on their login."""
    from .mailer import normal_address

    a = normal_address(address)
    if not a:
        return set()
    ids = set(db.scalars(select(Client.id).where(Client.firm_id == firm_id, func.lower(func.trim(Client.email)) == a)))
    ids |= {i for i in db.scalars(select(User.client_id).where(
        User.firm_id == firm_id, func.lower(func.trim(User.email)) == a, User.client_id.is_not(None)))}
    return ids


def _marketing_changed(db: Session, client: Client, user: User | None, on: bool) -> None:
    from .mailer import suppress, unsuppress

    for address in _marketing_addresses(db, client, user):
        if on:
            # a shared family address stays stopped while anyone else at it has said no
            if not any(has_withdrawn(db, other, "marketing") for other in clients_at(db, client.firm_id, address)
                       if other != client.id):
                unsuppress(db, client.firm_id, address, "unsubscribe")
        else:
            suppress(db, client.firm_id, address, "unsubscribe", detail="Marketing consent withdrawn")


def _give(db: Session, client: Client, user: User, notice: ConsentNotice, purpose: str, ip: str | None,
          ua: str | None, channel: str) -> Consent | None:
    """A new row under `notice`, ending the open ones it replaces. None when already given under it.
    The caller holds the client's lock."""
    prevs = _open(db, client.id, purpose)
    now = _now()
    if prevs and prevs[-1].notice_id == notice.id:
        for extra in prevs[:-1]:  # left by a race before the lock and unique index existed
            extra.withdrawn_at = now
        db.flush()
        return None
    for p in prevs:
        p.withdrawn_at = now
    db.flush()  # close them before the insert: one open row per purpose (uq_consents_open_client_purpose)
    row = Consent(
        firm_id=client.firm_id, subject_type="client", client_id=client.id, user_id=user.id, notice_id=notice.id,
        notice_version=str(notice.version), purpose=purpose, given_at=now, channel=channel, ip=ip, user_agent=ua,
        replaces_id=prevs[-1].id if prevs else None,
    )
    db.add(row)
    db.flush()
    if purpose == "marketing" and not prevs:
        _marketing_changed(db, client, user, True)
    return row


def _withdraw(db: Session, client: Client, user: User | None, purpose: str) -> Consent | None:
    """Close every open row for the purpose; returns the latest. The caller holds the client's lock."""
    prevs = _open(db, client.id, purpose)
    if not prevs:
        return None
    now = _now()
    for p in prevs:
        p.withdrawn_at = now
    db.flush()
    if purpose == "marketing":
        _marketing_changed(db, client, user, False)
    return prevs[-1]


def _decline(db: Session, client: Client, user: User | None, notice: ConsentNotice, purpose: str,
             ip: str | None, ua: str | None, channel: str) -> Consent | None:
    """Record a no for a purpose the investor has no open consent for. None when their last word
    under this notice was already no. The caller holds the client's lock."""
    last = _last(db, client.id, purpose)
    row = None
    if last is None or last.withdrawn_at is None or last.notice_id != notice.id:
        now = _now()
        row = Consent(
            firm_id=client.firm_id, subject_type="client", client_id=client.id, user_id=user.id if user else None,
            notice_id=notice.id, notice_version=str(notice.version), purpose=purpose, given_at=now, withdrawn_at=now,
            channel=channel, ip=ip, user_agent=ua,
        )
        db.add(row)
        db.flush()
    if purpose == "marketing":
        _marketing_changed(db, client, user, False)
    return row


def _investor(db: Session, user: User) -> tuple[Client, Firm]:
    if user.role != "client" or not user.client_id:
        raise HTTPException(403, "Only an investor can do this")
    client = db.get(Client, user.client_id)
    firm = db.get(Firm, user.firm_id) if user.firm_id else None
    if client is None or firm is None or client.firm_id != firm.id:
        raise HTTPException(404, "Client not found")
    return client, firm


def decide(db: Session, request: Any, user: User, notice_id: int, chosen: list[str]) -> dict:
    """The gate's answer: give each chosen purpose under the current notice, withdraw the rest."""
    client, firm = _investor(db, user)
    notice = current_notice(db, firm)
    if notice_id != notice.id:
        raise HTTPException(409, "The notice has changed since you opened it. Read the new one and choose again.")
    wanted = set(chosen)
    unknown = wanted - set(NOTICE_PURPOSES)
    if unknown:
        raise HTTPException(422, f"Unknown purpose: {', '.join(sorted(unknown))}")
    required = [p["code"] for p in notice.purposes if p.get("required")]
    if any(code not in wanted for code in required):
        raise HTTPException(422, "Agree to “Show your investments” to use the app, or sign out.")
    ip, ua = _ctx(request)
    _lock(db, "client", client.id)
    given, withdrawn, declined = [], [], []
    for code in NOTICE_PURPOSES:
        if code in wanted:
            row = _give(db, client, user, notice, code, ip, ua, "web")
            if row is not None:
                given.append(row)
        elif (row := _withdraw(db, client, user, code)) is not None:
            withdrawn.append(row)
        elif (row := _decline(db, client, user, notice, code, ip, ua, "web")) is not None:
            declined.append(row)
    out = {"given": [r.purpose for r in given], "withdrawn": [r.purpose for r in withdrawn],
           "declined": [r.purpose for r in declined]}
    audit.record(db, request, "consent.decide", "client", client.id,
                 after={"notice_version": notice.version, **out}, user=user)
    send_receipt(db, firm, user, notice, given, withdrawn, declined=declined)
    _forget_user(user.id)
    return out


def give(db: Session, request: Any, user: User, purpose: str) -> Consent | None:
    client, firm = _investor(db, user)
    if purpose not in NOTICE_PURPOSES:
        raise HTTPException(404, "Unknown purpose")
    notice = current_notice(db, firm)
    ip, ua = _ctx(request)
    _lock(db, "client", client.id)
    row = _give(db, client, user, notice, purpose, ip, ua, "web")
    if row is not None:
        audit.record(db, request, "consent.give", "consent", row.id,
                     after={"purpose": purpose, "notice_version": notice.version}, user=user)
        send_receipt(db, firm, user, notice, [row], [])
    _forget_user(user.id)
    return row


def withdraw(db: Session, request: Any, user: User, purpose: str) -> Consent | None:
    client, firm = _investor(db, user)
    if purpose not in NOTICE_PURPOSES:
        raise HTTPException(404, "Unknown purpose")
    _lock(db, "client", client.id)
    row = _withdraw(db, client, user, purpose)
    if row is not None:
        audit.record(db, request, "consent.withdraw", "consent", row.id,
                     after={"purpose": purpose, "notice_version": row.notice_version}, user=user)
        send_receipt(db, firm, user, current_notice(db, firm), [], [row])
    _forget_user(user.id)
    return row


def withdraw_marketing_by_address(db: Session, firm_id: int, address: str) -> int:
    """An unsubscribe link or a request by phone: end the marketing consent of every investor of the
    firm at this address, and record a no for those never asked. Returns how many records were made.
    The caller commits."""
    ids = sorted(clients_at(db, firm_id, address))
    if not ids:
        return 0
    firm = db.get(Firm, firm_id)
    notice = current_notice(db, firm) if firm else None
    made = 0
    for client_id in ids:  # in id order, so two of these never wait on each other
        client = db.get(Client, client_id)
        if client is None:
            continue
        _lock(db, "client", client_id)
        row = _withdraw(db, client, None, "marketing")
        if row is None and notice is not None:
            row = _decline(db, client, None, notice, "marketing", None, None, "email")
        made += row is not None
    return made


def investor_view(db: Session, user: User) -> dict:
    """What /my/privacy shows: the notice, each purpose's state and the history."""
    client, firm = _investor(db, user)
    notice = current_notice(db, firm)
    opened = open_rows(db, client.id)
    purposes = []
    for p in notice.purposes:
        row = opened.get(p["code"])
        purposes.append({**p, "given": row is not None, "given_at": row.given_at.isoformat() if row else None,
                         "notice_version": row.notice_version if row else None,
                         "current": bool(row and row.notice_id == notice.id)})
    return {
        "notice": notice_json(notice), "needs_consent": not any(
            p["given"] and p["current"] for p in purposes if p["code"] == "portfolio"),
        "purposes": purposes, "history": history(db, firm.id, client_id=client.id),
        "firm": {"name": firm.name, "contact_email": firm.contact_email, "phone": firm.phone},
    }


def history(db: Session, firm_id: int, *, client_id: int | None = None, limit: int = 200) -> list[dict]:
    q = select(Consent).where(Consent.firm_id == firm_id, Consent.subject_type == "client")
    if client_id is not None:
        q = q.where(Consent.client_id == client_id)
    rows = db.scalars(q.order_by(Consent.given_at.desc(), Consent.id.desc()).limit(limit)).all()
    replaced = set(db.scalars(select(Consent.replaces_id).where(Consent.replaces_id.in_([r.id for r in rows]))))
    return [row_json(r, replaced) for r in rows]


def row_json(r: Consent, replaced: set[int] | None = None) -> dict:
    ended = None
    if r.withdrawn_at is not None:
        ended = ("replaced" if replaced and r.id in replaced else "declined" if is_declined(r) else "withdrawn")
    return {
        "id": r.id, "purpose": r.purpose, "label": purpose_label(r.purpose), "notice_version": r.notice_version,
        "client_id": r.client_id, "user_id": r.user_id, "channel": r.channel,
        "given_at": r.given_at.isoformat() if r.given_at else None,
        "withdrawn_at": r.withdrawn_at.isoformat() if r.withdrawn_at else None, "ended": ended,
    }


# ---------------------------------------------------------------- receipts

def _when(at: datetime | None) -> str:
    return (at or _now()).astimezone(IST).strftime("%d %b %Y, %I:%M %p IST")


def send_receipt(db: Session, firm: Firm | None, user: User, notice: ConsentNotice | None,
                 given: list[Consent], withdrawn: list[Consent], *, declined: list[Consent] | None = None,
                 terms: bool = False) -> None:
    """Queue a receipt of what was given, withdrawn and declined to the person who did it (transactional mail)."""
    declined = declined or []
    if not given and not withdrawn and not declined:
        return
    from .email_templates import esc, wrap_html
    from .mailer import MailInputError, _public_url, send_email, valid_address

    to = user.email
    if not valid_address(to) and user.client_id:
        client = db.get(Client, user.client_id)
        to = client.email if client else None
    if not valid_address(to):
        return
    lines: list[str] = []
    for r in given:
        what = "Accepted" if terms else "Agreed to"
        lines.append(f"{what}: {purpose_label(r.purpose)} (version {r.notice_version}, reference C-{r.id}, {_when(r.given_at)})")
    for r in withdrawn:
        lines.append(f"Withdrew: {purpose_label(r.purpose)} (reference C-{r.id}, {_when(r.withdrawn_at)})")
    for r in declined:
        lines.append(f"Did not agree to: {purpose_label(r.purpose)} (version {r.notice_version}, reference C-{r.id}, "
                     f"{_when(r.given_at)})")
    if terms:
        subject = "Your acceptance of the MFD Office terms"
        intro = (f"This is your record that you accepted the following for {firm.name if firm else 'your firm'}. "
                 "Keep it for your files.")
        link, button = f"{_public_url()}/settings/privacy", "See it in the office"
        outro = f"Read them at any time: {_public_url()}/terms and {_public_url()}/dpa"
    else:
        subject = "Your privacy choices"
        name = firm.name if firm else "your distributor"
        intro = f"This is your record of the privacy choices you made with {name}" + (
            f" under notice version {notice.version}." if notice else ".")
        link, button = f"{_public_url()}/my/privacy", "Review your choices"
        outro = f"You can change any of them at any time, as easily as you made them: {link}"
    text = "\n\n".join([f"Hello {user.name},", intro, "\n".join(lines), outro])
    content = (
        f'<p style="margin:0 0 14px;">Hello {esc(user.name)},</p>'
        f'<p style="margin:0 0 14px;">{esc(intro)}</p>'
        '<ul style="margin:0 0 14px;padding-left:20px;">'
        + "".join(f'<li style="margin:0 0 6px;">{esc(x)}</li>' for x in lines)
        + "</ul>"
        f'<p style="margin:0 0 14px;">{esc(outro)}</p>'
        f'<p style="margin:0 0 14px;"><a href="{esc(link)}" style="color:inherit;">{esc(button)}</a></p>'
    )
    html, text = wrap_html(None if terms else firm, subject, content, text, category="transactional",
                           preheader=lines[0][:120])
    try:
        send_email(db, None if terms else (firm.id if firm else None), to, subject, html, text, "transactional")
    except MailInputError as e:  # a receipt must never undo the consent itself
        log.warning("consent receipt not queued: %s", e)


# ---------------------------------------------------------------- terms (office)

def _terms_rows(db: Session, firm_id: int) -> list[Consent]:
    s = consent_settings
    return list(db.scalars(select(Consent).where(
        Consent.firm_id == firm_id, Consent.subject_type == "user", Consent.withdrawn_at.is_(None),
        ((Consent.purpose == "terms") & (Consent.notice_version == s.terms_version))
        | ((Consent.purpose == "dpa") & (Consent.notice_version == s.dpa_version)),
    ).order_by(Consent.given_at, Consent.id)))


def terms_accepted(db: Session, firm_id: int) -> bool:
    return {r.purpose for r in _terms_rows(db, firm_id)} >= set(TERMS_PURPOSES)


def terms_status(db: Session, user: User) -> dict:
    s = consent_settings
    rows = _terms_rows(db, user.firm_id) if user.firm_id else []
    done = {r.purpose: r for r in rows}
    accepted = set(done) >= set(TERMS_PURPOSES)
    by = db.get(User, done["terms"].user_id) if "terms" in done and done["terms"].user_id else None
    past = db.scalars(select(Consent).where(
        Consent.firm_id == user.firm_id, Consent.subject_type == "user",
    ).order_by(Consent.given_at.desc(), Consent.id.desc()).limit(50)).all() if user.firm_id else []
    names = {u.id: u.name for u in db.scalars(select(User).where(User.id.in_({r.user_id for r in past if r.user_id})))}
    return {
        "terms_version": s.terms_version, "dpa_version": s.dpa_version, "accepted": accepted,
        "accepted_at": done["terms"].given_at.isoformat() if accepted else None,
        "accepted_by": by.name if accepted and by else None,
        "can_accept": user.role == "partner",
        "history": [{**row_json(r), "by": names.get(r.user_id)} for r in past],
    }


def accept_terms(db: Session, request: Any, firm: Firm, user: User, *, channel: str = "web",
                 send: bool = True) -> list[Consent]:
    """Record a partner's acceptance of the current Terms and DPA for the firm. The caller commits."""
    if user.role != "partner" or user.firm_id != firm.id:
        raise HTTPException(403, "Only a partner of the firm can accept the terms")
    s = consent_settings
    _lock(db, "terms", firm.id)
    have = {r.purpose for r in _terms_rows(db, firm.id)}
    ip, ua = _ctx(request)
    now = _now()
    rows = []
    for purpose, version in (("terms", s.terms_version), ("dpa", s.dpa_version)):
        if purpose in have:
            continue
        row = Consent(firm_id=firm.id, subject_type="user", user_id=user.id, notice_version=version,
                      purpose=purpose, given_at=now, channel=channel, ip=ip, user_agent=ua)
        db.add(row)
        rows.append(row)
    db.flush()
    if rows:
        if request is not None:
            audit.record(db, request, "consent.terms.accept", "firm", firm.id,
                         after={"terms_version": s.terms_version, "dpa_version": s.dpa_version}, user=user)
        if send:
            send_receipt(db, firm, user, None, rows, [], terms=True)
    _forget_firm(firm.id)
    return rows


def require_terms(db: Session, user: User) -> None:
    if consent_settings.enforce and user.role in OFFICE_ROLES and user.firm_id and not terms_accepted(db, user.firm_id):
        raise HTTPException(403, TERMS_REQUIRED, headers={"X-Consent-Required": "terms"})


# ---------------------------------------------------------------- the firm's view

def summary(db: Session, firm: Firm) -> dict:
    notice = current_notice(db, firm)
    logins = db.scalar(select(func.count(func.distinct(User.client_id))).where(
        User.firm_id == firm.id, User.role == "client", User.client_id.is_not(None), User.is_active.is_(True))) or 0
    on_current = db.scalar(select(func.count(func.distinct(Consent.client_id))).where(
        Consent.notice_id == notice.id, Consent.purpose == "portfolio", Consent.withdrawn_at.is_(None))) or 0
    counts = []
    for p in notice.purposes:
        active = db.scalar(select(func.count(func.distinct(Consent.client_id))).where(
            Consent.firm_id == firm.id, Consent.subject_type == "client", Consent.purpose == p["code"],
            Consent.withdrawn_at.is_(None))) or 0
        counts.append({"code": p["code"], "label": p["label"], "required": p["required"], "active": active,
                       "withdrawn": sum(_last_word(db, firm.id, p["code"]).values())})
    recent = history(db, firm.id, limit=25)
    names = _client_names(db, firm.id, {r["client_id"] for r in recent})
    return {
        "notice_version": notice.version, "published_at": notice.published_at.isoformat(),
        "investor_logins": logins, "on_current": on_current, "purposes": counts,
        "recent": [{**r, "client": names.get(r["client_id"])} for r in recent],
    }


def _last_word(db: Session, firm_id: int, purpose: str) -> dict[int, bool]:
    """client_id → True when their last record for the purpose was withdrawn (not replaced)."""
    rows = db.execute(select(Consent.id, Consent.client_id, Consent.withdrawn_at).where(
        Consent.firm_id == firm_id, Consent.subject_type == "client", Consent.purpose == purpose,
    ).order_by(Consent.given_at, Consent.id)).all()
    last: dict[int, bool] = {}
    for _id, cid, withdrawn_at in rows:
        last[cid] = withdrawn_at is not None
    return last


def _client_names(db: Session, firm_id: int, ids: set) -> dict[int, str]:
    ids = {i for i in ids if i}
    if not ids:
        return {}
    return dict(db.execute(select(Client.id, Client.name).where(Client.firm_id == firm_id, Client.id.in_(ids))).all())


EXPORT_HEADER = [
    "reference", "subject", "client_id", "client", "login_email", "purpose", "notice_version", "given_at",
    "withdrawn_at", "ended", "channel", "ip", "user_agent",
]


def export_rows(db: Session, firm_id: int) -> Iterator[list[Any]]:
    rows = db.scalars(select(Consent).where(Consent.firm_id == firm_id).order_by(Consent.given_at, Consent.id)).all()
    replaced = {r.replaces_id for r in rows if r.replaces_id}
    names = _client_names(db, firm_id, {r.client_id for r in rows})
    emails = dict(db.execute(select(User.id, User.email).where(User.id.in_({r.user_id for r in rows if r.user_id}))).all())
    for r in rows:
        j = row_json(r, replaced)
        yield [
            f"C-{r.id}", r.subject_type, r.client_id or "", names.get(r.client_id, "") if r.client_id else "",
            emails.get(r.user_id, ""), purpose_label(r.purpose), r.notice_version, j["given_at"] or "",
            j["withdrawn_at"] or "", j["ended"] or "", r.channel, r.ip or "", r.user_agent or "",
        ]


def export_csv(db: Session, firm_id: int) -> str:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(EXPORT_HEADER)
    for row in export_rows(db, firm_id):
        w.writerow([_safe_cell(v) for v in row])
    return buf.getvalue()


def _safe_cell(v: Any) -> Any:
    """Keep a spreadsheet from reading a value as a formula."""
    if isinstance(v, str) and v[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + v
    return v


# ---------------------------------------------------------------- the gate

TERMS_REQUIRED = "Accept the Terms of Service and Data Processing Agreement to use the office."
NOTICE_REQUIRED = "Read your distributor's privacy notice and choose what your data may be used for."
# always reachable: signing in, the consent pages themselves, and the investor's DPDP rights (access,
# correction, erasure and grievance requests, their own service requests, their account), which no
# consent may stand in front of; those routers scope by the caller themselves
EXEMPT = ("/api/auth/", "/api/consent/", "/api/health", "/api/public", "/api/mail/", "/api/admin",
          "/api/data/", "/api/account", "/api/crm/my/requests", "/api/impersonation/", "/api/signup/")
UNAVAILABLE = "Could not check your privacy choices just now. Try again in a moment."
CACHE_SECONDS = 60
_ok: dict[int, tuple[float, int | None]] = {}  # user id → (until, firm id): passed the gate recently


def _forget_user(user_id: int) -> None:
    _ok.pop(user_id, None)


def _forget_firm(firm_id: int) -> None:
    for uid, (_until, fid) in list(_ok.items()):
        if fid == firm_id:
            _ok.pop(uid, None)


def blocked_for(db: Session, user_id: int) -> str | None:
    """"terms" or "notice" when the gate stops this user, else None (unknown users pass: the route answers 401)."""
    hit = _ok.get(user_id)
    if hit and hit[0] > time.monotonic():
        return None
    user = db.get(User, user_id)
    if user is None or not user.is_active or user.firm_id is None:
        return None
    reason = None
    if user.role in OFFICE_ROLES:
        reason = None if terms_accepted(db, user.firm_id) else "terms"
    elif user.role == "client":
        reason = "notice" if needs_notice(db, user) else None
        db.commit()  # current_notice may have built version 1
    if reason is None:
        _ok[user_id] = (time.monotonic() + CACHE_SECONDS, user.firm_id)
    return reason


class ConsentGate:
    """ASGI middleware: 403 for API calls a pending Terms acceptance or notice consent holds back."""

    def __init__(self, app, *, enforce: bool | None = None, cookie_name: str | None = None):
        from ..security import COOKIE

        self.app = app
        self.enforce = consent_settings.enforce if enforce is None else enforce
        self.cookie_name = cookie_name or COOKIE

    async def __call__(self, scope, receive, send):
        path = scope.get("path", "") if scope["type"] == "http" else ""
        if (not self.enforce or scope["type"] != "http" or scope.get("method") == "OPTIONS"
                or not path.startswith("/api/") or path.startswith(EXEMPT)):
            await self.app(scope, receive, send)
            return
        user_id = self._user_id(scope)
        reason = None
        if user_id is not None:
            from starlette.concurrency import run_in_threadpool

            reason = await run_in_threadpool(self._check, user_id)
        if reason is None:
            await self.app(scope, receive, send)
            return
        if reason == "error":  # fail closed: a gate that cannot check must not wave the request through
            body = json.dumps({"detail": UNAVAILABLE}).encode()
            status, extra = 503, [(b"retry-after", b"5")]
        else:
            body = json.dumps({"detail": TERMS_REQUIRED if reason == "terms" else NOTICE_REQUIRED,
                               "consent_required": reason}).encode()
            status, extra = 403, [(b"x-consent-required", reason.encode())]
        await send({"type": "http.response.start", "status": status, "headers": [
            (b"content-type", b"application/json"), (b"content-length", str(len(body)).encode()), *extra,
        ]})
        await send({"type": "http.response.body", "body": body})

    def _user_id(self, scope) -> int | None:
        from ..security import read_claims

        raw = "; ".join(v.decode("latin-1") for k, v in scope.get("headers", []) if k == b"cookie")
        if not raw:
            return None
        # Starlette's lenient parser, the one the Cookie() dependency uses: an odd cookie beside the
        # session (a JSON value, a space) must not hide it from the gate while the route still sees it
        token = cookie_parser(raw).get(self.cookie_name)
        claims = read_claims(token) if token else None
        return claims["sub"] if claims else None

    @staticmethod
    def _check(user_id: int) -> str | None:
        from ..db import SessionLocal

        try:
            with SessionLocal() as db:
                return blocked_for(db, user_id)
        except Exception:  # answered 503: the gate fails closed
            log.exception("consent gate check failed")
            return "error"


def install(app) -> None:
    """Called for app/middleware/<name>.py modules that re-export it."""
    if consent_settings.enforce:
        app.add_middleware(ConsentGate)
