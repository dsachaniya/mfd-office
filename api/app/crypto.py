"""Secrets at rest: RTA passwords, IMAP and TOTP secrets, anything a firm must not read back in plain text.

- Values are encrypted with Fernet (AES-128-CBC + HMAC-SHA256, random IV, so the same value never
  encrypts the same way twice). DATA_KEYS is a comma list of Fernet keys, newest first: the first
  encrypts, every one of them decrypts. To rotate, put a new key at the front, deploy, run
  `python -m app.crypto rotate`, then drop the old key once it reports nothing left to move.
- `EncryptedString` is a column type that encrypts on write and decrypts on read.
- A ciphertext cannot be searched, so a column that must be looked up (a PAN, an email address) keeps
  `lookup_hash(value)` beside it: HMAC-SHA256 under LOOKUP_KEY, a key separate from the data keys.
  LOOKUP_KEY cannot be rotated without recomputing every stored hash, so pick it once.

DATA_KEYS and LOOKUP_KEY must be set. Only with ALLOW_DEV_KEYS=1 (local development) may they be
left unset: both are then derived from JWT_SECRET and a warning is logged. Without that opt-in the
first use of a key raises, because secrets saved under derived keys become unreadable the day
JWT_SECRET changes. An environment that did start on derived keys moves to explicit ones with
`python -m app.crypto dev-keys`: put the two printed values in its environment before JWT_SECRET
changes, and nothing is lost.

Commands:
    python -m app.crypto new-key     print a fresh Fernet key for DATA_KEYS
    python -m app.crypto dev-keys    print the keys derived from JWT_SECRET, as DATA_KEYS and LOOKUP_KEY lines
    python -m app.crypto rotate      re-encrypt every EncryptedString column under the first key
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import sys
from collections.abc import Iterable
from functools import lru_cache

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import Column, Text, select, tuple_, type_coerce, update
from sqlalchemy.orm import Session
from sqlalchemy.types import TypeDecorator

log = logging.getLogger(__name__)

__all__ = [
    "CryptoSettings",
    "DecryptError",
    "EncryptedString",
    "Keyring",
    "decrypt_str",
    "dev_keys",
    "encrypt_str",
    "encrypted_columns",
    "keyring",
    "lookup_hash",
    "needs_rotation",
    "new_key",
    "reencrypt",
    "reencrypt_all",
    "reencrypt_column",
    "use_keys",
]


class CryptoSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    data_keys: str = ""  # Fernet keys, comma separated, newest first
    lookup_key: str = ""  # any long random string; never rotated
    jwt_secret: str = ""  # only to derive development keys when the two above are unset
    allow_dev_keys: bool = False  # ALLOW_DEV_KEYS=1: local development may derive keys from JWT_SECRET


class DecryptError(ValueError):
    """The value was not made by any of the current keys, or it was altered."""


def new_key() -> str:
    return Fernet.generate_key().decode()


def _derive(secret: str, purpose: str) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=b"mfd-office", info=purpose.encode()).derive(secret.encode())


def _fernet(key: str) -> Fernet:
    try:
        return Fernet(key.encode())
    except (ValueError, TypeError):
        raise ValueError(
            "DATA_KEYS holds a value that is not a Fernet key. Make one with: python -m app.crypto new-key"
        ) from None


class Keyring:
    """The data keys (newest first) and the lookup key."""

    def __init__(self, data_keys: Iterable[str], lookup_key: str | bytes):
        keys: list[str] = []
        for k in data_keys:
            k = k.strip()
            if k and k not in keys:
                keys.append(k)
        if not keys:
            raise ValueError("No data key. Set DATA_KEYS (python -m app.crypto new-key makes one).")
        lookup = lookup_key.encode() if isinstance(lookup_key, str) else lookup_key
        if len(lookup) < 16:
            raise ValueError("LOOKUP_KEY is too short; use at least 32 random characters.")
        if lookup.decode(errors="ignore") in keys:
            raise ValueError("LOOKUP_KEY must differ from every data key.")
        self.keys = keys
        self.primary = _fernet(keys[0])
        self.fernet = MultiFernet([self.primary, *(_fernet(k) for k in keys[1:])])
        self._lookup = lookup

    def encrypt(self, value: str) -> str:
        return self.fernet.encrypt(value.encode()).decode()

    def decrypt(self, token: str | bytes) -> str:
        raw = token.encode() if isinstance(token, str) else token
        try:
            return self.fernet.decrypt(raw).decode()
        except InvalidToken:
            raise DecryptError("This value cannot be decrypted with the current DATA_KEYS") from None

    def is_current(self, token: str | bytes) -> bool:
        """True when the newest key made this token (nothing to rotate)."""
        raw = token.encode() if isinstance(token, str) else token
        try:
            self.primary.decrypt(raw)
            return True
        except InvalidToken:
            return False

    def rotate(self, token: str | bytes) -> str:
        """The same value under the newest key. Raises DecryptError if no key can read it."""
        raw = token.encode() if isinstance(token, str) else token
        try:
            return self.fernet.rotate(raw).decode()
        except InvalidToken:
            raise DecryptError("This value cannot be decrypted with the current DATA_KEYS") from None

    def lookup(self, value: str) -> str:
        return hmac.new(self._lookup, value.encode(), hashlib.sha256).hexdigest()


def dev_keys(jwt_secret: str) -> tuple[str, str]:
    """(data key, lookup key) derived from JWT_SECRET: what ALLOW_DEV_KEYS=1 uses when the real
    ones are unset."""
    if not jwt_secret:
        raise RuntimeError("JWT_SECRET is unset, so there are no development keys.")
    data = base64.urlsafe_b64encode(_derive(jwt_secret, "data-key")).decode()
    lookup = base64.urlsafe_b64encode(_derive(jwt_secret, "lookup-key")).decode()
    return data, lookup


def _keyring_from(s: CryptoSettings) -> Keyring:
    data = [k for k in s.data_keys.split(",") if k.strip()]
    lookup = s.lookup_key.strip()
    if not data or not lookup:
        missing = " and ".join(n for n, v in (("DATA_KEYS", data), ("LOOKUP_KEY", lookup)) if not v)
        if not s.allow_dev_keys:
            raise RuntimeError(
                f"{missing} unset. Set DATA_KEYS (python -m app.crypto new-key makes one) and LOOKUP_KEY, "
                "or ALLOW_DEV_KEYS=1 for local development only."
            )
        log.warning("%s unset: using development keys derived from JWT_SECRET (ALLOW_DEV_KEYS=1)", missing)
        dev_data, dev_lookup = dev_keys(s.jwt_secret)
        data = data or [dev_data]
        lookup = lookup or dev_lookup
    return Keyring(data, lookup)


@lru_cache(maxsize=1)
def _default_keyring() -> Keyring:
    return _keyring_from(CryptoSettings())


_override: Keyring | None = None


def keyring() -> Keyring:
    return _override or _default_keyring()


def use_keys(data_keys: Iterable[str] | None, lookup_key: str | None = None) -> Keyring | None:
    """Swap the process's keys (tests, the rotate command). `None` goes back to the environment's.
    Returns the keyring now in use, or None when back on the default."""
    global _override
    if data_keys is None:
        _override = None
        return None
    _override = Keyring(data_keys, lookup_key if lookup_key is not None else keyring()._lookup)
    return _override


def encrypt_str(value: str) -> str:
    """A new random ciphertext for `value` under the newest key."""
    return keyring().encrypt(value)


def decrypt_str(token: str) -> str:
    return keyring().decrypt(token)


def needs_rotation(token: str) -> bool:
    return not keyring().is_current(token)


def reencrypt(token: str) -> str:
    """`token` under the newest key, or `token` itself when it already is."""
    ring = keyring()
    return token if ring.is_current(token) else ring.rotate(token)


def normalise(value: str) -> str:
    """Spaces collapsed and case folded, so "abcde1234f " and "ABCDE1234F" find the same row."""
    return " ".join(value.split()).casefold()


def lookup_hash(value: str | None, *, exact: bool = False) -> str | None:
    """HMAC-SHA256 of the (normalised) value, hex. Store it in an indexed column and look rows up
    by `lookup_hash(query)`. `exact=True` skips normalising."""
    if value is None:
        return None
    return keyring().lookup(value if exact else normalise(value))


class EncryptedString(TypeDecorator):
    """A text column stored encrypted. Each write gets a fresh random IV, so equal values never
    look equal in the table; pair it with a `lookup_hash` column to search. The length, if given,
    is the plain-text limit; the column itself is TEXT."""

    impl = Text
    cache_ok = True

    def __init__(self, length: int | None = None, **kw):
        super().__init__(**kw)
        self.max_length = length

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        if not isinstance(value, str):
            raise TypeError("EncryptedString takes str")
        if self.max_length is not None and len(value) > self.max_length:
            raise ValueError(f"Value longer than {self.max_length} characters")
        return encrypt_str(value)

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        return decrypt_str(value)

    def process_literal_param(self, value, dialect):  # never inline a secret into SQL text
        raise NotImplementedError("EncryptedString values are always bound, never rendered inline")


# ---------------------------------------------------------------- key rotation

def _column_of(target) -> Column:
    col = getattr(target, "expression", target)  # an ORM attribute or a Core column
    if not isinstance(col, Column) or col.table is None:
        raise TypeError("Pass a table column, e.g. Model.secret or table.c.secret")
    if not isinstance(col.type, EncryptedString):
        raise TypeError(f"{col.table.name}.{col.name} is not an EncryptedString column")
    return col


def reencrypt_column(db: Session, target, *, batch: int = 500) -> dict[str, int]:
    """Move every value of one EncryptedString column to the newest key, in batches, without
    ever loading the plain text into an ORM object. Values already under the newest key are left
    alone, so running it twice is cheap. Returns counts: checked, moved, unreadable."""
    col = _column_of(target)
    table = col.table
    pks = list(table.primary_key.columns)
    if not pks:
        raise TypeError(f"{table.name} has no primary key")
    raw_col = type_coerce(col, Text)
    ring = keyring()
    checked = moved = unreadable = 0
    last: tuple | None = None
    while True:
        q = select(*pks, raw_col.label("v")).where(col.is_not(None)).order_by(*pks).limit(batch)
        if last is not None:
            q = q.where(tuple_(*pks) > tuple_(*last))
        rows = db.execute(q).all()
        if not rows:
            break
        for row in rows:
            key = tuple(row[: len(pks)])
            last = key
            checked += 1
            token = row.v
            if ring.is_current(token):
                continue
            try:
                fresh = ring.rotate(token)
            except DecryptError:
                unreadable += 1
                continue
            cond = [pk == v for pk, v in zip(pks, key, strict=True)]
            # compare-and-set on the old ciphertext, so a concurrent write is never overwritten
            db.execute(
                update(table).where(*cond, raw_col == token).values({col.name: type_coerce(fresh, Text)})
            )
            moved += 1
        db.flush()
    return {"checked": checked, "moved": moved, "unreadable": unreadable}


def encrypted_columns(metadata=None) -> list[Column]:
    """Every EncryptedString column the app defines."""
    if metadata is None:
        from .models import Base

        metadata = Base.metadata
    return [c for t in metadata.sorted_tables for c in t.columns if isinstance(c.type, EncryptedString)]


def reencrypt_all(db: Session, *, metadata=None, batch: int = 500) -> dict[str, dict[str, int]]:
    """reencrypt_column over every EncryptedString column. The caller commits."""
    return {f"{c.table.name}.{c.name}": reencrypt_column(db, c, batch=batch) for c in encrypted_columns(metadata)}


def _main(argv: list[str]) -> int:
    if argv[:1] == ["new-key"]:
        print(new_key())
        return 0
    if argv[:1] == ["dev-keys"]:
        data, lookup = dev_keys(CryptoSettings().jwt_secret)
        print("# The keys this environment derives from JWT_SECRET when DATA_KEYS or LOOKUP_KEY is unset.")
        print("# Set them explicitly before JWT_SECRET changes. If DATA_KEYS is already set but secrets were")
        print("# saved before it was, add this key after the existing ones instead, then run: python -m app.crypto rotate")
        print(f"DATA_KEYS={data}")
        print(f"LOOKUP_KEY={lookup}")
        return 0
    if argv[:1] == ["rotate"]:
        from .db import SessionLocal

        from .scripts.encrypt_pii import rotate as pii_rotate

        with SessionLocal() as db:
            report = reencrypt_all(db)
            db.commit()
            # account numbers (AccountCipher) also sit under DATA_KEYS; PANs move to the newest PII_SIV_KEYS key
            print("PANs and account numbers:", pii_rotate(db))
            db.commit()
        if not report:
            print("No encrypted columns.")
        for name, counts in report.items():
            print(f"{name}: checked {counts['checked']}, moved {counts['moved']}, unreadable {counts['unreadable']}")
        return 1 if any(c["unreadable"] for c in report.values()) else 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
