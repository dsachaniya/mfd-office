"""Encrypt the PANs and bank account numbers already in the database, and move them to new keys.

The column types (app/crypto_fields.py) encrypt every new write. This moves the rows written
before them (clients.pan, bank_accounts.account_no and the registrar's copies in folio_details and
folio_joint_holders), and masks the PANs in import logs saved before crypto_fields masked them: each plain value is replaced by its ciphertext, in batches of `batch` rows walked by
primary key, each row updated only if it still holds the value that was read (compare-and-set),
so a concurrent edit is never overwritten. A row that is already encrypted is skipped, so a run
that stopped half way resumes where it left off and a second run changes nothing.

From an alembic revision (after the columns are widened to TEXT):

    from app.scripts.encrypt_pii import encrypt_existing
    encrypt_existing(op.get_bind())   # raises NotMigrated if any row would be left plain

Commands:
    python -m app.scripts.encrypt_pii status     rows plain, under the newest key, under older keys
    python -m app.scripts.encrypt_pii encrypt    encrypt plain rows (commits after each batch)
    python -m app.scripts.encrypt_pii rotate     move every row to the newest PII_SIV_KEYS / DATA_KEYS key
    python -m app.scripts.encrypt_pii new-key    print a fresh AES-SIV key for PII_SIV_KEYS
    python -m app.scripts.encrypt_pii widen      local development only: make the columns TEXT
Add --batch N to change the batch size (500).
"""

from __future__ import annotations

import logging
import sys
from collections.abc import Callable
from dataclasses import dataclass

from sqlalchemy import JSON, Integer, Text, and_, cast, column, select, table, text, update

from ..crypto import DecryptError, keyring
from ..crypto_fields import (
    ACCOUNT_PREFIX,
    PAN_PREFIX,
    mask_log,
    new_siv_key,
    open_account,
    seal_account,
    siv_keyring,
)

log = logging.getLogger(__name__)

BATCH = 500


@dataclass(frozen=True)
class Target:
    table: str
    column: str
    kind: str  # "pan" (deterministic AES-SIV) | "account" (Fernet, last four in clear)
    purpose: str = "pan"  # AES-SIV associated data; must match the column type's
    pk: str = "id"
    unique_with: tuple[str, ...] = ()  # columns of a unique constraint the value is part of


TARGETS: tuple[Target, ...] = (
    Target("clients", "pan", "pan", unique_with=("firm_id",)),
    Target("bank_accounts", "account_no", "account"),
    # copies of PANs the registrar's investor master brings in
    Target("folio_details", "pan", "pan"),
    Target("folio_details", "guardian_pan", "pan"),
    Target("folio_joint_holders", "pan", "pan"),
)


@dataclass(frozen=True)
class LogTarget:
    """A stored import log (text or JSON) whose PANs are masked, one way (crypto_fields.STORED_LOGS)."""

    table: str
    column: str
    json: bool
    pk: str = "id"


LOG_TARGETS: tuple[LogTarget, ...] = (
    LogTarget("rta_uploads", "log", json=True),
    LogTarget("rta_upload_files", "result", json=True, pk="upload_id"),
    LogTarget("inbound_attachments", "detail", json=False),
)
# a PAN-shaped word that is not already a mask (PostgreSQL regular expression)
PAN_SQL = r"\m(?!XXXXX)[A-Z]{5}[0-9]{4}[A-Z]\M"


class NotMigrated(RuntimeError):
    """encrypt_existing found rows it could not encrypt (strict mode, the alembic revision)."""


def _prefix(t: Target) -> str:
    return PAN_PREFIX if t.kind == "pan" else ACCOUNT_PREFIX


def _seal(t: Target, plain: str) -> str:
    return siv_keyring().encrypt(plain, t.purpose) if t.kind == "pan" else seal_account(plain)


def _open(t: Target, stored: str) -> str:
    """The plain value of a stored one (a legacy plain value is returned as it is)."""
    if not stored.startswith(_prefix(t)):
        return stored
    return siv_keyring().decrypt(stored, t.purpose) if t.kind == "pan" else open_account(stored)


def _is_current(t: Target, stored: str) -> bool:
    if not stored.startswith(_prefix(t)):
        return False
    if t.kind == "pan":
        return siv_keyring().is_current(stored)
    return keyring().is_current(stored.rpartition(":")[2])


def _walk(conn, t: Target, *, only_plain: bool, change: Callable[[str], str | None], batch: int,
          on_batch: Callable[[], None] | None) -> dict[str, int]:
    """Visit the target's non-null values by primary key; `change(stored)` returns the new stored
    value, or None to leave the row. Returns counts."""
    tbl = table(t.table, column(t.pk, Integer), column(t.column, Text), *(column(c) for c in t.unique_with))
    pk, col = tbl.c[t.pk], tbl.c[t.column]
    counts = {"checked": 0, "changed": 0, "unreadable": 0, "clashes": 0}
    last: int | None = None
    while True:
        q = select(pk, col, *(tbl.c[c] for c in t.unique_with)).where(col.is_not(None))
        if only_plain:
            q = q.where(col.not_like(_prefix(t) + "%"))
        if last is not None:
            q = q.where(pk > last)
        rows = conn.execute(q.order_by(pk).limit(batch)).all()
        if not rows:
            break
        for row in rows:
            last = row[0]
            stored = row[1]
            counts["checked"] += 1
            try:
                fresh = change(stored)
            except DecryptError:
                counts["unreadable"] += 1
                log.warning("%s.%s id %s cannot be decrypted with the current keys", t.table, t.column, last)
                continue
            if fresh is None or fresh == stored:
                continue
            if t.unique_with:
                same = [tbl.c[c] == v for c, v in zip(t.unique_with, row[2:], strict=True)]
                if conn.execute(select(pk).where(*same, col == fresh, pk != last).limit(1)).first() is not None:
                    # the same value is already on another row (a duplicate written while old code ran)
                    counts["clashes"] += 1
                    log.warning("%s.%s id %s duplicates another row; left as it is, merge the two",
                                t.table, t.column, last)
                    continue
            done = conn.execute(update(tbl).where(and_(pk == last, col == stored)).values({t.column: fresh}))
            counts["changed"] += done.rowcount or 0
        if on_batch is not None:
            on_batch()
    return counts


def check_models(targets: tuple[Target, ...] = TARGETS) -> None:
    """Every target column the models know must already use the encrypted type, or the ciphertext this
    writes would be read back as it is. Tables the models do not know (a test's scratch table) pass."""
    from .. import models  # noqa: F401 - every table registered
    from ..crypto_fields import AccountCipher, PanCipher
    from ..db import Base

    wrong = []
    for t in targets:
        tbl = Base.metadata.tables.get(t.table)
        if tbl is None or t.column not in tbl.c:
            continue
        if not isinstance(tbl.c[t.column].type, PanCipher if t.kind == "pan" else AccountCipher):
            wrong.append(f"{t.table}.{t.column}")
    if wrong:
        raise NotMigrated(f"{', '.join(wrong)} still use a plain column type in the models: switch them to "
                          "PanCipher / AccountCipher in the same change as this migration.")


def encrypt_existing(conn, *, batch: int = BATCH, targets: tuple[Target, ...] = TARGETS,
                     logs: tuple[LogTarget, ...] = LOG_TARGETS, on_batch: Callable[[], None] | None = None,
                     strict: bool = True) -> dict[str, dict[str, int]]:
    """Encrypt every plain PAN and account number, and mask the PANs in stored import logs.
    Idempotent: encrypted rows and masked logs are never touched again. `conn` is a Connection
    (alembic's op.get_bind()) or a Session; `on_batch` runs after each batch (the command commits
    there). The caller commits. `strict` (the default, for the alembic revision): raise NotMigrated
    when any row was left plain (unreadable, or a duplicate of an encrypted row), so the migration
    never finishes with PANs still in clear; the command passes False and reports them instead."""
    check_models(targets)
    out = {}
    for t in targets:
        out[f"{t.table}.{t.column}"] = _walk(conn, t, only_plain=True, change=lambda v, t=t: _seal(t, v),
                                             batch=batch, on_batch=on_batch)
    out.update(mask_logs(conn, batch=batch, targets=logs, on_batch=on_batch))
    left = {name: c for name, c in out.items() if c.get("unreadable") or c.get("clashes")}
    if strict and left:
        raise NotMigrated("Rows left in plain text: " + "; ".join(
            f"{name}: {c['clashes']} duplicates, {c['unreadable']} unreadable" for name, c in left.items())
            + ". Merge the duplicate clients (Corrections) and run it again.")
    return out


def _has_table(conn, name: str) -> bool:
    return conn.execute(text("SELECT to_regclass(:t) IS NOT NULL"), {"t": name}).scalar()


def mask_logs(conn, *, batch: int = BATCH, targets: tuple[LogTarget, ...] = LOG_TARGETS,
              on_batch: Callable[[], None] | None = None) -> dict[str, dict[str, int]]:
    """Mask the PANs in import logs saved before crypto_fields masked them on the way in. One way:
    the downgrade does not bring them back. A second run changes nothing."""
    out = {}
    for t in targets:
        counts = {"checked": 0, "changed": 0}
        out[f"{t.table}.{t.column}"] = counts
        if not _has_table(conn, t.table):
            continue
        tbl = table(t.table, column(t.pk, Integer), column(t.column, JSON if t.json else Text))
        pk, col = tbl.c[t.pk], tbl.c[t.column]
        last: int | None = None
        while True:
            q = select(pk, col).where(cast(col, Text).regexp_match(PAN_SQL))
            if last is not None:
                q = q.where(pk > last)
            rows = conn.execute(q.order_by(pk).limit(batch)).all()
            if not rows:
                break
            for row_id, value in rows:
                last = row_id
                counts["checked"] += 1
                masked = mask_log(value)
                if masked is not value:
                    counts["changed"] += conn.execute(update(tbl).where(pk == row_id).values({t.column: masked})).rowcount or 0
            if on_batch is not None:
                on_batch()
    return out


def rotate(conn, *, batch: int = BATCH, targets: tuple[Target, ...] = TARGETS,
           on_batch: Callable[[], None] | None = None) -> dict[str, dict[str, int]]:
    """Move every value to the newest key (PII_SIV_KEYS for PANs, DATA_KEYS for account numbers),
    encrypting any plain one on the way. Rows already under the newest key are left alone. While it
    runs, crypto_fields.check_unique_pans stops a new client repeating a PAN still under the old key."""
    check_models(targets)

    def change(t: Target, stored: str) -> str | None:
        if _is_current(t, stored):
            return None
        if t.kind == "account" and stored.startswith(ACCOUNT_PREFIX):
            token = keyring().rotate(stored.rpartition(":")[2])  # keeps the same number, new key
            return f"{ACCOUNT_PREFIX}{stored[len(ACCOUNT_PREFIX):stored.rfind(':')]}:{token}"
        return _seal(t, _open(t, stored))

    out = {}
    for t in targets:
        out[f"{t.table}.{t.column}"] = _walk(conn, t, only_plain=False, change=lambda v, t=t: change(t, v),
                                             batch=batch, on_batch=on_batch)
    return out


def decrypt_existing(conn, *, batch: int = BATCH, targets: tuple[Target, ...] = TARGETS,
                     on_batch: Callable[[], None] | None = None) -> dict[str, dict[str, int]]:
    """The way back, for the alembic revision's downgrade: every value in plain text again (before
    the columns are narrowed). Plain rows are left alone."""
    out = {}
    for t in targets:
        out[f"{t.table}.{t.column}"] = _walk(conn, t, only_plain=False,
                                             change=lambda v, t=t: _open(t, v) if v.startswith(_prefix(t)) else None,
                                             batch=batch, on_batch=on_batch)
    return out


def status(conn, targets: tuple[Target, ...] = TARGETS) -> dict[str, dict[str, int]]:
    """How many rows are plain, under the newest key and under an older one."""
    out = {}
    for t in targets:
        tbl = table(t.table, column(t.column, Text))
        col = tbl.c[t.column]
        counts = {"plain": 0, "current": 0, "older": 0}
        for (stored,) in conn.execute(select(col).where(col.is_not(None))):
            if not stored.startswith(_prefix(t)):
                counts["plain"] += 1
            elif _is_current(t, stored):
                counts["current"] += 1
            else:
                counts["older"] += 1
        out[f"{t.table}.{t.column}"] = counts
    return out


def narrow_columns(conn, targets: tuple[Target, ...] = TARGETS) -> list[str]:
    """Target columns still too narrow for a ciphertext (VARCHAR(n))."""
    found = []
    for t in targets:
        row = conn.execute(text("SELECT data_type FROM information_schema.columns WHERE table_schema = current_schema() "
                                "AND table_name = :t AND column_name = :c"), {"t": t.table, "c": t.column}).first()
        if row is not None and row[0] != "text":
            found.append(f"{t.table}.{t.column}")
    return found


def widen(conn, targets: tuple[Target, ...] = TARGETS) -> list[str]:
    """ALTER the narrow target columns to TEXT. Local development only: production does this in the
    alembic revision that calls encrypt_existing."""
    done = []
    for name in narrow_columns(conn, targets):
        tname, cname = name.split(".")
        conn.execute(text(f'ALTER TABLE "{tname}" ALTER COLUMN "{cname}" TYPE text'))
        done.append(name)
    return done


def _print(report: dict[str, dict[str, int]]) -> None:
    for name, counts in report.items():
        print(f"{name}: " + ", ".join(f"{k} {v}" for k, v in counts.items()))


def main(argv: list[str]) -> int:
    batch = BATCH
    if "--batch" in argv:
        i = argv.index("--batch")
        batch = int(argv[i + 1])
        argv = argv[:i] + argv[i + 2:]
    command = argv[0] if argv else ""
    if command == "new-key":
        print(new_siv_key())
        return 0
    if command not in ("status", "encrypt", "rotate", "widen"):
        print(__doc__)
        return 2
    from ..db import SessionLocal
    from ..settings_guard import current_env

    with SessionLocal() as db:
        if command == "widen":
            if current_env() == "prod":
                print("Refusing in ENV=prod: the alembic revision widens the columns.")
                return 1
            print("Widened: " + (", ".join(widen(db)) or "nothing, already TEXT"))
            db.commit()
            return 0
        if command == "status":
            _print(status(db))
            return 0
        narrow = narrow_columns(db)
        if narrow:
            print(f"{', '.join(narrow)} cannot hold a ciphertext yet: run `alembic upgrade head` first.")
            return 1
        if command == "encrypt":
            report = encrypt_existing(db, batch=batch, on_batch=db.commit, strict=False)
        else:
            report = rotate(db, batch=batch, on_batch=db.commit)
        db.commit()
        _print(report)
        return 1 if any(c.get("unreadable") or c.get("clashes") for c in report.values()) else 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    sys.exit(main(sys.argv[1:]))
