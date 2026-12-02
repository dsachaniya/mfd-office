"""The platform owner's view of the agents (firms): the list, the numbers, suspension and logos.

- `agent_rows` builds the agent list with a fixed handful of grouped SQL queries, whatever the number
  of firms (no `build_book` per firm). AUM tracked is units held x the scheme's latest NAV, summed in
  SQL over the funds bought through the agent; the office's own pages value with `build_book`.
- `suspend` / `reactivate`: a suspended firm (`firms.is_active` false, `status` "suspended") cannot
  sign in; the open `firm_suspensions` row holds the reason, which `sign_in_refusal` puts in the
  sign-in error. Everyone of the firm is signed out at once. A firm that signed itself up and is not
  approved (applying, waiting for review, refused) is off too, but it is not "suspended": it shows
  as such and only the Approvals page (services/signup.approve) switches it on.
- Logos: `store_logo` keeps the image as a `stored_files` row (kind "logo") and points `firms.logo`
  at `/api/public/logos/<id>`; `move_data_url_logos` moves logos still kept as data: URLs.
"""

from __future__ import annotations

import base64
import binascii
import re
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy import Numeric, and_, case, func, or_, select, update
from sqlalchemy.dialects.postgresql import ARRAY, aggregate_order_by, distinct_on
from sqlalchemy.orm import Session

from ..integrations import filestore
from ..model_parts.billing import Plan, Subscription
from ..model_parts.files import StoredFile
from ..model_parts.sessions import UserSession
from ..model_parts.support_access import FirmSuspension, SupportGrant
from ..models import TXN_IN, TXN_OUT, Arn, Client, Firm, Folio, RtaUpload, Scheme, Transaction, User
from . import impersonation
from .access import OFFICE_ROLES
from .auth_tokens import invite_states
from .portfolio import NOT_COUNTED

LOGO_URL = "/api/public/logos/{id}"
LOGO_PATH = re.compile(r"^/api/public/logos/(\d+)$")
DATA_URL = re.compile(r"^data:image/(png|jpeg|webp);base64,([A-Za-z0-9+/=]+)$")
DEFAULT_REFUSAL = "This account is switched off. Contact support."
SIGNUP_STATES = ("applying", "pending_review", "rejected")


class Refused(Exception):
    """An owner action that cannot be done to this firm now: `status` is the HTTP status to answer."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def now() -> datetime:
    return datetime.now(UTC)


def money(value) -> float:
    return float(round(Decimal(value or 0), 2))


# ---------------------------------------------------------------- AUM in SQL

def aum_by_firm(db: Session, firm_ids: list[int] | None = None) -> dict[int, Decimal]:
    """{firm id: AUM tracked}: what is held through the agent, at each scheme's latest NAV (or, for a
    scheme with none, the last transaction's NAV). One grouped query for every firm.

    Units follow build_book's rule: a sale never takes a holding below zero (a redemption with no
    purchase on file, from partial history, is a gap, not negative units that later purchases cancel).
    For each folio and scheme that is the floored running sum, which needs no row-by-row replay: with
    S the running signed units in build_book's order (date, id), the units held are
    S_last - min(0, the lowest S along the way)."""
    signed = case((Transaction.type.in_(TXN_IN), Transaction.units),
                  (Transaction.type.in_(TXN_OUT), -Transaction.units), else_=0)
    holding = (Transaction.folio_id, Transaction.scheme_id)
    rows_q = (
        select(Transaction.firm_id.label("firm_id"), Transaction.folio_id.label("folio_id"),
               Transaction.scheme_id.label("scheme_id"), Transaction.date.label("date"), Transaction.id.label("id"),
               Transaction.nav.label("nav"), Transaction.type.label("type"), signed.label("units"),
               func.sum(signed).over(partition_by=holding, order_by=(Transaction.date, Transaction.id))
               .label("running"))
        .join(Folio, Folio.id == Transaction.folio_id)
        .where(Folio.held_via == "agent",
               or_(Transaction.rta_status.is_(None), Transaction.rta_status == "ok"),
               Transaction.type.not_in(NOT_COUNTED))
    )
    if firm_ids is not None:
        rows_q = rows_q.where(Transaction.firm_id.in_(firm_ids))
    r = rows_q.subquery()
    # the price build_book falls back on: the last purchase, SIP, sale or reinvestment with a NAV
    last_nav = func.array_agg(aggregate_order_by(r.c.nav, r.c.date.desc(), r.c.id.desc()), type_=ARRAY(Numeric)).filter(
        r.c.nav > 0, r.c.type.in_(("purchase", "sip", "redemption", "swp", "dividend_reinvest")))[1]
    held = (
        select(r.c.firm_id, r.c.scheme_id,
               (func.sum(r.c.units) - func.least(0, func.min(r.c.running))).label("units"), last_nav.label("last_nav"))
        .group_by(r.c.firm_id, r.c.folio_id, r.c.scheme_id)
    ).subquery()
    price = func.coalesce(Scheme.nav, held.c.last_nav, 0)
    rows = db.execute(
        select(held.c.firm_id, func.sum(held.c.units * price))
        .join(Scheme, Scheme.id == held.c.scheme_id)
        .where(held.c.units > Decimal("0.001"))
        .group_by(held.c.firm_id)
    ).all()
    return {fid: Decimal(v or 0) for fid, v in rows}


# ---------------------------------------------------------------- billing state per firm

def billing_state(sub: Subscription | None, plan: Plan | None, at: datetime | None = None) -> dict:
    """The firm's place in the business, as the billing overview counts it: bucket and MRR (paise)."""
    from .billing import plans as plan_svc
    from .billing import subscriptions as billing

    if not billing.is_billed(sub):
        return {"bucket": "unbilled", "mrr_paise": 0, "state": "full", "read_only": False}
    state = billing.access(sub, at)
    mrr = 0
    if state["read_only"]:
        bucket = "read_only"
    elif sub.status in ("active", "pending") and plan and not plan_svc.is_free(plan):
        bucket = "paying"
        mrr = plan_svc.monthly_equivalent(plan, sub.cycle)
    elif plan and plan_svc.is_free(plan) and sub.status == "active":
        bucket = "free"
    elif sub.status in ("trial", "created", "authenticated"):
        bucket = "trial"
    else:
        bucket = "warning"
    return {"bucket": bucket, "mrr_paise": mrr, "state": state["state"], "read_only": state["read_only"]}


# ---------------------------------------------------------------- the agent list

def agent_rows(db: Session, firm_ids: list[int] | None = None, with_aum: bool = True) -> list[dict]:
    """One row per firm, ordered by name, from grouped queries (a fixed number, not one per firm)."""
    fq = select(Firm).order_by(Firm.name, Firm.id)
    if firm_ids is not None:
        fq = fq.where(Firm.id.in_(firm_ids))
    firms = list(db.scalars(fq))
    ids = [f.id for f in firms]
    if not ids:
        return []

    def by_firm(q):
        return dict(db.execute(q.where(q.selected_columns[0].in_(ids)).group_by(q.selected_columns[0])).all())

    partners = {u.firm_id: u for u in db.scalars(
        select(User).where(User.firm_id.in_(ids), User.role == "partner")
        .order_by(User.firm_id, User.is_active.desc(), User.id).ext(distinct_on(User.firm_id)))}
    arns: dict[int, list[str]] = defaultdict(list)
    for fid, code in db.execute(select(Arn.firm_id, Arn.code).where(Arn.firm_id.in_(ids))
                                .order_by(Arn.firm_id, Arn.is_primary.desc(), Arn.id)):
        arns[fid].append(code)
    clients = by_firm(select(Client.firm_id, func.count()))
    logins = by_firm(select(User.firm_id, func.count()).where(User.role == "client"))
    team = by_firm(select(User.firm_id, func.count()).where(User.role.in_(OFFICE_ROLES), User.is_active.is_(True)))
    last_ingest = by_firm(select(RtaUpload.firm_id, func.max(RtaUpload.uploaded_at)))
    subs = {s.firm_id: (s, p) for s, p in db.execute(
        select(Subscription, Plan).join(Plan, Plan.id == Subscription.plan_id).where(Subscription.firm_id.in_(ids)))}
    reasons = dict(db.execute(select(FirmSuspension.firm_id, FirmSuspension.reason)
                              .where(FirmSuspension.firm_id.in_(ids), FirmSuspension.lifted_at.is_(None))
                              .order_by(FirmSuspension.firm_id, FirmSuspension.id.desc())
                              .ext(distinct_on(FirmSuspension.firm_id))).all())
    at = now()
    grants = set(db.scalars(select(SupportGrant.firm_id).where(
        SupportGrant.firm_id.in_(ids), SupportGrant.revoked_at.is_(None), SupportGrant.expires_at > at)))
    invites = invite_states(db, [p.id for p in partners.values()])
    applying = _signup_states(db, ids)
    aum = aum_by_firm(db, ids if firm_ids is not None else None) if with_aum else {}

    out = []
    for firm in firms:
        partner = partners.get(firm.id)
        sub, plan = subs.get(firm.id, (None, None))
        bill = billing_state(sub, plan, at)
        invite = invites.get(partner.id) if partner else None
        out.append({
            "id": firm.id, "name": firm.name, "slug": firm.slug, "is_active": firm.is_active,
            "status": firm_status(firm, applying.get(firm.id)),
            "suspended_reason": reasons.get(firm.id) if not firm.is_active else None,
            "brand_color": firm.brand_color, "has_logo": bool(firm.logo), "logo": firm.logo, "created_at": firm.created_at,
            "partner_id": partner.id if partner else None,
            "partner": partner.name if partner else None, "partner_email": partner.email if partner else None,
            "partner_invite": invite.status if invite else None,
            "last_login": partner.last_login if partner else None,
            "arns": arns.get(firm.id, []), "clients": clients.get(firm.id, 0), "investor_logins": logins.get(firm.id, 0),
            "team": team.get(firm.id, 0), "last_ingest_at": last_ingest.get(firm.id),
            "plan": plan.name if plan and bill["bucket"] != "unbilled" else None,
            "plan_code": plan.code if plan and bill["bucket"] != "unbilled" else None,
            "subscription_status": sub.status if sub else None, "bucket": bill["bucket"],
            "mrr": bill["mrr_paise"] / 100, "trial_ends_at": sub.trial_ends_at if sub else None,
            "closing": firm.closing_requested_at is not None, "delete_after": firm.delete_after,
            "support_open": firm.id in grants,
            **({"aum": money(aum.get(firm.id))} if with_aum else {}),
        })
    return out


def _signup_states(db: Session, firm_ids: list[int]) -> dict[int, str]:
    """{firm id: applying | pending_review | rejected} for firms that signed up and are not approved."""
    from . import signup

    return signup.signup_states(db, firm_ids)


def firm_status(firm: Firm, signup_state: str | None = None) -> str:
    """active | suspended | closing | applying | pending_review | rejected. `signup_state` is the firm's
    entry in signup.signup_states (None for a firm the owner added or whose signup was approved): a
    firm waiting for review or refused is off, but it was never suspended."""
    if firm.closing_requested_at is not None:
        return "closing"
    if signup_state in SIGNUP_STATES:
        return signup_state
    if not firm.is_active:
        return "suspended"
    return "active"


def signup_block(db: Session, firm: Firm) -> str | None:
    """Why the console may not suspend or switch on this firm (it signed itself up and is not approved), or None."""
    from . import signup

    return signup.blocks_reactivation(db, firm.id)


# ---------------------------------------------------------------- platform metrics

def metrics(db: Session) -> dict:
    rows = agent_rows(db)
    at = now()
    buckets = {"paying": 0, "trial": 0, "free": 0, "warning": 0, "read_only": 0, "unbilled": 0}
    for r in rows:
        buckets[r["bucket"]] += 1
    mrr = sum(r["mrr"] for r in rows)
    trials_ending = sum(1 for r in rows if r["bucket"] == "trial" and r["trial_ends_at"]
                        and r["trial_ends_at"] <= at + timedelta(days=7))
    return {
        "firms": len(rows),
        "active": sum(1 for r in rows if r["status"] == "active"),
        "suspended": sum(1 for r in rows if r["status"] == "suspended"),
        "closing": sum(1 for r in rows if r["status"] == "closing"),
        # signed up and not approved: neither active nor suspended
        "applying": sum(1 for r in rows if r["status"] == "applying"),
        "pending_review": sum(1 for r in rows if r["status"] == "pending_review"),
        "rejected": sum(1 for r in rows if r["status"] == "rejected"),
        "new_30d": sum(1 for r in rows if r["created_at"] and r["created_at"] >= at - timedelta(days=30)),
        "trials": buckets["trial"], "trials_ending_7d": trials_ending, "paying": buckets["paying"],
        "buckets": buckets, "mrr": round(mrr, 2), "arr": round(mrr * 12, 2),
        "aum": round(sum(r["aum"] for r in rows), 2),
        "clients": sum(r["clients"] for r in rows), "investor_logins": sum(r["investor_logins"] for r in rows),
        "support_open": sum(1 for r in rows if r["support_open"]),
        "agents": rows,
    }


# ---------------------------------------------------------------- suspension

def open_suspension(db: Session, firm_id: int) -> FirmSuspension | None:
    return db.scalar(select(FirmSuspension).where(FirmSuspension.firm_id == firm_id, FirmSuspension.lifted_at.is_(None))
                     .order_by(FirmSuspension.id.desc()).limit(1))


def sign_out_firm(db: Session, firm_id: int, reason: str = "firm_off") -> int:
    """End every open session of the firm's logins (support sessions included)."""
    impersonation.end_sessions(db, firm_id=firm_id, reason="revoked")
    res = db.execute(update(UserSession).where(UserSession.firm_id == firm_id, UserSession.revoked_at.is_(None))
                     .values(revoked_at=now(), revoked_reason=reason[:20]))
    return res.rowcount or 0


def suspend(db: Session, firm: Firm, by: User, reason: str) -> FirmSuspension:
    """Switch the firm off with a reason shown at sign-in. Everyone of the firm is signed out. Flushes."""
    reason = " ".join((reason or "").split())[:500]
    if len(reason) < 3:
        raise Refused(400, "Say why the firm is suspended; the firm sees it when they try to sign in")
    blocked = signup_block(db, firm)
    if blocked:
        raise Refused(409, "This firm signed itself up and has not been approved. Decide on it from Approvals.")
    row = open_suspension(db, firm.id)
    if row is None:
        row = FirmSuspension(firm_id=firm.id, reason=reason, suspended_by=by.id, suspended_at=now())
        db.add(row)
    else:
        row.reason = reason
    firm.is_active = False
    if firm.closing_requested_at is None:
        firm.status = "suspended"
    db.flush()
    sign_out_firm(db, firm.id)
    db.flush()
    return row


def reactivate(db: Session, firm: Firm, by: User) -> None:
    """Switch a suspended firm back on. Raises Refused (409) for a firm whose signup is not approved:
    only signup.approve opens it (ARN check, trial, the partner's login). Flushes."""
    blocked = signup_block(db, firm)
    if blocked:
        raise Refused(409, blocked)
    row = open_suspension(db, firm.id)
    if row is not None:
        row.lifted_at, row.lifted_by = now(), by.id
    firm.is_active = True
    if firm.status == "suspended":
        firm.status = "active"
    db.flush()


def suspension_reason(db: Session, firm_id: int) -> str | None:
    row = open_suspension(db, firm_id)
    return row.reason if row is not None else None


def sign_in_refusal(db: Session, firm: Firm | None) -> str:
    """What a login of a switched-off firm is told when it tries to sign in: the signup's own message
    for a firm still applying or refused, else the suspension's reason."""
    from . import signup

    applying = signup.sign_in_refusal(db, firm)
    if applying:
        return applying
    reason = suspension_reason(db, firm.id) if firm is not None else None
    if not reason:
        return DEFAULT_REFUSAL
    reason = reason.rstrip(". ")
    return f"This account is suspended: {reason}. Contact support."


# ---------------------------------------------------------------- logos

def logo_url(f: StoredFile) -> str:
    return LOGO_URL.format(id=f.id)


def logo_file_id(url: str | None) -> int | None:
    found = LOGO_PATH.match(url or "")
    return int(found.group(1)) if found else None


def decode_data_url(value: str) -> bytes:
    found = DATA_URL.match(value or "")
    if not found:
        raise filestore.FileRejected("The logo must be a PNG, JPEG or WebP image")
    try:
        return base64.b64decode(found.group(2), validate=True)
    except (binascii.Error, ValueError):
        raise filestore.FileRejected("The logo could not be read") from None


def store_logo(db: Session, firm: Firm, data: bytes, name: str | None, by: User | None) -> str:
    """Keep the logo as a file and point the firm at it; the old logo file is let go. Returns the URL.
    Raises filestore.FileRejected for a wrong type or size. Flushes."""
    saved = filestore.save_file(db, firm_id=firm.id, kind="logo", data=data, original_name=name or "logo",
                                source="upload" if by is not None else "system", created_by=by.id if by else None,
                                retention_until=None)
    drop_logo(db, firm, keep=saved.file.id)
    firm.logo = logo_url(saved.file)
    db.flush()
    return firm.logo


def drop_logo(db: Session, firm: Firm, keep: int | None = None) -> None:
    """Let the firm's current logo file go (soft delete), unless it is `keep`. Clears nothing else."""
    old = logo_file_id(firm.logo)
    if old is not None and old != keep:
        f = db.get(StoredFile, old)
        if f is not None and f.firm_id == firm.id and f.deleted_at is None:
            filestore.soft_delete(db, f)


def public_logo(db: Session, file_id: int) -> StoredFile | None:
    """A logo file that some live firm shows right now, else None (old and deleted logos are not served)."""
    f = db.get(StoredFile, file_id)
    if f is None or f.kind != "logo" or f.deleted_at is not None or f.purged_at is not None:
        return None
    shown = db.scalar(select(Firm.id).where(and_(Firm.id == f.firm_id, Firm.logo == logo_url(f))))
    return f if shown else None


def move_data_url_logos(db: Session) -> dict:
    """Move every logo still kept as a data: URL into file storage. Safe to run again. The caller commits."""
    moved, failed = 0, []
    for firm in db.scalars(select(Firm).where(Firm.logo.like("data:%"))):
        try:
            store_logo(db, firm, decode_data_url(firm.logo), f"{firm.slug or 'firm'}-logo", None)
            moved += 1
        except filestore.FileRejected as e:
            failed.append({"firm_id": firm.id, "error": str(e)})
    return {"moved": moved, "failed": failed}
