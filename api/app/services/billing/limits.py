"""Plan limits, and the trial every new firm starts with.

Limits are checked where rows are written, not in each router:

- `check_limit(db, firm_id, "clients", adding=1)` raises `PlanLimitReached` (HTTP 402) when the
  firm's plan has no room. Call it before slow work (an import) to fail early.
- A `before_flush` listener on every Session counts the Client, User (partner/staff and
  investor logins) and Arn rows being inserted and runs the same check, so POST /clients, the
  team settings, the registrar import and the admin all respect the plan with no changes of
  their own. Inside a request the 402 reaches the caller. `PlanLimitReached` is also a
  registrar-import `RowError`, so in a registrar file only the rows that would add a client (or
  an ARN) over the limit are refused, each with the plain message, and the rest still import.

Inserts are counted, and so is a login switched back on (is_active False -> True), so switching
logins off to fit a smaller plan and on again afterwards does not get round it. Going over a limit
never hides anything. A firm with no subscription row (firms from before billing) has no limits.

Plan moves: `over_limits(db, firm_id, plan)` lists what the firm uses beyond a plan's limits.
Choosing a plan (subscriptions.subscribe / change_plan) is refused while the firm would be over it.
When a plan takes effect later (a scheduled downgrade, a paid checkout, a move to Free) and the firm
is over it by then, it gets BILLING_GRACE_DAYS to remove the extra or upgrade and is read-only
after that until it fits (subscriptions.access_with_limits, used by app/middleware/plan_state.py).
That also applies, from the firm's next Razorpay event, when the owner lowers a plan's limits; a firm
with no Razorpay events (Free, or a plan set by hand) is not locked by such a cut, it only cannot add
more (402). File storage is shown against the plan but not enforced.

The over-limit episode ends when the firm fits again: an `after_flush` listener sees a client, ARN or
login removed or a login switched off, and clears the subscription's spent grace_until in the same
flush once the firm fits (subscriptions.clear_spent_grace). Anything else that makes it fit (the owner
raising the plan's limits, a bulk delete) clears it on the firm's next write (app/middleware/plan_state.py).
Without this a past grace_until would stay on a firm that gets no Razorpay events, every request would
count its usage, and a later cut to its plan's limits would lock it at once with no warning.

`started_trial`: an `after_insert` listener on Firm gives each new firm a trial subscription
(BILLING_TRIAL_DAYS, 14 by default, on BILLING_TRIAL_PLAN's limits, no card). BILLING_AUTO_TRIAL=false
turns it off (the test suite does, so other packages' throwaway firms have no limits);
`remove_trial(db, firm_id)` makes one firm unbilled again (the seeded demo firm).
"""

from __future__ import annotations

import logging
from collections import defaultdict
from datetime import UTC, datetime, timedelta

from fastapi import HTTPException
from sqlalchemy import event, func, insert, inspect, select, text
from sqlalchemy.engine import Connection
from sqlalchemy.orm import Session

from ...integrations.razorpay import billing_settings
from ...model_parts.billing import UNBILLED, Plan, Subscription
from ...models import Arn, Client, Firm, User
from ..access import OFFICE_ROLES, unscoped
from ..rta.feed_common import RowError
from .plans import LIMIT_LABELS, ensure_default_plans

log = logging.getLogger("app.billing")

RESOURCES = {
    "clients": "max_clients",
    "staff": "max_staff",
    "investor_logins": "max_investor_logins",
    "arns": "max_arns",
    "storage_mb": "max_storage_mb",
}
NOUN = {"clients": "clients", "staff": "team logins", "investor_logins": "investor logins", "arns": "ARNs",
        "storage_mb": "MB of file storage"}


class PlanLimitReached(HTTPException, RowError):
    """402 Payment Required, with the resource in X-Plan-Limit. Also a RowError, so a registrar
    import logs it against the row and carries on with the others."""

    def __init__(self, resource: str, limit: int, plan_name: str):
        self.resource = resource
        self.limit = limit
        detail = (f"Your {plan_name} plan allows {limit:,} {NOUN[resource]}. "
                  "Upgrade the plan in Settings, Billing to add more.")
        HTTPException.__init__(self, 402, detail, headers={"X-Plan-Limit": resource})

    def __str__(self) -> str:
        return str(self.detail)


# ---------------------------------------------------------------- tables present?

_ready = False


def tables_ready(bind: Session | Connection) -> bool:
    """True once the billing tables exist. A fresh database migrated before the billing migration
    has none: then billing stays out of the way instead of breaking every insert."""
    global _ready
    if _ready:
        return True
    found = bind.execute(text("SELECT to_regclass('subscriptions') IS NOT NULL AND to_regclass('plans') IS NOT NULL")).scalar()
    _ready = bool(found)
    return _ready


# ---------------------------------------------------------------- usage

def usage(db: Session, firm_id: int) -> dict[str, int]:
    """What the firm uses now, per resource: the whole firm, also during the request of a login that sees
    only some clients (access.scope_session)."""
    with db.no_autoflush, unscoped(db):
        clients = db.scalar(select(func.count()).select_from(Client).where(Client.firm_id == firm_id)) or 0
        staff = db.scalar(select(func.count()).select_from(User).where(
            User.firm_id == firm_id, User.role.in_(OFFICE_ROLES), User.is_active.is_not(False))) or 0
        investors = db.scalar(select(func.count()).select_from(User).where(
            User.firm_id == firm_id, User.role == "client", User.is_active.is_not(False))) or 0
        arns = db.scalar(select(func.count()).select_from(Arn).where(Arn.firm_id == firm_id)) or 0
        storage = 0
        if db.execute(text("SELECT to_regclass('stored_files') IS NOT NULL")).scalar():
            storage = db.execute(text(
                "SELECT COALESCE(SUM(size), 0) FROM stored_files WHERE firm_id = :f AND deleted_at IS NULL"), {"f": firm_id}).scalar() or 0
    return {"clients": clients, "staff": staff, "investor_logins": investors, "arns": arns,
            "storage_mb": int(round(storage / (1024 * 1024)))}


def plan_of(db: Session, firm_id: int) -> Plan | None:
    """The plan whose limits apply to the firm, or None for a firm that is not billed."""
    if not tables_ready(db):
        return None
    with db.no_autoflush:
        return db.scalar(select(Plan).join(Subscription, Subscription.plan_id == Plan.id)
                         .where(Subscription.firm_id == firm_id, Subscription.status != UNBILLED))


def check_limit(db: Session, firm_id: int | None, resource: str, adding: int = 1, *, plan: Plan | None = None,
                current: int | None = None) -> None:
    """Raise PlanLimitReached when adding `adding` of `resource` would go over the firm's plan."""
    if firm_id is None or adding <= 0 or not billing_settings.billing_enforce:
        return
    column = RESOURCES[resource]
    plan = plan or plan_of(db, firm_id)
    if plan is None:
        return
    limit = getattr(plan, column)
    if limit is None:
        return
    used = current if current is not None else usage(db, firm_id)[resource]
    if used + adding > limit:
        raise PlanLimitReached(resource, limit, plan.name)


def room(db: Session, firm_id: int) -> dict[str, dict]:
    """Usage against the plan, per resource: {"clients": {"used": 30, "limit": 150, "label": "clients"}}."""
    plan = plan_of(db, firm_id)
    used = usage(db, firm_id)
    return {r: {"used": used[r], "limit": getattr(plan, col) if plan else None, "label": LIMIT_LABELS[col]}
            for r, col in RESOURCES.items()}


# what a plan move is checked against (storage is shown, not enforced)
FIT_RESOURCES = ("clients", "staff", "investor_logins", "arns")


def over_limits(db: Session, firm_id: int, plan: Plan | None, used: dict[str, int] | None = None) -> list[dict]:
    """What the firm uses beyond `plan`'s limits: [{"resource", "noun", "used", "limit"}], empty when it fits."""
    if plan is None:
        return []
    used = used if used is not None else usage(db, firm_id)
    out = []
    for resource in FIT_RESOURCES:
        limit = getattr(plan, RESOURCES[resource])
        if limit is not None and used[resource] > limit:
            out.append({"resource": resource, "noun": NOUN[resource], "used": used[resource], "limit": limit})
    return out


def over_text(over: list[dict]) -> str:
    """"400 clients (25 allowed), 3 team logins (1 allowed)"."""
    return ", ".join(f"{o['used']:,} {o['noun']} ({o['limit']:,} allowed)" for o in over)


# ---------------------------------------------------------------- the listener

def _firm_of(obj) -> int | None:
    firm_id = getattr(obj, "firm_id", None)
    if firm_id is None:
        firm = obj.__dict__.get("firm")
        firm_id = getattr(firm, "id", None)
    return firm_id


def _resource_of(obj) -> str | None:
    if isinstance(obj, Client):
        return "clients"
    if isinstance(obj, Arn):
        return "arns"
    if isinstance(obj, User):
        if obj.is_active is False:
            return None
        if obj.role in OFFICE_ROLES:
            return "staff"
        if obj.role == "client":
            return "investor_logins"
    return None


def _switched_on(obj) -> bool:
    """A login that was off and is being switched back on: it counts like a new one."""
    if not isinstance(obj, User) or obj.is_active is False:
        return False
    deleted = inspect(obj).attrs.is_active.history.deleted
    return bool(deleted) and deleted[0] is False


@event.listens_for(Session, "before_flush")
def _check_new_rows(session: Session, flush_context, instances) -> None:
    if not billing_settings.billing_enforce or not (session.new or session.dirty):
        return
    adding: dict[int, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    switched_on = [obj for obj in session.dirty if _switched_on(obj)]
    for obj in (*session.new, *switched_on):
        resource = _resource_of(obj)
        if resource is None:
            continue
        firm_id = _firm_of(obj)
        if firm_id is None:  # the owner's login, or a firm made in this same flush (it starts on a trial)
            continue
        adding[firm_id][resource] += 1
    if not adding:
        return
    with session.no_autoflush:
        if not tables_ready(session):
            return
        for firm_id, wanted in adding.items():
            plan = plan_of(session, firm_id)
            if plan is None:
                continue
            if all(getattr(plan, RESOURCES[r]) is None for r in wanted):
                continue
            used = usage(session, firm_id)
            for resource, n in wanted.items():
                check_limit(session, firm_id, resource, n, plan=plan, current=used[resource])


def _switched_off(obj) -> bool:
    """A login that was on and is being switched off."""
    if not isinstance(obj, User) or obj.is_active is not False:
        return False
    deleted = inspect(obj).attrs.is_active.history.deleted
    return bool(deleted) and deleted[0] is not False


def _loaded_firm(obj) -> int | None:
    """The firm of a removed row, without loading anything (it may be deleted by now)."""
    return obj.__dict__.get("firm_id")


@event.listens_for(Session, "after_flush")
def _end_spent_grace(session: Session, flush_context) -> None:
    """A firm that removed or switched off what took it over its plan: clear the over-limit grace once it fits."""
    if not billing_settings.billing_enforce or not (session.deleted or session.dirty):
        return
    firms = {_loaded_firm(obj) for obj in session.deleted if isinstance(obj, (Client, Arn, User))}
    firms |= {_loaded_firm(obj) for obj in session.dirty if _switched_off(obj)}
    firms.discard(None)
    if not firms or not tables_ready(session):
        return
    from .subscriptions import clear_spent_grace  # subscriptions imports this module

    for firm_id in firms:
        clear_spent_grace(session, firm_id)


# ---------------------------------------------------------------- the trial

def trial_plan_id(bind: Session | Connection) -> int | None:
    ensure_default_plans(bind)
    plan_id = bind.execute(select(Plan.id).where(Plan.code == billing_settings.billing_trial_plan)).scalar()
    if plan_id is None:  # the owner renamed or removed it: the most generous active paid plan
        plan_id = bind.execute(select(Plan.id).where(Plan.is_active.is_(True), Plan.contact_only.is_(False))
                               .order_by(Plan.price_monthly_paise.desc(), Plan.id)).scalar()
    return plan_id


def trial_values(plan_id: int, now: datetime | None = None) -> dict:
    now = now or datetime.now(UTC)
    ends = now + timedelta(days=billing_settings.billing_trial_days)
    return {"plan_id": plan_id, "status": "trial", "cycle": "monthly", "trial_ends_at": ends,
            "grace_until": ends + timedelta(days=billing_settings.billing_grace_days)}


@event.listens_for(Firm, "after_insert")
def started_trial(mapper, connection: Connection, firm: Firm) -> None:
    if not billing_settings.billing_auto_trial or not tables_ready(connection):
        return
    plan_id = trial_plan_id(connection)
    if plan_id is None:
        log.warning("No plan to start firm %s's trial on", firm.id)
        return
    connection.execute(insert(Subscription.__table__).values(firm_id=firm.id, **trial_values(plan_id)))


def remove_trial(db: Session, firm_id: int) -> None:
    """Make a firm unbilled (no subscription row: full access, no limits). For the seeded demo firm."""
    db.execute(Subscription.__table__.delete().where(Subscription.__table__.c.firm_id == firm_id))
