"""Keeping a firm's raw files: checks, storage, duplicates, access, download links and retention.

`save_file` is the one way in. It
- refuses a file over its kind's size cap (`SIZE_CAPS`) or of a type the kind does not take,
  judging the type from the bytes (`sniff`), never from the name or the browser's claim;
- reports an exact duplicate (same SHA-256, same firm, kind and client) and by default hands back
  the file already kept instead of storing the bytes twice;
- writes the bytes through the storage backend (temp file then rename on disk) and adds the
  `stored_files` row in the caller's transaction (the caller commits).

`visible_file` is the one way out: a file of the caller's firm that the caller may see, or 404.
`due_for_purge` / `purge` are for the lifecycle job, which removes bytes past `retention_until`.
"""

from __future__ import annotations

import hashlib
import io
import re
import zipfile
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from types import EllipsisType

import jwt
from fastapi import HTTPException
from sqlalchemy import Select, func, or_, select
from sqlalchemy.orm import Session

from ..config import settings
from ..deps import allowed_client_ids
from ..model_parts.files import FILE_KINDS, FILE_SOURCES, StoredFile
from ..models import User
from ..services import access
from ..services.access import OFFICE_ROLES
from .storage import Storage, get_storage, make_key, storage_settings

MB = 1024 * 1024

SIZE_CAPS: dict[str, int] = {
    "rta_raw": 50 * MB,
    "cas_pdf": 15 * MB,
    "export": 100 * MB,
    "logo": 1 * MB,
    "document": 20 * MB,
    "invoice": 5 * MB,
    "inbound_mime": 40 * MB,
}

PDF, PNG, JPEG, WEBP, GIF = "application/pdf", "image/png", "image/jpeg", "image/webp", "image/gif"
ZIP, XLSX, DOCX, PPTX = (
    "application/zip",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation",
)
XLS, OLE, DBF = "application/vnd.ms-excel", "application/x-ole-storage", "application/x-dbf"
CSV, TEXT, JSON, EMAIL = "text/csv", "text/plain", "application/json", "message/rfc822"
HTML, SVG, XML, BINARY = "text/html", "image/svg+xml", "application/xml", "application/octet-stream"
# What registrars send besides plain tables: an ".xls" that is really an HTML table or an XML
# Spreadsheet 2003, and a self-extracting .exe with a zip inside. Kept only as registrar files and
# always served as an opaque download (see `served_type`), never rendered or run.
SHEET_MARKUP, EXE = "application/vnd.ms-excel; format=markup", "application/x-msdownload"

LABELS = {
    PDF: "a PDF", PNG: "a PNG image", JPEG: "a JPEG image", WEBP: "a WebP image", GIF: "a GIF image",
    ZIP: "a ZIP archive", XLSX: "an Excel file (.xlsx)", DOCX: "a Word file (.docx)", PPTX: "a PowerPoint file",
    XLS: "an Excel file (.xls)", OLE: "an old Office file", DBF: "a DBF file", CSV: "a CSV file",
    TEXT: "a text file", JSON: "a JSON file", EMAIL: "an email", HTML: "a web page", SVG: "an SVG image",
    XML: "an XML file", BINARY: "an unknown kind of file", SHEET_MARKUP: "an Excel file saved as a web page",
    EXE: "a self-extracting archive",
}

ALLOWED: dict[str, frozenset[str]] = {
    "rta_raw": frozenset({ZIP, XLSX, XLS, OLE, DBF, CSV, TEXT, SHEET_MARKUP, PDF, EXE}),
    "cas_pdf": frozenset({PDF}),
    "export": frozenset({CSV, TEXT, XLSX, PDF, ZIP, JSON}),
    "logo": frozenset({PNG, JPEG, WEBP}),
    "document": frozenset({PDF, PNG, JPEG, WEBP, XLSX, XLS, OLE, DOCX, ZIP, CSV, TEXT}),
    "invoice": frozenset({PDF}),
    "inbound_mime": frozenset({EMAIL, TEXT}),
}

# Kinds that may be tied to one client (client_id). Registrar files, logos and exports belong to
# the whole firm: a registrar file holds every investor's folios, so it is never a client's.
CLIENT_KINDS = frozenset({"cas_pdf", "document", "invoice", "inbound_mime"})
# Kinds an investor may ever see, even when tied to their own family.
INVESTOR_KINDS = ("cas_pdf", "document")
# Types served as an opaque download whatever was sniffed, so no browser renders or runs them.
OPAQUE_TYPES = frozenset({SHEET_MARKUP, EXE, HTML, SVG, XML})

# The office menu (access.MENUS key) whose rights a kind sits under: seeing it needs View there and
# opening it through /api/files needs Export there. Every other kind is the Clients menu's.
KIND_MENU = {"rta_raw": "rta", "inbound_mime": "rta", "invoice": "settings", "logo": "settings"}
# Kinds never served through /api/files: an export ZIP (the whole firm, or one investor's data) has its own
# route, /api/data/exports, which lets only the person who asked (or a partner) open it.
NOT_SERVED = ("export",)

KIND_NAMES = {
    "rta_raw": "registrar file", "cas_pdf": "CAS statement", "export": "export", "logo": "logo",
    "document": "document", "invoice": "invoice", "inbound_mime": "email",
}

# How long a kind is kept when the caller says nothing. None keeps it until someone deletes it.
DEFAULT_RETENTION: dict[str, timedelta | None] = {
    "rta_raw": None,
    "cas_pdf": timedelta(days=90),
    "export": timedelta(days=30),
    "logo": None,
    "document": None,
    "invoice": None,
    "inbound_mime": timedelta(days=90),
}
DELETE_GRACE = timedelta(days=7)  # a deleted file's bytes stay this long before the purge


class FileRejected(ValueError):
    """The file cannot be kept; the message says why in plain words."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


# ---------------------------------------------------------------- sniffing

_DBF_VERSIONS = {0x02, 0x03, 0x04, 0x05, 0x30, 0x31, 0x32, 0x43, 0x63, 0x83, 0x8B, 0x8E, 0xCB, 0xF5, 0xFB}
_MAIL_HEADERS = {
    "from", "to", "cc", "subject", "date", "received", "message-id", "mime-version", "return-path",
    "delivered-to", "content-type", "reply-to", "dkim-signature", "authentication-results", "x-mailer",
}
_HEADER_LINE = re.compile(rb"^([A-Za-z0-9-]{1,60}):[ \t]?")


def _looks_dbf(data: bytes) -> bool:
    if len(data) < 65 or data[0] not in _DBF_VERSIONS:
        return False
    month, day = data[2], data[3]
    if not (1 <= month <= 12 and 1 <= day <= 31):
        return False
    header_len = int.from_bytes(data[8:10], "little")
    record_len = int.from_bytes(data[10:12], "little")
    if header_len < 65 or record_len < 1 or header_len > len(data):
        return False
    # field descriptors are 32 bytes each from offset 32, ended by 0x0D
    for pos in range(32, header_len, 32):
        if data[pos] == 0x0D:
            return pos > 32
        name = data[pos:pos + 11].split(b"\x00", 1)[0]
        if not name or not all(48 <= b <= 57 or 65 <= b <= 90 or 97 <= b <= 122 or b == 95 for b in name):
            return False
    return False


def _zip_type(data: bytes) -> str:
    try:
        names = zipfile.ZipFile(io.BytesIO(data)).namelist()
    except (zipfile.BadZipFile, ValueError, OSError):
        return BINARY
    if "[Content_Types].xml" in names:
        if any(n.startswith("xl/") for n in names):
            return XLSX
        if any(n.startswith("word/") for n in names):
            return DOCX
        if any(n.startswith("ppt/") for n in names):
            return PPTX
    return ZIP


_SHEET_MARKERS = ("<table", "urn:schemas-microsoft-com:office:spreadsheet", "urn:schemas-microsoft-com:office:excel")


def _utf16(sample: bytes) -> str | None:
    """UTF-16 text (with a BOM, or without one when every other byte is zero), or None."""
    if sample[:2] in (b"\xff\xfe", b"\xfe\xff"):
        enc = "utf-16"
    elif len(sample) >= 4:
        odd, even = sample[1::2], sample[0::2]
        if odd.count(0) > 0.4 * len(odd):
            enc = "utf-16-le"
        elif even.count(0) > 0.4 * len(even):
            enc = "utf-16-be"
        else:
            return None
    else:
        return None
    body = sample[: len(sample) // 2 * 2]
    for cut in (0, 2):  # the sample may end inside a surrogate pair
        try:
            text = body[: len(body) - cut].decode(enc)
            break
        except UnicodeDecodeError:
            continue
    else:
        return None
    text = text.lstrip("\ufeff")
    controls = sum(1 for ch in text if ch < " " and ch not in "\t\r\n\f")
    return text if "\x00" not in text and controls <= 0.01 * max(len(text), 1) else None


def _text(sample: bytes) -> str | None:
    """The sample as text, or None when it is binary. UTF-16 (registrar exports from Windows) is
    read as text too."""
    if sample[:2] in (b"\xff\xfe", b"\xfe\xff") or b"\x00" in sample:
        return _utf16(sample)
    try:
        return sample.decode("utf-8")
    except UnicodeDecodeError as e:
        if e.start >= len(sample) - 3 and e.reason in ("unexpected end of data",):
            return sample[: e.start].decode("utf-8", errors="strict")
    # Windows-1252 / Latin-1 exports from older registrar software
    printable = sum(1 for b in sample if b in (9, 10, 13) or 32 <= b <= 126 or b >= 160)
    return sample.decode("latin-1") if printable >= 0.97 * len(sample) else None


def _looks_email(sample: bytes) -> bool:
    head = sample.split(b"\r\n\r\n", 1)[0].split(b"\n\n", 1)[0]
    lines = [ln for ln in head.splitlines() if ln and ln[:1] not in (b" ", b"\t")]
    if not lines or not _HEADER_LINE.match(lines[0]):
        return False
    names = set()
    for ln in lines:
        m = _HEADER_LINE.match(ln)
        if not m:
            return False
        names.add(m.group(1).decode().lower())
    return len(names & _MAIL_HEADERS) >= 2 and bool(names & {"from", "received", "mime-version", "message-id"})


def sniff(data: bytes) -> str:
    """The media type of `data`, judged from its first bytes. The name and the browser's claim are ignored."""
    if not data:
        return BINARY
    head = data[:16]
    if head.startswith(b"%PDF-"):
        return PDF
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return PNG
    if head.startswith(b"\xff\xd8\xff"):
        return JPEG
    if head[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return WEBP
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return GIF
    if head[:4] in (b"PK\x03\x04", b"PK\x05\x06"):
        return _zip_type(data)
    if head[:8] == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
        return XLS if b"W\x00o\x00r\x00k\x00b\x00o\x00o\x00k\x00" in data[:65536] else OLE
    if head[:2] == b"MZ":
        return EXE  # a Windows program; registrars send self-extracting zips. Never run.
    if _looks_dbf(data):
        return DBF
    sample = data[:8192]
    text = _text(sample)
    if text is None:
        return BINARY
    start = text.lstrip("\ufeff \t\r\n").lower()
    if start.startswith("<"):
        if "<svg" in start[:2048]:
            return SVG
        # an ".xls" that is really a web-page table or an XML Spreadsheet 2003; the table may come
        # after a long <head>, so look further than the sample
        wide = start if len(data) <= len(sample) else (_text(data[:65536]) or start).lower()
        if any(marker in wide for marker in _SHEET_MARKERS):
            return SHEET_MARKUP
        if any(tag in start[:2048] for tag in ("<html", "<!doctype html", "<script", "<body", "<iframe")):
            return HTML
        return XML
    if _looks_email(sample.lstrip(b"\xef\xbb\xbf")):
        return EMAIL
    if start[:1] in ("{", "["):
        return JSON
    first = start.split("\n", 1)[0]
    if any(sep in first for sep in (",", "|", "\t", ";")):
        return CSV
    return TEXT


# ---------------------------------------------------------------- names

def clean_name(filename: str | None, fallback: str = "file") -> str:
    """The last path part, control characters removed, at most 200 characters. Display only:
    never used to build a path or a storage key."""
    name = (filename or "").replace("\\", "/").rsplit("/", 1)[-1]
    name = "".join(ch for ch in name if ch.isprintable() and ch not in '"<>').strip(" .")
    if len(name) > 200:
        stem, dot, ext = name.rpartition(".")
        name = (stem[: 190] + dot + ext[:9]) if dot and len(ext) < 10 else name[:200]
    return name or fallback


# ---------------------------------------------------------------- saving

@dataclass
class Saved:
    file: StoredFile
    created: bool  # False when an existing file was handed back
    duplicate_of: StoredFile | None  # the earlier file with the same bytes, if any

    @property
    def duplicate(self) -> bool:
        return self.duplicate_of is not None


def served_type(content_type: str) -> str:
    """The Content-Type a download is sent with: markup and programs go out as opaque bytes."""
    return BINARY if content_type in OPAQUE_TYPES else content_type


def check_client_kind(kind: str, client_id: int | None) -> None:
    if client_id is not None and kind not in CLIENT_KINDS:
        raise FileRejected(f"A {KIND_NAMES.get(kind, 'file')} belongs to the whole firm and cannot be tied to a client.")


def check_bytes(kind: str, data: bytes) -> str:
    """The sniffed type, or FileRejected when the size or the type is wrong for the kind."""
    if kind not in FILE_KINDS:
        raise FileRejected("Unknown file kind")
    if not data:
        raise FileRejected("The file is empty")
    cap = SIZE_CAPS[kind]
    if len(data) > cap:
        raise FileRejected(f"A {KIND_NAMES[kind]} can be at most {cap // MB} MB; this one is larger.", 413)
    ctype = sniff(data)
    if ctype not in ALLOWED[kind]:
        allowed = sorted({LABELS[t] for t in ALLOWED[kind] if t != OLE})
        listed = allowed[0] if len(allowed) == 1 else ", ".join(allowed[:-1]) + " or " + allowed[-1]
        raise FileRejected(f"A {KIND_NAMES[kind]} must be {listed}; this file looks like {LABELS[ctype]}.", 415)
    return ctype


def find_duplicate(db: Session, firm_id: int, kind: str, sha256: str, client_id: int | None) -> StoredFile | None:
    """The earliest live file of this firm and kind with these exact bytes, for the same client
    (or for no client), so a duplicate is never reported across clients."""
    q = select(StoredFile).where(
        StoredFile.firm_id == firm_id, StoredFile.kind == kind, StoredFile.sha256 == sha256,
        StoredFile.deleted_at.is_(None), StoredFile.purged_at.is_(None),
        StoredFile.client_id.is_(None) if client_id is None else StoredFile.client_id == client_id,
    )
    return db.scalars(q.order_by(StoredFile.id).limit(1)).first()


def save_file(
    db: Session,
    *,
    firm_id: int,
    kind: str,
    data: bytes,
    original_name: str | None,
    source: str = "upload",
    created_by: int | None = None,
    client_id: int | None = None,
    retention_until: datetime | None | EllipsisType = ...,
    on_duplicate: str = "reuse",
    storage: Storage | None = None,
) -> Saved:
    """Check, store and record one file. `on_duplicate`: "reuse" hands back the file already kept
    (nothing is written), "keep" stores a second copy, "reject" raises FileRejected (409).
    `retention_until` defaults by kind (DEFAULT_RETENTION); pass None to keep for good.
    The caller commits; if it rolls back, the bytes stay behind as an orphan (see `orphan_keys`)."""
    if source not in FILE_SOURCES:
        raise FileRejected("Unknown file source")
    if on_duplicate not in ("reuse", "keep", "reject"):
        raise ValueError("on_duplicate must be reuse, keep or reject")
    ctype = check_bytes(kind, data)
    check_client_kind(kind, client_id)
    digest = hashlib.sha256(data).hexdigest()
    earlier = find_duplicate(db, firm_id, kind, digest, client_id)
    if earlier is not None:
        if on_duplicate == "reuse":
            return Saved(earlier, created=False, duplicate_of=earlier)
        if on_duplicate == "reject":
            raise FileRejected(f"This {KIND_NAMES[kind]} was already uploaded as {earlier.original_name}.", 409)
    if retention_until is ...:
        keep = DEFAULT_RETENTION[kind]
        retention_until = datetime.now(UTC) + keep if keep else None
    storage = storage or get_storage()
    key = make_key(firm_id, kind)
    storage.put(key, data, ctype)
    row = StoredFile(
        firm_id=firm_id, kind=kind, original_name=clean_name(original_name, KIND_NAMES[kind]), content_type=ctype,
        size=len(data), sha256=digest, backend=storage.name, storage_key=key, source=source, created_by=created_by,
        client_id=client_id, retention_until=retention_until,
    )
    try:
        db.add(row)
        db.flush()
    except Exception:
        storage.delete(key)
        raise
    return Saved(row, created=True, duplicate_of=earlier)


def read_bytes(row: StoredFile) -> bytes:
    """The file's bytes. For server-side work (importers); callers have already checked access."""
    return get_storage(row.backend).get(row.storage_key)


# ---------------------------------------------------------------- access

def is_office(user: User) -> bool:
    return user.role in OFFICE_ROLES


def kind_menu(kind: str) -> str:
    return KIND_MENU.get(kind, "clients")


def visible_query(db: Session, user: User) -> Select:
    """Live files the caller may see. The firm's team sees the firm's files of every kind whose menu
    (`KIND_MENU`) its role may view, never an export ZIP (`NOT_SERVED`); an investor sees CAS statements
    and documents about their own clients (themself or their family) and those they uploaded, never a
    firm-wide kind (a registrar file holds every investor's data)."""
    if user.firm_id is None:
        return select(StoredFile).where(False)
    q = select(StoredFile).where(
        StoredFile.firm_id == user.firm_id, StoredFile.deleted_at.is_(None), StoredFile.purged_at.is_(None)
    )
    if is_office(user):
        rights = access.rights_for(db, user)
        hidden = list(NOT_SERVED)
        if rights is not None:
            hidden += [k for k in FILE_KINDS if k not in hidden and "view" not in rights.get(kind_menu(k), set())]
        return q.where(StoredFile.kind.not_in(hidden))
    if user.role != "client":
        return q.where(False)
    q = q.where(StoredFile.kind.in_(INVESTOR_KINDS))
    allowed = allowed_client_ids(db, user) or []
    mine = StoredFile.created_by == user.id
    # vault documents the office has not shared stay hidden (imported here: documents imports this module)
    from ..services.documents import investor_file_filter

    return q.where(or_(mine, StoredFile.client_id.in_(allowed)) if allowed else mine).where(investor_file_filter(user.id))


def visible_file(db: Session, user: User, file_id: int) -> StoredFile:
    row = db.scalars(visible_query(db, user).where(StoredFile.id == file_id)).first()
    if row is None:
        raise HTTPException(404, "File not found")
    return row


def check_may_open(db: Session, user: User, row: StoredFile) -> None:
    """Opening a file through /api/files is a download, so an office login needs Export on the kind's menu
    (an investor's own files were already limited by `visible_query`)."""
    if is_office(user):
        menu = kind_menu(row.kind)
        if not access.can(db, user, menu, "export"):
            raise HTTPException(403, access.refusal(menu, "export"))


def in_support_session(request) -> bool:
    """Whether a platform person is acting as the signed-in login (imported here: impersonation imports deps)."""
    from ..services import impersonation

    return impersonation.impersonator_of(request) is not None


def no_direct_links_in_support(request) -> None:
    """A signed storage address (an S3 presigned URL) never passes back through the API, so the PANs in the
    file could not be masked: a support session gets no file links or direct file downloads at all
    (/api/files, the document vault and data exports all call this)."""
    from .. import crypto_fields

    if in_support_session(request):
        raise HTTPException(403, crypto_fields.NOT_IN_SUPPORT)


AUDIENCE = "file-download"


def download_token(row: StoredFile, user: User, seconds: int | None = None) -> tuple[str, datetime]:
    """A short-lived token for one file, one user and one firm."""
    expires = datetime.now(UTC) + timedelta(seconds=seconds or storage_settings().download_link_seconds)
    claims = {"f": row.id, "u": user.id, "firm": row.firm_id, "sha": row.sha256[:16], "exp": expires, "aud": AUDIENCE}
    return jwt.encode(claims, settings.jwt_secret, algorithm="HS256"), expires


def check_download_token(token: str, row: StoredFile, user: User) -> bool:
    try:
        claims = jwt.decode(token, settings.jwt_secret, algorithms=["HS256"], audience=AUDIENCE)
    except jwt.PyJWTError:
        return False
    return (
        claims.get("f") == row.id and claims.get("u") == user.id and claims.get("firm") == row.firm_id == user.firm_id
        and claims.get("sha") == row.sha256[:16]
    )


# ---------------------------------------------------------------- deleting and retention

def soft_delete(db: Session, row: StoredFile, now: datetime | None = None) -> None:
    """Hide the file now; its bytes go at the next purge after DELETE_GRACE."""
    now = now or datetime.now(UTC)
    if row.deleted_at is None:
        row.deleted_at = now
    until = now + DELETE_GRACE
    if row.retention_until is None or row.retention_until > until:
        row.retention_until = until
    db.flush()


def due_for_purge(db: Session, now: datetime | None = None, limit: int = 500, firm_id: int | None = None) -> list[StoredFile]:
    """Files whose `retention_until` has passed and whose bytes are still kept, oldest first.
    The lifecycle job calls `purge` on each (deleted files are included: deleting shortens retention)."""
    now = now or datetime.now(UTC)
    q = select(StoredFile).where(
        StoredFile.purged_at.is_(None), StoredFile.retention_until.is_not(None), StoredFile.retention_until <= now
    )
    if firm_id is not None:
        q = q.where(StoredFile.firm_id == firm_id)
    return list(db.scalars(q.order_by(StoredFile.retention_until, StoredFile.id).limit(limit)))


def purge(db: Session, row: StoredFile, now: datetime | None = None) -> None:
    """Remove the bytes and mark the row purged (the row stays as a record). The caller commits."""
    now = now or datetime.now(UTC)
    get_storage(row.backend).delete(row.storage_key)
    row.deleted_at = row.deleted_at or now
    row.purged_at = now
    db.flush()


def duplicate_groups(db: Session, firm_id: int) -> list[dict]:
    """Live files of one firm stored more than once with the same bytes (same kind)."""
    q = (
        select(StoredFile.kind, StoredFile.sha256, func.count().label("n"), func.array_agg(StoredFile.id).label("ids"))
        .where(StoredFile.firm_id == firm_id, StoredFile.deleted_at.is_(None), StoredFile.purged_at.is_(None))
        .group_by(StoredFile.kind, StoredFile.sha256)
        .having(func.count() > 1)
        .order_by(func.count().desc())
    )
    return [{"kind": r.kind, "sha256": r.sha256, "count": r.n, "file_ids": sorted(r.ids)} for r in db.execute(q)]


def orphan_keys(db: Session, keys: list[str]) -> list[str]:
    """Of `keys` found in a backend, those no row points at (bytes left by a rolled-back save)."""
    known = set(db.scalars(select(StoredFile.storage_key).where(StoredFile.storage_key.in_(keys))))
    return [k for k in keys if k not in known]
