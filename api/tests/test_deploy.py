"""Production guardrails, the operator CLI, the offline seed, the TLS ask hook and the deploy files."""

from __future__ import annotations

import io
import os
import runpy
import secrets
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import delete, select

from app import cli, settings_guard
from app.crypto_fields import new_siv_key
from app.db import SessionLocal
from app.jobs import registry
from app.jobs.registry import handler
from app.model_parts.jobs import Job
from app.models import Firm, User
from app.public_tls import TlsSettings, allowed, firm_slug_for
from app.public_tls import router as tls_router
from app.seed import OFFLINE_FIRST_CODE, PICKS, offline_nav_all
from app.services.amfi import parse_nav_all

API_DIR = Path(__file__).resolve().parent.parent
ROOT = API_DIR.parent
STRONG = "q7Rk2LmZ8vXcN4pWbT6yHs3JdF9gA1eUoQiC5"


def prod_settings(**over) -> SimpleNamespace:
    base = dict(env="prod", jwt_secret=STRONG, cookie_secure=True, mail_mode="ses", web_origin="https://app.example.in",
                database_url="postgresql+psycopg://app:Xk29s@db.internal:5432/mfd_office",
                data_keys=Fernet.generate_key().decode(), lookup_key=secrets.token_urlsafe(32), allow_dev_keys=False,
                audit_trusted_proxies="10.0.0.0/16", mail_from_domain="mail.wealthdesk.in", storage_mode="s3",
                s3_bucket="wealthdesk-files")
    base.update(over)
    return SimpleNamespace(**base)


# the feature packages' production must-haves (settings_guard.feature_problems), all satisfied
SAFE_FEATURES = {"MAILBACK_MODE": "off", "BILLING_MODE": "test", "RAZORPAY_KEY_ID": "rzp_test_abcdefgh12345",
                 "RAZORPAY_KEY_SECRET": "s3cret-test-key-for-ci", "RAZORPAY_WEBHOOK_SECRET": "w" * 8 + "h" * 8 + "x9",
                 "CONSENT_ENFORCE": "1", "RESEARCH_FACTS_SOURCE": "off", "INBOUND_PROVIDER": "mock",
                 "DOMAINS_DNS_MODE": "live", "DOMAINS_CNAME_TARGET": "clients.example.in",
                 "PII_SIV_KEYS": new_siv_key()}


def run(args: list[str], env: dict[str, str] | None = None, stdin: str | None = None) -> subprocess.CompletedProcess:
    full = {**os.environ, "PATH": f"{API_DIR / '.venv' / 'bin'}:{os.environ.get('PATH', '')}", **(env or {})}
    return subprocess.run(args, cwd=API_DIR, env=full, capture_output=True, text=True, input=stdin, timeout=120)


# ------------------------------------------------------------------ settings guard

def test_prod_refuses_each_unsafe_setting():
    assert settings_guard.problems(prod_settings()) == []
    cases = {
        "JWT_SECRET is a default": prod_settings(jwt_secret="change-me"),
        "shorter than 32": prod_settings(jwt_secret="a-short-but-not-default"),
        "too few characters": prod_settings(jwt_secret="ab" * 40),
        "COOKIE_SECURE must be true": prod_settings(cookie_secure=False),
        "MAIL_MODE is mock": prod_settings(mail_mode="mock"),
        "ALLOW_DEV_KEYS must be 0": prod_settings(allow_dev_keys=True),
        "DATA_KEYS and LOOKUP_KEY": prod_settings(data_keys="", lookup_key=""),
        "WEB_ORIGIN must be an https": prod_settings(web_origin="http://app.example.in"),
        "development password": prod_settings(database_url="postgresql+psycopg://mfd:mfd@localhost:5443/mfd_office"),
        "AUDIT_TRUSTED_PROXIES must name": prod_settings(audit_trusted_proxies=""),
        "MFA_REQUIRED_ROLES must include": prod_settings(mfa_required_roles="staff"),
    }
    for expected, s in cases.items():
        found = settings_guard.problems(s, guard=settings_guard.GuardSettings(env="prod"))
        assert any(expected in p for p in found), (expected, found)


def test_prod_refuses_mail_domains_that_cannot_send():
    """An unset MAIL_FROM_DOMAIN (mail.py falls back to mail.mfdoffice.test), the example's mail.example.in
    or a reserved name passes nothing a provider would send: invites and resets would never arrive."""
    neutral = settings_guard.GuardSettings(env="prod", mail_from_domain="", storage_mode="s3", s3_bucket="b")
    for domain in ("", "  ", "mail.example.in", "MAIL.EXAMPLE.IN.", "mail.mfdoffice.test", "mail.acme.invalid",
                   "example.com", "mail.example.org", "send.localhost", "foo.example"):
        found = settings_guard.problems(prod_settings(mail_from_domain=domain), guard=neutral)
        assert any("MAIL_FROM_DOMAIN" in p for p in found), (domain, found)
    for domain in ("mail.wealthdesk.in", "notify.myexample.com", "mail.examples.in"):
        assert settings_guard.problems(prod_settings(mail_from_domain=domain), guard=neutral) == [], domain
    # read from the environment (GuardSettings) when Settings has no such attribute
    no_attr = prod_settings()
    del no_attr.mail_from_domain
    assert any("MAIL_FROM_DOMAIN must be set" in p for p in settings_guard.problems(no_attr, guard=neutral))
    ok_env = settings_guard.GuardSettings(env="prod", mail_from_domain="mail.wealthdesk.in", storage_mode="s3",
                                          s3_bucket="b")
    assert settings_guard.problems(no_attr, guard=ok_env) == []
    # staging may send from anything (mock mail is allowed there)
    assert settings_guard.problems(prod_settings(env="staging", mail_from_domain=""), guard=neutral) == []


def test_prod_refuses_storage_that_loses_files():
    neutral = settings_guard.GuardSettings(env="prod", mail_from_domain="mail.wealthdesk.in", storage_mode="",
                                           s3_bucket="")

    def found(**over):
        return settings_guard.problems(prod_settings(**over), guard=neutral)

    assert any("STORAGE_MODE=s3 needs S3_BUCKET" in p for p in found(s3_bucket=""))
    assert any("STORAGE_MODE=s3 needs S3_BUCKET" in p for p in found(s3_bucket="  "))
    assert any("STORAGE_MODE=local keeps" in p for p in found(storage_mode="local"))
    assert any("STORAGE_MODE must be s3 or local" in p for p in found(storage_mode="ftp"))
    assert found(storage_mode="local", storage_local_in_prod=True) == []  # an explicit opt-in
    # storage.get_storage compares the value exactly, so the guard must refuse what it would refuse
    for odd in ("S3", " s3", "s3 ", "Local"):
        assert any("STORAGE_MODE must be s3 or local (lower case)" in p for p in found(storage_mode=odd)), odd
    # nothing set anywhere: storage.py's default is local, which prod refuses
    bare = prod_settings()
    del bare.storage_mode, bare.s3_bucket
    assert any("STORAGE_MODE=local keeps" in p
               for p in settings_guard.problems(bare, guard=settings_guard.GuardSettings(
                   env="prod", mail_from_domain="mail.wealthdesk.in")))
    opted_in = settings_guard.GuardSettings(env="prod", mail_from_domain="mail.wealthdesk.in", storage_local_in_prod=True)
    assert settings_guard.problems(bare, guard=opted_in) == []
    assert settings_guard.problems(prod_settings(env="staging", storage_mode="local"), guard=neutral) == []


def test_staging_dev_and_unknown_environments():
    lax = prod_settings(env="staging", mail_mode="mock", web_origin="http://localhost:3020")
    assert settings_guard.problems(lax) == []  # staging may keep mock mail and a plain-http origin
    assert settings_guard.problems(prod_settings(env="staging", jwt_secret="change-me"))
    assert settings_guard.problems(prod_settings(env="dev", jwt_secret="change-me", cookie_secure=False)) == []
    assert settings_guard.problems(prod_settings(env="production", jwt_secret="change-me"))  # alias of prod
    assert "ENV must be one of" in settings_guard.problems(prod_settings(env="qa"))[0]


def test_enforce_exits_with_every_problem_listed(capsys):
    with pytest.raises(settings_guard.UnsafeSettings) as e:
        settings_guard.enforce(prod_settings(jwt_secret="change-me", cookie_secure=False))
    assert e.value.code == settings_guard.EXIT_CONFIG == 78
    err = capsys.readouterr().err
    assert "Refusing to start with ENV=prod" in err and "JWT_SECRET" in err and "COOKIE_SECURE" in err
    with pytest.MonkeyPatch.context() as mp:  # quiet when fine (the feature packages' checks have their own test)
        mp.setattr(settings_guard, "feature_problems", lambda env: [])
        settings_guard.enforce(prod_settings())


def test_feature_packages_production_must_haves(monkeypatch):
    for k, v in SAFE_FEATURES.items():
        monkeypatch.setenv(k, v)
    assert settings_guard.feature_problems("prod") == []
    assert settings_guard.feature_problems("dev") == []
    cases = {
        "Simulated mailback": {"MAILBACK_MODE": "mock"},
        "BILLING_MODE=mock in prod": {"BILLING_MODE": "mock"},
        "CONSENT_ENFORCE must be on": {"CONSENT_ENFORCE": "0"},
        "RESEARCH_FACTS_SOURCE=sample": {"RESEARCH_FACTS_SOURCE": "sample"},
        "INBOUND_DOMAIN is the example": {"INBOUND_PROVIDER": "generic", "INBOUND_HMAC_SECRET": "x" * 40},
        "needs INBOUND_HMAC_SECRET": {"INBOUND_PROVIDER": "generic", "INBOUND_DOMAIN": "in.example.in",
                                       "INBOUND_HMAC_SECRET": ""},
        "DATA_CLOSURE_GRACE_DAYS": {"DATA_CLOSURE_GRACE_DAYS": "2"},
        "ACCOUNT_RESET_MINUTES": {"ACCOUNT_RESET_MINUTES": "600"},
        "DOMAINS_DNS_MODE must be live": {"DOMAINS_DNS_MODE": "mock"},
        "PII_SIV_KEYS": {"PII_SIV_KEYS": ""},
    }
    for expected, env in cases.items():
        with monkeypatch.context() as mp:
            for k, v in env.items():
                mp.setenv(k, v)
            found = settings_guard.feature_problems("prod")
            assert any(expected in p for p in found), (expected, found)


def test_docs_are_off_only_in_prod():
    assert settings_guard.docs_enabled(prod_settings()) is False
    assert settings_guard.docs_enabled(prod_settings(env="staging")) is True
    assert settings_guard.docs_enabled(prod_settings(env="dev")) is True


def test_api_container_start_refuses_change_me():
    """docker-entrypoint.sh `api` runs the check before gunicorn: ENV=prod with JWT_SECRET=change-me stops it."""
    done = run(["sh", "docker-entrypoint.sh", "api"], env={"ENV": "prod", "JWT_SECRET": "change-me"})
    assert done.returncode == 78, done.stdout + done.stderr
    assert "Refusing to start with ENV=prod" in done.stderr and "JWT_SECRET is a default or example value" in done.stderr
    assert "gunicorn" not in done.stdout  # never got that far


# The settings singleton in this process was built for ENV=dev (and once config.py calls the guard,
# building it for prod exits), so every prod case runs in a fresh process with its own environment.
PROD_UNSAFE = {"ENV": "prod", "JWT_SECRET": "change-me"}


def assert_refused(done: subprocess.CompletedProcess) -> None:
    assert done.returncode == 78, done.stdout + done.stderr
    assert "Refusing to start with ENV=prod" in done.stderr and "JWT_SECRET" in done.stderr


def test_gunicorn_on_starting_refuses():
    conf = runpy.run_path(str(API_DIR / "gunicorn.conf.py"))
    assert conf["worker_class"] == "uvicorn_worker.UvicornWorker" and conf["bind"].endswith(":8000")
    hook = "import runpy; runpy.run_path('gunicorn.conf.py')['on_starting'](None)"
    assert_refused(run([sys.executable, "-c", hook], env=PROD_UNSAFE))


def test_config_refuses_when_integrated():
    """Once app/config.py calls settings_guard.enforce, merely importing the app stops in prod."""
    if "settings_guard" not in (API_DIR / "app" / "config.py").read_text():
        pytest.skip("app/config.py does not call settings_guard.enforce yet (integrator step)")
    done = run([sys.executable, "-c", "import app.main"], env={"ENV": "prod", "JWT_SECRET": "change-me"})
    assert done.returncode != 0 and "JWT_SECRET" in done.stderr


# ------------------------------------------------------------------ seed

def test_seed_refuses_in_prod():
    """Refused either by the seed itself (exit 1) or, once config.py calls the guard, by the settings
    check when the app is imported (exit 78, the dev JWT secret is not fit for prod). Never seeds."""
    for args in (["-m", "app.seed"], ["-m", "app.seed", "--reset", "--offline"]):
        done = run([sys.executable, *args], env={"ENV": "prod"})
        assert done.returncode in (1, 78), done.stdout + done.stderr
        assert "Refusing to seed: ENV=prod" in done.stderr or "Refusing to start with ENV=prod" in done.stderr
    # with settings that pass the prod guard, the seed's own refusal is what stops it
    safe = {"ENV": "prod", "JWT_SECRET": STRONG, "COOKIE_SECURE": "true", "MAIL_MODE": "ses",
            "WEB_ORIGIN": "https://app.example.in", "DATA_KEYS": Fernet.generate_key().decode(),
            "LOOKUP_KEY": secrets.token_urlsafe(32), "ALLOW_DEV_KEYS": "0",
            "DATABASE_URL": "postgresql+psycopg://app:Xk29s@127.0.0.1:9/mfd_office",
            "AUDIT_TRUSTED_PROXIES": "10.0.0.0/16", "MAIL_FROM_DOMAIN": "mail.wealthdesk.in",
            "STORAGE_MODE": "s3", "S3_BUCKET": "wealthdesk-files", **SAFE_FEATURES}
    done = run([sys.executable, "-m", "app.seed", "--offline"], env=safe)
    assert done.returncode == 1, done.stdout + done.stderr
    assert "Refusing to seed: ENV=prod" in done.stderr


def test_offline_scheme_list_covers_the_demo():
    rows = parse_nav_all(offline_nav_all())
    assert len(rows) > 10_000  # the size of AMFI's list, so paging is tested for real
    regular_growth = {r["name"].split(" - ")[0] for r in rows if r["plan"] == "Regular" and r["option"] == "Growth"
                      and not r["is_closed_ended"]}
    assert set(PICKS) <= regular_growth
    assert all(r["amfi_code"] >= OFFLINE_FIRST_CODE for r in rows)  # never a real AMFI code
    assert any(r["is_elss"] for r in rows) and {r["category"] for r in rows} >= {"Equity", "Debt", "Hybrid"}
    isins = [r["isin_main"] for r in rows if r["isin_main"]]
    assert len(isins) == len(set(isins))


# ------------------------------------------------------------------ CLI

def test_create_owner(monkeypatch, capsys):
    email = f"owner-{secrets.token_hex(4)}@deploy.test"
    password = "a-long-owner-password-" + secrets.token_hex(4)
    try:
        monkeypatch.setattr(sys, "stdin", io.StringIO(password + "\n"))
        assert cli.main(["create-owner", "--email", email.upper(), "--name", "Ops", "--password-stdin"]) == 0
        assert "created" in capsys.readouterr().out
        with SessionLocal() as db:
            user = db.scalar(select(User).where(User.email == email))
            assert user.role == "owner" and user.firm_id is None and user.password_hash != password
        with pytest.raises(ValueError, match="already exists"):
            cli.create_owner(email, "Ops", password)
        client = TestClient(__import__("app.main", fromlist=["app"]).app)
        r = client.post("/api/auth/login", json={"email": email, "password": password})
        assert r.status_code == 200, r.text
    finally:
        with SessionLocal() as db:
            db.execute(delete(User).where(User.email == email))
            db.commit()


def test_create_owner_refusals(monkeypatch, capsys):
    with pytest.raises(ValueError, match="at least 12"):
        cli.create_owner("x@deploy.test", "X", "short-pw")
    with pytest.raises(ValueError, match="valid email"):
        cli.create_owner("not-an-email", "X", "long-enough-password-1")
    answers = iter(["first-long-password", "second-long-password"])
    with pytest.raises(ValueError, match="differ"):
        cli.read_password(False, prompt=lambda _: next(answers))
    monkeypatch.setattr(cli, "read_password", lambda _stdin: "tiny")
    assert cli.main(["create-owner", "--email", "y@deploy.test"]) == 1
    assert "Not created" in capsys.readouterr().err


@pytest.fixture
def throwaway_kind():
    kind = f"deploy.test.{secrets.token_hex(3)}"
    handler(kind)(lambda ctx: {"ok": True})
    yield kind
    registry.unregister(kind)
    with SessionLocal() as db:
        db.execute(delete(Job).where(Job.kind == kind))
        db.commit()


def test_enqueue(throwaway_kind, capsys):
    assert cli.main(["enqueue", throwaway_kind, "--payload", '{"n": 1}', "--dedupe-key", throwaway_kind]) == 0
    assert "is queued" in capsys.readouterr().out
    assert cli.main(["enqueue", throwaway_kind, "--dedupe-key", throwaway_kind]) == 0  # the same open job
    with SessionLocal() as db:
        jobs = db.scalars(select(Job).where(Job.kind == throwaway_kind)).all()
        assert len(jobs) == 1 and jobs[0].payload == {"n": 1} and jobs[0].firm_id is None
    assert cli.main(["enqueue", "no.such.kind"]) == 1
    assert cli.main(["enqueue", throwaway_kind, "--payload", "[1]"]) == 2
    assert cli.main(["enqueue", throwaway_kind, "--payload", "{nope"]) == 2
    capsys.readouterr()
    assert cli.main(["enqueue", "--list"]) == 0
    assert throwaway_kind in capsys.readouterr().out.split()


def test_rotate_data_keys_reports(monkeypatch, capsys):
    import app.crypto as crypto

    monkeypatch.setattr(crypto, "reencrypt_all", lambda db, batch=500: {"t.secret": {"checked": 3, "moved": 2, "unreadable": 0}})
    assert cli.main(["rotate-data-keys"]) == 0
    assert "t.secret: checked 3, moved 2, unreadable 0" in capsys.readouterr().out
    monkeypatch.setattr(crypto, "reencrypt_all", lambda db, batch=500: {"t.secret": {"checked": 3, "moved": 1, "unreadable": 2}})
    assert cli.main(["rotate-data-keys"]) == 1
    assert "Keep the old key" in capsys.readouterr().err


def test_check_config(capsys):
    assert cli.main(["check-config", "--no-db"]) == 0
    assert "Settings: fine for ENV=dev" in capsys.readouterr().out
    current, heads = cli.database_state()
    assert current and heads
    assert_refused(run([sys.executable, "-m", "app.cli", "check-config", "--no-db"], env=PROD_UNSAFE))


# ------------------------------------------------------------------ TLS ask hook

def test_tls_allowed_hosts_and_firm_subdomains():
    s = TlsSettings(tls_allowed_hosts="app.example.in, www.example.in.", tls_firm_domain="example.in")
    with SessionLocal() as db:
        slug = db.scalar(select(Firm.slug).where(Firm.slug.is_not(None), Firm.is_active.is_(True)).limit(1))
        assert slug, "needs a firm with a link name (the seed's demo-wealth)"
        assert allowed(db, "app.example.in", s) and allowed(db, "WWW.example.in", s)
        assert allowed(db, f"{slug}.example.in", s)
        assert not allowed(db, "nobody-has-this-name.example.in", s)
        assert not allowed(db, f"a.{slug}.example.in", s)  # one label only
        assert not allowed(db, f"{slug}.example.in.evil.com", s)
        assert not allowed(db, "evil.com", s) and not allowed(db, "", s) and not allowed(db, "bad host!", s)
        assert not allowed(db, f"{slug}.example.in", TlsSettings())  # nothing configured: nothing allowed
    assert firm_slug_for("x.example.in", "example.in") == "x" and firm_slug_for("example.in", "example.in") is None


def test_tls_route(monkeypatch):
    import app.public_tls as tls

    monkeypatch.setattr(tls, "tls_settings", TlsSettings(tls_allowed_hosts="app.example.in"))
    probe = FastAPI()
    probe.include_router(tls_router, prefix="/api")
    client = TestClient(probe)
    assert client.get("/api/public/tls-allowed?domain=app.example.in").status_code == 200
    assert client.get("/api/public/tls-allowed?domain=evil.com").status_code == 404
    assert client.get("/api/public/tls-allowed").status_code == 404


# ------------------------------------------------------------------ alembic env.py

def test_alembic_takes_a_percent_encoded_database_url():
    """RDS passwords with @ / # : must be percent-encoded in DATABASE_URL; ConfigParser treats % as
    interpolation, so env.py must not route the URL through alembic.ini (it raised ValueError before)."""
    # offline: the SQL for the first migration, no database needed
    base = run([".venv/bin/alembic", "history"]).stdout.strip().splitlines()[-1].split("->")[1].split(",")[0].strip()
    url = "postgresql+psycopg://mfd_app:p%40ss%2Fw0rd%25@db.example:5432/mfd_office?sslmode=require"
    done = run([".venv/bin/alembic", "upgrade", base, "--sql"], env={"DATABASE_URL": url, "ENV": "dev"})
    assert done.returncode == 0, done.stderr
    assert "interpolation" not in done.stderr and "CREATE TABLE" in done.stdout
    # online: the dev database reached through a URL with a percent-encoded user name (%6D is "m")
    from app.config import settings

    scheme, rest = settings.database_url.split("://", 1)
    user, _, tail = rest.partition(":")
    encoded = f"{scheme}://{''.join(f'%{ord(c):02X}' for c in user)}:{tail}"
    done = run([".venv/bin/alembic", "current"], env={"DATABASE_URL": encoded, "ENV": "dev"})
    assert done.returncode == 0, done.stderr
    assert "interpolation" not in done.stderr
    current, _heads = cli.database_state()
    assert current and current.split(",")[0].strip()[:12] in done.stdout


# ------------------------------------------------------------------ env.prod.example

def read_env_example() -> dict[str, str]:
    out: dict[str, str] = {}
    for line in (ROOT / "deploy/env.prod.example").read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def check_config_clean(env: dict[str, str], cwd: Path) -> subprocess.CompletedProcess:
    """check-config --no-db with ONLY `env`: no api/.env (cwd is elsewhere) and none of pytest's variables."""
    clean = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": os.environ.get("HOME", str(cwd)),
             "PYTHONPATH": str(API_DIR), **env}
    return subprocess.run([str(API_DIR / ".venv/bin/python"), "-m", "app.cli", "check-config", "--no-db"],
                          cwd=cwd, env=clean, capture_output=True, text=True, timeout=120)


def test_env_prod_example_passes_the_guard_once_filled(tmp_path):
    """Every setting the production guard insists on is in env.prod.example: filling in its blanks and its
    example.in names is enough for `cli check-config` to pass (it exited 78 before)."""
    from app.services.billing import gstin

    example = read_env_example()
    for name in ("INVOICE_SUPPLIER_GSTIN", "BILLING_MODE", "RAZORPAY_KEY_ID", "RAZORPAY_KEY_SECRET", "RAZORPAY_WEBHOOK_SECRET", "DOMAINS_DNS_MODE",
                 "DOMAINS_CNAME_TARGET", "PII_SIV_KEYS", "MAILBACK_MODE", "MAIL_FROM_DOMAIN", "STORAGE_MODE", "S3_BUCKET"):
        assert name in example, f"{name} is missing from deploy/env.prod.example"
    assert example["ENV"] == "prod" and example["MAILBACK_MODE"] in ("off", "live")

    # as shipped it is refused, naming what to fill in
    shipped = check_config_clean(example, tmp_path)
    assert shipped.returncode == 78, shipped.stdout + shipped.stderr
    for words in ("JWT_SECRET", "DATA_KEYS and LOOKUP_KEY", "PII_SIV_KEYS", "RAZORPAY", "S3_BUCKET", "MAIL_FROM_DOMAIN"):
        assert words in shipped.stderr, (words, shipped.stderr)

    filled = dict(example)
    blanks = {"JWT_SECRET": STRONG, "DATA_KEYS": Fernet.generate_key().decode(), "LOOKUP_KEY": secrets.token_urlsafe(32),
              "PII_SIV_KEYS": new_siv_key(), "S3_BUCKET": "wealthdesk-files",
              "MAIL_UNSUBSCRIBE_SECRET": secrets.token_urlsafe(32),
              "RAZORPAY_KEY_ID": "rzp_live_abcdefgh12345", "RAZORPAY_KEY_SECRET": secrets.token_urlsafe(24),
              "RAZORPAY_WEBHOOK_SECRET": secrets.token_urlsafe(24), "BACKUP_AGE_RECIPIENTS": "age1example",
              "INVOICE_SUPPLIER_LEGAL_NAME": "Wealthdesk Technologies Private Limited",
              "INVOICE_SUPPLIER_ADDRESS": "1 Example Road\\nMumbai 400001",
              "INVOICE_SUPPLIER_GSTIN": "27AAACW1234B1Z" + gstin.check_char("27AAACW1234B1Z")}
    for k, v in filled.items():
        if not v and k in blanks:
            filled[k] = v = blanks[k]
        filled[k] = v.replace("REPLACE", "Xk29s").replace("example.in", "wealthdesk.in")
    done = check_config_clean(filled, tmp_path)
    assert done.returncode == 0, done.stdout + done.stderr
    assert "Settings: fine for ENV=prod" in done.stdout


def test_staging_rehearsal_as_documented_passes_the_guard(tmp_path):
    """The README's Local rehearsal comment names every value staging checks: env.prod.example with those
    filled in passes `cli check-config` under ENV=staging (it stopped on Razorpay keys before)."""
    readme = (ROOT / "deploy/README.md").read_text()
    rehearsal = readme[readme.index("## Local rehearsal"):readme.index("## CI")]
    for words in ("ENV=staging", "MAIL_MODE=mock", "BILLING_MODE=test", "rzp_test_", "RAZORPAY_WEBHOOK_SECRET",
                  "16+", "JWT_SECRET", "DATA_KEYS", "LOOKUP_KEY", "PII_SIV_KEYS"):
        assert words in rehearsal, words
    flat = " ".join(readme.split())
    staging = flat[flat.index("`ENV=staging` applies"):]
    staging = staging[:staging.index("check-config` lists")]
    for words in ("billing", "domain", "PII-key"):
        assert words in staging, words
    assert "checks only" not in staging

    env = read_env_example()
    env.update({"ENV": "staging", "MAIL_MODE": "mock", "POSTGRES_PASSWORD": "Xk29s",
                "DATABASE_URL": "postgresql+psycopg://mfd:Xk29s@db:5432/mfd_office",
                "BILLING_MODE": "test", "RAZORPAY_KEY_ID": "rzp_test_abcdefgh12345",
                "RAZORPAY_KEY_SECRET": secrets.token_urlsafe(24), "RAZORPAY_WEBHOOK_SECRET": secrets.token_urlsafe(12),
                "JWT_SECRET": STRONG, "DATA_KEYS": Fernet.generate_key().decode(),
                "LOOKUP_KEY": secrets.token_urlsafe(32), "PII_SIV_KEYS": new_siv_key()})
    assert len(env["RAZORPAY_WEBHOOK_SECRET"]) >= 16
    done = check_config_clean(env, tmp_path)
    assert done.returncode == 0, done.stdout + done.stderr
    assert "Settings: fine for ENV=staging" in done.stdout


def test_check_config_before_start_never_runs_migrate():
    """`api` depends on `migrate`, and `compose run` starts dependencies: every documented
    `run ... api cli check-config` passes --no-deps, or the pre-start check migrates the database first."""
    lines = [line for name in ("deploy/README.md", "deploy/env.prod.example")
             for line in (ROOT / name).read_text().splitlines()
             if "run --rm" in line and "cli check-config" in line]
    assert len(lines) >= 4, lines
    for line in lines:
        assert "--no-deps" in line, line
    assert any("--no-db" in line for line in lines)


def test_production_notes_are_documented():
    env_example = (API_DIR / ".env.example").read_text()
    assert "STORAGE_LOCAL_IN_PROD=0" in env_example
    claude = (ROOT / "CLAUDE.md").read_text()
    plan_line = next(line for line in claude.splitlines() if "plan_state (" in line)
    assert "over their plan's limits" in plan_line
    tenant = (ROOT / "web/src/tenant.ts").read_text()
    warn = tenant[tenant.index("NODE_ENV"):]
    assert 'process.env.NODE_ENV === "production" && !process.env.API_ORIGIN' in tenant
    assert "console.warn" in warn and "__mfdApiOriginWarned" in warn  # once per server process


# ------------------------------------------------------------------ deploy files

def test_web_container_gets_api_origin_at_run_time():
    """tenant.ts reads API_ORIGIN when each request is handled (firm hosts, /p/<slug> branding, the
    manifest): the running web container must have it, not only the build stage."""
    import yaml

    web = yaml.safe_load((ROOT / "docker-compose.prod.yml").read_text())["services"]["web"]
    assert web["environment"]["API_ORIGIN"] == "http://api:8000"
    assert "PLATFORM_HOSTS" in web["environment"]
    assert "env_file" not in web  # the API's secrets stay out of the web container
    dockerfile = (ROOT / "web/Dockerfile").read_text()
    runtime = dockerfile[dockerfile.index("AS runtime"):]
    assert "ARG API_ORIGIN=http://api:8000" in runtime and "API_ORIGIN=${API_ORIGIN}" in runtime
    assert "has no effect" not in dockerfile
    assert "both at build time and at run time" in (ROOT / "deploy/README.md").read_text()


KEY_CHECK = ROOT / "deploy/backup/key-check.sh"
LOOKUP = secrets.token_urlsafe(32)


@pytest.mark.skipif(shutil.which("openssl") is None, reason="openssl is not installed")
def test_key_check_opens_fernet_tokens_only_with_the_right_key():
    """restore-check.sh proves the escrowed DATA_KEYS open a restored secret (as app/crypto.py would)."""
    import base64

    from app.crypto import Keyring

    right, other = Fernet.generate_key().decode(), Fernet.generate_key().decode()
    token = Keyring([right], LOOKUP).encrypt("JBSWY3DPEHPK3PXP")

    def check(keys: str, tok: str) -> int:
        done = subprocess.run(["bash", str(KEY_CHECK), "fernet", tok], env={**os.environ, "DATA_KEYS": keys},
                              capture_output=True, text=True, timeout=30)
        assert "JBSWY3DPEHPK3PXP" not in done.stdout + done.stderr  # never prints the secret
        return done.returncode

    assert check(right, token) == 0
    assert check(f"{other},{right}", token) == 0  # any key in the list, as MultiFernet
    assert check(other, token) == 1
    raw = bytearray(base64.urlsafe_b64decode(token))
    raw[40] ^= 1  # altered ciphertext: the HMAC no longer matches
    assert check(right, base64.urlsafe_b64encode(bytes(raw)).decode()) == 1
    assert check(right, "not-a-token") == 1
    # an account number's token, as restore-check strips it out of ac1:<last four>:<token>
    from app.crypto_fields import ACCOUNT_PREFIX

    stored = f"{ACCOUNT_PREFIX}1234:{Keyring([right], LOOKUP).encrypt('001234561234')}"
    assert check(right, stored.rpartition(":")[2]) == 0
    assert subprocess.run(["bash", str(KEY_CHECK), "fernet", token], env={**os.environ, "DATA_KEYS": ""},
                          capture_output=True).returncode == 2


@pytest.mark.skipif(shutil.which("openssl") is None, reason="openssl is not installed")
def test_key_check_prints_the_pan_key_ids():
    """The key id a stored PAN carries (pd1:<id>:…) is what key-check.sh computes for each PII_SIV key."""
    import base64

    from app.crypto_fields import SivKeyring, key_id

    keys = [new_siv_key(), new_siv_key()]
    done = subprocess.run(["bash", str(KEY_CHECK), "siv-ids"], env={**os.environ, "PII_SIV_KEYS": ",".join(keys)},
                          capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    ids = done.stdout.split()
    assert ids == [key_id(base64.urlsafe_b64decode(k)) for k in keys]
    stored = SivKeyring(keys).encrypt("ABCDE1234F", "pan")
    assert stored.split(":")[1] == ids[0]
    bad = subprocess.run(["bash", str(KEY_CHECK), "siv-ids"], env={**os.environ, "PII_SIV_KEYS": "c2hvcnQ="},
                         capture_output=True, text=True, timeout=30)
    assert bad.returncode == 2


def test_restore_check_tests_the_escrowed_keys():
    text = (ROOT / "deploy/backup/restore-check.sh").read_text()
    assert "RESTORE_CHECK_KEYS_FILE" in text and "key-check.sh" in text and "RESTORE_CHECK_REQUIRE_KEYS" in text
    assert "encrypted values were NOT tested" in text
    dockerfile = (ROOT / "deploy/backup/Dockerfile").read_text()
    assert "key-check.sh" in dockerfile and "openssl" in dockerfile
    readme = (ROOT / "deploy/README.md").read_text()
    for name in ("DATA_KEYS", "LOOKUP_KEY", "PII_SIV_KEYS", "app-keys.env", "escrow"):
        assert name in readme


def test_shell_scripts_parse():
    for script in (API_DIR / "docker-entrypoint.sh", ROOT / "deploy/backup/backup.sh",
                   ROOT / "deploy/backup/restore-check.sh", KEY_CHECK):
        shell = "sh" if script.name == "docker-entrypoint.sh" else "bash"
        done = subprocess.run([shell, "-n", str(script)], capture_output=True, text=True)
        assert done.returncode == 0, (script, done.stderr)
        assert os.access(script, os.X_OK), f"{script} is not executable"


@pytest.mark.skipif(shutil.which("docker") is None, reason="docker is not installed")
def test_prod_compose_file_is_valid(tmp_path):
    env_file = tmp_path / "empty.env"
    env_file.write_text("")
    done = subprocess.run(
        ["docker", "compose", "-f", "docker-compose.prod.yml", "--profile", "selfhost", "--profile", "backup",
         "config", "--format", "json"],
        cwd=ROOT, env={**os.environ, "ENV_FILE": str(env_file)}, capture_output=True, text=True, timeout=60)
    if done.returncode != 0 and "Cannot connect" in done.stderr:
        pytest.skip("docker is not running")
    assert done.returncode == 0, done.stderr
    import json

    services = json.loads(done.stdout)["services"]
    assert {"migrate", "api", "worker", "web", "caddy", "db", "backup"} <= set(services)
    assert services["api"]["depends_on"]["migrate"]["condition"] == "service_completed_successfully"
    assert services["worker"]["command"] == ["worker"] and services["migrate"]["command"] == ["migrate"]
    assert services["db"]["profiles"] == ["selfhost"]
    assert services["web"]["environment"]["API_ORIGIN"] == "http://api:8000"
    caddyfile = (ROOT / "deploy/Caddyfile").read_text()
    assert "ask http://api:8000/api/public/tls-allowed" in caddyfile and "max_size 51MiB" in caddyfile and "53477376" in caddyfile
