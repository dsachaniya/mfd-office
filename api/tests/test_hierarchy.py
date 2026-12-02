"""Team hierarchy (P37): RMs and sub-brokers see only their clients, custom roles limit menus and
rights (no export -> 403 on CSV endpoints), partners still see everything.

Until the integrator wires app/services/access.py into app/deps.py and app/middleware/, the module
fixture `wired` does the same for this file only: it scopes the request session in current_user,
lets rm/subbroker through Partner, limits allowed_client_ids, and wraps the app in PermissionGate.
Once the real wiring is in, the fixture sees it and adds nothing.
"""

from __future__ import annotations

import inspect
import secrets
from typing import Annotated

import pytest
from fastapi import Cookie, HTTPException, Request
from fastapi.testclient import TestClient
from sqlalchemy import delete, select, update

from app import deps
from app.config import settings
from app.db import SessionLocal
from app.main import app
from app.model_parts.hierarchy import AccessRole, Branch, ClientAssignment, SubBroker, TeamProfile
from app.models import Client, Transaction, User
from app.security import COOKIE, hash_password
from app.services import access
from app.services.portfolio import build_book

PASSWORD = "p37-" + secrets.token_urlsafe(10)
TAG = secrets.token_hex(3)


# ---------------------------------------------------------------- wiring (until the integrator's deps.py change)

_original_current_user = deps.current_user
_original_allowed = deps.allowed_client_ids


def _scoped_current_user(request: Request, db: deps.Db, token: Annotated[str | None, Cookie(alias=COOKIE)] = None) -> User:
    user = _original_current_user(request, db, token)
    access.scope_session(db, user)
    return user


def _partner(user: deps.CurrentUser) -> User:
    if user.role not in access.OFFICE_ROLES:
        raise HTTPException(403, "Only the firm's team can do this")
    return user


def _allowed(db, user):
    if user.role != "client":
        return access.visible_client_ids(db, user)
    return _original_allowed(db, user)


def _partner_lets_rm_in() -> bool:
    try:
        deps.partner(User(role="rm"))
        return True
    except HTTPException:
        return False


def _gate_installed() -> bool:
    return any(getattr(m, "cls", None) is access.PermissionGate for m in app.user_middleware)


ASGI = app if _gate_installed() else access.PermissionGate(app)


@pytest.fixture(scope="module", autouse=True)
def wired():
    saved = dict(app.dependency_overrides)
    if "scope_session" not in inspect.getsource(deps.current_user):
        app.dependency_overrides[deps.current_user] = _scoped_current_user
    if not _partner_lets_rm_in():
        app.dependency_overrides[deps.partner] = _partner
    patched = "visible_client_ids" not in inspect.getsource(deps.allowed_client_ids)
    if patched:
        deps.allowed_client_ids = _allowed
    yield
    app.dependency_overrides.clear()
    app.dependency_overrides.update(saved)
    if patched:
        deps.allowed_client_ids = _original_allowed


def sign_in(email: str, password: str = PASSWORD) -> TestClient:
    client = TestClient(ASGI)
    r = client.post("/api/auth/login", json={"email": email, "password": password})
    assert r.status_code == 200, r.text
    return client


# ---------------------------------------------------------------- data

@pytest.fixture(scope="module")
def world(wired):
    """In the demo firm: an RM with two clients, a sub-broker (and its login) with one other client,
    a staff login, and a branch. Everything made here is removed afterwards."""
    with SessionLocal() as db:
        partner = db.scalar(select(User).where(User.email == settings.seed_partner_email))
        firm = partner.firm_id
        holders = list(db.scalars(select(Transaction.client_id).where(Transaction.firm_id == firm).distinct()))
        clients = sorted(holders)
        assert len(clients) >= 4, "the demo firm needs clients with transactions"
        everyone = list(db.scalars(select(Client.id).where(Client.firm_id == firm)))
        # leave any assignments other runs or packages made alone, but these four are ours for now
        mine, theirs, other = clients[:2], clients[2], clients[3]
        db.execute(delete(ClientAssignment).where(ClientAssignment.client_id.in_(clients[:4])))
        branch = Branch(firm_id=firm, name=f"P37 Pune {TAG}")
        db.add(branch)
        db.flush()

        def login(role: str, name: str) -> User:
            u = User(firm_id=firm, email=f"p37-{role}-{TAG}@demo.test", name=name, role=role, password_hash=hash_password(PASSWORD))
            db.add(u)
            db.flush()
            return u

        rm, sub_login, staff = login("rm", "Ravi RM"), login("subbroker", "Sita Sub"), login("staff", "Sam Staff")
        sb = SubBroker(firm_id=firm, code=f"SB{TAG}".upper(), name="Sita Sub", user_id=sub_login.id, branch_id=branch.id)
        db.add(sb)
        db.flush()
        db.add(TeamProfile(user_id=sub_login.id, firm_id=firm, sub_broker_id=sb.id))
        db.add_all([ClientAssignment(client_id=c, firm_id=firm, rm_user_id=rm.id, branch_id=branch.id) for c in mine])
        db.add(ClientAssignment(client_id=theirs, firm_id=firm, sub_broker_id=sb.id, branch_id=branch.id))
        db.commit()
        data = {"firm": firm, "partner": partner.id, "rm": rm.id, "rm_email": rm.email, "sub": sub_login.id,
                "sub_email": sub_login.email, "staff": staff.id, "staff_email": staff.email, "sb": sb.id, "branch": branch.id,
                "mine": mine, "theirs": theirs, "other": other, "everyone": everyone}
    yield data
    with SessionLocal() as db:
        ids = [data["rm"], data["sub"], data["staff"]]
        made = list(db.scalars(select(ClientAssignment.client_id).where(ClientAssignment.source == "created",
                                                                         ClientAssignment.assigned_by.in_(ids))))
        db.execute(delete(ClientAssignment).where(ClientAssignment.client_id.in_(clients[:4] + made)))
        db.execute(delete(Client).where(Client.id.in_(made)))
        db.execute(delete(TeamProfile).where(TeamProfile.user_id.in_(ids)))
        db.execute(delete(SubBroker).where(SubBroker.firm_id == firm, SubBroker.code.like(f"%{TAG.upper()}%")))
        db.execute(delete(AccessRole).where(AccessRole.firm_id == firm, AccessRole.name.like(f"%{TAG}%")))
        db.execute(delete(Branch).where(Branch.firm_id == firm, Branch.name.like(f"%{TAG}%")))
        db.execute(delete(User).where(User.id.in_(ids + list(db.scalars(select(User.id).where(User.email.like(f"%{TAG}%")))))))
        db.commit()


@pytest.fixture(scope="module")
def rm(world) -> TestClient:
    return sign_in(world["rm_email"])


@pytest.fixture(scope="module")
def sub(world) -> TestClient:
    return sign_in(world["sub_email"])


@pytest.fixture(scope="module")
def boss(world) -> TestClient:
    """The demo partner, through the same gate."""
    return sign_in(settings.seed_partner_email, settings.seed_password)


def set_role(world, user_id: int, perms: dict | None) -> int | None:
    """Give a login a custom role with `perms` (None: no custom role)."""
    with SessionLocal() as db:
        p = db.get(TeamProfile, user_id) or TeamProfile(user_id=user_id, firm_id=world["firm"])
        db.add(p)
        if perms is None:
            p.access_role_id = None
            db.commit()
            return None
        role = AccessRole(firm_id=world["firm"], name=f"Test {secrets.token_hex(2)} {TAG}", perms=access.clean_perms(perms))
        db.add(role)
        db.flush()
        p.access_role_id = role.id
        db.commit()
        return role.id


# ---------------------------------------------------------------- an RM sees only assigned clients

def test_rm_sees_only_assigned_clients(world, rm, boss):
    r = rm.get("/api/clients")
    assert r.status_code == 200, r.text
    assert sorted(c["id"] for c in r.json()) == world["mine"]
    everyone = boss.get("/api/clients").json()
    assert {c["id"] for c in everyone} == set(world["everyone"]), "a partner still sees every client"


def test_rm_cannot_open_other_clients(world, rm):
    assert rm.get(f"/api/clients/{world['mine'][0]}").status_code == 200
    assert rm.get(f"/api/clients/{world['other']}").status_code == 404
    assert rm.get("/api/reports/sips", params={"client_id": world["other"]}).status_code == 404


def test_rm_dashboard_counts_only_their_book(world, rm, boss):
    mine = rm.get("/api/dashboard").json()
    assert mine["clients"] == len(world["mine"])
    assert {t["client_id"] for t in mine["top_clients"]} <= set(world["mine"])
    with SessionLocal() as db:
        expected = sum(h.value for h in build_book(db, deps.Scope(world["firm"], world["mine"], None)).open)
    assert abs(mine["aum"] - float(expected)) < 1
    firm = boss.get("/api/dashboard").json()
    assert firm["clients"] == len(world["everyone"])
    assert firm["aum"] >= mine["aum"]


def test_rm_reports_only_their_clients(world, rm, boss):
    rows = rm.get("/api/reports/sips").json()
    rows = rows["rows"] if isinstance(rows, dict) else rows
    assert {r["client_id"] for r in rows} <= set(world["mine"])
    gains = rm.get("/api/reports/notional-gains")
    assert gains.status_code == 200
    body = gains.text
    for cid in set(world["everyone"]) - set(world["mine"]):
        assert f'"client_id":{cid},' not in body.replace(" ", "")
    assert boss.get("/api/reports/sips").status_code == 200


def test_sub_broker_login_sees_its_sub_brokers_clients(world, sub):
    assert [c["id"] for c in sub.get("/api/clients").json()] == [world["theirs"]]
    assert sub.get(f"/api/clients/{world['mine'][0]}").status_code == 404


def test_rm_sees_clients_of_the_sub_brokers_they_look_after(world, rm):
    with SessionLocal() as db:
        db.execute(update(SubBroker).where(SubBroker.id == world["sb"]).values(rm_user_id=world["rm"]))
        db.commit()
    try:
        assert sorted(c["id"] for c in rm.get("/api/clients").json()) == sorted(world["mine"] + [world["theirs"]])
    finally:
        with SessionLocal() as db:
            db.execute(update(SubBroker).where(SubBroker.id == world["sb"]).values(rm_user_id=None))
            db.commit()


def test_branch_scope_sees_the_branch(world):
    staff = sign_in(world["staff_email"])
    assert len(staff.get("/api/clients").json()) == len(world["everyone"]), "staff see the firm by default"
    with SessionLocal() as db:
        db.add(TeamProfile(user_id=world["staff"], firm_id=world["firm"], branch_id=world["branch"], scope="branch"))
        db.commit()
    try:
        got = sorted(c["id"] for c in staff.get("/api/clients").json())
        assert got == sorted(world["mine"] + [world["theirs"]])
    finally:
        with SessionLocal() as db:
            db.execute(delete(TeamProfile).where(TeamProfile.user_id == world["staff"]))
            db.commit()


def test_client_an_rm_creates_is_theirs(world, rm):
    r = rm.post("/api/clients", json={"name": f"New Lead {TAG}"})
    assert r.status_code == 201, r.text
    cid = r.json()["id"]
    with SessionLocal() as db:
        a = db.get(ClientAssignment, cid)
        assert a is not None and a.rm_user_id == world["rm"] and a.source == "created"
    assert cid in {c["id"] for c in rm.get("/api/clients").json()}
    with SessionLocal() as db:
        db.execute(delete(Client).where(Client.id == cid))
        db.commit()


# ---------------------------------------------------------------- rights per menu

def test_role_without_export_gets_403_on_csv(world, rm):
    set_role(world, world["rm"], {"clients": ["view"], "reports": ["view"], "settings": ["view"], "business": ["view"],
                                  "brokerage": ["view"]})
    try:
        client = world["mine"][0]
        for path in ("/api/reports/tax-package.csv", "/api/reports/schedule-112a.csv", "/api/reports/tax-package.xlsx"):
            r = rm.get(path, params={"client_id": client})
            assert r.status_code == 403, (path, r.status_code)
            assert r.json()["code"] == "no_permission" and r.json()["right"] == "export"
        for path in ("/api/brokerage-recon/export.csv", "/api/audit/export", "/api/compliance/pan_missing/export.csv",
                     "/api/consent/export.csv", "/api/settings/team"):
            r = rm.get(path)
            if path.endswith("team"):
                assert r.status_code != 403 or "no_permission" not in r.text  # view is granted; the router decides
            else:
                assert r.status_code == 403 and r.json()["code"] == "no_permission"
        assert rm.get("/api/reports/sips").status_code == 200, "view still works"
        assert rm.get("/api/crm/tasks").status_code == 403, "no CRM in this role"
        assert rm.post("/api/clients", json={"name": "Not allowed"}).status_code == 403, "no edit on clients"
    finally:
        set_role(world, world["rm"], None)


def test_role_with_export_downloads(world, rm):
    set_role(world, world["rm"], {"reports": ["view", "export"], "clients": ["view"]})
    try:
        r = rm.get("/api/reports/tax-package.csv", params={"client_id": world["mine"][0]})
        assert r.status_code != 403, r.text
        assert rm.get("/api/reports/tax-package.csv", params={"client_id": world["other"]}).status_code == 404
    finally:
        set_role(world, world["rm"], None)


def test_partner_keeps_every_right(world, boss):
    r = boss.get("/api/reports/tax-package.csv", params={"client_id": world["other"]})
    assert r.status_code == 200, r.text
    assert boss.get("/api/brokerage-recon/export.csv").status_code != 403
    me = boss.get("/api/hierarchy/me").json()
    assert me["restricted"] is False and me["scope"] == "all"
    assert all(set(v) == set(access.RIGHTS) for v in me["perms"].values())


def test_rm_preset_and_me(world, rm):
    me = rm.get("/api/hierarchy/me").json()
    assert me["role"] == "rm" and me["scope"] == "own" and me["restricted"] is True
    assert "settings" not in me["menus"] and "clients" in me["menus"]
    assert "export" not in me["perms"]["reports"] and "delete" not in me["perms"]["clients"]
    assert rm.get("/api/settings/firm").status_code == 403
    assert rm.get("/api/hierarchy/roles").status_code == 403
    assert rm.get(f"/api/reports/tax-package.csv?client_id={world['mine'][0]}").status_code == 403


def test_require_perm_dependency(world):
    with SessionLocal() as db:
        rm_user = db.get(User, world["rm"])
        partner = db.get(User, world["partner"])
        assert access.can(db, partner, "settings", "delete")
        assert access.can(db, rm_user, "clients", "edit") and not access.can(db, rm_user, "clients", "delete")
        check = access.require_perm("reports", "export").dependency
        with pytest.raises(HTTPException) as e:
            check(db, rm_user)
        assert e.value.status_code == 403
        assert check(db, partner) is partner
    with pytest.raises(ValueError):
        access.require_perm("nowhere", "view")


def test_require_perm_on_a_route(world, rm, boss):
    """Used on a real route it takes no query parameters (a string annotation FastAPI cannot resolve
    would turn db and user into required query fields: every call a 422) and refuses by role."""
    from fastapi.routing import APIRoute

    path = f"/api/reports/__perm_probe_{TAG}"

    def probe(user: Annotated[User, access.require_perm("reports", "export")]) -> dict:
        return {"id": user.id}

    app.add_api_route(path, probe, methods=["GET"])
    try:
        route = next(r for r in app.router.routes if isinstance(r, APIRoute) and r.path == path)
        sub_deps = route.dependant.dependencies[0]
        assert not sub_deps.query_params, [p.name for p in sub_deps.query_params]
        r = boss.get(path)
        assert r.status_code == 200, r.text
        assert r.json()["id"] == world["partner"]
        r = rm.get(path)  # the RM preset has reports view, not export
        assert r.status_code == 403, r.text
    finally:
        app.router.routes[:] = [r for r in app.router.routes if getattr(r, "path", None) != path]


def test_rights_for_requests():
    assert access.menu_for_path("/api/reports/tax-package.csv") == "reports"
    assert access.menu_for_path("/api/hierarchy/book") == "business"
    assert access.menu_for_path("/api/hierarchy/roles") == "settings"
    assert access.is_open("GET", "/api/hierarchy/me") and not access.is_open("GET", "/api/hierarchy/roles")
    assert access.menu_for_path("/api/clientsx") is None
    assert access.is_open("POST", "/api/auth/login") and access.is_open("GET", "/api/arns") and not access.is_open("POST", "/api/arns")
    assert access.menu_for_path("/api/compliance/pan_missing/export.csv") == "reports"
    assert access.menu_for_path("/api/corrections/transactions/1") == "rta"
    assert access.menu_for_path("/api/risk/models/aggressive") == "planning"
    assert access.menu_for_path("/api/whatsapp/templates/1") == "engage"
    assert access.menu_for_path("/api/consent/clients/1") == "clients" and access.menu_for_path("/api/consent/terms") == "settings"
    for path in ("/api/billing", "/api/billing/invoices", "/api/support-access", "/api/jobs/1", "/api/branding", "/api/onboarding"):
        assert access.menu_for_path(path) == "settings", path
    assert access.right_for_request("GET", "/api/consent/export.csv") == "export"
    assert access.right_for_request("POST", "/api/segments/export") == "export"
    assert access.right_for_request("POST", "/api/clients/import/preview", "format=csv") == "export"
    assert access.right_for_request("GET", "/api/clients") == "view"
    assert access.right_for_request("PATCH", "/api/clients/1") == "edit"
    assert access.right_for_request("DELETE", "/api/clients/1") == "delete"
    assert access.clean_perms({"clients": ["export"], "nope": ["view"], "crm": ["fly"]}) == {"clients": ["view", "export"]}


def test_running_segment_rules_is_a_clients_read(world, sub):
    """Segments are client lists under Clients: running rules is a read (View), saving one needs Add and edit."""
    assert access.menu_for_path("/api/segments/run") == "clients" and access.menu_for_path("/api/segments/4") == "clients"
    assert access.right_for_request("POST", "/api/segments/run") == "view"
    assert access.right_for_request("POST", "/api/segments/run/") == "view"
    assert access.right_for_request("POST", "/api/segments") == "edit"
    assert access.is_read_post("POST", "/api/segments/run") and not access.is_read_post("GET", "/api/segments/run")
    view_only = access.GateInfo(rights={m: ({"view"} if m == "clients" else set()) for m in access.MENU_KEYS}, limited=False)
    assert access.gate_decision("POST", "/api/segments/run", "", view_only) is None
    assert access.gate_decision("GET", "/api/segments/fields", "", view_only) is None
    refused = access.gate_decision("POST", "/api/segments", "", view_only)
    assert refused and refused["menu"] == "clients" and refused["right"] == "edit"
    # the built-in Sub-broker preset (Clients view, no Engage) opens the Segments page through the gate
    rules = {"rules": {"match": "all", "rules": []}}
    assert sub.get("/api/segments/fields").status_code == 200
    r = sub.post("/api/segments/run", json=rules)
    assert r.status_code == 200, r.text
    assert sub.post("/api/segments", json={"name": f"Nope {TAG}", **rules}).status_code == 403


def test_visible_client_filter(world):
    with SessionLocal() as db:
        rm_user = db.get(User, world["rm"])
        got = sorted(db.scalars(select(Client.id).where(access.visible_client_filter(rm_user))))
        assert got == world["mine"]
        partner = db.get(User, world["partner"])
        assert len(list(db.scalars(select(Client.id).where(Client.firm_id == world["firm"], access.visible_client_filter(partner))))) == len(world["everyone"])
        assert access.visible_client_ids(db, partner) is None


# ---------------------------------------------------------------- managing the hierarchy

def test_only_a_partner_changes_the_hierarchy(world):
    staff = sign_in(world["staff_email"])
    assert staff.get("/api/hierarchy/roles").status_code == 200
    assert staff.post("/api/hierarchy/roles", json={"name": f"x {TAG}"}).status_code == 403
    assert staff.post("/api/hierarchy/branches", json={"name": f"x {TAG}"}).status_code == 403


def test_roles_branches_sub_brokers_and_people(world, boss):
    r = boss.post("/api/hierarchy/roles", json={"name": f"Back office {TAG}", "perms": {"clients": ["edit"], "reports": ["export"]}})
    assert r.status_code == 201, r.text
    role = r.json()
    assert role["perms"]["clients"] == ["view", "edit"] and role["perms"]["reports"] == ["view", "export"]
    assert boss.post("/api/hierarchy/roles", json={"name": f"back office {TAG}"}).status_code == 400
    listing = boss.get("/api/hierarchy/roles").json()
    assert {m["key"] for m in listing["menus"]} == set(access.MENU_KEYS)
    assert {p["role"] for p in listing["presets"]} == {"staff", "rm", "subbroker"}

    b = boss.post("/api/hierarchy/branches", json={"name": f"Nashik {TAG}", "city": "Nashik"})
    assert b.status_code == 201, b.text
    s = boss.post("/api/hierarchy/sub-brokers", json={"code": f" ab{TAG} ", "name": "Anil B", "arn_code": "4567", "branch_id": b.json()["id"]})
    assert s.status_code == 201, s.text
    assert s.json()["code"] == f"AB{TAG}".upper() and s.json()["arn_code"] == "ARN-4567"
    assert boss.post("/api/hierarchy/sub-brokers", json={"code": f"AB{TAG}", "name": "Dup"}).status_code == 400

    p = boss.patch(f"/api/hierarchy/people/{world['staff']}", json={"access_role_id": role["id"], "branch_id": b.json()["id"]})
    assert p.status_code == 200, p.text
    assert p.json()["access_role"] == role["name"] and p.json()["branch"] == f"Nashik {TAG}"
    people = {x["id"]: x for x in boss.get("/api/hierarchy/people").json()}
    assert people[world["rm"]]["effective_scope"] == "own" and people[world["partner"]]["effective_scope"] == "all"
    assert boss.patch(f"/api/hierarchy/people/{world['partner']}", json={"role": "rm"}).status_code == 400

    staff = sign_in(world["staff_email"])
    assert staff.get("/api/hierarchy/me").json()["custom_role"]["name"] == role["name"]
    assert staff.get("/api/dashboard").status_code == 403, "the custom role has no dashboard"

    gone = boss.delete(f"/api/hierarchy/roles/{role['id']}")
    assert gone.status_code == 204
    assert staff.get("/api/dashboard").status_code == 200, "back to full staff rights"
    assert boss.delete(f"/api/hierarchy/branches/{b.json()['id']}").status_code == 204
    assert boss.delete(f"/api/hierarchy/sub-brokers/{s.json()['id']}").status_code == 204
    with SessionLocal() as db:
        db.execute(delete(TeamProfile).where(TeamProfile.user_id == world["staff"]))
        db.commit()


def test_invite_an_rm(world, boss):
    r = boss.post("/api/hierarchy/people", json={"name": "Neha RM", "email": f"p37-new-{TAG}@demo.test", "role": "rm",
                                                 "branch_id": world["branch"]})
    assert r.status_code == 201, r.text
    assert r.json()["role"] == "rm" and r.json()["invite"] == "invited" and r.json()["branch_id"] == world["branch"]
    with SessionLocal() as db:
        u = db.scalar(select(User).where(User.email == f"p37-new-{TAG}@demo.test"))
        assert u.role == "rm"
        db.execute(delete(TeamProfile).where(TeamProfile.user_id == u.id))
        db.commit()


def test_bulk_assign_and_book(world, boss):
    cids = world["mine"] + [world["other"]]
    r = boss.post("/api/hierarchy/assignments", json={"client_ids": cids, "rm_user_id": world["rm"]})
    assert r.status_code == 200, r.text
    assert r.json()["updated"] == 3
    rows = {x["client_id"]: x for x in boss.get("/api/hierarchy/assignments", params={"rm_user_id": world["rm"]}).json()}
    assert set(rows) == set(cids)
    assert rows[world["mine"][0]]["branch_id"] == world["branch"], "kept"
    assert boss.post("/api/hierarchy/assignments", json={"client_ids": [999999999], "rm_user_id": world["rm"]}).status_code == 400

    book = boss.get("/api/hierarchy/book", params={"by": "rm"}).json()
    mine = next(x for x in book["rows"] if x["id"] == world["rm"])
    assert mine["clients"] == 3
    assert book["totals"]["clients"] == len(world["everyone"])
    with SessionLocal() as db:
        expected = sum(h.value for h in build_book(db, deps.Scope(world["firm"], cids, None)).open)
    assert abs(mine["aum"] - float(expected)) < 1
    by_branch = boss.get("/api/hierarchy/book", params={"by": "branch"}).json()
    assert any(x["id"] == world["branch"] for x in by_branch["rows"])
    by_sb = boss.get("/api/hierarchy/book", params={"by": "subbroker"}).json()
    assert next(x for x in by_sb["rows"] if x["id"] == world["sb"])["clients"] == 1

    # clearing the RM of the extra client takes it back out
    r = boss.post("/api/hierarchy/assignments", json={"client_ids": [world["other"]], "rm_user_id": None, "branch_id": None})
    assert r.json() == {"updated": 0, "cleared": 1}
    with SessionLocal() as db:
        assert db.get(ClientAssignment, world["other"]) is None


def test_rm_book_shows_only_their_own(world, rm):
    book = rm.get("/api/hierarchy/book").json()
    assert book["totals"]["clients"] == len(world["mine"])


def test_assign_from_registrar_codes(world, boss):
    code = f"SB{TAG}".upper()
    with SessionLocal() as db:
        txn = db.scalar(select(Transaction).where(Transaction.client_id == world["other"]).order_by(Transaction.id))
        stranger = db.scalar(select(Transaction).where(Transaction.client_id == world["mine"][0]).order_by(Transaction.id))
        before = {txn.id: txn.sub_broker_code, stranger.id: stranger.sub_broker_code}
        txn.sub_broker_code, stranger.sub_broker_code = code.lower() + " ", f"ZZ{TAG}".upper()
        db.commit()
    try:
        codes = {c["code"]: c for c in boss.get("/api/hierarchy/sub-broker-codes").json()}
        assert codes[code]["sub_broker_id"] == world["sb"] and codes[f"ZZ{TAG}".upper()]["sub_broker_id"] is None
        preview = boss.post("/api/hierarchy/assignments/from-codes", json={}).json()
        assert preview["applied"] is False and preview["changes"] >= 1
        assert {"code": f"ZZ{TAG}".upper(), "clients": 1} in preview["unknown_codes"]
        with SessionLocal() as db:
            assert db.get(ClientAssignment, world["other"]) is None, "a preview saves nothing"
        done = boss.post("/api/hierarchy/assignments/from-codes", json={"apply": True}).json()
        assert done["applied"] is True
        with SessionLocal() as db:
            a = db.get(ClientAssignment, world["other"])
            assert a.sub_broker_id == world["sb"] and a.source == "code" and a.branch_id == world["branch"]
    finally:
        with SessionLocal() as db:
            for tid, old in before.items():
                db.execute(update(Transaction).where(Transaction.id == tid).values(sub_broker_code=old))
            db.execute(delete(ClientAssignment).where(ClientAssignment.client_id == world["other"]))
            db.commit()


# ---------------------------------------------------------------- the gate covers every office route

def _route_calls(dependant) -> set:
    out = set()
    for d in dependant.dependencies:
        out.add(d.call)
        out |= _route_calls(d)
    return out


def test_every_partner_route_maps_to_a_menu():
    """A route behind deps.partner that maps to no menu would be refused to every limited login (deny
    by default), so each one needs a menu, or a place in OPEN_PATHS."""
    import importlib
    import pkgutil

    from fastapi.routing import APIRoute

    from app import routers

    missing = []
    for module in pkgutil.iter_modules(routers.__path__):
        router = getattr(importlib.import_module(f"{routers.__name__}.{module.name}"), "router", None)
        for route in getattr(router, "routes", []):
            if not isinstance(route, APIRoute) or deps.partner not in _route_calls(route.dependant):
                continue
            path = "/api" + route.path
            for method in route.methods:
                if not access.is_open(method, path) and access.menu_for_path(path) is None:
                    missing.append(f"{method} {path}")
    assert not missing, f"map these to a menu in access.MENUS: {sorted(missing)}"


def test_unmapped_paths_are_refused_to_limited_logins():
    limited = access.GateInfo({m: {"view"} for m in access.MENU_KEYS}, True)
    full = access.GateInfo(None, False)
    assert access.gate_decision("GET", "/api/something-new", "", limited)["code"] == "no_permission"
    assert access.gate_decision("GET", "/api/something-new", "", full) is None
    assert access.gate_decision("GET", "/api/auth/me", "", limited) is None
    assert access.gate_decision("GET", "/api/schemes/search", "q=x", limited) is None
    assert access.gate_decision("GET", "/api/clients", "", limited) is None
    # the firm's set-up needs Settings edit even with edit on the menu
    risk_edit = access.GateInfo({**{m: set() for m in access.MENU_KEYS}, "planning": {"view", "edit"}}, True)
    assert access.gate_decision("PUT", "/api/risk/questionnaire", "", risk_edit)["menu"] == "settings"
    assert access.gate_decision("POST", "/api/risk/requests", "", risk_edit) is None
    assert access.gate_decision("GET", "/api/risk/questionnaire", "", risk_edit) is None
    engage = access.GateInfo({**{m: set() for m in access.MENU_KEYS}, "engage": {"view", "edit"}}, False)
    assert access.gate_decision("POST", "/api/engage/templates/3/send", "", engage) is None
    assert access.gate_decision("PATCH", "/api/engage/templates/3", "", engage)["menu"] == "settings"
    # a login that sees part of the firm cannot send campaigns, even with every right
    part = access.GateInfo(None, True)
    assert access.gate_decision("POST", "/api/engage/campaigns/4/send", "", part)["right"] == "firm"
    assert access.gate_decision("GET", "/api/engage/campaigns", "", part) is not None
    assert access.gate_decision("GET", "/api/engage/campaigns", "", full) is None


def test_rm_and_sub_broker_cannot_reach_unlisted_firm_routes(world, rm, sub):
    calls = [
        ("delete", "/api/risk/models/aggressive"), ("put", "/api/risk/questionnaire"), ("delete", "/api/risk/questionnaire"),
        ("delete", "/api/corrections/transactions/1"), ("post", "/api/corrections/merge"),
        ("delete", "/api/whatsapp/templates/1"), ("get", "/api/billing"), ("get", "/api/billing/invoices"),
        ("get", "/api/jobs/1"), ("get", "/api/support-access"), ("put", "/api/compliance/folios/1/nomination"),
        ("get", "/api/compliance/pan_missing/export.csv"), ("get", "/api/engage/campaigns"),
        ("post", "/api/engage/campaigns/1/send"), ("post", "/api/engage/greetings/run"), ("get", "/api/branding"),
    ]
    for who, client in (("rm", rm), ("sub", sub)):
        for method, path in calls:
            r = getattr(client, method)(path, **({"json": {}} if method in ("post", "put") else {}))
            assert r.status_code == 403 and r.json().get("code") == "no_permission", (who, method, path, r.status_code, r.text[:200])
    # what they still need keeps working
    assert rm.get("/api/arns").status_code == 200
    assert rm.get("/api/consent/status").status_code == 200
    assert rm.get("/api/billing/status").status_code == 200
    assert sub.get("/api/alerts/count").status_code != 403


def test_partner_still_reaches_firm_routes(boss):
    assert boss.get("/api/engage/campaigns").status_code == 200
    assert boss.get("/api/billing").status_code != 403
    assert boss.get("/api/compliance/pan_missing/export.csv").status_code == 200


def test_family_an_rm_makes_stays_in_their_list(world, rm):
    # the moved client may be a seeded one: put its family back afterwards, not just clear it
    with SessionLocal() as db:
        moved_client = db.get(Client, world["mine"][0])
        before = (moved_client.family_id, moved_client.is_family_head)
    r = rm.post("/api/families", json={"name": f"P37 family {TAG}"})
    assert r.status_code == 201, r.text
    fid = r.json()["id"]
    try:
        assert fid in {f["id"] for f in rm.get("/api/families").json()}
        assert rm.get(f"/api/families/{fid}").status_code == 200
        moved = rm.post(f"/api/families/{fid}/members", json={"client_ids": [world["mine"][0]]})
        assert moved.status_code == 200, moved.text
        assert rm.post(f"/api/families/{fid}/members", json={"client_ids": [world["other"]]}).status_code in (400, 404)
    finally:
        from app.models import Family

        with SessionLocal() as db:
            db.execute(update(Client).where(Client.family_id == fid).values(family_id=None, is_family_head=False))
            db.execute(update(Client).where(Client.id == world["mine"][0])
                       .values(family_id=before[0], is_family_head=before[1]))
            db.execute(delete(Family).where(Family.id == fid))
            db.commit()


def test_a_large_scope_is_one_parameter(world):
    """70,000 ids would pass Postgres's 65,535 bind-parameter limit as an expanding IN."""
    from app.models import Folio

    with SessionLocal() as db:
        ids = list(range(2_000_000_000, 2_000_070_000)) + world["mine"]
        db.info[access.INFO_KEY] = access.Visible(world["rm"], world["firm"], "rm", ids, [], {})
        got = set(db.scalars(select(Transaction.client_id).join(Folio, Folio.id == Transaction.folio_id)
                             .join(Client, Client.id == Folio.client_id).where(Client.firm_id == world["firm"])))
        assert got and got <= set(world["mine"])
        db.info[access.INFO_KEY] = access.Visible(world["rm"], world["firm"], "rm", [], [], {})
        assert db.scalar(select(Client.id).where(Client.firm_id == world["firm"]).limit(1)) is None
        db.info.pop(access.INFO_KEY)


def test_codes_match_a_sub_brokers_arn(world, boss):
    from app.routers.hierarchy import match_key

    assert match_key("ARN-012345") == match_key("arn 12345") == match_key("12345") == "12345"
    assert match_key(" sb01 ") == "SB01"
    digits = str(700000 + int(TAG, 16) % 99999)
    with SessionLocal() as db:
        db.execute(update(SubBroker).where(SubBroker.id == world["sb"]).values(arn_code=f"ARN-{digits}"))
        txn = db.scalar(select(Transaction).where(Transaction.client_id == world["other"]).order_by(Transaction.id))
        before = (txn.id, txn.sub_broker_code)
        txn.sub_broker_code = f"ARN-0{digits}"
        db.commit()
    try:
        codes = {c["code"]: c for c in boss.get("/api/hierarchy/sub-broker-codes").json()}
        row = codes[f"ARN-0{digits}"]
        assert row["sub_broker_id"] == world["sb"] and row["matched_by"] == "arn"
        preview = boss.post("/api/hierarchy/assignments/from-codes", json={}).json()
        assert any(m["sub_broker_id"] == world["sb"] and m["matched_by"] == "arn" for m in preview["matches"])
    finally:
        with SessionLocal() as db:
            db.execute(update(Transaction).where(Transaction.id == before[0]).values(sub_broker_code=before[1]))
            db.execute(update(SubBroker).where(SubBroker.id == world["sb"]).values(arn_code=None))
            db.commit()


def test_invite_again_and_reset_from_people(world, boss):
    email = f"p37-again-{TAG}@demo.test"
    r = boss.post("/api/hierarchy/people", json={"name": "Om RM", "email": email, "role": "rm"})
    assert r.status_code == 201, r.text
    uid = r.json()["id"]
    assert r.json()["can_invite"] is True
    again = boss.post(f"/api/hierarchy/people/{uid}/invite")
    assert again.status_code == 429, "an invite went a moment ago"
    reset = boss.post(f"/api/hierarchy/people/{uid}/password")
    assert reset.status_code == 200 and reset.json()["ok"] is True, reset.text
    assert boss.post(f"/api/hierarchy/people/{world['partner']}/password").status_code == 404
    staff = sign_in(world["staff_email"])
    assert staff.post(f"/api/hierarchy/people/{uid}/password").status_code == 403
    with SessionLocal() as db:
        db.execute(delete(TeamProfile).where(TeamProfile.user_id == uid))
        db.commit()


def test_book_brokerage_counts_complete_months_only(world, boss):
    """'Last 12 months' on any day is the 12 whole months before this one: the current month, whose
    brokerage has not arrived yet, is not one of them."""
    from datetime import date, timedelta

    from sqlalchemy import func

    from app.models import Brokerage
    from app.routers.hierarchy import month_back

    this_month = date.today().replace(day=1)
    for months in (1, 12):
        book = boss.get("/api/hierarchy/book", params={"by": "rm", "months": months}).json()
        assert book["from"] == month_back(this_month, months).isoformat()
        assert book["to"] == (this_month - timedelta(days=1)).isoformat()
        with SessionLocal() as db:
            expected = db.scalar(select(func.coalesce(func.sum(Brokerage.amount), 0)).where(
                Brokerage.firm_id == world["firm"], Brokerage.month >= month_back(this_month, months),
                Brokerage.month < this_month, Brokerage.client_id.is_not(None)))
        assert abs(book["totals"]["brokerage"] - float(expected)) < 0.01
    assert month_back(date(2026, 12, 1), 12) == date(2025, 12, 1)
