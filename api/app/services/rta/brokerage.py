"""Brokerage files from the registrars: CAMS WBR77 and KFintech MFSD205 / 206 / 207 / 208.

    batch, job = queue_stored_file(db, firm_id, stored_file_id, user_id=user.id)
    db.commit()                       # the `brokerage.ingest` job then runs `run_batch`

What happens to a file
- Its bytes come from `stored_files` (kind rta_raw) of the same firm. It is opened with the firm's
  own zip passwords by the registrar readers, and every table in it is looked at.
- A table that is another registrar feed (transactions, investor master …) is left out.
- No public column list exists for these reports, so a table is read through a firm *layout
  profile*: which column holds the folio, the brokerage, the period and so on. The first file of a
  layout stops at `needs_mapping` with a suggested mapping (from the column names below); once a
  person confirms it (`save_mapping`) the profile is kept, and every later file whose columns fit
  it is read straight away. Columns the mapping does not use are kept in each line's `raw`
  (personal details such as PAN, phone, email, address and bank account are dropped).
- Each row becomes a `brokerage_lines` row with a type (upfront, trail, incentive, clawback) and a
  status (paid, unpaid, forfeited). A clawback is stored negative, so it reduces every total.
  Rows under a broker code that is not one of the firm's ARNs are set aside, not imported.
- Lines are deduplicated per firm by `dedupe_key` (registrar, ARN, folio, scheme, transaction
  number and date, type, period and amount; identical rows in one table are told apart by their
  order), so importing the same file again adds nothing. A line another report wrote under another
  key (the unpaid MFSD208 line the MFSD205 file now pays) is found by its `identity`, which leaves
  out what changes on payment; it is updated when it was not paid and now is, and the paying batch
  owns it. `brokerage_line_batches` records every batch that brought each line, so deleting one
  file keeps the lines another file still holds.
- A mapping saved for one file is used for that file whatever the guess was, and every other file
  waiting for a mapping that the firm's layouts now cover is queued at the same time.
- The monthly `brokerage` table the business pages read is rebuilt for every month the file
  touches (`rollup`): that month's rows, the seeded demo rows included, are replaced by the sum of
  the firm's paid lines (gross brokerage, clawbacks taken off) by ARN, AMC, scheme, client and type.
  Lines whose AMC is not known cannot be placed there and are counted as `not_counted`.

The layouts' column names and what each KFintech report holds are written from the registrars'
distributor report lists as remembered, and HAVE NOT BEEN CHECKED AGAINST REAL FILES; the mapping
step exists so a real file never depends on those guesses.
"""

from __future__ import annotations

import hashlib
import logging
import re
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

from sqlalchemy import and_, case, delete, func, insert, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from ...integrations.filestore import read_bytes, soft_delete
from ...integrations.storage import NotStored
from ...jobs import enqueue
from ...jobs.registry import Stopped
from ...model_parts.brokerage_files import BrokerageBatch, BrokerageLayoutProfile, BrokerageLine, BrokerageLineBatch
from ...model_parts.files import StoredFile
from ...model_parts.rta_intake import RtaPassword, RtaUploadFile
from ...models import Amc, Arn, Brokerage, Client, Folio, RtaUpload, Scheme
from ..scheme_match import SchemeMatcher
from .detect import detect_feed
from .feed_common import cell_text, layout_of, lock_firm, norm, parse_amount, parse_date, words
from .readers import RawTable, RtaFileError, WrongPassword, open_upload
from .transactions import arn_key

log = logging.getLogger(__name__)

KIND = "brokerage.ingest"  # the job kind the RTA import routes brokerage tables to
ZERO = Decimal("0")
DONE = ("processed", "partial")
RUNNING = ("queued", "processing")
SAMPLE_ROWS = 3
SAMPLE_CELL = 60
LOG_CAP = 300
UNMATCHED_CAP = 200
PROFILE_FIT = 0.6  # share of columns a file must have in common with a profile's to use it
CHUNK = 1000


class BrokerageError(Exception):
    """The request is refused: not this firm's file or batch, a mapping that does not fit."""


class _Failed(Exception):
    def __init__(self, message: str, extra: dict | None = None):
        super().__init__(message)
        self.extra = extra or {}


class _RowError(Exception):
    pass


def _now() -> datetime:
    return datetime.now(UTC)


# ---------------------------------------------------------------- layouts and fields

@dataclass(frozen=True)
class Layout:
    code: str
    rta: str  # CAMS | KFINTECH | "" (either)
    name: str
    default_type: str = "upfront"
    default_status: str = "paid"


LAYOUTS: dict[str, Layout] = {lay.code: lay for lay in (
    Layout("WBR77", "CAMS", "CAMS WBR77 brokerage details"),
    Layout("MFSD205", "KFINTECH", "KFintech MFSD205 brokerage paid, line by line"),
    Layout("MFSD206", "KFINTECH", "KFintech MFSD206 trail brokerage", "trail"),
    Layout("MFSD207", "KFINTECH", "KFintech MFSD207 brokerage recovered (clawback)", "clawback"),
    Layout("MFSD208", "KFINTECH", "KFintech MFSD208 brokerage not paid", "upfront", "unpaid"),
    Layout("OTHER", "", "Another brokerage report"),
)}
RTAS = ("CAMS", "KFINTECH")


@dataclass(frozen=True)
class Field:
    key: str
    label: str
    aliases: tuple[str, ...]
    hint: str = ""


# Served in this order, and a column one field has taken is never offered to a later one.
FIELDS: tuple[Field, ...] = (
    Field("folio", "Folio", ("FOLIO_NO", "FOLIONO", "FOLIO", "Folio Number", "Folio No", "Account Number", "ACNO",
                             "TD_ACNO")),
    Field("arn", "ARN (broker code)", ("BROK_CODE", "BROKCODE", "BROKER_CODE", "ARN_NO", "ARN", "ARN Code", "Agent Code",
                                       "Broker Code", "TD_AGENT", "AGENT_CODE")),
    Field("sub_broker", "Sub-broker code", ("SUBBROKER", "SUB_BROKER", "SUB_BROK", "SUBBROK", "Sub Broker",
                                            "Sub Broker Code", "Sub Broker ARN")),
    Field("euin", "EUIN", ("EUIN", "EUIN_NO", "EUIN Code")),
    Field("amc", "AMC code or name", ("AMC_CODE", "AMCCODE", "AMC", "AMC Code", "AMC Name", "Fund", "Fund Code")),
    Field("scheme_code", "Scheme code", ("PRODCODE", "PROD_CODE", "PRODUCT", "SCHEME_CODE", "SCH_CODE", "Product Code",
                                         "Scheme Code", "FMCODE")),
    Field("scheme_name", "Scheme name", ("SCHEME", "SCHEME_NAME", "SCH_NAME", "SCHEMENAME", "Scheme", "Scheme Name",
                                         "Fund Description", "FUNDDESC")),
    Field("isin", "ISIN", ("ISIN", "ISIN_NO", "ISIN Code")),
    Field("investor", "Investor name", ("INV_NAME", "INVNAME", "INVESTOR", "Investor Name", "Investor")),
    Field("pan", "PAN", ("PAN", "PAN_NO", "PANNO", "PAN1", "Investor PAN"),
          "used only to find the client when the folio is not known; never kept"),
    Field("txn_no", "Transaction number", ("TRXNNO", "TRXN_NO", "TRANS_NO", "TRNO", "Transaction Number",
                                           "Transaction No", "Trxn No", "TD_TRNO")),
    Field("txn_date", "Transaction date", ("TRADDATE", "TRXN_DATE", "TRAN_DATE", "TRXNDATE", "Transaction Date",
                                           "Trxn Date", "TD_TRDT", "TRDT")),
    Field("txn_amount", "Transaction amount", ("AMOUNT", "TRXN_AMT", "TRXNAMT", "Amount", "Transaction Amount",
                                               "TD_AMT")),
    Field("type", "Brokerage type", ("BROK_TYPE", "BROKTYPE", "BROKERAGE_TYPE", "Brokerage Type", "Brok Type",
                                     "Commission Type", "BRKTYPE", "Type")),
    Field("aum", "AUM it was paid on", ("AUM", "AVG_AUM", "AVERAGE_AUM", "AVGAUM", "Average AUM", "Average Assets",
                                        "Avg Assets", "AUM Amount", "Asset Value")),
    Field("rate", "Rate (%)", ("BROK_PERC", "BROK_RATE", "BROKERAGE_RATE", "BROKPER", "Brokerage Rate", "Brok Rate",
                               "Rate", "Rate %")),
    Field("gross", "Brokerage (gross)", ("BROKAMT", "BROK_AMT", "BROKERAGE_AMT", "BROKERAGE", "GROSS_AMT", "Brokerage",
                                         "Brokerage Amount", "Brokerage Amt", "Brok Amount", "Gross Brokerage", "BRKAGE",
                                         "Commission Amount", "Gross Amount")),
    Field("tds", "TDS", ("TDS", "TDS_AMT", "TDSAMT", "TDS Amount")),
    Field("gst", "GST", ("GST", "GST_AMT", "GSTAMT", "GST Amount", "IGST", "Service Tax")),
    Field("net", "Net paid", ("NET_AMT", "NETAMT", "NET_AMOUNT", "NET_BROK", "Net Amount", "Net Brokerage",
                              "Net Payable", "Net Paid")),
    Field("period_from", "Period from", ("FROM_DATE", "FROMDATE", "PERIOD_FROM", "PERIOD_FRM", "Period From",
                                         "From Date", "Brokerage From")),
    Field("period_to", "Period to", ("TO_DATE", "TODATE", "PERIOD_TO", "Period To", "To Date", "Brokerage To")),
    Field("period", "Period (one column, such as Apr-2025)", ("BROK_PERIOD", "BROKPERIOD", "PERIOD", "Brokerage Period",
                                                             "Period", "Brokerage Month", "Month")),
    Field("paid_on", "Paid on", ("PROCESS_DATE", "PROCESS_DT", "PAY_DATE", "PAYMENT_DATE", "PAID_DATE", "PAYDATE",
                                 "Payment Date", "Paid Date", "Process Date", "PROCDATE", "Credit Date")),
    Field("payment_ref", "Payment reference", ("PAY_REF", "PAYMENT_REF", "CHQ_NO", "CHEQUE_NO", "UTR", "UTR_NO",
                                               "Payment Reference", "Payment Ref", "Cheque Number", "UTR Number")),
    Field("status", "Status", ("STATUS", "PAY_STATUS", "BROK_STATUS", "Payment Status", "Status", "Brokerage Status")),
)
FIELD_BY_KEY = {f.key: f for f in FIELDS}
# Each group needs a column for at least one of its fields.
REQUIRED: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("the folio", ("folio",)),
    ("the brokerage amount (gross or net)", ("gross", "net")),
    ("the scheme (code, name or ISIN)", ("scheme_code", "scheme_name", "isin")),
    ("a date (the period, the payment date or the transaction date)", ("period_from", "period_to", "period", "paid_on",
                                                                       "txn_date")),
)
# Columns never copied into a line's raw JSON.
PERSONAL = re.compile(r"pan|email|mail|mobile|phone|address|addr|bank|acno|accountno|ifsc|dob|birth|pin|nominee")

SIZES = {"arn": 30, "sub_broker": 30, "euin": 20, "amc": 160, "scheme_code": 30, "scheme_name": 300, "isin": 12,
         "folio": 30, "investor": 160, "txn_no": 40, "raw_type": 60, "payment_ref": 60}


def catalogue() -> dict:
    """The fields a column can be mapped to and the layouts, for the mapping screen."""
    return {
        "fields": [{"key": f.key, "label": f.label, "hint": f.hint or None} for f in FIELDS],
        "required": [{"label": label, "fields": list(keys)} for label, keys in REQUIRED],
        "layouts": [{"code": lay.code, "rta": lay.rta or None, "name": lay.name, "default_type": lay.default_type,
                     "default_status": lay.default_status} for lay in LAYOUTS.values()],
        "rtas": list(RTAS),
    }


def header_key(header: Iterable[str]) -> str:
    keys = sorted({norm(h) for h in header if norm(h)})
    return hashlib.sha256("|".join(keys).encode()).hexdigest()


def suggest(header: list[str]) -> dict[str, str]:
    """{field: column} from the column names alone."""
    by_key: dict[str, str] = {}
    for h in header:
        if norm(h) and norm(h) not in by_key:
            by_key[norm(h)] = h
    out: dict[str, str] = {}
    taken: set[str] = set()
    for f in FIELDS:
        for alias in f.aliases:
            keys = [norm(alias)] + ([norm(alias[:10])] if " " not in alias and alias.upper() == alias and len(alias) > 10 else [])
            hit = next((k for k in keys if k in by_key and k not in taken), None)
            if hit:
                out[f.key] = by_key[hit]
                taken.add(hit)
                break
    return out


def check_mapping(mapping: dict[str, Any], header: list[str]) -> dict[str, str]:
    """A mapping made on `header`, cleaned: {field: column as written in the file}. Raises
    BrokerageError naming what is wrong."""
    by_key = {norm(h): h for h in header if norm(h)}
    out: dict[str, str] = {}
    used: dict[str, str] = {}
    for key, column in (mapping or {}).items():
        if column in (None, ""):
            continue
        if key not in FIELD_BY_KEY:
            raise BrokerageError(f"There is no field called {key!r}")
        k = norm(column)
        if k not in by_key:
            raise BrokerageError(f"The file has no column {column!r}")
        if k in used:
            raise BrokerageError(f"The column {by_key[k]} is chosen for both {FIELD_BY_KEY[used[k]].label} and "
                                 f"{FIELD_BY_KEY[key].label}")
        used[k] = key
        out[key] = by_key[k]
    missing = [label for label, keys in REQUIRED if not any(k in out for k in keys)]
    if missing:
        raise BrokerageError("Choose a column for " + ", ".join(missing))
    return out


# ---------------------------------------------------------------- reading values

_MONTHS = {m: i for i, m in enumerate(("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), 1)}


def month_end(d: date) -> date:
    return (d.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)


def parse_period(value: Any) -> tuple[date | None, date | None]:
    """'Apr-2025', 'APR 25', '04/2025', '2025-04', '202504', a date, or a range of two dates."""
    text = cell_text(value).strip()
    if not text:
        return None, None
    parts = re.split(r"\s+(?:to|-|–)\s+|\s*~\s*|\s*–\s*", text, flags=re.IGNORECASE)
    if len(parts) == 2:
        a, b = parse_date(parts[0]), parse_date(parts[1])
        if a and b:
            return min(a, b), max(a, b)
    one = parse_date(text)
    if one:
        return one.replace(day=1), month_end(one)
    year = month = None
    if m := re.fullmatch(r"([A-Za-z]{3,9})[\s\-/'.,]*(\d{2}|\d{4})", text):
        month, year = _MONTHS.get(m.group(1)[:3].lower()), int(m.group(2))
    elif m := re.fullmatch(r"(\d{1,2})[/\-.](\d{4})", text):
        month, year = int(m.group(1)), int(m.group(2))
    elif m := re.fullmatch(r"(\d{4})[/\-.]?(\d{2})", text):
        year, month = int(m.group(1)), int(m.group(2))
    if year is not None and year < 100:
        year += 2000
    if not month or not year or not 1 <= month <= 12 or not 1900 <= year <= 2200:
        return None, None
    start = date(year, month, 1)
    return start, month_end(start)


def parse_rate(value: Any) -> Decimal | None:
    text = cell_text(value).replace("%", "").replace(",", "").strip()
    if not text:
        return None
    try:
        found = Decimal(text)
    except InvalidOperation:
        return None
    if not found.is_finite() or abs(found) >= 1000000:
        return None
    return found.quantize(Decimal("0.0001"), ROUND_HALF_UP)


def classify_type(text: str, gross: Decimal | None, default: str) -> str:
    w = f" {re.sub(r'[^a-z0-9]+', ' ', (text or '').lower()).strip()} "
    if any(k in w for k in ("claw", "recover", "reversal", "revers", "debit")):
        return "clawback"
    if "trail" in w or w.strip() in ("t", "tr", "trl"):
        return "trail"
    if any(k in w for k in ("incent", "b30", "b 30", "special", "additional", "addl")):
        return "incentive"
    if any(k in w for k in ("upfront", "up front", "transaction", "txn")) or w.strip() in ("u", "uf", "upf"):
        return "upfront"
    if gross is not None and gross < 0:
        return "clawback"
    return default


_FORFEITED = re.compile(r" (?:forfeit\w*|lapsed?|cancel\w*|void(?:ed)?|reject\w*) ")
# Read before the paid words, so 'Not Processed', 'Under Process' or 'Credit Failed' is never paid.
_UNPAID = re.compile(
    r" (?:not (?:yet )?(?:paid|processed|credited|released|disbursed)|unpaid|unprocessed|under process\w*|in process"
    r"|processing|pending|hold|held|withheld|due|unclaimed|fail\w*|return\w*|bounce\w*|stopped) ")
_PAID = re.compile(r" (?:paid|processed|credited|credit|settled|success\w*|released|cleared|disbursed) ")


def classify_status(text: str, default: str) -> str:
    """paid, unpaid or forfeited from the file's status wording, whole words only; the layout's
    default when the wording says nothing."""
    w = words(text)
    if not w.strip():
        return default
    if _FORFEITED.search(w):
        return "forfeited"
    if _UNPAID.search(w):
        return "unpaid"
    if _PAID.search(w):
        return "paid"
    return default


def _cut(text: str, key: str) -> str | None:
    text = (text or "").strip()
    return text[:SIZES[key]] if text else None


def _folio_key(folio: str) -> str:
    return re.sub(r"[^A-Z0-9/]", "", (folio or "").upper())


def identity(get: Callable[[str], Any]) -> str:
    """What makes a line the same line in any report, whether it says paid or not: registrar, ARN,
    folio, scheme (the matched scheme, else ISIN, code or name), transaction number (else date),
    type, gross, and the month it was earned (period, else transaction date; the payment date only
    when there is neither, so two payments of the same trail stay apart). Leaves out what changes
    when a line is paid (status, payment date and reference, TDS, net) and the dedupe key's
    row-order part. `get` reads a field of a line dict or a BrokerageLine."""
    txn_date, gross = get("txn_date"), get("gross") or ZERO
    earned = get("period_from") or get("period_to") or txn_date or get("month")
    scheme = get("scheme_id")
    return "|".join([
        get("rta") or "", arn_key(get("arn")) if get("arn") else "", _folio_key(get("folio") or ""),
        str(scheme) if scheme else (get("isin") or (get("scheme_code") or "").upper() or (get("scheme_name") or "").upper()),
        get("txn_no") or (txn_date.isoformat() if txn_date else ""), get("type") or "", f"{gross:.2f}",
        earned.replace(day=1).isoformat() if earned else "",
    ])


def _sample(value: Any) -> str:
    text = cell_text(value)
    return text if len(text) <= SAMPLE_CELL else text[:SAMPLE_CELL - 1] + "…"


# ---------------------------------------------------------------- which layout a table is

@dataclass
class Guess:
    rta: str | None
    layout: str | None
    from_name: bool  # the layout code was in the file or sheet name
    brokerage: bool | None  # True: a brokerage report; False: another feed; None: not recognised
    feed_kind: str | None
    # the registrar came from the name or from detection, not from the DBF heuristic
    rta_sure: bool = False

    @classmethod
    def of_request(cls, request: dict) -> Guess:
        """The guess a waiting mapping request was made with."""
        return cls(request.get("rta"), request.get("layout"), bool(request.get("from_name")),
                   True if request.get("recognised") else None, None, bool(request.get("rta_sure")))


def _kfin_layout(keys: set[str]) -> str:
    joined = " ".join(sorted(keys))
    if any(k in joined for k in ("clawback", "recover")):
        return "MFSD207"
    if any(k in joined for k in ("forfeit", "unpaid", "holdreason", "reason")):
        return "MFSD208"
    if any(k in joined for k in ("aum", "averageassets", "avgassets", "trail")):
        return "MFSD206"
    return "MFSD205"


def guess_table(table: RawTable, filename: str = "") -> Guess:
    found = detect_feed(table)
    code = layout_of(table) or layout_of(None, filename)
    from_name = code in LAYOUTS
    keys = {norm(h) for h in table.header if norm(h)}
    if found.category == "brokerage" or from_name:
        brokerage: bool | None = True
    elif found.known:
        brokerage = False
    else:
        brokerage = None
    if from_name:
        rta = LAYOUTS[code].rta or found.rta
        layout = code
        rta_sure = bool(rta)
    else:
        rta = found.rta if found.category == "brokerage" else None
        rta_sure = rta is not None
        if rta is None and table.format == "dbf":
            rta = "CAMS"  # CAMS mails its reports as DBF; KFintech mostly as Excel or text
        layout = "WBR77" if rta == "CAMS" else _kfin_layout(keys) if rta == "KFINTECH" else None
    return Guess(rta, layout, from_name, brokerage, found.kind, rta_sure)


def contradiction(guess: Guess, rta: str, layout: str) -> str | None:
    """Why a registrar and report cannot be this table's, when its name or detection says
    otherwise; None when they can."""
    if guess.from_name and guess.layout in LAYOUTS and layout != guess.layout:
        return (f"The file's name says this is {LAYOUTS[guess.layout].name}. Choose that report, or rename the file "
                "and upload it again.")
    if guess.rta_sure and guess.rta in RTAS and rta != guess.rta:
        return f"This file reads as a {'CAMS' if guess.rta == 'CAMS' else 'KFintech'} report. Choose that registrar."
    return None


def find_profile(db: Session, firm_id: int, header: list[str], guess: Guess) -> BrokerageLayoutProfile | None:
    """The firm's profile that fits these columns best: every column it maps is present, most of
    its columns are there, and it does not contradict the file's name or what detection read (the
    DBF-means-CAMS heuristic is only a preference). Among those that fit, the one of the guessed
    layout comes first, then the closest fit, then the registrar the guess names, then the newest.
    When the best ones are of different layouts and the guess cannot tell them apart, None: the
    file asks which report it is."""
    keys = {norm(h) for h in header if norm(h)}
    exact = header_key(header)
    found: list[tuple[bool, float, bool, datetime, BrokerageLayoutProfile]] = []
    for p in db.scalars(select(BrokerageLayoutProfile).where(BrokerageLayoutProfile.firm_id == firm_id)):
        mapped = {norm(c) for c in (p.mapping or {}).values()}
        if not mapped or not mapped <= keys:
            continue
        if contradiction(guess, p.rta, p.layout):
            continue
        theirs = {norm(c) for c in (p.columns or []) if norm(c)}
        fit = 1.0 if p.header_key == exact else len(theirs & keys) / max(len(theirs | keys), 1)
        if fit < PROFILE_FIT:
            continue
        when = p.updated_at or p.created_at or datetime.min.replace(tzinfo=UTC)
        found.append((bool(guess.layout) and p.layout == guess.layout, fit, p.rta == guess.rta, when, p))
    if not found:
        return None
    found.sort(key=lambda f: f[:4], reverse=True)
    best = found[0]
    if not best[0] and any(f[1] == best[1] and f[4].layout != best[4].layout for f in found[1:]):
        return None
    return best[4]


def _usable(db: Session, firm_id: int, profile_id: Any, header: list[str]) -> BrokerageLayoutProfile | None:
    """The profile a person chose for a table, while it is still the firm's and fits the columns."""
    try:
        p = db.get(BrokerageLayoutProfile, int(profile_id))
    except (TypeError, ValueError):
        return None
    keys = {norm(h) for h in header if norm(h)}
    if p is None or p.firm_id != firm_id or not {norm(c) for c in (p.mapping or {}).values()} <= keys:
        return None
    return p


# ---------------------------------------------------------------- starting a batch

def stored_file_of(db: Session, firm_id: int, stored_file_id: int | None) -> StoredFile:
    row = db.get(StoredFile, stored_file_id) if stored_file_id else None
    if row is None or row.firm_id != firm_id or row.kind != "rta_raw" or row.deleted_at or row.purged_at:
        raise BrokerageError("File not found")
    return row


def batch_of(db: Session, firm_id: int, batch_id: int | None) -> BrokerageBatch:
    batch = db.get(BrokerageBatch, batch_id) if batch_id else None
    if batch is None or batch.firm_id != firm_id:
        raise BrokerageError("Brokerage file not found")
    return batch


def _enqueue(db: Session, batch: BrokerageBatch, user_id: int | None) -> Any:
    job = enqueue(db, KIND, {"batch_id": batch.id}, firm_id=batch.firm_id, dedupe_key=f"brokerage-batch:{batch.id}",
                  created_by=user_id)
    batch.job_id = job.id
    db.flush()
    return job


def queue_stored_file(db: Session, firm_id: int, stored_file_id: int, *, user_id: int | None = None) -> tuple[BrokerageBatch, Any]:
    """A batch (queued) for a stored registrar file and the job that reads it. Joins the caller's
    transaction: commit to start it."""
    stored = stored_file_of(db, firm_id, stored_file_id)
    batch = BrokerageBatch(firm_id=firm_id, stored_file_id=stored.id, source="upload", filename=stored.original_name[:255],
                           status="queued", uploaded_by=user_id)
    db.add(batch)
    db.flush()
    return batch, _enqueue(db, batch, user_id)


def batch_for_rta_upload(db: Session, firm_id: int, stored_file_id: int, upload_id: int | None) -> BrokerageBatch:
    """The batch for a file the RTA import sent here: the one made for it before, or a new one."""
    q = select(BrokerageBatch).where(BrokerageBatch.firm_id == firm_id, BrokerageBatch.stored_file_id == stored_file_id,
                                     BrokerageBatch.source == "rta")
    q = q.where(BrokerageBatch.rta_upload_id == upload_id) if upload_id else q
    found = db.scalars(q.order_by(BrokerageBatch.id.desc()).limit(1)).first()
    if found is not None:
        return found
    stored = stored_file_of(db, firm_id, stored_file_id)
    upload = db.get(RtaUpload, upload_id) if upload_id else None
    if upload is not None and upload.firm_id != firm_id:
        upload = None
    batch = BrokerageBatch(firm_id=firm_id, stored_file_id=stored.id, source="rta",
                           rta_upload_id=upload.id if upload else None, filename=stored.original_name[:255],
                           status="queued", uploaded_by=upload.uploaded_by if upload else None)
    db.add(batch)
    db.flush()
    return batch


def requeue(db: Session, firm_id: int, batch_id: int, user_id: int | None = None) -> tuple[BrokerageBatch, Any]:
    """Read a failed batch's file again (after adding its zip password, say)."""
    batch = batch_of(db, firm_id, batch_id)
    if batch.status not in ("failed",):
        raise BrokerageError("Only a file that failed can be read again")
    stored_file_of(db, firm_id, batch.stored_file_id)
    chosen = (batch.result or {}).get("chosen")
    batch.status, batch.result = "queued", {"chosen": chosen} if chosen else None
    return batch, _enqueue(db, batch, user_id)


def _choose(batch: BrokerageBatch, table: Any, profile_id: int) -> None:
    """Remember which profile a person chose for a table of the batch, so the batch is read with it
    whatever `find_profile` would pick."""
    result = dict(batch.result or {})
    result["chosen"] = {**(result.get("chosen") or {}), str(table): profile_id}
    batch.result = result


def _requeue_waiting(db: Session, firm_id: int, profile: BrokerageLayoutProfile, skip: int,
                     user_id: int | None) -> list[int]:
    """After a mapping is saved: every other batch of the firm waiting for a mapping that the
    firm's profiles now cover is queued. A table with exactly this header (and nothing in its name
    against it) takes the new profile; another is covered when `find_profile` finds one for it.
    Returns the ids of the batches queued."""
    queued = []
    waiting = db.scalars(select(BrokerageBatch).where(BrokerageBatch.firm_id == firm_id, BrokerageBatch.id != skip,
                                                      BrokerageBatch.status == "needs_mapping")
                         .order_by(BrokerageBatch.id))
    for other in waiting:
        pending = list(other.pending or [])
        left = []
        for request in pending:
            header = list(request.get("header") or [])
            guess = Guess.of_request(request)
            if header_key(header) == profile.header_key and not contradiction(guess, profile.rta, profile.layout):
                _choose(other, request.get("table"), profile.id)
            elif find_profile(db, firm_id, header, guess) is None:
                left.append(request)
        if len(left) == len(pending):
            continue
        other.pending = left or None
        if not left:
            other.status = "queued"
            db.flush()
            _enqueue(db, other, user_id)
            queued.append(other.id)
    db.flush()
    return queued


def save_mapping(db: Session, firm_id: int, batch_id: int, table: int, rta: str, layout: str, mapping: dict,
                 user_id: int | None = None) -> tuple[BrokerageBatch, BrokerageLayoutProfile, Any | None, list[int]]:
    """Keep the firm's mapping for one table of a batch waiting for it. When no table is left
    waiting, the batch is queued to be read, and so is every other file of the firm waiting for a
    mapping that the saved layouts now cover (their ids are the last item returned). Flushes; the
    caller commits."""
    batch = batch_of(db, firm_id, batch_id)
    if batch.status != "needs_mapping":
        raise BrokerageError("This file is not waiting for a column mapping")
    pending = list(batch.pending or [])
    request = next((p for p in pending if p.get("table") == table), None)
    if request is None:
        raise BrokerageError("That table of the file is not waiting for a mapping")
    rta = (rta or "").upper()
    if rta not in RTAS:
        raise BrokerageError("Choose CAMS or KFintech")
    if layout not in LAYOUTS:
        raise BrokerageError("Choose which report this is")
    if LAYOUTS[layout].rta and LAYOUTS[layout].rta != rta:
        raise BrokerageError(f"{LAYOUTS[layout].name} comes from {'CAMS' if LAYOUTS[layout].rta == 'CAMS' else 'KFintech'}")
    if why := contradiction(Guess.of_request(request), rta, layout):
        raise BrokerageError(why)
    header = list(request.get("header") or [])
    clean = check_mapping(mapping, header)
    key = header_key(header)
    profile = db.scalars(select(BrokerageLayoutProfile).where(
        BrokerageLayoutProfile.firm_id == firm_id, BrokerageLayoutProfile.rta == rta,
        BrokerageLayoutProfile.layout == layout, BrokerageLayoutProfile.header_key == key)).first()
    if profile is None:
        profile = BrokerageLayoutProfile(firm_id=firm_id, rta=rta, layout=layout, header_key=key, columns=header,
                                         mapping=clean, created_by=user_id)
        db.add(profile)
    else:
        profile.mapping, profile.columns, profile.updated_at = clean, header, _now()
    db.flush()
    _choose(batch, table, profile.id)
    left = [p for p in pending if p.get("table") != table]
    batch.pending = left or None
    job = None
    if not left:
        batch.status = "queued"
        db.flush()
        job = _enqueue(db, batch, user_id)
    others = _requeue_waiting(db, firm_id, profile, batch.id, user_id)
    return batch, profile, job, others


# ---------------------------------------------------------------- running a batch

def outcome(batch: BrokerageBatch) -> dict:
    return {"batch_id": batch.id, "status": batch.status, "rta": batch.rta, "layout": batch.layout,
            "total_rows": batch.total_rows, "imported": batch.imported, "updated": batch.updated,
            "duplicates": batch.duplicates, "set_aside": batch.set_aside, "unmatched": batch.unmatched,
            "not_counted": batch.not_counted, "errors": batch.errors, "months": batch.months or [],
            "pending": len(batch.pending or [])}


def run_batch(db: Session, firm_id: int, batch_id: int, *, check: Callable[[], None] | None = None) -> dict:
    """Read and import one batch. Commits. Safe to repeat: a finished batch is left as it is, one
    waiting for a mapping is looked at again (a profile may exist now), one that failed wrote nothing."""
    batch = batch_of(db, firm_id, batch_id)
    if batch.status in DONE:
        return outcome(batch)
    batch.status, batch.started_at, batch.finished_at = "processing", _now(), None
    db.commit()
    try:
        _process(db, firm_id, batch, check)
        db.commit()
    except _Failed as e:
        db.rollback()
        return _fail(db, batch_id, str(e), e.extra)
    except Stopped:
        db.rollback()
        _fail(db, batch_id, "Stopped before the end, so nothing from this file was saved. Read it again to retry.")
        raise
    except Exception as e:
        db.rollback()
        log.exception("Brokerage batch %s failed", batch_id)
        _fail(db, batch_id, f"Could not import the file ({type(e).__name__}). Nothing was saved.")
        raise
    return outcome(db.get(BrokerageBatch, batch_id))


def _fail(db: Session, batch_id: int, message: str, extra: dict | None = None) -> dict:
    batch = db.get(BrokerageBatch, batch_id)
    batch.status, batch.errors, batch.finished_at = "failed", max(batch.errors or 0, 1), _now()
    batch.pending = None
    batch.result = {**(batch.result or {}), "error": message, **(extra or {})}
    db.commit()
    return outcome(batch)


def _firm_passwords(db: Session, firm_id: int) -> dict[str, str]:
    rows = db.scalars(select(RtaPassword).where(RtaPassword.firm_id == firm_id).order_by(RtaPassword.id.desc()))
    return {str(p.id): p.secret for p in rows}


def _process(db: Session, firm_id: int, batch: BrokerageBatch, check: Callable[[], None] | None) -> None:
    try:
        stored = stored_file_of(db, firm_id, batch.stored_file_id)
    except BrokerageError:
        raise _Failed("The file of this batch is no longer kept. Upload it again.") from None
    try:
        data = read_bytes(stored)
    except NotStored:
        raise _Failed("The file's contents are missing from storage. Upload it again.") from None
    passwords = _firm_passwords(db, firm_id)
    try:
        tables = open_upload(data, stored.original_name, passwords)
    except WrongPassword:
        raise _Failed("The file is password protected and no saved password opens it. Add the password under RTA "
                      "files, Zip passwords, then read this file again.", {"needs_password": True}) from None
    except RtaFileError as e:
        raise _Failed(str(e)) from None
    if not tables:
        raise _Failed("Nothing in the file could be read as a table.")
    for pid in {t.password_used for t in tables if t.password_used is not None}:
        pw = db.get(RtaPassword, int(pid))
        if pw is not None and pw.firm_id == firm_id:
            pw.last_used_at = _now()

    chosen = dict((batch.result or {}).get("chosen") or {})  # {table: profile id} a person picked
    entries: list[dict] = []
    plans: list[tuple[int, RawTable, BrokerageLayoutProfile, dict]] = []
    pending: list[dict] = []
    for skip in tables.skipped:
        entries.append({"index": None, "source": skip.source_name, "status": "skipped", "message": skip.reason})
    for i, table in enumerate(tables):
        guess = guess_table(table, stored.original_name)
        entry = {"index": i, "source": table.source_name, "sheet": table.sheet, "format": table.format,
                 "rows": len(table.rows), "rta": guess.rta, "layout": guess.layout, "status": "waiting", "message": None,
                 "counts": {}}
        entries.append(entry)
        if guess.brokerage is False:
            entry.update(status="skipped", message=f"This is not a brokerage report (it reads as {guess.feed_kind}); "
                                                   "bring it in under RTA files.")
            continue
        if not table.rows:
            entry.update(status="skipped", message="The table has no rows.")
            continue
        profile = (_usable(db, firm_id, chosen[str(i)], table.header) if str(i) in chosen else None) \
            or find_profile(db, firm_id, table.header, guess)
        if profile is None:
            entry.update(status="needs_mapping", message="A layout not mapped yet: choose which column is which.")
            pending.append({
                "table": i, "source": table.source_name, "sheet": table.sheet, "header": list(table.header),
                "sample": [[_sample(r.get(h)) for h in table.header] for r in table.rows[:SAMPLE_ROWS]],
                "rows": len(table.rows), "rta": guess.rta, "layout": guess.layout, "from_name": guess.from_name,
                "rta_sure": guess.rta_sure, "recognised": guess.brokerage is True,
                "suggested": suggest(list(table.header)),
            })
        else:
            plans.append((i, table, profile, entry))

    batch.result = {"tables": entries, "log": [], "unmatched": [], **({"chosen": chosen} if chosen else {})}
    if pending:
        batch.status, batch.pending = "needs_mapping", pending
        batch.rta = _one([p["rta"] for p in pending if p["rta"]])
        batch.layout = _one([p["layout"] for p in pending if p["layout"]])
        batch.total_rows = sum(p["rows"] for p in pending)
        return
    if not plans:
        raise _Failed("There is no brokerage table in this file. Transaction, investor and SIP files go under RTA files.",
                      {"tables": entries})

    lock_firm(db, firm_id)  # one import at a time per firm, as the RTA importers do
    run = _Import(db, firm_id, batch)
    for i, table, profile, entry in plans:
        if check:
            check()
        run.table(i, table, profile, entry)
        profile.used_at = _now()
    run.matcher.flush_learned()
    rollup(db, firm_id, run.touched)
    run.finish(entries)


def _one(values: list[str | None]) -> str | None:
    found = {v for v in values if v}
    return None if not found else found.pop() if len(found) == 1 else "mixed"


class _Import:
    def __init__(self, db: Session, firm_id: int, batch: BrokerageBatch):
        self.db, self.firm_id, self.batch = db, firm_id, batch
        self.matcher = SchemeMatcher(db, firm_id)
        arns = list(db.scalars(select(Arn).where(Arn.firm_id == firm_id).order_by(Arn.is_primary.desc(), Arn.id)))
        self.primary_arn = arns[0].id if arns else None
        self.arn_ids = {arn_key(a.code): a.id for a in arns if arn_key(a.code)}
        self.amc_names = {name.lower(): aid for aid, name in db.execute(select(Amc.id, Amc.name))}
        self.folios: dict[str, list[tuple[int, int]]] | None = None
        self.schemes: dict[tuple, tuple[int | None, int | None]] = {}
        self.clients_by_pan: dict[str, int | None] = {}
        self.counts: Counter = Counter()
        self.money = {"gross": ZERO, "tds": ZERO, "gst": ZERO, "net": ZERO}
        self.months: set[date] = set()  # every month the file's lines fall in
        self.touched: set[date] = set()  # months whose lines changed, rebuilt in `brokerage`
        self.first: date | None = None
        self.last: date | None = None
        self.log: list[dict] = []
        self.unmatched: dict[tuple, dict] = {}
        self.rtas: list[str] = []
        self.layouts: list[str] = []

    def note(self, row: int, level: str, message: str, table: int) -> None:
        if len(self.log) < LOG_CAP:
            self.log.append({"row": row, "level": level, "message": message, "table": table})

    # -- lookups

    def _folio_index(self) -> dict[str, list[tuple[int, int]]]:
        if self.folios is None:
            self.folios = {}
            q = (select(Folio.folio_no, Folio.client_id, Folio.amc_id).join(Client, Client.id == Folio.client_id)
                 .where(Client.firm_id == self.firm_id))
            for folio_no, client_id, amc_id in self.db.execute(q):
                key = _folio_key(folio_no)
                self.folios.setdefault(key, []).append((client_id, amc_id))
                if "/" in key:
                    self.folios.setdefault(key.split("/")[0], []).append((client_id, amc_id))
        return self.folios

    def client_for(self, folio: str, amc_id: int | None, pan: str) -> int | None:
        index = self._folio_index()
        key = _folio_key(folio)
        found = index.get(key) or (index.get(key.split("/")[0]) if "/" in key else None) or []
        if amc_id is not None:
            same = {c for c, a in found if a == amc_id}
            if len(same) == 1:
                return same.pop()
        clients = {c for c, _ in found}
        if len(clients) == 1:
            return clients.pop()
        pan = re.sub(r"\s", "", pan.upper())
        if re.fullmatch(r"[A-Z]{5}[0-9]{4}[A-Z]", pan):
            if pan not in self.clients_by_pan:
                self.clients_by_pan[pan] = self.db.scalar(select(Client.id).where(Client.firm_id == self.firm_id,
                                                                                  Client.pan == pan).limit(1))
            return self.clients_by_pan[pan]
        return None

    def scheme_for(self, rta: str, amc: str, code: str, isin: str, name: str, table: int) -> tuple[int | None, int | None]:
        """(scheme_id, amc_id), either may be None."""
        key = (rta, amc, code, isin, name)
        if key in self.schemes:
            return self.schemes[key]
        found = self.matcher.resolve(rta, amc, code, isin, None, name)
        scheme_id = amc_id = None
        if found.matched:
            scheme_id = found.scheme_id
            amc_id = self.db.scalar(select(Scheme.amc_id).where(Scheme.id == scheme_id))
        else:
            if len(self.unmatched) < UNMATCHED_CAP:
                self.unmatched[key] = {"rta": rta, "code": code or None, "isin": isin or None, "name": name or None,
                                       "reason": found.message, "table": table}
            ids = self.matcher.amc_ids_for(rta, amc) if amc else set()
            if len(ids) == 1:
                amc_id = next(iter(ids))
            elif amc:
                low = amc.lower().strip()
                amc_id = self.amc_names.get(low)
                if amc_id is None and len(low) >= 4:
                    hits = {aid for n, aid in self.amc_names.items() if n.startswith(low) or low.startswith(n)}
                    amc_id = hits.pop() if len(hits) == 1 else None
        self.schemes[key] = (scheme_id, amc_id)
        return scheme_id, amc_id

    # -- one table

    def table(self, index: int, table: RawTable, profile: BrokerageLayoutProfile, entry: dict) -> None:
        layout = LAYOUTS.get(profile.layout, LAYOUTS["OTHER"])
        rta = profile.rta
        self.rtas.append(rta)
        self.layouts.append(profile.layout)
        mapping = dict(profile.mapping or {})
        # the file's own spelling of each mapped column
        by_key = {norm(h): h for h in table.header if norm(h)}
        cols = {f: by_key[norm(c)] for f, c in mapping.items() if norm(c) in by_key}
        used = {norm(c) for c in cols.values()}
        extra = [h for h in table.header if norm(h) and norm(h) not in used and not PERSONAL.search(norm(h))]
        counts: Counter = Counter()
        seen: Counter = Counter()
        lines: list[dict] = []
        for number, row in enumerate(table.rows, 1):
            if not any(cell_text(v) for v in row.values()):
                continue
            counts["total"] += 1
            try:
                line = self.line(row, cols, extra, layout, rta, index, number)
            except _RowError as e:
                counts["errors"] += 1
                self.note(number, "error", str(e), index)
                continue
            if line is None:
                counts["empty"] += 1
                continue
            if line == "set_aside":
                counts["set_aside"] += 1
                continue
            base = line.pop("_base")
            seen[base] += 1
            line["dedupe_key"] = hashlib.sha256(f"{base}#{seen[base]}".encode()).hexdigest()
            lines.append(line)
        self.save(lines, counts)
        entry.update(status="processed" if not counts["errors"] else "partial" if lines else "failed",
                     rta=rta, layout=profile.layout, layout_name=layout.name, profile_id=profile.id,
                     counts=dict(counts), message=None)
        if counts["errors"] and not lines:
            entry["message"] = "No row could be read; check the column mapping."
        for k in ("total", "errors", "set_aside", "imported", "updated", "duplicates", "unmatched", "not_counted"):
            self.counts[k] += counts[k]
        if counts["set_aside"]:
            self.note(0, "warning", f"{counts['set_aside']} rows are under a broker code that is not one of the firm's "
                                    "ARNs; they were set aside", index)

    def line(self, row: dict, cols: dict[str, str], extra: list[str], layout: Layout, rta: str, table: int,
             number: int) -> dict | str | None:
        def text(key: str) -> str:
            return cell_text(row.get(cols[key])) if key in cols else ""

        def money(key: str) -> Decimal | None:
            return parse_amount(row.get(cols[key])) if key in cols else None

        folio = text("folio")
        if not folio:
            raise _RowError("no folio on this row")
        gross, net = money("gross"), money("net")
        if gross is None and net is None:
            raise _RowError("no brokerage amount on this row")
        tds, gst = money("tds") or ZERO, money("gst") or ZERO
        if gross is None:
            gross = net + tds - gst
        if net is None:
            net = gross - tds + gst
        if gross == 0 and net == 0:
            return None
        raw_type = text("type")
        kind = classify_type(raw_type, gross, layout.default_type)
        if kind == "clawback":
            gross, tds, gst, net = (-abs(v) for v in (gross, tds, gst, net))
        status = classify_status(text("status"), layout.default_status)

        period_from = parse_date(row.get(cols["period_from"])) if "period_from" in cols else None
        period_to = parse_date(row.get(cols["period_to"])) if "period_to" in cols else None
        if "period" in cols:
            pf, pt = parse_period(row.get(cols["period"]))
            period_from, period_to = period_from or pf, period_to or pt
        paid_on = parse_date(row.get(cols["paid_on"])) if "paid_on" in cols else None
        txn_date = parse_date(row.get(cols["txn_date"])) if "txn_date" in cols else None
        basis = period_from or period_to or paid_on or txn_date
        if basis is None:
            raise _RowError("no period, payment date or transaction date to place this line in a month")
        month = basis.replace(day=1)

        broker = text("arn")
        key = arn_key(broker) if broker else ""
        if broker:
            arn_id = self.arn_ids.get(key)
            if arn_id is None:
                return "set_aside"
        else:
            arn_id = self.primary_arn

        amc_text, code, isin, name = text("amc"), text("scheme_code"), text("isin").upper(), text("scheme_name")
        scheme_id, amc_id = self.scheme_for(rta, amc_text, code, isin, name, table)
        client_id = self.client_for(folio, amc_id, text("pan"))
        txn_no = text("txn_no")

        if status == "paid":
            self.money["gross"] += gross
            self.money["tds"] += tds
            self.money["gst"] += gst
            self.money["net"] += net
        self.months.add(month)
        self.first = min(self.first, period_from or month) if self.first else (period_from or month)
        end = period_to or month_end(month)
        self.last = max(self.last, end) if self.last else end

        raw = {h: cell_text(row.get(h)) for h in extra if cell_text(row.get(h))}
        base = "|".join([rta, key, _folio_key(folio), code.upper() or isin or name.upper(), txn_no,
                         txn_date.isoformat() if txn_date else "", kind,
                         period_from.isoformat() if period_from else "", period_to.isoformat() if period_to else "",
                         month.isoformat(), f"{gross:.2f}"])
        return {
            "_base": base, "firm_id": self.firm_id, "batch_id": self.batch.id, "rta": rta, "layout": layout.code,
            "arn": _cut(broker, "arn"), "arn_id": arn_id, "sub_broker": _cut(text("sub_broker"), "sub_broker"),
            "euin": _cut(text("euin"), "euin"), "amc": _cut(amc_text, "amc"), "amc_id": amc_id,
            "scheme_code": _cut(code, "scheme_code"), "scheme_name": _cut(name, "scheme_name"),
            "isin": _cut(isin, "isin"), "scheme_id": scheme_id, "folio": _cut(folio, "folio"),
            "investor_name": _cut(text("investor"), "investor"), "client_id": client_id,
            "txn_no": _cut(txn_no, "txn_no"), "txn_date": txn_date, "txn_amount": money("txn_amount"),
            "type": kind, "raw_type": _cut(raw_type, "raw_type"),
            "rate": parse_rate(row.get(cols["rate"])) if "rate" in cols else None,
            "aum": money("aum"), "gross": gross, "tds": tds, "gst": gst, "net": net, "month": month,
            "period_from": period_from, "period_to": period_to, "paid_on": paid_on,
            "payment_ref": _cut(text("payment_ref"), "payment_ref"), "status": status, "row_number": number,
            "raw": raw or None,
        }

    def save(self, lines: list[dict], counts: Counter) -> None:
        """Insert the lines the firm does not hold yet. A line it holds (the same dedupe key, or
        failing that the same identity, see `identity`) is a duplicate, or is updated when it was
        not paid and now is. Every line held or added is linked to this batch."""
        L = BrokerageLine
        existing: dict[str, BrokerageLine] = {}
        keys = [line["dedupe_key"] for line in lines]
        for i in range(0, len(keys), CHUNK):
            for found in self.db.scalars(select(L).where(L.firm_id == self.firm_id, L.dedupe_key.in_(keys[i:i + CHUNK]))):
                existing[found.dedupe_key] = found
        held: list[int] = []
        fresh: list[dict] = []
        for line in lines:
            old = existing.get(line["dedupe_key"])
            if old is None:
                fresh.append(line)
            else:
                self.merge(old, line, counts)
                held.append(old.id)
        # the same line written by another report (an unpaid one, say) under another dedupe key
        pool: dict[str, list[BrokerageLine]] = {}
        claimed = set(held)
        folios = sorted({line["folio"] for line in fresh if line["folio"]})
        for i in range(0, len(folios), CHUNK):
            for found in self.db.scalars(select(L).where(L.firm_id == self.firm_id, L.folio.in_(folios[i:i + CHUNK]))
                                         .order_by(L.id)):
                if found.id not in claimed:
                    pool.setdefault(identity(lambda k, f=found: getattr(f, k)), []).append(found)
        new = []
        for line in fresh:
            same = pool.get(identity(line.get))
            if same:
                old = same.pop(0)
                self.merge(old, line, counts)
                held.append(old.id)
                continue
            new.append(line)
            self.touched.add(line["month"])
            if line["scheme_id"] is None:
                counts["unmatched"] += 1
            if line["amc_id"] is None and line["status"] == "paid":
                counts["not_counted"] += 1
        for i in range(0, len(new), CHUNK):
            held += self.db.scalars(insert(L).returning(L.id), new[i:i + CHUNK]).all()
        counts["imported"] += len(new)
        self.db.flush()
        for i in range(0, len(held), CHUNK):
            self.db.execute(pg_insert(BrokerageLineBatch).values(
                [{"line_id": lid, "batch_id": self.batch.id, "firm_id": self.firm_id} for lid in held[i:i + CHUNK]]
            ).on_conflict_do_nothing())

    def merge(self, old: BrokerageLine, line: dict, counts: Counter) -> None:
        """A line the firm already holds came again. Reported paid now when it was not: it is
        updated and this batch, the one that paid it, owns it. Otherwise a duplicate."""
        if old.status != "paid" and line["status"] == "paid":
            old.status, old.paid_on, old.payment_ref = "paid", line["paid_on"], line["payment_ref"]
            old.tds, old.gst, old.net = line["tds"], line["gst"], line["net"]
            old.batch_id = self.batch.id
            counts["updated"] += 1
            self.touched.add(old.month)
        else:
            counts["duplicates"] += 1

    def finish(self, entries: list[dict]) -> None:
        b, c = self.batch, self.counts
        b.rta, b.layout = _one(self.rtas), _one(self.layouts)
        b.total_rows, b.imported, b.updated, b.duplicates = c["total"], c["imported"], c["updated"], c["duplicates"]
        b.set_aside, b.unmatched, b.not_counted, b.errors = c["set_aside"], c["unmatched"], c["not_counted"], c["errors"]
        b.gross, b.tds, b.gst, b.net = (self.money[k] for k in ("gross", "tds", "gst", "net"))
        b.period_from, b.period_to = self.first, self.last
        b.months = [m.isoformat() for m in sorted(self.months)]
        b.pending = None
        written = b.imported + b.updated + b.duplicates
        b.status = "processed" if not b.errors else "partial" if written else "failed"
        b.finished_at = _now()
        b.result = {"tables": entries, "log": self.log, "unmatched": list(self.unmatched.values()),
                    **({"error": "No row could be read; check the column mapping."} if b.status == "failed" else {})}


# ---------------------------------------------------------------- the monthly table

def rollup(db: Session, firm_id: int, months: Iterable[date]) -> int:
    """Rebuild the firm's `brokerage` rows for these months from its paid lines (gross brokerage,
    clawbacks negative). Every row already there for those months, seeded or imported, is replaced.
    Returns the number of rows written. Flushes."""
    months = sorted(set(months))
    if not months:
        return 0
    db.flush()
    db.execute(delete(Brokerage).where(Brokerage.firm_id == firm_id, Brokerage.month.in_(months))
               .execution_options(synchronize_session=False))
    L = BrokerageLine
    group = [L.arn_id, L.amc_id, L.scheme_id, L.client_id, L.month, L.type]
    with_batch, with_source = hasattr(Brokerage, "batch_id"), hasattr(Brokerage, "source")
    if with_batch:
        group.append(L.batch_id)
    rows = db.execute(select(*group, func.sum(L.gross), func.sum(L.aum))
                      .where(L.firm_id == firm_id, L.month.in_(months), L.status == "paid", L.amc_id.is_not(None))
                      .group_by(*group)).all()
    values = []
    for r in rows:
        value = {"firm_id": firm_id, "arn_id": r[0], "amc_id": r[1], "scheme_id": r[2], "client_id": r[3], "month": r[4],
                 "kind": r[5], "amount": r[-2], "aum": r[-1]}
        if with_batch:
            value["batch_id"] = r[6]
        if with_source:
            value["source"] = "import"
        values.append(value)
    for i in range(0, len(values), CHUNK):
        db.execute(insert(Brokerage), values[i:i + CHUNK])
    db.flush()
    return len(values)


# ---------------------------------------------------------------- deleting a batch

def delete_batch(db: Session, firm_id: int, batch_id: int) -> dict:
    """Remove a batch and the lines only it brought, and rebuild the months its lines were in. A
    line another batch also brought (a re-upload, an overlapping statement, the unpaid report of a
    line this one paid) stays and passes to the oldest such batch. Seeded figures for those months
    do not come back. The stored file goes too when nothing else reads it. Holds the firm's import
    lock, so it never interleaves with an import or another delete. Flushes."""
    lock_firm(db, firm_id)
    batch = batch_of(db, firm_id, batch_id)
    if batch.status in RUNNING:
        raise BrokerageError("This file is still being read. Wait until it finishes, then delete it.")
    L, LB = BrokerageLine, BrokerageLineBatch
    owned = db.execute(select(L.id, L.month).where(L.firm_id == firm_id, L.batch_id == batch.id)).all()
    months = sorted({month for _, month in owned})
    ids = [line_id for line_id, _ in owned]
    heirs: dict[int, int] = {}  # line -> the oldest other batch that brought it
    for i in range(0, len(ids), CHUNK):
        heirs.update(db.execute(select(LB.line_id, func.min(LB.batch_id))
                                .where(LB.firm_id == firm_id, LB.line_id.in_(ids[i:i + CHUNK]), LB.batch_id != batch.id)
                                .group_by(LB.line_id)).all())
    by_heir: dict[int, list[int]] = {}
    for line_id, heir in heirs.items():
        by_heir.setdefault(heir, []).append(line_id)
    for heir, line_ids in by_heir.items():
        for i in range(0, len(line_ids), CHUNK):
            db.execute(update(L).where(L.id.in_(line_ids[i:i + CHUNK])).values(batch_id=heir)
                       .execution_options(synchronize_session=False))
    gone = [line_id for line_id in ids if line_id not in heirs]
    removed = 0
    for i in range(0, len(gone), CHUNK):
        removed += db.execute(delete(L).where(L.firm_id == firm_id, L.id.in_(gone[i:i + CHUNK]))
                              .execution_options(synchronize_session=False)).rowcount or 0
    db.execute(delete(LB).where(LB.firm_id == firm_id, LB.batch_id == batch.id).execution_options(synchronize_session=False))
    stored_id = batch.stored_file_id
    db.delete(batch)
    db.flush()
    rollup(db, firm_id, months)
    file_deleted = False
    if stored_id is not None:
        others = db.scalar(select(func.count()).select_from(BrokerageBatch).where(BrokerageBatch.stored_file_id == stored_id))
        uploads = db.scalar(select(func.count()).select_from(RtaUploadFile).where(RtaUploadFile.stored_file_id == stored_id))
        stored = db.get(StoredFile, stored_id)
        if not others and not uploads and stored is not None and stored.firm_id == firm_id and stored.deleted_at is None:
            soft_delete(db, stored)
            file_deleted = True
    return {"deleted": batch_id, "lines": removed, "kept": len(heirs), "months": [m.isoformat() for m in months],
            "file_deleted": file_deleted}


# ---------------------------------------------------------------- reading back

def month_totals(db: Session, firm_id: int, start: date | None = None, end: date | None = None,
                 arn_id: int | None = None) -> list[dict]:
    """Per month: lines, gross by type (paid), TDS, GST, net, unpaid and forfeited, what could not
    be counted (no AMC) and what the monthly `brokerage` table holds for the month (one ARN's
    lines and rows when `arn_id` is given)."""
    L = BrokerageLine
    where = [L.firm_id == firm_id]
    if arn_id is not None:
        where.append(L.arn_id == arn_id)
    if start:
        where.append(L.month >= start.replace(day=1))
    if end:
        where.append(L.month <= end.replace(day=1))
    paid = L.status == "paid"

    def paid_sum(column, *extra):
        return func.coalesce(func.sum(case((and_(paid, *extra), column), else_=0)), 0)

    q = (select(
        L.month, func.count(), func.count(func.distinct(L.batch_id)),
        paid_sum(L.gross, L.type == "upfront"), paid_sum(L.gross, L.type == "trail"),
        paid_sum(L.gross, L.type == "incentive"), paid_sum(L.gross, L.type == "clawback"),
        paid_sum(L.gross), paid_sum(L.tds), paid_sum(L.gst), paid_sum(L.net),
        func.coalesce(func.sum(case((L.status == "unpaid", L.gross), else_=0)), 0),
        func.coalesce(func.sum(case((L.status == "forfeited", L.gross), else_=0)), 0),
        paid_sum(L.gross, L.amc_id.is_(None)),
    ).where(*where).group_by(L.month).order_by(L.month))
    months = db.execute(q).all()
    if not months:
        return []
    table_where = [Brokerage.firm_id == firm_id, Brokerage.month.in_([m[0] for m in months])]
    if arn_id is not None:
        table_where.append(Brokerage.arn_id == arn_id)
    in_table = dict(db.execute(select(Brokerage.month, func.sum(Brokerage.amount)).where(*table_where)
                               .group_by(Brokerage.month)).all())
    out = []
    for (month, lines, batches, upfront, trail, incentive, clawback, gross, tds, gst, net, unpaid, forfeited,
         not_counted) in months:
        out.append({
            "month": month, "lines": lines, "batches": batches, "upfront": _f(upfront), "trail": _f(trail),
            "incentive": _f(incentive), "clawback": _f(clawback), "gross": _f(gross), "tds": _f(tds), "gst": _f(gst),
            "net": _f(net), "unpaid": _f(unpaid), "forfeited": _f(forfeited), "not_counted": _f(not_counted),
            "counted": _f(gross - not_counted), "in_brokerage": _f(in_table.get(month) or 0),
        })
    return out


def _f(value: Decimal | int | float | None) -> float:
    return round(float(value or 0), 2)
