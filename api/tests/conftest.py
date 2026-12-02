"""Two ways to run the tests.

- Default: against the seeded development database in DATABASE_URL (python -m app.seed).
- TEST_EPHEMERAL_DB=1 (CI): a new, empty database is made next to DATABASE_URL's, migrated with
  `alembic upgrade head`, seeded with `python -m app.seed --offline` (no network), used for the
  session and dropped at the end. TEST_KEEP_DB=1 keeps it; TEST_DATABASE_NAME names it.
  The connecting role needs CREATEDB.

The database must be chosen before anything imports app.config, so the ephemeral one is made here,
at import time; the `database` fixture then migrates and seeds it before the first test.
"""

from __future__ import annotations

import os
import secrets
import subprocess
import sys
from pathlib import Path

import pytest

API_DIR = Path(__file__).resolve().parent.parent
EPHEMERAL = os.environ.get("TEST_EPHEMERAL_DB", "").strip().lower() in ("1", "true", "yes")
KEEP = os.environ.get("TEST_KEEP_DB", "").strip().lower() in ("1", "true", "yes")
# Firms that other tests make get no billing trial (test_billing turns it on for its own firms),
# and their partners never accept the Terms (test_consent switches the gate on itself).
os.environ.setdefault("BILLING_AUTO_TRIAL", "false")
os.environ.setdefault("CONSENT_ENFORCE", "0")


def _env_file_value(name: str) -> str | None:
    """A value from api/.env, without importing the app (which would fix the database too early)."""
    path = API_DIR / ".env"
    if not path.exists():
        return None
    for line in path.read_text().splitlines():
        key, sep, value = line.strip().partition("=")
        if sep and key.strip() == name and not line.lstrip().startswith("#"):
            return value.strip().strip('"').strip("'")
    return None


def _setting(name: str) -> str | None:
    return os.environ.get(name) or _env_file_value(name)


def _admin_url(url):
    """The same server, on the maintenance database, as a plain libpq URL for psycopg."""
    return url.set(drivername="postgresql", database="postgres").render_as_string(hide_password=False)


def _make_ephemeral() -> tuple[str, str]:
    import psycopg
    from sqlalchemy.engine import make_url

    base = make_url(_setting("DATABASE_URL") or "postgresql+psycopg://mfd:mfd@localhost:5443/mfd_office")
    name = os.environ.get("TEST_DATABASE_NAME") or f"mfd_test_{os.getpid()}_{secrets.token_hex(3)}"
    with psycopg.connect(_admin_url(base), autocommit=True) as conn:
        conn.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        conn.execute(f'CREATE DATABASE "{name}"')
    return base.set(database=name).render_as_string(hide_password=False), name


def _drop_ephemeral(url: str, name: str) -> None:
    import psycopg
    from sqlalchemy.engine import make_url

    with psycopg.connect(_admin_url(make_url(url)), autocommit=True) as conn:
        conn.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


_EPHEMERAL: tuple[str, str] | None = None
if EPHEMERAL:
    _EPHEMERAL = _make_ephemeral()
    os.environ["DATABASE_URL"] = _EPHEMERAL[0]
    # values a clean checkout has no api/.env for; a real environment's own values win
    os.environ.setdefault("ENV", "dev")
    if not _setting("JWT_SECRET"):
        os.environ["JWT_SECRET"] = secrets.token_urlsafe(48)
    if not _setting("SEED_PASSWORD"):
        os.environ["SEED_PASSWORD"] = "test-" + secrets.token_urlsafe(12)
    if not (_setting("DATA_KEYS") and _setting("LOOKUP_KEY")):
        os.environ["ALLOW_DEV_KEYS"] = "1"

from fastapi.testclient import TestClient  # noqa: E402

from app.config import settings  # noqa: E402
from app.main import app  # noqa: E402


def _run(*args: str) -> None:
    done = subprocess.run([sys.executable, *args], cwd=API_DIR, env=os.environ.copy(), capture_output=True, text=True)
    if done.returncode != 0:
        raise RuntimeError(f"`{' '.join(args)}` failed ({done.returncode}):\n{done.stdout[-4000:]}\n{done.stderr[-4000:]}")


def _tables_without_migration() -> list[str]:
    """Tables a feature package defined but no migration created yet: made directly, so the tests
    can run before the integrator writes the migration (CI's `alembic check` still catches it)."""
    from sqlalchemy import inspect

    from app.db import engine
    from app.models import Base

    present = set(inspect(engine).get_table_names())
    missing = [t for t in Base.metadata.sorted_tables if t.name not in present]
    if missing:
        Base.metadata.create_all(engine, tables=missing)
    return [t.name for t in missing]


@pytest.fixture(scope="session", autouse=True)
def database():
    """The database the session uses. In ephemeral mode: migrated and seeded here, dropped after."""
    if _EPHEMERAL is None:
        yield settings.database_url
        return
    url, _name = _EPHEMERAL
    _run("-m", "alembic", "upgrade", "head")
    made = _tables_without_migration()
    if made:
        print(f"\n[conftest] tables with no migration yet, created directly: {', '.join(made)}")
    _run("-m", "app.seed", "--offline")
    yield url


@pytest.fixture(scope="session", autouse=True)
def fresh_login_throttle(database):
    """Failed sign-ins from earlier runs must not block this one (the per-IP counter outlives a run)."""
    from sqlalchemy import inspect, text

    from app.db import engine

    with engine.begin() as conn:
        if inspect(conn).has_table("login_throttle"):
            conn.execute(text("DELETE FROM login_throttle"))


def pytest_sessionfinish(session, exitstatus):
    """Drop the ephemeral database, also when collection failed and no test (or fixture) ran."""
    if _EPHEMERAL is None:
        return
    url, name = _EPHEMERAL
    from app.db import engine

    engine.dispose()
    if KEEP:
        print(f"\n[conftest] kept test database {name}")
    else:
        _drop_ephemeral(url, name)


def _login(email: str) -> TestClient:
    client = TestClient(app)
    r = client.post("/api/auth/login", json={"email": email, "password": settings.seed_password})
    assert r.status_code == 200, r.text
    return client


@pytest.fixture(scope="session")
def partner(database) -> TestClient:
    return _login(settings.seed_partner_email)


@pytest.fixture(scope="session")
def investor(database) -> TestClient:
    """A client (family head) login."""
    return _login(settings.seed_client_email)


@pytest.fixture(scope="session")
def owner(database) -> TestClient:
    """The platform owner (no firm)."""
    return _login(settings.seed_owner_email)
