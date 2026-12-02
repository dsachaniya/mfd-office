"""Tests run against the seeded development database (python -m app.seed)."""

import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.main import app


def _login(email: str) -> TestClient:
    client = TestClient(app)
    r = client.post("/api/auth/login", json={"email": email, "password": settings.seed_password})
    assert r.status_code == 200, r.text
    return client


@pytest.fixture(scope="session")
def partner() -> TestClient:
    return _login(settings.seed_partner_email)


@pytest.fixture(scope="session")
def investor() -> TestClient:
    """A client (family head) login."""
    return _login(settings.seed_client_email)
