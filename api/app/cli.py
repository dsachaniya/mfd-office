"""Operator commands. Run inside the API image or api/.venv:

    python -m app.cli create-owner --email you@example.in --name "Your Name"
        the platform owner's login; the password is asked for twice and never echoed
        (--password-stdin reads it from standard input, for scripts)
    python -m app.cli rotate-data-keys
        re-encrypt every encrypted column under the first DATA_KEYS key (put the new key first,
        deploy, run this, then drop the old key once it reports nothing unreadable)
    python -m app.cli enqueue <kind> [--payload '{"a": 1}'] [--firm-id N] [--dedupe-key K]
        add a background job; `python -m app.cli enqueue --list` shows the kinds
    python -m app.cli check-config [--no-db]
        the production settings check, then the database and its migration state

Exit codes: 0 done, 1 refused or failed, 2 bad arguments, 78 unsafe settings.
"""

from __future__ import annotations

import argparse
import getpass
import json
import sys
from collections.abc import Callable

from sqlalchemy import func, select, text

OWNER_MIN_PASSWORD = 12


def _say(msg: str) -> None:
    print(msg, flush=True)


def _fail(msg: str, code: int = 1) -> int:
    print(msg, file=sys.stderr, flush=True)
    return code


# ------------------------------------------------------------------ create-owner

def owner_password_problem(password: str) -> str | None:
    if len(password) < OWNER_MIN_PASSWORD:
        return f"Use at least {OWNER_MIN_PASSWORD} characters for the platform owner"
    from . import security

    check: Callable[[str], str | None] | None = getattr(security, "password_problem", None)
    return check(password) if check else None


def read_password(from_stdin: bool, prompt: Callable[[str], str] = getpass.getpass) -> str:
    if from_stdin:
        return sys.stdin.readline().rstrip("\r\n")
    first = prompt("Password: ")
    second = prompt("Same password again: ")
    if first != second:
        raise ValueError("The two passwords differ")
    return first


def create_owner(email: str, name: str, password: str) -> int:
    """Adds the platform owner. Returns the new user id; raises ValueError when refused."""
    from .db import SessionLocal
    from .models import User
    from .security import hash_password

    email = email.strip().lower()
    if "@" not in email or len(email) > 200:
        raise ValueError("Give a valid email address")
    if not name.strip():
        raise ValueError("Give a name")
    problem = owner_password_problem(password)
    if problem:
        raise ValueError(problem)
    with SessionLocal() as db:
        if db.scalar(select(User.id).where(func.lower(User.email) == email)):
            raise ValueError(f"A login for {email} already exists")
        user = User(firm_id=None, email=email, name=name.strip()[:160], password_hash=hash_password(password),
                    role="owner", is_active=True)
        db.add(user)
        db.commit()
        return user.id


def cmd_create_owner(args) -> int:
    try:
        password = read_password(args.password_stdin)
        user_id = create_owner(args.email, args.name, password)
    except ValueError as exc:
        return _fail(f"Not created: {exc}")
    except (EOFError, KeyboardInterrupt):
        return _fail("Not created: no password given")
    _say(f"Platform owner {args.email.strip().lower()} created (user {user_id}). Sign in and turn on two-step verification.")
    return 0


# ------------------------------------------------------------------ rotate-data-keys

def cmd_rotate_data_keys(args) -> int:
    from .crypto import keyring, reencrypt_all
    from .db import SessionLocal

    ring = keyring()
    _say(f"Encrypting under the first of {len(ring.keys)} data key(s).")
    with SessionLocal() as db:
        report = reencrypt_all(db, batch=args.batch)
        db.commit()
    if not report:
        _say("No encrypted columns.")
    unreadable = 0
    for column, counts in report.items():
        unreadable += counts["unreadable"]
        _say(f"{column}: checked {counts['checked']}, moved {counts['moved']}, unreadable {counts['unreadable']}")
    if unreadable:
        return _fail(f"{unreadable} value(s) could not be read with DATA_KEYS. Keep the old key until they are fixed.")
    if len(ring.keys) > 1:
        _say("Every value now uses the first key; the others can be removed from DATA_KEYS.")
    return 0


# ------------------------------------------------------------------ enqueue

def cmd_enqueue(args) -> int:
    from .jobs import registry
    from .jobs.queue import enqueue

    if args.list or not args.kind:
        for kind in registry.kinds():
            _say(kind)
        return 0 if args.list else _fail("Name a job kind (see --list)", 2)
    try:
        payload = json.loads(args.payload) if args.payload else {}
    except json.JSONDecodeError as exc:
        return _fail(f"--payload is not JSON: {exc}", 2)
    if not isinstance(payload, dict):
        return _fail("--payload must be a JSON object", 2)
    from .db import SessionLocal

    with SessionLocal() as db:
        try:
            job = enqueue(db, args.kind, payload, firm_id=args.firm_id, dedupe_key=args.dedupe_key)
        except ValueError as exc:
            return _fail(str(exc))
        db.commit()
        _say(f"Job {job.id} ({job.kind}) is {job.status}.")
    return 0


# ------------------------------------------------------------------ check-config

def database_state() -> tuple[str | None, list[str]]:
    """(the revision the database is at, the heads in the code)."""
    from pathlib import Path

    from alembic.config import Config
    from alembic.script import ScriptDirectory

    from .db import engine

    ini = Path(__file__).resolve().parent.parent / "alembic.ini"
    heads = list(ScriptDirectory.from_config(Config(str(ini))).get_heads())
    with engine.connect() as conn:
        conn.execute(text("select 1"))
        try:
            current = conn.execute(text("select version_num from alembic_version")).scalar()
        except Exception:  # noqa: BLE001  (no table yet: never migrated)
            current = None
    return current, heads


def cmd_check_config(args) -> int:
    from . import settings_guard
    from .config import settings

    env = settings_guard.current_env(settings)
    found = settings_guard.problems(settings, env)
    if found:
        return _fail(settings_guard.message(env, found), settings_guard.EXIT_CONFIG)
    _say(f"Settings: fine for ENV={env}.")
    if not settings_guard.docs_enabled(settings):
        _say("API docs: off.")
    if args.no_db:
        return 0
    try:
        current, heads = database_state()
    except Exception as exc:  # noqa: BLE001
        return _fail(f"Database: cannot connect ({type(exc).__name__}: {exc})")
    if current is None:
        return _fail("Database: reachable but never migrated. Run: alembic upgrade head")
    if current not in heads:
        return _fail(f"Database: at {current}, the code expects {', '.join(heads)}. Run: alembic upgrade head")
    _say(f"Database: reachable, at {current} (head).")
    return 0


# ------------------------------------------------------------------ main

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m app.cli", description="MFD Office operator commands.")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("create-owner", help="add the platform owner's login (asks for the password)")
    p.add_argument("--email", required=True)
    p.add_argument("--name", default="Platform Owner")
    p.add_argument("--password-stdin", action="store_true", help="read the password from standard input")
    p.set_defaults(func=cmd_create_owner)

    p = sub.add_parser("rotate-data-keys", help="re-encrypt secrets under the first DATA_KEYS key")
    p.add_argument("--batch", type=int, default=500)
    p.set_defaults(func=cmd_rotate_data_keys)

    p = sub.add_parser("enqueue", help="add a background job")
    p.add_argument("kind", nargs="?")
    p.add_argument("--payload", default=None, help="JSON object")
    p.add_argument("--firm-id", type=int, default=None)
    p.add_argument("--dedupe-key", default=None)
    p.add_argument("--list", action="store_true", help="list the job kinds")
    p.set_defaults(func=cmd_enqueue)

    p = sub.add_parser("check-config", help="check settings for ENV, then the database")
    p.add_argument("--no-db", action="store_true", help="settings only")
    p.set_defaults(func=cmd_check_config)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
