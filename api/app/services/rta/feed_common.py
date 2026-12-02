"""What the investor master and SIP register importers share: reading cells from a table,
finding columns by their known headers, parsing dates and amounts, matching schemes,
and the result every import returns.

A table is anything with `.header` (column names) and `.rows`. A row may be a list of
cells in header order, a dict of header -> value, or an object with `.cells` (and
optionally `.line`). Cells may be text or values a DBF reader returns (date, Decimal,
int, None). `app.services.rta.readers.RawTable` fits, and so does a plain object.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy.exc import DataError, IntegrityError
from sqlalchemy.orm import Session

from ...models import Arn, Client, Folio, Scheme

RTAS = {"CAMS": "CAMS", "KFINTECH": "KFINTECH", "KFIN": "KFINTECH", "KARVY": "KFINTECH"}
PAN = re.compile(r"^[A-Z]{5}[0-9]{4}[A-Z]$")
# A whole report code: WBR9, WBR49, WBR49R, MFSD229. "MFSD2291" and "WBR1234" are not codes, and in
# "WBR49Report" the code is WBR49 (a trailing letter counts only when no other letter follows it).
LAYOUT = re.compile(r"(?<![A-Z0-9])(WBR[\s_]?\d{1,3}(?:[A-Z](?![A-Z]))?|MFSD[\s_]?\d{3})(?!\d)", re.IGNORECASE)
# The feed kinds `app.services.rta.detect` names, for a table that carries no report code.
KIND_LAYOUTS = {"cams_wbr9": "WBR9", "cams_wbr49": "WBR49", "kfin_master": "KFIN_MASTER", "kfin_sip": "KFIN_SIP"}
LAYOUT_ATTRS = ("layout", "report", "feed", "file_type", "kind", "code", "name", "source_name", "sheet")
Q2 = Decimal("0.01")
MAX_AMOUNT = Decimal("1e16")  # Numeric(18, 2) holds less than this
# Imports of one firm's master and SIP feeds run one at a time (two at once would both create
# the same PAN or registration number, and the later one would fail). First key of the lock.
LOCK_SPACE = 5105
ERROR_CAP = 500

DATE_FORMATS = ("%d-%b-%Y", "%d/%m/%Y", "%d-%m-%Y", "%Y-%m-%d", "%d-%b-%y", "%d/%m/%y", "%d %b %Y", "%Y%m%d",
                "%d-%B-%Y", "%d/%b/%Y", "%d.%m.%Y", "%Y/%m/%d", "%m/%d/%Y")


def norm(text: Any) -> str:
    """Header key: lower case letters and digits only ("Folio No." == "FOLIO_NO")."""
    return re.sub(r"[^a-z0-9]", "", str(text or "").lower())


def rta_code(rta: str) -> str:
    code = RTAS.get(re.sub(r"[^A-Z]", "", (rta or "").upper()))
    if code is None:
        raise ValueError(f"Unknown registrar {rta!r}: use CAMS or KFINTECH")
    return code


def layout_of(table: Any, given: str | None = None) -> str | None:
    """The feed's report code (WBR9, MFSD229 …) from the argument, then the table's own attributes,
    including a reader's `source_name` ("mailback.zip/MFSD244_1.dbf", last path part first) and
    `sheet`. Callers should pass `layout` when they know it. When no code is found anywhere, a
    detected feed kind (`cams_wbr49`, `kfin_sip` …) gives a generic one (WBR49, KFIN_SIP …)."""
    values = [given, *(getattr(table, a, None) for a in LAYOUT_ATTRS)]
    for value in values:
        if not isinstance(value, str):
            continue
        for part in reversed(re.split(r"[/\\]", value)):
            if m := LAYOUT.search(part):
                return re.sub(r"[\s_]+", "", m.group(1).upper())
    for value in values:
        if isinstance(value, str) and value.strip().lower() in KIND_LAYOUTS:
            return KIND_LAYOUTS[value.strip().lower()]
    return None


def words(text: str) -> str:
    """Lower-case words with single spaces and a space at each end, for whole-word matching."""
    return f" {re.sub(r'[^a-z0-9]+', ' ', str(text or '').lower()).strip()} "


def match_words(text: str, table) -> str | None:
    """The value of the first (value, phrases) entry with a phrase that starts a word of `text`."""
    padded = words(text)
    for value, keys in table:
        if any(f" {k}" in padded for k in keys):
            return value
    return None


def name_key(text: Any) -> str:
    """A person's name for comparing: case and spacing ignored."""
    return " ".join(cell_text(text).upper().split())


def cell_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, float):
        return repr(value).removesuffix(".0")
    if isinstance(value, bool):
        return "Y" if value else "N"
    return str(value).strip()


@dataclass
class Row:
    """One data row, its number for error messages, and its cells by normalised header."""

    number: int
    cells: dict[str, Any]


def rows_of(table: Any) -> list[Row]:
    """Row numbers are the table's own `line_numbers`/`row_numbers` when given, the row's `.line`
    when it has one, and otherwise the 1-based position among the data rows."""
    header = [norm(h) for h in (getattr(table, "header", None) or [])]
    numbers = getattr(table, "line_numbers", None) or getattr(table, "row_numbers", None)
    out = []
    for i, raw in enumerate(getattr(table, "rows", None) or []):
        number = numbers[i] if numbers and i < len(numbers) else getattr(raw, "line", None) or i + 1
        cells_raw = getattr(raw, "cells", raw)
        if isinstance(cells_raw, dict):
            cells = {norm(k): v for k, v in cells_raw.items()}
        else:
            cells = {h: v for h, v in zip(header, cells_raw, strict=False) if h}
        if any(cell_text(v) for v in cells.values()):
            out.append(Row(int(number), cells))
    return out


def alias_keys(alias: str) -> list[str]:
    """How an alias may appear: normalised, and for a DBF field name longer than 10 characters
    also cut to the 10 a DBF field can hold ("HOLDING_NATURE" arrives as "HOLDING_NA")."""
    keys = [norm(alias)]
    if " " not in alias and alias.upper() == alias and len(alias) > 10:
        keys.append(norm(alias[:10]))
    return keys


class Columns:
    """Picks, for each of our fields, the first alias the table actually has. Fields are served in
    the order the alias table lists them, and a column one field has taken is never given to
    another ("ACNO" as the folio is not also read as "AC_NO", the bank account)."""

    def __init__(self, aliases: dict[str, Sequence[str]], available: Iterable[str]):
        have = set(available)
        self.map: dict[str, str] = {}
        taken: set[str] = set()
        for name, names in aliases.items():
            for key in (k for alias in names for k in alias_keys(alias)):
                if key in have and key not in taken:
                    self.map[name] = key
                    taken.add(key)
                    break

    def __contains__(self, name: str) -> bool:
        return name in self.map

    def raw(self, row: Row, name: str) -> Any:
        key = self.map.get(name)
        return row.cells.get(key) if key else None

    def text(self, row: Row, name: str) -> str:
        return cell_text(self.raw(row, name))

    def date(self, row: Row, name: str) -> date | None:
        return parse_date(self.raw(row, name))

    def amount(self, row: Row, name: str) -> Decimal | None:
        return parse_amount(self.raw(row, name))


def header_keys(table: Any, rows: list[Row]) -> set[str]:
    keys = {norm(h) for h in (getattr(table, "header", None) or [])}
    for row in rows[:5]:
        keys |= set(row.cells)
    keys.discard("")
    return keys


def parse_date(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = cell_text(value).split("T")[0]
    if " " in text and ":" in text:
        text = text.rsplit(" ", 1)[0]
    if not text or set(text) <= {"0", "-", "/", " "}:
        return None
    for fmt in DATE_FORMATS:
        try:
            found = datetime.strptime(text, fmt).date()
        except ValueError:
            continue
        return found if 1900 <= found.year <= 2200 else None
    return None


def parse_amount(value: Any) -> Decimal | None:
    if isinstance(value, int | float) and not isinstance(value, bool):
        value = Decimal(str(value))
    if isinstance(value, Decimal):
        return value.quantize(Q2, ROUND_HALF_UP) if value.is_finite() and abs(value) < MAX_AMOUNT else None
    text = cell_text(value).replace(",", "").replace("₹", "").strip()
    if not text:
        return None
    try:
        found = Decimal(text.strip("()"))
    except InvalidOperation:
        return None
    if not found.is_finite() or abs(found) >= MAX_AMOUNT:
        return None
    return (-found if text.startswith("(") else found).quantize(Q2, ROUND_HALF_UP)


def clean_pan(value: Any) -> str:
    text = re.sub(r"\s", "", cell_text(value).upper())
    return text if PAN.match(text) else ""


def last4(account_no: Any) -> str:
    digits = re.sub(r"[^A-Za-z0-9]", "", cell_text(account_no))
    return digits[-4:].upper() if len(digits) >= 4 else ""


def short_ref(text: str, size: int) -> str:
    return text if len(text) <= size else f"{text[:size - 41]}:{hashlib.sha1(text.encode()).hexdigest()}"


# ---------------------------------------------------------------- result

@dataclass
class ImportResult:
    """created / updated / unchanged count rows; `errors` and `warnings` carry row numbers.
    `counts` holds extra tallies (clients_created, minors_created, events_created …)."""

    created: int = 0
    updated: int = 0
    unchanged: int = 0
    errors: list[dict] = field(default_factory=list)
    warnings: list[dict] = field(default_factory=list)
    counts: dict[str, int] = field(default_factory=dict)
    layout: str | None = None
    total: int = 0

    def error(self, row: int, message: str) -> None:
        if len(self.errors) < ERROR_CAP:
            self.errors.append({"row": row, "message": message})
        self.counts["errors_total"] = self.counts.get("errors_total", 0) + 1

    def warn(self, row: int, message: str) -> None:
        if len(self.warnings) < ERROR_CAP:
            self.warnings.append({"row": row, "message": message})

    def bump(self, name: str, by: int = 1) -> None:
        self.counts[name] = self.counts.get(name, 0) + by

    def as_dict(self) -> dict:
        return {"layout": self.layout, "total": self.total, "created": self.created, "updated": self.updated,
                "unchanged": self.unchanged, "errors": self.errors, "warnings": self.warnings, "counts": self.counts}


class RowError(Exception):
    """This row cannot be imported; the message says why."""


def lock_firm(db: Session, firm_id: int) -> None:
    """Hold the firm's import lock until the caller's transaction ends (Postgres only)."""
    if db.get_bind().dialect.name == "postgresql":
        db.execute(text("SELECT pg_advisory_xact_lock(:space, :firm)"), {"space": LOCK_SPACE, "firm": int(firm_id)})


def run_rows(db: Session, rows: list[Row], handle: Callable[[Row], str], result: ImportResult) -> None:
    """Each row in its own savepoint: a RowError, or a database refusal (a value too large for its
    column, a duplicate another import wrote at the same moment), is logged against the row and
    the rest still import."""
    for row in rows:
        result.total += 1
        try:
            with db.begin_nested():
                outcome = handle(row)
        except RowError as e:
            result.error(row.number, str(e))
            continue
        except DataError as e:
            result.error(row.number, f"a value on this row does not fit the database ({db_reason(e)})")
            continue
        except IntegrityError as e:
            result.error(row.number, f"this row clashes with a record saved at the same time; import the file again "
                                     f"({db_reason(e)})")
            continue
        setattr(result, outcome, getattr(result, outcome) + 1)


def db_reason(error: Exception) -> str:
    """The database's own one-line reason, without the SQL and parameters."""
    first = str(getattr(error, "orig", error)).strip().splitlines()
    return (first[0] if first else type(error).__name__)[:160]


# ---------------------------------------------------------------- schemes

@dataclass(frozen=True)
class SchemeKey:
    """What a feed row says about a scheme. The registrar's product code is the usual key."""

    rta: str
    product_code: str = ""
    isin: str = ""
    amfi_code: str = ""
    name: str = ""

    def __bool__(self) -> bool:
        return bool(self.product_code or self.isin or self.amfi_code or self.name)

    def describe(self) -> str:
        parts = [f"{k} {v}" for k, v in (("product code", self.product_code), ("ISIN", self.isin),
                                         ("AMFI code", self.amfi_code), ("name", self.name)) if v]
        return ", ".join(parts) or "no scheme code or name on the row"


# Returns a scheme id, a Scheme, or None when the key matches nothing (or more than one scheme).
ResolveScheme = Callable[[SchemeKey], "int | Scheme | None"]


def db_scheme_resolver(db: Session) -> ResolveScheme:
    """Fallback when no resolver is injected: ISIN, then AMFI code, then exact name, each only
    when it matches exactly one scheme. It cannot read registrar product codes; the scheme master
    package supplies a resolver that can."""
    cache: dict[SchemeKey, int | None] = {}

    def one(condition) -> int | None:
        found = list(db.scalars(select(Scheme.id).where(condition).limit(2)))
        return found[0] if len(found) == 1 else None

    def resolve(key: SchemeKey) -> int | None:
        if key not in cache:
            found = one(Scheme.isin == key.isin.upper()) if key.isin else None
            if found is None and key.amfi_code.isdigit():
                found = one(Scheme.amfi_code == int(key.amfi_code))
            if found is None and key.name:
                found = one(func.lower(Scheme.name) == key.name.lower())
            cache[key] = found
        return cache[key]

    return resolve


class Schemes:
    """Wraps the injected resolver: caches, and turns ids into Scheme rows (for the AMC)."""

    def __init__(self, db: Session, resolve: ResolveScheme | None):
        self.db, self.resolve, self.cache = db, resolve or db_scheme_resolver(db), {}

    def find(self, key: SchemeKey) -> Scheme | None:
        if not key:
            return None
        if key not in self.cache:
            found = self.resolve(key)
            if found is not None and not isinstance(found, Scheme):
                found = self.db.get(Scheme, int(getattr(found, "id", found)))
            self.cache[key] = found
        return self.cache[key]


# ---------------------------------------------------------------- firm lookups

class FirmLookups:
    """ARNs by broker code, clients by PAN, folios by number — all inside one firm."""

    def __init__(self, db: Session, firm_id: int):
        self.db, self.firm_id = db, firm_id
        arns = list(db.scalars(select(Arn).where(Arn.firm_id == firm_id).order_by(Arn.is_primary.desc(), Arn.id)))
        self.primary_arn = arns[0].id if arns else None
        self.arn_by_code = {self._code(a.code): a.id for a in arns}

    @staticmethod
    def _code(text: str) -> str:
        return re.sub(r"[^A-Z0-9]", "", text.upper()).removeprefix("ARN")

    def arn_for(self, broker: str) -> int | None:
        return self.arn_by_code.get(self._code(broker), self.primary_arn) if broker else self.primary_arn

    def client_by_pan(self, pan: str) -> Client | None:
        if not pan:
            return None
        return self.db.scalar(select(Client).where(Client.firm_id == self.firm_id, Client.pan == pan))

    def folios(self, folio_no: str, amc_id: int | None = None) -> list[Folio]:
        q = (select(Folio).join(Client, Client.id == Folio.client_id)
             .where(Client.firm_id == self.firm_id, Folio.folio_no == folio_no).order_by(Folio.id))
        if amc_id is not None:
            q = q.where(Folio.amc_id == amc_id)
        return list(self.db.scalars(q))
