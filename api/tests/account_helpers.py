"""Shared by test_account_flows.py and test_settings.py: run the forgot-password jobs, read the link
out of an account email, sign in, and accept an invite the way the /invite page does."""

from __future__ import annotations

import re

from fastapi.testclient import TestClient
from sqlalchemy import select

from app.db import SessionLocal
from app.jobs import registry
from app.jobs.queue import to_json
from app.jobs.registry import JobContext
from app.main import app
from app.model_parts.jobs import Job
from app.model_parts.mail import MailOutbox

FORGOT = "account.forgot"


def run_forgot_jobs() -> int:
    """Run every waiting "account.forgot" job in this process, as the worker would. Returns how many ran."""
    ran = 0
    while True:
        with SessionLocal() as db:
            job = db.scalars(select(Job).where(Job.kind == FORGOT, Job.status == "queued").order_by(Job.id)
                             .limit(1).with_for_update(skip_locked=True)).first()
            if job is None:
                return ran
            job.status, job.attempts, job.locked_by = "running", job.attempts + 1, "pytest-account"
            db.commit()
            ctx = JobContext(job_id=job.id, kind=job.kind, firm_id=job.firm_id, payload=dict(job.payload or {}),
                             attempt=job.attempts, db=db)
            result = registry.get(FORGOT).fn(ctx)
            job = db.get(Job, job.id)
            job.status, job.result, job.locked_by = "succeeded", to_json(result), None
            db.commit()
            ran += 1

LINK = re.compile(r"/(invite|reset|verify)/([A-Za-z0-9_-]{20,})")


def emails_to(address: str, after_id: int = 0) -> list[MailOutbox]:
    with SessionLocal() as db:
        return list(db.scalars(select(MailOutbox).where(MailOutbox.to_address == address.lower(), MailOutbox.id > after_id)
                               .order_by(MailOutbox.id)))


def link(address: str, page: str, after_id: int = 0) -> str:
    """The token in the newest email to `address` that links to /<page>/<token>."""
    for row in reversed(emails_to(address, after_id)):
        for found in LINK.finditer(row.text or ""):
            if found.group(1) == page:
                assert found.group(2) in (row.html or ""), "the HTML carries the same link"
                return found.group(2)
    raise AssertionError(f"no /{page}/ link emailed to {address}")


def sign_in(email: str, password: str) -> TestClient:
    client = TestClient(app)
    r = client.post("/api/auth/login", json={"email": email, "password": password})
    assert r.status_code == 200, r.text
    return client


def accept_invite(email: str, password: str, after_id: int = 0) -> TestClient:
    token = link(email, "invite", after_id)
    r = TestClient(app).post("/api/account/invite/accept", json={"token": token, "password": password})
    assert r.status_code == 200, r.text
    return sign_in(email, password)
