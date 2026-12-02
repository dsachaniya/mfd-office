"""Goals: what a client is saving for, which holdings are earmarked for it, and
whether the money in place will get there. The maths is in services/goals.py.

Office users see every goal of the firm; an investor sees and edits the goals of
their own family (get_client / ClientScope decide that), and cannot delete one.

Goals count everything the family owns (Scope.held = "all"): a fund bought elsewhere can be
earmarked as well as one bought through the firm, and so can part of an asset outside mutual
funds (a fixed deposit, PPF, gold …), which grows at its own expected return.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..deps import ClientScope, CurrentUser, Db, Partner, Scope, allowed_client_ids, get_client
from ..model_parts.planning import GoalAssetMapping
from ..models import Client, Family, Folio, Goal, GoalMapping, OtherAsset, Scheme, Sip, Transaction, User
from ..services import goals as maths
from ..services.portfolio import Book, Holding, build_book
from ..services.rows import amc_names, f, holding_row

router = APIRouter(prefix="/goals", tags=["goals"])

Kind = Literal["retirement", "education", "marriage", "house", "car", "vehicle", "travel", "vacation", "general", "other"]
Priority = Literal["High", "Medium", "Low"]
Status = Literal["active", "achieved", "dropped"]

# Instalments a month for each SIP frequency.
PER_MONTH = {"Monthly": 1.0, "Weekly": 52 / 12, "Fortnightly": 26 / 12, "Daily": 21.0, "Quarterly": 1 / 3,
             "Half-yearly": 1 / 6, "Yearly": 1 / 12}


class GoalIn(BaseModel):
    client_id: int
    kind: Kind
    name: str = Field(min_length=2, max_length=160)
    present_cost: Decimal = Field(gt=0, le=Decimal("9999999999999"))
    target_date: date
    inflation: Decimal = Field(default=Decimal(6), ge=0, le=30)
    expected_return: Decimal = Field(default=Decimal(12), ge=0, le=40)
    priority: Priority = "Medium"
    status: Status = "active"
    notes: str | None = None


class GoalPatch(BaseModel):
    kind: Kind | None = None
    name: str | None = Field(default=None, min_length=2, max_length=160)
    present_cost: Decimal | None = Field(default=None, gt=0, le=Decimal("9999999999999"))
    target_date: date | None = None
    inflation: Decimal | None = Field(default=None, ge=0, le=30)
    expected_return: Decimal | None = Field(default=None, ge=0, le=40)
    priority: Priority | None = None
    status: Status | None = None
    notes: str | None = None


class MappingIn(BaseModel):
    folio_id: int
    scheme_id: int
    allocation_pct: Decimal = Field(default=Decimal(100), gt=0, le=100)


class MappingPatch(BaseModel):
    allocation_pct: Decimal = Field(gt=0, le=100)


class AssetMappingIn(BaseModel):
    other_asset_id: int
    allocation_pct: Decimal = Field(default=Decimal(100), gt=0, le=100)
    expected_return: Decimal | None = Field(default=None, ge=0, le=40)  # None: the goal's own


class AssetMappingPatch(BaseModel):
    allocation_pct: Decimal | None = Field(default=None, gt=0, le=100)
    expected_return: Decimal | None = Field(default=None, ge=0, le=40)


# Everything the family owns, wherever it was bought.
HELD = "all"


# ------------------------------------------------------------ reading the book

@dataclass
class Ctx:
    """The holdings and running SIPs the goals in hand can draw on."""

    db: Session
    today: date
    book: Book
    holdings: dict[tuple[int, int], Holding]
    sips: list[Sip]
    clients: dict[int, Client]
    amcs: dict[int, str]
    # goal id -> its earmarked other assets, filled by load_assets
    assets: dict[int, list[tuple[GoalAssetMapping, OtherAsset]]] = field(default_factory=dict)

    def client_dicts(self) -> dict[int, dict]:
        return {c.id: {"name": c.name} for c in self.clients.values()}


def family_ids(db: Session, client: Client) -> list[int]:
    """The client and everyone in their family."""
    if not client.family_id:
        return [client.id]
    return list(db.scalars(select(Client.id).where(Client.family_id == client.family_id, Client.firm_id == client.firm_id)))


def context(db: Session, firm_id: int, client_ids: list[int] | None) -> Ctx:
    """client_ids None = the whole firm. Pass whole families, since a goal may use a relative's holding."""
    book = build_book(db, Scope(firm_id, client_ids, None, HELD))
    sips = select(Sip).where(Sip.firm_id == firm_id, Sip.status == "active", Sip.kind == "SIP")
    clients = select(Client).where(Client.firm_id == firm_id)
    if client_ids is not None:
        sips = sips.where(Sip.client_id.in_(client_ids))
        clients = clients.where(Client.id.in_(client_ids))
    return Ctx(
        db=db, today=date.today(), book=book,
        holdings={(h.folio_id, h.scheme_id): h for h in book.holdings},
        sips=list(db.scalars(sips)),
        clients={c.id: c for c in db.scalars(clients)},
        amcs=amc_names(db),
    )


def context_for(db: Session, goals: list[Goal], firm_id: int) -> Ctx:
    ids: set[int] = set()
    for client in {g.client_id: g.client for g in goals}.values():
        ids.update(family_ids(db, client))
    return context(db, firm_id, sorted(ids))


def load_assets(ctx: Ctx, goals: list[Goal]) -> None:
    """The other assets earmarked for these goals, in one query."""
    ids = [g.id for g in goals if g.id not in ctx.assets]
    if not ids:
        return
    for g in ids:
        ctx.assets[g] = []
    rows = ctx.db.execute(
        select(GoalAssetMapping, OtherAsset)
        .join(OtherAsset, OtherAsset.id == GoalAssetMapping.other_asset_id)
        .where(GoalAssetMapping.goal_id.in_(ids))
        .order_by(GoalAssetMapping.id)
    )
    for m, asset in rows:
        ctx.assets[m.goal_id].append((m, asset))


def asset_rate(m: GoalAssetMapping, goal: Goal) -> float:
    return float(m.expected_return if m.expected_return is not None else goal.expected_return)


def asset_rows(ctx: Ctx, goal: Goal) -> list[dict]:
    load_assets(ctx, [goal])
    names = {c.id: c.name for c in ctx.clients.values()}
    out = []
    for m, a in ctx.assets.get(goal.id, []):
        out.append({
            "id": m.id, "other_asset_id": a.id, "client_id": a.client_id,
            "client": names.get(a.client_id) or (ctx.db.get(Client, a.client_id).name if a.client_id else None),
            "category": a.category, "name": a.name, "platform": a.platform, "value": f(a.value), "as_on": a.as_on,
            "allocation_pct": float(m.allocation_pct),
            "allocated_value": round(float(a.value) * float(m.allocation_pct) / 100, 2),
            "expected_return": asset_rate(m, goal), "own_return": m.expected_return is not None,
        })
    return sorted(out, key=lambda r: -r["allocated_value"])


def sip_legs(ctx: Ctx, m: GoalMapping) -> list[maths.SipLeg]:
    """Active SIPs into the mapped holding, scaled by its allocation %, as rupees a month."""
    folio = ctx.book.folios.get(m.folio_id)
    share = float(m.allocation_pct) / 100
    legs: list[maths.SipLeg] = []
    for s in ctx.sips:
        if s.scheme_id != m.scheme_id:
            continue
        same_folio = s.folio_id == m.folio_id or (s.folio_id is None and folio is not None and s.client_id == folio.client_id)
        if not same_folio or s.start_date > ctx.today or (s.end_date and s.end_date < ctx.today):
            continue
        left = maths.months_between(ctx.today, s.end_date) + 1 if s.end_date else None
        legs.append((float(s.amount) * PER_MONTH.get(s.frequency, 1.0) * share, left))
    return legs


HOLDING_KEYS = ("client_id", "client", "folio_id", "folio_no", "held_via", "platform", "scheme_id", "scheme", "category", "value")


def mapping_rows(ctx: Ctx, goal: Goal) -> list[dict]:
    rows = []
    clients = ctx.client_dicts()
    for m in goal.mappings:
        h = ctx.holdings.get((m.folio_id, m.scheme_id))
        share = float(m.allocation_pct) / 100
        if h is not None:
            base = holding_row(ctx.book, h, clients, ctx.amcs)
            row = {k: base[k] for k in HOLDING_KEYS}
        else:  # mapped, but no transaction left in the book
            scheme, folio = ctx.db.get(Scheme, m.scheme_id), ctx.db.get(Folio, m.folio_id)
            row = {"client_id": folio.client_id if folio else None, "client": None, "folio_id": m.folio_id,
                   "folio_no": folio.folio_no if folio else None, "held_via": folio.held_via if folio else None,
                   "platform": folio.platform if folio and folio.held_via == "external" else None, "scheme_id": m.scheme_id,
                   "scheme": scheme.name if scheme else None, "category": scheme.category if scheme else None, "value": 0.0}
        rows.append({
            "id": m.id, **row, "allocation_pct": float(m.allocation_pct),
            "allocated_value": round((row["value"] or 0) * share, 2),
            "sip_monthly": round(sum(a for a, _ in sip_legs(ctx, m)), 2),
        })
    return sorted(rows, key=lambda r: -r["allocated_value"])


def goal_row(ctx: Ctx, goal: Goal, series: bool = False) -> dict:
    mapped = mapping_rows(ctx, goal)
    others = asset_rows(ctx, goal)
    corpus = sum(r["allocated_value"] for r in mapped)
    legs = [leg for m in goal.mappings for leg in sip_legs(ctx, m)]
    assets = [(r["allocated_value"], r["expected_return"]) for r in others]
    analysis = maths.analyse(float(goal.present_cost), goal.target_date, float(goal.inflation), float(goal.expected_return),
                             corpus, legs, ctx.today, series=series, assets=assets)
    owner = goal.client
    return {
        "id": goal.id, "client_id": goal.client_id, "client": owner.name, "family_id": owner.family_id,
        "family": owner.family.name if owner.family else None,
        "kind": goal.kind, "name": goal.name, "present_cost": f(goal.present_cost), "target_date": goal.target_date,
        "target_year": goal.target_date.year, "inflation": float(goal.inflation),
        "expected_return": float(goal.expected_return), "priority": goal.priority, "status": goal.status,
        "notes": goal.notes,
        # what to show as the goal's state: a goal marked achieved or dropped keeps that, otherwise the maths decides
        "progress": goal.status if goal.status in ("achieved", "dropped") else analysis["status"],
        "mappings": mapped,
        "asset_mappings": others,
        "analysis": analysis,
    }


def scoped_goals(db: Session, scope: Scope) -> list[Goal]:
    q = select(Goal).join(Client, Client.id == Goal.client_id).where(Client.firm_id == scope.firm_id)
    if scope.client_ids is not None:
        q = q.where(Goal.client_id.in_(scope.client_ids))
    if scope.arn_id is not None:
        q = q.where(Client.arn_id == scope.arn_id)
    return list(db.scalars(q.order_by(Goal.target_date, Goal.id)))


def rows_for(db: Session, scope: Scope, goals: list[Goal], series: bool = False) -> tuple[Ctx, list[dict]]:
    ctx = context(db, scope.firm_id, None) if scope.client_ids is None else context_for(db, goals, scope.firm_id)
    load_assets(ctx, goals)
    return ctx, [goal_row(ctx, g, series) for g in goals]


def totals(rows: list[dict]) -> dict:
    live = [r for r in rows if r["status"] != "dropped"]
    cost = sum(r["analysis"]["future_cost"] for r in live)
    return {
        "goals": len(live),
        "present_cost": round(sum(r["present_cost"] for r in live), 2),
        "future_cost": round(cost, 2),
        "funded_today": round(sum(r["analysis"]["current_value"] for r in live), 2),
        "projected": round(sum(r["analysis"]["projected"] for r in live), 2),
        "shortfall": round(sum(r["analysis"]["shortfall"] for r in live), 2),
        "sip_monthly": round(sum(r["analysis"]["sip_monthly"] for r in live), 2),
        "additional_sip": round(sum(r["analysis"]["additional_sip"] or 0 for r in live), 2),
        "lumpsum_needed": round(sum(r["analysis"]["lumpsum_needed"] for r in live), 2),
        # each goal counts for at most 100%, so one over-funded goal cannot hide the others
        "avg_funded_pct": round(sum(min(r["analysis"]["funded_pct"], 100) for r in live) / len(live), 2) if live else None,
    }


# ------------------------------------------------------------ checks

def get_goal(db: Session, user: User, goal_id: int) -> Goal:
    goal = db.get(Goal, goal_id)
    if not goal:
        raise HTTPException(404, "Goal not found")
    try:
        get_client(db, user, goal.client_id)
    except HTTPException:
        raise HTTPException(404, "Goal not found") from None
    return goal


def allocated_elsewhere(db: Session, folio_id: int, scheme_id: int, skip_goal_id: int | None = None) -> Decimal:
    """Allocation % of one holding already given to goals that are not dropped."""
    q = (
        select(func.coalesce(func.sum(GoalMapping.allocation_pct), 0))
        .join(Goal, Goal.id == GoalMapping.goal_id)
        .where(GoalMapping.folio_id == folio_id, GoalMapping.scheme_id == scheme_id, Goal.status != "dropped")
    )
    if skip_goal_id is not None:
        q = q.where(GoalMapping.goal_id != skip_goal_id)
    return Decimal(db.scalar(q))


def check_allocation(db: Session, goal: Goal, folio_id: int, scheme_id: int, pct: Decimal) -> None:
    used = allocated_elsewhere(db, folio_id, scheme_id, goal.id)
    if used + pct > 100:
        raise HTTPException(400, f"Other goals already use {used.normalize():f}% of this holding; at most {(100 - used).normalize():f}% is free")


def asset_allocated_elsewhere(db: Session, other_asset_id: int, skip_goal_id: int | None = None) -> Decimal:
    """Allocation % of one other asset already given to goals that are not dropped."""
    q = (
        select(func.coalesce(func.sum(GoalAssetMapping.allocation_pct), 0))
        .join(Goal, Goal.id == GoalAssetMapping.goal_id)
        .where(GoalAssetMapping.other_asset_id == other_asset_id, Goal.status != "dropped")
    )
    if skip_goal_id is not None:
        q = q.where(GoalAssetMapping.goal_id != skip_goal_id)
    return Decimal(db.scalar(q))


def check_asset_allocation(db: Session, goal: Goal, other_asset_id: int, pct: Decimal) -> None:
    used = asset_allocated_elsewhere(db, other_asset_id, goal.id)
    if used + pct > 100:
        raise HTTPException(400, f"Other goals already use {used.normalize():f}% of this asset; at most {(100 - used).normalize():f}% is free")


def goal_asset_mappings(db: Session, goal: Goal) -> list[GoalAssetMapping]:
    return list(db.scalars(select(GoalAssetMapping).where(GoalAssetMapping.goal_id == goal.id).order_by(GoalAssetMapping.id)))


def mappable_ids(db: Session, user: User, goal: Goal) -> list[int]:
    """Clients whose holdings may be mapped: the goal's client and family, within what the caller may see."""
    ids = family_ids(db, goal.client)
    allowed = allowed_client_ids(db, user)
    return ids if allowed is None else [i for i in ids if i in allowed]


def get_mapping(db: Session, goal: Goal, mapping_id: int) -> GoalMapping:
    mapping = db.get(GoalMapping, mapping_id)
    if not mapping or mapping.goal_id != goal.id:
        raise HTTPException(404, "Mapping not found")
    return mapping


def get_asset_mapping(db: Session, goal: Goal, mapping_id: int) -> GoalAssetMapping:
    mapping = db.get(GoalAssetMapping, mapping_id)
    if not mapping or mapping.goal_id != goal.id:
        raise HTTPException(404, "Mapping not found")
    return mapping


def detail(db: Session, user: User, goal: Goal) -> dict:
    ctx = context_for(db, [goal], user.firm_id)
    return goal_row(ctx, goal, series=True)


# ------------------------------------------------------------ lists and summaries

@router.get("")
def list_goals(db: Db, scope: ClientScope):
    """Every goal in scope with its analysis (no chart series)."""
    return rows_for(db, scope, scoped_goals(db, scope))[1]


@router.post("", status_code=201)
def create_goal(body: GoalIn, db: Db, user: CurrentUser):
    client = get_client(db, user, body.client_id)
    goal = Goal(**body.model_dump())
    goal.client_id = client.id
    db.add(goal)
    db.commit()
    return detail(db, user, goal)


@router.get("/dashboard")
def dashboard(db: Db, scope: ClientScope):
    goals = scoped_goals(db, scope)
    ctx, rows = rows_for(db, scope, goals)
    live = [r for r in rows if r["status"] != "dropped"]
    by_status = {k: 0 for k in ("achieved", "on_track", "behind", "dropped")}
    for r in rows:
        by_status[r["progress"]] += 1
    by_kind: dict[str, dict] = {}
    for r in live:
        k = by_kind.setdefault(r["kind"], {"kind": r["kind"], "goals": 0, "future_cost": 0.0, "projected": 0.0})
        k["goals"] += 1
        k["future_cost"] = round(k["future_cost"] + r["analysis"]["future_cost"], 2)
        k["projected"] = round(k["projected"] + r["analysis"]["projected"], 2)

    def brief(r: dict) -> dict:
        a = r["analysis"]
        return {"id": r["id"], "client_id": r["client_id"], "client": r["client"], "name": r["name"], "kind": r["kind"],
                "target_date": r["target_date"], "months_to_go": a["months_to_go"], "future_cost": a["future_cost"],
                "projected": a["projected"], "funded_pct": a["funded_pct"], "shortfall": a["shortfall"],
                "additional_sip": a["additional_sip"], "lumpsum_needed": a["lumpsum_needed"], "progress": r["progress"]}

    # clients with money invested and no goal of their own
    value: dict[int, Decimal] = defaultdict(Decimal)
    if scope.client_ids is None:
        book = ctx.book
    else:
        book = build_book(db, Scope(scope.firm_id, scope.client_ids, None, HELD))
    for h in book.open:
        value[h.client_id] += h.value
    people = select(Client).where(Client.firm_id == scope.firm_id)
    if scope.client_ids is not None:
        people = people.where(Client.id.in_(scope.client_ids))
    if scope.arn_id is not None:
        people = people.where(Client.arn_id == scope.arn_id)
    own = {g.client_id for g in goals if g.status != "dropped"}
    family_goals: dict[int, int] = defaultdict(int)
    for g in goals:
        if g.status != "dropped" and g.client.family_id:
            family_goals[g.client.family_id] += 1
    no_goal = [
        {"client_id": c.id, "client": c.name, "family": c.family.name if c.family else None, "value": f(value[c.id]),
         "family_goals": family_goals.get(c.family_id, 0) if c.family_id else 0}
        for c in db.scalars(people.order_by(Client.name))
        if c.id not in own and value[c.id] > 0
    ]
    return {
        "as_on": ctx.today,
        **totals(rows),
        "by_status": by_status,
        "by_kind": sorted(by_kind.values(), key=lambda k: -k["future_cost"]),
        "behind": sorted((brief(r) for r in live if r["progress"] == "behind"), key=lambda r: -r["shortfall"]),
        "due_soon": sorted((brief(r) for r in live if r["progress"] != "achieved" and r["analysis"]["months_to_go"] <= 36),
                           key=lambda r: r["target_date"]),
        "clients_without_goal": sorted(no_goal, key=lambda r: -(r["value"] or 0)),
    }


@router.get("/report")
def report(db: Db, user: CurrentUser, scope: ClientScope, client_id: int | None = None, family_id: int | None = None):
    """All the goals of one client or one family with the full analysis, for a printable page.
    An investor who names neither gets their own family."""
    if scope.client_ids is None:
        raise HTTPException(400, "Choose a client or a family")
    goals = [g for g in scoped_goals(db, scope) if g.status != "dropped"]
    _, rows = rows_for(db, scope, goals, series=True)
    whole_family = client_id is None
    if client_id is not None:
        subject = db.get(Client, client_id)
    elif family_id is None and user.client_id:
        subject = db.get(Client, user.client_id)
    else:
        subject = None
    family = db.get(Family, family_id) if whole_family and family_id is not None else (subject.family if subject else None)
    return {
        "as_on": date.today(),
        "scope": "family" if whole_family else "client",
        "client_id": subject.id if subject else None,
        "client": subject.name if subject else None,
        "family_id": family.id if family else None,
        "family": family.name if family else None,
        "title": (family.name if whole_family and family else subject.name if subject else "Goals"),
        "members": len(scope.client_ids),
        "goals": rows,
        "totals": totals(rows),
    }


# ------------------------------------------------------------ one goal

@router.get("/{goal_id}")
def read_goal(goal_id: int, db: Db, user: CurrentUser):
    """The goal, its mapped holdings, the analysis and the year-by-year projection."""
    return detail(db, user, get_goal(db, user, goal_id))


@router.patch("/{goal_id}")
def update_goal(goal_id: int, body: GoalPatch, db: Db, user: CurrentUser):
    goal = get_goal(db, user, goal_id)
    data = body.model_dump(exclude_unset=True)
    reviving = goal.status == "dropped" and data.get("status") in ("active", "achieved")
    for key, value in data.items():
        if value is None and key != "notes":
            continue
        setattr(goal, key, value)
    if reviving:  # its holdings may have been given to other goals meanwhile
        db.flush()
        for m in goal.mappings:
            check_allocation(db, goal, m.folio_id, m.scheme_id, m.allocation_pct)
        for am in goal_asset_mappings(db, goal):
            check_asset_allocation(db, goal, am.other_asset_id, am.allocation_pct)
    db.commit()
    return detail(db, user, goal)


@router.delete("/{goal_id}", status_code=204)
def delete_goal(goal_id: int, db: Db, user: Partner):
    db.delete(get_goal(db, user, goal_id))
    db.commit()


@router.get("/{goal_id}/mappable")
def mappable(goal_id: int, db: Db, user: CurrentUser):
    """Holdings of the goal's client and family that can be earmarked, with the % still free."""
    goal = get_goal(db, user, goal_id)
    ids = mappable_ids(db, user, goal)
    book = build_book(db, Scope(user.firm_id, ids, None, HELD))
    clients = {c.id: {"name": c.name} for c in db.scalars(select(Client).where(Client.id.in_(ids)))}
    amcs = amc_names(db)
    mine = {(m.folio_id, m.scheme_id): m for m in goal.mappings}
    out = []
    for h in book.open:
        base = holding_row(book, h, clients, amcs)
        used = float(allocated_elsewhere(db, h.folio_id, h.scheme_id, goal.id))
        m = mine.get((h.folio_id, h.scheme_id))
        out.append({
            **{k: base[k] for k in HOLDING_KEYS},
            "used_elsewhere_pct": used, "free_pct": round(max(100 - used, 0), 2),
            "mapping_id": m.id if m else None, "allocation_pct": float(m.allocation_pct) if m else None,
        })
    return sorted(out, key=lambda r: -(r["value"] or 0))


@router.post("/{goal_id}/mappings", status_code=201)
def add_mapping(goal_id: int, body: MappingIn, db: Db, user: CurrentUser):
    goal = get_goal(db, user, goal_id)
    folio = db.get(Folio, body.folio_id)
    if not folio or folio.client_id not in mappable_ids(db, user, goal):
        raise HTTPException(400, "That holding does not belong to this client or their family")
    held = db.scalar(select(Transaction.id).where(Transaction.folio_id == folio.id, Transaction.scheme_id == body.scheme_id).limit(1))
    if not held:
        raise HTTPException(400, "There is no such holding in that folio")
    if any(m.folio_id == body.folio_id and m.scheme_id == body.scheme_id for m in goal.mappings):
        raise HTTPException(409, "This holding is already mapped to the goal; change its allocation instead")
    check_allocation(db, goal, body.folio_id, body.scheme_id, body.allocation_pct)
    goal.mappings.append(GoalMapping(folio_id=body.folio_id, scheme_id=body.scheme_id, allocation_pct=body.allocation_pct))
    db.commit()
    return detail(db, user, goal)


@router.patch("/{goal_id}/mappings/{mapping_id}")
def change_mapping(goal_id: int, mapping_id: int, body: MappingPatch, db: Db, user: CurrentUser):
    goal = get_goal(db, user, goal_id)
    mapping = get_mapping(db, goal, mapping_id)
    check_allocation(db, goal, mapping.folio_id, mapping.scheme_id, body.allocation_pct)
    mapping.allocation_pct = body.allocation_pct
    db.commit()
    return detail(db, user, goal)


@router.delete("/{goal_id}/mappings/{mapping_id}")
def remove_mapping(goal_id: int, mapping_id: int, db: Db, user: CurrentUser):
    goal = get_goal(db, user, goal_id)
    goal.mappings.remove(get_mapping(db, goal, mapping_id))
    db.commit()
    return detail(db, user, goal)


# ------------------------------------------------------------ other assets (FD, PPF, gold …)

def mappable_asset(db: Session, user: User, goal: Goal, other_asset_id: int) -> OtherAsset:
    asset = db.get(OtherAsset, other_asset_id)
    if not asset or asset.client_id not in mappable_ids(db, user, goal):
        raise HTTPException(400, "That asset does not belong to this client or their family")
    if asset.kind != "asset":
        raise HTTPException(400, "A loan cannot be set aside for a goal")
    return asset


@router.get("/{goal_id}/mappable-assets")
def mappable_assets(goal_id: int, db: Db, user: CurrentUser):
    """Assets outside mutual funds of the goal's client and family, with the % still free."""
    goal = get_goal(db, user, goal_id)
    ids = mappable_ids(db, user, goal)
    names = {c.id: c.name for c in db.scalars(select(Client).where(Client.id.in_(ids)))}
    mine = {m.other_asset_id: m for m in goal_asset_mappings(db, goal)}
    q = select(OtherAsset).where(OtherAsset.client_id.in_(ids), OtherAsset.kind == "asset").order_by(OtherAsset.value.desc())
    out = []
    for a in db.scalars(q):
        used = float(asset_allocated_elsewhere(db, a.id, goal.id))
        m = mine.get(a.id)
        out.append({
            "other_asset_id": a.id, "client_id": a.client_id, "client": names.get(a.client_id), "category": a.category,
            "name": a.name, "platform": a.platform, "value": f(a.value), "as_on": a.as_on,
            "used_elsewhere_pct": used, "free_pct": round(max(100 - used, 0), 2),
            "mapping_id": m.id if m else None, "allocation_pct": float(m.allocation_pct) if m else None,
            "expected_return": float(m.expected_return) if m and m.expected_return is not None else None,
        })
    return out


@router.post("/{goal_id}/assets", status_code=201)
def add_asset_mapping(goal_id: int, body: AssetMappingIn, db: Db, user: CurrentUser):
    goal = get_goal(db, user, goal_id)
    asset = mappable_asset(db, user, goal, body.other_asset_id)
    if any(m.other_asset_id == asset.id for m in goal_asset_mappings(db, goal)):
        raise HTTPException(409, "This asset is already set aside for the goal; change its share instead")
    check_asset_allocation(db, goal, asset.id, body.allocation_pct)
    db.add(GoalAssetMapping(firm_id=user.firm_id, goal_id=goal.id, other_asset_id=asset.id,
                            allocation_pct=body.allocation_pct, expected_return=body.expected_return))
    db.commit()
    return detail(db, user, goal)


@router.patch("/{goal_id}/assets/{mapping_id}")
def change_asset_mapping(goal_id: int, mapping_id: int, body: AssetMappingPatch, db: Db, user: CurrentUser):
    goal = get_goal(db, user, goal_id)
    mapping = get_asset_mapping(db, goal, mapping_id)
    data = body.model_dump(exclude_unset=True)
    if data.get("allocation_pct") is not None:
        check_asset_allocation(db, goal, mapping.other_asset_id, data["allocation_pct"])
        mapping.allocation_pct = data["allocation_pct"]
    if "expected_return" in data:  # None goes back to the goal's own return
        mapping.expected_return = data["expected_return"]
    db.commit()
    return detail(db, user, goal)


@router.delete("/{goal_id}/assets/{mapping_id}")
def remove_asset_mapping(goal_id: int, mapping_id: int, db: Db, user: CurrentUser):
    goal = get_goal(db, user, goal_id)
    db.delete(get_asset_mapping(db, goal, mapping_id))
    db.commit()
    return detail(db, user, goal)


@router.get("/{goal_id}/tracker")
def tracker(goal_id: int, db: Db, user: CurrentUser, months: int = 12):
    """Is the plan being carried out: the monthly investment the goal needs against the SIPs
    running, and what actually went into the mapped holdings (purchases and SIP instalments,
    scaled by allocation %) in each of the last 12 months."""
    goal = get_goal(db, user, goal_id)
    row = detail(db, user, goal)
    a = row["analysis"]
    months = min(max(months, 1), 36)
    today = date.today()
    first = maths.add_months(today.replace(day=1), -(months - 1))
    flows: list[tuple[date, float]] = []
    for m in goal.mappings:
        share = float(m.allocation_pct) / 100
        txns = db.execute(
            select(Transaction.date, Transaction.amount).where(
                Transaction.firm_id == user.firm_id, Transaction.folio_id == m.folio_id, Transaction.scheme_id == m.scheme_id,
                Transaction.type.in_(("purchase", "sip")), Transaction.date >= first, Transaction.date <= today,
            )
        )
        flows.extend((d, float(amount) * share) for d, amount in txns)
    required = a["required_monthly"]
    buckets = [{**b, "required": required or 0.0} for b in maths.monthly_buckets(flows, today, months)]
    actual = round(sum(b["actual"] for b in buckets), 2)
    return {
        "goal_id": goal.id,
        "required_monthly": required,  # None: the date has passed, only a lump sum can close the gap
        "running_monthly": a["sip_monthly"],
        "monthly_gap": None if required is None else round(max(required - a["sip_monthly"], 0), 2),
        "lumpsum_needed": a["lumpsum_needed"],
        "months": buckets,
        "total_actual": actual,
        "total_required": round((required or 0.0) * months, 2),
        "months_met": sum(1 for b in buckets if required is not None and b["actual"] + 0.005 >= required),
    }
