"""Bulk client import from a CSV or Excel file, and the field rules every client form shares.

The office uploads a sheet, sees a preview (every row with what will happen to it), then uploads
the same sheet again to import. Nothing is written by the preview. A row is:

- "new"        it will be created
- "duplicate"  the firm already has a client with that PAN, or an earlier row in the file has it
- "erased"     that investor asked for their data to be erased (data_erasure.suppressed): never re-added
- "error"      something in the row cannot be read; the messages say what

Only "new" rows are created, in one transaction, after the plan limit is checked for all of them.
Columns are found by name (see ALIASES); others are listed as ignored. Families are matched by name
(case does not matter) or made; tags are the office's own (services/client_tags.py).

A family's head matters beyond the office: the head's investor login sees the whole family. So the
preview says, for each family the sheet adds to, whether it already exists, who leads it and whether
that person has a login (`Plan.families`), and an import never takes the lead from an existing head
unless the office asks for it (`replace_heads`).
"""

from __future__ import annotations

import csv
import io
import re
import zipfile
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Annotated, Any

from email_validator import EmailNotValidError, validate_email
from pydantic import AfterValidator, BaseModel, BeforeValidator, ConfigDict, ValidationError
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from ..crypto import lookup_hash
from ..model_parts.data_requests import ErasedSubject
from ..models import Arn, Client, Family, User
from . import access, client_tags
from .billing import limits
from .rta import investor_master

# ---------------------------------------------------------------- field rules (forms and imports)

PAN_RE = re.compile(r"^[A-Z]{5}[0-9]{4}[A-Z]$")
MOBILE_RE = re.compile(r"^\+?[0-9][0-9 -]{6,18}[0-9]$")
MOBILE_MAX = 20  # clients.mobile is String(20)
PINCODE_RE = re.compile(r"^[1-9][0-9]{5}$")
EMAIL_MAX = 200


def blank_none(v: Any) -> Any:
    if isinstance(v, str):
        v = v.strip()
        return v or None
    return v


def _pan(v: Any) -> Any:
    v = blank_none(v)
    if v is None:
        return None
    v = str(v).replace(" ", "").upper()
    if not PAN_RE.match(v) or v.startswith("XXXXX"):  # a masked PAN is never a real one
        raise ValueError("PAN must be 10 characters like ABCDE1234F")
    return v


def _email(v: Any) -> Any:
    v = blank_none(v)
    if v is None:
        return None
    v = str(v)
    if len(v) > EMAIL_MAX:
        raise ValueError(f"Email can be at most {EMAIL_MAX} characters")
    try:
        # test_environment: the ".test" addresses of the demo firm and the tests are allowed
        return validate_email(v, check_deliverability=False, test_environment=True).normalized
    except EmailNotValidError:
        raise ValueError("Email does not look like an email address") from None


def _mobile(v: Any) -> Any:
    v = blank_none(v)
    if v is None:
        return None
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    v = str(v).strip()
    if len(v) > MOBILE_MAX:
        raise ValueError(f"Mobile can be at most {MOBILE_MAX} characters")
    if not MOBILE_RE.match(v):
        raise ValueError("Mobile must be a phone number: 8 to 20 characters of digits, spaces or hyphens")
    return v


def _pincode(v: Any) -> Any:
    v = blank_none(v)
    if v is None:
        return None
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    v = str(v).strip()
    if not PINCODE_RE.match(v):
        raise ValueError("Pincode must be 6 digits")
    return v


KYC_ERROR = "KYC must be verified, pending, on hold or rejected"


def _kyc(v: Any) -> Any:
    """verified | pending | on_hold | rejected, read the way the registrar files are read."""
    v = blank_none(v)
    if v is None:
        return None
    out = investor_master.kyc_status(str(v))
    if out is None:
        raise ValueError(KYC_ERROR)
    return out


def _tax(v: Any) -> Any:
    """Individual, Minor, NRI, HUF … as the registrar reader names them, so the compliance checks
    (which look for "Minor") see the same words whichever way the client came in."""
    v = blank_none(v)
    if v is None:
        return None
    v = str(v)
    if len(v) > 60:
        raise ValueError("Tax status can be at most 60 characters")
    return investor_master.tax_status(v)


def _text(max_len: int, label: str):
    def check(v: Any) -> Any:
        v = blank_none(v)
        if v is None:
            return None
        v = str(v)
        if len(v) > max_len:
            raise ValueError(f"{label} can be at most {max_len} characters")
        return v
    return check


def _name(v: Any) -> Any:
    v = " ".join(str(v or "").split())
    if len(v) < 2:
        raise ValueError("Name needs at least 2 characters")
    if len(v) > 160:
        raise ValueError("Name can be at most 160 characters")
    return v


def _past_date(v: date | None) -> date | None:
    if v is not None and (v > date.today() or v.year < 1900):
        raise ValueError("Date must be in the past")
    return v


Pan = Annotated[str | None, BeforeValidator(_pan)]
Email = Annotated[str | None, BeforeValidator(_email)]
Mobile = Annotated[str | None, BeforeValidator(_mobile)]
Pincode = Annotated[str | None, BeforeValidator(_pincode)]
Name = Annotated[str, BeforeValidator(_name)]
Kyc = Annotated[str | None, BeforeValidator(_kyc)]
TaxStatus = Annotated[str | None, BeforeValidator(_tax)]
PastDate = Annotated[date | None, BeforeValidator(blank_none), AfterValidator(_past_date)]
AnyDate = Annotated[date | None, BeforeValidator(blank_none)]


def Text(max_len: int, label: str):  # reads like a type
    return Annotated[str | None, BeforeValidator(_text(max_len, label))]


class ClientFields(BaseModel):
    """Every client field the office can set, with its rules. The forms (routers/clients.py) and
    the import share these, so a sheet is held to the same rules as the Add client form."""

    model_config = ConfigDict(extra="ignore")

    pan: Pan = None
    email: Email = None
    mobile: Mobile = None
    dob: PastDate = None
    anniversary: AnyDate = None
    address: Text(500, "Address") = None
    city: Text(80, "City") = None
    state: Text(80, "State") = None
    pincode: Pincode = None
    occupation: Text(80, "Occupation") = None
    risk_profile: Text(30, "Risk profile") = None
    tax_status: TaxStatus = None
    kyc_status: Kyc = None
    notes: Text(4000, "Notes") = None


def plain_errors(e: ValidationError) -> list[str]:
    out = []
    for err in e.errors():
        msg = str(err.get("msg", "")).removeprefix("Value error, ")
        where = ".".join(str(x) for x in err.get("loc", ()))
        out.append(msg if msg and msg[0].isupper() and " " in msg else f"{where}: {msg}")
    return out


# ---------------------------------------------------------------- reading the file

MAX_BYTES = 5 * 1024 * 1024
MAX_ROWS = 5000
MAX_COLS = 60  # more columns than any client sheet has; a sheet claiming 16,384 is not read that wide
MAX_UNZIPPED = 50_000_000  # an XLSX's parts, unpacked, all together
MAX_ZIP_ENTRIES = 500
MAX_ZIP_RATIO = 100  # unpacked / packed size of one part …
ZIP_RATIO_FLOOR = 1_000_000  # … that unpacks to at least this much

ALIASES: dict[str, tuple[str, ...]] = {
    "name": ("name", "client name", "full name", "investor name", "client", "investor"),
    "pan": ("pan", "pan no", "pan number", "pan card", "it pan"),
    "email": ("email", "email id", "e mail", "email address", "mail"),
    "mobile": ("mobile", "mobile no", "mobile number", "phone", "phone no", "contact", "contact no", "cell"),
    "dob": ("dob", "date of birth", "birth date", "birthday"),
    "anniversary": ("anniversary", "anniversary date", "wedding anniversary"),
    "address": ("address", "address 1", "address line 1", "full address"),
    "city": ("city", "town"),
    "state": ("state",),
    "pincode": ("pincode", "pin", "pin code", "zip", "postal code"),
    "occupation": ("occupation", "profession"),
    "tax_status": ("tax status", "investor type"),
    "risk_profile": ("risk profile", "risk", "risk appetite"),
    "kyc_status": ("kyc", "kyc status"),
    "family": ("family", "family name", "group", "family group"),
    "family_head": ("family head", "head", "is head", "head of family"),
    "arn": ("arn", "arn code", "arn no"),
    "tags": ("tags", "tag", "labels", "segment"),
    "notes": ("notes", "remarks", "comments"),
}
TEMPLATE_HEADERS = ["Name", "PAN", "Email", "Mobile", "Date of birth", "City", "Address", "Pincode", "Occupation",
                    "Risk profile", "Family", "Family head", "Tags"]
LOOKUP = {alias: key for key, names in ALIASES.items() for alias in names}
YES = {"y", "yes", "true", "1", "head"}


class ImportFileError(ValueError):
    """The file as a whole cannot be read."""


def _header(h: Any) -> str:
    return " ".join(re.sub(r"[_\-.:/#*]+", " ", str(h or "")).lower().split())


def _cell(v: Any) -> Any:
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, float) and v.is_integer():
        return int(v)
    if isinstance(v, str):
        v = v.strip()
        return v or None
    return v


def read_table(data: bytes, filename: str) -> list[list[Any]]:
    """The sheet as rows of cells, header first."""
    if not data:
        raise ImportFileError("The file is empty")
    if len(data) > MAX_BYTES:
        raise ImportFileError(f"The file is larger than {MAX_BYTES // (1024 * 1024)} MB")
    name = (filename or "").lower()
    if name.endswith(".xlsx") or data[:2] == b"PK":
        return _read_xlsx(data)
    if name.endswith(".xls") or data[:8] == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
        return _read_xls(data)
    return _read_csv(data)


def _read_csv(data: bytes) -> list[list[Any]]:
    for encoding in ("utf-8-sig", "cp1252"):
        try:
            text = data.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    else:  # pragma: no cover - cp1252 decodes nearly anything
        raise ImportFileError("The file is not text we can read. Save it as CSV (UTF-8) or Excel.")
    if "\x00" in text:
        raise ImportFileError("The file is not text we can read. Save it as CSV (UTF-8) or Excel.")
    first = text.split("\n", 1)[0]
    delimiter = max((",", ";", "\t"), key=first.count)
    out = []
    for r in csv.reader(io.StringIO(text), delimiter=delimiter):
        out.append([_cell(c) for c in r[:MAX_COLS]])
        if len(out) > MAX_ROWS + 50:  # blank lines are dropped later; past this the file is too long anyway
            break
    return out


def _check_zip(data: bytes) -> None:
    """An XLSX is a zip: refuse one that unpacks to far more than any client sheet (a zip bomb)
    before openpyxl opens it, since it reads the shared strings part whole."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            infos = zf.infolist()
    except (zipfile.BadZipFile, zipfile.LargeZipFile, ValueError, EOFError, OSError):
        raise ImportFileError("The Excel file cannot be opened. Save it again as .xlsx or CSV.") from None
    if len(infos) > MAX_ZIP_ENTRIES:
        raise ImportFileError("The Excel file has too many parts to be a client sheet. Save it as CSV and import that.")
    total = 0
    for info in infos:
        total += info.file_size
        if info.file_size >= ZIP_RATIO_FLOOR and info.file_size > MAX_ZIP_RATIO * max(info.compress_size, 1):
            raise ImportFileError("The Excel file is packed too tightly to be a real sheet. Save it as CSV and import that.")
    if total > MAX_UNZIPPED:
        raise ImportFileError(f"The Excel file unpacks to more than {MAX_UNZIPPED // 1_000_000} MB. Save it as CSV and import that.")


def _read_xlsx(data: bytes) -> list[list[Any]]:
    from openpyxl import load_workbook

    _check_zip(data)
    try:
        wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception:  # noqa: BLE001 - any broken workbook
        raise ImportFileError("The Excel file cannot be opened. Save it again as .xlsx or CSV.") from None
    try:
        ws = wb.worksheets[0]
        out = []
        for r in ws.iter_rows(max_col=MAX_COLS, values_only=True):
            out.append([_cell(c) for c in r])
            if len(out) > MAX_ROWS + 1:
                break
        return out
    finally:
        wb.close()


def _read_xls(data: bytes) -> list[list[Any]]:
    import xlrd

    try:
        book = xlrd.open_workbook(file_contents=data)
    except Exception:  # noqa: BLE001 - any broken workbook
        raise ImportFileError("The Excel file cannot be opened. Save it again as .xlsx or CSV.") from None
    sheet = book.sheet_by_index(0)
    out = []
    for i in range(min(sheet.nrows, MAX_ROWS + 1)):
        row = []
        for cell in sheet.row_slice(i, 0, min(sheet.row_len(i), MAX_COLS)):
            if cell.ctype == xlrd.XL_CELL_DATE:
                row.append(xlrd.xldate.xldate_as_datetime(cell.value, book.datemode).date())
            else:
                row.append(_cell(cell.value))
        out.append(row)
    return out


DATE_FORMATS = ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%d.%m.%Y", "%d-%b-%Y", "%d %b %Y", "%d-%B-%Y", "%d %B %Y",
                "%d/%m/%y", "%d-%m-%y", "%Y/%m/%d")


def parse_date(v: Any) -> date | None:
    if v is None or v == "":
        return None
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    text = str(v).strip()
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    raise ValueError(f"Cannot read the date {text!r}; use DD-MM-YYYY")


# ---------------------------------------------------------------- the preview


@dataclass
class Row:
    row: int  # the line in the sheet, header is 1
    status: str = "new"  # new | duplicate | erased | error
    messages: list[str] = field(default_factory=list)
    values: dict[str, Any] = field(default_factory=dict)
    family: str | None = None
    family_head: bool = False
    tags: list[str] = field(default_factory=list)
    arn_id: int | None = None
    existing: dict | None = None  # the client this row duplicates
    family_exists: bool = False  # the family is one the firm already has
    leads: bool = False  # created as the family's head
    replaces_head: dict | None = None  # the existing head this row says it replaces: {id, name}

    def out(self) -> dict:
        v = self.values
        return {"row": self.row, "status": self.status, "messages": self.messages, "name": v.get("name"),
                "pan": v.get("pan"), "email": v.get("email"), "mobile": v.get("mobile"), "city": v.get("city"),
                "dob": v.get("dob").isoformat() if isinstance(v.get("dob"), date) else None,
                "family": self.family, "family_head": self.family_head, "family_exists": self.family_exists,
                "leads": self.leads, "replaces_head": self.replaces_head, "tags": self.tags, "existing": self.existing}


@dataclass
class FamilyPlan:
    """A family the sheet's new rows join or start, and what happens to its head."""

    name: str
    key: str  # the name lower-cased, as the rows are matched to it
    id: int | None = None  # the firm's existing family, or None when the import starts it
    head: dict | None = None  # the existing head: {id, name, has_login}
    new_members: int = 0
    new_head: str | None = None  # the sheet's row that will lead it (a new family, or a replaced head)
    head_change_skipped: bool = False  # the sheet names a head but the existing head stays

    def out(self) -> dict:
        return {"name": self.name, "id": self.id, "exists": self.id is not None, "head": self.head,
                "new_members": self.new_members, "new_head": self.new_head,
                "head_changes": bool(self.id is not None and self.head and self.new_head),
                "head_change_skipped": self.head_change_skipped}


@dataclass
class Plan:
    file_name: str
    columns: dict[str, str]  # field → the header it came from
    ignored: list[str]
    rows: list[Row]
    families: list[FamilyPlan] = field(default_factory=list)
    replace_heads: bool = False

    @property
    def counts(self) -> dict[str, int]:
        out = {"new": 0, "duplicate": 0, "erased": 0, "error": 0}
        for r in self.rows:
            out[r.status] += 1
        return out

    def out(self) -> dict:
        return {"file_name": self.file_name, "columns": self.columns, "ignored_columns": self.ignored,
                "total": len(self.rows), "counts": self.counts, "replace_heads": self.replace_heads,
                "families": [f.out() for f in self.families], "rows": [r.out() for r in self.rows]}


def _map_headers(header: list[Any]) -> tuple[dict[int, str], dict[str, str], list[str]]:
    by_index: dict[int, str] = {}
    found: dict[str, str] = {}
    ignored: list[str] = []
    for i, h in enumerate(header):
        key = LOOKUP.get(_header(h))
        if key and key not in found:
            by_index[i] = key
            found[key] = str(h).strip()
        elif str(h or "").strip():
            ignored.append(str(h).strip())
    return by_index, found, ignored


def preview(db: Session, firm_id: int, data: bytes, filename: str, replace_heads: bool = False) -> Plan:
    """Read the sheet and say what would happen to each row. Writes nothing. With `replace_heads`,
    a row marked "Family head" takes the lead from a family's existing head; without it the
    existing head stays and the row joins as a member."""
    table = read_table(data, filename)
    while table and not any(c not in (None, "") for c in table[0]):
        table.pop(0)  # blank lines above the header
    if not table:
        raise ImportFileError("The file has no rows")
    by_index, found, ignored = _map_headers(table[0])
    if "name" not in found:
        raise ImportFileError("No Name column. The first row must name the columns, such as Name, PAN, Email, Mobile.")
    body = [(n, r) for n, r in enumerate(table[1:], start=2) if any(c not in (None, "") for c in r)]
    if not body:
        raise ImportFileError("The file has a header but no clients")
    if len(body) > MAX_ROWS:
        raise ImportFileError(f"At most {MAX_ROWS} clients in one file. Split it and import each part.")

    arns = {a.code.strip().upper(): a.id for a in db.scalars(select(Arn).where(Arn.firm_id == firm_id))}
    rows: list[Row] = []
    for line, cells in body:
        raw = {key: cells[i] if i < len(cells) else None for i, key in by_index.items()}
        rows.append(_read_row(line, raw, arns))

    # duplicates: against the firm's clients, then earlier rows of the file
    pans = {r.values["pan"] for r in rows if r.values.get("pan")}
    existing = {}
    # The whole firm is searched, also for an RM or sub-broker who sees only their own clients (else
    # the import would add a second client with the same PAN); one outside their list is not named.
    visible = _visible_ids(db)
    if pans:
        with access.unscoped(db):
            existing = {pan: (cid, name) for cid, name, pan in db.execute(
                select(Client.id, Client.name, Client.pan).where(Client.firm_id == firm_id, Client.pan.in_(pans)))}
    first_seen: dict[str, int] = {}
    for r in rows:
        pan = r.values.get("pan")
        if r.status == "error" or not pan:
            continue
        if pan in existing:
            cid, name = existing[pan]
            if visible is None or cid in visible:
                r.status, r.existing = "duplicate", {"id": cid, "name": name}
                r.messages.append(f"PAN {pan} is already {name}'s")
            else:
                r.status, r.existing = "duplicate", None
                r.messages.append(f"PAN {pan} belongs to a client outside your list")
        elif pan in first_seen:
            r.status = "duplicate"
            r.messages.append(f"Same PAN as row {first_seen[pan]}")
        else:
            first_seen[pan] = r.row
    _same_person_without_pan(db, firm_id, rows)

    # an investor who asked to be erased is never added back by an import
    erased = _erased(db, firm_id, [r for r in rows if r.status == "new"])
    for r in rows:
        if r.status != "new":
            continue
        if r.row in erased:
            r.status = "erased"
            r.messages.append("This investor's data was erased at their request, so they are not added again")
        elif not r.values.get("pan"):
            r.messages.append("No PAN, so duplicates were checked by name with email, mobile or date of birth")
    plan = Plan(file_name=filename or "upload", columns=found, ignored=ignored, rows=rows, replace_heads=replace_heads)
    _plan_families(db, firm_id, plan)
    return plan


def _visible_ids(db: Session) -> set[int] | None:
    """The clients the caller of this request may see (access.scope_session), None for the whole firm."""
    v = access.current_limit(db)
    return None if v is None else set(v.client_ids)


def _erased(db: Session, firm_id: int, rows: list[Row]) -> set[int]:
    """The rows whose PAN or email matches an erased investor (data_erasure.suppressed, for every row
    in one query). Any match, with or without a kept anonymised record, keeps the row out."""
    by_code: dict[tuple[str, str], list[int]] = {}
    for r in rows:
        pan, email = r.values.get("pan"), r.values.get("email")
        if pan and pan.strip():
            by_code.setdefault(("pan", lookup_hash(pan.strip())), []).append(r.row)
        if email and email.strip():
            by_code.setdefault(("email", lookup_hash(email.strip())), []).append(r.row)
    if not by_code:
        return set()
    out: set[int] = set()
    codes = list({code for _, code in by_code})
    for i in range(0, len(codes), 1000):
        for kind, code in db.execute(select(ErasedSubject.kind, ErasedSubject.lookup).where(
                ErasedSubject.firm_id == firm_id, ErasedSubject.kind.in_(("pan", "email")),
                ErasedSubject.lookup.in_(codes[i:i + 1000]))):
            out.update(by_code.get((kind, code), ()))
    return out


def _plan_families(db: Session, firm_id: int, plan: Plan) -> None:
    """Which families the new rows join or start, and who leads each. An existing head keeps the
    lead unless `plan.replace_heads`; in a family the sheet starts, the first row marked head leads,
    otherwise its first row does."""
    new = [r for r in plan.rows if r.status == "new" and r.family]
    if not new:
        return
    names = {r.family.lower() for r in new}
    existing: dict[str, Family] = {}
    for fam in db.scalars(select(Family).where(Family.firm_id == firm_id, func.lower(Family.name).in_(names))
                          .order_by(Family.id)):
        existing.setdefault(fam.name.lower(), fam)
    heads: dict[int, tuple[int, str]] = {}
    if existing:
        for cid, name, fid in db.execute(select(Client.id, Client.name, Client.family_id).where(
                Client.family_id.in_([f.id for f in existing.values()]), Client.is_family_head.is_(True))
                .order_by(Client.id)):
            heads.setdefault(fid, (cid, name))
    logins = set(db.scalars(select(User.client_id).where(
        User.client_id.in_([cid for cid, _ in heads.values()]), User.is_active.is_(True)))) if heads else set()

    marked = {r.family.lower() for r in new if r.family_head}  # a row marked head leads, not the first row
    plans: dict[str, FamilyPlan] = {}
    for r in new:
        key = r.family.lower()
        fam = existing.get(key)
        fp = plans.get(key)
        if fp is None:
            fp = plans[key] = FamilyPlan(name=fam.name if fam else r.family, key=key, id=fam.id if fam else None)
            if fam and fam.id in heads:
                hid, hname = heads[fam.id]
                fp.head = {"id": hid, "name": hname, "has_login": hid in logins}
        fp.new_members += 1
        r.family_exists = fam is not None
        if r.family_head and fp.head and not fp.new_head:
            r.replaces_head = {"id": fp.head["id"], "name": fp.head["name"]}
            if plan.replace_heads:
                r.leads, fp.new_head = True, r.values.get("name")
                r.messages.append(f"Becomes head of {fp.name} in place of {fp.head['name']}"
                                  + (", whose investor login stops showing the family" if fp.head["has_login"] else ""))
            else:
                fp.head_change_skipped = True
                r.messages.append(f"{fp.head['name']} already leads {fp.name}, so this client joins as a member. "
                                  "Choose to let the sheet change family heads to make them head.")
        elif r.family_head and fp.new_head:
            r.messages.append(f"{fp.new_head} is already head of {fp.name} in this sheet, so this client joins as a member")
        elif r.family_head or (not fp.head and not fp.new_head and key not in marked):
            r.leads, fp.new_head = True, r.values.get("name")
    plan.families = sorted(plans.values(), key=lambda f: (f.id is None, f.name.lower()))


def _digits(v: str | None) -> str:
    return re.sub(r"\D", "", v or "")[-10:]


def _keys(name: str | None, email: str | None, mobile: str | None, dob: date | None) -> set[tuple]:
    """Ways to recognise a person without a PAN: the same name with the same email, mobile or birth date."""
    n = " ".join((name or "").lower().split())
    keys = set()
    if n and email:
        keys.add((n, "email", email.lower()))
    if n and _digits(mobile):
        keys.add((n, "mobile", _digits(mobile)))
    if n and dob:
        keys.add((n, "dob", dob))
    return keys


def _same_person_without_pan(db: Session, firm_id: int, rows: list[Row]) -> None:
    """A row without a PAN that names someone the firm (or an earlier row) already has is a duplicate."""
    todo = [r for r in rows if r.status == "new" and not r.values.get("pan")]
    if not todo:
        return
    names = {" ".join(r.values["name"].lower().split()) for r in todo if r.values.get("name")}
    known: dict[tuple, tuple[int, str]] = {}
    visible = _visible_ids(db)
    with access.unscoped(db):  # the whole firm, like the PAN check
        found = db.execute(select(Client.id, Client.name, Client.email, Client.mobile, Client.dob)
                           .where(Client.firm_id == firm_id, func.lower(Client.name).in_(names))).all()
    for cid, name, email, mobile, dob in found:
        for k in _keys(name, email, mobile, dob):
            known.setdefault(k, (cid, name))
    seen: dict[tuple, int] = {}
    for r in rows:
        if r.status == "error":
            continue
        v = r.values
        keys = _keys(v.get("name"), v.get("email"), v.get("mobile"), v.get("dob"))
        if r.status == "new" and not v.get("pan"):
            hit = next((known[k] for k in keys if k in known), None)
            row_hit = next((seen[k] for k in keys if k in seen), None)
            if hit and visible is not None and hit[0] not in visible:
                r.status, r.existing = "duplicate", None
                r.messages.append("No PAN, but a client outside your list has the same name and contact details")
            elif hit:
                r.status, r.existing = "duplicate", {"id": hit[0], "name": hit[1]}
                r.messages.append(f"No PAN, but {hit[1]} has the same name and contact details")
            elif row_hit:
                r.status = "duplicate"
                r.messages.append(f"Same person as row {row_hit}")
        for k in keys:
            seen.setdefault(k, r.row)


def _read_row(line: int, raw: dict[str, Any], arns: dict[str, int]) -> Row:
    r = Row(row=line)
    errors: list[str] = []
    values: dict[str, Any] = {}
    try:
        values["name"] = _name(raw.get("name"))
    except ValueError as e:
        values["name"] = blank_none(str(raw.get("name") or ""))
        errors.append(str(e))
    fields = {k: raw.get(k) for k in ("pan", "email", "mobile", "address", "city", "state", "pincode", "occupation",
                                      "risk_profile", "tax_status", "kyc_status", "notes")}
    for key in ("dob", "anniversary"):
        try:
            fields[key] = parse_date(raw.get(key))
        except ValueError as e:
            errors.append(f"{'Date of birth' if key == 'dob' else 'Anniversary'}: {e}")
    try:
        checked = ClientFields.model_validate({k: v for k, v in fields.items()})
        values.update(checked.model_dump())
    except ValidationError as e:
        errors.extend(plain_errors(e))
        # keep what can be shown in the preview
        values.update({k: blank_none(str(v)) if v is not None and not isinstance(v, date) else v
                       for k, v in fields.items() if k in ("pan", "email", "mobile", "city", "dob")})
    family = blank_none(str(raw.get("family"))) if raw.get("family") is not None else None
    if family and len(family) > 160:
        errors.append("Family name can be at most 160 characters")
    r.family = " ".join(family.split()) if family else None
    r.family_head = str(raw.get("family_head") or "").strip().lower() in YES
    if r.family_head and not r.family:
        errors.append("Family head is set but no family is named")
    tags_raw = raw.get("tags")
    if tags_raw is not None:
        try:
            r.tags = client_tags.clean_many(t for t in re.split(r"[;,|]", str(tags_raw)) if t.strip())
        except client_tags.TagError as e:
            errors.append(str(e))
        if len(r.tags) > client_tags.MAX_PER_CLIENT:
            errors.append(f"At most {client_tags.MAX_PER_CLIENT} tags")
    arn = raw.get("arn")
    if arn is not None and str(arn).strip():
        code = str(arn).strip().upper()
        r.arn_id = arns.get(code) or arns.get(code if code.startswith("ARN-") else f"ARN-{code}")
        if r.arn_id is None:
            errors.append(f"ARN {arn} is not one of the firm's")
    r.values = values
    if errors:
        r.status, r.messages = "error", errors
    return r


# ---------------------------------------------------------------- the import


COMMIT_BATCH = 500


def commit(db: Session, firm_id: int, plan: Plan) -> dict:
    """Create the plan's "new" rows, with the family leads the preview worked out (an existing head
    is replaced only when the plan says so). The caller commits."""
    new = [r for r in plan.rows if r.status == "new"]
    limits.check_limit(db, firm_id, "clients", adding=len(new))
    primary = db.scalar(select(Arn.id).where(Arn.firm_id == firm_id).order_by(Arn.is_primary.desc(), Arn.id).limit(1))

    families: dict[str, Family] = {}  # the rows' family key → the family
    ids = {fp.id: fp.key for fp in plan.families if fp.id is not None}
    if ids:
        for fam in db.scalars(select(Family).where(Family.firm_id == firm_id, Family.id.in_(ids))):
            families[ids[fam.id]] = fam
    made: list[Family] = []
    for fp in plan.families:
        if fp.key not in families:
            fam = Family(firm_id=firm_id, name=fp.name)
            families[fp.key] = fam
            made.append(fam)
    if made:
        db.add_all(made)
        db.flush()
    replaced = [families[r.family.lower()].id for r in new if r.leads and r.replaces_head]
    if replaced:
        db.execute(update(Client).where(Client.firm_id == firm_id, Client.family_id.in_(replaced),
                                        Client.is_family_head.is_(True)).values(is_family_head=False))

    created: list[tuple[Client, list[str]]] = []
    for r in new:
        family = families[r.family.lower()] if r.family else None
        v = r.values
        created.append((Client(
            firm_id=firm_id, name=v["name"], pan=v.get("pan"), email=v.get("email"), mobile=v.get("mobile"),
            dob=v.get("dob"), anniversary=v.get("anniversary"), address=v.get("address"), city=v.get("city"),
            state=v.get("state"), pincode=v.get("pincode"), occupation=v.get("occupation"),
            risk_profile=v.get("risk_profile"), notes=v.get("notes"), tax_status=v.get("tax_status") or "Individual",
            kyc_status=v.get("kyc_status") or "pending", family_id=family.id if family else None,
            is_family_head=bool(family and r.leads), arn_id=r.arn_id or primary,
        ), r.tags))
    for i in range(0, len(created), COMMIT_BATCH):
        db.add_all([c for c, _ in created[i:i + COMMIT_BATCH]])
        db.flush()

    by_tags: dict[tuple[str, ...], list[int]] = {}
    for client, tags in created:
        if tags:
            by_tags.setdefault(tuple(tags), []).append(client.id)
    spelling = client_tags.firm_spelling(db, firm_id) if by_tags else {}
    for tags, client_ids in by_tags.items():
        client_tags.add(db, firm_id, client_ids, list(tags), spelling)
    return {"created": len(created), "client_ids": [c.id for c, _ in created], "families_created": len(made),
            "heads_changed": len(replaced), "skipped": {k: n for k, n in plan.counts.items() if k != "new"},
            "counts": plan.counts, "rows": [r.out() for r in plan.rows if r.status != "new"]}


REPORT_COLUMNS = [("row", "Row"), ("status", "Result"), ("name", "Name"), ("pan", "PAN"), ("email", "Email"),
                  ("mobile", "Mobile"), ("messages", "What to fix")]


def report_csv(plan: Plan) -> str:
    """The rows that will not be (or were not) imported, with why, for the office to fix."""
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow([label for _, label in REPORT_COLUMNS])
    for r in plan.rows:
        if r.status == "new":
            continue
        out = r.out()
        cells = []
        for key, _ in REPORT_COLUMNS:
            v = out.get(key)
            v = "; ".join(v) if isinstance(v, list) else ("" if v is None else str(v))
            cells.append("'" + v if v[:1] in ("=", "+", "-", "@") else v)
        w.writerow(cells)
    return buf.getvalue()


def template_csv() -> str:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(TEMPLATE_HEADERS)
    w.writerow(["Asha Mehta", "ABCDE1234F", "asha@example.com", "9800000001", "14-08-1978", "Surat", "12 Ring Road",
                "395001", "Doctor", "Moderate", "Mehta family", "Yes", "HNI; Retired soon"])
    return buf.getvalue()
