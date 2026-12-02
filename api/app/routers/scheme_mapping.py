"""Scheme mapping: registrar scheme codes and names that did not match an AMFI scheme.

Office only. The queue lists what came in this firm's files; confirming an item saves a
manual mapping that every firm's files then use (a registrar code means the same scheme
for everyone), so a firm can remove only the manual mappings it made itself.
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, select

from ..deps import Db, Partner
from ..model_parts.scheme_codes import RtaSchemeCode, UnmatchedSchemeCode
from ..models import Scheme
from ..services.scheme_match import MappingConflict, Match, SchemeMatcher, confirm

router = APIRouter(prefix="/scheme-mapping", tags=["scheme-mapping"])


def scheme_brief(s: Scheme | None) -> dict | None:
    if s is None:
        return None
    return {"id": s.id, "name": s.name, "amfi_code": s.amfi_code, "isin": s.isin, "plan": s.plan, "option": s.option}


def item_row(item: UnmatchedSchemeCode, schemes: dict[int, Scheme], candidates: list[dict] | None) -> dict:
    return {
        "id": item.id, "rta": item.rta, "amc_code": item.amc_code or None, "product_code": item.product_code or None,
        "plan": item.plan or None, "option": item.option or None, "name": item.name, "isin": item.isin,
        "amfi_code": item.amfi_code, "reason": item.reason, "seen_count": item.seen_count, "first_seen": item.first_seen,
        "last_seen": item.last_seen, "resolved_at": item.resolved_at,
        "resolved_scheme": scheme_brief(schemes.get(item.resolved_scheme_id)) if item.resolved_scheme_id else None,
        "candidates": candidates,
    }


@router.get("")
def queue(db: Db, user: Partner, status: str = "open", limit: int = 200):
    """This firm's unmatched codes and names. Open items come with ranked candidates."""
    if status not in ("open", "resolved", "all"):
        raise HTTPException(400, "status is open, resolved or all")
    q = select(UnmatchedSchemeCode).where(UnmatchedSchemeCode.firm_id == user.firm_id)
    if status == "open":
        q = q.where(UnmatchedSchemeCode.resolved_at.is_(None))
    elif status == "resolved":
        q = q.where(UnmatchedSchemeCode.resolved_at.is_not(None))
    items = list(db.scalars(q.order_by(UnmatchedSchemeCode.resolved_at.is_not(None), UnmatchedSchemeCode.last_seen.desc())
                            .limit(min(max(limit, 1), 500))))
    counts = dict(db.execute(
        select(UnmatchedSchemeCode.resolved_at.is_(None), func.count())
        .where(UnmatchedSchemeCode.firm_id == user.firm_id).group_by(UnmatchedSchemeCode.resolved_at.is_(None))
    ).all())
    resolved_ids = {i.resolved_scheme_id for i in items if i.resolved_scheme_id}
    schemes = {s.id: s for s in db.scalars(select(Scheme).where(Scheme.id.in_(resolved_ids)))} if resolved_ids else {}
    matcher = SchemeMatcher(db, user.firm_id, learn=False, record=False)
    rows = []
    for item in items:
        candidates = None
        if item.resolved_at is None:
            candidates = [c.as_dict() for c in matcher.rank(item.name, rta=item.rta, amc_code=item.amc_code,
                                                            plan=item.plan, option=item.option)]
        rows.append(item_row(item, schemes, candidates))
    codes = dict(db.execute(select(RtaSchemeCode.source, func.count()).group_by(RtaSchemeCode.source)).all())
    return {
        "items": rows,
        "counts": {"open": counts.get(True, 0), "resolved": counts.get(False, 0)},
        "codes": {"learned": codes.get("learned", 0), "manual": codes.get("manual", 0)},
    }


class ConfirmIn(BaseModel):
    item_id: int
    scheme_id: int


@router.post("")
def confirm_mapping(body: ConfirmIn, db: Db, user: Partner):
    """Say which scheme an unmatched code or name is. Saved as a manual mapping for every firm."""
    item = db.get(UnmatchedSchemeCode, body.item_id)
    if not item or item.firm_id != user.firm_id:
        raise HTTPException(404, "This item is not in your queue")
    if item.resolved_at is not None:
        raise HTTPException(409, "This row is already mapped. To change it, remove the mapping under Known codes first.")
    scheme = db.get(Scheme, body.scheme_id)
    if not scheme:
        raise HTTPException(404, "Scheme not found")
    try:
        code = confirm(db, item, scheme.id, user.id, user.firm_id)
    except MappingConflict as exc:
        db.rollback()
        raise HTTPException(409, str(exc)) from exc
    db.commit()
    return {"item": item_row(item, {scheme.id: scheme}, None), "mapping_id": code.id}


class CheckIn(BaseModel):
    rta: str = Field("CAMS", max_length=12)
    amc_code: str | None = Field(None, max_length=20)
    product_code: str | None = Field(None, max_length=30)
    plan: str | None = Field(None, max_length=60)
    option: str | None = Field(None, max_length=60)
    isin: str | None = Field(None, max_length=12)
    amfi_code: str | None = Field(None, max_length=12)
    name: str | None = Field(None, max_length=300)


@router.post("/check")
def check(body: CheckIn, db: Db, user: Partner):
    """What a row with these values would resolve to. Learns nothing and queues nothing."""
    matcher = SchemeMatcher(db, user.firm_id, learn=False, record=False)
    result = matcher.resolve(body.rta, body.amc_code, body.product_code, body.isin, body.amfi_code, body.name,
                             plan=body.plan, option=body.option)
    if isinstance(result, Match):
        return {"matched": True, "via": result.via, "confidence": result.confidence, "source": result.source,
                "scheme": scheme_brief(db.get(Scheme, result.scheme_id))}
    return {"matched": False, "reason": result.reason, "message": result.message,
            "candidates": [c.as_dict() for c in result.candidates]}


def code_row(c: RtaSchemeCode, scheme: Scheme, firm_id: int) -> dict:
    kind, _, rest = c.name_key.partition(":") if c.name_key[:5] in ("isin:", "amfi:") else ("", "", "")
    return {
        "id": c.id, "rta": c.rta, "amc_code": c.amc_code or None, "product_code": c.product_code or None,
        "plan": c.plan or None, "option": c.option or None,
        # what the mapping is keyed by: code | name | isin | amfi
        "by": kind or ("name" if c.name_key else "code"), "by_name": bool(c.name_key) and not kind,
        "name_key": rest or (c.name_key.split("|")[0] if c.name_key else None),
        "scheme": scheme_brief(scheme), "source": c.source, "confidence": float(c.confidence), "seen_count": c.seen_count,
        "first_seen": c.first_seen, "last_seen": c.last_seen, "mine": c.source == "manual" and c.firm_id == firm_id,
    }


@router.get("/codes")
def codes(db: Db, user: Partner, q: str = "", source: str | None = None, rta: str | None = None, limit: int = 200):
    """Registrar codes we know, learned from files or confirmed by an office."""
    query = select(RtaSchemeCode, Scheme).join(Scheme, Scheme.id == RtaSchemeCode.scheme_id)
    if source in ("learned", "manual"):
        query = query.where(RtaSchemeCode.source == source)
    if rta:
        query = query.where(RtaSchemeCode.rta == rta.strip().upper())
    for word in q.split()[:5]:
        like = f"%{word}%"
        query = query.where(or_(Scheme.name.ilike(like), RtaSchemeCode.product_code.ilike(like),
                                RtaSchemeCode.amc_code.ilike(like), RtaSchemeCode.name_key.ilike(like)))
    rows = db.execute(query.order_by(RtaSchemeCode.last_seen.desc()).limit(min(max(limit, 1), 500))).all()
    return [code_row(c, s, user.firm_id) for c, s in rows]


@router.delete("/codes/{code_id}", status_code=204)
def remove_code(code_id: int, db: Db, user: Partner):
    """Take back a manual mapping this firm made. Learned ones come from the files and stay."""
    code = db.get(RtaSchemeCode, code_id)
    if not code or code.source != "manual" or code.firm_id != user.firm_id:
        raise HTTPException(404, "Only a mapping your firm confirmed can be removed")
    db.delete(code)
    db.commit()
