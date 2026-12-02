"""Who in the office may see which clients, and do what in which menu (package P37).

Two questions, answered here and nowhere else:

1. Which clients? A partner, and staff by default, see the whole firm. A relationship manager (role
   `rm`) sees the clients assigned to them and to the sub-brokers they look after; a sub-broker login
   (role `subbroker`) sees the clients assigned to its sub-broker; anyone whose team profile says
   scope "branch" sees their branch's clients. `visible_client_ids(db, user)` gives the ids (None = no
   limit) and `visible_client_filter(user)` a WHERE clause on Client.id (or any client_id column).

   `scope_session(db, user)` applies that limit to the whole request: every ORM SELECT, UPDATE and
   DELETE on the session then carries `client_id = ANY(:ids)` (one array parameter, whatever the size)
   for clients, families and every table that points at a client (folios, transactions, SIPs, brokerage, goals, CRM rows, documents ...), so
   /clients, the dashboard, reports and the business pages show only that person's book without each
   router knowing about it. The integrator calls it in deps.current_user. Code that must count the
   whole firm (plan limits) wraps itself in `with unscoped(db):`. Raw SQL (text()) is not limited.
   A client an RM or sub-broker creates is assigned to them in the same flush, so they keep seeing it;
   a family they make stays visible too. Lookups that must see the whole firm to be right (duplicate
   PANs on import, folio matching) belong inside `unscoped(db)`.

2. Which menus and rights? Rights are view, edit, delete and export per menu (MENUS). A partner has
   every right. A login with a custom role (access_roles) has that role's rights; without one, staff
   have every right and RMs and sub-brokers get the RM / sub-broker preset. `require_perm(menu, right)`
   is a FastAPI dependency; `PermissionGate` (installed by `install(app)`) checks every /api request by
   its path: GET is view, POST/PUT/PATCH edit, DELETE delete, and anything that downloads a file
   (.csv, .xlsx, a path with "export", format=csv|xlsx) needs export, so a role without export gets a
   403 from every CSV endpoint. For a login with limited rights, an /api path that maps to no menu and
   is not in OPEN_PATHS is refused (deny by default); changing the firm's own set-up inside another
   menu (risk questionnaire, model portfolios, message templates, alert settings) needs Settings edit;
   and a login that sees only part of the firm cannot send campaigns or run the firm's greetings.
"""

from __future__ import annotations

import json
import logging
import re
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs

from fastapi import Depends, HTTPException
from sqlalchemy import Integer, any_, bindparam, event, exists, false, or_, select, true
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Session, object_session, with_loader_criteria

from ..model_parts.hierarchy import AccessRole, ClientAssignment, SubBroker, TeamProfile
from ..models import Base, Client, Family, User

log = logging.getLogger("app.access")

# ---------------------------------------------------------------- menus and rights

RIGHTS = ("view", "edit", "delete", "export")
RIGHT_LABELS = {"view": "View", "edit": "Add and edit", "delete": "Delete", "export": "Export"}

# key, label, API path prefixes (longest prefix wins). Every office route must map to a menu: a login
# with limited rights is refused any /api path that maps to none and is not in OPEN_PATHS
# (tests/test_hierarchy.py walks the routers to check this).
MENUS: list[tuple[str, str, tuple[str, ...]]] = [
    ("dashboard", "Dashboard", ("/api/dashboard",)),
    ("alerts", "Alerts", ("/api/alerts",)),
    ("clients", "Clients", ("/api/clients", "/api/families", "/api/portfolio", "/api/wealth", "/api/documents", "/api/files",
                            "/api/other-holdings", "/api/consent/clients", "/api/segments")),
    ("crm", "CRM", ("/api/crm",)),
    ("goals", "Goals", ("/api/goals",)),
    ("reports", "Reports", ("/api/reports", "/api/compliance")),
    ("business", "Business", ("/api/business", "/api/hierarchy/book")),
    ("brokerage", "Brokerage files", ("/api/brokerage-recon", "/api/brokerage-files", "/api/payouts")),
    ("research", "Research", ("/api/research",)),
    ("rta", "RTA files", ("/api/rta", "/api/inbound", "/api/mailback", "/api/scheme-mapping", "/api/corrections")),
    ("engage", "Engage", ("/api/engage", "/api/whatsapp")),
    ("planning", "Planning", ("/api/planning", "/api/risk")),
    ("settings", "Settings", ("/api/settings", "/api/audit", "/api/domains", "/api/hierarchy", "/api/data", "/api/billing",
                              "/api/support-access", "/api/branding", "/api/onboarding", "/api/jobs", "/api/consent")),
]
MENU_KEYS = tuple(m[0] for m in MENUS)
MENU_LABELS = {k: label for k, label, _ in MENUS}
# never gated: what every login needs to sign in, render the office and look after its own account.
# (prefix, methods or None for any). Webhooks and public pages carry no session and pass anyway.
OPEN_PATHS: tuple[tuple[str, tuple[str, ...] | None], ...] = (
    ("/api/hierarchy/me", None),
    ("/api/auth", None),
    ("/api/account", None),
    ("/api/consent/status", ("GET", "HEAD")),
    ("/api/consent/me", None),
    ("/api/schemes", ("GET", "HEAD")),
    ("/api/arns", ("GET", "HEAD")),
    ("/api/billing/status", ("GET", "HEAD")),
    ("/api/billing/plans", ("GET", "HEAD")),
    ("/api/impersonation", None),
    ("/api/status", None),
    ("/api/public", None),
    ("/api/health", None),
    ("/api/signup", None),
    ("/api/mail", None),
)
# Sending to every client of the firm: a login that sees only part of the firm cannot use these, whatever
# its rights (a campaign's audience is worked out later in a worker, outside the caller's limit).
FIRM_WIDE = (
    (re.compile(r"^/api/engage/campaigns(/|$)"), "Campaigns go to clients across the whole firm"),
    (re.compile(r"^/api/engage/articles/[^/]+/campaign$"), "Campaigns go to clients across the whole firm"),
    (re.compile(r"^/api/engage/greetings/run$"), "Automatic greetings go to every client of the firm"),
)
# The firm's own set-up inside other menus: adding, changing or deleting needs Settings edit as well.
FIRM_SETUP = re.compile(
    r"^/api/(risk/(questionnaire|models)|whatsapp/(templates|sms-templates)|alerts/(settings|run)"
    r"|engage/templates|engage/articles)(/[^/]+)?(/customise)?$"
)

FULL: dict[str, set[str]] = {m: set(RIGHTS) for m in MENU_KEYS}


def _preset(spec: dict[str, str]) -> dict[str, set[str]]:
    letters = {"v": "view", "e": "edit", "d": "delete", "x": "export"}
    return {m: {letters[c] for c in spec.get(m, "")} for m in MENU_KEYS}


PRESETS: dict[str, dict[str, Any]] = {
    "staff": {"name": "Team (full access)", "description": "Everything except changing settings, as before.",
              "perms": FULL},
    "rm": {"name": "Relationship manager", "description": "Works with their own clients; cannot delete or export.",
           "perms": _preset({"dashboard": "v", "alerts": "ve", "clients": "ve", "crm": "ve", "goals": "ve", "reports": "v",
                             "business": "v", "research": "ve", "engage": "ve", "planning": "ve"})},
    "subbroker": {"name": "Sub-broker", "description": "Sees their own clients and their reports; changes nothing.",
                  "perms": _preset({"dashboard": "v", "alerts": "v", "clients": "v", "goals": "v", "reports": "v",
                                    "business": "v", "research": "v"})},
}

OFFICE_ROLES = ("partner", "staff", "rm", "subbroker")
DEFAULT_SCOPE = {"partner": "all", "staff": "all", "rm": "own", "subbroker": "own"}


def clean_perms(raw: Any) -> dict[str, list[str]]:
    """Known menus and rights only; edit, delete or export on a menu imply view."""
    out: dict[str, list[str]] = {}
    if not isinstance(raw, dict):
        return out
    for menu in MENU_KEYS:
        got = raw.get(menu) or []
        if isinstance(got, str):
            got = [got]
        rights = {r for r in got if r in RIGHTS}
        if rights:
            rights.add("view")
            out[menu] = [r for r in RIGHTS if r in rights]
    return out


def as_lists(perms: dict[str, set[str]]) -> dict[str, list[str]]:
    return {m: [r for r in RIGHTS if r in perms.get(m, set())] for m in MENU_KEYS}


def profile_of(db: Session, user: User) -> TeamProfile | None:
    return db.get(TeamProfile, user.id) if user.firm_id else None


def rights_for(db: Session, user: User) -> dict[str, set[str]] | None:
    """The login's rights per menu, or None when nothing is limited (partner, full staff, investors and
    the platform owner, whose own guards apply)."""
    if user.role not in OFFICE_ROLES or user.role == "partner":
        return None
    profile = profile_of(db, user)
    if profile is not None and profile.access_role_id:
        role = db.get(AccessRole, profile.access_role_id)
        if role is not None and role.firm_id == user.firm_id:
            granted = clean_perms(role.perms)
            return {m: set(granted.get(m, [])) for m in MENU_KEYS}
    preset = PRESETS.get(user.role)
    if preset is None or preset["perms"] is FULL:
        return None
    return {m: set(v) for m, v in preset["perms"].items()}


def can(db: Session, user: User, menu: str, right: str) -> bool:
    rights = rights_for(db, user)
    return rights is None or right in rights.get(menu, set())


def require_perm(menu: str, right: str = "view"):
    """A dependency: the signed-in user must have `right` on `menu`, else 403.

        @router.get("/things.csv")
        def things(user: Annotated[User, Depends(require_perm("reports", "export"))], ...): ...
    """
    if menu not in MENU_KEYS or right not in RIGHTS:
        raise ValueError(f"unknown menu or right: {menu} {right}")
    # Imported here: deps imports this module. Plain Depends() defaults, not the Annotated aliases: with
    # `from __future__ import annotations` FastAPI would look `Db` / `CurrentUser` up in this module's
    # globals, fail, and read both as required query parameters (every route a 422).
    # deps.partner, not current_user: menus are office rights, and an investor (no limits in
    # rights_for) must not pass.
    from ..db import get_db
    from ..deps import partner

    def check(db: Session = Depends(get_db), user: User = Depends(partner)) -> User:
        if not can(db, user, menu, right):
            raise HTTPException(403, refusal(menu, right))
        return user

    return Depends(check)


def refusal(menu: str, right: str) -> str:
    what = {"view": "see", "edit": "add or change anything in", "delete": "delete anything in", "export": "export from"}[right]
    return f"Your role cannot {what} {MENU_LABELS.get(menu, menu)}. Ask a partner if you need it."


# ---------------------------------------------------------------- which clients

def scope_of(db: Session, user: User) -> str:
    """all | branch | own: how far the login sees."""
    if user.role == "partner":
        return "all"
    profile = profile_of(db, user)
    if profile is not None and profile.scope:
        return profile.scope
    return DEFAULT_SCOPE.get(user.role, "all")


def _visible_query(db: Session, user: User):
    """SELECT of the visible client ids, or None for no limit."""
    if user.role not in OFFICE_ROLES:
        return None
    scope = scope_of(db, user)
    if scope == "all":
        return None
    profile = profile_of(db, user)
    q = select(ClientAssignment.client_id).where(ClientAssignment.firm_id == user.firm_id)
    if scope == "branch":
        if profile is None or profile.branch_id is None:
            return q.where(false())
        return q.where(ClientAssignment.branch_id == profile.branch_id)
    # own
    conds = [ClientAssignment.rm_user_id == user.id]
    looked_after = select(SubBroker.id).where(SubBroker.firm_id == user.firm_id, SubBroker.rm_user_id == user.id)
    conds.append(ClientAssignment.sub_broker_id.in_(looked_after))
    if profile is not None and profile.sub_broker_id:
        conds.append(ClientAssignment.sub_broker_id == profile.sub_broker_id)
    return q.where(or_(*conds))


def visible_client_ids(db: Session, user: User) -> list[int] | None:
    """The office login's clients, or None for the whole firm. Investors are deps.allowed_client_ids's job."""
    q = _visible_query(db, user)
    if q is None:
        return None
    with unscoped(db):
        return sorted(db.scalars(q))


def visible_client_filter(user: User, column=None):
    """A WHERE clause limiting `column` (Client.id by default, or any client_id column) to the clients
    `user` may see; `true()` when nothing is limited. `user` must be attached to a session."""
    column = Client.id if column is None else column
    db = object_session(user)
    if db is None:
        raise RuntimeError("visible_client_filter needs a user loaded from a session")
    q = _visible_query(db, user)
    return true() if q is None else column.in_(q.scalar_subquery())


# ---------------------------------------------------------------- the session guard

INFO_KEY = "access.visible"
SKIP_KEY = "access.skip"
# nullable client_id columns where a row with no client is still firm-wide money: hidden as well
STRICT_NULLABLE = {"brokerage", "brokerage_lines", "broker_changes", "sip_events", "stored_files"}
NOT_LIMITED = {"users", "clients", "client_assignments", "erased_subjects"}


@dataclass
class Visible:
    user_id: int
    firm_id: int
    role: str
    client_ids: list[int]
    family_ids: list[int]
    assign: dict = field(default_factory=dict)  # what a newly created client is assigned to


_linked: list[tuple[type, Any, bool]] | None = None


def linked_tables() -> list[tuple[type, Any, bool]]:
    """(model, client_id column, strict) for every model pointing at clients.id."""
    global _linked
    if _linked is None:
        found = []
        for mapper in Base.registry.mappers:
            table = mapper.local_table
            if table is None or table.name in NOT_LIMITED or "client_id" not in table.c:
                continue
            col = table.c.client_id
            if not any(fk.column.table.name == "clients" for fk in col.foreign_keys):
                continue
            attr = getattr(mapper.class_, "client_id", None)
            if attr is None:
                continue
            found.append((mapper.class_, attr, (not col.nullable) or table.name in STRICT_NULLABLE))
        _linked = found
    return _linked


def ids_in(column, ids: list[int]):
    """`column = ANY(:ids)` with the ids as one array parameter, so a scope of any size stays one bind
    parameter (an expanding IN would pass Postgres's 65,535-parameter limit on a large book)."""
    return column == any_(bindparam("access_ids", list(ids), type_=ARRAY(Integer), unique=True))


def _options(v: Visible) -> list:
    ids, fams = v.client_ids, v.family_ids
    opts = [with_loader_criteria(Client, ids_in(Client.id, ids), include_aliases=True),
            with_loader_criteria(Family, ids_in(Family.id, fams), include_aliases=True)]
    for model, col, strict in linked_tables():
        crit = ids_in(col, ids) if strict else or_(col.is_(None), ids_in(col, ids))
        opts.append(with_loader_criteria(model, crit, include_aliases=True))
    return opts


def visible_family_ids(db: Session, firm_id: int, client_ids: list[int]) -> list[int]:
    """Families with a visible member, plus the firm's families with no members at all (so a family
    someone just made, before anyone joins it, stays in their list)."""
    with unscoped(db):
        has_visible = Family.id.in_(select(Client.family_id).where(ids_in(Client.id, client_ids), Client.family_id.is_not(None)))
        empty = ~exists(select(Client.id).where(Client.family_id == Family.id))
        return sorted(db.scalars(select(Family.id).where(Family.firm_id == firm_id, or_(has_visible, empty))))


def scope_session(db: Session, user: User) -> Visible | None:
    """Limit every ORM query on `db` to the clients `user` may see (nothing to do for a partner,
    full-firm staff, investors and the owner). Call once per request, after sign-in."""
    if user.role not in OFFICE_ROLES or user.firm_id is None:
        db.info.pop(INFO_KEY, None)
        return None
    ids = visible_client_ids(db, user)
    if ids is None:
        db.info.pop(INFO_KEY, None)
        return None
    fams = visible_family_ids(db, user.firm_id, ids)
    with unscoped(db):
        profile = profile_of(db, user)
    assign: dict = {}
    if user.role == "rm" or (user.role == "staff" and scope_of(db, user) == "own"):
        assign = {"rm_user_id": user.id}
    elif user.role == "subbroker" and profile is not None and profile.sub_broker_id:
        assign = {"sub_broker_id": profile.sub_broker_id}
    if profile is not None and profile.branch_id:
        assign["branch_id"] = profile.branch_id
    v = Visible(user.id, user.firm_id, user.role, list(ids), fams, assign)
    db.info[INFO_KEY] = v
    return v


def current_limit(db: Session) -> Visible | None:
    return None if db.info.get(SKIP_KEY) else db.info.get(INFO_KEY)


@contextmanager
def unscoped(db: Session):
    """Run queries on the whole firm inside the block (counting for plan limits, uniqueness checks)."""
    before = db.info.get(SKIP_KEY)
    db.info[SKIP_KEY] = True
    try:
        yield db
    finally:
        if before:
            db.info[SKIP_KEY] = before
        else:
            db.info.pop(SKIP_KEY, None)


@event.listens_for(Session, "do_orm_execute")
def _limit_to_visible(state) -> None:
    v = current_limit(state.session)
    if v is None or state.is_column_load:
        return
    if not (state.is_select or state.is_update or state.is_delete):
        return
    state.statement = state.statement.options(*_options(v))


@event.listens_for(Session, "before_flush")
def _assign_new_clients(session: Session, flush_context, instances) -> None:
    """A client made by an RM or sub-broker is theirs (else it would vanish from their own list)."""
    v = session.info.get(INFO_KEY)
    if v is None or not v.assign:
        return
    for obj in list(session.new):
        if isinstance(obj, Client) and obj.firm_id == v.firm_id:
            session.add(ClientAssignment(client=obj, firm_id=v.firm_id, source="created", assigned_by=v.user_id, **v.assign))


@event.listens_for(Session, "after_flush")
def _see_new_rows(session: Session, flush_context) -> None:
    """New clients assigned to the caller, and new families, join what the rest of the request sees."""
    v = session.info.get(INFO_KEY)
    if v is None:
        return
    for obj in session.new:
        if isinstance(obj, ClientAssignment) and v.assign and obj.client_id and obj.client_id not in v.client_ids:
            v.client_ids.append(obj.client_id)
        elif isinstance(obj, Family) and obj.id and obj.firm_id == v.firm_id and obj.id not in v.family_ids:
            v.family_ids.append(obj.id)


# ---------------------------------------------------------------- the request gate

EXPORT_SUFFIXES = (".csv", ".xlsx", ".xls")


def _under(path: str, prefix: str) -> bool:
    return path == prefix or path.startswith(prefix + "/") or path.startswith(prefix + ".")


def is_open(method: str, path: str) -> bool:
    """Paths every signed-in login may use whatever its role (sign-in, own account, scheme search ...)."""
    return any(_under(path, p) and (methods is None or method in methods) for p, methods in OPEN_PATHS)


def menu_for_path(path: str) -> str | None:
    """The menu an /api path belongs to, or None when it maps to none."""
    if not path.startswith("/api/"):
        return None
    best, best_len = None, 0
    for key, _label, prefixes in MENUS:
        for p in prefixes:
            if _under(path, p) and len(p) > best_len:
                best, best_len = key, len(p)
    return best


# POSTs that only read: the rules travel in the body because they do not fit a query string. They need
# View (not Add and edit) and are not written to the audit log as changes (middleware/request_context.py).
READ_POSTS = frozenset({"/api/segments/run"})


def is_read_post(method: str, path: str) -> bool:
    return method == "POST" and path.rstrip("/") in READ_POSTS


def right_for_request(method: str, path: str, query: str = "") -> str:
    low = path.lower()
    fmt = (parse_qs(query).get("format") or [""])[0].lower()
    if low.endswith(EXPORT_SUFFIXES) or "export" in low or fmt in ("csv", "xlsx"):
        return "export"
    if method in ("GET", "HEAD", "OPTIONS") or is_read_post(method, path):
        return "view"
    if method == "DELETE":
        return "delete"
    return "edit"


def firm_wide_reason(path: str) -> str | None:
    for pattern, reason in FIRM_WIDE:
        if pattern.match(path):
            return reason
    return None


def is_firm_setup(method: str, path: str) -> bool:
    return method not in ("GET", "HEAD", "OPTIONS") and FIRM_SETUP.match(path) is not None


@dataclass(frozen=True)
class GateInfo:
    rights: dict[str, set[str]] | None  # None = every right
    limited: bool  # sees only part of the firm's clients


def gate_info(db: Session, user: User) -> GateInfo:
    return GateInfo(rights_for(db, user), user.role in OFFICE_ROLES and _visible_query(db, user) is not None)


def gate_info_for_user_id(user_id: int) -> GateInfo | None:
    from ..db import SessionLocal

    with SessionLocal() as db:
        user = db.get(User, user_id)
        if user is None or not user.is_active:
            return None  # deps answers 401
        return gate_info(db, user)


def gate_decision(method: str, path: str, query: str, info: GateInfo | None) -> dict | None:
    """None to let the request through, else the body of a 403."""
    if info is None or not path.startswith("/api/") or is_open(method, path):
        return None
    reason = firm_wide_reason(path) if info.limited else None
    if reason:
        return {"detail": f"{reason}, so only someone who sees every client can use them. Ask a partner if you need it.",
                "code": "no_permission", "menu": menu_for_path(path), "right": "firm"}
    rights = info.rights
    if rights is None:
        return None
    if is_firm_setup(method, path) and "edit" not in rights.get("settings", set()):
        return {"detail": "This changes how the whole firm is set up, which needs the right to change Settings. "
                          "Ask a partner if you need it.", "code": "no_permission", "menu": "settings", "right": "edit"}
    menu = menu_for_path(path)
    if menu is None:  # deny by default: an office route nobody mapped to a menu
        return {"detail": "Your role cannot use this. Ask a partner if you need it.", "code": "no_permission",
                "menu": None, "right": right_for_request(method, path, query)}
    right = right_for_request(method, path, query)
    if right in rights.get(menu, set()):
        return None
    return {"detail": refusal(menu, right), "code": "no_permission", "menu": menu, "right": right}


class PermissionGate:
    """ASGI middleware: refuses a request whose menu and right the caller's role lacks (403,
    `"code": "no_permission"`). For a login with limited rights, an /api path that maps to no menu
    and is not in OPEN_PATHS is refused too. Signature-only cookie read, like plan_state; deps still
    decides whether the session is valid. A failed check never blocks the request."""

    def __init__(self, app, *, cookie_name: str | None = None):
        self.app = app
        if cookie_name is None:
            from ..security import COOKIE

            cookie_name = COOKIE
        self.cookie_name = cookie_name

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = scope.get("path", "")
        method = scope.get("method", "GET")
        if not path.startswith("/api/") or is_open(method, path):
            await self.app(scope, receive, send)
            return
        from starlette.concurrency import run_in_threadpool
        from starlette.requests import cookie_parser

        from ..security import read_token

        token = None
        for key, value in scope.get("headers", []):
            if key == b"cookie":
                token = cookie_parser(value.decode("latin-1")).get(self.cookie_name)
                break
        user_id = read_token(token) if token else None
        info = None
        if user_id is not None:
            try:
                info = await run_in_threadpool(gate_info_for_user_id, user_id)
            except Exception:
                log.exception("permission check failed")
        refused = gate_decision(method, path, scope.get("query_string", b"").decode("latin-1"), info)
        if refused is None:
            await self.app(scope, receive, send)
            return
        body = json.dumps(refused).encode()
        await send({"type": "http.response.start", "status": 403,
                    "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]})
        await send({"type": "http.response.body", "body": body})


def install(app) -> None:
    """Called by app/middleware/permissions.py (`from ..services.access import install`)."""
    app.add_middleware(PermissionGate)
