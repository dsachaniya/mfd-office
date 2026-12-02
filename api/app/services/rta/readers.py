"""Turn a registrar mailback attachment into tables of header plus rows.

`open_upload(data, filename, passwords)` takes the bytes of whatever CAMS or KFintech sent (a zip,
a password zip, a zip inside a zip, a self-extracting .exe, a DBF, an XLS, an XLSX, a CSV or text
file, or a CAS PDF) and returns one RawTable per table found. Every cell comes back as text:
numbers as written (spreadsheet numbers without trailing zeros), dates typed as dates in DBF and
Excel as ISO "YYYY-MM-DD". Which feed a table is, is `detect.detect_feed`'s job.

What the file is comes from its first bytes, never from its name: registrars send ".xls" files
that are really tab-separated text or HTML, and those are read as what they are.

Safety:
- Archives are read in memory under limits (200 MB unpacked in all, 200 entries, a cap on the
  packing ratio, three levels of nesting); anything beyond them raises TooLarge. An XLSX is a zip
  too and its parts count toward the same 200 MB. Spreadsheets are held to a cell budget (blank
  rows and trailing blank cells are not kept, columns past 1024 are ignored), so a sparse sheet
  with one cell far out cannot build a huge grid.
- Inside an archive, a file that cannot be read (unsupported, empty or damaged) is skipped and
  listed in the result's `skipped`, so the caller can say what was left out. Only when nothing at
  all can be read does the upload fail.
- Passwords are tried in order and never appear in an error message or a log line.
- The only file written to disk is a DBF (dbfread reads from a path). It goes into a temporary
  directory made for that one call, which is always removed before the call returns.
- Nothing here runs a program: a self-extracting .exe is only searched for the zip inside it.
"""

from __future__ import annotations

import csv
import io
import logging
import os
import re
import shutil
import tempfile
import zipfile
import zlib
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, time
from decimal import Decimal
from html.parser import HTMLParser
from typing import Any

import pyzipper

from .detect import KNOWN_COLUMNS, norm_header

log = logging.getLogger(__name__)

# --------------------------------------------------------------------------- results and errors


@dataclass
class RawTable:
    source_name: str  # "mailback.zip/WBR2.dbf"; a sheet's name is in `sheet`
    header: list[str]
    rows: list[dict[str, str]]
    encoding: str | None = None
    sheet: str | None = None
    format: str = "csv"  # dbf | xls | xlsx | csv | html | pdf
    # Which of the caller's passwords opened it: the key when passwords were given as a mapping,
    # the position when given as a list; None when no password was needed.
    password_used: str | int | None = None
    content: bytes | None = field(default=None, repr=False)  # the file itself, kept only for a PDF


@dataclass(frozen=True)
class Skipped:
    """A file inside an archive that was left out, and why (plain words, safe to show)."""

    source_name: str
    reason: str
    error: str  # "Unsupported" or "Corrupt"


class Upload(list):
    """What `open_upload` returns: a list of RawTable, plus `skipped`, the files inside an archive
    that could not be read (empty, damaged or of a kind we do not read)."""

    def __init__(self, tables: Iterable[RawTable] = (), skipped: Iterable[Skipped] = ()):
        super().__init__(tables)
        self.skipped: list[Skipped] = list(skipped)


class RtaFileError(Exception):
    """The file cannot be read; the message says why in plain words."""

    def __init__(self, message: str, source: str | None = None):
        super().__init__(message)
        self.source = source


class WrongPassword(RtaFileError):
    """Password protected, and none of the saved passwords opens it."""


class Corrupt(RtaFileError):
    """Damaged, cut short or empty."""


class Unsupported(RtaFileError):
    """A kind of file we do not read."""


class TooLarge(RtaFileError):
    """Beyond the size, entry, nesting or packing-ratio limits."""


@dataclass(frozen=True)
class Limits:
    max_total_bytes: int = 200 * 1024 * 1024  # all files, unpacked, in one upload
    max_entries: int = 200  # files inside archives, all levels together
    max_ratio: int = 200  # unpacked size / packed size, for any entry …
    ratio_floor: int = 1024 * 1024  # … that unpacks to at least this many bytes
    max_depth: int = 3  # archives inside archives
    max_cells: int = 25_000_000  # cells kept, all tables together
    max_columns: int = 1024  # spreadsheet cells further right are ignored


DEFAULT_LIMITS = Limits()

HEADER_SCAN_ROWS = 20
_OLE = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
_ZIP_LOCAL = b"PK\x03\x04"
_ZIP_END = b"PK\x05\x06"
_AES = 99  # WinZip AES "compression" method
_DBF_VERSIONS = {0x02, 0x03, 0x04, 0x05, 0x30, 0x31, 0x32, 0x43, 0x63, 0x83, 0x8B, 0x8E, 0xCB, 0xF5, 0xFB}
_JUNK = re.compile(r"(^|/)(__MACOSX/|\.DS_Store$|Thumbs\.db$|desktop\.ini$)", re.I)
_READ_CHUNK = 1024 * 1024


# --------------------------------------------------------------------------- entry point


def open_upload(
    data: bytes,
    filename: str,
    passwords: Sequence[str] | Mapping[str, str] | None = None,
    *,
    limits: Limits | None = None,
) -> Upload:
    """Every table in an uploaded file, as a list of RawTable whose `skipped` names the files
    inside an archive that were left out. Raises WrongPassword, Corrupt, Unsupported or TooLarge."""
    reader = _Reader(passwords, limits or DEFAULT_LIMITS)
    try:
        tables = reader.read(bytes(data), _clean_name(filename))
        return Upload(tables, reader.skipped)
    finally:
        reader.close()


def _clean_name(filename: str | None) -> str:
    name = (filename or "").replace("\\", "/").rsplit("/", 1)[-1].strip()
    return re.sub(r"[\x00-\x1f]", "", name)[:200] or "upload"


def _candidates(passwords: Sequence[str] | Mapping[str, str] | None) -> list[tuple[str | int, bytes]]:
    if not passwords:
        return []
    if isinstance(passwords, Mapping):
        items: Iterable[tuple[str | int, str]] = passwords.items()
    elif isinstance(passwords, (str, bytes)):
        items = [(0, passwords if isinstance(passwords, str) else passwords.decode("utf-8", "replace"))]
    else:
        items = enumerate(passwords)
    out = []
    for label, pw in items:
        if pw:
            out.append((label, pw.encode("utf-8")))
    return out


class _Reader:
    def __init__(self, passwords: Sequence[str] | Mapping[str, str] | None, limits: Limits):
        self.passwords = _candidates(passwords)
        self.limits = limits
        self.used_bytes = 0
        self.entries = 0
        self.cells = _Cells(limits)
        self.skipped: list[Skipped] = []
        self._tmp: str | None = None
        self._tmp_count = 0

    # ---- temp dir: one per call, made only when a DBF needs it
    def tmp_path(self, suffix: str) -> str:
        if self._tmp is None:
            self._tmp = tempfile.mkdtemp(prefix="rta-")
        self._tmp_count += 1
        return os.path.join(self._tmp, f"t{self._tmp_count}{suffix}")

    def close(self) -> None:
        if self._tmp is not None:
            shutil.rmtree(self._tmp, ignore_errors=True)
            self._tmp = None

    # ---- budget
    def _spend(self, n: int, source: str) -> None:
        self.used_bytes += n
        if self.used_bytes > self.limits.max_total_bytes:
            raise TooLarge(f"{source}: the upload unpacks to more than {_mb(self.limits.max_total_bytes)}", source)

    # ---- dispatch on the first bytes
    def read(self, data: bytes, name: str, depth: int = 0, password: str | int | None = None,
             in_archive: bool = False) -> list[RawTable]:
        if depth == 0 and len(data) > self.limits.max_total_bytes:
            raise TooLarge(f"{name} is larger than {_mb(self.limits.max_total_bytes)}", name)
        if not data.strip():
            raise Corrupt(f"{name} is empty", name)
        kind = _sniff(data)
        if kind == "zip":
            return self.read_zip(data, name, depth, password)
        if kind == "xlsx":
            self.check_xlsx(data, name, in_archive)
            tables = read_xlsx(data, name, self.cells)
        elif kind == "xls":
            tables = read_xls(data, name, self.cells)
        elif kind == "dbf":
            tables = [self.read_dbf(data, name)]
        elif kind == "pdf":
            tables = [RawTable(name, [], [], encoding=None, format="pdf", content=data)]
        elif kind == "exe":
            return self.read_zip(_carve_zip(data, name), name, depth, password)
        elif kind in ("rar", "7z", "gzip"):
            raise Unsupported(f"{name} is a {kind.upper()} archive; unpack it, or zip it again, and upload that", name)
        else:
            tables = read_text(data, name, self.cells)
        for t in tables:
            t.password_used = password
        return tables

    # ---- zip
    def read_zip(self, data: bytes, name: str, depth: int, password: str | int | None) -> list[RawTable]:
        if depth >= self.limits.max_depth:
            raise TooLarge(f"{name}: archives are nested more than {self.limits.max_depth} deep", name)
        try:
            zf: zipfile.ZipFile = zipfile.ZipFile(io.BytesIO(data))
            infos = zf.infolist()
        except (zipfile.BadZipFile, zipfile.LargeZipFile, ValueError, EOFError, OSError):
            raise Corrupt(f"{name} is a damaged zip file", name) from None
        if any(i.compress_type == _AES for i in infos):
            zf.close()
            try:
                zf = pyzipper.AESZipFile(io.BytesIO(data))
                infos = zf.infolist()
            except (pyzipper.BadZipFile, zipfile.BadZipFile, ValueError, EOFError, OSError):
                raise Corrupt(f"{name} is a damaged zip file", name) from None
        with zf:
            files = [i for i in infos if not i.is_dir() and not _JUNK.search(i.filename)]
            self.entries += len(files)
            if self.entries > self.limits.max_entries:
                raise TooLarge(f"{name}: more than {self.limits.max_entries} files inside", name)
            tables: list[RawTable] = []
            before = len(self.skipped)
            for info in files:
                inner = f"{name}/{_clean_name(info.filename)}"
                self._check_entry(info, inner)
                # One unreadable member does not sink the rest: it is skipped and reported.
                # WrongPassword and TooLarge still stop the whole upload.
                try:
                    blob, label = self._extract(zf, info, inner)
                    tables += self.read(blob, inner, depth + 1, label if label is not None else password, True)
                except (Unsupported, Corrupt) as exc:
                    self._skip(inner, exc)
        if tables:
            return tables
        mine = self.skipped[before:]
        if depth > 0:  # a nested archive with nothing readable: its members are already listed
            if not mine:
                self.skipped.append(Skipped(name, f"{name} holds no file we can read", "Unsupported"))
            return []
        what = f" (only {', '.join(s.source_name.rsplit('/', 1)[-1] for s in mine[:5])})" if mine else ""
        error = Corrupt if mine and all(s.error == "Corrupt" for s in mine) else Unsupported
        raise error(f"{name} holds no file we can read{what}", name)

    def _skip(self, source: str, exc: RtaFileError) -> None:
        log.info("rta upload: skipped %s: %s", source, exc)
        self.skipped.append(Skipped(source, str(exc), type(exc).__name__))

    def _check_entry(self, info: zipfile.ZipInfo, source: str) -> None:
        lim = self.limits
        if self.used_bytes + info.file_size > lim.max_total_bytes:
            raise TooLarge(f"{source}: the upload unpacks to more than {_mb(lim.max_total_bytes)}", source)
        if info.file_size >= lim.ratio_floor and info.file_size > lim.max_ratio * max(info.compress_size, 1):
            raise TooLarge(f"{source} is packed too tightly to be a real report (a zip bomb?)", source)

    def _extract(self, zf: zipfile.ZipFile, info: zipfile.ZipInfo, source: str) -> tuple[bytes, str | int | None]:
        if not info.flag_bits & 0x1:
            try:
                return self._read_entry(zf, info, None, source), None
            except (zipfile.BadZipFile, pyzipper.BadZipFile, zlib.error, EOFError, RuntimeError, ValueError):
                raise Corrupt(f"{source} is damaged inside the zip", source) from None
        if not self.passwords:
            raise WrongPassword(f"{source} is password protected and no password is saved for it", source)
        for i, (label, pw) in enumerate(self.passwords):
            try:
                blob = self._read_entry(zf, info, pw, source)
            except (zipfile.BadZipFile, pyzipper.BadZipFile, zlib.error, EOFError, RuntimeError, ValueError):
                continue  # wrong password (or a CRC failure after a lucky check byte): try the next
            except NotImplementedError:
                raise Unsupported(f"{source} uses a zip method we cannot open", source) from None
            if i:  # try the one that worked first for the rest of this upload
                self.passwords.insert(0, self.passwords.pop(i))
            return blob, label
        n = len(self.passwords)
        raise WrongPassword(
            f"{source} is password protected and none of the {n} saved password{'s' if n != 1 else ''} opens it",
            source,
        )

    def _read_entry(self, zf: zipfile.ZipFile, info: zipfile.ZipInfo, pw: bytes | None, source: str) -> bytes:
        out = bytearray()
        limit = self.limits.max_total_bytes - self.used_bytes
        try:
            with zf.open(info, pwd=pw) as fh:
                while chunk := fh.read(_READ_CHUNK):
                    out += chunk
                    if len(out) > limit:
                        raise TooLarge(f"{source}: the upload unpacks to more than "
                                       f"{_mb(self.limits.max_total_bytes)}", source)
                    if (len(out) >= self.limits.ratio_floor
                            and len(out) > self.limits.max_ratio * max(info.compress_size, 1)):
                        raise TooLarge(f"{source} is packed too tightly to be a real report (a zip bomb?)", source)
        except NotImplementedError:
            raise Unsupported(f"{source} uses a zip method we cannot open", source) from None
        self._spend(len(out), source)
        return bytes(out)

    def check_xlsx(self, data: bytes, name: str, in_archive: bool = False) -> None:
        """An XLSX is a zip too: hold it to the same limits before openpyxl unpacks it, and count
        its parts' unpacked size toward the upload's total (zipfile will not unpack more than
        each part declares)."""
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as zf:
                infos = zf.infolist()
        except zipfile.BadZipFile:
            raise Corrupt(f"{name} is a damaged Excel file", name) from None
        if len(infos) > max(self.limits.max_entries, 1000):
            raise TooLarge(f"{name} has too many parts to be a report", name)
        total = 0
        for info in infos:
            self._check_entry(info, name)
            total += info.file_size
        # Inside an archive the packed workbook was already counted when it was unpacked.
        self._spend(max(total - len(data), 0) if in_archive else total, name)

    # ---- DBF
    def read_dbf(self, data: bytes, name: str) -> RawTable:
        from dbfread import DBF

        path = self.tmp_path(".dbf")
        with open(path, "wb") as fh:
            fh.write(data)
        try:
            table = DBF(path, raw=True, ignore_missing_memofile=True, ignorecase=False)
            fields = [(f.name, f.type) for f in table.fields]
            raw_rows = [list(rec.values()) for rec in table]  # deleted records are left out
        except ValueError as exc:
            raise Unsupported(f"{name}: {exc}", name) from None
        except Exception:
            raise Corrupt(f"{name} is a damaged DBF file", name) from None
        finally:
            try:
                os.remove(path)
            except OSError:
                pass
        for encoding in ("cp1252", "latin-1"):
            try:
                rows = [[_dbf_value(t, v, encoding) for (_, t), v in zip(fields, rec)] for rec in raw_rows]
                break
            except UnicodeDecodeError:
                continue
        header = _dedupe([n for n, _ in fields])
        out_rows = [dict(zip(header, r)) for r in rows if any(r)]
        return RawTable(name, header, out_rows, encoding=encoding, format="dbf")


def _mb(n: int) -> str:
    return f"{n // (1024 * 1024)} MB"


class _Cells:
    """How many cells have been kept so far in one upload."""

    def __init__(self, limits: Limits = DEFAULT_LIMITS):
        self.limit = limits.max_cells
        self.max_columns = limits.max_columns
        self.used = 0

    def spend(self, n: int, source: str) -> None:
        self.used += n
        if self.used > self.limit:
            raise TooLarge(f"{source} has more than {self.limit:,} cells; split it into smaller files", source)

    def keep(self, row: list[str], grid: list[list[str]], source: str) -> None:
        """Add a row to the grid without its trailing blank cells; a blank row is not kept."""
        while row and not row[-1]:
            row.pop()
        if row:
            self.spend(len(row), source)
            grid.append(row)


# --------------------------------------------------------------------------- sniffing


def _sniff(data: bytes) -> str:
    head = data[:8]
    if head[:4] in (_ZIP_LOCAL, _ZIP_END):
        return "xlsx" if _is_xlsx(data) else "zip"
    if head == _OLE:
        return "xls"
    if data[:1024].lstrip().startswith(b"%PDF-"):
        return "pdf"
    if head[:2] == b"MZ":
        return "exe"
    if head[:4] == b"Rar!":
        return "rar"
    if head[:6] == b"7z\xbc\xaf\x27\x1c":
        return "7z"
    if head[:2] == b"\x1f\x8b":
        return "gzip"
    if _looks_dbf(data):
        return "dbf"
    return "text"


def _is_xlsx(data: bytes) -> bool:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            names = set(zf.namelist())
    except (zipfile.BadZipFile, ValueError, EOFError, OSError):
        return False
    return "xl/workbook.xml" in names or ("[Content_Types].xml" in names and any(n.startswith("xl/") for n in names))


def _looks_dbf(data: bytes) -> bool:
    if len(data) < 65 or data[0] not in _DBF_VERSIONS:
        return False
    yy, mm, dd = data[1], data[2], data[3]
    if not (1 <= mm <= 12 and 1 <= dd <= 31) and (yy, mm, dd) != (0, 0, 0):
        return False
    count = int.from_bytes(data[4:8], "little")
    header_len = int.from_bytes(data[8:10], "little")
    record_len = int.from_bytes(data[10:12], "little")
    if header_len < 65 or record_len < 2 or header_len > len(data):
        return False
    if b"\x0d" not in data[32:header_len]:
        return False
    # Records must fit in the file (allowing for a missing end-of-file mark).
    return header_len + count * record_len <= len(data) + 1


def _carve_zip(data: bytes, name: str) -> bytes:
    """The zip inside a self-extracting .exe: from the first local header to the end record."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            zf.infolist()
        return data  # zipfile copes with the program in front by itself
    except (zipfile.BadZipFile, ValueError, EOFError, OSError):
        pass
    start = data.find(_ZIP_LOCAL)
    end = data.rfind(_ZIP_END)
    if start < 0 or end < start:
        raise Unsupported(f"{name} is a program, not a report; we only open the zip inside a self-extracting file "
                          "and there is none", name)
    comment_len = int.from_bytes(data[end + 20:end + 22], "little")
    return data[start:end + 22 + comment_len]


# --------------------------------------------------------------------------- cell values


def _num(value: float) -> str:
    """A spreadsheet number as Excel shows it: at most 15 significant digits (so 0.1 + 0.2 is 0.3
    and 12345678.91 stays 12345678.91), never in exponent form, no trailing zeros."""
    if value != value or value in (float("inf"), float("-inf")):
        return ""
    if float(value).is_integer() and abs(value) < 1e15:
        return str(int(value))
    text = f"{value:.15g}"
    if "e" in text or "E" in text:
        text = format(Decimal(text), "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return "0" if text in ("-0", "", "+0") else text


def _iso(value: datetime | date) -> str:
    if isinstance(value, datetime):
        if value.time() == time(0, 0):
            return value.date().isoformat()
        return value.strftime("%Y-%m-%d %H:%M:%S")
    return value.isoformat()


def cell_text(value: Any) -> str:
    """A spreadsheet value as the text a person would see, dates as ISO."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return _num(value)
    if isinstance(value, (datetime, date)):
        return _iso(value)
    if isinstance(value, time):
        return value.strftime("%H:%M:%S")
    return str(value).strip()


def _dbf_value(ftype: str, raw: bytes, encoding: str) -> str:
    if ftype in ("C", "V"):
        return raw.rstrip(b"\x00 ").decode(encoding).strip()
    if ftype in ("N", "F"):  # as written, less the padding zeros after the point: "4000.00" -> "4000"
        text = raw.strip().strip(b"*").decode("ascii", "replace").strip()
        if "." in text and "e" not in text.lower():
            text = text.rstrip("0").rstrip(".")
            text = "0" if text in ("", "-", "-0", "+0") else text
        return text
    if ftype == "D":
        text = raw.strip().decode("ascii", "replace")
        if text.strip("0") == "":
            return ""
        try:
            return date(int(text[:4]), int(text[4:6]), int(text[6:8])).isoformat()
        except ValueError:
            return text
    if ftype == "L":
        text = raw.strip().decode("ascii", "replace")
        return "" if text == "?" else text
    if ftype == "I" and len(raw) == 4:
        return str(int.from_bytes(raw, "little", signed=True))
    return ""  # memo, general, binary, timestamp: ignored


# --------------------------------------------------------------------------- spreadsheets


def read_xls(data: bytes, name: str, cells: _Cells | None = None) -> list[RawTable]:
    import xlrd

    if b"E\x00n\x00c\x00r\x00y\x00p\x00t\x00e\x00d\x00P\x00a\x00c\x00k\x00a\x00g\x00e" in data[:200_000]:
        raise Unsupported(f"{name} is locked with an Excel password; open it in Excel, save it without the "
                          "password and upload that", name)
    try:
        with open(os.devnull, "w") as quiet:
            book = xlrd.open_workbook(file_contents=data, logfile=quiet, ragged_rows=True)
    except xlrd.biffh.XLRDError as exc:
        if "encrypt" in str(exc).lower():
            raise Unsupported(f"{name} is locked with an Excel password; open it in Excel, save it without the "
                              "password and upload that", name) from None
        raise Corrupt(f"{name} is a damaged Excel file", name) from None
    except Exception:
        raise Corrupt(f"{name} is a damaged Excel file", name) from None
    cells = cells or _Cells()
    tables = []
    try:
        for sheet in book.sheets():
            grid: list[list[str]] = []
            for r in range(sheet.nrows):  # ragged rows: each only as long as its last cell
                n = min(sheet.row_len(r), cells.max_columns)
                if not n:
                    continue
                types, values = sheet.row_types(r, 0, n), sheet.row_values(r, 0, n)
                cells.keep([_xls_value(t, v, book.datemode) for t, v in zip(types, values)], grid, name)
            table = _to_table(grid, name, encoding=getattr(book, "encoding", None), sheet=sheet.name, fmt="xls")
            if table:
                tables.append(table)
    except RtaFileError:
        raise
    except Exception:
        raise Corrupt(f"{name} is a damaged Excel file", name) from None
    finally:
        book.release_resources()
    if not tables:
        raise Corrupt(f"{name} has no rows in any sheet", name)
    return tables


def _xls_value(ctype: int, value: Any, datemode: int) -> str:
    import xlrd

    if ctype == xlrd.XL_CELL_DATE:
        try:
            return _iso(xlrd.xldate_as_datetime(value, datemode))
        except (ValueError, OverflowError, xlrd.xldate.XLDateError):
            return _num(value)
    if ctype == xlrd.XL_CELL_NUMBER:
        return _num(value)
    if ctype == xlrd.XL_CELL_BOOLEAN:
        return "TRUE" if value else "FALSE"
    if ctype == xlrd.XL_CELL_TEXT:
        return str(value).strip()
    return ""  # empty, blank, error


def read_xlsx(data: bytes, name: str, cells: _Cells | None = None) -> list[RawTable]:
    import openpyxl

    cells = cells or _Cells()
    try:
        book = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception:
        raise Corrupt(f"{name} is a damaged Excel file", name) from None
    tables = []
    try:
        for ws in book.worksheets:
            # Do not trust the sheet's <dimension>: some generators write "A1" for a full sheet
            # (columns would be lost), and a far-out one would pad every row to its width.
            ws.reset_dimensions()
            grid: list[list[str]] = []
            for values in ws.iter_rows(values_only=True):  # gap rows come back as ()
                if values:
                    cells.keep([cell_text(v) for v in values[:cells.max_columns]], grid, name)
            table = _to_table(grid, name, encoding="utf-8", sheet=ws.title, fmt="xlsx")
            if table:
                tables.append(table)
    except RtaFileError:
        raise
    except Exception:
        raise Corrupt(f"{name} is a damaged Excel file", name) from None
    finally:
        book.close()
    if not tables:
        raise Corrupt(f"{name} has no rows in any sheet", name)
    return tables


# --------------------------------------------------------------------------- text


def decode_text(data: bytes) -> tuple[str, str]:
    """(text, encoding): BOMs first, then UTF-16 without a BOM, UTF-8, cp1252, latin-1."""
    if data.startswith(b"\xef\xbb\xbf"):
        return data.decode("utf-8-sig", errors="replace"), "utf-8-sig"
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            return data.decode("utf-16"), "utf-16"
        except UnicodeDecodeError:
            raise Corrupt("The file says it is UTF-16 text but is not") from None
    sample = data[:400]
    if len(sample) >= 4:
        odd_nul = sample[1::2].count(0) / max(len(sample[1::2]), 1)
        even_nul = sample[0::2].count(0) / max(len(sample[0::2]), 1)
        for share, enc in ((odd_nul, "utf-16-le"), (even_nul, "utf-16-be")):
            if share > 0.4:
                try:
                    return data.decode(enc), enc
                except UnicodeDecodeError:
                    pass
    for enc in ("utf-8", "cp1252", "latin-1"):
        try:
            return data.decode(enc), enc
        except UnicodeDecodeError:
            continue
    raise Corrupt("The text cannot be read")  # latin-1 never fails; kept for completeness


def _strip_quotes(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] == "'":
        return value[1:-1].strip()
    return value


def _pick_delimiter(lines: list[str], name: str) -> str | None:
    best, best_score = None, (0, 0)
    for d in (",", "\t", "|", ";"):
        counts = [n for n in (len(_split_line(ln, d, name)) for ln in lines) if n > 1]
        if not counts:
            continue
        mode = max(set(counts), key=lambda n: (counts.count(n), n))
        score = (counts.count(mode) * mode, mode)
        if score > best_score:
            best, best_score = d, score
    return best


class _HtmlTable(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.rows: list[list[str]] = []
        self._row: list[str] | None = None
        self._cell: list[str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "tr":
            self._row = []
        elif tag in ("td", "th") and self._row is not None:
            self._cell = []
        elif tag == "br" and self._cell is not None:
            self._cell.append(" ")

    def handle_endtag(self, tag: str) -> None:
        if tag in ("td", "th") and self._row is not None and self._cell is not None:
            self._row.append(re.sub(r"\s+", " ", "".join(self._cell)).strip())
            self._cell = None
        elif tag == "tr" and self._row is not None:
            if self._cell is not None:
                self.handle_endtag("td")
            self.rows.append(self._row)
            self._row = None

    def handle_data(self, data: str) -> None:
        if self._cell is not None:
            self._cell.append(data)


def read_text(data: bytes, name: str, cells: _Cells | None = None) -> list[RawTable]:
    cells = cells or _Cells()
    text, encoding = decode_text(data)
    if "\x00" in text or sum(ch < " " and ch not in "\t\r\n\f" for ch in text[:4000]) > 40:
        raise Unsupported(f"{name} is not a file type we read (DBF, XLS, XLSX, CSV, text, zip or PDF)", name)
    head = text[:4000].lstrip().lower()
    if head.startswith(("<", "﻿<")) and "<table" in text[:200_000].lower():
        parser = _HtmlTable()
        parser.feed(text)
        parser.close()
        cells.spend(sum(len(r) for r in parser.rows), name)
        table = _to_table(parser.rows, name, encoding=encoding, fmt="html")
        if not table:
            raise Unsupported(f"{name} is a web page without a table we can read", name)
        return [table]

    # Registrar text feeds are one record to a line, so each line is split on its own: a stray
    # quote ("12\" ROAD") can spoil at most its own line, never swallow the rest of the file.
    lines = [line for line in _LINE_BREAK.split(text) if line.strip()]
    if not lines:
        raise Corrupt(f"{name} is empty", name)
    sample = lines[:HEADER_SCAN_ROWS + 30]
    delimiter = _pick_delimiter(sample, name)
    if delimiter is None:
        raise Unsupported(f"{name} does not look like a comma, tab, pipe or semicolon separated file", name)
    split = _split_line
    if _single_quoted_file(sample, delimiter, name):
        split = _split_single_quoted
    grid: list[list[str]] = []
    for line in lines:
        cells.keep([_strip_quotes(c) for c in split(line, delimiter, name)], grid, name)
    table = _to_table(grid, name, encoding=encoding, fmt="csv")
    if not table:
        raise Corrupt(f"{name} has a header but no rows", name)
    return [table]


_LINE_BREAK = re.compile(r"\r\n|\r|\n")


def _split_line(line: str, d: str, name: str) -> list[str]:
    """One line split on `d`, with double quotes around a cell honoured. With an odd number of
    double quotes the line has a stray one, so it is split on the delimiter alone."""
    try:
        if line.count('"') % 2:
            cells = next(csv.reader((line,), delimiter=d, quoting=csv.QUOTE_NONE), [])
            return [_unquote_double(c) for c in cells]
        return next(csv.reader((line,), delimiter=d), [])
    except csv.Error:
        raise Corrupt(f"{name} has a line that cannot be read (a cell longer than 128 KB?)", name) from None


def _unquote_double(cell: str) -> str:
    s = cell.strip()
    if len(s) >= 2 and s[0] == s[-1] == '"':
        return s[1:-1].replace('""', '"')
    return cell


def _split_single_quoted(line: str, d: str, name: str = "") -> list[str]:
    """Split a line whose cells are wrapped in single quotes ('1','D'SOUZA','O'BRIEN, JOHN').
    A quoted cell ends only at a quote followed by the delimiter or the end of the line, so an
    apostrophe inside a name survives. Cells without quotes are split on the delimiter."""
    out: list[str] = []
    i, n = 0, len(line)
    while True:
        j = i
        while j < n and line[j] == " ":
            j += 1
        if j < n and line[j] == "'":
            k = j + 1
            while (k := line.find("'", k)) >= 0:
                m = k + 1
                while m < n and line[m] == " ":
                    m += 1
                if m >= n or line[m] == d:
                    break
                k += 1
            if k >= 0:
                out.append(line[j + 1:k])
                if m >= n:
                    return out
                i = m + 1
                continue
        k = line.find(d, i)  # not quoted, or a quote never closed: up to the next delimiter
        if k < 0:
            out.append(line[i:])
            return out
        out.append(line[i:k])
        i = k + 1


def _single_quoted_file(sample: list[str], d: str, name: str) -> bool:
    """Whether cells are wrapped in single quotes: decided by the header row (wherever it sits
    among the first 20 lines) or by most of the sample's lines, never by a title line alone."""

    def quoted(line: str) -> bool:
        s = line.strip()
        return len(s) >= 2 and s[0] == s[-1] == "'" and len(_split_single_quoted(s, d)) >= 2

    grid = [[_strip_quotes(c) for c in _split_line(line, d, name)] for line in sample]
    at = find_header(grid)
    if at is not None and quoted(sample[at]):
        return True
    multi = [line for line, row in zip(sample, grid) if len(row) > 1]
    return bool(multi) and sum(quoted(line) for line in multi) >= 0.6 * len(multi)


# --------------------------------------------------------------------------- grid -> table


_NUMBERISH = re.compile(r"^[-+(]?[\d,]*\.?\d+\)?%?$|^\d{1,4}[-/.]\d{1,2}[-/.]\d{1,4}$|^\d{4}-\d{2}-\d{2}")


def find_header(grid: list[list[str]]) -> int | None:
    """Which of the first 20 non-blank rows is the header: most known column names, else the first
    row that is wide and made of words rather than numbers. None when no row has two cells."""
    best_i, best = None, -1
    seen = 0
    for i, row in enumerate(grid):
        cells = [c.strip() for c in row if c and c.strip()]
        if not cells:
            continue
        seen += 1
        if seen > HEADER_SCAN_ROWS:
            break
        if len(cells) < 2:
            continue
        known = sum(1 for c in cells if norm_header(c) in KNOWN_COLUMNS)
        wordy = sum(1 for c in cells if not _NUMBERISH.match(c))
        # One known name can be a value ("UNITS" in a notes sheet); two or more make a header.
        score = (known * 1000 if known >= 2 else 0) + (len(cells) if wordy >= 0.7 * len(cells) else 0)
        if score > best:
            best_i, best = i, score
    return best_i


def _dedupe(names: list[str]) -> list[str]:
    out: list[str] = []
    seen: dict[str, int] = {}
    for i, name in enumerate(names):
        name = name.strip() or f"COLUMN_{i + 1}"
        key = name.upper()
        if key in seen:
            seen[key] += 1
            name = f"{name}_{seen[key]}"
        else:
            seen[key] = 1
        out.append(name)
    return out


def _to_table(grid: list[list[str]], name: str, *, encoding: str | None, fmt: str,
              sheet: str | None = None) -> RawTable | None:
    at = find_header(grid)
    if at is None:
        return None
    header_cells = [c.strip() for c in grid[at]]
    body = [row for row in grid[at + 1:] if any(c.strip() for c in row)]
    width = len(header_cells)
    for row in body:  # data past the last named column gets a made-up name
        last = max((j for j, c in enumerate(row) if c.strip()), default=-1)
        width = max(width, last + 1)
    used = [any(j < len(row) and row[j].strip() for row in body) for j in range(width)]
    keep = [j for j in range(width) if (j < len(header_cells) and header_cells[j]) or used[j]]
    header = _dedupe([header_cells[j] if j < len(header_cells) and header_cells[j] else f"COLUMN_{j + 1}"
                      for j in keep])
    rows = [{h: (row[j].strip() if j < len(row) else "") for h, j in zip(header, keep)} for row in body]
    return RawTable(name, header, rows, encoding=encoding, sheet=sheet, format=fmt)
