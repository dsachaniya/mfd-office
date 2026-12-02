"""Settings: firm profile and branding, ARNs, the team, investor logins.

Anyone in the office can read; only a partner can change anything here, except that staff may
invite investors, send their invites again, and switch investor logins off (and back on, when
staff switched them off). Nobody types a password for anyone else: new logins get an emailed
invite (app/services/auth_tokens.py) and a partner's Reset password signs the person out and emails
them a link. Password hashes never leave this module.
"""

import logging
import re
from collections import defaultdict
from datetime import date
from decimal import Decimal
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from ..deps import Db, Partner, Scope, get_client
from ..model_parts.auth_tokens import EmailToken, LoginSwitchOff
from ..model_parts.mail import MailOutbox
from ..models import Arn, Client, Firm, Folio, User
from ..services import auth_tokens, sessions
from ..services.billing.subscriptions import read_only_state
from ..services.portfolio import build_book
from ..services.rows import f

log = logging.getLogger(__name__)
router = APIRouter(prefix="/settings", tags=["settings"])

COLOUR = re.compile(r"^#[0-9a-fA-F]{6}$")
ARN_CODE = re.compile(r"^ARN-\d{1,8}$")
EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
EXPIRY_WARNING_DAYS = 90


def owner(user: Partner) -> User:
    if user.role != "partner":
        raise HTTPException(403, "Only a partner can change settings")
    return user


Owner = Annotated[User, Depends(owner)]


def clean(value: str | None, label: str, max_len: int, required: bool = False) -> str | None:
    value = (value or "").strip()
    if required and not value:
        raise HTTPException(400, f"{label} is needed")
    if len(value) > max_len:
        raise HTTPException(400, f"{label} is too long (at most {max_len} characters)")
    return value or None


def clean_email(value: str | None, label: str = "Email", required: bool = False) -> str | None:
    value = clean(value, label, 160, required)
    if value and not EMAIL.match(value):
        raise HTTPException(400, f"{label} does not look like an email address")
    return value.lower() if value else None


# ---------------------------------------------------------------- firm profile and branding

class FirmIn(BaseModel):
    name: str | None = None
    tagline: str | None = None
    contact_email: str | None = None
    phone: str | None = None
    address: str | None = None
    brand_color: str | None = None


def firm_row(firm: Firm) -> dict:
    return {"id": firm.id, "name": firm.name, "tagline": firm.tagline, "brand_color": firm.brand_color,
            "contact_email": firm.contact_email, "phone": firm.phone, "address": firm.address}


@router.get("/firm")
def read_firm(db: Db, user: Partner):
    return firm_row(db.get(Firm, user.firm_id))


@router.patch("/firm")
def update_firm(body: FirmIn, db: Db, user: Owner):
    data = body.model_dump(exclude_unset=True)
    values: dict = {}
    if "name" in data:
        values["name"] = clean(data["name"], "Firm name", 160, required=True)
    if "tagline" in data:
        values["tagline"] = clean(data["tagline"], "Tagline", 200)
    if "contact_email" in data:
        values["contact_email"] = clean_email(data["contact_email"], "Contact email")
    if "phone" in data:
        values["phone"] = clean(data["phone"], "Phone", 30)
        if values["phone"] and not re.fullmatch(r"[0-9+\-() ]{6,30}", values["phone"]):
            raise HTTPException(400, "Phone can have digits, spaces, + - ( ) only")
    if "address" in data:
        values["address"] = clean(data["address"], "Address", 1000)
    if "brand_color" in data:
        colour = (data["brand_color"] or "").strip()
        if not COLOUR.match(colour):
            raise HTTPException(400, "Brand colour must be a hex colour like #0f766e")
        values["brand_color"] = colour.lower()
    firm = db.get(Firm, user.firm_id)
    for key, value in values.items():
        setattr(firm, key, value)
    db.commit()
    return firm_row(firm)


# ---------------------------------------------------------------- ARNs

class ArnIn(BaseModel):
    code: str | None = None
    holder_name: str | None = None
    euin: str | None = None
    valid_till: date | None = None
    is_primary: bool | None = None


def get_arn(db, user: User, arn_id: int) -> Arn:
    arn = db.get(Arn, arn_id)
    if not arn or arn.firm_id != user.firm_id:
        raise HTTPException(404, "ARN not found")
    return arn


def firm_arns(db, firm_id: int) -> list[Arn]:
    return list(db.scalars(select(Arn).where(Arn.firm_id == firm_id).order_by(Arn.is_primary.desc(), Arn.code)))


def arn_values(data: dict) -> dict:
    values: dict = {}
    if "code" in data:
        code = (data["code"] or "").strip().upper()
        if not ARN_CODE.match(code):
            raise HTTPException(400, "ARN code looks like ARN-12345")
        values["code"] = code
    if "holder_name" in data:
        values["holder_name"] = clean(data["holder_name"], "Holder name", 160, required=True)
    if "euin" in data:
        euin = clean(data["euin"], "EUIN", 20)
        if euin and not re.fullmatch(r"E\d{3,9}", euin.upper()):
            raise HTTPException(400, "EUIN looks like E123456")
        values["euin"] = euin.upper() if euin else None
    if "valid_till" in data:
        values["valid_till"] = data["valid_till"]
    return values


def save_arn(db) -> None:
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(400, "This firm already has an ARN with that code") from None


@router.get("/arns")
def arn_report(db: Db, user: Partner):
    """Every ARN with its clients and AUM, and the firm's consolidated total.
    AUM follows the folio's ARN, the client count the client's own ARN."""
    today = date.today()
    arns = firm_arns(db, user.firm_id)
    clients = dict(db.execute(
        select(Client.arn_id, func.count()).where(Client.firm_id == user.firm_id).group_by(Client.arn_id)
    ).all())
    folios = dict(db.execute(
        select(Folio.arn_id, func.count()).join(Client, Client.id == Folio.client_id)
        .where(Client.firm_id == user.firm_id).group_by(Folio.arn_id)
    ).all())
    # one pass over the firm's holdings, split by the folio's ARN
    book = build_book(db, Scope(user.firm_id, None, None))
    aum: dict[int | None, Decimal] = defaultdict(Decimal)
    cost: dict[int | None, Decimal] = defaultdict(Decimal)
    investors: dict[int | None, set[int]] = defaultdict(set)
    for h in book.open:
        key = book.folios[h.folio_id].arn_id
        aum[key] += h.value
        cost[key] += h.cost
        investors[key].add(h.client_id)
    rows = []
    for a in arns:
        days = (a.valid_till - today).days if a.valid_till else None
        rows.append({
            "id": a.id, "code": a.code, "holder_name": a.holder_name, "euin": a.euin, "valid_till": a.valid_till,
            "is_primary": a.is_primary, "days_left": days,
            "expiry": None if days is None else "expired" if days < 0 else "expiring" if days <= EXPIRY_WARNING_DAYS else "ok",
            "clients": clients.get(a.id, 0), "folios": folios.get(a.id, 0), "investors": len(investors[a.id]),
            "aum": f(aum[a.id]), "cost": f(cost[a.id]),
        })
    total_aum = sum(aum.values(), Decimal(0))
    return {
        "rows": rows,
        "unassigned": {"clients": clients.get(None, 0), "folios": folios.get(None, 0), "aum": f(aum[None]), "cost": f(cost[None])},
        "total": {"arns": len(arns), "clients": sum(clients.values()), "folios": sum(folios.values()),
                  "aum": f(total_aum), "cost": f(sum(cost.values(), Decimal(0)))},
    }


@router.post("/arns", status_code=201)
def add_arn(body: ArnIn, db: Db, user: Owner):
    data = body.model_dump()
    values = arn_values({k: data[k] for k in ("code", "holder_name", "euin", "valid_till")})
    existing = firm_arns(db, user.firm_id)
    primary = bool(body.is_primary) or not existing  # the first ARN is the primary one
    if primary:
        for other in existing:
            other.is_primary = False
    arn = Arn(firm_id=user.firm_id, is_primary=primary, **values)
    db.add(arn)
    save_arn(db)
    return {"id": arn.id}


@router.patch("/arns/{arn_id}")
def update_arn(arn_id: int, body: ArnIn, db: Db, user: Owner):
    arn = get_arn(db, user, arn_id)
    data = body.model_dump(exclude_unset=True)
    for key, value in arn_values(data).items():
        setattr(arn, key, value)
    if data.get("is_primary") is True and not arn.is_primary:
        for other in firm_arns(db, user.firm_id):
            other.is_primary = other.id == arn.id
    elif data.get("is_primary") is False and arn.is_primary:
        db.rollback()
        raise HTTPException(400, "One ARN has to be the primary one. Make another ARN primary instead")
    save_arn(db)
    return {"id": arn.id}


@router.delete("/arns/{arn_id}", status_code=204)
def delete_arn(arn_id: int, db: Db, user: Owner):
    """Clients, folios and brokerage rows under this ARN are kept; their ARN becomes empty."""
    arn = get_arn(db, user, arn_id)
    others = [a for a in firm_arns(db, user.firm_id) if a.id != arn.id]
    if not others:
        raise HTTPException(400, "This is the firm's only ARN and cannot be deleted")
    if arn.is_primary:
        others[0].is_primary = True
    db.delete(arn)
    db.commit()


# ---------------------------------------------------------------- team

class TeamIn(BaseModel):
    name: str | None = None
    email: str | None = None
    role: str | None = None


class TeamPatch(BaseModel):
    name: str | None = None
    role: str | None = None
    is_active: bool | None = None


def user_row(u: User, me: User | None = None, invite: auth_tokens.InviteState | None = None,
             switch: LoginSwitchOff | None = None, used_link: bool = False) -> dict:
    """A login for the settings pages. `invite`: "invited" while an invite link is open, "expired"
    once it ran out, None when the person has a password of their own."""
    return {"id": u.id, "name": u.name, "email": u.email, "role": u.role, "is_active": u.is_active,
            "last_login": u.last_login, "is_me": bool(me and me.id == u.id),
            "email_verified": u.email_verified_at is not None,
            "invite": invite.status if invite else None,
            "invite_sent_at": invite.sent_at if invite and invite.status else None,
            "invite_expires_at": invite.expires_at if invite and invite.status else None,
            "invite_email_status": invite.email_status if invite else None,
            "switched_off_by": (switch.by_role if switch and not u.is_active else None),
            # an invite can go (again) until the person has signed in or chosen a password from a link
            "can_invite": u.is_active and u.last_login is None and not used_link}


def rows_for(db, users: list[User], me: User) -> list[dict]:
    ids = [u.id for u in users]
    invites = auth_tokens.invite_states(db, ids)
    switches = auth_tokens.switched_off_by(db, ids)
    used = auth_tokens.used_a_password_link(db, ids)
    return [user_row(u, me, invites.get(u.id), switches.get(u.id), u.id in used) for u in users]


def get_member(db, user: User, user_id: int, client_login: bool = False) -> User:
    u = db.get(User, user_id)
    if not u or u.firm_id != user.firm_id or (u.role == "client") != client_login:
        raise HTTPException(404, "Login not found")
    return u


def other_active_partners(db, firm_id: int, except_id: int) -> int:
    return db.scalar(
        select(func.count()).select_from(User)
        .where(User.firm_id == firm_id, User.role == "partner", User.is_active.is_(True), User.id != except_id)
    ) or 0


def audit(db, request: Request, action: str, target: User, after: dict | None = None) -> None:
    """An explicit audit event for an invite or reset; never fails the request."""
    try:
        from .. import audit as audit_log

        with db.begin_nested():
            audit_log.record(db, request, action, "user", target.id, None, after, firm_id=target.firm_id)
    except Exception:
        log.exception("Could not record audit event %s", action)


def email_result(db, row: EmailToken) -> dict:
    """How the emailed link fared when it was queued: "queued", or "suppressed" / "failed" with why."""
    out = db.get(MailOutbox, row.outbox_id) if row.outbox_id else None
    if out is None:
        return {"email_status": "failed", "email_note": "That email address cannot take mail. Check it and send again."}
    return {"email_status": out.status, "email_note": out.error}


def invite(db, request: Request, login: User, by: User) -> dict:
    """Send (or send again) an invite to a login whose person has not chosen a password yet."""
    if auth_tokens.has_set_password(db, login):
        raise HTTPException(400, f"{login.name} already has a password. Use Reset password to send them a link to choose a new one.")
    if not login.is_active:
        raise HTTPException(400, "Switch this login on before inviting them.")
    if auth_tokens.too_soon(db, login.id, "invite"):
        raise HTTPException(429, "An invite went to this person a moment ago. Wait a minute before sending another.")
    row = auth_tokens.create_invite(db, login, by)
    audit(db, request, "user.invite", login, {"email": login.email, "expires_at": row.expires_at})
    db.commit()
    return {"ok": True, "expires_at": row.expires_at, **email_result(db, row)}


def reset_by_partner(db, request: Request, login: User, by: User) -> dict:
    """A partner resets someone's password: they are signed out everywhere, the old password stops
    working, and they get a link to choose a new one. Nobody types a password for them."""
    if login.id == by.id:
        raise HTTPException(400, "Change your own password from My password.")
    if not login.is_active:
        raise HTTPException(400, "Switch this login on before resetting its password.")
    if auth_tokens.too_soon(db, login.id, "reset"):
        raise HTTPException(429, "A reset link went to this person a moment ago. Wait a minute before sending another.")
    login.password_hash = auth_tokens.unusable_password_hash()
    n = sessions.end_all(db, login, "reset")  # their open sessions end with the old password
    # and so does anything asked for with it: an email change waiting to be confirmed would
    # otherwise let whoever knew the old password move the login after the reset
    auth_tokens.revoke_open(db, login.id, ("change_email", "verify", "invite"))
    row = auth_tokens.send_reset(db, login, by=by)  # cancels any older reset link itself
    audit(db, request, "user.password_reset", login, {"sessions_ended": n, "link_sent_to": login.email})
    db.commit()
    return {"ok": True, "signed_out": n, **email_result(db, row)}


@router.get("/team")
def team(db: Db, user: Owner):
    rows = list(db.scalars(select(User).where(User.firm_id == user.firm_id, User.role.in_(("partner", "staff"))).order_by(User.role, User.name)))
    return rows_for(db, rows, user)


@router.post("/team", status_code=201)
def add_member(body: TeamIn, request: Request, db: Db, user: Owner):
    """A new partner or staff login, by invite: they choose their own password from the email."""
    if body.role not in ("partner", "staff"):
        raise HTTPException(400, "Role must be partner or staff")
    member = User(
        firm_id=user.firm_id, name=clean(body.name, "Name", 160, required=True),
        email=clean_email(body.email, required=True), role=body.role, password_hash=auth_tokens.unusable_password_hash(),
    )
    db.add(member)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        raise HTTPException(400, "That email already has a login") from None
    row = auth_tokens.create_invite(db, member, user)
    audit(db, request, "user.invite", member, {"email": member.email, "role": member.role, "expires_at": row.expires_at})
    db.commit()
    return {**rows_for(db, [member], user)[0], **email_result(db, row)}


@router.post("/team/{user_id}/invite")
def invite_member(user_id: int, request: Request, db: Db, user: Owner):
    return invite(db, request, get_member(db, user, user_id), user)


def only_switch_off(db, user: User, allowed: bool) -> None:
    """A read-only firm (app/middleware/plan_state.py lets these PATCHes through so it can shrink to fit a
    plan) may switch logins off, and change nothing else about them."""
    if not allowed and read_only_state(db, user.firm_id) is not None:
        raise HTTPException(423, "The account is read-only, so logins can only be switched off for now. "
                                 "Choose a plan in Billing to change them again.",
                            headers={"X-Billing-State": "read_only"})


@router.patch("/team/{user_id}")
def update_member(user_id: int, body: TeamPatch, db: Db, user: Owner):
    member = get_member(db, user, user_id)
    data = body.model_dump(exclude_unset=True)
    changes = {k for k, v in data.items() if v is not None and v != getattr(member, k)}
    only_switch_off(db, user, changes <= ({"is_active"} if data.get("is_active") is False else set()))
    role = data.get("role") or member.role
    active = member.is_active if data.get("is_active") is None else data["is_active"]
    if role not in ("partner", "staff"):
        raise HTTPException(400, "Role must be partner or staff")
    losing_partner = member.role == "partner" and member.is_active and (role != "partner" or not active)
    if losing_partner and member.id == user.id:
        raise HTTPException(400, "You cannot deactivate yourself or change your own role")
    if losing_partner and not other_active_partners(db, user.firm_id, member.id):
        raise HTTPException(400, "The firm needs at least one active partner")
    if data.get("name") is not None:
        member.name = clean(data["name"], "Name", 160, required=True)
    if active != member.is_active:
        auth_tokens.record_switch(db, member, active, user)
    member.role, member.is_active = role, active
    db.commit()
    return rows_for(db, [member], user)[0]


@router.post("/team/{user_id}/password")
def reset_member_password(user_id: int, request: Request, db: Db, user: Owner):
    return reset_by_partner(db, request, get_member(db, user, user_id), user)


# ---------------------------------------------------------------- investor logins

class ActiveIn(BaseModel):
    is_active: bool


class InvestorInviteIn(BaseModel):
    client_id: int
    email: str | None = None  # the client's own email when left out


@router.get("/investor-logins")
def investor_logins(db: Db, user: Partner):
    found = db.execute(
        select(User, Client.name).join(Client, Client.id == User.client_id)
        .where(User.firm_id == user.firm_id, User.role == "client").order_by(Client.name)
    ).all()
    rows = rows_for(db, [u for u, _ in found], user)
    out = []
    for row, (u, client) in zip(rows, found, strict=True):
        can_switch_on = user.role == "partner" or row["switched_off_by"] == "staff"
        out.append({**row, "is_me": False, "client_id": u.client_id, "client": client,
                    "can_reactivate": (not u.is_active) and can_switch_on})
    return out


@router.get("/investor-logins/candidates")
def investor_login_candidates(db: Db, user: Partner):
    """The firm's clients with no login yet, for Send invite."""
    has_login = select(User.client_id).where(User.firm_id == user.firm_id, User.client_id.is_not(None))
    rows = db.execute(
        select(Client.id, Client.name, Client.email).where(Client.firm_id == user.firm_id, Client.id.not_in(has_login))
        .order_by(Client.name)
    ).all()
    return [{"client_id": cid, "name": name, "email": email} for cid, name, email in rows]


@router.post("/investor-logins", status_code=201)
def invite_investor(body: InvestorInviteIn, request: Request, db: Db, user: Owner):
    """A client's own login, by invite. Partners only: staff get a 403."""
    client = get_client(db, user, body.client_id)
    if db.scalar(select(func.count()).select_from(User).where(User.client_id == client.id)):
        raise HTTPException(409, f"{client.name} already has a login. Use Resend invite or Reset password on it.")
    email = clean_email(body.email if body.email is not None else client.email, required=True)
    login = User(firm_id=user.firm_id, email=email, name=client.name, role="client", client_id=client.id,
                 password_hash=auth_tokens.unusable_password_hash())
    db.add(login)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "That email already has a login") from None
    row = auth_tokens.create_invite(db, login, user)
    audit(db, request, "user.invite", login, {"email": email, "client_id": client.id, "expires_at": row.expires_at})
    db.commit()
    made = rows_for(db, [login], user)[0]
    return {**made, "is_me": False, "client_id": client.id, "client": client.name, "can_reactivate": False, **email_result(db, row)}


@router.post("/investor-logins/{user_id}/invite")
def resend_investor_invite(user_id: int, request: Request, db: Db, user: Owner):
    return invite(db, request, get_member(db, user, user_id, client_login=True), user)


@router.patch("/investor-logins/{user_id}")
def set_investor_active(user_id: int, body: ActiveIn, db: Db, user: Partner):
    """Partners and staff can switch an investor login off; staff can switch one back on only when
    staff switched it off."""
    login = get_member(db, user, user_id, client_login=True)
    only_switch_off(db, user, body.is_active is False or body.is_active == login.is_active)
    if body.is_active and not login.is_active and user.role != "partner" and not auth_tokens.staff_may_switch_on(db, login):
        raise HTTPException(403, "A partner switched this login off, so only a partner can switch it back on.")
    if body.is_active != login.is_active:
        auth_tokens.record_switch(db, login, body.is_active, user)
    login.is_active = body.is_active
    db.commit()
    row = rows_for(db, [login], user)[0]
    return {**row, "is_me": False, "can_reactivate": (not login.is_active) and (user.role == "partner" or row["switched_off_by"] == "staff")}


@router.post("/investor-logins/{user_id}/password")
def reset_investor_password(user_id: int, request: Request, db: Db, user: Owner):
    return reset_by_partner(db, request, get_member(db, user, user_id, client_login=True), user)
