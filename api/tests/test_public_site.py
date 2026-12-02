"""Public site (P15): the per-firm investor privacy notice at /p/<slug>/privacy reads
GET /api/public/brand/<slug> without a sign-in and must get the firm's name and contact from it."""

import secrets

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete

from app.db import SessionLocal
from app.main import app
from app.models import Firm


@pytest.fixture
def firm():
    """A throwaway firm with contact details; deleted afterwards."""
    slug = f"privacy-{secrets.token_hex(4)}"
    with SessionLocal() as db:
        row = Firm(name="Notice Test Advisers", slug=slug, contact_email="care@notice.test", phone="+91 98765 43210",
                   address="1 Test Road, Pune")
        db.add(row)
        db.commit()
        firm_id = row.id
    yield {"id": firm_id, "slug": slug}
    with SessionLocal() as db:
        db.execute(delete(Firm).where(Firm.id == firm_id))
        db.commit()


def test_notice_data_needs_no_sign_in(firm):
    anonymous = TestClient(app)
    r = anonymous.get(f"/api/public/brand/{firm['slug']}")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["name"] == "Notice Test Advisers"
    assert body["contact_email"] == "care@notice.test"
    assert body["phone"] == "+91 98765 43210"


def test_slug_is_case_insensitive(firm):
    r = TestClient(app).get(f"/api/public/brand/{firm['slug'].upper()}")
    assert r.status_code == 200
    assert r.json()["name"] == "Notice Test Advisers"


def test_unknown_slug_is_not_found():
    r = TestClient(app).get(f"/api/public/brand/no-such-firm-{secrets.token_hex(3)}")
    assert r.status_code == 404


def test_inactive_firm_shows_no_notice(firm):
    with SessionLocal() as db:
        db.get(Firm, firm["id"]).is_active = False
        db.commit()
    assert TestClient(app).get(f"/api/public/brand/{firm['slug']}").status_code == 404


def test_public_answer_leaks_nothing_private(firm):
    """Only what a firm chooses to show before sign-in: no ids, no internal fields."""
    body = TestClient(app).get(f"/api/public/brand/{firm['slug']}").json()
    assert "id" not in body and "is_active" not in body and "created_at" not in body
