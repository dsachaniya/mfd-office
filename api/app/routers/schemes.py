from fastapi import APIRouter, HTTPException
from sqlalchemy import select

from ..deps import CurrentUser, Db
from ..models import Amc, Scheme

router = APIRouter(prefix="/schemes", tags=["schemes"])


def scheme_row(s: Scheme) -> dict:
    return {
        "id": s.id, "amfi_code": s.amfi_code, "name": s.name, "amc_id": s.amc_id, "amc": s.amc.name,
        "category": s.category, "sub_category": s.sub_category, "plan": s.plan, "option": s.option, "isin": s.isin,
        "nav": float(s.nav) if s.nav is not None else None, "nav_date": s.nav_date, "is_elss": s.is_elss,
        "is_closed_ended": s.is_closed_ended, "maturity_date": s.maturity_date,
    }


@router.get("/search")
def search(
    db: Db, user: CurrentUser, q: str = "", category: str | None = None, amc_id: int | None = None,
    plan: str | None = "Regular", option: str | None = None, open_only: bool = True, limit: int = 25,
):
    """Every word of q must appear in the name. Regular plans by default: a distributor's business."""
    query = select(Scheme)
    for word in q.split():
        query = query.where(Scheme.name.ilike(f"%{word}%"))
    if category:
        query = query.where(Scheme.category == category)
    if amc_id:
        query = query.where(Scheme.amc_id == amc_id)
    if plan and plan != "any":
        query = query.where(Scheme.plan == plan)
    if option:
        query = query.where(Scheme.option == option)
    if open_only:
        query = query.where(Scheme.is_closed_ended.is_(False))
    return [scheme_row(s) for s in db.scalars(query.order_by(Scheme.name).limit(min(limit, 100)))]


@router.get("/amcs")
def amcs(db: Db, user: CurrentUser):
    return [{"id": a.id, "name": a.name} for a in db.scalars(select(Amc).order_by(Amc.name))]


@router.get("/{scheme_id}")
def get_scheme(scheme_id: int, db: Db, user: CurrentUser):
    s = db.get(Scheme, scheme_id)
    if not s:
        raise HTTPException(404, "Scheme not found")
    return scheme_row(s)
