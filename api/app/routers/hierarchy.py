"""Team hierarchy (package P37): branches, sub-brokers, RMs, custom roles, client assignment and the
book by RM, sub-broker and branch.

Reading needs an office login with Settings view (the book: Business view); changing anything here
is for a partner only, because roles decide what everyone else can see.

    GET    /hierarchy/me                       the caller's role, rights per menu and how far they see
    GET    /hierarchy/roles                    menus, rights, built-in presets and the firm's custom roles
    POST   /hierarchy/roles                    {name, description, perms}
    PATCH  /hierarchy/roles/{id}
    DELETE /hierarchy/roles/{id}               people on it fall back to their login type's preset
    GET    /hierarchy/branches                 POST, PATCH /{id}, DELETE /{id}
    GET    /hierarchy/sub-brokers              POST, PATCH /{id}, DELETE /{id}
    GET    /hierarchy/sub-broker-codes         sub-broker codes (SUBBROK or ARN) in registrar transactions, known or not
    GET    /hierarchy/people                   office logins with role, branch, custom role, scope
    POST   /hierarchy/people                   invite an RM, sub-broker or staff login
    PATCH  /hierarchy/people/{id}              role, custom role, branch, scope, sub-broker, on/off
    POST   /hierarchy/people/{id}/invite       send the invite again
    POST   /hierarchy/people/{id}/password     reset: sign them out and email a link to choose a new password
    GET    /hierarchy/assignments              clients with their RM, sub-broker and branch
    POST   /hierarchy/assignments              bulk: {client_ids, rm_user_id?, sub_broker_id?, branch_id?}
    POST   /hierarchy/assignments/from-codes   {apply, overwrite}: assign by registrar sub-broker code
    GET    /hierarchy/book?by=rm|subbroker|branch   AUM, SIP book and brokerage per group
"""

from __future__ import annotations

import logging
import re
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError

from .. import audit
from ..deps import CurrentUser, Db, Partner, Scope
from ..model_parts.hierarchy import SCOPES, AccessRole, Branch, ClientAssignment, SubBroker, TeamProfile
from ..models import Arn, Brokerage, Client, Transaction, User
from ..services import access, auth_tokens
from ..services import business_mis as mis
from ..services.portfolio import build_book
from ..services.rows import f

log = logging.getLogger(__name__)
router = APIRouter(prefix="/hierarchy", tags=["hierarchy"])

ROLE_LABELS = {"partner": "Partner", "staff": "Staff", "rm": "Relationship manager", "subbroker": "Sub-broker"}
SCOPE_LABELS = {"all": "Whole firm", "branch": "Their branch", "own": "Their own clients"}
CODE = re.compile(r"^[A-Za-z0-9/_.-]{1,30}$")


def office_reader(user: Partner, db: Db) -> User:
    if not access.can(db, user, "settings", "view"):
        raise HTTPException(403, access.refusal("settings", "view"))
    return user


def partner_only(user: Partner) -> User:
    if user.role != "partner":
        raise HTTPException(403, "Only a partner can change the team's roles and hierarchy")
    return user


def book_reader(user: Partner, db: Db) -> User:
    if not access.can(db, user, "business", "view"):
        raise HTTPException(403, access.refusal("business", "view"))
    return user


Reader = Annotated[User, Depends(office_reader)]
Changer = Annotated[User, Depends(partner_only)]
BookReader = Annotated[User, Depends(book_reader)]


def clean(value: str | None, label: str, max_len: int, required: bool = False) -> str | None:
    value = (value or "").strip()
    if required and not value:
        raise HTTPException(400, f"{label} is needed")
    if len(value) > max_len:
        raise HTTPException(400, f"{label} is too long (at most {max_len} characters)")
    return value or None


def note(db, request: Request, action: str, entity: str, entity_id, after: dict | None = None, before: dict | None = None) -> None:
    try:
        with db.begin_nested():
            audit.record(db, request, action, entity, entity_id, before, after)
    except Exception:
        log.exception("Could not record audit event %s", action)


def own(db, model, row_id: int | None, user: User, label: str):
    """A row of the caller's firm, or 400 (for ids in a body) — None passes through."""
    if row_id is None:
        return None
    row = db.get(model, row_id)
    if row is None or row.firm_id != user.firm_id:
        raise HTTPException(400, f"{label} not found")
    return row


def office_login(db, user: User, user_id: int | None, label: str = "Team member") -> User | None:
    if user_id is None:
        return None
    u = db.get(User, user_id)
    if u is None or u.firm_id != user.firm_id or u.role not in access.OFFICE_ROLES:
        raise HTTPException(400, f"{label} not found")
    return u


def profile_for(db, member: User) -> TeamProfile:
    p = db.get(TeamProfile, member.id)
    if p is None:
        p = TeamProfile(user_id=member.id, firm_id=member.firm_id)
        db.add(p)
    return p


# ---------------------------------------------------------------- me

@router.get("/me")
def me(db: Db, user: CurrentUser):
    """What the shell needs to hide menus: rights per menu, or every right when nothing is limited."""
    if user.role not in access.OFFICE_ROLES:
        return {"role": user.role, "restricted": False, "scope": None, "perms": None, "menus": None}
    rights = access.rights_for(db, user)
    perms = access.as_lists(rights if rights is not None else access.FULL)
    profile = access.profile_of(db, user)
    role = db.get(AccessRole, profile.access_role_id) if profile and profile.access_role_id else None
    branch = db.get(Branch, profile.branch_id) if profile and profile.branch_id else None
    scope = access.scope_of(db, user)
    return {
        "role": user.role, "role_label": ROLE_LABELS.get(user.role, user.role),
        "custom_role": role and {"id": role.id, "name": role.name},
        "branch": branch and {"id": branch.id, "name": branch.name},
        "scope": scope, "scope_label": SCOPE_LABELS[scope],
        "restricted": rights is not None or scope != "all",
        "perms": perms,
        "menus": [m for m in access.MENU_KEYS if "view" in perms[m]],
    }


# ---------------------------------------------------------------- roles

class RoleIn(BaseModel):
    name: str | None = None
    description: str | None = None
    perms: dict[str, list[str]] | None = None


def role_row(r: AccessRole, people: int = 0) -> dict:
    return {"id": r.id, "name": r.name, "description": r.description, "perms": access.as_lists(
        {m: set(v) for m, v in access.clean_perms(r.perms).items()}), "people": people, "updated_at": r.updated_at}


@router.get("/roles")
def list_roles(db: Db, user: Reader):
    roles = list(db.scalars(select(AccessRole).where(AccessRole.firm_id == user.firm_id).order_by(AccessRole.name)))
    counts = dict(db.execute(select(TeamProfile.access_role_id, func.count()).where(TeamProfile.firm_id == user.firm_id)
                             .group_by(TeamProfile.access_role_id)).all())
    return {
        "menus": [{"key": k, "label": label} for k, label, _ in access.MENUS],
        "rights": [{"key": r, "label": access.RIGHT_LABELS[r]} for r in access.RIGHTS],
        "presets": [{"role": k, "name": p["name"], "description": p["description"], "perms": access.as_lists(p["perms"])}
                    for k, p in access.PRESETS.items()],
        "roles": [role_row(r, counts.get(r.id, 0)) for r in roles],
    }


def _role_name(db, user: User, name: str | None, except_id: int | None = None) -> str:
    name = clean(name, "Name", 80, required=True)
    q = select(AccessRole.id).where(AccessRole.firm_id == user.firm_id, func.lower(AccessRole.name) == name.lower())
    if except_id:
        q = q.where(AccessRole.id != except_id)
    if db.scalar(q):
        raise HTTPException(400, "A role with that name already exists")
    return name


@router.post("/roles", status_code=201)
def create_role(body: RoleIn, request: Request, db: Db, user: Changer):
    role = AccessRole(firm_id=user.firm_id, name=_role_name(db, user, body.name),
                      description=clean(body.description, "Description", 200), perms=access.clean_perms(body.perms or {}))
    db.add(role)
    db.flush()
    note(db, request, "hierarchy.role.created", "access_role", role.id, {"name": role.name, "perms": role.perms})
    db.commit()
    return role_row(role)


@router.patch("/roles/{role_id}")
def update_role(role_id: int, body: RoleIn, request: Request, db: Db, user: Changer):
    role = db.get(AccessRole, role_id)
    if role is None or role.firm_id != user.firm_id:
        raise HTTPException(404, "Role not found")
    before = {"name": role.name, "perms": role.perms}
    data = body.model_dump(exclude_unset=True)
    if "name" in data:
        role.name = _role_name(db, user, data["name"], role.id)
    if "description" in data:
        role.description = clean(data["description"], "Description", 200)
    if data.get("perms") is not None:
        role.perms = access.clean_perms(data["perms"])
    note(db, request, "hierarchy.role.updated", "access_role", role.id, {"name": role.name, "perms": role.perms}, before)
    db.commit()
    people = db.scalar(select(func.count()).select_from(TeamProfile).where(TeamProfile.access_role_id == role.id)) or 0
    return role_row(role, people)


@router.delete("/roles/{role_id}", status_code=204)
def delete_role(role_id: int, request: Request, db: Db, user: Changer):
    role = db.get(AccessRole, role_id)
    if role is None or role.firm_id != user.firm_id:
        raise HTTPException(404, "Role not found")
    note(db, request, "hierarchy.role.deleted", "access_role", role.id, before={"name": role.name, "perms": role.perms})
    db.delete(role)
    db.commit()


# ---------------------------------------------------------------- branches

class BranchIn(BaseModel):
    name: str | None = None
    code: str | None = None
    city: str | None = None
    head_user_id: int | None = None


def branch_rows(db, firm_id: int, branches: list[Branch]) -> list[dict]:
    ids = [b.id for b in branches]
    clients = dict(db.execute(select(ClientAssignment.branch_id, func.count()).where(ClientAssignment.branch_id.in_(ids))
                              .group_by(ClientAssignment.branch_id)).all()) if ids else {}
    people = dict(db.execute(select(TeamProfile.branch_id, func.count()).where(TeamProfile.branch_id.in_(ids))
                             .group_by(TeamProfile.branch_id)).all()) if ids else {}
    heads = {u.id: u.name for u in db.scalars(select(User).where(User.id.in_([b.head_user_id for b in branches if b.head_user_id])))}
    return [{"id": b.id, "name": b.name, "code": b.code, "city": b.city, "head_user_id": b.head_user_id,
             "head": heads.get(b.head_user_id), "clients": clients.get(b.id, 0), "people": people.get(b.id, 0)} for b in branches]


@router.get("/branches")
def list_branches(db: Db, user: Reader):
    rows = list(db.scalars(select(Branch).where(Branch.firm_id == user.firm_id).order_by(Branch.name)))
    return branch_rows(db, user.firm_id, rows)


def _save_branch(db, request, user: User, branch: Branch, body: BranchIn, created: bool) -> dict:
    data = body.model_dump(exclude_unset=True)
    if created or "name" in data:
        branch.name = clean(data.get("name"), "Name", 120, required=True)
    if "code" in data:
        branch.code = clean(data["code"], "Code", 20)
    if "city" in data:
        branch.city = clean(data["city"], "City", 80)
    if "head_user_id" in data:
        branch.head_user_id = office_login(db, user, data["head_user_id"], "Branch head") and data["head_user_id"]
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        raise HTTPException(400, "A branch with that name already exists") from None
    note(db, request, "hierarchy.branch.created" if created else "hierarchy.branch.updated", "branch", branch.id,
         {"name": branch.name, "code": branch.code})
    db.commit()
    return branch_rows(db, user.firm_id, [branch])[0]


@router.post("/branches", status_code=201)
def create_branch(body: BranchIn, request: Request, db: Db, user: Changer):
    branch = Branch(firm_id=user.firm_id)
    db.add(branch)
    return _save_branch(db, request, user, branch, body, True)


@router.patch("/branches/{branch_id}")
def update_branch(branch_id: int, body: BranchIn, request: Request, db: Db, user: Changer):
    branch = db.get(Branch, branch_id)
    if branch is None or branch.firm_id != user.firm_id:
        raise HTTPException(404, "Branch not found")
    return _save_branch(db, request, user, branch, body, False)


@router.delete("/branches/{branch_id}", status_code=204)
def delete_branch(branch_id: int, request: Request, db: Db, user: Changer):
    branch = db.get(Branch, branch_id)
    if branch is None or branch.firm_id != user.firm_id:
        raise HTTPException(404, "Branch not found")
    note(db, request, "hierarchy.branch.deleted", "branch", branch.id, before={"name": branch.name})
    db.delete(branch)  # clients, people and sub-brokers keep everything else; their branch is cleared
    db.commit()


# ---------------------------------------------------------------- sub-brokers

class SubBrokerIn(BaseModel):
    code: str | None = None
    name: str | None = None
    arn_code: str | None = None
    euin: str | None = None
    branch_id: int | None = None
    rm_user_id: int | None = None
    email: str | None = None
    mobile: str | None = None
    is_active: bool | None = None


def norm_code(code: str | None) -> str:
    return (code or "").strip().upper()


def sub_broker_rows(db, firm_id: int, rows: list[SubBroker]) -> list[dict]:
    ids = [s.id for s in rows]
    clients = dict(db.execute(select(ClientAssignment.sub_broker_id, func.count()).where(ClientAssignment.sub_broker_id.in_(ids))
                              .group_by(ClientAssignment.sub_broker_id)).all()) if ids else {}
    branches = {b.id: b.name for b in db.scalars(select(Branch).where(Branch.firm_id == firm_id))}
    user_ids = {s.rm_user_id for s in rows if s.rm_user_id} | {s.user_id for s in rows if s.user_id}
    names = {u.id: u.name for u in db.scalars(select(User).where(User.id.in_(user_ids)))} if user_ids else {}
    return [{"id": s.id, "code": s.code, "name": s.name, "arn_code": s.arn_code, "euin": s.euin,
             "branch_id": s.branch_id, "branch": branches.get(s.branch_id), "rm_user_id": s.rm_user_id,
             "rm": names.get(s.rm_user_id), "user_id": s.user_id, "login": names.get(s.user_id),
             "email": s.email, "mobile": s.mobile, "is_active": s.is_active, "clients": clients.get(s.id, 0)} for s in rows]


@router.get("/sub-brokers")
def list_sub_brokers(db: Db, user: Reader):
    rows = list(db.scalars(select(SubBroker).where(SubBroker.firm_id == user.firm_id).order_by(SubBroker.name)))
    return sub_broker_rows(db, user.firm_id, rows)


def _save_sub_broker(db, request, user: User, sb: SubBroker, body: SubBrokerIn, created: bool) -> dict:
    data = body.model_dump(exclude_unset=True)
    if created or "code" in data:
        code = norm_code(data.get("code"))
        if not code or not CODE.match(code):
            raise HTTPException(400, "Sub-broker code is needed: letters, digits and / _ . - only, as the registrar prints it")
        sb.code = code
    if created or "name" in data:
        sb.name = clean(data.get("name"), "Name", 160, required=True)
    if "arn_code" in data:
        arn = clean(data["arn_code"], "ARN", 20)
        if arn and not re.match(r"^(ARN-)?\d{1,8}$", arn.upper()):
            raise HTTPException(400, "ARN looks like ARN-12345")
        sb.arn_code = arn and (arn.upper() if arn.upper().startswith("ARN-") else f"ARN-{arn}")
    if "euin" in data:
        sb.euin = clean(data["euin"], "EUIN", 20) and data["euin"].strip().upper()
    if "branch_id" in data:
        sb.branch_id = own(db, Branch, data["branch_id"], user, "Branch") and data["branch_id"]
    if "rm_user_id" in data:
        sb.rm_user_id = office_login(db, user, data["rm_user_id"], "RM") and data["rm_user_id"]
    if "email" in data:
        sb.email = clean(data["email"], "Email", 200)
    if "mobile" in data:
        sb.mobile = clean(data["mobile"], "Mobile", 20)
    if data.get("is_active") is not None:
        sb.is_active = data["is_active"]
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        raise HTTPException(400, "A sub-broker with that code already exists") from None
    note(db, request, "hierarchy.sub_broker.created" if created else "hierarchy.sub_broker.updated", "sub_broker", sb.id,
         {"code": sb.code, "name": sb.name, "branch_id": sb.branch_id, "rm_user_id": sb.rm_user_id})
    db.commit()
    return sub_broker_rows(db, user.firm_id, [sb])[0]


@router.post("/sub-brokers", status_code=201)
def create_sub_broker(body: SubBrokerIn, request: Request, db: Db, user: Changer):
    sb = SubBroker(firm_id=user.firm_id)
    db.add(sb)
    return _save_sub_broker(db, request, user, sb, body, True)


@router.patch("/sub-brokers/{sb_id}")
def update_sub_broker(sb_id: int, body: SubBrokerIn, request: Request, db: Db, user: Changer):
    sb = db.get(SubBroker, sb_id)
    if sb is None or sb.firm_id != user.firm_id:
        raise HTTPException(404, "Sub-broker not found")
    return _save_sub_broker(db, request, user, sb, body, False)


@router.delete("/sub-brokers/{sb_id}", status_code=204)
def delete_sub_broker(sb_id: int, request: Request, db: Db, user: Changer):
    sb = db.get(SubBroker, sb_id)
    if sb is None or sb.firm_id != user.firm_id:
        raise HTTPException(404, "Sub-broker not found")
    note(db, request, "hierarchy.sub_broker.deleted", "sub_broker", sb.id, before={"code": sb.code, "name": sb.name})
    db.delete(sb)
    db.commit()


def seen_codes(db, firm_id: int):
    """(client_id, code, last date) for every registrar sub-broker code on the firm's transactions. The
    reader fills the code from SUBBROK, or from SUB_BRK_AR (the sub-broker's ARN) when that is all there is."""
    code = func.upper(func.trim(Transaction.sub_broker_code))
    return db.execute(
        select(Transaction.client_id, code, func.max(Transaction.date))
        .where(Transaction.firm_id == firm_id, Transaction.sub_broker_code.is_not(None), func.trim(Transaction.sub_broker_code) != "")
        .group_by(Transaction.client_id, code)
    ).all()


_ARN_PREFIX = re.compile(r"^ARN[-\s]*(?=\d+$)")


def match_key(code: str | None) -> str:
    """One form for comparing a registrar's sub-broker value with ours: upper case, no spaces, no
    "ARN-" in front of a number, no leading zeros on a number. So "ARN-012345", "arn 12345" and
    "12345" all match."""
    key = re.sub(r"\s+", "", code or "").upper()
    key = _ARN_PREFIX.sub("", key)
    if key.isdigit():
        key = key.lstrip("0") or "0"
    return key


class CodeBook:
    """The firm's sub-brokers by their code and by their own ARN; the code wins when both match."""

    def __init__(self, sub_brokers: list[SubBroker]):
        self.by_code = {match_key(s.code): s for s in sub_brokers if s.code}
        self.by_arn = {match_key(s.arn_code): s for s in sub_brokers if s.arn_code}

    def find(self, raw: str) -> tuple[SubBroker | None, str | None]:
        key = match_key(raw)
        if key in self.by_code:
            return self.by_code[key], "code"
        if key in self.by_arn:
            return self.by_arn[key], "arn"
        return None, None


@router.get("/sub-broker-codes")
def sub_broker_codes(db: Db, user: Reader):
    book = CodeBook(list(db.scalars(select(SubBroker).where(SubBroker.firm_id == user.firm_id))))
    by_code: dict[str, dict] = {}
    for client_id, code, last in seen_codes(db, user.firm_id):
        row = by_code.setdefault(code, {"code": code, "clients": 0, "last_date": last})
        row["clients"] += 1
        row["last_date"] = max(row["last_date"], last)
    out = []
    for code, row in sorted(by_code.items(), key=lambda kv: -kv[1]["clients"]):
        sb, how = book.find(code)
        out.append({**row, "sub_broker_id": sb.id if sb else None, "sub_broker": sb.name if sb else None, "matched_by": how})
    return out


# ---------------------------------------------------------------- people

class PersonIn(BaseModel):
    name: str | None = None
    email: str | None = None
    role: Literal["staff", "rm", "subbroker"] = "rm"
    access_role_id: int | None = None
    branch_id: int | None = None
    sub_broker_id: int | None = None
    scope: Literal["all", "branch", "own"] | None = None


class PersonPatch(BaseModel):
    role: Literal["staff", "rm", "subbroker"] | None = None
    access_role_id: int | None = None
    branch_id: int | None = None
    sub_broker_id: int | None = None
    scope: Literal["all", "branch", "own"] | None = None
    is_active: bool | None = None


def people_rows(db, me: User, members: list[User]) -> list[dict]:
    from .settings import rows_for

    base = {r["id"]: r for r in rows_for(db, members, me)}
    ids = [m.id for m in members]
    profiles = {p.user_id: p for p in db.scalars(select(TeamProfile).where(TeamProfile.user_id.in_(ids)))} if ids else {}
    roles = {r.id: r.name for r in db.scalars(select(AccessRole).where(AccessRole.firm_id == me.firm_id))}
    branches = {b.id: b.name for b in db.scalars(select(Branch).where(Branch.firm_id == me.firm_id))}
    sbs = {s.id: s for s in db.scalars(select(SubBroker).where(SubBroker.firm_id == me.firm_id))}
    direct = dict(db.execute(select(ClientAssignment.rm_user_id, func.count()).where(ClientAssignment.rm_user_id.in_(ids))
                             .group_by(ClientAssignment.rm_user_id)).all()) if ids else {}
    out = []
    for m in members:
        p = profiles.get(m.id)
        scope = "all" if m.role == "partner" else (p.scope if p and p.scope else access.DEFAULT_SCOPE.get(m.role, "all"))
        sb = sbs.get(p.sub_broker_id) if p and p.sub_broker_id else None
        out.append({**base[m.id], "role_label": ROLE_LABELS.get(m.role, m.role),
                    "access_role_id": p.access_role_id if p else None,
                    "access_role": roles.get(p.access_role_id) if p and p.access_role_id else None,
                    "branch_id": p.branch_id if p else None, "branch": branches.get(p.branch_id) if p and p.branch_id else None,
                    "sub_broker_id": sb.id if sb else None, "sub_broker": f"{sb.name} ({sb.code})" if sb else None,
                    "scope": p.scope if p else None, "effective_scope": scope, "scope_label": SCOPE_LABELS[scope],
                    "clients": direct.get(m.id, 0)})
    return out


@router.get("/people")
def people(db: Db, user: Reader):
    members = list(db.scalars(select(User).where(User.firm_id == user.firm_id, User.role.in_(access.OFFICE_ROLES))
                              .order_by(User.role, User.name)))
    return people_rows(db, user, members)


def _apply_profile(db, user: User, member: User, data: dict) -> None:
    p = profile_for(db, member)
    if "access_role_id" in data:
        p.access_role_id = own(db, AccessRole, data["access_role_id"], user, "Role") and data["access_role_id"]
    if "branch_id" in data:
        p.branch_id = own(db, Branch, data["branch_id"], user, "Branch") and data["branch_id"]
    if "scope" in data:
        if data["scope"] is not None and data["scope"] not in SCOPES:
            raise HTTPException(400, "Scope must be all, branch or own")
        p.scope = data["scope"]
    if "sub_broker_id" in data:
        sb = own(db, SubBroker, data["sub_broker_id"], user, "Sub-broker")
        for old in db.scalars(select(SubBroker).where(SubBroker.user_id == member.id)):
            old.user_id = None
        p.sub_broker_id = sb.id if sb else None
        if sb is not None:
            sb.user_id = member.id


@router.post("/people", status_code=201)
def invite_person(body: PersonIn, request: Request, db: Db, user: Changer):
    """A new RM, sub-broker or staff login, by invite: they choose their own password from the email."""
    from .settings import clean_email, email_result

    member = User(firm_id=user.firm_id, name=clean(body.name, "Name", 160, required=True),
                  email=clean_email(body.email, required=True), role=body.role,
                  password_hash=auth_tokens.unusable_password_hash())
    db.add(member)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        raise HTTPException(400, "That email already has a login") from None
    _apply_profile(db, user, member, body.model_dump(exclude_unset=True, include={"access_role_id", "branch_id", "sub_broker_id", "scope"}))
    row = auth_tokens.create_invite(db, member, user)
    note(db, request, "user.invite", "user", member.id, {"email": member.email, "role": member.role, "expires_at": row.expires_at})
    db.commit()
    return {**people_rows(db, user, [member])[0], **email_result(db, row)}


@router.patch("/people/{user_id}")
def update_person(user_id: int, body: PersonPatch, request: Request, db: Db, user: Changer):
    member = db.get(User, user_id)
    if member is None or member.firm_id != user.firm_id or member.role not in access.OFFICE_ROLES:
        raise HTTPException(404, "Login not found")
    data = body.model_dump(exclude_unset=True)
    if member.role == "partner":
        extra = set(data) - {"branch_id"}
        if extra:
            raise HTTPException(400, "A partner always sees and does everything. Change a partner's role on the Team page.")
    if member.id == user.id and set(data) - {"branch_id"}:
        raise HTTPException(400, "You cannot change your own role or access")
    before = {"role": member.role}
    if data.get("role"):
        member.role = data["role"]
    if data.get("is_active") is not None and data["is_active"] != member.is_active:
        auth_tokens.record_switch(db, member, data["is_active"], user)
        member.is_active = data["is_active"]
    _apply_profile(db, user, member, {k: v for k, v in data.items() if k in ("access_role_id", "branch_id", "sub_broker_id", "scope")})
    db.flush()
    note(db, request, "hierarchy.person.updated", "user", member.id, {**data, "role": member.role}, before)
    db.commit()
    return people_rows(db, user, [member])[0]


def _team_login(db, user: User, user_id: int) -> User:
    """An RM, sub-broker or staff login of the caller's firm (partners are looked after on the Team page)."""
    member = db.get(User, user_id)
    if member is None or member.firm_id != user.firm_id or member.role not in ("staff", "rm", "subbroker"):
        raise HTTPException(404, "Login not found")
    return member


@router.post("/people/{user_id}/invite")
def invite_again(user_id: int, request: Request, db: Db, user: Changer):
    """Send the invite again (a new link) to someone who has not chosen a password yet."""
    from .settings import invite

    return invite(db, request, _team_login(db, user, user_id), user)


@router.post("/people/{user_id}/password")
def reset_password(user_id: int, request: Request, db: Db, user: Changer):
    """Sign them out everywhere and email a link to choose a new password; nobody types it for them."""
    from .settings import reset_by_partner

    return reset_by_partner(db, request, _team_login(db, user, user_id), user)


# ---------------------------------------------------------------- assignments

class BulkAssign(BaseModel):
    client_ids: list[int] = Field(min_length=1, max_length=5000)
    rm_user_id: int | None = None
    sub_broker_id: int | None = None
    branch_id: int | None = None


def mask_pan(pan: str | None) -> str | None:
    return f"XXXXX{pan[5:9]}X" if pan and len(pan) == 10 else pan


@router.get("/assignments")
def assignments(db: Db, user: Reader, q: Annotated[str | None, Query(max_length=80)] = None,
                rm_user_id: int | None = None, sub_broker_id: int | None = None, branch_id: int | None = None,
                unassigned: bool = False, arn_id: int | None = None):
    stmt = (select(Client, ClientAssignment).outerjoin(ClientAssignment, ClientAssignment.client_id == Client.id)
            .where(Client.firm_id == user.firm_id))
    if q:
        like = f"%{q.strip().lower()}%"
        stmt = stmt.where(or_(func.lower(Client.name).like(like), Client.pan == q.strip().upper(),
                              func.lower(func.coalesce(Client.city, "")).like(like)))
    if rm_user_id is not None:
        stmt = stmt.where(ClientAssignment.rm_user_id == rm_user_id)
    if sub_broker_id is not None:
        stmt = stmt.where(ClientAssignment.sub_broker_id == sub_broker_id)
    if branch_id is not None:
        stmt = stmt.where(ClientAssignment.branch_id == branch_id)
    if unassigned:
        stmt = stmt.where(ClientAssignment.rm_user_id.is_(None), ClientAssignment.sub_broker_id.is_(None))
    if arn_id is not None:
        stmt = stmt.where(Client.arn_id == arn_id)
    rows = db.execute(stmt.order_by(Client.name).limit(5000)).all()
    codes: dict[int, set[str]] = defaultdict(set)
    for client_id, code, _last in seen_codes(db, user.firm_id):
        codes[client_id].add(code)
    names = {u.id: u.name for u in db.scalars(select(User).where(User.firm_id == user.firm_id, User.role.in_(access.OFFICE_ROLES)))}
    sbs = {s.id: s for s in db.scalars(select(SubBroker).where(SubBroker.firm_id == user.firm_id))}
    branches = {b.id: b.name for b in db.scalars(select(Branch).where(Branch.firm_id == user.firm_id))}
    arns = {a.id: a.code for a in db.scalars(select(Arn).where(Arn.firm_id == user.firm_id))}
    out = []
    for c, a in rows:
        sb = sbs.get(a.sub_broker_id) if a and a.sub_broker_id else None
        out.append({"client_id": c.id, "name": c.name, "pan": mask_pan(c.pan), "city": c.city, "arn": arns.get(c.arn_id),
                    "rm_user_id": a.rm_user_id if a else None, "rm": names.get(a.rm_user_id) if a else None,
                    "sub_broker_id": sb.id if sb else None, "sub_broker": sb.name if sb else None, "sub_broker_code": sb.code if sb else None,
                    "branch_id": a.branch_id if a else None, "branch": branches.get(a.branch_id) if a else None,
                    "source": a.source if a else None, "codes": sorted(codes.get(c.id, ()))})
    return out


def _derived_branch(db, sb: SubBroker | None, rm: User | None) -> int | None:
    if sb is not None and sb.branch_id:
        return sb.branch_id
    if rm is not None:
        p = db.get(TeamProfile, rm.id)
        if p is not None and p.branch_id:
            return p.branch_id
    return None


@router.post("/assignments")
def bulk_assign(body: BulkAssign, request: Request, db: Db, user: Changer):
    """Set the RM, sub-broker and/or branch of many clients at once. Fields left out stay as they are;
    null clears one. Giving an RM or sub-broker without a branch takes theirs (sub-broker first)."""
    data = body.model_dump(exclude_unset=True)
    fields = {k: data[k] for k in ("rm_user_id", "sub_broker_id", "branch_id") if k in data}
    if not fields:
        raise HTTPException(400, "Choose an RM, sub-broker or branch to assign")
    rm = office_login(db, user, fields.get("rm_user_id"), "RM")
    if rm is not None and rm.role == "subbroker":
        raise HTTPException(400, "Pick the sub-broker itself, not its login, as the sub-broker")
    sb = own(db, SubBroker, fields.get("sub_broker_id"), user, "Sub-broker")
    own(db, Branch, fields.get("branch_id"), user, "Branch")
    if "branch_id" not in fields and (rm is not None or sb is not None):
        derived = _derived_branch(db, sb, rm)
        if derived:
            fields["branch_id"] = derived
    ids = sorted(set(body.client_ids))
    found = set(db.scalars(select(Client.id).where(Client.firm_id == user.firm_id, Client.id.in_(ids))))
    if len(found) != len(ids):
        raise HTTPException(400, "Some of those clients are not in your firm")
    existing = {a.client_id: a for a in db.scalars(select(ClientAssignment).where(ClientAssignment.client_id.in_(ids)))}
    changed = cleared = 0
    for cid in ids:
        a = existing.get(cid)
        if a is None:
            if all(v is None for v in fields.values()):
                continue
            a = ClientAssignment(client_id=cid, firm_id=user.firm_id)
            db.add(a)
        for k, v in fields.items():
            setattr(a, k, v)
        a.source, a.assigned_by = "manual", user.id
        if a.rm_user_id is None and a.sub_broker_id is None and a.branch_id is None:
            if a in db.new:
                db.expunge(a)
            else:
                db.delete(a)
            cleared += 1
        else:
            changed += 1
    db.flush()
    note(db, request, "hierarchy.assigned", "client_assignment", None, {"clients": len(ids), **fields})
    db.commit()
    return {"updated": changed, "cleared": cleared}


class FromCodes(BaseModel):
    apply: bool = False
    overwrite: bool = False


@router.post("/assignments/from-codes")
def assign_from_codes(body: FromCodes, request: Request, db: Db, user: Changer):
    """Match clients to sub-brokers by the sub-broker value on their registrar transactions (SUBBROK,
    or the sub-broker's ARN), against each sub-broker's code and its own ARN (see match_key; the latest
    known value on a client wins). Without `apply` nothing is saved. A client already on another sub-broker is left
    alone unless `overwrite`."""
    book = CodeBook(list(db.scalars(select(SubBroker).where(SubBroker.firm_id == user.firm_id, SubBroker.is_active.is_(True)))))
    best: dict[int, tuple[date, SubBroker, str]] = {}
    unknown: dict[str, set[int]] = defaultdict(set)
    for client_id, code, last in seen_codes(db, user.firm_id):
        sb, how = book.find(code)
        if sb is None:
            unknown[code].add(client_id)
            continue
        if client_id not in best or last > best[client_id][0]:
            best[client_id] = (last, sb, how)
    # how each sub-broker was recognised, for the preview
    found: dict[tuple[int, str], dict] = {}
    for _last, sb, how in best.values():
        row = found.setdefault((sb.id, how), {"sub_broker_id": sb.id, "sub_broker": sb.name, "code": sb.code,
                                              "arn_code": sb.arn_code, "matched_by": how, "clients": 0})
        row["clients"] += 1
    existing = {a.client_id: a for a in db.scalars(select(ClientAssignment).where(ClientAssignment.client_id.in_(list(best))))} if best else {}
    changes, unchanged, skipped = [], 0, 0
    for cid, (_last, sb, _how) in best.items():
        a = existing.get(cid)
        if a is not None and a.sub_broker_id == sb.id:
            unchanged += 1
            continue
        if a is not None and a.sub_broker_id is not None and not body.overwrite:
            skipped += 1
            continue
        changes.append((cid, a, sb))
    if body.apply:
        for cid, a, sb in changes:
            if a is None:
                a = ClientAssignment(client_id=cid, firm_id=user.firm_id)
                db.add(a)
            a.sub_broker_id = sb.id
            if a.branch_id is None and sb.branch_id:
                a.branch_id = sb.branch_id
            a.source, a.assigned_by = "code", user.id
        db.flush()
        note(db, request, "hierarchy.assigned_from_codes", "client_assignment", None,
             {"assigned": len(changes), "overwrite": body.overwrite})
        db.commit()
    return {"applied": body.apply, "matched": len(best), "changes": len(changes), "unchanged": unchanged, "skipped": skipped,
            "matches": sorted(found.values(), key=lambda r: -r["clients"]),
            "unknown_codes": sorted(({"code": c, "clients": len(v)} for c, v in unknown.items()), key=lambda r: -r["clients"])}


# ---------------------------------------------------------------- the book by RM, sub-broker and branch

def month_back(d: date, months: int) -> date:
    m = d.year * 12 + d.month - 1 - months
    return date(m // 12, m % 12 + 1, 1)


@router.get("/book")
def book(db: Db, user: BookReader, by: Literal["rm", "subbroker", "branch"] = "rm", arn_id: int | None = None,
         months: Annotated[int, Query(ge=1, le=60)] = 12):
    """AUM (agent-held funds, today), running SIP book and brokerage over the last `months` complete months,
    per RM, sub-broker or branch. Clients with none sit in one "No RM" (sub-broker, branch) row. An RM or
    sub-broker calling this sees only their own clients."""
    today = date.today()
    firm = user.firm_id
    held = build_book(db, Scope(firm, None, arn_id))
    aum: dict[int, Decimal] = defaultdict(Decimal)
    for h in held.open:
        aum[h.client_id] += h.value
    sip: dict[int, Decimal] = defaultdict(Decimal)
    for s in mis.business_sips(db, firm, arn_id, "SIP"):
        if mis.sip_state(s, today) == "running":
            sip[s.client_id] += s.amount
    # complete months only: a month's brokerage arrives in the next one, so "the last 12 months" on
    # 1 Dec runs from 1 Dec last year to 30 Nov, never counting the current, still-empty month
    this_month = today.replace(day=1)
    start = month_back(this_month, months)
    bq = select(Brokerage.client_id, func.sum(Brokerage.amount)).where(
        Brokerage.firm_id == firm, Brokerage.month >= start, Brokerage.month < this_month)
    if arn_id is not None:
        bq = bq.where(Brokerage.arn_id == arn_id)
    brokerage: dict[int | None, Decimal] = {cid: amt or Decimal(0) for cid, amt in db.execute(bq.group_by(Brokerage.client_id)).all()}
    unlinked = brokerage.pop(None, Decimal(0))
    cq = select(Client.id).where(Client.firm_id == firm)
    if arn_id is not None:
        cq = cq.where(Client.arn_id == arn_id)
    client_ids = set(db.scalars(cq)) | set(aum) | {c for c in brokerage if c is not None}
    assigned = {a.client_id: a for a in db.scalars(select(ClientAssignment).where(ClientAssignment.firm_id == firm))}
    column = {"rm": "rm_user_id", "subbroker": "sub_broker_id", "branch": "branch_id"}[by]
    if by == "rm":
        names = {u.id: u.name for u in db.scalars(select(User).where(User.firm_id == firm, User.role.in_(access.OFFICE_ROLES)))}
    elif by == "subbroker":
        names = {s.id: f"{s.name} ({s.code})" for s in db.scalars(select(SubBroker).where(SubBroker.firm_id == firm))}
    else:
        names = {b.id: b.name for b in db.scalars(select(Branch).where(Branch.firm_id == firm))}
    nobody = {"rm": "No RM", "subbroker": "No sub-broker", "branch": "No branch"}[by]
    groups: dict[int | None, dict] = {}
    for cid in client_ids:
        a = assigned.get(cid)
        key = getattr(a, column) if a is not None else None
        g = groups.setdefault(key, {"id": key, "name": names.get(key, nobody) if key else nobody,
                                    "clients": 0, "aum": Decimal(0), "sip_book": Decimal(0), "brokerage": Decimal(0)})
        g["clients"] += 1
        g["aum"] += aum.get(cid, Decimal(0))
        g["sip_book"] += sip.get(cid, Decimal(0))
        g["brokerage"] += brokerage.get(cid, Decimal(0))
    total_aum = sum((g["aum"] for g in groups.values()), Decimal(0))
    rows = sorted(groups.values(), key=lambda g: (g["id"] is None, -g["aum"]))
    return {
        "by": by, "months": months, "from": start, "to": this_month - timedelta(days=1), "as_on": today,
        "rows": [{**g, "aum": f(g["aum"]), "sip_book": f(g["sip_book"]), "brokerage": f(g["brokerage"]),
                  "share": round(float(g["aum"] / total_aum * 100), 2) if total_aum else 0.0} for g in rows],
        "totals": {"clients": sum(g["clients"] for g in groups.values()), "aum": f(total_aum),
                   "sip_book": f(sum((g["sip_book"] for g in groups.values()), Decimal(0))),
                   "brokerage": f(sum((g["brokerage"] for g in groups.values()), Decimal(0)))},
        "brokerage_unlinked": f(unlinked),
    }
