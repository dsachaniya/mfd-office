"""Client segments for the office: try rules, save them, list the clients they pick, export a CSV.
The rules and how they are read are in app/services/segments.py."""

from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from .. import audit
from ..deps import Db, Partner
from ..model_parts.client_tags import ClientSegment
from ..models import User
from ..services import segments

router = APIRouter(prefix="/segments", tags=["segments"])


class RulesIn(BaseModel):
    rules: dict[str, Any]


class SegmentIn(RulesIn):
    name: str = Field(min_length=2, max_length=80)


class SegmentPatch(BaseModel):
    name: str | None = Field(default=None, min_length=2, max_length=80)
    rules: dict[str, Any] | None = None


ArnId = Annotated[int | None, Query()]


def _rules(raw: dict) -> dict:
    try:
        return segments.clean_group(raw)
    except segments.SegmentError as e:
        raise HTTPException(422, str(e)) from None


def _get(db, user: User, segment_id: int) -> ClientSegment:
    seg = db.get(ClientSegment, segment_id)
    if seg is None or seg.firm_id != user.firm_id:
        raise HTTPException(404, "Segment not found")
    return seg


def _result(rows: list[dict], group: dict) -> dict:
    return {"description": segments.describe(group), "count": len(rows),
            "aum": round(sum(r["aum"] or 0 for r in rows), 2), "clients": rows}


def _seg_row(seg: ClientSegment, group: dict | None, count: int | None = None) -> dict:
    return {"id": seg.id, "name": seg.name, "rules": group if group is not None else seg.rules,
            "description": segments.describe(group) if group is not None else "These rules can no longer be read",
            "count": count, "created_at": seg.created_at, "updated_at": seg.updated_at}


def _csv(db, request: Request, rows: list[dict], name: str, segment_id: int | None) -> Response:
    audit.record(db, request, "segment.export", "segment", segment_id, None, {"clients": len(rows), "name": name})
    db.commit()
    safe = "".join(ch if ch.isalnum() or ch in "-_" else "-" for ch in name.lower()).strip("-") or "segment"
    return Response(segments.to_csv(rows), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{safe}.csv"'})


@router.get("/fields")
def fields(user: Partner):
    """The fields a rule can test, with their tests, for the rule builder."""
    return {"fields": [{"field": k, **v} for k, v in segments.FIELDS.items()], "ops": segments.OP_LABELS,
            "max_depth": segments.MAX_DEPTH}


@router.get("")
def list_segments(db: Db, user: Partner, arn_id: ArnId = None):
    saved = list(db.scalars(select(ClientSegment).where(ClientSegment.firm_id == user.firm_id).order_by(ClientSegment.name)))
    if not saved:
        return []
    facts = list(segments.facts(db, user.firm_id, arn_id).values())
    out = []
    for seg in saved:
        try:
            group = segments.clean_group(seg.rules)
        except segments.SegmentError:
            out.append(_seg_row(seg, None))
            continue
        out.append(_seg_row(seg, group, sum(1 for fx in facts if segments.matches_group(group, fx))))
    return out


@router.post("/run")
def run_rules(body: RulesIn, db: Db, user: Partner, arn_id: ArnId = None):
    """The clients these rules pick, without saving them."""
    group = _rules(body.rules)
    return _result(segments.run(db, user.firm_id, group, arn_id), group)


@router.post("/export")
def export_rules(body: RulesIn, request: Request, db: Db, user: Partner, arn_id: ArnId = None):
    group = _rules(body.rules)
    return _csv(db, request, segments.run(db, user.firm_id, group, arn_id), "clients", None)


@router.post("", status_code=201)
def save_segment(body: SegmentIn, db: Db, user: Partner):
    name = " ".join(body.name.split())
    if db.scalar(select(ClientSegment.id).where(ClientSegment.firm_id == user.firm_id, func.lower(ClientSegment.name) == name.lower())):
        raise HTTPException(409, "A segment with this name already exists")
    seg = ClientSegment(firm_id=user.firm_id, name=name, rules=_rules(body.rules), created_by_id=user.id)
    db.add(seg)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "A segment with this name already exists") from None
    return _seg_row(seg, seg.rules)


@router.get("/{segment_id}")
def get_segment(segment_id: int, db: Db, user: Partner, arn_id: ArnId = None):
    seg = _get(db, user, segment_id)
    group = _rules(seg.rules)
    rows = segments.run(db, user.firm_id, group, arn_id)
    return {**_seg_row(seg, group, len(rows)), **_result(rows, group)}


@router.patch("/{segment_id}")
def edit_segment(segment_id: int, body: SegmentPatch, db: Db, user: Partner):
    seg = _get(db, user, segment_id)
    if body.name is not None:
        name = " ".join(body.name.split())
        taken = db.scalar(select(ClientSegment.id).where(ClientSegment.firm_id == user.firm_id, ClientSegment.id != seg.id,
                                                         func.lower(ClientSegment.name) == name.lower()))
        if taken:
            raise HTTPException(409, "A segment with this name already exists")
        seg.name = name
    if body.rules is not None:
        seg.rules = _rules(body.rules)
    db.commit()
    return _seg_row(seg, _rules(seg.rules))


@router.delete("/{segment_id}", status_code=204)
def delete_segment(segment_id: int, db: Db, user: Partner):
    db.delete(_get(db, user, segment_id))
    db.commit()


@router.get("/{segment_id}/export")
def export_segment(segment_id: int, request: Request, db: Db, user: Partner, arn_id: ArnId = None):
    seg = _get(db, user, segment_id)
    return _csv(db, request, segments.run(db, user.firm_id, _rules(seg.rules), arn_id), seg.name, seg.id)
