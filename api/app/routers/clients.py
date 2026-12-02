"""Clients: the list, the profile, bank accounts, tags, the investor's own login, bulk import and
bulk changes. Segments (saved rules over clients) are in routers/segments.py and families in
routers/families.py.

Investors may read their own profile (and their family's when they lead it) with GET
/clients/{id}; the office's internal fields (notes, tags) are never in that answer. Everything
else here is for the office. Creating, resending and resetting an investor's login is for a
partner only; nobody types a password for anyone else.
"""

from collections import defaultdict
from datetime import date
from decimal import Decimal
from typing import Annotated

from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, Response, UploadFile
from pydantic import BaseModel, BeforeValidator, Field, field_validator
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError

from .. import audit
from ..deps import CurrentUser, Db, Partner, Scope, get_client
from ..model_parts.investor_master import FolioJointHolder, FolioNominee
from ..models import Arn, BankAccount, Client, Family, Folio, OtherAsset, User
from ..services import auth_tokens, client_import, client_tags
from ..services.client_import import ClientFields, Kyc, Name, TaxStatus, Text
from ..services.portfolio import build_book
from ..services.rows import f
from ..services.rta.investor_master import record_office_edit
from . import families as fam
from .settings import email_result, reset_by_partner
from .settings import invite as send_invite_again

router = APIRouter(tags=["clients"])

FIELDS = ("name", "pan", "email", "mobile", "dob", "anniversary", "address", "city", "state", "pincode", "occupation",
          "tax_status", "risk_profile", "kyc_status", "family_id", "arn_id", "is_family_head", "notes")
NOT_BLANK = ("name", "tax_status", "kyc_status", "is_family_head")
MAX_BULK = 5000


def partner_only(user: Partner) -> User:
    if user.role != "partner":
        raise HTTPException(403, "Only a partner can manage an investor's login")
    return user


PartnerOnly = Annotated[User, Depends(partner_only)]


# ---------------------------------------------------------------- bodies


class ClientIn(ClientFields):
    name: Name
    tax_status: TaxStatus = "Individual"
    kyc_status: Kyc = "pending"
    family_id: int | None = None
    new_family_name: Text(160, "Family name") = None
    arn_id: int | None = None
    is_family_head: bool = False


def _pan_or_mask(v):
    """A PATCH may carry back the masked PAN it was shown (XXXXX1234X); update_client drops it. Anything
    else must be a real PAN."""
    if isinstance(v, str) and v.replace(" ", "").upper().startswith("XXXXX"):
        return v.replace(" ", "").upper()
    return client_import._pan(v)


class ClientPatch(ClientFields):
    pan: Annotated[str | None, BeforeValidator(_pan_or_mask)] = None
    name: Annotated[str | None, BeforeValidator(lambda v: None if v is None else client_import._name(v))] = None
    tax_status: TaxStatus = None
    kyc_status: Kyc = None
    family_id: int | None = None
    arn_id: int | None = None
    is_family_head: bool | None = None


class BankIn(BaseModel):
    bank_name: str = Field(min_length=2, max_length=120)
    account_no: str = Field(pattern=r"^[0-9A-Za-z]{6,30}$")
    ifsc: str = Field(pattern=r"^[A-Z]{4}0[A-Z0-9]{6}$")
    account_type: str = Field(default="Savings", pattern=r"^(Savings|Current|NRE|NRO|Other)$")
    is_default: bool = False

    @field_validator("ifsc", mode="before")
    @classmethod
    def upper(cls, v):
        return v.strip().upper() if isinstance(v, str) else v

    @field_validator("account_no", mode="before")
    @classmethod
    def digits(cls, v):
        return v.replace(" ", "").strip() if isinstance(v, str) else v

    @field_validator("bank_name", mode="before")
    @classmethod
    def strip(cls, v):
        return " ".join(v.split()) if isinstance(v, str) else v


class BankPatch(BaseModel):
    bank_name: str | None = Field(default=None, min_length=2, max_length=120)
    account_no: str | None = Field(default=None, pattern=r"^[0-9A-Za-z]{6,30}$")  # only when it is typed again
    ifsc: str | None = Field(default=None, pattern=r"^[A-Z]{4}0[A-Z0-9]{6}$")
    account_type: str | None = Field(default=None, pattern=r"^(Savings|Current|NRE|NRO|Other)$")
    is_default: bool | None = None

    @field_validator("ifsc", mode="before")
    @classmethod
    def upper(cls, v):
        return v.strip().upper() if isinstance(v, str) else v

    @field_validator("account_no", mode="before")
    @classmethod
    def digits(cls, v):
        return (v.replace(" ", "").strip() or None) if isinstance(v, str) else v

    @field_validator("bank_name", mode="before")
    @classmethod
    def strip(cls, v):
        return (" ".join(v.split()) or None) if isinstance(v, str) else v


class AssetIn(BaseModel):
    kind: str = Field(pattern="^(asset|liability)$")
    category: str = Field(min_length=1, max_length=40)
    name: str = Field(min_length=1, max_length=160)
    platform: str | None = Field(default=None, max_length=80)
    value: Decimal = Field(gt=0, le=Decimal("1e14"))
    as_on: date | None = None


class PortalLogin(BaseModel):
    email: Annotated[str, BeforeValidator(lambda v: client_import._email(v) or "")] = ""


class TagsIn(BaseModel):
    tags: list[str] = Field(default_factory=list, max_length=client_tags.MAX_PER_CLIENT)


class BulkTag(BaseModel):
    client_ids: list[int] = Field(min_length=1, max_length=MAX_BULK)
    add: list[str] = Field(default_factory=list, max_length=20)
    remove: list[str] = Field(default_factory=list, max_length=20)


class BulkFamily(BaseModel):
    client_ids: list[int] = Field(min_length=1, max_length=MAX_BULK)
    family_id: int | None = None
    new_family_name: str | None = Field(default=None, max_length=160)  # neither: take them out of their family


# ---------------------------------------------------------------- shapes


def mask(account_no: str) -> str:
    return "•" * max(len(account_no) - 4, 0) + account_no[-4:]


def mask_pan(pan: str | None) -> str | None:
    return f"XXXXX{pan[5:9]}X" if pan and len(pan) == 10 else pan


def client_row(c: Client, value: Decimal | None = None, cost: Decimal | None = None, tags: list[str] | None = None) -> dict:
    row = {
        "id": c.id, "name": c.name, "pan": c.pan, "email": c.email, "mobile": c.mobile, "dob": c.dob,
        "anniversary": c.anniversary, "city": c.city, "family_id": c.family_id,
        "family": c.family.name if c.family else None, "arn_id": c.arn_id, "arn": c.arn.code if c.arn else None,
        "risk_profile": c.risk_profile, "kyc_status": c.kyc_status, "is_family_head": c.is_family_head,
        "value": f(value) if value is not None else None, "cost": f(cost) if cost is not None else None,
    }
    if tags is not None:
        row["tags"] = tags
    return row


def bank_row(b: BankAccount) -> dict:
    return {"id": b.id, "bank_name": b.bank_name, "account_no": mask(b.account_no), "ifsc": b.ifsc,
            "account_type": b.account_type, "is_default": b.is_default}


def check_links(db, user: User, family_id: int | None, arn_id: int | None) -> None:
    if family_id:
        family = db.get(Family, family_id)
        if not family or family.firm_id != user.firm_id:
            raise HTTPException(400, "Family not found")
    if arn_id:
        arn = db.get(Arn, arn_id)
        if not arn or arn.firm_id != user.firm_id:
            raise HTTPException(400, "ARN not found")


def like(q: str) -> str:
    """`q` as a LIKE pattern that matches it literally anywhere: % _ and \\ lose their meaning."""
    return "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def search(query, q: str | None):
    q = (q or "").strip()
    if not q:
        return query
    if client_import.PAN_RE.match(q.upper()):
        return query.where(Client.pan == q.upper())  # a full PAN finds that one client, nobody else
    pattern = like(q)
    return query.where(or_(Client.name.ilike(pattern, escape="\\"),  # PANs are encrypted: whole ones only, above
                           Client.email.ilike(pattern, escape="\\"), Client.mobile.ilike(pattern, escape="\\")))


Q = Annotated[str | None, Query(max_length=100)]


# ---------------------------------------------------------------- the list


@router.get("/clients")
def list_clients(db: Db, user: Partner, q: Q = None, family_id: int | None = None, arn_id: int | None = None,
                 tag: Annotated[str | None, Query(max_length=client_tags.MAX_LEN)] = None):
    query = search(select(Client).where(Client.firm_id == user.firm_id), q)
    if family_id:
        query = query.where(Client.family_id == family_id)
    if arn_id:
        query = query.where(Client.arn_id == arn_id)
    if tag and tag.strip():
        from ..model_parts.client_tags import ClientTag

        query = query.where(Client.id.in_(select(ClientTag.client_id).where(
            ClientTag.firm_id == user.firm_id, func.lower(ClientTag.tag) == " ".join(tag.split()).lower())))
    clients = list(db.scalars(query.order_by(Client.name)))
    book = build_book(db, Scope(user.firm_id, None, arn_id))
    value: dict[int, Decimal] = defaultdict(Decimal)
    cost: dict[int, Decimal] = defaultdict(Decimal)
    for h in book.open:
        value[h.client_id] += h.value
        cost[h.client_id] += h.cost
    from ..services.segments import tags_by_client

    tags = tags_by_client(db, user.firm_id)
    return [client_row(c, value[c.id], cost[c.id], tags.get(c.id, [])) for c in clients]


@router.get("/clients/lookup")
def lookup(db: Db, user: Partner, q: Q = None):
    """Light list for pickers."""
    query = search(select(Client.id, Client.name, Client.pan).where(Client.firm_id == user.firm_id), q)
    return [dict(r._mapping) for r in db.execute(query.order_by(Client.name).limit(500))]


@router.get("/clients/tags")
def list_tags(db: Db, user: Partner):
    """The firm's tags, each with how many clients carry it."""
    return client_tags.firm_tags(db, user.firm_id)


# ---------------------------------------------------------------- bulk changes


@router.post("/clients/bulk/tag")
def bulk_tag(body: BulkTag, db: Db, user: Partner):
    people = fam.firm_clients(db, user, body.client_ids)
    ids = [c.id for c in people]
    try:
        added = client_tags.add(db, user.firm_id, ids, body.add)
        removed = client_tags.remove(db, user.firm_id, ids, body.remove)
    except client_tags.TagError as e:
        db.rollback()
        raise HTTPException(422, str(e)) from None
    db.commit()
    return {"clients": len(ids), "added": added, "removed": removed}


@router.post("/clients/bulk/family")
def bulk_family(body: BulkFamily, db: Db, user: Partner):
    """Move clients into a family (an existing one, or a new one they start), or out of their family."""
    people = fam.firm_clients(db, user, body.client_ids)
    if body.family_id is not None and body.new_family_name:
        raise HTTPException(422, "Choose a family or a new family name, not both")
    if body.family_id is not None:
        family = fam.get_family(db, user, body.family_id)
    elif body.new_family_name and body.new_family_name.strip():
        name = fam.clean_name(body.new_family_name)
        if fam.name_taken(db, user.firm_id, name):
            raise HTTPException(409, "A family with this name already exists")
        family = Family(firm_id=user.firm_id, name=name)
        db.add(family)
        db.flush()
    else:
        moved = fam.take_out(people)
        db.commit()
        return {"moved": moved, "family": None}
    moved = fam.move_into(db, family, people)
    db.commit()
    return {"moved": moved, "family": {"id": family.id, "name": family.name}}


# ---------------------------------------------------------------- bulk import


# The import handlers are plain `def`, so FastAPI runs them (the sheet read and thousands of rows)
# in its threadpool, not on the event loop that serves every other request.


def _read_upload(file: UploadFile) -> bytes:
    data = file.file.read(client_import.MAX_BYTES + 1)
    if len(data) > client_import.MAX_BYTES:
        raise HTTPException(413, f"The file is larger than {client_import.MAX_BYTES // (1024 * 1024)} MB")
    return data


def _plan(db, user: User, data: bytes, name: str, replace_heads: bool) -> client_import.Plan:
    try:
        return client_import.preview(db, user.firm_id, data, name, replace_heads=replace_heads)
    except client_import.ImportFileError as e:
        raise HTTPException(422, str(e)) from None


@router.get("/clients/import/template")
def import_template(user: Partner):
    return Response(client_import.template_csv(), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": 'attachment; filename="clients-template.csv"'})


@router.post("/clients/import/preview")
def import_preview(db: Db, user: Partner, file: Annotated[UploadFile, File()],
                   format: Annotated[str, Query(pattern="^(json|csv)$")] = "json", replace_heads: bool = False):
    """What importing this sheet would do, row by row. Nothing is saved. `format=csv` gives the rows
    that will not be imported, with what to fix, as a CSV. `families` lists the existing families the
    sheet adds to, their heads (and whether a head's investor login will see the new members), and
    which heads change: a row marked head replaces an existing head only with `replace_heads`."""
    plan = _plan(db, user, _read_upload(file), file.filename or "upload", replace_heads)
    if format == "csv":
        return Response(client_import.report_csv(plan), media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": 'attachment; filename="import-problems.csv"'})
    from ..services.billing import limits

    return {**plan.out(), "room": limits.room(db, user.firm_id).get("clients")}


@router.post("/clients/import")
def import_clients(request: Request, db: Db, user: Partner, file: Annotated[UploadFile, File()],
                   replace_heads: bool = False):
    """Create the sheet's new clients. Duplicates, erased investors and rows with errors are skipped
    and listed in the answer. Existing family heads stay unless `replace_heads`."""
    plan = _plan(db, user, _read_upload(file), file.filename or "upload", replace_heads)
    try:
        result = client_import.commit(db, user.firm_id, plan)
    except client_tags.TagError as e:
        db.rollback()
        raise HTTPException(422, str(e)) from None
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "Another import or edit added one of these PANs a moment ago. Preview the file again.") from None
    audit.record(db, request, "client.import", "client", None, None,
                 {"file": plan.file_name, "created": result["created"], "skipped": result["skipped"],
                  "heads_changed": result["heads_changed"]})
    db.commit()
    return result


# ---------------------------------------------------------------- one client


@router.post("/clients", status_code=201)
def create_client(body: ClientIn, db: Db, user: Partner):
    check_links(db, user, body.family_id, body.arn_id)
    data = body.model_dump(exclude={"new_family_name"})
    if body.new_family_name:
        name = fam.clean_name(body.new_family_name)
        family = Family(firm_id=user.firm_id, name=name)
        db.add(family)
        db.flush()
        data["family_id"], data["is_family_head"] = family.id, True
    if not data.get("family_id"):
        data["is_family_head"] = False
    client = Client(firm_id=user.firm_id, **data)
    db.add(client)
    try:
        db.flush()
        if client.family_id:
            family = db.get(Family, client.family_id)
            if client.is_family_head:
                fam.set_head(db, family, client)
            else:
                fam.move_into(db, family, [client])  # leads the family when it has no head yet
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "A client with this PAN already exists") from None
    return client_row(client)


def _login_state(db, login: User | None) -> str | None:
    if login is None:
        return None
    if not login.is_active:
        return "off"
    return "active" if auth_tokens.has_set_password(db, login) else "invited"


@router.get("/clients/{client_id}")
def client_detail(client_id: int, db: Db, user: CurrentUser):
    c = get_client(db, user, client_id)
    office = user.role != "client"
    members = db.scalars(select(Client).where(Client.family_id == c.family_id).order_by(Client.name)).all() if c.family_id else []
    login = db.scalar(select(User).where(User.client_id == c.id))
    ids = [m.id for m in members] or [c.id]
    def held(who):
        return dict(db.execute(
            select(Folio.held_via, func.count()).where(Folio.client_id.in_(who)).group_by(Folio.held_via)).all())
    nominees = db.scalars(select(FolioNominee).where(FolioNominee.client_id == c.id, FolioNominee.firm_id == c.firm_id)
                          .order_by(FolioNominee.folio_no, FolioNominee.position))
    joint = db.scalars(select(FolioJointHolder).where(FolioJointHolder.client_id == c.id, FolioJointHolder.firm_id == c.firm_id)
                       .order_by(FolioJointHolder.folio_no, FolioJointHolder.position))
    out = {
        **client_row(c),
        "address": c.address, "state": c.state, "pincode": c.pincode, "occupation": c.occupation, "tax_status": c.tax_status,
        "family_members": [{"id": m.id, "name": m.name, "is_family_head": m.is_family_head} for m in members],
        "bank_accounts": [bank_row(b) for b in sorted(c.bank_accounts, key=lambda b: (not b.is_default, b.id))],
        "nominees": [{"folio_no": n.folio_no, "position": n.position, "name": n.name, "relation": n.relation,
                      "share_pct": f(n.share_pct) if n.share_pct is not None else None, "dob": n.dob,
                      "guardian_name": n.guardian_name, "source": n.source} for n in nominees],
        "joint_holders": [{"folio_no": j.folio_no, "position": j.position, "name": j.name,
                           "pan": j.pan if office else mask_pan(j.pan),
                           "client_id": j.holder_client_id if office else None} for j in joint],
        "portal_login": login.email if login else None,
        "folios": {"client": held([c.id]), "family": held(ids)},
    }
    if not office and c.id != user.client_id:
        out["pan"] = mask_pan(c.pan)  # a family head reading a member: not their own record
    if office:
        # internal to the office: never in an investor's answer
        out.update({
            "notes": c.notes,
            "tags": client_tags.of_client(db, c.id),
            "portal_login_state": _login_state(db, login),
            "portal_login_verified": bool(login and login.email_verified_at),
            "can_manage_login": user.role == "partner",
        })
    return out


@router.patch("/clients/{client_id}")
def update_client(client_id: int, body: ClientPatch, db: Db, user: Partner):
    c = get_client(db, user, client_id)
    data = body.model_dump(exclude_unset=True)
    if c.pan and data.get("pan") == mask_pan(c.pan):
        data.pop("pan")  # the masked PAN a support session was shown, sent back: never saved over the real one
    if str(data.get("pan") or "").startswith("XXXXX"):
        raise HTTPException(422, "PAN must be 10 characters like ABCDE1234F")
    check_links(db, user, data.get("family_id"), data.get("arn_id"))
    record_office_edit(c, data)  # fields the office changes are kept when registrar files are imported later
    old_family = c.family_id
    for key, value in data.items():
        if key in FIELDS and not (value is None and key in NOT_BLANK):
            setattr(c, key, value)
    try:
        db.flush()
        if c.family_id is None:
            c.is_family_head = False
        elif c.family_id != old_family or data.get("is_family_head"):
            family = db.get(Family, c.family_id)
            if data.get("is_family_head"):
                fam.set_head(db, family, c)
            else:
                c.is_family_head = False
                fam.move_into(db, family, [c])
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "A client with this PAN already exists") from None
    return client_row(c)


@router.delete("/clients/{client_id}", status_code=204)
def delete_client(client_id: int, db: Db, user: Partner):
    db.delete(get_client(db, user, client_id))
    db.commit()


@router.put("/clients/{client_id}/tags")
def set_tags(client_id: int, body: TagsIn, db: Db, user: Partner):
    c = get_client(db, user, client_id)
    try:
        tags = client_tags.replace(db, user.firm_id, c.id, body.tags)
    except client_tags.TagError as e:
        db.rollback()
        raise HTTPException(422, str(e)) from None
    db.commit()
    return {"tags": tags}


# ---------------------------------------------------------------- bank accounts (shown masked)


def _bank(db, c: Client, bank_id: int) -> BankAccount:
    bank = db.get(BankAccount, bank_id)
    if bank is None or bank.client_id != c.id:
        raise HTTPException(404, "Bank account not found")
    return bank


def _only_default(c: Client, keep: BankAccount) -> None:
    for b in c.bank_accounts:
        b.is_default = b.id == keep.id


@router.post("/clients/{client_id}/banks", status_code=201)
def add_bank(client_id: int, body: BankIn, db: Db, user: Partner):
    c = get_client(db, user, client_id)
    if len(c.bank_accounts) >= 10:
        raise HTTPException(400, "A client can have at most 10 bank accounts")
    bank = BankAccount(client_id=c.id, **body.model_dump())
    c.bank_accounts.append(bank)
    db.flush()
    if body.is_default or len(c.bank_accounts) == 1:
        _only_default(c, bank)
    db.commit()
    return {"id": bank.id, **bank_row(bank)}


@router.patch("/clients/{client_id}/banks/{bank_id}")
def edit_bank(client_id: int, bank_id: int, body: BankPatch, db: Db, user: Partner):
    c = get_client(db, user, client_id)
    bank = _bank(db, c, bank_id)
    data = body.model_dump(exclude_unset=True)
    for key in ("bank_name", "account_no", "ifsc", "account_type"):
        if data.get(key) is not None:
            setattr(bank, key, data[key])
    if data.get("is_default"):
        _only_default(c, bank)
    db.commit()
    return bank_row(bank)


@router.delete("/clients/{client_id}/banks/{bank_id}", status_code=204)
def delete_bank(client_id: int, bank_id: int, db: Db, user: Partner):
    c = get_client(db, user, client_id)
    bank = _bank(db, c, bank_id)
    was_default = bank.is_default
    c.bank_accounts.remove(bank)
    db.flush()
    if was_default and c.bank_accounts:
        _only_default(c, min(c.bank_accounts, key=lambda b: b.id))
    db.commit()


# ---------------------------------------------------------------- the investor's own login (partners only)


def _login_of(db, c: Client) -> User:
    login = db.scalar(select(User).where(User.client_id == c.id))
    if login is None:
        raise HTTPException(404, f"{c.name} has no login yet")
    return login


@router.post("/clients/{client_id}/portal-login")
def set_portal_login(client_id: int, body: PortalLogin, db: Db, user: PartnerOnly):
    """Give the client their own login: they get an invite and set their own password. Nobody types a
    password for them. An existing login is refused (409): resend the invite or reset it instead."""
    c = get_client(db, user, client_id)
    email = (body.email or c.email or "").strip().lower()
    if not email:
        raise HTTPException(400, "Enter the investor's email address")
    if db.scalar(select(User.id).where(User.client_id == c.id)):
        raise HTTPException(409, "This client already has a login. Resend the invite or reset the password instead.")
    login = User(firm_id=user.firm_id, email=email, name=c.name, role="client", client_id=c.id,
                 password_hash=auth_tokens.unusable_password_hash())
    db.add(login)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "That email already has a login") from None
    row = auth_tokens.create_invite(db, login, user)
    db.commit()
    return {"ok": True, "invited": email, **email_result(db, row)}


@router.patch("/clients/{client_id}/portal-login")
def change_portal_login_email(client_id: int, body: PortalLogin, request: Request, db: Db, user: PartnerOnly):
    """Move an investor's login to another address. The new address must be proved again: a person who
    has signed in gets a verify link there; one still to accept their invite gets a fresh invite there.
    Every open link sent to the old address stops working."""
    c = get_client(db, user, client_id)
    login = _login_of(db, c)
    email = (body.email or "").strip().lower()
    if not email:
        raise HTTPException(422, "Enter the new email address")
    if email == login.email.lower():
        return {"ok": True, "email": login.email, "changed": False}
    if db.scalar(select(User.id).where(func.lower(User.email) == email, User.id != login.id)):
        raise HTTPException(409, "That email already has a login")
    old = login.email
    login.email = email
    login.email_verified_at = None
    auth_tokens.revoke_open(db, login.id, ("change_email", "reset", "invite", "verify"))
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "That email already has a login") from None
    if auth_tokens.has_set_password(db, login):
        row = auth_tokens.send_verification(db, login)
    else:
        row = auth_tokens.create_invite(db, login, user)
    audit.record(db, request, "client.portal_login_email", "user", login.id, {"email": old}, {"email": email})
    db.commit()
    return {"ok": True, "email": email, "changed": True, **email_result(db, row)}


@router.post("/clients/{client_id}/portal-login/invite")
def resend_portal_invite(client_id: int, request: Request, db: Db, user: PartnerOnly):
    """Send the invite again, to a login whose person has not chosen a password yet."""
    c = get_client(db, user, client_id)
    return send_invite_again(db, request, _login_of(db, c), user)


@router.post("/clients/{client_id}/portal-login/reset")
def reset_portal_login(client_id: int, request: Request, db: Db, user: PartnerOnly):
    """Sign the investor out everywhere and email them a link to choose a new password."""
    c = get_client(db, user, client_id)
    return reset_by_partner(db, request, _login_of(db, c), user)


# ---------------------------------------------------------------- other assets


@router.get("/clients/{client_id}/assets")
def list_assets(client_id: int, db: Db, user: CurrentUser):
    c = get_client(db, user, client_id)
    rows = db.scalars(select(OtherAsset).where(OtherAsset.client_id == c.id).order_by(OtherAsset.kind, OtherAsset.category))
    return [{"id": a.id, "kind": a.kind, "category": a.category, "name": a.name, "platform": a.platform,
             "value": f(a.value), "as_on": a.as_on} for a in rows]


@router.post("/clients/{client_id}/assets", status_code=201)
def add_asset(client_id: int, body: AssetIn, db: Db, user: CurrentUser):
    c = get_client(db, user, client_id)
    asset = OtherAsset(client_id=c.id, **{**body.model_dump(), "as_on": body.as_on or date.today()})
    db.add(asset)
    db.commit()
    return {"id": asset.id}


@router.delete("/clients/{client_id}/assets/{asset_id}", status_code=204)
def delete_asset(client_id: int, asset_id: int, db: Db, user: CurrentUser):
    c = get_client(db, user, client_id)
    asset = db.get(OtherAsset, asset_id)
    if not asset or asset.client_id != c.id:
        raise HTTPException(404, "Not found")
    db.delete(asset)
    db.commit()


@router.get("/arns")
def arns(db: Db, user: Partner):
    rows = db.scalars(select(Arn).where(Arn.firm_id == user.firm_id).order_by(Arn.is_primary.desc(), Arn.code))
    return [{"id": a.id, "code": a.code, "holder_name": a.holder_name, "euin": a.euin, "valid_till": a.valid_till,
             "is_primary": a.is_primary} for a in rows]
