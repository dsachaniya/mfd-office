"""Fund research data: fact-sheet figures (TER, AUM and the rest), holdings files, overlap,
category figures and NAV history requests.

Sources, and how sure we are of each:

- TER and AUM come from AMFI's public disclosures. AMFI shows TER per AMC and month on its
  website and offers each table as an Excel download; scheme-wise average AUM is published
  every quarter as an Excel file (amounts in ₹ lakh, rows keyed by AMFI code). There is no
  documented machine-readable feed, so the readers here take the downloaded file (CSV, XLS or
  XLSX) and find their columns by header words. They were written from the published column
  names and tested on files made to match them, not yet on every real download. An office can
  also type the figures in by hand. The scheduled loader runs only when
  RESEARCH_FACTS_SOURCE says so: "amfi" downloads RESEARCH_TER_URL / RESEARCH_AUM_URL
  (LIVE, UNVERIFIED: off by default), "sample" writes clearly marked sample figures for the
  schemes we hold NAVs for (for a demo), and "off" (the default) does nothing.
- Holdings: a firm's own CSV (name, sector, weight % and, optionally, ISIN), or an AMC's
  monthly portfolio disclosure (XLS / XLSX, one sheet per scheme). The portfolio reader finds
  the instrument, ISIN, industry and "% to net assets" columns by header words, so it reads
  the common layout the large AMCs share; it has been tested on files made to that layout.
- Category figures are worked out here from NAVs we hold, over growth options of the same
  sub-category and plan.
- NAV history is downloaded only by the throttled `research.history` job; a page view asks for
  it and returns at once.
"""

from __future__ import annotations

import csv
import io
import logging
import re
import time
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation

from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import exists, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from ..model_parts.factsheet import CategoryStats, FactLoad, HoldingIsin, HoldingSource, NavHistoryRequest, SchemeFacts
from ..models import NavHistory, Scheme, SchemeHolding
from . import amfi
from . import returns as ret
from .scheme_match import name_index, normalise_name

log = logging.getLogger(__name__)


class ResearchSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", env_prefix="RESEARCH_")

    risk_free_pct: float = 6.5  # RESEARCH_RISK_FREE_PCT: yearly rate for Sharpe and Sortino
    facts_source: str = "off"  # RESEARCH_FACTS_SOURCE: off | sample | amfi (live, unverified)
    ter_url: str = ""  # RESEARCH_TER_URL: a TER table download (CSV/XLS/XLSX) when facts_source=amfi
    aum_url: str = ""  # RESEARCH_AUM_URL: a scheme-wise average AUM download when facts_source=amfi
    history_batch: int = 100  # RESEARCH_HISTORY_BATCH: NAV histories one research.history job downloads at most
    history_retry_minutes: int = 10  # RESEARCH_HISTORY_RETRY_MINUTES: wait before a failed download is asked for again
    history_years: int = 10  # RESEARCH_HISTORY_YEARS: how far back a requested history goes


research_settings = ResearchSettings()

HISTORY_KIND = "research.history"
HISTORY_DEDUPE = "research-history"  # page views and the schedule queue under this key
HISTORY_NEXT = "research-history-next"  # a job that ran out of batch queues its follow-up under the other key
FOLLOW_UP_SECONDS = 5
MAX_FILE = 10_000_000
MAX_ROWS = 60_000  # rows read from each sheet
MAX_COLS = 64  # cells further right are ignored (AMFI and AMC tables use about 15)
MAX_CELLS = 5_000_000  # filled cells kept, every sheet together
MAX_SHEETS = 300  # the largest AMC portfolio files have a sheet for each of ~150 schemes
MAX_UNZIPPED = 100_000_000  # an XLSX's parts, unpacked, all together
MAX_ZIP_ENTRIES = 2000
MAX_ZIP_RATIO = 200  # unpacked / packed size of one part …
ZIP_RATIO_FLOOR = 1_000_000  # … that unpacks to at least this much (as the RTA reader)
MAX_HOLDINGS = 1000
ISIN = re.compile(r"^[A-Z]{2}[A-Z0-9]{9}[0-9]$")

# the clock and the pause between downloads, replaced in tests
_sleep = time.sleep


class FileError(ValueError):
    """A file we cannot read; the message is shown as it is."""


# ---------------------------------------------------------------- reading files

Sheet = tuple[str, list[list]]


def read_sheets(file_name: str | None, raw: bytes) -> list[Sheet]:
    """Every sheet of a CSV, XLS or XLSX file as rows of cell values. The kind is told by the
    file's first bytes, not its name."""
    if len(raw) > MAX_FILE:
        raise FileError("The file is too large (10 MB at most)")
    if not raw.strip():
        raise FileError("The file is empty")
    if raw[:4] == b"PK\x03\x04":
        return _read_xlsx(raw)
    if raw[:8] == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
        return _read_xls(raw)
    head = raw[:512].lstrip().lower()
    if head.startswith((b"<html", b"<!doctype", b"<table", b"<?xml")):
        raise FileError("This file is a web page saved as Excel. Open it in Excel and save it as .xlsx, then upload that.")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("latin-1")
    rows = [row for row in csv.reader(io.StringIO(text))][:MAX_ROWS]
    return [((file_name or "CSV").rsplit("/", 1)[-1], rows)]


def _blank(value) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


class _Budget:
    """Counts the cells kept across every sheet of one file, and trims each row."""

    def __init__(self) -> None:
        self.cells = 0

    def keep(self, row) -> list | None:
        """The row without its empty cells on the right, or None when it is empty."""
        if not any(row) and (row.count(None) == len(row) or all(_blank(c) for c in row)):
            return None  # the gap rows openpyxl fills in are tuples of None: checked at C speed
        cells = list(row[:MAX_COLS])
        while cells and _blank(cells[-1]):
            cells.pop()
        if not cells:
            return None
        self.cells += len(cells)
        if self.cells > MAX_CELLS:
            raise FileError("The file has too many filled cells to be a fact sheet or portfolio file")
        return cells


def _check_zip(raw: bytes) -> None:
    """An XLSX is a zip: refuse one that unpacks to far more than any real workbook (a zip
    bomb) before openpyxl opens it. zipfile never unpacks more than an entry declares."""
    import zipfile

    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as zf:
            infos = zf.infolist()
    except (zipfile.BadZipFile, zipfile.LargeZipFile, ValueError, EOFError, OSError):
        raise FileError("The Excel file could not be opened. Save it again as .xlsx and retry.") from None
    if len(infos) > MAX_ZIP_ENTRIES:
        raise FileError("The Excel file has too many parts to be a fact sheet or portfolio file")
    total = 0
    for info in infos:
        total += info.file_size
        if info.file_size >= ZIP_RATIO_FLOOR and info.file_size > MAX_ZIP_RATIO * max(info.compress_size, 1):
            raise FileError("The Excel file is packed too tightly to be a real workbook")
    if total > MAX_UNZIPPED:
        raise FileError(f"The Excel file unpacks to more than {MAX_UNZIPPED // 1_000_000} MB")


def _read_xlsx(raw: bytes) -> list[Sheet]:
    import openpyxl

    _check_zip(raw)
    try:
        book = openpyxl.load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
    except Exception:  # noqa: BLE001 - any broken workbook is the same to the reader
        raise FileError("The Excel file could not be opened. Save it again as .xlsx and retry.") from None
    out = []
    budget = _Budget()
    try:
        if len(book.worksheets) > MAX_SHEETS:
            raise FileError(f"The file has more than {MAX_SHEETS} sheets")
        for ws in book.worksheets:
            # The workbook's own <dimension> is not trusted: read-only openpyxl pads every row
            # (gap rows too) out to it, so a tiny file declaring A1:XFD60000 would be billions
            # of cells. Without it rows are only as wide as their cells; MAX_COLS caps that.
            ws.reset_dimensions()
            rows = []
            for i, row in enumerate(ws.iter_rows(max_row=MAX_ROWS, max_col=MAX_COLS, values_only=True)):
                if i >= MAX_ROWS:
                    break
                kept = budget.keep(row)
                if kept is not None:
                    rows.append(kept)
            out.append((ws.title, rows))
    except FileError:
        raise
    except Exception:  # noqa: BLE001 - a sheet broken inside is the same to the reader
        raise FileError("The Excel file could not be opened. Save it again as .xlsx and retry.") from None
    finally:
        book.close()
    return out


def _read_xls(raw: bytes) -> list[Sheet]:
    import xlrd

    try:
        # ragged rows: a row is only as long as its last cell, never padded to the sheet's width
        book = xlrd.open_workbook(file_contents=raw, ragged_rows=True)
    except Exception:  # noqa: BLE001
        raise FileError("The Excel file could not be opened. Save it again as .xlsx and retry.") from None
    if book.nsheets > MAX_SHEETS:
        raise FileError(f"The file has more than {MAX_SHEETS} sheets")
    out = []
    budget = _Budget()
    for sh in book.sheets():
        rows = []
        for i in range(min(sh.nrows, MAX_ROWS)):
            cells = []
            for c in sh.row_slice(i, 0, min(sh.row_len(i), MAX_COLS)):
                if c.ctype == xlrd.XL_CELL_DATE:
                    try:
                        cells.append(xlrd.xldate.xldate_as_datetime(c.value, book.datemode))
                    except Exception:  # noqa: BLE001
                        cells.append(c.value)
                else:
                    cells.append(c.value)
            kept = budget.keep(cells)
            if kept is not None:
                rows.append(kept)
        out.append((sh.name, rows))
    return out


def text_of(value) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return " ".join(str(value).split())


def number_of(value) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float, Decimal)):
        return float(value)
    text = str(value).strip().replace(",", "").replace("₹", "").rstrip("%").strip()
    if text in ("", "-", "–", "NA", "N.A.", "na", "nil", "Nil"):
        return None
    if text.startswith("(") and text.endswith(")"):
        text = "-" + text[1:-1]
    try:
        out = float(text)
    except ValueError:
        return None
    return out if out == out and abs(out) != float("inf") else None


def find_header(rows: list[list], tests: dict, required: list[tuple[str, ...]], scan: int = 40) -> tuple[int, dict[str, int]] | None:
    """The first row (within `scan`) where every group in `required` has at least one field
    found. Returns its index and {field: column}; each field takes the first column it fits."""
    for i, row in enumerate(rows[:scan]):
        cells = [text_of(c).lower() for c in row]
        cols: dict[str, int] = {}
        for name, test in tests.items():
            for j, t in enumerate(cells):
                if t and j not in cols.values() and test(t):
                    cols[name] = j
                    break
        if all(any(f in cols for f in group) for group in required):
            return i, cols
    return None


MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], start=1)}
_DATE_PATTERNS = [
    (re.compile(r"(\d{1,2})[\s\-./]+([a-z]{3,9})[\s\-.,/]+(\d{4})"), ("d", "m", "y")),
    (re.compile(r"([a-z]{3,9})\s+(\d{1,2}),?\s+(\d{4})"), ("m", "d", "y")),
    (re.compile(r"(\d{1,2})[./-](\d{1,2})[./-](\d{4})"), ("d", "n", "y")),
]


def find_date(rows: list[list]) -> date | None:
    """A date stated in the title rows: a date cell, or text such as "as on 31 October 2026",
    "October 31, 2026", "31-Oct-2026" or "31/10/2026"."""
    for row in rows:
        for cell in row:
            if isinstance(cell, datetime):
                return cell.date()
            if isinstance(cell, date):
                return cell
            text = text_of(cell).lower()
            if not text or not re.search(r"\d{4}", text):
                continue
            for pattern, order in _DATE_PATTERNS:
                for m in pattern.finditer(text):
                    parts = dict(zip(order, m.groups(), strict=True))
                    try:
                        month = int(parts["n"]) if "n" in parts else MONTHS.get(parts["m"][:3])
                        if not month:
                            continue
                        return date(int(parts["y"]), month, int(parts["d"]))
                    except (ValueError, KeyError):
                        continue
    return None


_PERIOD = re.compile(r"\b([a-z]{3,9})[a-z]*\.?\s*,?\s*(\d{4})?\s*(?:-|–|to)\s*([a-z]{3,9})\.?\s*,?\s*(\d{4})\b")


def find_period(rows: list[list]) -> str | None:
    """A quarter stated in the title rows, as "Jul - Sep 2026"."""
    for row in rows:
        for cell in row:
            text = text_of(cell).lower()
            for m in _PERIOD.finditer(text):
                a, _, b, year = m.groups()
                if a[:3] in MONTHS and b[:3] in MONTHS:
                    return f"{a[:3].title()} - {b[:3].title()} {year}"
    return None


# ---------------------------------------------------------------- TER and AUM files

@dataclass
class FactRow:
    name: str | None
    code: int | None
    plan: str | None  # Regular | Direct | None (every plan)
    value: float
    as_of: date | None = None


TER_TESTS = {
    "code": lambda t: "amfi code" in t or "scheme code" in t,
    "name": lambda t: "scheme name" in t or t in ("scheme", "name of the scheme", "scheme nav name"),
    "reg": lambda t: "regular" in t and "total" in t and "ter" in t,
    "dir": lambda t: "direct" in t and "total" in t and "ter" in t,
    "ter": lambda t: ("total ter" in t or t in ("ter", "ter (%)", "ter %", "ter(%)", "expense ratio", "total expense ratio"))
    and "regular" not in t and "direct" not in t,
    "plan": lambda t: t in ("plan", "plan type"),
    "date": lambda t: "ter date" in t or t in ("date", "with effect from", "effective date"),
}
AUM_TESTS = {
    "code": lambda t: "amfi code" in t or "scheme code" in t or t == "code",
    "name": lambda t: "scheme" in t and "name" in t,
    "aum1": lambda t: "aum" in t or "assets under management" in t or "fund of funds" in t,
    "aum2": lambda t: "aum" in t or "assets under management" in t or "fund of funds" in t,
}


def _plan_word(text: str) -> str | None:
    t = text.lower()
    return "Direct" if "direct" in t else "Regular" if "regular" in t else None


def parse_ter(sheets: list[Sheet]) -> tuple[list[FactRow], dict]:
    """TER rows from AMFI's TER table: Scheme Name, TER Date and the "Regular Plan - Total TER
    (%)" and "Direct Plan - Total TER (%)" columns (or one TER column with a Plan column, or
    an AMFI code with one TER column). TER outside 0 to 5% is not a TER and is skipped."""
    out: list[FactRow] = []
    meta: dict = {"sheets": 0, "skipped": 0}
    for _name, rows in sheets:
        found = find_header(rows, TER_TESTS, [("code", "name"), ("reg", "dir", "ter")])
        if not found:
            continue
        meta["sheets"] += 1
        h, cols = found
        top_date = find_date(rows[:h])
        for row in rows[h + 1:]:
            def cell(key, row=row):
                return row[cols[key]] if key in cols and cols[key] < len(row) else None

            name = text_of(cell("name")) or None
            code_num = number_of(cell("code"))
            code = int(code_num) if code_num and code_num > 0 else None
            if not name and not code:
                continue
            as_of = None
            raw_date = cell("date")
            if isinstance(raw_date, datetime):
                as_of = raw_date.date()
            elif raw_date is not None:
                as_of = find_date([[raw_date]])
            as_of = as_of or top_date
            pairs = []
            if "reg" in cols or "dir" in cols:
                pairs = [("Regular", cell("reg")), ("Direct", cell("dir"))]
            else:
                pairs = [(_plan_word(text_of(cell("plan"))) or _plan_word(name or ""), cell("ter"))]
            for plan, raw in pairs:
                value = number_of(raw)
                if value is None:
                    continue
                if not 0 <= value <= 5:
                    meta["skipped"] += 1
                    continue
                out.append(FactRow(name, code, plan, value, as_of))
    return out, meta


def parse_aum(sheets: list[Sheet]) -> tuple[list[FactRow], dict]:
    """Average AUM rows from AMFI's scheme-wise AAUM file: AMFI code (or scheme name) and the
    AUM columns, which are added up (AMFI splits out the part held by domestic fund of funds).
    Amounts are read as ₹ lakh unless the headings say crore, and returned in ₹ crore."""
    out: list[FactRow] = []
    meta: dict = {"sheets": 0, "unit": None, "period": None}
    for _name, rows in sheets:
        found = find_header(rows, AUM_TESTS, [("code", "name"), ("aum1",)])
        if not found:
            continue
        meta["sheets"] += 1
        h, cols = found
        heading = " ".join(text_of(c).lower() for r in rows[: h + 1] for c in r)
        crore = ("crore" in heading or " cr" in heading) and "lakh" not in heading and "lac" not in heading
        meta["unit"] = "crore" if crore else "lakh"
        meta["period"] = meta["period"] or find_period(rows[: h + 1])
        aum_cols = [cols[k] for k in ("aum1", "aum2") if k in cols]
        for row in rows[h + 1:]:
            code_num = number_of(row[cols["code"]]) if "code" in cols and cols["code"] < len(row) else None
            code = int(code_num) if code_num and code_num > 0 else None
            name = text_of(row[cols["name"]]) if "name" in cols and cols["name"] < len(row) else ""
            if not code and not name:
                continue
            values = [number_of(row[c]) for c in aum_cols if c < len(row)]
            values = [v for v in values if v is not None]
            if not values or (name and name.lower().startswith(("total", "grand total"))):
                continue
            total = sum(values)
            if total < 0:
                continue
            out.append(FactRow(name or None, code, _plan_word(name), round(total if crore else total / 100, 2)))
    return out, meta


def match_rows(db: Session, rows: list[FactRow]) -> tuple[dict[int, FactRow], list[str]]:
    """Scheme id -> row. An AMFI code is used as it is; a name matches every scheme with the
    same core name (and plan, when the row states one). Names we cannot place come back.

    When several rows land on one scheme (AMFI's TER table lists a scheme again for each TER
    change in the month), the row with the latest date wins, a row without a date counting as
    the oldest; between rows of the same date a row matched by AMFI code beats one matched by
    name, and then the later row in the file wins. File order alone never decides."""
    by_code = dict(db.execute(select(Scheme.amfi_code, Scheme.id)).all())
    index = None
    by_core: dict[frozenset, list] = {}
    matched: dict[int, FactRow] = {}
    rank: dict[int, tuple] = {}
    unmatched: list[str] = []

    def put(sid: int, row: FactRow, exact: bool) -> None:
        key = (row.as_of or date.min, exact)
        if sid not in rank or key >= rank[sid]:
            matched[sid], rank[sid] = row, key

    for row in rows:
        if row.code is not None and row.code in by_code:
            put(by_code[row.code], row, True)
            continue
        if not row.name:
            unmatched.append(str(row.code))
            continue
        if index is None:
            index = name_index(db)
            for e in index.entries.values():
                by_core.setdefault(frozenset(e.norm.core), []).append(e)
        norm = normalise_name(row.name)
        hits = [e for e in by_core.get(frozenset(norm.core), []) if row.plan is None or e.plan == row.plan]
        if norm.option:
            hits = [e for e in hits if (e.option or "").lower().startswith(norm.option[:4])]
        if not hits:
            unmatched.append(row.name if row.plan is None else f"{row.name} ({row.plan})")
        for e in hits:
            put(e.id, row, False)
    return matched, unmatched


def _upsert_facts(db: Session, firm_id: int | None, scheme_id: int, values: dict, user_id: int | None) -> None:
    stmt = insert(SchemeFacts).values(scheme_id=scheme_id, firm_id=firm_id, updated_by=user_id, **values)
    db.execute(stmt.on_conflict_do_update(
        constraint="uq_scheme_facts_scheme_firm", set_={**values, "updated_by": user_id, "updated_at": func.now()}))


def load_facts(db: Session, kind: str, sheets: list[Sheet], *, firm_id: int | None, source: str,
               file_name: str | None = None, period: str | None = None, user_id: int | None = None) -> FactLoad:
    """Read a TER or AUM file and write what matched to `scheme_facts` (the shared rows when
    `firm_id` is None, else that firm's own). Records the load. Commits."""
    if kind not in ("ter", "aum"):
        raise FileError("The file kind must be ter or aum")
    rows, meta = parse_ter(sheets) if kind == "ter" else parse_aum(sheets)
    if not meta["sheets"]:
        need = ("Scheme Name and Total TER columns" if kind == "ter"
                else "an AMFI code (or scheme name) column and an AUM column")
        raise FileError(f"No table with {need} was found in this file")
    if not rows:
        raise FileError("The table has no rows with a figure")
    matched, unmatched = match_rows(db, rows)
    period = (period or meta.get("period") or "").strip()[:40] or None
    if kind == "ter":
        for sid, row in matched.items():
            _upsert_facts(db, firm_id, sid, {"expense_ratio": Decimal(str(round(row.value, 2))), "ter_date": row.as_of,
                                             "ter_source": source}, user_id)
    else:
        for sid, row in matched.items():
            _upsert_facts(db, firm_id, sid, {"aum_cr": Decimal(str(row.value)), "aum_period": period,
                                             "aum_source": source}, user_id)
    load = FactLoad(firm_id=firm_id, kind=kind, source=source, file_name=(file_name or "")[:200] or None, period=period,
                    rows=len(rows), matched=len(matched), unmatched=sorted(set(unmatched))[:50], created_by=user_id)
    db.add(load)
    db.commit()
    return load


def load_row(load: FactLoad) -> dict:
    return {"id": load.id, "kind": load.kind, "source": load.source, "file_name": load.file_name, "period": load.period,
            "rows": load.rows, "matched": load.matched, "unmatched": load.unmatched or [], "error": load.error,
            "shared": load.firm_id is None, "created_at": load.created_at}


def _sample_ter(s: Scheme) -> float:
    base = {"Equity": 1.75, "Hybrid": 1.6, "Debt": 0.85, "Other": 0.6}.get(s.category, 1.0)
    if s.plan == "Direct":
        base = base * 0.45
    return round(base + (s.amfi_code % 17) / 100, 2)


def load_sample(db: Session) -> dict:
    """SAMPLE figures for the schemes we hold NAVs for, marked "sample" so every screen says
    they are not real. For a demo only; never on in production (settings_guard)."""
    held = select(NavHistory.scheme_id).distinct()
    schemes = list(db.scalars(select(Scheme).where(Scheme.id.in_(held))))
    for s in schemes:
        _upsert_facts(db, None, s.id, {
            "expense_ratio": Decimal(str(_sample_ter(s))), "ter_date": date.today().replace(day=1), "ter_source": "sample",
            "aum_cr": Decimal(str(round(500 + (s.amfi_code * 7919) % 45000, 2))), "aum_period": "Sample",
            "aum_source": "sample"}, None)
    db.add(FactLoad(kind="ter", source="sample", rows=len(schemes), matched=len(schemes), unmatched=[]))
    db.commit()
    return {"source": "sample", "schemes": len(schemes)}


def load_from_amfi(db: Session, client=None) -> dict:
    """LIVE, UNVERIFIED: downloads RESEARCH_TER_URL and RESEARCH_AUM_URL and reads them with
    the same readers as an upload. AMFI's download links and formats have not been checked
    against this code yet, so this is off unless RESEARCH_FACTS_SOURCE=amfi; a file we cannot
    read is recorded as a failed load, never half-written."""
    import httpx

    out: dict = {"source": "amfi"}
    own = client is None
    client = client or httpx.Client(follow_redirects=True, timeout=60)
    try:
        for kind, url in (("ter", research_settings.ter_url), ("aum", research_settings.aum_url)):
            if not url:
                out[kind] = "no URL set"
                continue
            try:
                response = client.get(url)
                response.raise_for_status()
                load = load_facts(db, kind, read_sheets(url, response.content), firm_id=None, source="amfi",
                                  file_name=url.rsplit("/", 1)[-1])
                out[kind] = {"matched": load.matched, "rows": load.rows}
            except Exception as exc:  # noqa: BLE001 - recorded and shown on the research page
                db.rollback()
                db.add(FactLoad(kind=kind, source="amfi", file_name=url.rsplit("/", 1)[-1][:200], error=str(exc)[:2000]))
                db.commit()
                out[kind] = {"error": str(exc)[:300]}
    finally:
        if own:
            client.close()
    return out


# ---------------------------------------------------------------- fact sheet

DETAIL_FIELDS = ("benchmark", "fund_manager", "riskometer", "min_purchase", "min_sip", "exit_load", "launch_date")
FACT_FIELDS = ("expense_ratio", "aum_cr", *DETAIL_FIELDS)
SOURCE_LABEL = {"amfi": "AMFI", "sample": "Sample", "upload": "Your office's file", "manual": "Entered by your office",
                "master": "Scheme master"}


def _plain(value):
    return float(value) if isinstance(value, Decimal) else value


def facts_for_many(db: Session, schemes: list[Scheme], firm_id: int | None) -> dict[int, dict]:
    """Each scheme's fact sheet: the firm's own figure, else the shared (loaded) one, else
    the scheme master's column. Every field says where it came from and how old it is."""
    ids = [s.id for s in schemes]
    rows: dict[tuple[int, int | None], SchemeFacts] = {}
    if ids:
        q = select(SchemeFacts).where(SchemeFacts.scheme_id.in_(ids))
        q = q.where((SchemeFacts.firm_id == firm_id) | SchemeFacts.firm_id.is_(None)) if firm_id else q.where(
            SchemeFacts.firm_id.is_(None))
        rows = {(r.scheme_id, r.firm_id): r for r in db.scalars(q)}
    out = {}
    for s in schemes:
        layers = [r for r in (rows.get((s.id, firm_id)) if firm_id else None, rows.get((s.id, None))) if r is not None]
        values: dict = {}
        sources: dict = {}
        for key in FACT_FIELDS:
            for layer in layers:
                v = getattr(layer, key)
                if v is None:
                    continue
                if key == "expense_ratio":
                    src, as_of = layer.ter_source or "manual", layer.ter_date
                elif key == "aum_cr":
                    src, as_of = layer.aum_source or "manual", layer.aum_period
                else:
                    src, as_of = ("manual" if layer.firm_id else "amfi"), None
                values[key], sources[key] = _plain(v), {"source": src, "label": SOURCE_LABEL.get(src, src), "as_of": as_of}
                break
            else:
                master = getattr(s, key, None)
                values[key] = _plain(master)
                if master is not None:
                    sources[key] = {"source": "master", "label": SOURCE_LABEL["master"], "as_of": None}
        own = rows.get((s.id, firm_id)) if firm_id else None
        out[s.id] = {"values": values, "sources": sources,
                     "own": {k: _plain(getattr(own, k)) for k in FACT_FIELDS} if own else None,
                     "sample": any(v["source"] == "sample" for v in sources.values())}
    return out


def facts_for(db: Session, scheme: Scheme, firm_id: int | None) -> dict:
    return facts_for_many(db, [scheme], firm_id)[scheme.id]


TEXT_LIMITS = {"benchmark": 120, "fund_manager": 160, "riskometer": 30, "exit_load": 200}
RISKOMETER = ("Low", "Low to Moderate", "Moderate", "Moderately High", "High", "Very High")


def clean_fact_values(data: dict) -> dict:
    """Checked values for a firm's own entry; None clears a field. Raises ValueError with a
    plain message."""
    out: dict = {}
    for key, value in data.items():
        if key not in FACT_FIELDS:
            continue
        if value is None or (isinstance(value, str) and not value.strip()):
            out[key] = None
            continue
        if key in TEXT_LIMITS:
            text = " ".join(str(value).split())
            if len(text) > TEXT_LIMITS[key]:
                raise ValueError(f"{key.replace('_', ' ').capitalize()} is too long ({TEXT_LIMITS[key]} characters at most)")
            if key == "riskometer" and text not in RISKOMETER:
                raise ValueError("Riskometer must be one of: " + ", ".join(RISKOMETER))
            out[key] = text
        elif key == "launch_date":
            try:
                d = value if isinstance(value, date) else date.fromisoformat(str(value))
            except ValueError:
                raise ValueError("Launch date must be a date (YYYY-MM-DD)") from None
            if d > date.today() or d.year < 1960:
                raise ValueError("Launch date must be a past date")
            out[key] = d
        else:
            try:
                n = Decimal(str(value))
                if not n.is_finite():
                    raise InvalidOperation
            except InvalidOperation:
                raise ValueError(f"{key.replace('_', ' ').capitalize()} must be a number") from None
            limits = {"expense_ratio": (0, 5), "aum_cr": (0, 10_000_000), "min_purchase": (0, 10_000_000), "min_sip": (0, 10_000_000)}
            lo, hi = limits[key]
            if not lo <= n <= hi:
                raise ValueError(f"{key.replace('_', ' ').capitalize()} must be between {lo} and {hi:,}")
            out[key] = n.quantize(Decimal("0.01"))
    if "expense_ratio" in out:
        out["ter_source"] = "manual" if out["expense_ratio"] is not None else None
        out["ter_date"] = date.today() if out["expense_ratio"] is not None else None
    if "aum_cr" in out:
        out["aum_source"] = "manual" if out["aum_cr"] is not None else None
        out["aum_period"] = None
    return out


def save_own_facts(db: Session, scheme_id: int, firm_id: int, data: dict, user_id: int | None) -> None:
    values = clean_fact_values(data)
    if values:
        _upsert_facts(db, firm_id, scheme_id, values, user_id)
    db.commit()


# ---------------------------------------------------------------- holdings files

@dataclass
class ParsedHolding:
    name: str
    sector: str | None
    weight: Decimal
    isin: str | None = None


@dataclass
class ParsedPortfolio:
    sheet: str
    title: str
    as_of: date | None
    holdings: list[ParsedHolding] = field(default_factory=list)

    @property
    def total(self) -> Decimal:
        return sum((h.weight for h in self.holdings), Decimal(0))


PORTFOLIO_TESTS = {
    "name": lambda t: "name of the instrument" in t or ("instrument" in t and "name" in t) or "name of instrument" in t
    or t in ("name", "company", "company name", "security", "security name", "name of the issuer", "issuer", "instrument",
             "scrip", "stock", "holding"),
    "isin": lambda t: "isin" in t,
    "sector": lambda t: "industry" in t or "sector" in t or "rating" in t,
    "weight": lambda t: ("%" in t and ("net asset" in t or "nav" in t or "aum" in t or "portfolio" in t))
    or "% to" in t or "% of" in t or "percentage" in t or t in ("weight", "weight %", "weightage", "weightage %", "%"),
}
SKIP_WORDS = ("total", "sub total", "subtotal", "grand total", "net assets", "net current", "net receivable", "cash",
              "treps", "tri-party", "triparty", "reverse repo", "margin", "others", "equity & equity related")


def parse_portfolio_sheet(sheet: Sheet) -> ParsedPortfolio | None:
    """An AMC monthly portfolio sheet: title rows (scheme name, "Portfolio as on <date>"),
    then a table with the instrument name, ISIN, industry / rating and "% to net assets".
    With an ISIN column only rows with a valid ISIN count (cash, TREPS and totals have none).
    Weights given as fractions (0.0523) are turned into per cent. The same ISIN on two rows
    is added up."""
    name, rows = sheet
    found = find_header(rows, PORTFOLIO_TESTS, [("name",), ("weight",)])
    if not found:
        return None
    h, cols = found
    title = " ".join(t for r in rows[:h] for t in (text_of(c) for c in r) if t and not number_of(t))[:300]
    picked: list[tuple[str, str | None, float, str | None]] = []
    for row in rows[h + 1:]:
        def cell(key, row=row):
            return row[cols[key]] if key in cols and cols[key] < len(row) else None

        label = text_of(cell("name"))
        weight = number_of(cell("weight"))
        if not label or weight is None or weight <= 0:
            continue
        isin = text_of(cell("isin")).upper() or None
        if "isin" in cols:
            if not isin or not ISIN.match(isin):
                continue
        else:
            isin = None
            if label.lower().startswith(SKIP_WORDS):
                continue
        sector = text_of(cell("sector"))[:80] or None
        picked.append((label[:160], sector, weight, isin))
    if not picked:
        return ParsedPortfolio(name, title, find_date(rows[:h]))
    total = sum(w for _, _, w, _ in picked)
    scale = 100 if all(w <= 1 for _, _, w, _ in picked) and total <= 1.05 else 1
    merged: dict[str, ParsedHolding] = {}
    for label, sector, weight, isin in picked:
        key = isin or holding_key(label)
        w = Decimal(str(round(weight * scale, 4))).quantize(Decimal("0.01"))
        if key in merged:
            merged[key].weight += w
        else:
            merged[key] = ParsedHolding(label, sector, w, isin)
    held = [h for h in merged.values() if h.weight > 0]
    return ParsedPortfolio(name, title, find_date(rows[:h]), held)


def portfolio_sheets(sheets: list[Sheet]) -> list[ParsedPortfolio]:
    return [p for p in (parse_portfolio_sheet(s) for s in sheets) if p is not None and p.holdings]


def sheet_score(scheme: Scheme, portfolio: ParsedPortfolio) -> float:
    """How much of the scheme's core name the sheet's title (or sheet name) contains, 0 to 1."""
    core = set(normalise_name(scheme.name).core)
    if not core:
        return 0.0
    words = set(normalise_name(portfolio.title).core) | set(normalise_name(portfolio.sheet).core)
    return len(core & words) / len(core)


def pick_sheet(scheme: Scheme, portfolios: list[ParsedPortfolio], sheet: str | None) -> ParsedPortfolio:
    if not portfolios:
        raise FileError("No portfolio table was found. The sheet needs a column for the holding's name and one for "
                        "its % of net assets.")
    if sheet:
        for p in portfolios:
            if p.sheet == sheet:
                return p
        raise FileError(f"The file has no sheet called {sheet!r} with holdings in it")
    if len(portfolios) == 1:
        return portfolios[0]
    scored = sorted(((sheet_score(scheme, p), p) for p in portfolios), key=lambda x: -x[0])
    if scored[0][0] >= 0.75 and scored[0][0] - scored[1][0] >= 0.2:
        return scored[0][1]
    raise FileError("This file has a sheet for each of several schemes and none is clearly this one. Pick the sheet.")


def replace_holdings(db: Session, firm_id: int, scheme_id: int, holdings: list[ParsedHolding], *, kind: str,
                     file_name: str | None, sheet: str | None, as_of: date | None, user_id: int | None) -> None:
    """The firm's holdings for the scheme become `holdings`, with where they came from. Commits."""
    for old in db.scalars(select(SchemeHolding).where(SchemeHolding.scheme_id == scheme_id, SchemeHolding.firm_id == firm_id)):
        db.delete(old)
    db.flush()
    for h in holdings:
        row = SchemeHolding(firm_id=firm_id, scheme_id=scheme_id, name=h.name, sector=h.sector, weight=h.weight)
        db.add(row)
        if h.isin:
            db.flush()
            db.add(HoldingIsin(holding_id=row.id, isin=h.isin))
    stmt = insert(HoldingSource).values(firm_id=firm_id, scheme_id=scheme_id, kind=kind, file_name=(file_name or "")[:200] or None,
                                        sheet=(sheet or "")[:100] or None, as_of=as_of, uploaded_by=user_id)
    db.execute(stmt.on_conflict_do_update(
        constraint="uq_holding_sources_firm_scheme",
        set_={"kind": kind, "file_name": stmt.excluded.file_name, "sheet": stmt.excluded.sheet, "as_of": as_of,
              "uploaded_by": user_id, "uploaded_at": func.now()}))
    db.commit()


def clear_holdings(db: Session, firm_id: int, scheme_id: int) -> None:
    for old in db.scalars(select(SchemeHolding).where(SchemeHolding.scheme_id == scheme_id, SchemeHolding.firm_id == firm_id)):
        db.delete(old)
    for src in db.scalars(select(HoldingSource).where(HoldingSource.scheme_id == scheme_id, HoldingSource.firm_id == firm_id)):
        db.delete(src)
    db.commit()


def holdings_of(db: Session, scheme_ids: list[int], firm_id: int | None) -> dict[int, list[dict]]:
    """A firm's own holdings for each scheme, with ISINs; one firm never sees another's."""
    out: dict[int, list[dict]] = {sid: [] for sid in scheme_ids}
    if not scheme_ids:
        return out
    q = (select(SchemeHolding, HoldingIsin.isin).outerjoin(HoldingIsin, HoldingIsin.holding_id == SchemeHolding.id)
         .where(SchemeHolding.scheme_id.in_(scheme_ids))
         .where(SchemeHolding.firm_id == firm_id if firm_id is not None else SchemeHolding.firm_id.is_(None))
         .order_by(SchemeHolding.weight.desc(), SchemeHolding.name))
    for h, isin in db.execute(q):
        out[h.scheme_id].append({"id": h.id, "name": h.name, "sector": h.sector, "weight": float(h.weight), "isin": isin})
    return out


def holding_source(db: Session, scheme_id: int, firm_id: int | None) -> dict | None:
    if firm_id is None:
        return None
    src = db.scalar(select(HoldingSource).where(HoldingSource.scheme_id == scheme_id, HoldingSource.firm_id == firm_id))
    if not src:
        return None
    return {"kind": src.kind, "file_name": src.file_name, "sheet": src.sheet, "as_of": src.as_of, "uploaded_at": src.uploaded_at}


# ---------------------------------------------------------------- overlap

_SUFFIX = re.compile(r"\b(limited|ltd|the|pvt|private|inc|corp|corporation|plc)\b")


def holding_key(name: str) -> str:
    """A company name for matching: lower case, & as "and", no punctuation, no Ltd / Limited."""
    text = name.lower().replace("&", " and ")
    text = re.sub(r"[^a-z0-9 ]+", " ", text)
    text = _SUFFIX.sub(" ", text)
    return " ".join(text.split())


def overlap(portfolios: dict[int, list[dict]]) -> dict:
    """Portfolio overlap between two or more schemes. Each portfolio is a list of
    {name, isin, weight %}. A holding is matched by ISIN, or by its cleaned-up name when it
    has none (a name that some other row of the set carries with an ISIN takes that ISIN).

    The overlap of two schemes is Σ min(weight in A, weight in B) over the holdings both have:
    the share of either portfolio that is the same money in the same companies."""
    name_isin: dict[str, str] = {}
    for rows in portfolios.values():
        for h in rows:
            if h.get("isin"):
                name_isin.setdefault(holding_key(h["name"]), h["isin"])
    weights: dict[int, dict[str, float]] = {}
    names: dict[str, str] = {}
    sectors: dict[str, str | None] = {}
    for sid, rows in portfolios.items():
        w: dict[str, float] = defaultdict(float)
        for h in rows:
            key = h.get("isin") or name_isin.get(holding_key(h["name"])) or holding_key(h["name"])
            w[key] += float(h["weight"])
            names.setdefault(key, h["name"])
            sectors.setdefault(key, h.get("sector"))
        weights[sid] = dict(w)
    ids = list(portfolios)
    pairs = []
    for i, a in enumerate(ids):
        for b in ids[i + 1:]:
            common = set(weights[a]) & set(weights[b])
            pairs.append({"a": a, "b": b, "overlap_pct": round(sum(min(weights[a][k], weights[b][k]) for k in common), 2),
                          "common": len(common)})
    keys = {k for w in weights.values() for k in w}
    shared = []
    for k in keys:
        held_by = {str(sid): round(weights[sid][k], 2) for sid in ids if k in weights[sid]}
        if len(held_by) >= 2:
            shared.append({"key": k, "name": names[k], "sector": sectors[k], "weights": held_by, "schemes": len(held_by)})
    shared.sort(key=lambda r: (-r["schemes"], -min(r["weights"].values()), r["name"]))
    all_common = set.intersection(*(set(w) for w in weights.values())) if weights else set()
    per_scheme = []
    for sid in ids:
        others = set().union(*(set(weights[o]) for o in ids if o != sid))
        per_scheme.append({"id": sid, "holdings": len(weights[sid]), "total_weight": round(sum(weights[sid].values()), 2),
                           "unique_weight": round(sum(v for k, v in weights[sid].items() if k not in others), 2)})
    return {"pairs": pairs, "common_to_all": len(all_common), "shared": shared[:200], "schemes": per_scheme}


# ---------------------------------------------------------------- category figures

STATS_PERIODS = ("1m", "3m", "6m", "1y", "3y", "5y")
RANK_PERIODS = ("1y", "3y", "5y")
STATS_TTL = timedelta(hours=20)
QUARTILE_MIN = 4  # peers needed before a quartile means anything


def group_key(s: Scheme) -> str:
    return f"{s.sub_category or s.category}|{s.plan}"[:120]


def group_members(db: Session, s: Scheme) -> list[int]:
    """Growth options, open-ended, of the same sub-category (or category) and plan, with
    NAV history held."""
    sub = Scheme.sub_category == s.sub_category if s.sub_category else (Scheme.sub_category.is_(None) & (Scheme.category == s.category))
    has_history = exists().where(NavHistory.scheme_id == Scheme.id)
    return list(db.scalars(select(Scheme.id).where(sub, Scheme.plan == s.plan, Scheme.option == "Growth",
                                                   Scheme.is_closed_ended.is_(False), has_history).order_by(Scheme.id)))


def series_of(db: Session, ids: list[int], since: date | None = None) -> dict[int, ret.Series]:
    out: dict[int, ret.Series] = {i: [] for i in ids}
    if not ids:
        return out
    q = select(NavHistory.scheme_id, NavHistory.date, NavHistory.nav).where(NavHistory.scheme_id.in_(ids))
    if since:
        q = q.where(NavHistory.date >= since)
    for sid, d, nav in db.execute(q.order_by(NavHistory.scheme_id, NavHistory.date)):
        out[sid].append((d, float(nav)))
    return out


def quartile(rank: int, n: int) -> int | None:
    """1 is the best quarter. None with fewer than QUARTILE_MIN peers."""
    if n < QUARTILE_MIN or rank < 1:
        return None
    return min(4, -(-rank * 4 // n))


def compute_group(all_series: dict[int, ret.Series], risk_free: float) -> dict:
    """Category averages, monthly average returns and each member's ranks. Pure."""
    trailing = {sid: ret.trailing_returns(s) for sid, s in all_series.items()}
    avg: dict = {}
    count: dict = {}
    for p in STATS_PERIODS:
        vals = [t[p] for t in trailing.values() if t[p] is not None]
        avg[p] = round(sum(vals) / len(vals), 2) if vals else None
        count[p] = len(vals)
    monthly: dict[str, list[float]] = defaultdict(list)
    for s in all_series.values():
        for m, r in ret.monthly_returns(s):
            monthly[m].append(r)
    monthly_avg = {m: sum(v) / len(v) for m, v in sorted(monthly.items()) if len(v) >= 2}
    risks = {sid: ret.risk_ratios(s, risk_free=risk_free) for sid, s in all_series.items()}
    risk_avg: dict = {}
    for key in ("sd", "sharpe", "sortino", "max_drawdown", "mean"):
        vals = [r[key] for r in risks.values() if r[key] is not None]
        risk_avg[key] = round(sum(vals) / len(vals), 2) if vals else None
    ranks: dict[str, dict] = {str(sid): {} for sid in all_series}
    for p in RANK_PERIODS:
        ordered = sorted(((t[p], sid) for sid, t in trailing.items() if t[p] is not None), key=lambda x: (-x[0], x[1]))
        n = len(ordered)
        for i, (_value, sid) in enumerate(ordered):
            ranks[str(sid)][p] = {"rank": i + 1, "of": n, "quartile": quartile(i + 1, n)}
    return {"returns": avg, "returns_n": count, "risk": risk_avg, "risk_free": risk_free,
            "monthly": {m: round(v, 6) for m, v in monthly_avg.items()}, "ranks": ranks}


def category_stats(db: Session, s: Scheme, *, force: bool = False) -> CategoryStats | None:
    """The scheme's peer-group figures, worked out again when the group's members or latest NAV
    changed or the figures are older than STATS_TTL. Database only: no download. Commits when
    it writes."""
    ids = group_members(db, s)
    if not ids:
        return None
    key = group_key(s)
    latest = db.scalar(select(func.max(NavHistory.date)).where(NavHistory.scheme_id.in_(ids)))
    row = db.get(CategoryStats, key)
    now = datetime.now(UTC)
    if (not force and row is not None and row.member_ids == ids and row.as_of == latest
            and row.computed_at and now - row.computed_at < STATS_TTL
            and row.data.get("risk_free") == research_settings.risk_free_pct):
        return row
    since = date(latest.year - 6, latest.month, 1) if latest else None
    data = compute_group(series_of(db, ids, since), research_settings.risk_free_pct)
    values = {"as_of": latest, "members": len(ids), "member_ids": ids, "data": data, "computed_at": now}
    stmt = insert(CategoryStats).values(group_key=key, **values)
    db.execute(stmt.on_conflict_do_update(index_elements=["group_key"], set_=values))
    db.commit()
    return db.get(CategoryStats, key, populate_existing=True)


def refresh_all_groups(db: Session, check=lambda: None) -> dict:
    """Work out every peer group that has a member with NAV history (the nightly job)."""
    has_history = exists().where(NavHistory.scheme_id == Scheme.id)
    reps = db.execute(
        select(func.min(Scheme.id)).where(Scheme.option == "Growth", Scheme.is_closed_ended.is_(False), has_history)
        .group_by(Scheme.sub_category, Scheme.category, Scheme.plan)
    ).scalars().all()
    done = 0
    for sid in reps:
        check()
        s = db.get(Scheme, sid)
        if s is not None and category_stats(db, s, force=True) is not None:
            done += 1
    return {"groups": done}


def category_view(stats: CategoryStats | None, s: Scheme) -> dict | None:
    if stats is None:
        return None
    data = stats.data or {}
    return {"group": stats.group_key.replace("|", " · "), "members": stats.members, "as_of": stats.as_of,
            "computed_at": stats.computed_at, "returns": data.get("returns", {}), "returns_n": data.get("returns_n", {}),
            "risk": data.get("risk", {}), "ranks": data.get("ranks", {}).get(str(s.id), {}),
            "ranked": s.id in (stats.member_ids or [])}


# ---------------------------------------------------------------- NAV history requests

def history_since() -> date:
    today = date.today()
    return today.replace(year=today.year - research_settings.history_years, day=min(today.day, 28))


def history_state(db: Session, scheme_id: int) -> dict | None:
    req = db.get(NavHistoryRequest, scheme_id, populate_existing=True)
    if req is None:
        return None
    return {"status": req.status, "requested_at": req.requested_at, "tried_at": req.tried_at, "done_at": req.done_at,
            "error": req.last_error}


def queue_history_job(db: Session, *, key: str = HISTORY_DEDUPE, delay: float = 0) -> None:
    """One throttled `research.history` job (deduplicated by `key`). Joins the caller's
    transaction."""
    from ..jobs import queue

    run_after = datetime.now(UTC) + timedelta(seconds=delay) if delay else None
    queue.enqueue(db, HISTORY_KIND, {}, dedupe_key=key, run_after=run_after, max_attempts=3)


def request_history(db: Session, scheme: Scheme) -> dict:
    """Ask for a scheme's NAV history: a request row and one throttled `research.history` job
    (shared by every request). Never downloads here. Safe when two views ask at once: the row
    is inserted with ON CONFLICT DO NOTHING and a done or failed request turns pending again
    by a conditional UPDATE. Commits. Returns the request's state."""
    now = datetime.now(UTC)
    retry_before = now - timedelta(minutes=research_settings.history_retry_minutes)
    db.execute(insert(NavHistoryRequest).values(scheme_id=scheme.id, status="pending", attempts=0, rows=0, requested_at=now)
               .on_conflict_do_nothing(index_elements=["scheme_id"]))
    db.execute(update(NavHistoryRequest)
               .where(NavHistoryRequest.scheme_id == scheme.id,
                      (NavHistoryRequest.status == "done")
                      | ((NavHistoryRequest.status == "failed")
                         & (NavHistoryRequest.tried_at.is_(None) | (NavHistoryRequest.tried_at <= retry_before))))
               .values(status="pending", requested_at=now)
               .execution_options(synchronize_session=False))
    status = db.scalar(select(NavHistoryRequest.status).where(NavHistoryRequest.scheme_id == scheme.id))
    if status == "pending":
        queue_history_job(db)
    db.commit()
    return history_state(db, scheme.id) or {}


def ensure_history_job(db: Session, scheme_ids: list[int]) -> bool:
    """When any of these schemes still waits for its download, make sure a history job is
    queued. A page that polls for its downloads calls this, so a request made while the last
    job was finishing (that job held the dedupe key, so no new one was added) is still picked
    up. Commits when it queues. True when something waits."""
    if not scheme_ids:
        return False
    waiting = db.scalar(select(exists().where(NavHistoryRequest.scheme_id.in_(scheme_ids),
                                              NavHistoryRequest.status == "pending")))
    if waiting:
        queue_history_job(db)
        db.commit()
    return bool(waiting)


def _pending(scheme_ids: list[int] | None):
    q = select(NavHistoryRequest).where(NavHistoryRequest.status == "pending")
    return q.where(NavHistoryRequest.scheme_id.in_(scheme_ids)) if scheme_ids is not None else q


def drain_history(db: Session, *, check=lambda: None, limit: int | None = None, client=None,
                  throttle: float | None = None, scheme_ids: list[int] | None = None,
                  follow_up_key: str | None = None) -> dict:
    """Download the NAV history of pending requests (only `scheme_ids`' when given), oldest
    first, one at a time with at least `throttle` seconds between downloads
    (RESEARCH_HISTORY_BATCH at most per run). Each request row is locked FOR UPDATE SKIP LOCKED
    while it downloads, so two jobs never fetch the same scheme. A failed download is marked
    failed and asked for again by the next page view after RESEARCH_HISTORY_RETRY_MINUTES.
    Rows insert with ON CONFLICT DO NOTHING, so a repeat is safe.

    With `follow_up_key`, requests still pending at the end (the batch ran out) get a new job
    under that key a few seconds later; the caller passes a key its own running job does not
    hold, or the queue would hand back the running job and nothing would follow."""
    import httpx

    limit = research_settings.history_batch if limit is None else limit
    throttle = amfi.amfi_settings.mfapi_throttle_seconds if throttle is None else throttle
    since = history_since()
    out: dict = {"fetched": 0, "failed": 0, "rows": 0}
    own = client is None
    client = client or httpx.Client(follow_redirects=True)
    first = True
    try:
        while out["fetched"] + out["failed"] < limit:
            check()
            if not first:
                if not db.scalar(select(_pending(scheme_ids).exists())):
                    break
                db.rollback()  # no transaction held open while pausing
                if throttle > 0:
                    _sleep(throttle)
                check()
            req = db.scalar(_pending(scheme_ids).order_by(NavHistoryRequest.requested_at, NavHistoryRequest.scheme_id)
                            .limit(1).with_for_update(skip_locked=True).execution_options(populate_existing=True))
            if req is None:
                db.rollback()
                break
            first = False
            scheme = db.get(Scheme, req.scheme_id)
            req.attempts += 1
            req.tried_at = datetime.now(UTC)
            try:
                rows = amfi.fetch_history(scheme.amfi_code, since, client)
                if not rows:
                    raise ValueError("No NAV history is published for this scheme")
            except Exception as exc:  # noqa: BLE001 - one bad scheme must not stop the rest
                log.warning("NAV history for scheme %s failed: %s", scheme.amfi_code, exc)
                req.status, req.last_error = "failed", (str(exc) or type(exc).__name__)[:300]
                db.commit()
                out["failed"] += 1
                continue
            amfi._store(db, scheme.id, rows)
            amfi._mark(db, scheme.id, since, rows, None)
            req.status, req.rows, req.last_error, req.done_at = "done", len(rows), None, datetime.now(UTC)
            db.commit()
            out["fetched"] += 1
            out["rows"] += len(rows)
    finally:
        if own:
            client.close()
    out["pending"] = db.scalar(select(func.count()).select_from(NavHistoryRequest).where(NavHistoryRequest.status == "pending"))
    out["follow_up"] = False
    if out["pending"] and follow_up_key:
        queue_history_job(db, key=follow_up_key, delay=FOLLOW_UP_SECONDS)
        db.commit()
        out["follow_up"] = True
    return out
