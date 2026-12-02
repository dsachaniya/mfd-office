"""Platform owner: the agents (firms) on the platform. Also white-label branding.

- /admin/*   only the platform owner (role "owner", no firm)
    GET    /admin/agents                     the list (grouped SQL, no portfolio maths per firm)
    POST   /admin/agents                     a new agent: firm, first ARN, partner login by invite
    GET    /admin/agents/{id}                detail: profile, ARNs, plan, usage, ingest, jobs, audit, team, support
    PATCH  /admin/agents/{id}                name, link name, colour, partner email (is_active kept for old callers)
    POST   /admin/agents/{id}/suspend        switch off with a reason shown at sign-in
    POST   /admin/agents/{id}/reactivate
    POST   /admin/agents/{id}/invite         email the partner's invite again
    POST   /admin/agents/{id}/reset-2fa      clear a login's two-step set-up (audited)
    POST   /admin/agents/{id}/closure        start the firm's closure (data lifecycle); DELETE cancels it
    POST   /admin/agents/{id}/impersonate    open a support session (needs the firm's grant)
    GET    /admin/metrics                    firms, trials, MRR, AUM tracked
    POST   /admin/logos/move                 move logos still kept as data: URLs into file storage
- /branding  a firm's partner sets its logo (kept as a file) and its sign-in link
- /public/brand/{slug}  what the branded sign-in page shows before anyone signs in
- /public/logos/{id}    a firm's current logo, no sign-in needed
Billing plans are managed at /billing/admin/plans (routers/billing.py).
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, File, HTTPException, Request, Response, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from .. import audit
from ..deps import CurrentUser, Db, Partner, require_recent_mfa
from ..integrations import filestore
from ..integrations.storage import NotStored, get_storage
from ..model_parts.audit import AuditEvent
from ..model_parts.jobs import Job
from ..model_parts.sessions import UserMfa, UserSession
from ..model_parts.support_access import SupportSession
from ..models import Arn, Firm, RtaUpload, User
from ..security import set_session_cookie
from ..services import access, agent_admin, auth_tokens, impersonation, totp
from ..services import sessions as session_service

router = APIRouter(tags=["admin"])

SLUG = re.compile(r"^[a-z0-9](?:[a-z0-9-]{1,38}[a-z0-9])$")
RESERVED = {"admin", "api", "login", "my", "p", "dashboard", "settings", "www", "app"}
EMAIL = r"^[^@\s]+@[^@\s]+\.[^@\s]+$"
COLOUR = r"^#[0-9a-fA-F]{6}$"
MAX_LOGO_CHARS = 400_000  # a data: URL of about 300 KB of image


def owner(user: CurrentUser) -> User:
    if user.role != "owner":
        raise HTTPException(403, "Only the platform owner can do this")
    return user


Owner = Annotated[User, Depends(owner)]


def recent_owner(user: Annotated[User, Depends(require_recent_mfa())]) -> User:
    """The owner, having confirmed two-step verification lately (when they use it)."""
    return owner(user)


RecentOwner = Annotated[User, Depends(recent_owner)]


def clean_slug(value: str) -> str:
    slug = value.strip().lower()
    if not SLUG.match(slug) or slug in RESERVED:
        raise HTTPException(400, "Use 3 to 40 lowercase letters, digits or hyphens for the link name")
    return slug


class AgentIn(BaseModel):
    firm_name: str = Field(min_length=2, max_length=160)
    slug: str
    arn_code: str = Field(pattern=r"^ARN-\d{1,7}$")
    partner_name: str = Field(min_length=2, max_length=160)
    partner_email: str = Field(pattern=EMAIL, max_length=200)
    brand_color: str = Field(default="#0f766e", pattern=COLOUR)


class AgentPatch(BaseModel):
    name: str | None = Field(default=None, min_length=2, max_length=160)
    slug: str | None = None
    brand_color: str | None = Field(default=None, pattern=COLOUR)
    partner_email: str | None = Field(default=None, pattern=EMAIL, max_length=200)
    is_active: bool | None = None  # older callers; prefer /suspend (with a reason) and /reactivate


class SuspendIn(BaseModel):
    reason: str = Field(min_length=3, max_length=500)


class UserPick(BaseModel):
    user_id: int | None = None  # the firm's first partner when left out


class CloseIn(BaseModel):
    firm_name: str = Field(min_length=1, max_length=200)


class ImpersonateIn(BaseModel):
    user_id: int | None = None
    write: bool = False
    reason: str = Field(min_length=3, max_length=300)


class Branding(BaseModel):
    slug: str | None = None
    logo: str | None = Field(default=None, max_length=MAX_LOGO_CHARS + 100)  # data: URL, or "" to remove


def _free_slug(db, value: str, firm_id: int | None) -> str:
    """A clean link name no other firm uses, else 400 or 409. Checked before anything is changed, so a
    later flush (autoflush included) cannot trip over the unique index."""
    slug = clean_slug(value)
    taken = select(Firm.id).where(Firm.slug == slug)
    if firm_id is not None:
        taken = taken.where(Firm.id != firm_id)
    if db.scalar(taken.limit(1)) is not None:
        raise HTTPException(409, "That link name is already in use; choose another")
    return slug


def _firm(db, firm_id: int) -> Firm:
    firm = db.get(Firm, firm_id)
    if firm is None:
        raise HTTPException(404, "Agent not found")
    return firm


def _row(db, firm: Firm) -> dict:
    return agent_admin.agent_rows(db, [firm.id])[0]


def _partner(db, firm: Firm) -> User | None:
    return db.scalar(select(User).where(User.firm_id == firm.id, User.role == "partner")
                     .order_by(User.is_active.desc(), User.id).limit(1))


def _firm_login(db, firm: Firm, user_id: int | None) -> User:
    target = db.get(User, user_id) if user_id is not None else _partner(db, firm)
    if target is None or target.firm_id != firm.id:
        raise HTTPException(404, "Login not found in this firm")
    return target


# ---------------------------------------------------------------- the list and the numbers

@router.get("/admin/agents")
def list_agents(db: Db, user: Owner):
    return agent_admin.agent_rows(db)


@router.get("/admin/metrics")
def platform_metrics(db: Db, user: Owner):
    out = agent_admin.metrics(db)
    out.pop("agents")
    return out


@router.post("/admin/agents", status_code=201)
def create_agent(body: AgentIn, request: Request, db: Db, user: Owner):
    """A new agent: the firm, its first ARN and the partner's login, who gets an invite to choose a password."""
    email = body.partner_email.strip().lower()
    firm = Firm(name=body.firm_name.strip(), slug=_free_slug(db, body.slug, None), brand_color=body.brand_color, contact_email=email)
    db.add(firm)
    try:
        db.flush()
        db.add(Arn(firm_id=firm.id, code=body.arn_code, holder_name=firm.name, is_primary=True))
        partner = User(firm_id=firm.id, email=email, name=body.partner_name.strip(), role="partner",
                       password_hash=auth_tokens.unusable_password_hash())
        db.add(partner)
        db.flush()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "That link name or email is already in use") from None
    auth_tokens.create_invite(db, partner, user)
    audit.record(db, request, "firm.create", "firm", firm.id,
                 after={"name": firm.name, "slug": firm.slug, "arn": body.arn_code, "partner_email": email},
                 user=user, firm_id=firm.id)
    db.commit()
    return _row(db, firm)


# ---------------------------------------------------------------- one agent

@router.get("/admin/agents/{firm_id}")
def agent_detail(firm_id: int, db: Db, user: Owner):
    from ..model_parts.billing import Plan
    from ..services import data_erasure
    from ..services.billing import limits
    from ..services.billing import plans as plan_svc
    from ..services.billing import subscriptions as billing

    firm = _firm(db, firm_id)
    if impersonation.sweep(db, firm.id):  # support visits that ended by sign-out or running out
        db.commit()
    row = _row(db, firm)
    sub = billing.subscription_of(db, firm.id)
    team = list(db.scalars(select(User).where(User.firm_id == firm.id, User.role.in_(access.OFFICE_ROLES))
                           .order_by(User.role, User.id)))
    invites = auth_tokens.invite_states(db, [u.id for u in team])
    two_step = set(db.scalars(select(UserMfa.user_id).where(UserMfa.user_id.in_([u.id for u in team]),
                                                             UserMfa.enabled_at.is_not(None)))) if team else set()
    uploads = list(db.scalars(select(RtaUpload).where(RtaUpload.firm_id == firm.id)
                              .order_by(RtaUpload.uploaded_at.desc()).limit(5)))
    failed = list(db.scalars(select(Job).where(Job.firm_id == firm.id, Job.status.in_(("failed", "dead")))
                             .order_by(Job.updated_at.desc()).limit(10)))
    events = list(db.scalars(select(AuditEvent).where(AuditEvent.firm_id == firm.id)
                             .order_by(AuditEvent.at.desc(), AuditEvent.id.desc()).limit(20)))
    suspension = agent_admin.open_suspension(db, firm.id)
    grant = impersonation.open_grant(db, firm.id)
    support = list(db.scalars(select(SupportSession).where(SupportSession.firm_id == firm.id)
                              .order_by(SupportSession.started_at.desc()).limit(10)))
    names = impersonation.user_names(db, {e.actor_user_id for e in events} | {e.impersonator_user_id for e in events}
                                     | {s.impersonator_id for s in support} | {s.target_user_id for s in support}
                                     | ({grant.granted_by} if grant else set())
                                     | ({suspension.suspended_by} if suspension else set()))
    plan = db.get(Plan, sub.plan_id) if sub is not None and billing.is_billed(sub) else None
    return {
        **row,
        "profile": {"tagline": firm.tagline, "contact_email": firm.contact_email, "phone": firm.phone, "address": firm.address},
        "arn_list": [{"id": a.id, "code": a.code, "holder_name": a.holder_name, "euin": a.euin, "valid_till": a.valid_till,
                      "is_primary": a.is_primary} for a in db.scalars(select(Arn).where(Arn.firm_id == firm.id)
                                                                      .order_by(Arn.is_primary.desc(), Arn.id))],
        "subscription": billing.subscription_json(db, sub),
        "access": billing.firm_access(db, firm.id),
        "plan_detail": plan_svc.plan_json(plan, admin=True) if plan else None,
        "usage": limits.room(db, firm.id),
        "last_ingest": [{"id": u.id, "rta": u.rta, "file_type": u.file_type, "filename": u.filename, "source": u.source,
                         "uploaded_at": u.uploaded_at, "status": u.status, "total_rows": u.total_rows,
                         "imported": u.imported, "errors": u.errors} for u in uploads],
        "uploads_30d": db.scalar(select(func.count()).select_from(RtaUpload).where(
            RtaUpload.firm_id == firm.id, RtaUpload.uploaded_at >= datetime.now(UTC) - timedelta(days=30))) or 0,
        "failed_jobs": [{"id": j.id, "kind": j.kind, "status": j.status, "attempts": j.attempts,
                         "last_error": (j.last_error or "")[:300] or None, "updated_at": j.updated_at} for j in failed],
        "audit": [{"id": e.id, "at": e.at, "action": e.action, "actor": names.get(e.actor_user_id) if e.actor_user_id else None,
                   "actor_role": e.actor_role, "impersonator": names.get(e.impersonator_user_id) if e.impersonator_user_id else None,
                   "status_code": e.status_code, "note": e.note, "entity": e.entity, "entity_id": e.entity_id} for e in events],
        "team_logins": [{
            "id": u.id, "name": u.name, "email": u.email, "role": u.role, "is_active": u.is_active, "last_login": u.last_login,
            "two_step": u.id in two_step, "invite": invites[u.id].status if u.id in invites else None,
        } for u in team],
        "suspension": suspension and {"reason": suspension.reason, "at": suspension.suspended_at,
                                      "by": names.get(suspension.suspended_by)},
        "closure": data_erasure.closure_state(firm),
        "support": {
            "grant": impersonation.grant_json(grant, names),
            "sessions": [impersonation.session_json(s, names) for s in support],
            "session_minutes": impersonation.support_settings.session_minutes,
        },
    }


@router.patch("/admin/agents/{firm_id}")
def update_agent(firm_id: int, body: AgentPatch, request: Request, db: Db, user: Owner):
    firm = _firm(db, firm_id)
    partner = _partner(db, firm)
    before = {**audit.snapshot(firm, "name", "slug", "brand_color", "is_active"), "partner_email": partner.email if partner else None}
    slug = _free_slug(db, body.slug, firm.id) if body.slug is not None and body.slug.strip().lower() != firm.slug else None
    email = body.partner_email.strip().lower() if body.partner_email is not None else None
    if email is not None and partner is None:
        raise HTTPException(409, "This agent has no partner login")
    if email is not None and email != partner.email and db.scalar(
            select(User.id).where(func.lower(User.email) == email, User.id != partner.id)):
        raise HTTPException(409, "That email is already used by another login")
    try:
        email_note = _apply_patch(db, firm, partner, body, slug, email, user)
        after = {**audit.snapshot(firm, "name", "slug", "brand_color", "is_active"),
                 "partner_email": partner.email if partner else None}
        audit.record(db, request, "firm.update", "firm", firm.id, before, after, user=user, firm_id=firm.id)
        db.commit()
    except agent_admin.Refused as e:
        db.rollback()
        raise HTTPException(e.status, e.message) from None
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "That link name or email is already in use") from None
    return {**_row(db, firm), "partner_email_change": email_note}


def _apply_patch(db, firm: Firm, partner: User | None, body: AgentPatch, slug: str | None, email: str | None,
                 user: User) -> str | None:
    """The changes of PATCH /admin/agents/{id}, already checked. Returns how a new partner email went."""
    if body.name is not None:
        firm.name = body.name.strip()
    if slug is not None:
        firm.slug = slug
    if body.brand_color is not None:
        firm.brand_color = body.brand_color
    email_note = None
    if email is not None and partner is not None:
        if email != partner.email:
            if auth_tokens.has_set_password(db, partner):
                # a login in use moves only once the new address proves it is theirs
                auth_tokens.send_email_change(db, partner, email)
                email_note = "confirm"
            else:
                if (firm.contact_email or "").lower() == partner.email:
                    firm.contact_email = email
                partner.email, partner.email_verified_at = email, None
                db.flush()
                auth_tokens.create_invite(db, partner, user)
                email_note = "invited"
    if body.is_active is not None and body.is_active != firm.is_active:
        if body.is_active:
            agent_admin.reactivate(db, firm, user)
        else:
            agent_admin.suspend(db, firm, user, "Switched off by the platform")
    return email_note


@router.post("/admin/agents/{firm_id}/suspend")
def suspend_agent(firm_id: int, body: SuspendIn, request: Request, db: Db, user: Owner):
    firm = _firm(db, firm_id)
    try:
        row = agent_admin.suspend(db, firm, user, body.reason)
    except agent_admin.Refused as e:
        db.rollback()
        raise HTTPException(e.status, e.message) from None
    audit.record(db, request, "firm.suspend", "firm", firm.id, after={"reason": row.reason}, user=user, firm_id=firm.id)
    db.commit()
    return _row(db, firm)


@router.post("/admin/agents/{firm_id}/reactivate")
def reactivate_agent(firm_id: int, request: Request, db: Db, user: Owner):
    firm = _firm(db, firm_id)
    reason = agent_admin.suspension_reason(db, firm.id)
    try:
        agent_admin.reactivate(db, firm, user)
    except agent_admin.Refused as e:
        db.rollback()
        raise HTTPException(e.status, e.message) from None
    audit.record(db, request, "firm.reactivate", "firm", firm.id, before={"reason": reason}, user=user, firm_id=firm.id)
    db.commit()
    return _row(db, firm)


@router.post("/admin/agents/{firm_id}/invite")
def resend_invite(firm_id: int, body: UserPick, request: Request, db: Db, user: Owner):
    """Email a login of the firm (the partner by default) its invite again; the older link stops working."""
    firm = _firm(db, firm_id)
    target = _firm_login(db, firm, body.user_id)
    if target.role not in access.OFFICE_ROLES:
        raise HTTPException(400, "Invite investors from the firm's own client pages")
    if auth_tokens.has_set_password(db, target):
        raise HTTPException(409, "This login is already in use. They can reset their password from the sign-in page.")
    if auth_tokens.too_soon(db, target.id, "invite"):
        raise HTTPException(429, "An invite went to this address a moment ago. Wait a minute before sending another.")
    row = auth_tokens.create_invite(db, target, user)
    audit.record(db, request, "user.invite.resend", "user", target.id, after={"email": target.email}, user=user, firm_id=firm.id)
    db.commit()
    return {"ok": True, "email": target.email, "expires_at": row.expires_at, "queued": row.outbox_id is not None}


@router.post("/admin/agents/{firm_id}/reset-2fa")
def reset_two_step(firm_id: int, body: UserPick, request: Request, db: Db, user: RecentOwner):
    """Clear a login's two-step set-up (a lost phone). Their sessions end; at the next sign-in they set
    it up again if their role needs it."""
    firm = _firm(db, firm_id)
    target = _firm_login(db, firm, body.user_id)
    had = totp.remove(db, target.id)
    ended = session_service.end_all(db, target, "reset")
    audit.record(db, request, "auth.mfa.reset", "user", target.id, {"two_step": had},
                 {"two_step": False, "sessions_ended": ended}, user=user, firm_id=firm.id)
    db.commit()
    return {"ok": True, "had_two_step": had, "signed_out": ended}


@router.post("/admin/agents/{firm_id}/closure")
def start_closure(firm_id: int, body: CloseIn, request: Request, db: Db, user: RecentOwner):
    """Start the firm's closure: read-only for the grace period, then deleted for good (data lifecycle)."""
    from ..services import data_erasure

    firm = _firm(db, firm_id)
    if " ".join(body.firm_name.split()).casefold() != " ".join(firm.name.split()).casefold():
        raise HTTPException(400, "Type the firm's name exactly as it is shown to confirm")
    state = data_erasure.request_closure(db, firm, user, request)
    firm.status = "closing"
    db.commit()
    return state


@router.delete("/admin/agents/{firm_id}/closure")
def cancel_closure(firm_id: int, request: Request, db: Db, user: RecentOwner):
    from ..services import data_erasure

    firm = _firm(db, firm_id)
    state = data_erasure.cancel_closure(db, firm, user, request)
    if firm.status == "closing":
        firm.status = "active" if firm.is_active else "suspended"
    db.commit()
    return state


@router.post("/admin/agents/{firm_id}/impersonate")
def impersonate(firm_id: int, body: ImpersonateIn, request: Request, response: Response, db: Db, user: RecentOwner):
    """Sign in as a partner or staff login of the firm, under the firm's support grant. The browser's
    cookie becomes the support session's; POST /impersonation/end gives the owner's own back."""
    firm = _firm(db, firm_id)
    target = _firm_login(db, firm, body.user_id) if body.user_id is not None else None
    try:
        started = impersonation.start(db, request, user, firm, target=target, write=body.write, reason=body.reason)
    except impersonation.SupportError as e:
        raise e.http() from None
    audit.record(db, request, "support.start", "support_session", started.support.id,
                 after={"as_user": started.target.id, "read_only": started.support.read_only, "reason": started.support.reason,
                        "grant_id": started.grant.id}, user=user, firm_id=firm.id)
    db.commit()
    set_session_cookie(response, started.token)
    return {"ok": True, "support_session_id": started.support.id, "read_only": started.support.read_only,
            "as_user": {"id": started.target.id, "name": started.target.name, "role": started.target.role},
            "ends_at": db.get(UserSession, started.support.session_id).expires_at}


# ---------------------------------------------------------------- logos

@router.post("/admin/logos/move")
def move_logos(request: Request, db: Db, user: Owner):
    out = agent_admin.move_data_url_logos(db)
    audit.label(request, "firm.logos.move")
    db.commit()
    return out


@router.get("/branding")
def get_branding(db: Db, user: Partner):
    firm = db.get(Firm, user.firm_id)
    return {"slug": firm.slug, "logo": firm.logo, "name": firm.name, "brand_color": firm.brand_color, "tagline": firm.tagline}


def _partner_only(user: User) -> None:
    if user.role != "partner":
        raise HTTPException(403, "Only a partner can change branding")


@router.put("/branding")
def set_branding(body: Branding, db: Db, user: Partner):
    """The link name, and the logo: a data: URL is kept as a file and the answer carries its URL."""
    _partner_only(user)
    firm = db.get(Firm, user.firm_id)
    if body.slug is not None and body.slug.strip().lower() != firm.slug:
        firm.slug = _free_slug(db, body.slug, firm.id)
    if body.logo is not None:
        if body.logo == "":
            agent_admin.drop_logo(db, firm)
            firm.logo = None
        elif len(body.logo) > MAX_LOGO_CHARS:
            raise HTTPException(400, "The logo must be a PNG, JPEG or WebP image under 300 KB")
        else:
            try:
                agent_admin.store_logo(db, firm, agent_admin.decode_data_url(body.logo), "logo", user)
            except filestore.FileRejected as e:
                db.rollback()
                raise HTTPException(400 if e.status == 415 else e.status, str(e)) from None
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "That link name is taken; choose another") from None
    return {"slug": firm.slug, "logo": firm.logo}


@router.post("/branding/logo")
def upload_logo(db: Db, user: Partner, file: Annotated[UploadFile, File()]):
    """Upload the logo as a file (PNG, JPEG or WebP, 1 MB at most). Answers with its URL."""
    _partner_only(user)
    firm = db.get(Firm, user.firm_id)
    data = file.file.read(filestore.SIZE_CAPS["logo"] + 1)
    try:
        url = agent_admin.store_logo(db, firm, data, file.filename, user)
    except filestore.FileRejected as e:
        db.rollback()
        raise HTTPException(e.status, str(e)) from None
    db.commit()
    return {"slug": firm.slug, "logo": url}


@router.get("/public/logos/{file_id}")
def public_logo(file_id: int, db: Db):
    """A firm's current logo, for its sign-in page and menus. Only a logo a live firm shows is served."""
    f = agent_admin.public_logo(db, file_id)
    if f is None:
        raise HTTPException(404, "Not found")
    try:
        body = get_storage(f.backend).get(f.storage_key)
    except NotStored:
        raise HTTPException(404, "Not found") from None
    return Response(body, media_type=filestore.served_type(f.content_type), headers={
        "Cache-Control": "public, max-age=86400", "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "default-src 'none'; sandbox",
    })


@router.get("/public/brand/{slug}")
def public_brand(slug: str, db: Db):
    """No sign-in needed: only what a firm chooses to show on its sign-in page."""
    firm = db.scalar(select(Firm).where(Firm.slug == slug.lower(), Firm.is_active.is_(True)))
    if not firm:
        raise HTTPException(404, "Not found")
    arn = db.scalar(select(Arn.code).where(Arn.firm_id == firm.id)
                    .order_by(Arn.is_primary.desc(), Arn.id).limit(1))
    return {"name": firm.name, "tagline": firm.tagline, "brand_color": firm.brand_color, "logo": firm.logo,
            "contact_email": firm.contact_email, "phone": firm.phone, "address": firm.address, "arn": arn}

