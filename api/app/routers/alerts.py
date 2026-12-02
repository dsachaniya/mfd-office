"""Alerts.

Office (partner and staff, the caller's firm only):
- GET  /alerts                      the list, with filters (state, kind, severity, assignee, client, ARN, search)
- GET  /alerts/count                the bell: open count, urgent count and the latest few (every role)
- POST /alerts/run                  run the firm's rules now (no morning email)
- POST /alerts/{id}/snooze|done|reopen|assign, POST /alerts/bulk
- GET  /alerts/settings             rules with thresholds, my morning email, the team's choices
- PUT  /alerts/settings/rules/{kind}  partner only: switch a rule on or off, change its thresholds
- PUT  /alerts/settings/prefs       my morning email: all | mine | off
Investor:
- GET  /alerts/mine                 open alerts about the investor (and their family, for the head)
Platform owner:
- GET  /alerts/platform, POST /alerts/platform/run; snooze, done and reopen work on these too.
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, aliased

from ..deps import CurrentUser, Db, Partner, allowed_client_ids, get_client
from ..model_parts.alerts import DIGEST_CHOICES, Alert, AlertPref, AlertRule
from ..models import Client, User
from ..services import access
from ..services.alerts import engine

router = APIRouter(prefix="/alerts", tags=["alerts"])

MAX_SNOOZE_DAYS = 365


def owner(user: CurrentUser) -> User:
    if user.role != "owner":
        raise HTTPException(403, "Only the platform owner can do this")
    return user


Owner = Annotated[User, Depends(owner)]


def office_or_owner(user: CurrentUser) -> User:
    if user.role not in (*access.OFFICE_ROLES, "owner"):
        raise HTTPException(403, "Only the firm's team can do this")
    return user


Actor = Annotated[User, Depends(office_or_owner)]


def partner_only(user: Partner) -> User:
    if user.role != "partner":
        raise HTTPException(403, "Only a partner can change alert rules")
    return user


PartnerOnly = Annotated[User, Depends(partner_only)]


# ---------------------------------------------------------------- rows

def kind_info(kind: str) -> dict[str, str]:
    rule = engine.all_rules().get(kind)
    return {"kind_label": rule.label if rule else kind.replace("_", " ").capitalize(), "group": rule.group if rule else "Other"}


def row(a: Alert, today: date, client: str | None = None, assignee: str | None = None, done_by: str | None = None) -> dict:
    return {
        "id": a.id, "kind": a.kind, **kind_info(a.kind), "severity": a.severity, "title": a.title, "detail": a.detail,
        "client_id": a.client_id, "client": client, "arn_id": a.arn_id,
        "due_on": a.due_on.isoformat() if a.due_on else None,
        "state": engine.effective_state(a, today), "snoozed_until": a.snoozed_until.isoformat() if a.snoozed_until else None,
        "assignee_id": a.assignee_id, "assignee": assignee,
        "first_seen_at": a.first_seen_at.isoformat() if a.first_seen_at else None,
        "last_seen_at": a.last_seen_at.isoformat() if a.last_seen_at else None,
        "done_at": a.done_at.isoformat() if a.done_at else None, "done_by": done_by, "resolution": a.resolution,
        "investor_mailed_at": a.investor_mailed_at.isoformat() if a.investor_mailed_at else None,
        "payload": a.payload or {},
    }


def investor_row(a: Alert, client: str | None) -> dict:
    """What an investor may see: no assignee, notes on who closed it, or internal payload."""
    return {
        "id": a.id, "kind": a.kind, **kind_info(a.kind), "severity": a.severity, "title": a.title, "detail": a.detail,
        "client_id": a.client_id, "client": client, "due_on": a.due_on.isoformat() if a.due_on else None,
        "first_seen_at": a.first_seen_at.isoformat() if a.first_seen_at else None,
    }


def state_filter(state: str, today: date):
    if state == "open":
        return engine.is_open(today)
    if state == "snoozed":
        return (Alert.state == "snoozed") & ((Alert.snoozed_until.is_(None)) | (Alert.snoozed_until > today))
    if state == "done":
        return Alert.state == "done"
    return None


def team(db: Session, firm_id: int) -> list[dict]:
    prefs = {p.user_id: p.digest for p in db.scalars(select(AlertPref).where(AlertPref.firm_id == firm_id))}
    return [{"id": u.id, "name": u.name, "role": u.role, "digest": prefs.get(u.id, "all")}
            for u in db.scalars(select(User).where(User.firm_id == firm_id, User.role.in_(engine.OFFICE_ROLES),
                                                   User.is_active.is_(True)).order_by(User.name))]


def _rows(db: Session, q, today: date) -> list[dict]:
    assignee, closer = aliased(User), aliased(User)
    q = (q.add_columns(Client.name, assignee.name, closer.name)
         .outerjoin(Client, Client.id == Alert.client_id)
         .outerjoin(assignee, assignee.id == Alert.assignee_id)
         .outerjoin(closer, closer.id == Alert.done_by))
    return [row(a, today, c, asg, by) for a, c, asg, by in db.execute(q).all()]


# ---------------------------------------------------------------- office list

@router.get("")
def list_alerts(
    db: Db, user: Partner,
    state: Annotated[str, Query(pattern="^(open|snoozed|done|all)$")] = "open",
    kind: str | None = None,
    severity: Annotated[str | None, Query(pattern="^(info|warning|critical)$")] = None,
    assignee: Annotated[str | None, Query(pattern=r"^(me|none|\d+)$")] = None,
    client_id: int | None = None,
    arn_id: int | None = None,
    q: Annotated[str | None, Query(max_length=100)] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 200,
    offset: Annotated[int, Query(ge=0)] = 0,
):
    today = engine.today_ist()
    where: list[Any] = [Alert.firm_id == user.firm_id]
    if client_id is not None:
        get_client(db, user, client_id)
        where.append(Alert.client_id == client_id)
    if arn_id is not None:
        where.append(or_(Alert.arn_id == arn_id, Alert.client_id.in_(
            select(Client.id).where(Client.firm_id == user.firm_id, Client.arn_id == arn_id))))
    base = list(where)  # the counts follow the client and ARN filters, not the rest
    if (sf := state_filter(state, today)) is not None:
        where.append(sf)
    if kind:
        where.append(Alert.kind == kind)
    if severity:
        where.append(Alert.severity == severity)
    if assignee == "me":
        where.append(Alert.assignee_id == user.id)
    elif assignee == "none":
        where.append(Alert.assignee_id.is_(None))
    elif assignee:
        where.append(Alert.assignee_id == int(assignee))
    if q and q.strip():
        like = f"%{q.strip().replace('%', '').replace('_', '')}%"
        where.append(or_(Alert.title.ilike(like), Alert.detail.ilike(like), Alert.client_id.in_(
            select(Client.id).where(Client.firm_id == user.firm_id, Client.name.ilike(like)))))
    total = db.scalar(select(func.count()).select_from(Alert).where(*where)) or 0
    items = _rows(db, select(Alert).where(*where).order_by(*engine.ordering()).limit(limit).offset(offset), today)
    open_ = engine.is_open(today)
    counts = {
        "open": db.scalar(select(func.count()).select_from(Alert).where(*base, open_)) or 0,
        "snoozed": db.scalar(select(func.count()).select_from(Alert).where(*base, state_filter("snoozed", today))) or 0,
        "mine": db.scalar(select(func.count()).select_from(Alert).where(*base, open_, Alert.assignee_id == user.id)) or 0,
        "by_severity": dict(db.execute(select(Alert.severity, func.count()).where(*base, open_).group_by(Alert.severity)).all()),
        "by_kind": dict(db.execute(select(Alert.kind, func.count()).where(*base, open_).group_by(Alert.kind)).all()),
    }
    kinds = [{"kind": k, "label": r.label, "group": r.group} for k, r in engine.firm_rules().items()]
    last_run = db.scalar(select(func.max(Alert.last_seen_at)).where(Alert.firm_id == user.firm_id))
    return {"items": items, "total": total, "counts": counts, "kinds": kinds, "team": team(db, user.firm_id),
            "today": today.isoformat(), "last_run_at": last_run.isoformat() if last_run else None}


@router.get("/count")
def count(db: Db, user: CurrentUser, arn_id: int | None = None):
    """For the bell: open alerts the caller would act on (or, for an investor, read)."""
    today = engine.today_ist()
    if user.role == "client":
        where = _investor_where(db, user)
    elif user.role == "owner":
        where = [Alert.firm_id.is_(None)]
    else:
        where = [Alert.firm_id == user.firm_id]
        if arn_id is not None:
            where.append(or_(Alert.arn_id == arn_id, Alert.client_id.in_(
                select(Client.id).where(Client.firm_id == user.firm_id, Client.arn_id == arn_id))))
    open_ = Alert.state != "done" if user.role == "client" else engine.is_open(today)
    total = db.scalar(select(func.count()).select_from(Alert).where(*where, open_)) or 0
    critical = db.scalar(select(func.count()).select_from(Alert).where(*where, open_, Alert.severity == "critical")) or 0
    latest_q = select(Alert).where(*where, open_).order_by(*engine.ordering()).limit(6)
    if user.role == "client":
        latest = [investor_row(a, c) for a, c in db.execute(
            latest_q.add_columns(Client.name).outerjoin(Client, Client.id == Alert.client_id)).all()]
    else:
        latest = _rows(db, latest_q, today)
    mine = 0
    if user.role in engine.OFFICE_ROLES:
        mine = db.scalar(select(func.count()).select_from(Alert).where(*where, open_, Alert.assignee_id == user.id)) or 0
    return {"open": total, "critical": critical, "mine": mine, "latest": latest}


@router.post("/run")
def run_now(db: Db, user: Partner):
    """Run the firm's rules now. The morning email is left to the morning run; investor mail
    (when switched on) is queued as usual."""
    summary = engine.run_firm(db, user.firm_id)
    summary.pop("new_ids", None)
    summary["investor_mail"] = engine.mail_investors(db, user.firm_id)
    db.commit()
    return summary


# ---------------------------------------------------------------- actions

class SnoozeIn(BaseModel):
    until: date | None = None
    days: int | None = None


class AssignIn(BaseModel):
    user_id: int | None = None


class BulkIn(BaseModel):
    ids: list[int]
    action: str  # done | reopen | snooze | assign
    until: date | None = None
    days: int | None = None
    user_id: int | None = None


def load(db: Session, user: User, alert_id: int) -> Alert:
    a = db.get(Alert, alert_id)
    if a is None:
        raise HTTPException(404, "Alert not found")
    if user.role == "owner":
        if a.firm_id is not None:
            raise HTTPException(404, "Alert not found")
    elif user.role not in engine.OFFICE_ROLES or a.firm_id != user.firm_id:
        raise HTTPException(404, "Alert not found")
    return a


def snooze_date(body: SnoozeIn | BulkIn) -> date:
    today = engine.today_ist()
    if body.until is not None:
        until = body.until
    elif body.days is not None:
        until = today + timedelta(days=body.days)
    else:
        raise HTTPException(400, "Choose a date or a number of days to snooze for")
    if until <= today:
        raise HTTPException(400, "Snooze until a day after today")
    if until > today + timedelta(days=MAX_SNOOZE_DAYS):
        raise HTTPException(400, f"Snooze for at most {MAX_SNOOZE_DAYS} days")
    return until


def assignee_for(db: Session, user: User, user_id: int | None) -> int | None:
    if user_id is None:
        return None
    if user.role == "owner":
        raise HTTPException(400, "Platform alerts are not assigned")
    member = db.get(User, user_id)
    if member is None or member.firm_id != user.firm_id or member.role not in engine.OFFICE_ROLES or not member.is_active:
        raise HTTPException(400, "Assign to someone in the firm's team")
    return member.id


def _snooze(a: Alert, until: date) -> None:
    if a.state == "done":
        raise HTTPException(400, "This alert is done. Open it again first.")
    a.state, a.snoozed_until = "snoozed", until


def _done(a: Alert, user: User) -> None:
    a.state, a.snoozed_until, a.done_at, a.done_by, a.resolution = "done", None, engine.now(), user.id, "user"


def _reopen(a: Alert) -> None:
    a.state, a.snoozed_until, a.done_at, a.done_by, a.resolution, a.cleared_at = "open", None, None, None, None, None


def _out(db: Session, a: Alert) -> dict:
    db.commit()
    return _rows(db, select(Alert).where(Alert.id == a.id), engine.today_ist())[0]


@router.post("/{alert_id}/snooze")
def snooze(alert_id: int, body: SnoozeIn, db: Db, user: Actor):
    a = load(db, user, alert_id)
    _snooze(a, snooze_date(body))
    return _out(db, a)


@router.post("/{alert_id}/done")
def done(alert_id: int, db: Db, user: Actor):
    a = load(db, user, alert_id)
    _done(a, user)
    return _out(db, a)


@router.post("/{alert_id}/reopen")
def reopen(alert_id: int, db: Db, user: Actor):
    a = load(db, user, alert_id)
    _reopen(a)
    return _out(db, a)


@router.post("/{alert_id}/assign")
def assign(alert_id: int, body: AssignIn, db: Db, user: Actor):
    a = load(db, user, alert_id)
    a.assignee_id = assignee_for(db, user, body.user_id)
    return _out(db, a)


@router.post("/bulk")
def bulk(body: BulkIn, db: Db, user: Actor):
    if body.action not in ("done", "reopen", "snooze", "assign"):
        raise HTTPException(400, "Action must be done, reopen, snooze or assign")
    ids = list(dict.fromkeys(body.ids))[:500]
    if not ids:
        raise HTTPException(400, "Choose at least one alert")
    until = snooze_date(body) if body.action == "snooze" else None
    who = assignee_for(db, user, body.user_id) if body.action == "assign" else None
    changed = 0
    for alert_id in ids:
        a = load(db, user, alert_id)
        if body.action == "done":
            if a.state != "done":
                _done(a, user)
                changed += 1
        elif body.action == "reopen":
            if a.state != "open":
                _reopen(a)
                changed += 1
        elif body.action == "snooze":
            if a.state != "done":
                _snooze(a, until)
                changed += 1
        else:
            a.assignee_id = who
            changed += 1
    db.commit()
    return {"changed": changed}


# ---------------------------------------------------------------- settings

def rule_rows(db: Session, firm_id: int) -> list[dict]:
    current = engine.rule_settings(db, firm_id)
    out = []
    for kind, rule in engine.firm_rules().items():
        out.append({
            "kind": kind, "label": rule.label, "description": rule.description, "group": rule.group,
            "enabled": current[kind]["enabled"], "params": current[kind]["params"],
            "defaults": {"enabled": rule.enabled, **rule.defaults()},
            "fields": [{"name": n, "label": p.label, "type": p.kind, "min": p.min, "max": p.max, "unit": p.unit}
                       for n, p in rule.params.items()],
            "investor": rule.investor, "auto_resolve": rule.auto_resolve,
        })
    return out


def my_pref(db: Session, user: User) -> str:
    pref = db.get(AlertPref, user.id)
    return pref.digest if pref else "all"


@router.get("/settings")
def get_settings(db: Db, user: Partner):
    return {"rules": rule_rows(db, user.firm_id), "digest": my_pref(db, user), "team": team(db, user.firm_id),
            "can_edit": user.role == "partner"}


class RuleIn(BaseModel):
    enabled: bool | None = None
    params: dict[str, Any] | None = None


@router.put("/settings/rules/{kind}")
def put_rule(kind: str, body: RuleIn, db: Db, user: PartnerOnly):
    rule = engine.firm_rules().get(kind)
    if rule is None:
        raise HTTPException(404, "No such alert rule")
    row_ = db.scalar(select(AlertRule).where(AlertRule.firm_id == user.firm_id, AlertRule.kind == kind))
    if row_ is None:
        row_ = AlertRule(firm_id=user.firm_id, kind=kind, enabled=rule.enabled, params={})
        db.add(row_)
    if body.enabled is not None:
        row_.enabled = body.enabled
    if body.params is not None:
        params = dict(row_.params or {})
        for name, value in body.params.items():
            p = rule.params.get(name)
            if p is None:
                raise HTTPException(400, f"{rule.label} has no setting called {name}")
            if p.kind == "bool":
                if not isinstance(value, bool):
                    raise HTTPException(400, f"{p.label} must be on or off")
            elif not isinstance(value, int) or isinstance(value, bool) or not p.min <= value <= p.max:
                raise HTTPException(400, f"{p.label} must be a whole number from {p.min} to {p.max}")
            params[name] = value
        row_.params = params
    row_.updated_by = user.id
    if kind == "arn_expiry":
        merged = engine.clean_params(rule, row_.params)
        if not merged["first_days"] >= merged["second_days"] >= merged["last_days"]:
            raise HTTPException(400, "Put the warnings in order: the first one furthest ahead, the last one nearest")
    if not row_.enabled:
        engine.close_switched_off(db, user.firm_id, [kind])  # off now: its alerts leave the lists at once
    db.commit()
    return next(r for r in rule_rows(db, user.firm_id) if r["kind"] == kind)


class PrefIn(BaseModel):
    digest: str


@router.put("/settings/prefs")
def put_prefs(body: PrefIn, db: Db, user: Partner):
    if body.digest not in DIGEST_CHOICES:
        raise HTTPException(400, "Choose every open alert, only mine, or none")
    pref = db.get(AlertPref, user.id)
    if pref is None:
        pref = AlertPref(user_id=user.id, firm_id=user.firm_id, digest=body.digest)
        db.add(pref)
    pref.digest = body.digest
    db.commit()
    return {"digest": pref.digest}


# ---------------------------------------------------------------- investor

def investor_kinds() -> list[str]:
    return [k for k, r in engine.firm_rules().items() if r.investor]


def _investor_where(db: Session, user: User) -> list[Any]:
    ids = allowed_client_ids(db, user) or []
    return [Alert.firm_id == user.firm_id, Alert.client_id.in_(ids or [-1]), Alert.kind.in_(investor_kinds())]


@router.get("/mine")
def mine(db: Db, user: CurrentUser):
    if user.role != "client":
        raise HTTPException(403, "This list is for investors")
    rows = db.execute(
        select(Alert, Client.name).join(Client, Client.id == Alert.client_id)
        .where(*_investor_where(db, user), Alert.state != "done").order_by(*engine.ordering()).limit(200)
    ).all()
    return {"items": [investor_row(a, c) for a, c in rows]}


# ---------------------------------------------------------------- platform owner

@router.get("/platform")
def platform(db: Db, user: Owner, state: Annotated[str, Query(pattern="^(open|snoozed|done|all)$")] = "open"):
    today = engine.today_ist()
    where: list[Any] = [Alert.firm_id.is_(None)]
    if (sf := state_filter(state, today)) is not None:
        where.append(sf)
    items = _rows(db, select(Alert).where(*where).order_by(*engine.ordering()).limit(200), today)
    rules = [{"kind": k, "label": r.label, "description": r.description, "params": engine.platform_settings()[k]["params"]}
             for k, r in engine.platform_rules().items()]
    return {"items": items, "rules": rules, "today": today.isoformat()}


@router.post("/platform/run")
def platform_run(db: Db, user: Owner):
    summary = engine.run_platform(db)
    summary.pop("new_ids", None)
    db.commit()
    return summary
