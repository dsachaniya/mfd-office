from collections import defaultdict
from datetime import date
from decimal import Decimal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError

from ..deps import CurrentUser, Db, Partner, Scope, get_client
from ..models import Arn, BankAccount, Client, Family, Mandate, OtherAsset, User
from ..security import hash_password
from ..services.portfolio import build_book
from ..services.rows import f

router = APIRouter(tags=["clients"])

FIELDS = ("name", "pan", "email", "mobile", "dob", "anniversary", "address", "city", "occupation", "tax_status",
          "risk_profile", "kyc_status", "family_id", "arn_id", "is_family_head", "notes")


class ClientIn(BaseModel):
    name: str = Field(min_length=2, max_length=160)
    pan: str | None = Field(default=None, pattern=r"^[A-Z]{5}[0-9]{4}[A-Z]$")
    email: str | None = None
    mobile: str | None = None
    dob: date | None = None
    anniversary: date | None = None
    address: str | None = None
    city: str | None = None
    occupation: str | None = None
    tax_status: str = "Individual"
    risk_profile: str | None = None
    kyc_status: str = "pending"
    family_id: int | None = None
    new_family_name: str | None = None
    arn_id: int | None = None
    is_family_head: bool = False
    notes: str | None = None


class ClientPatch(ClientIn):
    name: str | None = None
    tax_status: str | None = None
    kyc_status: str | None = None
    is_family_head: bool | None = None


class BankIn(BaseModel):
    bank_name: str
    account_no: str = Field(min_length=6, max_length=30)
    ifsc: str = Field(pattern=r"^[A-Z]{4}0[A-Z0-9]{6}$")
    account_type: str = "Savings"
    is_default: bool = False


class AssetIn(BaseModel):
    kind: str = Field(pattern="^(asset|liability)$")
    category: str
    name: str
    value: Decimal = Field(gt=0)
    as_on: date | None = None


class PortalLogin(BaseModel):
    email: str
    password: str = Field(min_length=10)


def mask(account_no: str) -> str:
    return "•" * max(len(account_no) - 4, 0) + account_no[-4:]


def client_row(c: Client, value: Decimal | None = None, cost: Decimal | None = None) -> dict:
    return {
        "id": c.id, "name": c.name, "pan": c.pan, "email": c.email, "mobile": c.mobile, "dob": c.dob,
        "anniversary": c.anniversary, "city": c.city, "family_id": c.family_id,
        "family": c.family.name if c.family else None, "arn_id": c.arn_id, "arn": c.arn.code if c.arn else None,
        "risk_profile": c.risk_profile, "kyc_status": c.kyc_status, "bse_status": c.bse_status,
        "nse_status": c.nse_status, "is_family_head": c.is_family_head,
        "value": f(value) if value is not None else None, "cost": f(cost) if cost is not None else None,
    }


def check_links(db, user: User, family_id: int | None, arn_id: int | None) -> None:
    if family_id:
        family = db.get(Family, family_id)
        if not family or family.firm_id != user.firm_id:
            raise HTTPException(400, "Family not found")
    if arn_id:
        arn = db.get(Arn, arn_id)
        if not arn or arn.firm_id != user.firm_id:
            raise HTTPException(400, "ARN not found")


@router.get("/clients")
def list_clients(db: Db, user: Partner, q: str | None = None, family_id: int | None = None, arn_id: int | None = None):
    query = select(Client).where(Client.firm_id == user.firm_id)
    if q:
        like = f"%{q.strip()}%"
        query = query.where(or_(Client.name.ilike(like), Client.pan.ilike(like), Client.email.ilike(like), Client.mobile.ilike(like)))
    if family_id:
        query = query.where(Client.family_id == family_id)
    if arn_id:
        query = query.where(Client.arn_id == arn_id)
    clients = list(db.scalars(query.order_by(Client.name)))
    book = build_book(db, Scope(user.firm_id, None, arn_id))
    value: dict[int, Decimal] = defaultdict(Decimal)
    cost: dict[int, Decimal] = defaultdict(Decimal)
    for h in book.open:
        value[h.client_id] += h.value
        cost[h.client_id] += h.cost
    return [client_row(c, value[c.id], cost[c.id]) for c in clients]


@router.get("/clients/lookup")
def lookup(db: Db, user: Partner, q: str = ""):
    """Light list for pickers."""
    query = select(Client.id, Client.name, Client.pan, Client.bse_status, Client.nse_status).where(Client.firm_id == user.firm_id)
    if q:
        query = query.where(or_(Client.name.ilike(f"%{q}%"), Client.pan.ilike(f"%{q}%")))
    return [dict(r._mapping) for r in db.execute(query.order_by(Client.name).limit(500))]


@router.post("/clients", status_code=201)
def create_client(body: ClientIn, db: Db, user: Partner):
    check_links(db, user, body.family_id, body.arn_id)
    data = body.model_dump(exclude={"new_family_name"})
    if body.new_family_name:
        family = Family(firm_id=user.firm_id, name=body.new_family_name.strip())
        db.add(family)
        db.flush()
        data["family_id"], data["is_family_head"] = family.id, True
    client = Client(firm_id=user.firm_id, **data)
    db.add(client)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "A client with this PAN already exists") from None
    return client_row(client)


@router.get("/clients/{client_id}")
def client_detail(client_id: int, db: Db, user: CurrentUser):
    c = get_client(db, user, client_id)
    members = db.scalars(select(Client).where(Client.family_id == c.family_id).order_by(Client.name)).all() if c.family_id else []
    mandates = db.scalars(select(Mandate).where(Mandate.client_id == c.id)).all()
    login = db.scalar(select(User).where(User.client_id == c.id))
    return {
        **client_row(c),
        "address": c.address, "occupation": c.occupation, "tax_status": c.tax_status, "notes": c.notes,
        "bse_client_code": c.bse_client_code, "nse_iin": c.nse_iin,
        "family_members": [{"id": m.id, "name": m.name, "is_family_head": m.is_family_head} for m in members],
        "bank_accounts": [
            {"id": b.id, "bank_name": b.bank_name, "account_no": mask(b.account_no), "ifsc": b.ifsc,
             "account_type": b.account_type, "is_default": b.is_default}
            for b in c.bank_accounts
        ],
        "mandates": [
            {"id": m.id, "platform": m.platform, "mandate_type": m.mandate_type, "amount_limit": f(m.amount_limit),
             "status": m.status, "umrn": m.umrn, "bank": m.bank_account.bank_name}
            for m in mandates
        ],
        "portal_login": login.email if login else None,
    }


@router.patch("/clients/{client_id}")
def update_client(client_id: int, body: ClientPatch, db: Db, user: Partner):
    c = get_client(db, user, client_id)
    data = body.model_dump(exclude_unset=True, exclude={"new_family_name"})
    check_links(db, user, data.get("family_id"), data.get("arn_id"))
    for key, value in data.items():
        if key in FIELDS and not (value is None and key in ("name", "tax_status", "kyc_status", "is_family_head")):
            setattr(c, key, value)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "A client with this PAN already exists") from None
    return client_row(c)


@router.delete("/clients/{client_id}", status_code=204)
def delete_client(client_id: int, db: Db, user: Partner):
    db.delete(get_client(db, user, client_id))
    db.commit()


@router.post("/clients/{client_id}/banks", status_code=201)
def add_bank(client_id: int, body: BankIn, db: Db, user: Partner):
    c = get_client(db, user, client_id)
    if body.is_default or not c.bank_accounts:
        for b in c.bank_accounts:
            b.is_default = False
        body.is_default = True
    bank = BankAccount(client_id=c.id, **body.model_dump())
    db.add(bank)
    db.commit()
    return {"id": bank.id}


@router.post("/clients/{client_id}/portal-login")
def set_portal_login(client_id: int, body: PortalLogin, db: Db, user: Partner):
    """Create the client's own login, or reset its password."""
    c = get_client(db, user, client_id)
    email = body.email.strip().lower()
    login = db.scalar(select(User).where(User.client_id == c.id))
    if login:
        login.email, login.password_hash, login.is_active = email, hash_password(body.password), True
    else:
        db.add(User(firm_id=user.firm_id, email=email, name=c.name, role="client", client_id=c.id,
                    password_hash=hash_password(body.password)))
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "That email already has a login") from None
    return {"ok": True}


@router.get("/clients/{client_id}/assets")
def list_assets(client_id: int, db: Db, user: CurrentUser):
    c = get_client(db, user, client_id)
    rows = db.scalars(select(OtherAsset).where(OtherAsset.client_id == c.id).order_by(OtherAsset.kind, OtherAsset.category))
    return [{"id": a.id, "kind": a.kind, "category": a.category, "name": a.name, "value": f(a.value), "as_on": a.as_on} for a in rows]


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


@router.get("/families")
def families(db: Db, user: Partner):
    rows = db.scalars(select(Family).where(Family.firm_id == user.firm_id).order_by(Family.name))
    return [{"id": fam.id, "name": fam.name, "members": len(fam.members)} for fam in rows]


@router.get("/arns")
def arns(db: Db, user: Partner):
    rows = db.scalars(select(Arn).where(Arn.firm_id == user.firm_id).order_by(Arn.is_primary.desc(), Arn.code))
    return [{"id": a.id, "code": a.code, "holder_name": a.holder_name, "euin": a.euin, "valid_till": a.valid_till,
             "is_primary": a.is_primary} for a in rows]
