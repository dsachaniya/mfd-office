"""Field-level encryption of PANs and bank account numbers.

A database dump, a backup or a read-only SQL login must not show either. Two column types do it:

- `PanCipher` (clients.pan): deterministic AES-SIV (RFC 5297, 512-bit keys). The same PAN under the
  same key always gives the same ciphertext, so `Client.pan == pan`, `Client.pan.in_(pans)` and the
  (firm_id, pan) unique constraint keep working unchanged. A comparison with a plain value is
  rewritten to compare ciphertexts under every key in PII_SIV_KEYS, so lookups still find rows that
  have not been moved to the newest key yet. Substring search (LIKE, ILIKE, contains, ordering
  comparisons) cannot work on a ciphertext and raises instead of silently finding nothing: search
  a full PAN with `==`.
  Stored as `pd1:<key id>:<base64>`.
- `AccountCipher` (bank_accounts.account_no): randomised Fernet under DATA_KEYS (app.crypto), the
  full number inside, the last four characters kept in clear in front so a list can show
  "•••• 1234" (or SQL can read them with `account_last4_sql`) without decrypting. Equal numbers never
  look equal, so it cannot be searched; comparing it with a value raises.
  Stored as `ac1:<last four>:<Fernet token>`.

A value without either prefix is a row written before encryption (or by a process still running
the old code): it is read back as it is, and `python -m app.scripts.encrypt_pii` encrypts it.

Keys: PII_SIV_KEYS is a comma list of AES-SIV keys (urlsafe base64 of 64 bytes), newest first. The
first encrypts; every one of them decrypts and is searched. To rotate, put a new key at the front,
deploy, run `python -m app.scripts.encrypt_pii rotate`, then drop the old key once `status` shows
nothing left under it. Account numbers rotate with DATA_KEYS (the same command moves them too).
With ALLOW_DEV_KEYS=1 and PII_SIV_KEYS unset (local development) a key is derived from JWT_SECRET.

Masking: `mask_pan`, `mask_account` and `mask_payload` (a JSON body with every PAN and account
number masked). `MaskPiiMiddleware`, in a support session (a platform person, not the firm or the
investor, reading the record): masks every answer (JSON, CSV and text, spreadsheets cell by cell),
refuses files it cannot mask (PDFs, zips, stored scans), and drops masked PANs and account numbers
from write bodies so a form filled from a masked answer never saves the mask.

Two Session hooks (before_flush, registered on import, so active once models.py imports this):
- `check_unique_pans`: during a key rotation the (firm_id, pan) constraint cannot see a new row that
  repeats a PAN still under the old key; this finds it and raises IntegrityError as the database
  would. With one key it does nothing.
- stored import logs (`STORED_LOGS`: rta_uploads.log, rta_upload_files.result,
  inbound_attachments.detail) are saved with their PANs masked; encrypt_pii masks the old ones.
"""

from __future__ import annotations

import base64
import binascii
import csv
import hashlib
import hmac
import io
import json
import logging
import re
from collections.abc import Iterable
from functools import lru_cache
from typing import Any

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESSIV
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import Text, UniqueConstraint, event, func, select, tuple_, type_coerce
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from sqlalchemy.sql import operators
from sqlalchemy.sql.elements import ClauseElement
from sqlalchemy.types import TypeDecorator

from .crypto import CryptoSettings, DecryptError, keyring

log = logging.getLogger(__name__)

PAN_PREFIX = "pd1:"
ACCOUNT_PREFIX = "ac1:"
SIV_KEY_BYTES = 64  # AES-SIV with two AES-256 keys


class PiiSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_prefix="PII_", extra="ignore")

    siv_keys: str = ""  # PII_SIV_KEYS: AES-SIV keys, comma separated, newest first


# ---------------------------------------------------------------- deterministic keys

def new_siv_key() -> str:
    return base64.urlsafe_b64encode(AESSIV.generate_key(SIV_KEY_BYTES * 8)).decode()


def dev_siv_key(jwt_secret: str) -> str:
    if not jwt_secret:
        raise RuntimeError("JWT_SECRET is unset, so there is no development PII key.")
    raw = HKDF(algorithm=hashes.SHA256(), length=SIV_KEY_BYTES, salt=b"mfd-office",
               info=b"pii-siv-key").derive(jwt_secret.encode())
    return base64.urlsafe_b64encode(raw).decode()


def _key_bytes(text: str) -> bytes:
    try:
        raw = base64.urlsafe_b64decode(text.strip() + "=" * (-len(text.strip()) % 4))
    except (ValueError, TypeError):
        raw = b""
    if len(raw) != SIV_KEY_BYTES:
        raise ValueError("PII_SIV_KEYS holds a value that is not a 64-byte AES-SIV key. "
                         "Make one with: python -m app.scripts.encrypt_pii new-key")
    return raw


def key_id(raw: bytes) -> str:
    return hmac.new(raw, b"mfd-office pii key id", hashlib.sha256).hexdigest()[:8]


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


class SivKeyring:
    """AES-SIV keys, newest first. `purpose` is bound in as associated data, so a PAN ciphertext
    copied into another kind of column does not decrypt there."""

    def __init__(self, keys: Iterable[str]):
        raws: list[bytes] = []
        for k in keys:
            if k.strip():
                raw = _key_bytes(k)
                if raw not in raws:
                    raws.append(raw)
        if not raws:
            raise ValueError("No PII key. Set PII_SIV_KEYS (python -m app.scripts.encrypt_pii new-key makes one).")
        self.ids = [key_id(r) for r in raws]
        self._ciphers = {kid: AESSIV(raw) for kid, raw in zip(self.ids, raws, strict=True)}
        self.current = self.ids[0]

    def encrypt(self, value: str, purpose: str, kid: str | None = None) -> str:
        kid = kid or self.current
        sealed = self._ciphers[kid].encrypt(value.encode(), [purpose.encode()])
        return f"{PAN_PREFIX}{kid}:{_b64(sealed)}"

    def candidates(self, value: str, purpose: str) -> list[str]:
        """`value` under every key, newest first: what an equality search must look for."""
        return [self.encrypt(value, purpose, kid) for kid in self.ids]

    def decrypt(self, token: str, purpose: str) -> str:
        try:
            kid, body = token[len(PAN_PREFIX):].split(":", 1)
            return self._ciphers[kid].decrypt(_unb64(body), [purpose.encode()]).decode()
        except (ValueError, KeyError, InvalidTag, binascii.Error, UnicodeDecodeError):  # unknown key, bad base64, altered
            raise DecryptError("This value cannot be decrypted with the current PII_SIV_KEYS") from None

    def is_current(self, token: str) -> bool:
        return token.startswith(f"{PAN_PREFIX}{self.current}:")


def _siv_from(settings: PiiSettings, crypto: CryptoSettings) -> SivKeyring:
    keys = [k for k in settings.siv_keys.split(",") if k.strip()]
    if not keys:
        if not crypto.allow_dev_keys:
            raise RuntimeError("PII_SIV_KEYS unset. Make a key with: python -m app.scripts.encrypt_pii new-key "
                               "(or set ALLOW_DEV_KEYS=1 for local development only).")
        log.warning("PII_SIV_KEYS unset: using a development key derived from JWT_SECRET (ALLOW_DEV_KEYS=1)")
        keys = [dev_siv_key(crypto.jwt_secret)]
    return SivKeyring(keys)


@lru_cache(maxsize=1)
def _default_siv() -> SivKeyring:
    return _siv_from(PiiSettings(), CryptoSettings())


_override: SivKeyring | None = None


def siv_keyring() -> SivKeyring:
    return _override or _default_siv()


def use_siv_keys(keys: Iterable[str] | None) -> SivKeyring | None:
    """Swap the process's PII keys (tests, rotation). `None` goes back to the environment's."""
    global _override
    _override = None if keys is None else SivKeyring(keys)
    return _override


def problems(env: str) -> list[str]:
    """Production must-haves, for app/settings_guard.feature_problems."""
    if env.lower() not in ("staging", "prod"):
        return []
    s = PiiSettings()
    if not s.siv_keys.strip():
        return ["PII_SIV_KEYS must be set: PANs are encrypted under it (python -m app.scripts.encrypt_pii new-key)"]
    try:
        SivKeyring(s.siv_keys.split(","))
    except ValueError as e:
        return [str(e)]
    return []


# ---------------------------------------------------------------- column types

def _plain(value: Any) -> str:
    if not isinstance(value, str):
        raise TypeError("Encrypted PII columns take str")
    return value


_SEARCH_OPS = {getattr(operators, name) for name in (
    "like_op", "not_like_op", "ilike_op", "not_ilike_op", "contains_op", "not_contains_op", "icontains_op",
    "not_icontains_op", "startswith_op", "not_startswith_op", "istartswith_op", "not_istartswith_op", "endswith_op",
    "not_endswith_op", "iendswith_op", "not_iendswith_op", "regexp_match_op", "not_regexp_match_op", "match_op",
    "not_match_op", "lt", "le", "gt", "ge", "between_op", "not_between_op",
) if hasattr(operators, name)}
_EQ = {operators.eq, operators.ne}
_IN = {operators.in_op, operators.not_in_op}


def _is_value(other: Any) -> bool:
    return other is not None and not isinstance(other, ClauseElement) and not hasattr(other, "__clause_element__")


class PanCipher(TypeDecorator):
    """A text column stored with deterministic AES-SIV: exact matches work, nothing else does.
    The length, if given, is the plain-text limit; the column itself is TEXT."""

    impl = Text
    cache_ok = True

    def __init__(self, length: int | None = None, purpose: str = "pan", **kw):
        super().__init__(**kw)
        self.max_length = length
        self.purpose = purpose

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        value = _plain(value)
        if self.max_length is not None and len(value) > self.max_length:
            raise ValueError(f"Value longer than {self.max_length} characters")
        return siv_keyring().encrypt(value, self.purpose)

    def process_result_value(self, value, dialect):
        if value is None or not value.startswith(PAN_PREFIX):
            return value  # None, or a row written before encryption (encrypt_pii encrypts it)
        return siv_keyring().decrypt(value, self.purpose)

    def process_literal_param(self, value, dialect):
        raise NotImplementedError("Encrypted values are always bound, never rendered inline")

    def candidates(self, value: Any) -> list[str]:
        return siv_keyring().candidates(str(value), self.purpose)

    class comparator_factory(TypeDecorator.Comparator):
        def operate(self, op, *other, **kw):
            col_type = self.expr.type
            raw = type_coerce(self.expr, Text)
            if op in _EQ and other and _is_value(other[0]):
                found = col_type.candidates(other[0])
                if op is operators.eq:
                    return raw == found[0] if len(found) == 1 else raw.in_(found)
                return raw != found[0] if len(found) == 1 else raw.not_in(found)
            if op in _IN and other and isinstance(other[0], (list, tuple, set, frozenset)):
                found = [ct for v in other[0] if v is not None for ct in col_type.candidates(v)]
                return raw.in_(found) if op is operators.in_op else raw.not_in(found)
            if op in _SEARCH_OPS:
                raise NotImplementedError(
                    "This column is encrypted: only a whole value can be matched (== or in_), not part of one")
            return super().operate(op, *other, **kw)


def last4(value: str) -> str:
    """What an account number keeps in clear: its last four characters, none for a short one."""
    return value[-4:].replace(":", "") if len(value) > 4 else ""


class AccountCipher(TypeDecorator):
    """A text column stored with randomised Fernet (app.crypto DATA_KEYS), its last four characters
    in clear in front. Cannot be searched. The length, if given, is the plain-text limit."""

    impl = Text
    cache_ok = True

    def __init__(self, length: int | None = None, **kw):
        super().__init__(**kw)
        self.max_length = length

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        value = _plain(value)
        if self.max_length is not None and len(value) > self.max_length:
            raise ValueError(f"Value longer than {self.max_length} characters")
        return seal_account(value)

    def process_result_value(self, value, dialect):
        if value is None or not value.startswith(ACCOUNT_PREFIX):
            return value
        return open_account(value)

    def process_literal_param(self, value, dialect):
        raise NotImplementedError("Encrypted values are always bound, never rendered inline")

    class comparator_factory(TypeDecorator.Comparator):
        def operate(self, op, *other, **kw):
            if op in _SEARCH_OPS or (op in _EQ or op in _IN) and other and _is_value(other[0]):
                raise NotImplementedError(
                    "Account numbers are encrypted with a random IV and cannot be searched; "
                    "compare them in Python, or by their last four with account_last4_sql")
            return super().operate(op, *other, **kw)


def seal_account(value: str) -> str:
    return f"{ACCOUNT_PREFIX}{last4(value)}:{keyring().encrypt(value)}"


def open_account(stored: str) -> str:
    return keyring().decrypt(stored.rpartition(":")[2])


def stored_last4(stored: str | None) -> str | None:
    """The clear last four of a stored account value (or of a legacy plain one)."""
    if stored is None:
        return None
    if stored.startswith(ACCOUNT_PREFIX):
        return stored[len(ACCOUNT_PREFIX):stored.rfind(":")]
    return last4(stored)


def account_last4_sql(column):
    """SQL for the clear last four of an AccountCipher column, without decrypting."""
    return func.split_part(type_coerce(column, Text), ":", 2)


# ---------------------------------------------------------------- writes the database cannot check

def _pan_unique_sets(table) -> list[tuple]:
    """The unique constraints of `table` that hold a PanCipher column, as tuples of columns."""
    found = table.info.get("_pan_unique_sets")
    if found is None:
        found = [tuple(con.columns) for con in table.constraints
                 if isinstance(con, UniqueConstraint) and any(isinstance(c.type, PanCipher) for c in con.columns)]
        table.info["_pan_unique_sets"] = found
    return found


def _changed(state, mapper, cols) -> bool:
    if state.key is None:  # a new row
        return True
    for c in cols:
        prop = mapper.get_property_by_column(c)
        if state.attrs[prop.key].history.has_changes():
            return True
    return False


def check_unique_pans(session, objects) -> None:
    """While a PII key rotation is under way (more than one PII_SIV_KEYS key), the same PAN has two
    ciphertexts, so UNIQUE(firm_id, pan) cannot see a new row that repeats a PAN still stored under the
    old key. This looks for one (an equality search matches every key) and raises IntegrityError, as the
    database would, so every caller's existing duplicate handling keeps working. With one key the
    constraint does the work and nothing is queried."""
    pending = []
    for obj in objects:
        state = sa_inspect(obj)
        mapper = state.mapper
        for cols in _pan_unique_sets(mapper.local_table):
            if _changed(state, mapper, cols):
                pending.append((obj, state, mapper, cols))
    if not pending or len(siv_keyring().ids) < 2:
        return
    with session.no_autoflush:
        for obj, state, mapper, cols in pending:
            values = [getattr(obj, mapper.get_property_by_column(c).key) for c in cols]
            if any(v is None for v in values):
                continue  # NULL never clashes
            table = mapper.local_table
            q = select(*table.primary_key.columns).where(*[c == v for c, v in zip(cols, values, strict=True)])
            if state.key is not None:
                q = q.where(tuple_(*table.primary_key.columns) != tuple_(*state.key[1]))
            if session.execute(q.limit(1)).first() is not None:
                names = ", ".join(c.name for c in cols)
                raise IntegrityError(f"duplicate key value violates unique constraint on {table.name} ({names})",
                                     None, Exception("a row with this PAN exists under an older PII key"))


# Stored import logs and their summaries: the office reads them later, so they stay, but a PAN in
# them is masked before it is saved (a dump must not show one). Table → text or JSON columns.
STORED_LOGS: dict[str, tuple[str, ...]] = {
    "rta_uploads": ("log",),
    "rta_upload_files": ("result",),
    "inbound_attachments": ("detail",),
}


def mask_log(value: Any) -> Any:
    """A stored log with every PAN masked (`mask_payload`); the same object when there was none."""
    masked = mask_payload(value)
    return value if masked == value else masked


def _mask_stored_logs(objects) -> None:
    for obj in objects:
        state = sa_inspect(obj)
        columns = STORED_LOGS.get(state.mapper.local_table.name)
        if not columns:
            continue
        for name in columns:
            if name not in state.attrs or (state.key is not None and not state.attrs[name].history.has_changes()):
                continue
            value = getattr(obj, name)
            masked = mask_log(value)
            if masked is not value:
                setattr(obj, name, masked)


def _before_flush(session, flush_context, instances) -> None:
    objects = [*session.new, *session.dirty]
    if objects:
        _mask_stored_logs(objects)
        check_unique_pans(session, objects)


event.listen(Session, "before_flush", _before_flush)


# ---------------------------------------------------------------- masking

PAN_FIELD = re.compile(r"(^|_)pan(_?(no|number))?$", re.IGNORECASE)
ACCOUNT_FIELD = re.compile(r"^(bank_)?(account|acc|acct)(_?(no|num|number))?$", re.IGNORECASE)
PAN_IN_TEXT = re.compile(r"\b([A-Z]{5})([0-9]{4})([A-Z])\b")
# what mask_pan and mask_account give back: never a real PAN (no PAN has X as its fourth letter)
MASKED_PAN = re.compile(r"^\s*(X{5}[0-9]{4}X|X{10})\s*$", re.IGNORECASE)
MASKED_ACCOUNT = re.compile(r"^\s*[•*xX]")


def mask_pan(value: str | None) -> str | None:
    """ABCDE1234F → XXXXX1234X: enough to tell two people apart, not enough to use."""
    if not value:
        return value
    v = value.strip().upper()
    return f"XXXXX{v[5:9]}X" if len(v) == 10 else "XXXXXXXXXX"


def mask_account(value: Any) -> Any:
    """50100012345678 → •••• 5678. A value already masked is left alone."""
    if value is None or value == "":
        return value
    text = str(value).strip()
    if text.startswith(("•", "X", "x", "*")):
        return text
    return f"•••• {text[-4:]}" if len(text) > 4 else "••••"


def mask_text(text: str) -> str:
    return PAN_IN_TEXT.sub(lambda m: f"XXXXX{m.group(2)}X", text)


def mask_payload(value: Any, key: str | None = None, depth: int = 0) -> Any:
    """A copy of a JSON body with every PAN masked (fields named like a PAN, and PAN-shaped words in
    any text) and every account number cut to its last four."""
    if depth > 30:
        return value
    if isinstance(value, dict):
        return {k: mask_payload(v, str(k), depth + 1) for k, v in value.items()}
    if isinstance(value, list):
        return [mask_payload(v, key, depth + 1) for v in value]
    if key is not None and value is not None and not isinstance(value, bool):
        if PAN_FIELD.search(key) and isinstance(value, str):
            return mask_pan(value) if value.strip() else value
        if ACCOUNT_FIELD.search(key) and isinstance(value, (str, int)):
            return mask_account(value)
    if isinstance(value, str) and PAN_IN_TEXT.search(value):
        return mask_text(value)
    return value


def drop_masked(value: Any, depth: int = 0) -> tuple[Any, bool]:
    """A request body without the PAN and account number fields that still hold a mask: a form filled
    from a masked answer sends them back, and saving them would overwrite the real values. Returns
    (body, whether anything was dropped)."""
    if depth > 30:
        return value, False
    if isinstance(value, dict):
        out, dropped = {}, False
        for k, v in value.items():
            name = str(k)
            if isinstance(v, str) and ((PAN_FIELD.search(name) and MASKED_PAN.match(v))
                                       or (ACCOUNT_FIELD.search(name) and MASKED_ACCOUNT.match(v))):
                dropped = True
                continue
            out[k], d = drop_masked(v, depth + 1)
            dropped = dropped or d
        return out, dropped
    if isinstance(value, list):
        pairs = [drop_masked(v, depth + 1) for v in value]
        return [p[0] for p in pairs], any(p[1] for p in pairs)
    return value, False


def _field_kind(cell: Any) -> str | None:
    """'pan' or 'account' when a header cell names such a column ("PAN", "Guardian PAN", "Account no")."""
    if not isinstance(cell, str) or not cell.strip() or len(cell) > 40:
        return None
    name = re.sub(r"[^a-z0-9]+", "_", cell.strip().lower()).strip("_")
    if PAN_FIELD.search(name):
        return "pan"
    if ACCOUNT_FIELD.search(name):
        return "account"
    return None


def _mask_cell(cell: Any, kind: str | None) -> Any:
    if kind == "pan" and isinstance(cell, str) and cell.strip():
        return mask_pan(cell)
    if kind == "account" and isinstance(cell, (str, int)) and not isinstance(cell, bool) and str(cell).strip():
        return mask_account(cell)
    return mask_text(cell) if isinstance(cell, str) else cell


def _mask_rows(rows: Iterable[list]) -> list[list]:
    """Rows of a sheet with PANs masked everywhere and the columns under a PAN or account number
    header masked whole."""
    kinds: dict[int, str] = {}
    out = []
    for row in rows:
        out.append([_mask_cell(cell, kinds.get(i)) for i, cell in enumerate(row)])
        for i, cell in enumerate(row):
            kind = _field_kind(cell)
            if kind:
                kinds[i] = kind
    return out


def mask_csv(text: str) -> str:
    bom = "﻿" if text.startswith("﻿") else ""
    body = text[len(bom):]
    newline = "\r\n" if "\r\n" in body else "\n"
    try:
        rows = list(csv.reader(io.StringIO(body, newline="")))
    except csv.Error:
        return mask_text(text)
    buf = io.StringIO()
    csv.writer(buf, lineterminator=newline).writerows(_mask_rows(rows))
    out = buf.getvalue()
    if not body.endswith(("\n", "\r")) and out.endswith(newline):
        out = out[: -len(newline)]
    return bom + out


def mask_xlsx(data: bytes) -> bytes:
    from openpyxl import load_workbook

    wb = load_workbook(io.BytesIO(data))
    for ws in wb.worksheets:
        kinds: dict[int, str] = {}
        for row in ws.iter_rows():
            for i, cell in enumerate(row):
                masked = _mask_cell(cell.value, kinds.get(i))
                if masked != cell.value:
                    cell.value = masked
            for i, cell in enumerate(row):
                kind = _field_kind(cell.value)
                if kind:
                    kinds[i] = kind
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
NOT_IN_SUPPORT = ("This download can hold investors' PANs and account numbers, so it is not available through "
                  "support access. Ask the firm to download it.")


def _answer_kind(ctype: str, disposition: str) -> str:
    """How a support session's answer is handled: json | csv | text | xlsx (masked), refuse, or pass."""
    ctype = ctype.split(";")[0].strip().lower()
    if "json" in ctype:
        return "json"
    if ctype in ("text/csv", "text/tab-separated-values", "application/csv"):
        return "csv"
    if ctype.startswith("text/"):
        return "text"
    if ctype == XLSX:
        return "xlsx"
    if disposition or ctype in ("application/pdf", "application/zip", "application/x-zip-compressed",
                                "application/octet-stream", "application/vnd.ms-excel", "application/x-7z-compressed"):
        return "refuse"  # a file (a PDF, a zip, a scan): it cannot be masked
    return "pass"  # an icon or an empty answer


def mask_answer(kind: str, body: bytes) -> bytes:
    if kind == "json":
        try:
            return json.dumps(mask_payload(json.loads(body)), ensure_ascii=False, separators=(",", ":")).encode()
        except ValueError:
            return mask_text(body.decode("utf-8", "replace")).encode()
    if kind == "xlsx":
        return mask_xlsx(body)
    text = body.decode("utf-8")  # UnicodeDecodeError: refused by the caller
    return (mask_csv(text) if kind == "csv" else mask_text(text)).encode()


def _header(headers, name: bytes) -> str:
    return next((v.decode("latin-1") for k, v in headers if k.lower() == name), "")


SIGNED_QUERY = re.compile(r"[?&](x-amz-signature|x-amz-credential|signature|x-goog-signature)=", re.I)


def leaves_the_api(status: int, location: str) -> bool:
    """A redirect a support session must not follow: to another site (a storage bucket's presigned URL
    never passes back through here to be masked) or to any address that carries a storage signature."""
    if not 300 <= status < 400 or not location:
        return False
    where = location.strip().replace("\\", "/")
    off_site = bool(re.match(r"^[a-z][a-z0-9+.-]*:", where, re.I)) or where.startswith("//")
    return off_site or SIGNED_QUERY.search(where) is not None


class MaskPiiMiddleware:
    """Plain ASGI, for support sessions only (a platform person signed in as someone at the firm):
    - every answer under /api is sent with PANs and account numbers masked: JSON, CSV and other text,
      and spreadsheets cell by cell. A file that cannot be masked (a PDF, a zip, a stored scan) is
      refused with a 403, and so is a redirect to another site or to a signed storage address
      (`leaves_the_api`: a presigned URL would hand over the file unmasked);
    - a write's JSON body loses any PAN or account number field that still holds a mask, so a form
      filled from a masked answer never saves the mask over the real value.
    Everyone else's requests and answers pass through untouched and unbuffered. Install with `install(app)`."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not scope.get("path", "").startswith("/api") or not _is_support(scope):
            await self.app(scope, receive, send)
            return
        if scope.get("method") in ("POST", "PUT", "PATCH") and "json" in _header(scope.get("headers", []), b"content-type"):
            scope, receive = await _scrub_request(scope, receive)

        start: dict | None = None
        chunks: list[bytes] = []
        mode = "pass"

        async def refuse() -> None:
            body = json.dumps({"detail": NOT_IN_SUPPORT}).encode()
            await send({"type": "http.response.start", "status": 403,
                        "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]})
            await send({"type": "http.response.body", "body": body, "more_body": False})

        async def wrapped(message):
            nonlocal start, mode
            if message["type"] == "http.response.start":
                headers = message.get("headers", [])
                if leaves_the_api(message.get("status", 200), _header(headers, b"location")):
                    mode = "done"  # a redirect to a file the API cannot mask (the backstop to the routes' own check)
                    await refuse()
                    return
                mode = _answer_kind(_header(headers, b"content-type"), _header(headers, b"content-disposition"))
                if mode == "refuse" and not 200 <= message.get("status", 200) < 300:
                    mode = "pass"  # an error or a redirect, not the file
                if mode == "pass":
                    await send(message)
                elif mode == "refuse":
                    mode = "done"  # the file's body that follows is dropped
                    await refuse()
                else:
                    start = message
                return
            if message["type"] != "http.response.body" or mode == "pass":
                await send(message)
                return
            if mode == "done":
                return
            chunks.append(message.get("body", b""))
            if message.get("more_body"):
                return
            try:
                body = mask_answer(mode, b"".join(chunks))
            except Exception:  # an answer that cannot be masked is never sent unmasked
                log.warning("Support session answer could not be masked; refused", exc_info=True)
                mode = "done"
                await refuse()
                return
            mode = "done"
            headers = [(k, v) for k, v in start.get("headers", []) if k.lower() != b"content-length"]
            headers.append((b"content-length", str(len(body)).encode()))
            await send({**start, "headers": headers})
            await send({"type": "http.response.body", "body": body, "more_body": False})

        await self.app(scope, receive, wrapped)


async def _scrub_request(scope, receive):
    """The request body read whole, with masked PAN and account number fields taken out (drop_masked)."""
    chunks, more = [], True
    while more:
        message = await receive()
        if message["type"] != "http.request":  # the client went away
            async def replay_disconnect(message=message):
                return message
            return scope, replay_disconnect
        chunks.append(message.get("body", b""))
        more = message.get("more_body", False)
    body = b"".join(chunks)
    try:
        cleaned, dropped = drop_masked(json.loads(body))
    except ValueError:
        dropped = False
    if dropped:
        body = json.dumps(cleaned, ensure_ascii=False).encode()
        headers = [(k, v) for k, v in scope.get("headers", []) if k.lower() != b"content-length"]
        scope = {**scope, "headers": [*headers, (b"content-length", str(len(body)).encode())]}
    sent = False

    async def replay():
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        return await receive()

    return scope, replay


def _is_support(scope) -> bool:
    from starlette.requests import Request

    from .services import impersonation

    return impersonation.impersonator_of(Request(scope)) is not None  # a bad cookie reads as None


def install(app) -> None:
    app.add_middleware(MaskPiiMiddleware)
