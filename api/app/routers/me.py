"""The investor portal's own reads (package P44). Every route is for an investor login (role
"client"); the office gets 403. An investor sees themself and, as a family head, their family:
the member ids always come from deps.allowed_client_ids, never straight from the request.

- GET  /me/home                         adviser card (ARN disclosure), alert and request counts, SIP counts,
                                        whether the OTP fetch is real, and what is missing from the profile
- GET  /me/sips                         ?client_id= SIPs, STPs and SWPs: active, paused, ceased (also expired
                                        and rejected), and bounced instalments, with instalments paid and the
                                        next date; each transaction counts for one SIP only (allocate())
- GET  /me/transactions                 ?client_id= &start= &end= &type= &sip_id= the transaction list;
                                        sip_id keeps one SIP's own instalments
- GET  /me/profile                      ?client_id= KYC status, contact, nominees, joint holders, masked banks
- POST /me/profile/change-request       "Request a change": a service request (update my details) that
                                        lands in the office's queue at /crm/requests

Capital gains and Schedule 112A for /my/tax come from /reports/tax-package and its files, which take
client_id through ClientScope and so are already limited the same way.
"""

from __future__ import annotations

import calendar
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from .. import audit
from ..deps import CurrentUser, Db, Scope, allowed_client_ids
from ..integrations.portfolio_fetch import fetch_status
from ..model_parts.alerts import Alert
from ..model_parts.crm import OPEN_REQUEST_STATUSES, ServiceRequest
from ..model_parts.investor_master import FolioJointHolder, FolioNominee, SipEvent
from ..models import Amc, Arn, BankAccount, Client, Family, Firm, Folio, Scheme, Sip, Transaction, User
from ..services import crm
from ..services.alerts import engine as alerts_engine
from ..services.portfolio import scoped_transactions
from ..services.rows import f, txn_row

router = APIRouter(prefix="/me", tags=["me"])

# the transaction each kind of instruction makes
SIP_TXN = {"SIP": "sip", "STP": "stp_out", "SWP": "swp"}
BOUNCE_KINDS = ("bounce", "rejected")
# how the registrar import ends a SIP (services/rta/sip_register.ENDED): all shown under "Stopped"
ENDED = ("ceased", "expired", "rejected")
STATUS_LABEL = {"active": "Running", "paused": "Paused", "ceased": "Stopped", "expired": "Completed",
                "rejected": "Rejected"}
BOUNCE_WINDOW_DAYS = 365
MAX_TRANSACTIONS = 5000
MY_OPEN_LIMIT = 10  # the same cap /crm/my/requests uses

# what "Request a change" can be about; the office sees the label as the request's topic
CHANGE_TOPICS: dict[str, str] = {
    "address": "Address",
    "mobile": "Mobile number",
    "email": "Email",
    "bank": "Bank account",
    "nominee": "Nominee",
    "kyc": "KYC",
    "personal": "Personal details",
    "other": "Something else",
}
ChangeTopic = Literal["address", "mobile", "email", "bank", "nominee", "kyc", "personal", "other"]

KYC_LABEL = {"verified": "Verified", "pending": "Not verified yet"}


# ---------------------------------------------------------------- who

def investor(user: User) -> None:
    if user.role != "client" or not user.client_id:
        raise HTTPException(403, "This page is for investors")


def member_ids(db: Session, user: User, client_id: int | None = None) -> list[int]:
    """The investor's own id and, for a family head, the family's; or just `client_id` when it is one of them."""
    investor(user)
    allowed = allowed_client_ids(db, user) or []
    if client_id is None:
        return allowed
    if client_id not in allowed:
        raise HTTPException(404, "Client not found")
    return [client_id]


def members_json(db: Session, user: User) -> list[dict]:
    ids = allowed_client_ids(db, user) or []
    rows = db.execute(select(Client.id, Client.name).where(Client.id.in_(ids or [-1]), Client.firm_id == user.firm_id)
                      .order_by(Client.name)).all()
    return [{"id": r.id, "name": r.name, "me": r.id == user.client_id} for r in rows]


def names_of(db: Session, firm_id: int, ids) -> dict[int, str]:
    ids = list(set(ids))
    if not ids:
        return {}
    return dict(db.execute(select(Client.id, Client.name).where(Client.firm_id == firm_id, Client.id.in_(ids))).all())


# ---------------------------------------------------------------- masking

def mask_pan(pan: str | None) -> str | None:
    return f"XXXXX{pan[5:9]}X" if pan and len(pan) == 10 else (pan and "XXXXXXXXXX")


def mask_account(number: str | None) -> str | None:
    digits = (number or "").strip()
    if not digits:
        return None
    return "•••• " + digits[-4:] if len(digits) > 4 else "••••"


# ---------------------------------------------------------------- home

def adviser_json(db: Session, firm: Firm, client: Client | None) -> dict | None:
    """The distributor the investor deals with: their own ARN when the office set one, else the firm's main one."""
    arn = db.get(Arn, client.arn_id) if client is not None and client.arn_id else None
    if arn is None or arn.firm_id != firm.id:
        arn = db.scalar(select(Arn).where(Arn.firm_id == firm.id).order_by(Arn.is_primary.desc(), Arn.id).limit(1))
    if arn is None:
        return None
    euin = f", EUIN {arn.euin}" if arn.euin else ""
    return {
        "arn": arn.code, "holder_name": arn.holder_name, "euin": arn.euin, "valid_till": arn.valid_till,
        "expired": arn.valid_till is not None and arn.valid_till < date.today(),
        "disclosure": (
            f"{arn.holder_name} is a mutual fund distributor registered with AMFI ({arn.code}{euin}). "
            "A distributor is paid commission by the fund houses on the regular plans held through them; "
            "this is not investment advice. Mutual fund investments are subject to market risks: read all "
            "scheme related documents carefully."
        ),
    }


def alert_counts(db: Session, user: User, ids: list[int]) -> dict:
    """What the bell shows an investor: open alerts about them (or their family) of the kinds they may see."""
    kinds = [k for k, r in alerts_engine.firm_rules().items() if r.investor]
    where = [Alert.firm_id == user.firm_id, Alert.client_id.in_(ids or [-1]), Alert.kind.in_(kinds or ["-"]),
             Alert.state != "done"]
    total = db.scalar(select(func.count()).select_from(Alert).where(*where)) or 0
    critical = db.scalar(select(func.count()).select_from(Alert).where(*where, Alert.severity == "critical")) or 0
    return {"open": total, "critical": critical}


def profile_gaps(db: Session, client: Client, login: User) -> list[dict]:
    """Things worth fixing on the investor's own record, each with where to go."""
    gaps = []
    if client.kyc_status != "verified":
        gaps.append({"key": "kyc", "text": "Your KYC is not shown as verified.", "href": "/my/profile"})
    if not client.mobile:
        gaps.append({"key": "mobile", "text": "No mobile number on file.", "href": "/my/profile"})
    if login.email_verified_at is None:
        gaps.append({"key": "email", "text": "Your sign-in email is not confirmed yet.", "href": "/my/profile#contact"})
    agent_folios = set(db.scalars(select(Folio.folio_no).where(Folio.client_id == client.id, Folio.held_via == "agent")))
    if agent_folios:
        named = set(db.scalars(select(FolioNominee.folio_no).where(FolioNominee.firm_id == client.firm_id,
                                                                  FolioNominee.client_id == client.id)))
        missing = agent_folios - named
        if missing:
            n = len(missing)
            gaps.append({"key": "nominee", "text": f"{n} folio{'s have' if n != 1 else ' has'} no nominee on file.",
                         "href": "/my/profile#nominees"})
    return gaps


@router.get("/home")
def home(db: Db, user: CurrentUser):
    ids = member_ids(db, user)
    firm = db.get(Firm, user.firm_id)
    if firm is None:
        raise HTTPException(404, "Firm not found")
    me = db.get(Client, user.client_id)
    sip_rows = db.execute(select(Sip.status, func.count()).where(Sip.firm_id == firm.id, Sip.client_id.in_(ids or [-1]))
                          .group_by(Sip.status)).all()
    by_status = {s: n for s, n in sip_rows}
    since = date.today() - timedelta(days=90)
    bounced = db.scalar(select(func.count()).select_from(SipEvent).where(
        SipEvent.firm_id == firm.id, SipEvent.kind.in_(BOUNCE_KINDS), _events_for(ids),
        func.coalesce(SipEvent.event_date, func.date(SipEvent.created_at)) >= since)) or 0
    open_requests = db.scalar(select(func.count()).select_from(ServiceRequest).where(
        ServiceRequest.firm_id == firm.id, ServiceRequest.client_id.in_(ids or [-1]),
        ServiceRequest.status.in_(OPEN_REQUEST_STATUSES))) or 0
    otp = fetch_status()
    return {
        "firm": {"name": firm.name, "tagline": firm.tagline, "contact_email": firm.contact_email, "phone": firm.phone,
                 "address": firm.address},
        "adviser": adviser_json(db, firm, me),
        "alerts": alert_counts(db, user, ids),
        "requests_open": open_requests,
        "sips": {"active": by_status.get("active", 0), "paused": by_status.get("paused", 0),
                 "ceased": sum(by_status.get(st, 0) for st in ENDED), "bounced_90d": bounced},
        # "practice" is the simulated provider: the home page offers the OTP fetch only when it is real
        "otp_fetch": otp, "show_otp_fetch": otp == "live",
        "kyc_status": me.kyc_status if me else None,
        "to_check": profile_gaps(db, me, user) if me else [],
        "family": len(ids) > 1,
    }


# ---------------------------------------------------------------- SIPs

def _events_for(ids: list[int]):
    """SIP events about these investors: by client, or by a SIP of theirs when the row named no client."""
    return or_(SipEvent.client_id.in_(ids or [-1]),
               SipEvent.sip_id.in_(select(Sip.id).where(Sip.client_id.in_(ids or [-1]))))


def add_months(d: date, months: int, day: int) -> date:
    m = d.month - 1 + months
    y, m = d.year + m // 12, m % 12 + 1
    return date(y, m, min(day, calendar.monthrange(y, m)[1]))


STEP_MONTHS = {"monthly": 1, "quarterly": 3, "half-yearly": 6, "half yearly": 6, "halfyearly": 6, "yearly": 12, "annual": 12,
               "annually": 12}
STEP_DAYS = {"daily": 1, "weekly": 7, "fortnightly": 14}


def next_date(s: Sip, today: date) -> date | None:
    """The next instalment on or after today, from the start date, frequency and day; None once it has ended."""
    if s.status != "active":
        return None
    freq = (s.frequency or "Monthly").strip().lower()
    start = s.start_date
    if freq in STEP_DAYS:
        step = STEP_DAYS[freq]
        if today <= start:
            out = start
        else:
            out = start + timedelta(days=-(-(today - start).days // step) * step)
    else:
        months = STEP_MONTHS.get(freq, 1)
        day = s.day or start.day
        floor = max(today, start)
        # jump close to today, then step: the first instalment is the first date on or after the start
        k = max(0, ((floor.year - start.year) * 12 + floor.month - start.month) // months - 1)
        out = add_months(start, k * months, day)
        while out < floor:
            k += 1
            out = add_months(start, k * months, day)
    if s.end_date is not None and out > s.end_date:
        return None
    return out


def _window_ends(sips: list[Sip], by_key: dict[tuple, list[Transaction]], today: date) -> dict[int, date]:
    """The last day each SIP's instalments can fall on. A dated stop (ceased_on, end_date) or today ends
    it. A stopped SIP the registrar gave no date for ends the day before the next SIP in its group
    (client, scheme, folio, kind) starts, and at its last instalment of its own amount, so it does not
    run on to today and take the instalments of the SIP that replaced it."""
    groups: dict[tuple, list[Sip]] = defaultdict(list)
    for s in sips:
        groups[(s.client_id, s.scheme_id, s.folio_id, s.kind)].append(s)
    out: dict[int, date] = {}
    for group in groups.values():
        group.sort(key=lambda s: (s.start_date, s.id))
        for i, s in enumerate(group):
            end = min(d for d in (s.ceased_on, s.end_date, today) if d is not None)
            if s.status in ENDED and s.ceased_on is None and s.end_date is None:
                later = [g.start_date for g in group[i + 1:] if g.start_date > s.start_date]
                if later:
                    end = min(end, later[0] - timedelta(days=1))
                own = [t.date for t in by_key.get((s.client_id, s.scheme_id, SIP_TXN.get(s.kind, "sip")), [])
                       if (s.folio_id is None or t.folio_id == s.folio_id) and s.start_date <= t.date <= end
                       and _same_amount(t, s)]
                if own:
                    end = max(own)
            out[s.id] = end
    return out


def _same_amount(t: Transaction, s: Sip) -> bool:
    return s.amount is not None and t.amount is not None and abs(abs(t.amount) - s.amount) <= 1


def _day_gap(t: Transaction, s: Sip) -> int:
    gap = abs(t.date.day - (s.day or s.start_date.day))
    return min(gap, 31 - gap)


def allocate(db: Session, firm_id: int, sips: list[Sip]) -> dict[int, list[Transaction]]:
    """Each SIP's own instalments: the instruction's type in its scheme (and folio, when known) inside its
    window. A transaction goes to one SIP only: among the SIPs whose window covers it, the one of the same
    amount (within Rs 1), then the one whose day is closest, then the later one. `sips` should hold every
    SIP of the clients and schemes asked about, so two SIPs in one folio share out its instalments."""
    out: dict[int, list[Transaction]] = {s.id: [] for s in sips}
    if not sips:
        return out
    q = scoped_transactions(Scope(firm_id, list({s.client_id for s in sips}), None, "all")).where(
        Transaction.type.in_(set(SIP_TXN.values())), Transaction.scheme_id.in_({s.scheme_id for s in sips}))
    by_key: dict[tuple, list[Transaction]] = defaultdict(list)
    for t in db.scalars(q):
        by_key[(t.client_id, t.scheme_id, t.type)].append(t)
    ends = _window_ends(sips, by_key, date.today())
    candidates: dict[tuple, list[Sip]] = defaultdict(list)
    for s in sips:
        candidates[(s.client_id, s.scheme_id, SIP_TXN.get(s.kind, "sip"))].append(s)
    for key, txns in by_key.items():
        pool = candidates.get(key, [])
        for t in txns:
            fits = [s for s in pool if (s.folio_id is None or t.folio_id == s.folio_id)
                    and s.start_date <= t.date <= ends[s.id]]
            if not fits:
                continue
            best = min(fits, key=lambda s: (not _same_amount(t, s), s.folio_id is None, _day_gap(t, s),
                                            -s.start_date.toordinal(), -s.id))
            out[best.id].append(t)
    return out


def instalments(db: Session, firm_id: int, sips: list[Sip]) -> dict[int, dict]:
    """Per SIP: instalments that went through (count, amount, last date), from allocate()."""
    return {
        sid: {"count": len(rows), "invested": f(sum((abs(t.amount) for t in rows), Decimal(0))),
              "last_date": max((t.date for t in rows), default=None)}
        for sid, rows in allocate(db, firm_id, sips).items()
    }


def sip_row(s: Sip, names: dict[int, str], folios: dict[int, str], paid: dict, bounces: dict[int, list[SipEvent]],
            today: date) -> dict:
    events = bounces.get(s.id, [])
    last = events[0] if events else None
    return {
        "id": s.id, "client_id": s.client_id, "client": names.get(s.client_id), "kind": s.kind,
        "scheme_id": s.scheme_id, "scheme": s.scheme.name, "category": s.scheme.category,
        "target_scheme": s.target_scheme.name if s.target_scheme else None,
        "folio_no": folios.get(s.folio_id) if s.folio_id else None,
        "amount": f(s.amount), "frequency": s.frequency, "day": s.day, "start_date": s.start_date, "end_date": s.end_date,
        "status": s.status, "status_label": STATUS_LABEL.get(s.status, s.status.title()), "ceased_on": s.ceased_on, "ceased_reason": s.ceased_reason,
        "registered_with": s.platform or "Fund house", "bank": f"•••• {s.bank_last4[-4:]}" if s.bank_last4 else None,
        "next_date": next_date(s, today),
        "instalments": paid.get(s.id, {}).get("count", 0), "invested": paid.get(s.id, {}).get("invested", 0.0),
        "last_instalment": paid.get(s.id, {}).get("last_date"),
        "bounces_12m": len(events),
        "last_bounce": {"date": last.event_date or last.created_at.date(), "reason": last.reason} if last else None,
    }


@router.get("/sips")
def my_sips(db: Db, user: CurrentUser, client_id: int | None = None):
    ids = member_ids(db, user, client_id)
    today = date.today()
    sips = list(db.scalars(select(Sip).where(Sip.firm_id == user.firm_id, Sip.client_id.in_(ids or [-1]))
                           .order_by(Sip.start_date.desc(), Sip.id.desc())))
    names = names_of(db, user.firm_id, ids)
    folio_ids = {s.folio_id for s in sips if s.folio_id}
    folios = dict(db.execute(select(Folio.id, Folio.folio_no).where(Folio.id.in_(folio_ids))).all()) if folio_ids else {}
    since = today - timedelta(days=BOUNCE_WINDOW_DAYS)
    events = list(db.scalars(
        select(SipEvent).where(SipEvent.firm_id == user.firm_id, SipEvent.kind.in_(BOUNCE_KINDS), _events_for(ids),
                               func.coalesce(SipEvent.event_date, func.date(SipEvent.created_at)) >= since)
        .order_by(func.coalesce(SipEvent.event_date, func.date(SipEvent.created_at)).desc(), SipEvent.id.desc()).limit(500)))
    by_sip: dict[int, list[SipEvent]] = defaultdict(list)
    for e in events:
        if e.sip_id:
            by_sip[e.sip_id].append(e)
    paid = instalments(db, user.firm_id, sips)
    rows = [sip_row(s, names, folios, paid, by_sip, today) for s in sips]
    sips_by_id = {s.id: s for s in sips}
    bounced = []
    for e in events:
        s = sips_by_id.get(e.sip_id) if e.sip_id else None
        if e.sip_id and s is None:
            continue  # a SIP of someone outside the caller's view
        cid = s.client_id if s else e.client_id
        if cid not in ids:
            continue
        bounced.append({
            "id": e.id, "sip_id": e.sip_id, "client_id": cid, "client": names.get(cid),
            "scheme": s.scheme.name if s else None, "folio_no": e.folio_no or (folios.get(s.folio_id) if s and s.folio_id else None),
            "kind": e.kind, "kind_label": "Bounced" if e.kind == "bounce" else "Rejected",
            "date": e.event_date or e.created_at.date(), "amount": f(e.amount if e.amount is not None else (s.amount if s else None)),
            "reason": e.reason,
        })
    active = [r for r in rows if r["status"] == "active"]
    monthly = sum((r["amount"] or 0) for r in active if r["kind"] == "SIP" and (r["frequency"] or "").lower() == "monthly")
    return {
        "members": members_json(db, user),
        "active": sorted(active, key=lambda r: (r["next_date"] or date.max, r["scheme"])),
        "paused": [r for r in rows if r["status"] == "paused"],
        "ceased": sorted([r for r in rows if r["status"] in ENDED],
                         key=lambda r: r["ceased_on"] or r["end_date"] or r["start_date"], reverse=True),
        "bounced": bounced,
        "totals": {"active": len(active), "sip_monthly": round(monthly, 2),
                   "invested": round(sum(r["invested"] or 0 for r in rows if r["kind"] == "SIP"), 2),
                   "bounced_12m": len(bounced)},
    }


# ---------------------------------------------------------------- transactions

@router.get("/transactions")
def my_transactions(
    db: Db, user: CurrentUser, client_id: int | None = None, start: date | None = None, end: date | None = None,
    type: str | None = None, sip_id: int | None = None,
    limit: Annotated[int, Query(ge=1, le=MAX_TRANSACTIONS)] = 2000,
):
    """The investor's transactions (all they hold, here and elsewhere). With sip_id: that SIP's own
    instalments as allocate() shares them out, any date filter still applying."""
    ids = member_ids(db, user, client_id)
    q = scoped_transactions(Scope(user.firm_id, ids, None, "all"), end)
    if sip_id is not None:
        sip = db.get(Sip, sip_id)
        if sip is None or sip.firm_id != user.firm_id or sip.client_id not in ids:
            raise HTTPException(404, "SIP not found")
        # the investor's other SIPs in the scheme take their own instalments out of this one's
        siblings = list(db.scalars(select(Sip).where(Sip.firm_id == user.firm_id, Sip.client_id == sip.client_id,
                                                     Sip.scheme_id == sip.scheme_id)))
        own = [t.id for t in allocate(db, user.firm_id, siblings).get(sip.id, [])]
        q = q.where(Transaction.id.in_(own or [-1]))
    if start:
        q = q.where(Transaction.date >= start)
    if type:
        q = q.where(Transaction.type == type)
    txns = list(db.scalars(q.order_by(None).order_by(Transaction.date.desc(), Transaction.id.desc()).limit(limit)))
    if not txns:
        return []
    schemes = {s.id: s for s in db.scalars(select(Scheme).where(Scheme.id.in_({t.scheme_id for t in txns})))}
    folios = dict(db.execute(select(Folio.id, Folio.folio_no).where(Folio.id.in_({t.folio_id for t in txns}))).all())
    names = names_of(db, user.firm_id, {t.client_id for t in txns})
    return [txn_row(t, schemes[t.scheme_id], folios.get(t.folio_id, ""), names.get(t.client_id)) for t in txns]


# ---------------------------------------------------------------- profile

def nominees_json(db: Session, client: Client) -> tuple[list[dict], list[dict]]:
    """(folios with their nominees and joint holders, folios held through the firm with no nominee on file)."""
    folios = list(db.execute(select(Folio, Amc.name).join(Amc, Amc.id == Folio.amc_id)
                             .where(Folio.client_id == client.id).order_by(Amc.name, Folio.folio_no)).all())
    nominees = list(db.scalars(select(FolioNominee).where(FolioNominee.firm_id == client.firm_id,
                                                          FolioNominee.client_id == client.id)
                               .order_by(FolioNominee.folio_no, FolioNominee.position)))
    joint = list(db.scalars(select(FolioJointHolder).where(FolioJointHolder.firm_id == client.firm_id,
                                                           FolioJointHolder.client_id == client.id)
                            .order_by(FolioJointHolder.folio_no, FolioJointHolder.position)))
    amc_by_no: dict[str, str] = {}
    mode_by_no: dict[str, str] = {}
    for folio, amc in folios:
        amc_by_no.setdefault(folio.folio_no, amc)
        mode_by_no.setdefault(folio.folio_no, folio.holding_mode)
    by_no: dict[str, dict] = {}

    def entry(no: str) -> dict:
        if no not in by_no:
            by_no[no] = {"folio_no": no, "amc": amc_by_no.get(no), "holding_mode": mode_by_no.get(no),
                         "nominees": [], "joint_holders": []}
        return by_no[no]

    today = date.today()
    for n in nominees:
        minor = n.dob is not None and (today.year - n.dob.year - ((today.month, today.day) < (n.dob.month, n.dob.day))) < 18
        entry(n.folio_no)["nominees"].append({
            "position": n.position, "name": n.name, "relation": n.relation,
            "share_pct": float(n.share_pct) if n.share_pct is not None else None,
            "minor": minor, "guardian_name": n.guardian_name,
        })
    for j in joint:
        entry(j.folio_no)["joint_holders"].append({"position": j.position, "name": j.name})
    named = {n.folio_no for n in nominees}
    without = []
    seen = set()
    for folio, amc in folios:
        if folio.held_via == "agent" and folio.folio_no not in named and folio.folio_no not in seen:
            seen.add(folio.folio_no)
            without.append({"folio_no": folio.folio_no, "amc": amc})
    return sorted(by_no.values(), key=lambda r: (r["amc"] or "", r["folio_no"])), without


@router.get("/profile")
def my_profile(db: Db, user: CurrentUser, client_id: int | None = None):
    member_ids(db, user, client_id)  # checks client_id is the investor or their family
    client = db.get(Client, client_id or user.client_id)
    if client is None or client.firm_id != user.firm_id:
        raise HTTPException(404, "Client not found")
    family = db.get(Family, client.family_id) if client.family_id else None
    guardian = db.get(Client, client.guardian_client_id) if client.guardian_client_id else None
    banks = list(db.scalars(select(BankAccount).where(BankAccount.client_id == client.id)
                            .order_by(BankAccount.is_default.desc(), BankAccount.id)))
    folios, without = nominees_json(db, client)
    pending = list(db.scalars(select(ServiceRequest).where(
        ServiceRequest.firm_id == user.firm_id, ServiceRequest.client_id == client.id, ServiceRequest.kind == "update_details",
        ServiceRequest.status.in_(OPEN_REQUEST_STATUSES)).order_by(ServiceRequest.created_at.desc())))
    return {
        "members": members_json(db, user),
        "client": {
            "id": client.id, "name": client.name, "me": client.id == user.client_id, "pan": mask_pan(client.pan),
            "dob": client.dob, "tax_status": client.tax_status, "occupation": client.occupation,
            "kyc_status": client.kyc_status, "kyc_label": KYC_LABEL.get(client.kyc_status, client.kyc_status.title()),
            "risk_profile": client.risk_profile, "family": family.name if family else None,
            "is_family_head": client.is_family_head, "guardian": guardian.name if guardian and guardian.firm_id == user.firm_id else None,
        },
        "contact": {
            "email": client.email, "mobile": client.mobile, "address": client.address, "city": client.city,
            "state": client.state, "pincode": client.pincode, "country": client.country,
        },
        "banks": [{"id": b.id, "bank_name": b.bank_name, "account": mask_account(b.account_no), "ifsc": b.ifsc,
                   "account_type": b.account_type, "is_default": b.is_default} for b in banks],
        "folios": folios,
        "folios_without_nominee": without,
        "pending_changes": crm.requests_json(db, pending, office=False),
        "topics": [{"value": k, "label": v} for k, v in CHANGE_TOPICS.items()],
    }


class ChangeIn(BaseModel):
    topic: ChangeTopic
    details: str = Field(min_length=3, max_length=2000)
    client_id: int | None = None  # a family head may ask for a member


@router.post("/profile/change-request", status_code=201)
def request_change(body: ChangeIn, request: Request, db: Db, user: CurrentUser):
    """Ask the office to change a detail. Nothing changes here: the office makes the change with the
    fund houses and the registrar and answers the request."""
    ids = member_ids(db, user)
    client_id = body.client_id or user.client_id
    if client_id not in ids:
        raise HTTPException(404, "Client not found")
    client = db.get(Client, client_id)
    firm = db.get(Firm, user.firm_id)
    if client is None or firm is None or client.firm_id != firm.id:
        raise HTTPException(404, "Client not found")
    label = CHANGE_TOPICS[body.topic]
    waiting = list(db.scalars(select(ServiceRequest).where(
        ServiceRequest.firm_id == firm.id, ServiceRequest.client_id.in_(ids), ServiceRequest.status.in_(OPEN_REQUEST_STATUSES))))
    if any(r.client_id == client.id and r.kind == "update_details" and (r.topic or "") == label for r in waiting):
        raise HTTPException(409, f"You already asked for a change to your {label.lower()}. The office will get back to you.")
    if len(waiting) >= MY_OPEN_LIMIT:
        raise HTTPException(429, f"You have {len(waiting)} requests open. Wait for the office to answer some first.")
    row = crm.create_request(db, firm, client, user, kind="update_details", topic=label, details=body.details,
                             preferred_time=None, channel="investor")
    audit.record(db, request, "me.change_requested", "service_request", row.id, None,
                 {"client_id": client.id, "topic": label})
    db.commit()
    return crm.requests_json(db, [row], office=False)[0]
