"""Families: a household's clients grouped under one name, with one head.

The head matters beyond the office: an investor login of the family head sees the whole family
(deps.allowed_client_ids). So a family has at most one head, and moving a client into a family
lets that head's login see them; the web page asks before doing it.
"""

from collections import defaultdict
from decimal import Decimal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from ..deps import Db, Partner, Scope
from ..models import Client, Family, User
from ..services import access
from ..services.portfolio import build_book
from ..services.rows import f

router = APIRouter(tags=["families"])

MAX_MOVE = 5000


class FamilyIn(BaseModel):
    name: str = Field(min_length=2, max_length=160)
    member_ids: list[int] = Field(default_factory=list, max_length=MAX_MOVE)
    head_id: int | None = None


class FamilyPatch(BaseModel):
    name: str = Field(min_length=2, max_length=160)


class HeadIn(BaseModel):
    client_id: int


class MembersIn(BaseModel):
    client_ids: list[int] = Field(min_length=1, max_length=MAX_MOVE)


# ---------------------------------------------------------------- helpers (also used by clients.py)


def clean_name(name: str) -> str:
    name = " ".join(name.split())
    if len(name) < 2:
        raise HTTPException(422, "A family name needs at least 2 characters")
    return name


def get_family(db: Session, user: User, family_id: int) -> Family:
    family = db.get(Family, family_id)
    if family is None or family.firm_id != user.firm_id:
        raise HTTPException(404, "Family not found")
    return family


def firm_clients(db: Session, user: User, client_ids: list[int]) -> list[Client]:
    """The firm's clients with these ids, in the order given; 404 when any is not the firm's."""
    wanted = list(dict.fromkeys(client_ids))
    found = {c.id: c for c in db.scalars(select(Client).where(Client.firm_id == user.firm_id, Client.id.in_(wanted)))}
    if len(found) != len(wanted):
        raise HTTPException(404, "Client not found")
    return [found[i] for i in wanted]


def name_taken(db: Session, firm_id: int, name: str, but: int | None = None) -> bool:
    """Across the whole firm, also for a login that sees only some families (names are unique per firm)."""
    q = select(Family.id).where(Family.firm_id == firm_id, func.lower(Family.name) == name.lower())
    if but is not None:
        q = q.where(Family.id != but)
    with access.unscoped(db):
        return db.scalar(q.limit(1)) is not None


def set_head(db: Session, family: Family, client: Client) -> None:
    db.execute(update(Client).where(Client.family_id == family.id, Client.id != client.id).values(is_family_head=False))
    client.family_id = family.id
    client.is_family_head = True


def move_into(db: Session, family: Family, clients: list[Client]) -> int:
    """Move `clients` into `family` as members. A family left with no head gets the first of them as
    its head. Returns how many changed family."""
    moved = 0
    for c in clients:
        if c.family_id != family.id:
            c.family_id = family.id
            c.is_family_head = False
            moved += 1
    db.flush()
    has_head = db.scalar(select(func.count()).select_from(Client).where(
        Client.family_id == family.id, Client.is_family_head.is_(True)))
    if not has_head and clients:
        clients[0].is_family_head = True
    return moved


def take_out(clients: list[Client]) -> int:
    moved = 0
    for c in clients:
        if c.family_id is not None:
            c.family_id = None
            c.is_family_head = False
            moved += 1
    return moved


def family_row(fam: Family, members: list[Client], aum: dict[int, Decimal] | None = None) -> dict:
    head = next((m for m in members if m.is_family_head), None)
    out = {"id": fam.id, "name": fam.name, "members": len(members),
           "head": {"id": head.id, "name": head.name} if head else None}
    if aum is not None:
        out["aum"] = f(sum((aum.get(m.id, Decimal(0)) for m in members), Decimal(0)))
    return out


# ---------------------------------------------------------------- endpoints


@router.get("/families")
def families(db: Db, user: Partner, values: bool = False):
    """Every family of the firm with its member count and head; `values=true` adds each family's AUM."""
    fams = list(db.scalars(select(Family).where(Family.firm_id == user.firm_id).order_by(Family.name)))
    members: dict[int, list[Client]] = defaultdict(list)
    for c in db.scalars(select(Client).where(Client.firm_id == user.firm_id, Client.family_id.is_not(None)).order_by(Client.name)):
        members[c.family_id].append(c)
    aum = None
    if values:
        aum = defaultdict(Decimal)
        for h in build_book(db, Scope(user.firm_id, None, None)).open:
            aum[h.client_id] += h.value
    return [family_row(fam, members[fam.id], aum) for fam in fams]


@router.get("/families/{family_id}")
def family_detail(family_id: int, db: Db, user: Partner):
    fam = get_family(db, user, family_id)
    members = list(db.scalars(select(Client).where(Client.family_id == fam.id).order_by(Client.is_family_head.desc(), Client.name)))
    ids = [m.id for m in members]
    aum: dict[int, Decimal] = defaultdict(Decimal)
    if ids:
        for h in build_book(db, Scope(user.firm_id, ids, None)).open:
            aum[h.client_id] += h.value
    logins = set(db.scalars(select(User.client_id).where(User.client_id.in_(ids), User.is_active.is_(True)))) if ids else set()
    return {
        **family_row(fam, members, aum),
        "people": [{"id": m.id, "name": m.name, "pan": m.pan, "city": m.city, "is_family_head": m.is_family_head,
                    "aum": f(aum.get(m.id, Decimal(0))), "has_login": m.id in logins} for m in members],
    }


@router.post("/families", status_code=201)
def create_family(body: FamilyIn, db: Db, user: Partner):
    name = clean_name(body.name)
    if name_taken(db, user.firm_id, name):
        raise HTTPException(409, "A family with this name already exists")
    fam = Family(firm_id=user.firm_id, name=name)
    db.add(fam)
    db.flush()
    people = firm_clients(db, user, body.member_ids) if body.member_ids else []
    if body.head_id is not None:
        head = firm_clients(db, user, [body.head_id])[0]
        if head.id not in {p.id for p in people}:
            people.insert(0, head)
        else:
            people = [head] + [p for p in people if p.id != head.id]
    move_into(db, fam, people)
    if people:
        set_head(db, fam, people[0])
    db.commit()
    return family_detail(fam.id, db, user)


@router.patch("/families/{family_id}")
def rename_family(family_id: int, body: FamilyPatch, db: Db, user: Partner):
    fam = get_family(db, user, family_id)
    name = clean_name(body.name)
    if name_taken(db, user.firm_id, name, but=fam.id):
        raise HTTPException(409, "A family with this name already exists")
    fam.name = name
    db.commit()
    return {"id": fam.id, "name": fam.name}


@router.put("/families/{family_id}/head")
def make_head(family_id: int, body: HeadIn, db: Db, user: Partner):
    """Make a member the head; whoever led the family before becomes a member."""
    fam = get_family(db, user, family_id)
    client = firm_clients(db, user, [body.client_id])[0]
    if client.family_id != fam.id:
        raise HTTPException(400, f"{client.name} is not in this family. Move them in first.")
    set_head(db, fam, client)
    db.commit()
    return family_detail(fam.id, db, user)


@router.post("/families/{family_id}/members")
def add_members(family_id: int, body: MembersIn, db: Db, user: Partner):
    """Move clients into this family, out of whichever family they were in."""
    fam = get_family(db, user, family_id)
    people = firm_clients(db, user, body.client_ids)
    moved = move_into(db, fam, people)
    db.commit()
    return {"moved": moved, **family_detail(fam.id, db, user)}


@router.delete("/families/{family_id}/members/{client_id}")
def remove_member(family_id: int, client_id: int, db: Db, user: Partner):
    fam = get_family(db, user, family_id)
    client = firm_clients(db, user, [client_id])[0]
    if client.family_id != fam.id:
        raise HTTPException(404, "Not in this family")
    take_out([client])
    db.commit()
    return family_detail(fam.id, db, user)


@router.delete("/families/{family_id}", status_code=204)
def delete_family(family_id: int, db: Db, user: Partner):
    """The family goes; its members stay as clients without a family."""
    fam = get_family(db, user, family_id)
    db.execute(update(Client).where(Client.family_id == fam.id).values(family_id=None, is_family_head=False))
    db.delete(fam)
    db.commit()
