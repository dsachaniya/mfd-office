"""CRM (P29): leads, tasks, notes, service requests, the client timeline and the daily digest.

Every test builds its own firms inside one transaction that is rolled back at the end (the API is
pointed at the same session), so nothing here is kept. Audit events the request middleware writes
on its own connection stay (they are append-only), tagged by firm ids that no longer exist.
"""

from __future__ import annotations

import secrets
from datetime import UTC, date, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db import engine, get_db
from app.jobs import registry
from app.jobs.handlers import crm as crm_jobs
from app.jobs.registry import JobContext
from app.main import app
from app.model_parts.crm import Lead, Note, ServiceRequest, Task
from app.model_parts.mail import MailOutbox
from app.models import Arn, Client, Family, Firm, User
from app.security import hash_password
from app.services import crm


@pytest.fixture
def sandbox():
    connection = engine.connect()
    outer = connection.begin()
    session = Session(bind=connection, join_transaction_mode="create_savepoint", expire_on_commit=False)

    def override():
        yield session

    app.dependency_overrides[get_db] = override
    yield session
    app.dependency_overrides.pop(get_db, None)
    session.close()
    outer.rollback()
    connection.close()


def sign_in(email: str, password: str) -> TestClient:
    c = TestClient(app)
    r = c.post("/api/auth/login", json={"email": email, "password": password})
    assert r.status_code == 200, r.text
    return c


def pan() -> str:
    return "".join(secrets.choice("ABCDEFGHJK") for _ in range(5)) + f"{secrets.randbelow(10000):04d}" + "Z"


class World:
    """A firm with a partner, a staff member, a family (head with a login, and a spouse) and an
    unrelated client; and a second firm with its own partner and client."""

    def __init__(self, db: Session):
        tag = secrets.token_hex(4)
        self.tag = tag
        self.password = secrets.token_urlsafe(12)
        pw = hash_password(self.password)
        self.firm = Firm(name=f"CRM Test {tag}", contact_email=f"office-{tag}@crm.test")
        self.other_firm = Firm(name=f"CRM Other {tag}")
        db.add_all([self.firm, self.other_firm])
        db.flush()
        f = self.firm.id
        self.arn = Arn(firm_id=f, code=f"ARN-{secrets.randbelow(10**6)}", holder_name="Pat Partner", is_primary=True)
        self.partner = User(firm_id=f, email=f"partner-{tag}@crm.test", name="Pat Partner", role="partner", password_hash=pw)
        self.staff = User(firm_id=f, email=f"staff-{tag}@crm.test", name="Sam Staff", role="staff", password_hash=pw)
        self.family = Family(firm_id=f, name="Mehta family")
        self.other_partner = User(firm_id=self.other_firm.id, email=f"other-{tag}@crm.test", name="Olu Other",
                                  role="partner", password_hash=pw)
        db.add_all([self.arn, self.partner, self.staff, self.family, self.other_partner])
        db.flush()
        self.head = Client(firm_id=f, family_id=self.family.id, name="Asha Mehta", pan=pan(), email=f"asha-{tag}@crm.test",
                           mobile="9800000001", is_family_head=True)
        self.spouse = Client(firm_id=f, family_id=self.family.id, name="Ravi Mehta", pan=pan())
        self.stranger = Client(firm_id=f, name="Kiran Rao", pan=pan(), email=f"kiran-{tag}@crm.test")
        self.foreign = Client(firm_id=self.other_firm.id, name="Other Firm Client", pan=pan())
        db.add_all([self.head, self.spouse, self.stranger, self.foreign])
        db.flush()
        self.investor = User(firm_id=f, email=f"login-{tag}@crm.test", name="Asha Mehta", role="client",
                             client_id=self.head.id, password_hash=pw)
        self.stranger_login = User(firm_id=f, email=f"kiran-login-{tag}@crm.test", name="Kiran Rao", role="client",
                                   client_id=self.stranger.id, password_hash=pw)
        db.add_all([self.investor, self.stranger_login])
        db.flush()
        self.db = db

    def office(self) -> TestClient:
        return sign_in(self.partner.email, self.password)

    def staffer(self) -> TestClient:
        return sign_in(self.staff.email, self.password)

    def me(self) -> TestClient:
        return sign_in(self.investor.email, self.password)

    def kiran(self) -> TestClient:
        return sign_in(self.stranger_login.email, self.password)

    def other_office(self) -> TestClient:
        return sign_in(self.other_partner.email, self.password)


@pytest.fixture
def world(sandbox) -> World:
    return World(sandbox)


def outbox(db: Session, address: str) -> list[MailOutbox]:
    return list(db.scalars(select(MailOutbox).where(func.lower(MailOutbox.to_address) == address.lower()).order_by(MailOutbox.id)))


# ---------------------------------------------------------------- acceptance: investors never read notes or tasks

def test_investor_cannot_read_notes_or_tasks(world: World):
    office = world.office()
    note = office.post("/api/crm/notes", json={"client_id": world.head.id, "kind": "meeting", "body": "Discussed retirement; nervous about equity."})
    assert note.status_code == 201, note.text
    task = office.post("/api/crm/tasks", json={"title": "Send rebalancing plan", "client_id": world.head.id, "due_on": str(date.today())})
    assert task.status_code == 201, task.text
    lead = office.post("/api/crm/leads", json={"name": "Neha Shah", "source": "referral"})
    assert lead.status_code == 201

    me = world.me()
    for path in (
        "/api/crm/overview", "/api/crm/team", "/api/crm/leads", f"/api/crm/leads/{lead.json()['id']}",
        "/api/crm/tasks", f"/api/crm/notes?client_id={world.head.id}", f"/api/crm/clients/{world.head.id}/timeline",
        "/api/crm/requests",
    ):
        r = me.get(path)
        assert r.status_code in (403, 404), (path, r.status_code)
    for method, path, body in (
        ("post", "/api/crm/notes", {"client_id": world.head.id, "body": "x"}),
        ("patch", f"/api/crm/notes/{note.json()['id']}", {"body": "changed"}),
        ("delete", f"/api/crm/notes/{note.json()['id']}", None),
        ("post", "/api/crm/tasks", {"title": "do it", "client_id": world.head.id}),
        ("patch", f"/api/crm/tasks/{task.json()['id']}", {"status": "done"}),
        ("delete", f"/api/crm/tasks/{task.json()['id']}", None),
        ("post", f"/api/crm/leads/{lead.json()['id']}/convert", {}),
    ):
        kw = {"json": body} if body is not None else {}
        r = getattr(me, method)(path, **kw)
        assert r.status_code in (403, 404), (method, path, r.status_code)

    # the investor's own routes never carry notes or tasks or who in the office handles things
    mine = me.get("/api/crm/my/requests")
    assert mine.status_code == 200
    text = mine.text
    assert "retirement" not in text and "rebalancing" not in text
    world.db.refresh(world.db.get(Note, note.json()["id"]))
    assert world.db.get(Note, note.json()["id"]).body.startswith("Discussed")


def test_other_firm_cannot_reach_this_firms_crm(world: World):
    office = world.office()
    lead = office.post("/api/crm/leads", json={"name": "Neha Shah"}).json()
    note = office.post("/api/crm/notes", json={"client_id": world.head.id, "body": "Private"}).json()
    task = office.post("/api/crm/tasks", json={"title": "Call back", "client_id": world.head.id}).json()
    other = world.other_office()
    assert other.get(f"/api/crm/leads/{lead['id']}").status_code == 404
    assert other.patch(f"/api/crm/notes/{note['id']}", json={"body": "hacked"}).status_code == 404
    assert other.patch(f"/api/crm/tasks/{task['id']}", json={"status": "done"}).status_code == 404
    assert other.get(f"/api/crm/clients/{world.head.id}/timeline").status_code == 404
    assert other.post("/api/crm/notes", json={"client_id": world.head.id, "body": "x"}).status_code == 404
    assert all(r["id"] != lead["id"] for r in other.get("/api/crm/leads?stage=all").json())
    assert other.get("/api/crm/tasks?status=all").json() == []
    # and this firm cannot link its own rows to another firm's client
    assert office.post("/api/crm/tasks", json={"title": "x y", "client_id": world.foreign.id}).status_code == 404
    assert office.post("/api/crm/tasks", json={"title": "x y", "assigned_to": world.other_partner.id}).status_code == 400


# ---------------------------------------------------------------- acceptance: converting a lead creates a client

def test_converting_a_lead_creates_a_client(world: World):
    office = world.office()
    r = office.post("/api/crm/leads", json={
        "name": "Neha Shah", "email": f"neha-{world.tag}@crm.test", "mobile": "9811111111", "city": "Surat",
        "source": "referral", "source_detail": "Asha Mehta", "expected_amount": 500000,
        "next_follow_up": str(date.today()), "notes": "Wants a child education plan",
    })
    assert r.status_code == 201, r.text
    lead = r.json()
    assert lead["stage"] == "new" and lead["owner_id"] == world.partner.id and lead["follow_up_due"] is True
    office.post("/api/crm/notes", json={"lead_id": lead["id"], "kind": "call", "body": "First call, asked for a plan"})
    office.post("/api/crm/tasks", json={"title": "Send the plan", "lead_id": lead["id"]})
    assert office.patch(f"/api/crm/leads/{lead['id']}", json={"stage": "won"}).status_code == 400
    assert office.patch(f"/api/crm/leads/{lead['id']}", json={"stage": "proposal"}).json()["stage"] == "proposal"

    p = pan()
    done = office.post(f"/api/crm/leads/{lead['id']}/convert", json={"pan": p, "new_family": True})
    assert done.status_code == 201, done.text
    out = done.json()
    client = world.db.get(Client, out["client_id"])
    assert client is not None and client.firm_id == world.firm.id
    assert (client.name, client.email, client.mobile, client.city, client.pan) == ("Neha Shah", f"neha-{world.tag}@crm.test", "9811111111", "Surat", p)
    assert client.arn_id == world.arn.id  # the firm's primary ARN
    assert client.family_id is not None and client.is_family_head
    assert client.notes is None  # Client.notes reaches the investor; the lead's notes must not
    assert out["lead"]["stage"] == "won" and out["lead"]["client_id"] == client.id

    # the client is a normal client of the firm now
    listed = office.get(f"/api/clients/{client.id}")
    assert listed.status_code == 200 and listed.json()["name"] == "Neha Shah"
    # the lead's call and task moved onto the client's timeline, with a note that it converted
    tl = office.get(f"/api/crm/clients/{client.id}/timeline").json()
    kinds = [e["type"] for e in tl["events"]]
    assert "call" in kinds and "task" in kinds and "note" in kinds
    assert tl["from_lead"]["id"] == lead["id"]
    assert any(e.get("note", {}).get("body") == "Wants a child education plan" for e in tl["events"])
    # a second conversion is refused
    assert office.post(f"/api/crm/leads/{lead['id']}/convert", json={}).status_code == 409
    assert office.patch(f"/api/crm/leads/{lead['id']}", json={"stage": "lost"}).status_code == 409


def test_convert_refuses_a_pan_the_firm_has(world: World):
    office = world.office()
    lead = office.post("/api/crm/leads", json={"name": "Dup Person"}).json()
    r = office.post(f"/api/crm/leads/{lead['id']}/convert", json={"pan": world.head.pan})
    assert r.status_code == 409
    assert world.db.get(Lead, lead["id"]).client_id is None
    # another firm's ARN or family cannot be used
    other_arn = Arn(firm_id=world.other_firm.id, code="ARN-OTHER", holder_name="x")
    world.db.add(other_arn)
    world.db.flush()
    assert office.post(f"/api/crm/leads/{lead['id']}/convert", json={"arn_id": other_arn.id}).status_code == 400


# ---------------------------------------------------------------- acceptance: a request on /my reaches the office and its status comes back

def test_request_from_my_reaches_the_queue_and_status_comes_back(world: World):
    me = world.me()
    r = me.post("/api/crm/my/requests", json={"kind": "call_back", "details": "About my SIP", "preferred_time": "After 6 pm"})
    assert r.status_code == 201, r.text
    req = r.json()
    assert req["status"] == "open" and req["status_label"] == "Received"
    assert "assigned_to" not in req and "raised_by" not in req  # nothing about the office's people
    # the office hears about it
    assert outbox(world.db, world.partner.email)[-1].subject.startswith("New request from Asha Mehta")
    assert outbox(world.db, world.firm.contact_email)

    office = world.office()
    queue = office.get("/api/crm/requests").json()
    mine = [q for q in queue if q["id"] == req["id"]]
    assert mine and mine[0]["client_name"] == "Asha Mehta" and mine[0]["channel"] == "investor"
    assert world.office().get("/api/crm/overview").json()["counts"]["open_requests"] >= 1

    # a duplicate is refused while the first is open
    assert me.post("/api/crm/my/requests", json={"kind": "call_back"}).status_code == 409

    before = len(outbox(world.db, world.head.email))
    up = office.patch(f"/api/crm/requests/{req['id']}", json={"status": "in_progress", "assigned_to": world.staff.id})
    assert up.status_code == 200 and up.json()["assigned_to_name"] == "Sam Staff"
    seen = me.get("/api/crm/my/requests").json()["requests"]
    assert [x["status"] for x in seen if x["id"] == req["id"]] == ["in_progress"]
    assert len(outbox(world.db, world.head.email)) == before + 1

    done = office.patch(f"/api/crm/requests/{req['id']}", json={"status": "done", "response": "Called on Tuesday; SIP date moved."})
    assert done.status_code == 200
    seen = me.get("/api/crm/my/requests").json()["requests"]
    got = [x for x in seen if x["id"] == req["id"]][0]
    assert got["status"] == "done" and got["status_label"] == "Done" and got["response"].startswith("Called on Tuesday")
    mail = outbox(world.db, world.head.email)[-1]
    assert mail.subject == "Your request is done" and "SIP date moved" in (mail.text or "")
    # closed now: it moved out of the open queue and the investor cannot cancel it
    assert all(q["id"] != req["id"] for q in office.get("/api/crm/requests").json())
    assert any(q["id"] == req["id"] for q in office.get("/api/crm/requests?status=closed").json())
    assert me.post(f"/api/crm/my/requests/{req['id']}/cancel").status_code == 409


def test_investor_requests_are_their_own(world: World):
    me = world.me()
    # a family head may ask on a member's behalf, not for someone outside the family
    ok = me.post("/api/crm/my/requests", json={"kind": "statement", "topic": "Capital gains", "client_id": world.spouse.id})
    assert ok.status_code == 201 and ok.json()["client_name"] == "Ravi Mehta"
    assert me.post("/api/crm/my/requests", json={"kind": "statement", "client_id": world.stranger.id}).status_code == 404
    assert me.post("/api/crm/my/requests", json={"kind": "statement", "client_id": world.foreign.id}).status_code == 404
    # another investor neither sees nor cancels it
    kiran = world.kiran()
    assert all(r["id"] != ok.json()["id"] for r in kiran.get("/api/crm/my/requests").json()["requests"])
    assert kiran.post(f"/api/crm/my/requests/{ok.json()['id']}/cancel").status_code == 404
    # the office cannot use the investor routes
    assert world.office().get("/api/crm/my/requests").status_code == 403
    # the investor can cancel their own open one; the office hears about it
    c = me.post(f"/api/crm/my/requests/{ok.json()['id']}/cancel")
    assert c.status_code == 200 and c.json()["status"] == "cancelled"
    assert world.db.get(ServiceRequest, ok.json()["id"]).closed_by == world.investor.id


def test_office_logs_a_request_for_a_client(world: World):
    office = world.staffer()
    r = office.post("/api/crm/requests", json={"client_id": world.stranger.id, "kind": "update_details", "topic": "Address",
                                                "details": "Moved to Pune"})
    assert r.status_code == 201, r.text
    assert r.json()["channel"] == "office" and r.json()["assigned_to"] == world.staff.id
    assert office.post("/api/crm/requests", json={"client_id": world.foreign.id, "kind": "call_back"}).status_code == 404
    # the investor sees the office-logged request on /my
    assert any(x["topic"] == "Address" for x in world.kiran().get("/api/crm/my/requests").json()["requests"])


# ---------------------------------------------------------------- tasks, notes, timeline

def test_tasks_filters_and_completion(world: World):
    office = world.office()
    today = date.today()
    a = office.post("/api/crm/tasks", json={"title": "Due today", "due_on": str(today), "client_id": world.head.id}).json()
    b = office.post("/api/crm/tasks", json={"title": "Overdue one", "due_on": str(today - timedelta(days=3)),
                                             "assigned_to": world.staff.id, "priority": "high"}).json()
    c = office.post("/api/crm/tasks", json={"title": "Next month", "due_on": str(today + timedelta(days=30))}).json()
    assert a["assigned_to"] == world.partner.id and b["assigned_to_name"] == "Sam Staff"
    ids = lambda rows: {r["id"] for r in rows}  # noqa: E731
    assert ids(office.get("/api/crm/tasks?mine=1").json()) == {a["id"], c["id"]}
    assert b["id"] in ids(office.get("/api/crm/tasks?due=overdue").json())
    assert ids(office.get(f"/api/crm/tasks?client_id={world.head.id}").json()) == {a["id"]}
    staff = world.staffer()
    assert ids(staff.get("/api/crm/tasks?mine=1").json()) == {b["id"]}
    done = staff.patch(f"/api/crm/tasks/{b['id']}", json={"status": "done"})
    assert done.status_code == 200 and done.json()["completed_at"] is not None
    assert b["id"] not in ids(office.get("/api/crm/tasks").json())
    assert b["id"] in ids(office.get("/api/crm/tasks?status=done").json())
    reopened = staff.patch(f"/api/crm/tasks/{b['id']}", json={"status": "open"}).json()
    assert reopened["completed_at"] is None
    assert office.delete(f"/api/crm/tasks/{c['id']}").status_code == 204
    assert world.db.get(Task, c["id"]) is None


def test_notes_and_timeline(world: World):
    office = world.office()
    n = office.post("/api/crm/notes", json={"client_id": world.head.id, "kind": "meeting", "body": "Annual review",
                                             "happened_at": "2026-01-10T11:00:00"}).json()
    assert n["kind_label"] == "Meeting"
    office.post("/api/crm/tasks", json={"title": "Send review pack", "client_id": world.head.id})
    world.me().post("/api/crm/my/requests", json={"kind": "statement", "topic": "Valuation"})
    tl = office.get(f"/api/crm/clients/{world.head.id}/timeline").json()
    types = [e["type"] for e in tl["events"]]
    assert set(types) >= {"meeting", "task", "request"}
    assert tl["open_tasks"] == 1
    # newest first: the January meeting is last
    assert types[-1] == "meeting"
    # staff cannot change a partner's note; the partner can
    assert world.staffer().patch(f"/api/crm/notes/{n['id']}", json={"body": "edited"}).status_code == 403
    assert office.patch(f"/api/crm/notes/{n['id']}", json={"body": "Annual review, edited"}).json()["body"].endswith("edited")
    assert office.get("/api/crm/notes").status_code == 400
    assert len(office.get(f"/api/crm/notes?client_id={world.head.id}").json()) == 1


def test_leads_list_and_pipeline(world: World):
    office = world.office()
    office.post("/api/crm/leads", json={"name": "Lead One", "expected_amount": 100000, "stage": "contacted"})
    lost = office.post("/api/crm/leads", json={"name": "Lead Two", "expected_amount": 50000}).json()
    office.patch(f"/api/crm/leads/{lost['id']}", json={"stage": "lost", "lost_reason": "Went with a bank"})
    assert office.post("/api/crm/leads", json={"name": "Bad", "email": "not-an-email"}).status_code == 422
    open_names = {r["name"] for r in office.get("/api/crm/leads").json()}
    assert "Lead One" in open_names and "Lead Two" not in open_names
    assert {r["name"] for r in office.get("/api/crm/leads?stage=lost").json()} == {"Lead Two"}
    assert [r["name"] for r in office.get("/api/crm/leads?stage=all&q=one").json()] == ["Lead One"]
    ov = office.get("/api/crm/overview").json()
    by = {p["stage"]: p for p in ov["pipeline"]}
    assert by["contacted"]["count"] == 1 and by["contacted"]["expected_amount"] == 100000
    assert ov["counts"]["pipeline_amount"] == 100000
    detail = office.get(f"/api/crm/leads/{lost['id']}").json()
    assert detail["lost_reason"] == "Went with a bank" and detail["activity"] == [] and detail["tasks"] == []
    assert office.delete(f"/api/crm/leads/{lost['id']}").status_code == 204


# ---------------------------------------------------------------- the daily digest

def test_task_digest_emails_each_person_once(world: World):
    db = world.db
    today = crm.today_ist()
    db.add_all([
        Task(firm_id=world.firm.id, title="Call Asha", due_on=today, assigned_to=world.staff.id, client_id=world.head.id),
        Task(firm_id=world.firm.id, title="Old one", due_on=today - timedelta(days=2), assigned_to=world.staff.id),
        Task(firm_id=world.firm.id, title="Nobody's", due_on=today),
        Task(firm_id=world.firm.id, title="Not yet", due_on=today + timedelta(days=2), assigned_to=world.partner.id),
        Task(firm_id=world.firm.id, title="Finished", due_on=today, assigned_to=world.partner.id, status="done"),
        Lead(firm_id=world.firm.id, name="Follow Me", stage="contacted", next_follow_up=today, owner_id=world.partner.id),
    ])
    db.flush()
    assert registry.has("crm.task_digest")
    out = crm_jobs.task_digest(JobContext(job_id=0, kind="crm.task_digest", firm_id=world.firm.id, payload={}, attempt=1, db=db))
    assert out["people"] == 2 and out["emails"] == 2
    staff_mail = outbox(db, world.staff.email)
    assert len(staff_mail) == 1
    assert staff_mail[0].subject == "Your day: 1 due today, 1 overdue"
    assert "Call Asha — Asha Mehta" in staff_mail[0].text and "Old one" in staff_mail[0].text
    partner_mail = outbox(db, world.partner.email)
    assert len(partner_mail) == 1
    body = partner_mail[0].text
    assert "Nobody's" in body and "(not assigned)" in body and "Follow Me" in body
    assert "Not yet" not in body and "Finished" not in body
    # a firm with nothing due gets nothing
    out2 = crm.task_digest(db, world.other_firm.id)
    assert out2["emails"] == 0


def test_work_of_someone_who_left_goes_to_the_partners(world: World):
    db = world.db
    today = crm.today_ist()
    left = Task(firm_id=world.firm.id, title="Left behind", due_on=today, assigned_to=world.staff.id)
    db.add_all([left, Lead(firm_id=world.firm.id, name="Orphan Lead", stage="new", next_follow_up=today,
                           owner_id=world.staff.id)])
    world.staff.is_active = False
    db.flush()
    out = crm.task_digest(db, world.firm.id)
    assert out["people"] == 1
    assert outbox(db, world.staff.email) == []
    body = outbox(db, world.partner.email)[0].text
    assert "Left behind" in body and "Orphan Lead" in body and body.count("(was Sam Staff)") == 2
    # and the partner's Today page shows the task
    ov = world.office().get("/api/crm/overview").json()
    assert left.id in {t["id"] for t in ov["my_tasks"]}


# ---------------------------------------------------------------- erasure and converted leads

@pytest.mark.parametrize("hold", [True, False])
def test_erasing_a_converted_client_removes_the_lead(world: World, hold: bool):
    from app.services.data_erasure import erase_client

    office = world.office()
    email = f"erase-{world.tag}@crm.test"
    lead = office.post("/api/crm/leads", json={"name": "Erase Me Lead", "email": email, "mobile": "9822222222",
                                               "city": "Rajkot", "notes": "Private words"}).json()
    office.post("/api/crm/notes", json={"lead_id": lead["id"], "body": "Met at the event"})
    client_id = office.post(f"/api/crm/leads/{lead['id']}/convert", json={"pan": pan()}).json()["client_id"]
    erase_client(world.db, world.db.get(Client, client_id), hold=hold)
    world.db.flush()
    left = world.db.scalar(select(func.count()).select_from(Lead).where(
        Lead.firm_id == world.firm.id, (Lead.name == "Erase Me Lead") | (Lead.email == email) | (Lead.id == lead["id"])))
    assert left == 0
    assert world.db.scalar(select(func.count()).select_from(Note).where(Note.lead_id == lead["id"])) == 0


def test_a_converted_lead_cannot_be_deleted(world: World):
    office = world.office()
    lead = office.post("/api/crm/leads", json={"name": "Keep My History"}).json()
    office.post("/api/crm/notes", json={"lead_id": lead["id"], "kind": "call", "body": "First call"})
    client_id = office.post(f"/api/crm/leads/{lead['id']}/convert", json={"pan": pan()}).json()["client_id"]
    assert office.delete(f"/api/crm/leads/{lead['id']}").status_code == 409
    assert world.db.get(Lead, lead["id"]) is not None
    assert any(e["type"] == "call" for e in office.get(f"/api/crm/clients/{client_id}/timeline").json()["events"])
    # an open lead still can be
    other = office.post("/api/crm/leads", json={"name": "Not a client"}).json()
    assert office.delete(f"/api/crm/leads/{other['id']}").status_code == 204


def test_nobody_yet_stays_unassigned_on_create(world: World):
    office = world.office()
    task = office.post("/api/crm/tasks", json={"title": "For the partners", "assigned_to": None}).json()
    assert task["assigned_to"] is None
    assert office.post("/api/crm/tasks", json={"title": "Mine by default"}).json()["assigned_to"] == world.partner.id
    lead = office.post("/api/crm/leads", json={"name": "No Owner", "owner_id": None}).json()
    assert lead["owner_id"] is None
    assert office.post("/api/crm/leads", json={"name": "My Lead"}).json()["owner_id"] == world.partner.id
    req = office.post("/api/crm/requests", json={"client_id": world.head.id, "kind": "call_back", "assigned_to": None}).json()
    assert req["assigned_to"] is None


def test_timezone_today_is_indian():
    # 20:00 UTC on 1 Jan is already 2 Jan in India
    assert crm.today_ist(datetime(2026, 1, 1, 20, 0, tzinfo=UTC)) == date(2026, 1, 2)
