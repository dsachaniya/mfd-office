"""Registrar transaction feeds into ledger rows: CAMS WBR2, KFintech MFSD201 / MFSD307.

Entry point: `apply_transactions(db, firm_id, rta, table, resolve_scheme, firm_arn_codes)`.
`table` is anything with `.header` and `.rows` (a row is a dict, a list in header order, or an
object with `.cells`); `app.services.rta.readers.RawTable` fits. Nothing is committed: the
caller owns the database transaction.

What happens to a row
- Its broker code must be one of the firm's ARNs, or the row is quarantined (returned, not saved).
- CAMS TRXNTYPE / KFintech TRFLAG → TD_PURRED say which way units move (see codes.py).
- A reversal (TRXNMODE / TRNMODE R, a reversal type code, a rejection, or negative units) is saved
  with type `reversal` and status `reversal`; the original it undoes gets type and status `reversed`
  and is linked to it (reversed_by_id). Both types sit outside TXN_IN / TXN_OUT / TXN_OTHER, so a
  reader that forgets `live()` still counts neither. The registrar's own codes stay in raw_type.
  The original is found by its number (CAMS USRTRXNO or ORIGINAL_TRXNNO, KFintech TD_PTRNO), or
  else by folio, scheme and units with the amount (or NAV) agreeing, within 45 days.
- A merger (SOM / SIM) is saved as a switch out and a switch in that carry the old scheme's cost,
  so units and cost move to the new scheme and no gain is made.
  A merger told apart only by its description (a plain SO / SI) is saved with ":MERGER" added to
  raw_type, so app.services.tax.merger_side sees it too.
- A row the office locked (a manual correction) is never marked reversed nor shrunk as an opening
  lot; a locked CAS row is still retired beside registrar rows (so units are not counted twice), with
  a warning naming it.
- The registrar's EUIN declaration flag goes to Transaction.euin_declined (see euin_declined()).
- A change of broker (TICOB / TOCOB) goes to `broker_changes`, never into units.
- Stamp duty is added to the cost of what is bought, unless the file's amount already includes it
  (the amount is the units at the NAV plus the stamp duty).
- Registrar rows after CAS rows: once registrar rows for a scheme are written into a folio, the
  CAS rows (up to the registrar's last row) and hand-entered purchases (an investor's, not an office
  correction kept locked; at any later date, since the feed brings the firm's purchases) of that
  scheme in the same folio from the registrar's first row on, and those in an external folio with the
  same folio number (the '<folio> elsewhere' folio a CAS import or a hand entry makes beside a
  registrar folio), are retired (type and status `replaced`, the type they had kept in raw_type), so
  their units are not counted twice. Rows dated before the registrar's first row in the same folio
  stay: they are history the registrar file lacks (outside it they stay only when the file has no
  closing balance to open a lot with). Hand entries of the fund in the investor's numberless folios
  (EXT-…) may be a holding elsewhere, so they stay, with a warning to retire one that is this holding.
- A closing balance (on a transaction row, an AUM row on its own, or the units of an incoming change
  of broker) becomes an OPEN lot only when the history before the file is missing; otherwise a
  difference is just reported. When real rows dated before an OPEN lot arrive later, the lot
  shrinks by the units they explain, and is retired (type and status `replaced`) once they cover it.
- An investor erased at their request (DPDP; see app.services.data_erasure) is not brought back: a
  row whose PAN (or, with no PAN, folio) is on the firm's suppression list and that no folio we hold
  claims is filed under the anonymised record the erasure kept, and no client is created and no
  personal field written; when no record was kept, the row is skipped with a warning (`skipped`).
- A new PAN the firm's plan has no room for (billing's client limit) is refused: each of that
  investor's rows is an error with the plan's message and is not saved (a change of broker too, so a
  later file brings it in after an upgrade), and every other row of the file still imports.
- The firm's rows for a folio we hold only as one held outside the firm count in the firm's business
  (see _Import.agent_folio): a folio filed outside only for lack of the office's word (an investor's
  statement naming the firm's ARN) or holding this fund's own entries (a hand entry) becomes the
  firm's, history kept; one of another distributor's or a Direct holding gets a folio of the firm's
  own beside it with the same number (the outside one renamed '<folio> elsewhere' when the numbers
  clash) and keeps its other funds; one the office marked as held elsewhere stays so, with a warning.
- Dedupe: openreversefeed's keys (see dedupe_key); a row without a transaction number gets a key
  hashed from folio, scheme, type, units and amount. A row the old importer (rta_import) saved under
  its own ref is a duplicate too.

Ledger statuses (Transaction.rta_status): NULL or "ok" count; "reversed" (undone by a reversal),
"reversal" (the undoing row) and "replaced" (an OPEN lot whose real history later arrived, or a
CAS row the registrar feed now carries) do not. Every reader of transactions should apply `live()`; the types above make it safe if one does not.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

from sqlalchemy import exists, func, or_, select
from sqlalchemy.orm import Session, aliased

from ...model_parts.broker_changes import BrokerChange
from ...model_parts.corrections import Correction
from ...model_parts.data_requests import ErasedSubject
from ...models import TXN_IN, TXN_OUT, Arn, Client, Folio, NavHistory, Scheme, Transaction
from .. import portfolio
from .codes import IN, OUT, Code, classify_cams, classify_kfin, is_reversal
from .feed_common import RowError
from .folio import folio_key, norm_folio

RTAS = {"CAMS": "CAMS", "KFINTECH": "KFINTECH", "KFIN": "KFINTECH", "KARVY": "KFINTECH"}
PAN = re.compile(r"^[A-Z]{5}[0-9]{4}[A-Z]$")
Q2, Q4 = Decimal("0.01"), Decimal("0.0001")
ZERO = Decimal(0)
UNIT_TOLERANCE = Decimal("0.001")
LOG_CAP = 500
LIVE_STATUSES = ("ok",)  # plus NULL (rows from before statuses existed, CAS, manual)
# Types for rows that no longer count; none is in TXN_IN, TXN_OUT or TXN_OTHER.
TYPE_REVERSAL, TYPE_REVERSED, TYPE_REPLACED = "reversal", "reversed", "replaced"
REVERSAL_WINDOW = timedelta(days=45)  # a reversal matched without a number must be this close to its original
ERASED_SKIP = "investor erased at their request; row not imported"

# ---------------------------------------------------------------------------------------
# COLUMN PROFILES. Matching ignores case, spaces and punctuation; the first alias the file
# has wins. CAMS names are WBR2 DBF fields, KFintech names are MFSD201 / MFSD307 DBF fields
# plus the English and Detailed CSV headers. A DBF field name holds at most 10 characters, so
# each longer name is followed by its cut form (TRNSERIALNO, TRNSERIALN). To be checked against
# real files.
# ---------------------------------------------------------------------------------------
PROFILES: dict[str, dict[str, list[str]]] = {
    "CAMS": {
        "usr_no": ["USRTRXNO", "USR_TRXNO", "USERTRXNNO", "User Transaction Number", "User Trxn No"],
        "orig_no": ["ORIGINAL_TRXNNO", "ORIGINAL_T", "ORIG_TRXNNO", "ORIG_TRXNN", "ORIGINALTRXNNO", "ORIGINALTR",
                    "Original Transaction Number"],
        "txn_no": ["TRXNNO", "TRXN_NO", "TRNSERIALNO", "TRNSERIALN", "TRXNSERIALNO", "TRXNSERIAL", "Transaction Number",
                   "Transaction No"],
        "folio": ["FOLIO_NO", "FOLIONO", "FOLIO", "Folio Number", "Folio No"],
        "product_code": ["PRODCODE", "PROD_CODE", "Product Code"],
        "scheme_code": ["SCHEME_CODE", "SCHEME_COD", "SCHEMECODE", "SCH_CODE", "Scheme Code"],
        "amc_code": ["AMC_CODE", "AMCCODE", "AMC Code"],
        "scheme_name": ["SCHEME", "SCHEME_NAME", "SCHEME_NAM", "Scheme Name"],
        "isin": ["ISIN", "ISIN_NO"],
        "amfi_code": ["AMFI_CODE", "AMFICODE", "AMFI Code"],
        "units": ["UNITS", "TRXN_UNITS", "Transaction Units"],
        "amount": ["AMOUNT", "TRXN_AMOUNT", "TRXN_AMOUN", "Transaction Amount"],
        "date": ["TRADDATE", "TRAD_DATE", "Trade Date", "Transaction Date", "TRXN_DATE"],
        "as_on": ["ASONDATE", "AS_ON_DATE", "As On Date", "REP_DATE", "Report Date"],
        "mode": ["TRXNMODE", "TRXN_MODE", "Transaction Mode"],
        "type": ["TRXNTYPE", "TRXN_TYPE", "Transaction Type"],
        "nature": ["TRXN_NATUR", "TRXN_NATURE", "TRXNNATURE", "TRXN_DESC", "Transaction Nature", "Transaction Description", "Nature"],
        "nav": ["PURPRICE", "PUR_PRICE", "NAV", "PRICE"],
        "broker": ["BROKCODE", "BROK_CODE", "BROKER_CODE", "BROKER_COD", "Broker Code", "ARN", "ARN Code"],
        "sub_broker": ["SUBBROK", "SUB_BROK", "SUB_BROKER", "SUB_BRK_AR", "Sub Broker Code", "Sub Broker"],
        "other_broker": ["SRC_BRK_CO", "OLD_BROKER", "OLD_BROK", "PREV_BROK", "FROM_BROKER", "NEW_BROKER", "Old Broker Code"],
        "euin": ["EUIN", "EUIN_NO", "EUIN Code"],
        "euin_declined": ["EUIN_OPT", "EUIN_OPTED", "EUIN Opted", "EUIN Declaration"],
        "pan": ["PANNO", "PAN", "PAN_NO", "INV_PAN", "PAN Number"],
        "name": ["INVNAME", "INV_NAME", "Investor Name", "Name"],
        "email": ["EMAIL", "INV_EMAIL", "Email ID"],
        "mobile": ["MOBILE", "MOBILE_NO", "INV_MOBILE", "Mobile Number"],
        "reinvest": ["REINVEST_F", "REINVEST_FLAG", "REINVESTF", "Reinvest Flag"],
        "stamp_duty": ["STAMP_DUTY", "STAMPDUTY", "Stamp Duty"],
        "stt": ["STT"],
        "balance": ["CLOS_BAL", "CLOSING_BALANCE", "CLOSING_BA", "Closing Balance", "BALANCE_UNITS", "BALANCE_UN",
                    "Unit Balance", "Balance Units"],
        "cost": ["COST_VALUE", "COSTVALUE", "PURCHASE_COST", "PURCHASE_C", "Cost Value", "Invested Amount"],
    },
    "KFINTECH": {
        "inward_no": ["INWARDNUM0", "INWARDNO", "INWARDNUM", "Inward Number", "Inward No"],
        "txn_no": ["TD_TRNO", "TRNO", "Transaction Number", "Transaction No", "Trxn No"],
        "parent_no": ["TD_PTRNO", "PTRNO", "Parent Transaction Number", "Parent Trxn No", "Parent Transaction No",
                      "Original Transaction Number"],
        "folio": ["TD_ACNO", "ACNO", "Folio Number", "Folio No", "Account Number", "FOLIO"],
        "amc_code": ["TD_FUND", "FUND", "Fund Code", "Fund", "AMC Code"],
        "product_code": ["FMCODE", "Product Code", "Scheme Code", "SCHEMECODE"],
        "scheme_plan": ["SCHPLN", "SCHEMEPLAN", "Scheme Plan", "Plan"],
        "scheme_name": ["FUNDDESC", "Fund Description", "Scheme Name", "Scheme Description", "SCHEME"],
        "isin": ["ISIN", "ISIN_NO", "ISIN Number"],
        "amfi_code": ["AMFI_CODE", "AMFICODE", "AMFI Code"],
        "units": ["TD_UNITS", "Units", "Transaction Units"],
        "amount": ["TD_AMT", "AMT", "Amount", "Transaction Amount", "Gross Amount"],
        "nav": ["TD_NAV", "NAV", "TD_POP", "Price", "Purchase Price"],
        "date": ["TD_TRDT", "TRDT", "Transaction Date", "Trade Date"],
        "as_on": ["ASONDATE", "AS_ON_DATE", "As On Date", "Report Date"],
        "mode": ["TRNMODE", "TD_TRNMODE", "Transaction Mode", "Trxn Mode"],
        "purred": ["TD_PURRED", "PURRED", "Purchase/Redemption", "Purchase Redemption", "Pur/Red", "Purred"],
        "flag": ["TRFLAG", "TD_TRFLAG", "Transaction Flag", "Trxn Flag", "TR Flag"],
        "type": ["TD_TRTYPE", "TRTYPE", "Transaction Type", "Transaction Head", "Trxn Type"],
        "nature": ["TRDESC", "TD_TRDESC", "Transaction Description", "Description", "Trxn Description"],
        "broker": ["BROK_CODE", "BROKCODE", "TD_AGENT", "Agent Code", "TD_BROKER", "Broker Code", "Broker", "ARN"],
        "sub_broker": ["SUBBROK", "SUB_BROKER", "TD_SUBBROK", "Sub Broker Code", "Sub Broker", "Sub Agent Code"],
        "other_broker": ["OLD_BROKER", "OLD_BROK_CODE", "OLD_BROK_C", "OLDBROKCODE", "OLDBROKCOD", "Old Agent Code",
                         "Previous Broker", "NEW_BROKER"],
        "euin": ["EUIN", "TD_EUIN", "EUIN Code"],
        "euin_declined": ["EUINOPT", "EUIN_OPT", "EUINDECLAR", "EUIN Declaration", "EUIN Opted"],
        "pan": ["PANNO", "PAN1", "PAN", "PAN Number", "PANGNO"],
        "name": ["INV_NAME", "INVNAME", "Investor Name", "Name"],
        "email": ["EMAIL", "Email ID", "INV_EMAIL"],
        "mobile": ["MOBILE", "Mobile Number", "MOBILE_NO"],
        "reinvest": ["DIVOPT", "DIV_OPT", "Dividend Option", "IDCW Option"],
        "stamp_duty": ["STAMPDUTY", "STAMP_DUTY", "TD_STAMPDUTY", "TD_STAMPDU", "Stamp Duty"],
        "stt": ["STT", "TD_STT"],
        "balance": ["CLOS_BAL", "CLOSING_BALANCE", "CLOSING_BA", "Closing Balance", "BALANCE_UNITS", "BALANCE_UN",
                    "Balance Units", "Unit Balance"],
        "cost": ["COST_VALUE", "COSTVALUE", "PURCHASE_COST", "PURCHASE_C", "Cost Value", "Invested Amount"],
    },
}
SCHEME_FIELDS = ("product_code", "scheme_code", "isin", "amfi_code", "scheme_name")
TYPE_FIELDS = {"CAMS": ("type", "nature"), "KFINTECH": ("flag", "purred", "type", "nature")}


# The registrar's EUIN declaration flag: the investor signed that the sale was execution-only (no advice),
# so the row may carry no EUIN. Assumed from the field names (no real sample seen yet): Y / YES / 1 / TRUE
# mean the declaration was signed, N / NO / 0 / FALSE that it was not, blank or anything else unknown.
EUIN_DECLINED_YES = ("Y", "YES", "1", "TRUE", "T")
EUIN_DECLINED_NO = ("N", "NO", "0", "FALSE", "F")


def euin_declined(value: str) -> bool | None:
    flag = (value or "").strip().upper()
    if flag in EUIN_DECLINED_YES:
        return True
    if flag in EUIN_DECLINED_NO:
        return False
    return None


# Mirrors app.services.tax.merger_side's codes (tax is not imported here: it pulls in the request layer).
MERGER_CODES = ("SOM", "SIM", "TRMO", "TRMI")


def merger_raw_type(code: Code, raw_type: str) -> str:
    """The raw_type to save. A merger told apart only by its description (a plain SO / SI whose nature says
    "merger") gets ":MERGER" added, so tax.merger_side sees it; the ref keeps the registrar's own code."""
    raw = raw_type or ""
    if not code.merger or "MERGER" in raw.upper():
        return raw
    parts = [p for p in re.split(r"[^A-Z]+", raw.upper()) if p]
    if any(p.startswith(c) for p in parts for c in MERGER_CODES):
        return raw
    return f"{raw[:33]}:MERGER" if raw else "MERGER"


class TxnFileError(ValueError):
    """The whole table cannot be read as a transaction feed; the message says why."""


# ---------------------------------------------------------------- cells

def norm_header(text: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(text or "").lower())


def cell_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, float):
        return repr(value).removesuffix(".0")
    return str(value).strip()


def parse_number(value: Any) -> Decimal | None:
    """'' -> 0, '1,23,456.78' -> 123456.78, '(12.5)' -> -12.5, '12.5-' -> -12.5, unreadable -> None."""
    if isinstance(value, Decimal):
        return value if value.is_finite() else None
    if isinstance(value, int | float) and not isinstance(value, bool):
        try:
            found = Decimal(str(value))
        except InvalidOperation:
            return None
        return found if found.is_finite() else None
    text = cell_text(value).replace(",", "").replace("₹", "").replace(" ", "")
    if not text:
        return ZERO
    negative = text.startswith("(") and text.endswith(")") or text.endswith("-") and len(text) > 1
    try:
        found = Decimal(text.strip("()").rstrip("-"))
    except InvalidOperation:
        return None
    if not found.is_finite():
        return None
    return -found if negative else found


@dataclass
class Line:
    number: int
    cells: dict[str, Any]


def rows_of(table: Any) -> list[Line]:
    header = [norm_header(h) for h in (getattr(table, "header", None) or [])]
    numbers = getattr(table, "line_numbers", None) or getattr(table, "row_numbers", None)
    out = []
    for i, raw in enumerate(getattr(table, "rows", None) or []):
        number = numbers[i] if numbers and i < len(numbers) else getattr(raw, "line", None) or i + 1
        cells_raw = getattr(raw, "cells", raw)
        if isinstance(cells_raw, dict):
            cells = {norm_header(k): v for k, v in cells_raw.items()}
        else:
            cells = {h: v for h, v in zip(header, cells_raw, strict=False) if h}
        if any(cell_text(v) for v in cells.values()):
            out.append(Line(int(number), cells))
    return out


class Columns:
    def __init__(self, aliases: dict[str, Sequence[str]], available: Iterable[str]):
        have = set(available)
        self.map: dict[str, str] = {}
        for name, names in aliases.items():
            for alias in names:
                if norm_header(alias) in have:
                    self.map[name] = norm_header(alias)
                    break

    def __contains__(self, name: str) -> bool:
        return name in self.map

    def raw(self, line: Line, name: str) -> Any:
        key = self.map.get(name)
        return line.cells.get(key) if key else None

    def text(self, line: Line, name: str) -> str:
        return cell_text(self.raw(line, name))


# ---------------------------------------------------------------- dates

NUMERIC_DATE = re.compile(r"^(\d{1,2})[/\-.](\d{1,2})[/\-.](\d{2}|\d{4})$")
NAMED_FORMATS = ("%d-%b-%Y", "%d-%b-%y", "%d %b %Y", "%d-%B-%Y", "%d/%b/%Y", "%d %B %Y", "%b %d %Y", "%d%b%Y")
ISO_FORMATS = ("%Y-%m-%d", "%Y/%m/%d", "%Y%m%d", "%Y.%m.%d")


def _date_part(value: Any) -> str:
    text = cell_text(value).strip()
    if re.match(r"^\d{4}-\d{2}-\d{2}T", text):  # ISO date and time
        text = text[:10]
    if " " in text and ":" in text:  # drop a time part
        text = text.split(" ")[0] if NUMERIC_DATE.match(text.split(" ")[0]) or "-" in text.split(" ")[0] else text.rsplit(" ", 1)[0]
    return text


def date_order(values: Iterable[Any], as_on: Iterable[Any] = (), today: date | None = None) -> tuple[str, str]:
    """Day/month order for one file, decided from all its dates (transaction dates in `values`,
    report dates in `as_on`). Returns (order, basis):
    - 'proven': some date can only be read one way (a part above 12) and none disagrees;
    - 'mixed': dates disagree; read day first (the Indian order);
    - 'checked': every date could be either, but only one order keeps them all real, no later
      than tomorrow, and no transaction after the report date;
    - 'guessed': both orders fit; read day first;
    - 'none': no numeric dates (named months, ISO or real dates), so the order does not matter."""
    texts = [_date_part(v) for v in values if not isinstance(v, date) and cell_text(v)]
    ends = [_date_part(v) for v in as_on if not isinstance(v, date) and cell_text(v)]
    texts, ends = [t for t in texts if NUMERIC_DATE.match(t)], [t for t in ends if NUMERIC_DATE.match(t)]
    day_first = month_first = 0
    for text in texts + ends:
        m = NUMERIC_DATE.match(text)
        a, b = int(m.group(1)), int(m.group(2))
        if a > 12 >= b:
            day_first += 1
        elif b > 12 >= a:
            month_first += 1
    if month_first and not day_first:
        return "mdy", "proven"
    if day_first and not month_first:
        return "dmy", "proven"
    if day_first and month_first:
        return "dmy", "mixed"
    if all(parse_date(t, "dmy") == parse_date(t, "mdy") for t in texts + ends):  # none, or only 05/05 and the like
        return "dmy", "none"
    latest = (today or date.today()) + timedelta(days=1)
    fits = []
    for order in ("dmy", "mdy"):
        days = [parse_date(t, order) for t in texts]
        reports = [parse_date(t, order) for t in ends]
        if any(d is None or d > latest for d in days + reports):
            continue
        if days and reports and max(days) > max(reports):
            continue
        fits.append(order)
    if len(fits) == 1:
        return fits[0], "checked"
    return "dmy", "guessed"


def parse_date(value: Any, order: str = "dmy") -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = _date_part(value)
    if not text or set(text) <= {"0", "-", "/", " ", "."}:
        return None
    if m := NUMERIC_DATE.match(text):
        a, b, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if len(m.group(3)) == 2:
            y += 2000 if y < 70 else 1900
        day, month = (a, b) if order == "dmy" else (b, a)
        try:
            return date(y, month, day)
        except ValueError:
            return None
    for fmt in (*ISO_FORMATS, *NAMED_FORMATS):
        try:
            return datetime.strptime(text.title() if "%b" in fmt or "%B" in fmt else text, fmt).date()
        except ValueError:
            continue
    return None


# ---------------------------------------------------------------- schemes

@dataclass(frozen=True)
class SchemeRef:
    """Everything a row says about its scheme; a resolver turns it into a Scheme."""

    rta: str
    amc_code: str = ""
    product_code: str = ""
    scheme_code: str = ""
    scheme_plan: str = ""
    isin: str = ""
    amfi_code: str = ""
    name: str = ""

    @property
    def code(self) -> str:
        return self.product_code or self.scheme_code or (self.amc_code + self.scheme_plan) or self.isin or self.amfi_code


ResolveScheme = Callable[[SchemeRef], Scheme | None]


def default_resolver(db: Session) -> ResolveScheme:
    """ISIN, then AMFI code, then exact name, through the existing importer's SchemeFinder. Product
    codes need the scheme master (a resolver that knows them can be passed in instead)."""
    from ..rta_import import SchemeFinder

    finder = SchemeFinder(db)
    return lambda ref: finder.find(ref.isin, ref.amfi_code, ref.name)


# ---------------------------------------------------------------- result

@dataclass
class TxnImportResult:
    rta: str
    total: int = 0
    imported: int = 0
    duplicates: int = 0
    reversals: int = 0  # reversal / rejection rows saved
    reversed: int = 0  # originals marked reversed
    unmatched_reversals: int = 0
    broker_changes: int = 0
    opening_lots: int = 0
    replaced_opening_lots: int = 0
    shrunk_opening_lots: int = 0  # OPEN lots made smaller by earlier rows that explain part of them
    replaced_cas_rows: int = 0  # rows from a CAS statement that this file's registrar rows now carry
    replaced_hand_rows: int = 0  # purchases entered by hand that this file's registrar rows now carry
    skipped: int = 0
    errors: int = 0
    new_clients: int = 0
    new_folios: int = 0
    unnumbered: int = 0  # rows without a transaction number, keyed by their contents
    date_order: str = "dmy"
    date_order_basis: str = "none"  # proven | checked | guessed | mixed | none (see date_order())
    quarantined: list[dict] = field(default_factory=list)
    switch_pairs: list[tuple[int, int]] = field(default_factory=list)
    reconciliation: list[dict] = field(default_factory=list)
    log: list[dict] = field(default_factory=list)
    dropped: int = 0

    def note(self, row: int, level: str, message: str) -> None:
        if len(self.log) < LOG_CAP:
            self.log.append({"row": row, "level": level, "message": message})
        else:
            self.dropped += 1

    @property
    def status(self) -> str:
        if not self.errors:
            return "processed"
        return "partial" if self.imported or self.duplicates else "failed"

    def as_dict(self) -> dict:
        out = {k: v for k, v in self.__dict__.items()}
        out["switch_pairs"] = [list(p) for p in self.switch_pairs]
        out["status"] = self.status
        return out


# ---------------------------------------------------------------- one row

@dataclass
class Rec:
    line: int
    code: Code
    reversal: bool
    raw_type: str
    txn_no: str
    match_nos: tuple[str, ...]  # numbers that point at the original, for a reversal
    folio: str
    fkey: str
    pan: str
    name: str
    email: str
    mobile: str
    scheme: Scheme | None
    scheme_ref: SchemeRef
    date: date
    units: Decimal
    amount: Decimal
    nav: Decimal
    broker: str
    other_broker: str
    sub_broker: str
    euin: str
    stamp: Decimal
    balance: Decimal | None
    cost: Decimal | None
    ref: str
    legacy_ref: str = ""  # the key the old importer (rta_import.make_ref) gave the same row
    negative: bool = False  # units (or amount) were signed negative in the file
    unnumbered: bool = False  # no transaction number: ref is built from the row's contents
    pair: Rec | None = None
    txn: Transaction | None = None
    carried_cost: Decimal | None = None
    euin_declined: bool | None = None  # the investor signed the EUIN declaration (execution-only)

    @property
    def kind(self) -> str:
        return self.code.kind or ""

    @property
    def is_balance(self) -> bool:
        return self.code.action == "balance"


def short_ref(ref: str) -> str:
    return ref if len(ref) <= 60 else f"{ref[:19]}#{hashlib.sha1(ref.encode()).hexdigest()}"


def dedupe_key(rta: str, *, usr_no: str = "", raw_type: str = "", txn_no: str = "", parent_no: str = "",
               folio: str = "", when: date) -> str:
    """openreversefeed's keys. CAMS: original (user) trxn no + type + trxn no + date.
    KFintech: trno + parent trno + folio + date."""
    if rta == "CAMS":
        return short_ref(f"C:{usr_no}:{raw_type}:{txn_no}:{when:%Y%m%d}")
    return short_ref(f"K:{txn_no}:{parent_no}:{folio}:{when:%Y%m%d}")


def content_key(rta: str, *, fkey: str, scheme: str, raw_type: str, units: Decimal, amount: Decimal, when: date,
                usr_no: str = "", parent_no: str = "") -> str:
    """Key for a row with no transaction number: its folio, scheme, type, units, amount and date,
    hashed. It never looks like a numbered key ('#' where the number would be), so a reversal
    looked up by number cannot hit it. The caller adds '/2', '/3' … for repeats within one file."""
    digest = hashlib.sha1(f"{fkey}|{scheme}|{raw_type}|{units}|{amount}|{usr_no}|{parent_no}".encode()).hexdigest()[:16]
    if rta == "CAMS":
        return f"C:#{digest}:{raw_type[:12]}::{when:%Y%m%d}"
    return f"K:#{digest}::{fkey[:20]}:{when:%Y%m%d}"


def legacy_ref(rta: str, txn_no: str, folio_no: str, scheme: Scheme | None) -> str:
    """The ref app.services.rta_import.make_ref wrote, so files the old importer loaded are not loaded twice."""
    if not txn_no or not folio_no or scheme is None:
        return ""
    ref = f"{rta[0]}:{txn_no}:{folio_no}:{scheme.amfi_code}"
    return ref if len(ref) <= 60 else f"{ref[:19]}:{hashlib.sha1(ref.encode()).hexdigest()}"


def arn_key(code: str) -> str:
    text = re.sub(r"[^A-Z0-9]", "", (code or "").upper()).removeprefix("ARN")
    return text.lstrip("0") or text


def rta_code(rta: str) -> str:
    code = RTAS.get(re.sub(r"[^A-Z]", "", (rta or "").upper()))
    if code is None:
        raise TxnFileError(f"Unknown registrar {rta!r}: use CAMS or KFINTECH")
    return code


def live():
    """Rows that count towards units, cost and flows."""
    return or_(Transaction.rta_status.is_(None), Transaction.rta_status.in_(LIVE_STATUSES))


def folio_rank(fo: Folio) -> tuple:
    """Which of several folios with the same number takes registrar rows: the firm's own first, then
    one not marked 'elsewhere', then the oldest."""
    return (fo.held_via != "agent", "elsewhere" in (fo.folio_no or "").lower(), fo.id or 0)


def with_stamp_duty(amount: Decimal, units: Decimal, nav: Decimal, stamp: Decimal) -> Decimal:
    """What the units of a purchase cost. Some files give the amount paid (stamp duty inside it, so
    amount = units x NAV + stamp duty), others the amount invested (units x NAV); stamp duty is added
    only to the second."""
    if stamp <= 0:
        return amount
    if nav > 0 and units > 0 and amount - units * nav >= stamp / 2:
        return amount
    return amount + stamp


def like_escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


# ---------------------------------------------------------------- the import

class _Import:
    def __init__(self, db: Session, firm_id: int, rta: str, upload_id: int | None, result: TxnImportResult):
        self.db, self.firm_id, self.rta, self.upload_id, self.result = db, firm_id, rta, upload_id, result
        arns = list(db.scalars(select(Arn).where(Arn.firm_id == firm_id).order_by(Arn.is_primary.desc(), Arn.id)))
        self.primary_arn = arns[0].id if arns else None
        self.arn_by_key = {arn_key(a.code): a.id for a in arns}
        self.clients = {c.pan: c for c in db.scalars(select(Client).where(Client.firm_id == firm_id, Client.pan.is_not(None)))}
        self.folios: dict[tuple[int, int, str], Folio] = {}
        self.by_key: dict[str, list[Folio]] = {}
        for fo in db.scalars(select(Folio).join(Client, Client.id == Folio.client_id).where(Client.firm_id == firm_id)):
            self.remember(fo)
        self.created: set[int] = set()  # transaction ids written by this import
        self.locked = False  # holds cas_import's import lock
        self.written: set[tuple[int, int]] = set()  # (folio_id, scheme_id) that got registrar rows from this import
        # (folio_id, scheme_id) -> first and last file date, latest closing balance, cost, nav seen
        self.touched: dict[tuple[int, int], dict] = {}
        self.suppressions: dict[tuple[str, str, int | None], ErasedSubject | None] = {}
        self.refused: dict[str, str] = {}  # PAN -> why no client could be made for it (the plan's client limit)
        self.marked: dict[int, bool] = {}  # folio id -> the office marked it as held elsewhere

    def remember(self, fo: Folio) -> None:
        self.folios[(fo.client_id, fo.amc_id, folio_key(fo.folio_no))] = fo
        self.by_key.setdefault(folio_key(fo.folio_no), []).append(fo)

    def arn_for(self, broker: str) -> int | None:
        return self.arn_by_key.get(arn_key(broker), self.primary_arn)

    def erased(self, rec: Rec, amc_id: int | None) -> ErasedSubject | None:
        """The suppression entry for the row's PAN, or (only for a row with no PAN) its folio."""
        from ..data_erasure import suppressed

        key = ("pan", rec.pan, None) if rec.pan else ("folio", rec.folio, amc_id)
        if key not in self.suppressions:
            self.suppressions[key] = (suppressed(self.db, self.firm_id, pan=rec.pan) if rec.pan
                                      else suppressed(self.db, self.firm_id, folio_no=rec.folio, amc_id=amc_id))
        return self.suppressions[key]

    # -- who and which folio

    def owner(self, rec: Rec, create: bool) -> tuple[Client | None, Folio | None, str | None]:
        amc_id = rec.scheme.amc_id if rec.scheme else None
        # the firm's own folio before one held elsewhere (a CAS or hand-entered folio with the same number)
        same = sorted((f for f in self.by_key.get(rec.fkey, []) if amc_id is None or f.amc_id == amc_id), key=folio_rank)
        # The folio first (firm + fund house + folio number), the PAN only after: a minor's folio filed
        # under the guardian's PAN was moved to the minor by the investor master, and must stay there.
        if amc_id is not None and same and len({f.client_id for f in same}) == 1:
            folio, client = same[0], self.db.get(Client, same[0].client_id)
            if create and folio.held_via != "agent":
                folio = self.agent_folio(client, folio, rec)
            return client, folio, None
        client = self.clients.get(rec.pan) if rec.pan else None
        if client is None and not rec.pan and len({f.client_id for f in same}) == 1:
            client = self.db.get(Client, same[0].client_id)
        if client is None and (entry := self.erased(rec, amc_id)):
            # erased at their request: the anonymised record kept, never a new client; none kept, no row
            client = self.db.get(Client, entry.client_id) if entry.client_id else None
            if client is None or client.firm_id != self.firm_id:
                return None, None, ERASED_SKIP
        if client is None and not rec.pan:
            return None, None, "no PAN on the row and the folio is not one we already hold, so the investor is unknown"
        folio = None
        if client is not None:
            mine = [f for f in same if f.client_id == client.id]
            folio = mine[0] if len(mine) == 1 or mine and amc_id is not None else None
        if not create:
            return client, folio, None
        if client is None:
            if len(rec.name) < 2:
                return None, None, f"new PAN {rec.pan} but no investor name to create the client with"
            if rec.pan in self.refused:
                return None, None, self.refused[rec.pan]
            client = Client(firm_id=self.firm_id, name=rec.name[:160], pan=rec.pan, email=rec.email[:200] or None,
                            mobile=rec.mobile[:20] or None, arn_id=self.arn_for(rec.broker))
            try:
                # its own savepoint (begin_nested flushes what is pending first, outside it): the plan's client
                # limit (PlanLimitReached, a RowError raised by billing's before_flush check) refuses this
                # investor's rows only, and every other row of the file still imports
                with self.db.begin_nested():
                    self.db.add(client)
                    self.db.flush()
            except RowError as e:
                self.refused[rec.pan] = str(e)
                return None, None, str(e)
            self.clients[rec.pan] = client
            self.result.new_clients += 1
            self.result.note(rec.line, "info", f"new client {client.name} ({rec.pan})")
        if folio is not None and folio.held_via != "agent":
            folio = self.agent_folio(client, folio, rec)
        if folio is None:
            if amc_id is None:
                return client, None, "the scheme is unknown, so the folio's fund house is unknown"
            folio = Folio(client_id=client.id, amc_id=amc_id, arn_id=self.arn_for(rec.broker), folio_no=rec.folio[:30],
                          broker_code=rec.broker[:30] or None)
            self.db.add(folio)
            self.db.flush()
            self.remember(folio)
            self.result.new_folios += 1
        return client, folio, None

    def agent_folio(self, client: Client, outside: Folio, rec: Rec) -> Folio:
        """The folio for the firm's registrar rows whose folio we hold only as one held outside the firm (a CAS
        made it, or it was entered by hand), say after a change of broker to the firm. The firm's rows are its
        business and are never counted twice beside the outside folio's own rows:
        - the office marked the folio as held elsewhere (a standing held_via correction): its word stands, the
          rows go into it and each says so;
        - the folio holds only this fund and was filed outside for lack of the office's word (its broker code
          is one of the firm's ARNs: an investor's own statement naming the firm), or holds this fund's own
          entries other than a statement's (a hand entry, earlier registrar rows): it becomes the firm's folio,
          its number and history kept, so its history and the registrar rows are one holding;
        - it holds other funds too and this fund's own entries: the rows go into it, with a warning to mark it
          as held through the firm (a folio of its own would count those entries twice beside an OPEN lot);
        - otherwise (another distributor's or a Direct holding, maybe beside the firm's fund): a folio of the
          firm's own with the same number is opened, the outside one renamed '<folio> elsewhere' when the numbers
          clash, and retire_cas_rows retires its rows of the funds the registrar rows now stand for."""
        from ..cas_import import elsewhere_folio_no  # cas_import imports this module

        for f in self.by_key.get(rec.fkey, []):  # one made earlier in this import, or by an earlier file
            if f.held_via == "agent" and f.client_id == client.id and f.amc_id == outside.amc_id:
                return f
        if self.office_marked_outside(outside):
            return outside
        scheme_id = rec.scheme.id if rec.scheme else None
        base = (Transaction.firm_id == self.firm_id, Transaction.folio_id == outside.id, live())
        other_funds = scheme_id is None or bool(self.db.scalar(select(exists().where(*base, Transaction.scheme_id != scheme_id))))
        own_rows = scheme_id is not None and bool(self.db.scalar(select(exists().where(
            *base, Transaction.scheme_id == scheme_id, Transaction.source.is_distinct_from("cas")))))
        firms_arn = bool(outside.broker_code) and arn_key(outside.broker_code) in self.arn_by_key
        if (firms_arn or own_rows) and not other_funds:
            outside.held_via, outside.arn_id, outside.platform = "agent", self.arn_for(rec.broker), None
            self.db.flush()
            self.result.note(rec.line, "info", f"folio {outside.folio_no} was held only outside the firm; the registrar's rows "
                                               "under the firm's ARN carry it, so it is now held through the firm"
                                               + (" (the statement named the firm's ARN)" if firms_arn else ""))
            return outside
        if own_rows:
            self.result.note(rec.line, "warning", f"folio {outside.folio_no} is marked as held outside the firm and holds "
                                                  "other funds and earlier entries of this one, so these rows go into it and "
                                                  "are not in the firm's business numbers; mark the folio as held through the firm")
            return outside
        number = rec.folio[:30]
        taken = {f.folio_no for f in self.by_key.get(rec.fkey, []) if f.client_id == client.id and f.amc_id == outside.amc_id}
        renamed = None
        if number in taken:
            renamed = elsewhere_folio_no(outside.folio_no)
            if outside.folio_no != number or renamed in taken:
                self.result.note(rec.line, "warning", f"folio {outside.folio_no} is marked as held outside the firm and no folio "
                                                      "of the firm's own could be opened beside it, so these rows are not in "
                                                      "the firm's business numbers; mark the folio as held through the firm")
                return outside
            outside.folio_no = renamed
        folio = Folio(client_id=client.id, amc_id=outside.amc_id, arn_id=self.arn_for(rec.broker), folio_no=number,
                      broker_code=rec.broker[:30] or None, held_via="agent")
        self.db.add(folio)
        self.db.flush()
        self.remember(folio)
        self.result.new_folios += 1
        self.result.note(rec.line, "info", f"folio {number} was held only outside the firm; the firm's registrar rows go to a "
                                           "folio of the firm's own" + (f", and the outside one is now {renamed}" if renamed else ""))
        return folio

    def office_marked_outside(self, folio: Folio) -> bool:
        """The office marked this folio as held elsewhere (a held_via correction not undone), so imports leave it so."""
        if folio.id not in self.marked:
            self.marked[folio.id] = bool(self.db.scalar(select(exists().where(
                Correction.firm_id == self.firm_id, Correction.kind == "held_via", Correction.undone_at.is_(None),
                Correction.detail["folio_id"].as_integer() == folio.id))))
        return self.marked[folio.id]

    def touch(self, folio: Folio, rec: Rec) -> None:
        if rec.scheme is None:
            return
        t = self.touched.setdefault((folio.id, rec.scheme.id), {
            "client_id": folio.client_id, "folio_no": folio.folio_no, "fkey": folio_key(folio.folio_no),
            "first": rec.date, "last": None, "last_line": -1, "balance": None, "cost": None, "nav": None,
            "balance_only": True,
        })
        t["first"] = min(t["first"], rec.date)
        if not rec.is_balance:
            t["balance_only"] = False
            if rec.nav and t["nav"] is None:
                t["nav"] = rec.nav
        if rec.balance is not None and (t["last"] is None or (rec.date, rec.line) >= (t["last"], t["last_line"])):
            t["last"], t["last_line"], t["balance"] = rec.date, rec.line, rec.balance
            if rec.cost is not None:
                t["cost"] = rec.cost

    def error(self, rec: Rec, message: str) -> None:
        if message == ERASED_SKIP:
            self.result.skipped += 1
            self.result.note(rec.line, "warning", message)
            return
        self.result.errors += 1
        self.result.note(rec.line, "error", message)

    # -- writing

    def add_txn(self, rec: Rec, client: Client, folio: Folio, kind: str, status: str, amount: Decimal, nav: Decimal) -> Transaction:
        txn = Transaction(
            firm_id=self.firm_id, client_id=client.id, folio_id=folio.id, scheme_id=rec.scheme.id, date=rec.date, type=kind,
            amount=amount.quantize(Q2, ROUND_HALF_UP), units=rec.units, nav=nav.quantize(Q4, ROUND_HALF_UP), source="rta",
            rta_ref=rec.ref, upload_id=self.upload_id, raw_type=merger_raw_type(rec.code, rec.raw_type)[:40] or None,
            rta_status=status, euin=rec.euin[:20] or None, euin_declined=rec.euin_declined,
            sub_broker_code=rec.sub_broker[:30] or None,
            stamp_duty=rec.stamp.quantize(Q2, ROUND_HALF_UP) if rec.stamp else None,
        )
        self.db.add(txn)
        self.db.flush()
        self.created.add(txn.id)
        return txn

    def write(self, rec: Rec, existing: set[str]) -> None:
        if rec.ref in existing:
            self.result.duplicates += 1
            _, folio, _ = self.owner(rec, create=False)
            if folio:
                self.touch(folio, rec)
            return
        client, folio, why = self.owner(rec, create=True)
        if why:
            self.error(rec, why)
            return
        existing.add(rec.ref)
        self.touch(folio, rec)
        kind, amount, nav = rec.kind, rec.amount, rec.nav
        if rec.code.merger and rec.code.direction == OUT and rec.pair is not None:
            cost = self.cost_out(folio, rec)
            rec.pair.carried_cost = cost
            amount, nav = cost, cost / rec.units
        elif rec.code.merger and rec.code.direction == IN and rec.carried_cost is not None:
            amount, nav = rec.carried_cost, rec.carried_cost / rec.units
        elif rec.code.direction == IN and kind != "bonus" and rec.stamp > 0:
            amount = with_stamp_duty(rec.amount, rec.units, rec.nav, rec.stamp)  # stamp duty is part of what the units cost
            nav = amount / rec.units
        rec.txn = self.add_txn(rec, client, folio, kind, "ok", amount, nav)
        self.written.add((folio.id, rec.scheme.id))
        self.result.imported += 1
        if rec.code.merger and rec.code.direction == IN and rec.pair is not None and rec.pair.txn is not None:
            self.result.switch_pairs.append((rec.pair.txn.id, rec.txn.id))
        if folio.held_via != "agent":
            self.result.note(rec.line, "warning", f"folio {folio.folio_no} is marked as held outside the firm, so this row "
                                                  "is not in the firm's business numbers")
        if orphan := self.orphan_reversal(rec, folio):
            rec.txn.type, rec.txn.rta_status, rec.txn.reversed_by_id = TYPE_REVERSED, "reversed", orphan.id
            self.result.reversed += 1
            self.result.note(rec.line, "info", f"already undone by the reversal saved earlier ({orphan.raw_type or orphan.type})")

    def cost_out(self, folio: Folio, rec: Rec) -> Decimal:
        """Cost of the units a merger takes out of the old scheme, first in first out."""
        rows = list(self.db.scalars(
            select(Transaction).where(Transaction.firm_id == self.firm_id, Transaction.folio_id == folio.id,
                                      Transaction.scheme_id == rec.scheme.id, Transaction.date <= rec.date, live())
            .order_by(Transaction.date, Transaction.id)))
        holdings, _ = portfolio.apply_transactions(rows, {rec.scheme.id: rec.scheme})
        left, cost = rec.units, ZERO
        for lot in holdings[0].lots if holdings else []:
            take = min(lot.units, left)
            cost += take * lot.nav
            left -= take
            if left <= 0:
                break
        if left > 0:  # history before the file is missing: the rest at the merger price
            cost += left * (rec.nav or ZERO)
            self.result.note(rec.line, "warning", f"merger out of {rec.scheme.name}: {left:.4f} units had no purchase on record, "
                                                  "so they carry the merger price as cost")
        return cost.quantize(Q2, ROUND_HALF_UP)

    # -- registrar rows after CAS rows

    def lock(self) -> None:
        """Hold cas_import's per-firm import lock until the transaction ends. Taken before the first row is
        written, so a CAS import running now either finishes first (and its rows are seen and retired) or
        waits and then sees these registrar rows (feed_has), and the two never wait on each other's rows."""
        if self.locked:
            return
        from ..cas_import import lock_imports  # cas_import imports this module

        lock_imports(self.db, self.firm_id)
        self.locked = True

    def retire_cas_rows(self) -> None:
        """CAS rows and hand-entered purchases (cas_import.hand_entered: an investor's entry, not an office
        correction kept locked) of a scheme this import wrote registrar rows for stop counting, where the
        registrar's rows stand for them: in the same folio and in an external folio with the same folio number,
        CAS rows dated from the registrar's first live row to its last one, and hand-entered purchases from the
        first row on at any date (the firm's own purchases in a folio and fund the feed carries arrive through
        the feed, so one dated after the file's last row is one the next file brings). Outside the same folio,
        rows from before the first registrar row are retired too when the file carries a closing balance,
        because the opening balance lot (open_lots) then stands for those units; without a balance they stay.
        A numberless hand entry (EXT-…) of the same fund may be a holding elsewhere, so it is left counting with
        a warning to retire it if it is this one."""
        if not self.written:
            return
        from ..cas_import import HAND_FOLIO  # cas_import imports this module

        self.lock()  # before reading: CAS rows committed by an import that held the lock are then seen
        plan: list[tuple[Folio, int, list[tuple[int, date | None, date | None]]]] = []
        hand_folios: dict[tuple[int, int], list[Folio]] = {}
        for folio_id, scheme_id in sorted(self.written):
            folio = self.db.get(Folio, folio_id)
            first, last = self.db.execute(select(func.min(Transaction.date), func.max(Transaction.date)).where(
                Transaction.firm_id == self.firm_id, Transaction.folio_id == folio_id, Transaction.scheme_id == scheme_id,
                Transaction.source == "rta", live())).one()
            if first is None:
                continue
            has_balance = self.touched.get((folio_id, scheme_id), {}).get("balance") is not None
            targets: list[tuple[int, date | None, date | None]] = [(folio_id, first, last)]
            for other in self.by_key.get(folio_key(folio.folio_no), []):
                if (other.id != folio.id and other.held_via != "agent" and other.amc_id == folio.amc_id
                        and other.client_id == folio.client_id):
                    targets.append((other.id, None if has_balance else first, last))
            key = (folio.client_id, folio.amc_id)
            if key not in hand_folios:
                hand_folios[key] = list(self.db.scalars(select(Folio).where(
                    Folio.client_id == folio.client_id, Folio.amc_id == folio.amc_id, Folio.held_via != "agent",
                    Folio.folio_no.like(f"{HAND_FOLIO}%"))))
            plan.append((folio, scheme_id, targets))

        by_hand = ((Transaction.source == "manual") & (Transaction.type == "purchase") & Transaction.locked.is_(False)
                   & Transaction.rta_ref.is_(None) & Transaction.upload_id.is_(None))

        def stood_for(folio_id: int, scheme_id: int, since: date | None, until: date | None):
            # the `until` bound is the CAS rows' only: a hand entry after the file's last row is the firm's too
            cas = Transaction.source == "cas"
            if until is not None:
                cas = cas & (Transaction.date <= until)
            q = select(Transaction).where(
                Transaction.firm_id == self.firm_id, Transaction.folio_id == folio_id, Transaction.scheme_id == scheme_id,
                or_(cas, by_hand), live())
            return q.where(Transaction.date >= since) if since is not None else q

        if not plan:
            return
        names = dict(self.db.execute(select(Scheme.id, Scheme.name).where(Scheme.id.in_({sid for _, sid, _ in plan}))).all())
        folio_nos = {f.id: f.folio_no for fs in self.by_key.values() for f in fs}
        for folio, scheme_id, targets in plan:
            for folio_id, since, until in targets:
                rows = list(self.db.scalars(stood_for(folio_id, scheme_id, since, until).with_for_update()))
                if not rows:
                    continue
                where = "the same folio" if folio_id == folio.id else f"folio {folio_nos.get(folio_id, folio_id)} (held elsewhere)"
                for t in rows:
                    if t.locked:
                        # retired even so: kept counting, its units would be counted twice beside the registrar's
                        self.result.note(0, "warning", f"folio {folio.folio_no}, {names.get(scheme_id, 'a fund')}: the locked "
                                                       f"{t.type.replace('_', ' ')} of {t.units} units on {t.date:%d %b %Y} "
                                                       f"(entry #{t.id}, a CAS row in {where}) is replaced by the registrar's "
                                                       "rows; check the correction against them")
                    t.raw_type = (t.raw_type or t.type)[:40]
                    t.type, t.rta_status = TYPE_REPLACED, "replaced"
                cas = sum(t.source == "cas" for t in rows)
                hand = len(rows) - cas
                self.result.replaced_cas_rows += cas
                self.result.replaced_hand_rows += hand
                what = " and ".join(x for x in (f"{cas} rows from a CAS statement" if cas else "",
                                                f"{hand} purchases entered by hand" if hand else "") if x)
                self.result.note(0, "info", f"folio {folio.folio_no}, {names.get(scheme_id, 'a fund')}: {what} in {where} "
                                            "are replaced by the registrar's rows, so units are not counted twice")
            for ext in hand_folios.get((folio.client_id, folio.amc_id), []):
                units = self.db.scalar(select(func.coalesce(func.sum(Transaction.units), 0)).where(
                    Transaction.firm_id == self.firm_id, Transaction.folio_id == ext.id, Transaction.scheme_id == scheme_id,
                    by_hand, live()))
                if units:
                    self.result.note(0, "warning", f"folio {ext.folio_no}: {Decimal(units).normalize():f} units of "
                                                   f"{names.get(scheme_id, 'a fund')} entered by hand without a folio number "
                                                   f"may be this holding (folio {folio.folio_no}); retire the entry if so")
        self.db.flush()

    # -- reversals

    def number_candidates(self, rec: Rec):
        patterns = []
        for no in rec.match_nos:
            if not no:
                continue
            if self.rta == "CAMS":
                patterns += [f"C:{like_escape(no)}:%", f"C:%:%:{like_escape(no)}:%"]
            else:
                patterns.append(f"K:{like_escape(no)}:%")
        return [Transaction.rta_ref.like(p, escape="\\") for p in patterns]

    def find_original(self, rec: Rec, folio: Folio | None) -> Transaction | None:
        types = TXN_IN if rec.code.direction == IN else (*TXN_OUT, "dividend_payout")
        base = [Transaction.firm_id == self.firm_id, live(), Transaction.date <= rec.date, Transaction.rta_ref.is_distinct_from(rec.ref),
                Transaction.locked.is_(False)]  # a locked row (a manual correction) is never marked reversed
        if rec.scheme is not None:
            base.append(Transaction.scheme_id == rec.scheme.id)
        if folio is not None:
            base.append(Transaction.folio_id == folio.id)
        if by_number := self.number_candidates(rec):
            found = list(self.db.scalars(select(Transaction).where(*base, or_(*by_number))
                                         .order_by(Transaction.date.desc(), Transaction.id.desc()).limit(5)))
            same = [t for t in found if (abs(t.units - rec.units) <= UNIT_TOLERANCE if rec.units else abs(t.amount - rec.amount) <= Q2)]
            if same:
                return same[0]
        if folio is None or rec.scheme is None:
            return None
        # no number to go by: the same units, the amount (or NAV) agreeing, and not long before
        if rec.units > 0:
            close = [Transaction.units.between(rec.units - UNIT_TOLERANCE, rec.units + UNIT_TOLERANCE)]
        else:
            close = [Transaction.amount.between(rec.amount - Q2, rec.amount + Q2)]
        found = list(self.db.scalars(select(Transaction).where(
            *base, Transaction.type.in_(types), Transaction.date >= rec.date - REVERSAL_WINDOW, *close)
            .order_by(Transaction.date.desc(), Transaction.id.desc()).limit(20)))
        tolerance = max(Decimal(1), rec.amount * Decimal("0.005"))  # covers stamp duty and rounding
        found = [t for t in found if abs(t.amount - rec.amount) <= tolerance
                 or rec.nav and abs(t.nav - rec.nav) <= Decimal("0.0001")]
        if not found:
            return None
        return min(found, key=lambda t: (abs(t.amount - rec.amount), -t.id))

    def orphan_reversal(self, rec: Rec, folio: Folio) -> Transaction | None:
        """A reversal saved before its original arrived (an earlier file, or out of order) that points at this row."""
        if self.rta == "CAMS":  # a CAMS reversal carries its original's USRTRXNO
            usr = rec.match_nos[0] if rec.match_nos else ""
            patterns = [f"C:{like_escape(usr)}:%"] if usr else []
        else:  # a KFintech reversal's parent number is its original's TD_TRNO
            patterns = [f"K:%:{like_escape(rec.txn_no)}:%"] if rec.txn_no else []
        if not patterns:
            return None
        undone = aliased(Transaction)
        found = list(self.db.scalars(
            select(Transaction).where(
                Transaction.firm_id == self.firm_id, Transaction.rta_status == "reversal", Transaction.folio_id == folio.id,
                Transaction.scheme_id == rec.scheme.id, Transaction.date >= rec.date, Transaction.locked.is_(False),
                or_(*[Transaction.rta_ref.like(p, escape="\\") for p in patterns]),
                ~exists().where(undone.reversed_by_id == Transaction.id),
            ).limit(5)))
        return next((t for t in found if abs(t.units - rec.units) <= UNIT_TOLERANCE), None)

    def write_reversal(self, rec: Rec, existing: set[str]) -> None:
        if rec.ref in existing:
            self.result.duplicates += 1
            return
        _, folio, _ = self.owner(rec, create=False)
        original = self.find_original(rec, folio)
        if original is not None:
            client, folio = self.db.get(Client, original.client_id), self.db.get(Folio, original.folio_id)
        else:
            client, folio, why = self.owner(rec, create=True)
            if why:
                self.error(rec, why)
                return
        existing.add(rec.ref)
        # saved as type "reversal" (outside every units and flows type), the registrar's code in raw_type
        rev = self.add_txn(rec, client, folio, TYPE_REVERSAL, "reversal", rec.amount, rec.nav or (original.nav if original else ZERO))
        self.result.reversals += 1
        self.touch(folio, rec)
        if original is None:
            self.result.unmatched_reversals += 1
            self.result.note(rec.line, "warning", f"'{rec.raw_type}' reverses a transaction we do not hold; kept, with no effect on units")
            return
        self.result.note(rec.line, "info", f"reverses the {original.type.replace('_', ' ')} of {original.date:%d %b %Y} "
                                           f"({original.units} units); that row no longer counts")
        original.type, original.rta_status, original.reversed_by_id = TYPE_REVERSED, "reversed", rev.id
        self.result.reversed += 1

    # -- change of broker

    def write_broker_change(self, rec: Rec, existing: set[str], firm_keys: set[str]) -> None:
        incoming = rec.code.direction == IN and rec.scheme is not None
        if incoming and rec.balance is None and rec.units > 0:
            # the holding that came over is what the folio held that day; its purchases were made under the
            # old ARN and are usually not in our files, so this lets open_lots() open it (never doubling it)
            rec.balance = rec.units
        if rec.ref in existing:
            self.result.duplicates += 1
            _, folio, _ = self.owner(rec, create=False)
            if folio and rec.balance is not None:
                self.touch(folio, rec)
            return
        client, folio, why = self.owner(rec, create=incoming)
        if why == ERASED_SKIP or (client is None and rec.pan in self.refused):
            # erased, or refused by the plan (kept for a file after an upgrade); a folio we hold names its investor
            self.error(rec, why or self.refused[rec.pan])
            return
        broker, other = rec.broker, rec.other_broker
        if firm_keys and arn_key(broker) not in firm_keys and arn_key(other) in firm_keys:
            broker, other = other, broker  # ours on our side
        from_arn, to_arn = (other, broker) if rec.code.direction == IN else (broker, other)
        self.db.add(BrokerChange(
            firm_id=self.firm_id, client_id=client.id if client else None, folio_id=folio.id if folio else None,
            scheme_id=rec.scheme.id if rec.scheme else None, upload_id=self.upload_id, rta=self.rta, folio_no=rec.folio[:30],
            scheme_code=rec.scheme_ref.code[:40] or None, date=rec.date, direction="in" if rec.code.direction == IN else "out",
            from_arn=from_arn[:30] or None, to_arn=to_arn[:30] or None, units=rec.units, amount=rec.amount.quantize(Q2),
            raw_type=rec.raw_type[:40] or None, rta_ref=rec.ref,
        ))
        existing.add(rec.ref)
        self.result.broker_changes += 1
        if folio and rec.balance is not None:
            self.touch(folio, rec)

    # -- opening balances and reconciliation

    def units_as_of(self, folio_id: int, scheme_id: int, as_on: date | None) -> Decimal:
        return live_units(self.db, self.firm_id, folio_id, scheme_id, as_on)

    def nav_on(self, scheme_id: int, day: date) -> Decimal | None:
        return self.db.scalar(select(NavHistory.nav).where(NavHistory.scheme_id == scheme_id, NavHistory.date <= day)
                              .order_by(NavHistory.date.desc()).limit(1))

    def open_lots(self) -> set[tuple[int, int]]:
        opened = set()
        for (folio_id, scheme_id), t in self.touched.items():
            first = t["first"]
            # An OPEN lot stands in for missing history. Rows saved by this import and dated before it explain
            # part of it (a monthly file often starts after the first purchase): the lot shrinks by what they
            # explain and is retired only once they explain all of it. Counting only this import's rows keeps
            # a second import of the same file from shrinking it again.
            lots = list(self.db.scalars(select(Transaction).where(
                Transaction.firm_id == self.firm_id, Transaction.folio_id == folio_id, Transaction.scheme_id == scheme_id,
                Transaction.raw_type == "OPEN", Transaction.locked.is_(False), live()).order_by(Transaction.date)))
            used = ZERO  # explained units already taken by an earlier OPEN lot of the same holding
            for lot in lots if self.created else []:
                explained = units_of(self.db, self.firm_id, folio_id, scheme_id, Transaction.date < lot.date,
                                     Transaction.raw_type.is_distinct_from("OPEN"), Transaction.id.in_(self.created)) - used
                used += max(ZERO, min(explained, lot.units))
                where = f"folio {t['folio_no']}: the opening balance of {lot.units} units on {lot.date:%d %b %Y}"
                if explained < -UNIT_TOLERANCE:
                    self.result.note(0, "warning", f"{where} is left as it is: the earlier rows now on file take "
                                                   f"{-explained:.4f} units out, so a purchase before them is still missing")
                    continue
                if explained <= UNIT_TOLERANCE:
                    continue
                left = (lot.units - explained).quantize(Q4, ROUND_HALF_UP)
                if left <= UNIT_TOLERANCE:
                    lot.type, lot.rta_status = TYPE_REPLACED, "replaced"
                    self.result.replaced_opening_lots += 1
                    self.result.note(0, "info", f"{where} is replaced by the earlier rows now on file")
                else:
                    self.result.note(0, "info", f"{where} becomes {left} units: earlier rows now on file explain {explained:.4f}")
                    lot.units, lot.amount = left, (left * lot.nav).quantize(Q2, ROUND_HALF_UP)
                    self.result.shrunk_opening_lots += 1
            self.db.flush()
            if t["balance"] is None:
                continue
            as_on = t["last"]
            gap = t["balance"] - self.units_as_of(folio_id, scheme_id, as_on)
            if gap <= UNIT_TOLERANCE:
                continue
            day = as_on if t["balance_only"] else first - timedelta(days=1)
            before = select(func.count()).where(
                Transaction.firm_id == self.firm_id, Transaction.folio_id == folio_id, Transaction.scheme_id == scheme_id,
                Transaction.date <= day if t["balance_only"] else Transaction.date < first, live())
            if self.created:
                before = before.where(Transaction.id.not_in(self.created))
            if self.db.scalar(before):
                continue  # history is there: the difference is reported, not patched
            scheme = self.db.get(Scheme, scheme_id)
            if t["cost"] is not None and t["balance"]:
                nav = t["cost"] / t["balance"]
            else:
                nav = self.nav_on(scheme_id, day) or t["nav"] or scheme.nav or ZERO
            gap = gap.quantize(Q4, ROUND_HALF_UP)
            ref = short_ref(f"OPEN:{self.rta[0]}:{t['fkey']}:{scheme.amfi_code}:{day:%Y%m%d}")
            if self.db.scalar(select(func.count()).where(Transaction.firm_id == self.firm_id, Transaction.rta_ref == ref)):
                continue
            txn = Transaction(firm_id=self.firm_id, client_id=t["client_id"], folio_id=folio_id, scheme_id=scheme_id, date=day,
                              type="purchase", amount=(gap * nav).quantize(Q2, ROUND_HALF_UP), units=gap,
                              nav=Decimal(nav).quantize(Q4, ROUND_HALF_UP), source="rta", rta_ref=ref, upload_id=self.upload_id,
                              raw_type="OPEN", rta_status="ok")
            self.db.add(txn)
            self.db.flush()
            self.created.add(txn.id)
            opened.add((folio_id, scheme_id))
            self.result.opening_lots += 1
            self.result.note(0, "info", f"folio {t['folio_no']}, {scheme.name}: {gap} units held before the earliest row we have "
                                        f"added as an opening balance on {day:%d %b %Y}" + ("" if nav else " (cost unknown)"))
        return opened

    def reconcile(self, opened: set[tuple[int, int]]) -> list[dict]:
        if not self.touched:
            return []
        names = dict(self.db.execute(select(Scheme.id, Scheme.name).where(Scheme.id.in_({k[1] for k in self.touched}))).all())
        clients = dict(self.db.execute(select(Client.id, Client.name).where(
            Client.id.in_({t["client_id"] for t in self.touched.values()}))).all())
        out = []
        for (folio_id, scheme_id), t in self.touched.items():
            ours = self.units_as_of(folio_id, scheme_id, t["last"] if t["balance"] is not None else None)
            file_units = t["balance"]
            diff = ours - file_units if file_units is not None else None
            if (folio_id, scheme_id) in opened:
                status = "opened"
            elif diff is None:
                status = "no_balance"
            else:
                status = "match" if abs(diff) <= UNIT_TOLERANCE else "mismatch"
            out.append({
                "client_id": t["client_id"], "client": clients.get(t["client_id"]), "folio_id": folio_id, "folio_no": t["folio_no"],
                "scheme_id": scheme_id, "scheme": names.get(scheme_id), "as_on": t["last"].isoformat() if t["last"] else None,
                "our_units": float(ours.quantize(Q4)), "file_units": float(file_units) if file_units is not None else None,
                "difference": float(diff.quantize(Q4)) if diff is not None else None, "status": status,
            })
        order = {"mismatch": 0, "opened": 1, "match": 2, "no_balance": 3}
        return sorted(out, key=lambda r: (order[r["status"]], r["client"] or "", r["scheme"] or ""))


# ---------------------------------------------------------------- reading rows

def _read(rta: str, cols: Columns, line: Line, order: str, resolve: ResolveScheme, today: date,
          result: TxnImportResult, firm_keys: set[str]) -> Rec | None:
    def text(name):
        return cols.text(line, name)

    def error(message: str) -> None:
        result.errors += 1
        result.note(line.number, "error", message)

    def skip(message: str) -> None:
        result.skipped += 1
        result.note(line.number, "skipped", message)

    units_raw, amount_raw = parse_number(cols.raw(line, "units")), parse_number(cols.raw(line, "amount"))
    if units_raw is None or amount_raw is None:
        bad = "units" if units_raw is None else "amount"
        return error(f"cannot read the {bad} '{text(bad)}'")
    balance = parse_number(cols.raw(line, "balance")) if text("balance") else None
    cost = parse_number(cols.raw(line, "cost")) if text("cost") else None
    has_type = any(text(f) for f in TYPE_FIELDS[rta])

    if rta == "CAMS":
        raw_type = text("type").upper()
        nature = text("nature")
        code = classify_cams(raw_type, nature, text("reinvest"), units_raw == 0)
        reversal = is_reversal(text("mode"), nature, raw_type, rta=rta)
        txn_no, parent = text("txn_no"), ""
        match_nos = (text("usr_no"), text("orig_no"))
    else:
        raw_type = ":".join(x for x in (text("flag").upper(), text("purred").upper(), text("type").upper()) if x)
        nature = text("nature")
        code = classify_kfin(text("flag"), text("purred"), text("type"), nature, text("reinvest"), units_raw == 0)
        reversal = is_reversal(text("mode"), nature, text("type"), rta=rta)
        txn_no, parent = text("txn_no"), text("parent_no")
        match_nos = (parent, txn_no) if parent and parent != txn_no else (txn_no,) if reversal else ()

    if not has_type and not txn_no and balance is not None:
        code = Code("balance")
    elif code.action == "none":
        return skip(f"skipped: {code.why}")
    elif code.action == "unknown":
        return skip(f"skipped: transaction type '{raw_type or nature}' is not one we know")
    negative = units_raw < 0 or amount_raw < 0 and units_raw <= 0
    if code.action == "txn" and code.direction == IN and negative:
        reversal = True  # a buy with negative units undoes an earlier buy (a sell is decided per file, in apply_transactions)
    if reversal and code.action == "cob":
        return skip("skipped: reversal of a change of broker")

    folio_raw = text("folio")
    folio = norm_folio(folio_raw)
    if not folio or len(folio) > 30:
        return error("no folio number" if not folio else f"folio number '{folio[:40]}' is too long")

    broker, other = text("broker"), text("other_broker")
    if firm_keys:
        ours = arn_key(broker) in firm_keys or code.action == "cob" and arn_key(other) in firm_keys
        if not ours:
            result.quarantined.append({"row": line.number, "folio": folio, "broker": broker or None, "type": raw_type or nature,
                                       "date": text("date"), "reason": "no broker code" if not broker else
                                       f"broker code {broker} is not one of the firm's ARNs"})
            return None

    when_raw = cols.raw(line, "date") if text("date") else cols.raw(line, "as_on")
    when = parse_date(when_raw, order) if cell_text(when_raw) else (today if code.action == "balance" else None)
    if when is None or when > today + timedelta(days=1) or when.year < 1964:
        return error(f"cannot read the transaction date '{cell_text(when_raw)}'" if when is None
                     else f"transaction date {when} is not believable")

    ref_fields = SchemeRef(rta, text("amc_code"), text("product_code"), text("scheme_code"), text("scheme_plan"),
                           text("isin").upper(), text("amfi_code"), text("scheme_name"))
    scheme = resolve(ref_fields)
    if scheme is None and code.action != "cob":
        tried = ", ".join(f"{k} {v}" for k, v in (("code", ref_fields.code), ("ISIN", ref_fields.isin),
                                                     ("AMFI code", ref_fields.amfi_code), ("name", ref_fields.name)) if v)
        return error(f"scheme not found ({tried or 'nothing on the row names the scheme'})")

    pan = text("pan").upper()
    if pan and not PAN.match(pan):
        return error(f"PAN '{pan[:15]}' is not a valid PAN")

    units, amount = abs(units_raw).quantize(Q4, ROUND_HALF_UP), abs(amount_raw).quantize(Q2, ROUND_HALF_UP)
    nav = parse_number(cols.raw(line, "nav")) or ZERO
    stamp = abs(parse_number(cols.raw(line, "stamp_duty")) or ZERO)
    if code.action == "txn":
        if code.kind != "dividend_payout" and units == 0:
            return error("units are zero")
        if nav <= 0 and units:
            nav = amount / units
        if nav <= 0 and code.kind not in ("dividend_payout", "bonus"):
            return error("no NAV and it cannot be worked out from amount and units")
        if max(amount, units, nav) >= Decimal("1e10"):
            return error("amount, units or NAV is too large to be real")
    if balance is not None:
        balance = abs(balance).quantize(Q4, ROUND_HALF_UP)

    usr = text("usr_no") if rta == "CAMS" else ""
    unnumbered = not txn_no and code.action != "balance"
    if code.action == "balance":
        ref = ""
    elif unnumbered:  # openreversefeed's key would be the same for every such row on the day
        ref = content_key(rta, fkey=folio_key(folio), scheme=str(scheme.id) if scheme else ref_fields.code, raw_type=raw_type,
                          units=units, amount=amount, when=when, usr_no=usr, parent_no=parent)
    else:
        ref = dedupe_key(rta, usr_no=usr, raw_type=raw_type, txn_no=txn_no, parent_no=parent, folio=folio, when=when)
    return Rec(line.number, code, reversal, raw_type, txn_no, match_nos, folio, folio_key(folio), pan, text("name"),
               text("email"), text("mobile"), scheme, ref_fields, when, units, amount, nav.quantize(Q4, ROUND_HALF_UP)
               if nav else ZERO, broker, other, text("sub_broker"), text("euin").upper(), stamp, balance, cost, ref,
               legacy_ref=legacy_ref(rta, txn_no, folio_raw.strip(), scheme) if code.action == "txn" else "",
               negative=negative, unnumbered=unnumbered, euin_declined=euin_declined(text("euin_declined")))


def _negative_sells(recs: list[Rec], result: TxnImportResult) -> None:
    """A sell with negative units undoes an earlier sell, unless the file signs every sell negative
    (no positive sell and at least two negative ones), in which case the sign says nothing.
    Mergers and transfers are never read as reversals by their sign."""
    outs = [r for r in recs if r.code.action == "txn" and r.code.direction == OUT and not r.reversal]
    negative = [r for r in outs if r.negative]
    if not negative:
        return
    if len(negative) == len(outs) and len(negative) >= 2:
        result.note(0, "info", "every sell in the file has negative units, so the sign is read as the file's way of "
                               "showing a sell, not as a reversal")
        return
    for rec in negative:
        if rec.code.merger or rec.code.transfer:
            continue
        rec.reversal = True
        result.note(rec.line, "info", f"'{rec.raw_type}' is a sell with negative units: read as the reversal of an earlier sell")


def _pair_mergers(recs: list[Rec]) -> None:
    """Each merger out is paired with a merger in for the same investor on the same day."""
    outs = [r for r in recs if r.code.merger and r.code.direction == OUT and not r.reversal]
    ins = [r for r in recs if r.code.merger and r.code.direction == IN and not r.reversal]
    for out in outs:
        nos = set(filter(None, (*out.match_nos, out.txn_no)))
        candidates = [r for r in ins if r.pair is None and r.date == out.date and (r.pan == out.pan if out.pan else r.fkey == out.fkey)]
        if candidates:
            found = min(candidates, key=lambda r, nos=nos, out=out: (
                not (nos & set(filter(None, (*r.match_nos, r.txn_no)))), r.fkey != out.fkey, abs(r.amount - out.amount)))
            out.pair, found.pair = found, out


def apply_transactions(db: Session, firm_id: int, rta: str, table: Any, resolve_scheme: ResolveScheme | None = None,
                       firm_arn_codes: Iterable[str] | None = None, *, upload_id: int | None = None,
                       today: date | None = None) -> TxnImportResult:
    """Normalise one registrar transaction table into the firm's ledger. Flushes, never commits.

    firm_arn_codes: the ARN codes whose rows belong to this firm; None reads them from the firm's ARNs.
    Rows under any other broker code are returned in `quarantined` and not saved.
    Raises TxnFileError when the table is not a transaction feed we can read."""
    rta = rta_code(rta)
    today = today or date.today()
    result = TxnImportResult(rta=rta)
    lines = rows_of(table)
    available = {norm_header(h) for h in (getattr(table, "header", None) or [])}
    for line in lines[:5]:
        available |= set(line.cells)
    cols = Columns(PROFILES[rta], available)

    missing = []
    if "folio" not in cols:
        missing.append("folio number")
    if not any(f in cols for f in SCHEME_FIELDS):
        missing.append("scheme (product code, ISIN, AMFI code or name)")
    if "balance" not in cols:
        missing += [label for f, label in (("txn_no", "transaction number"), ("date", "transaction date")) if f not in cols]
        if "units" not in cols and "amount" not in cols:
            missing.append("units or amount")
        if not any(f in cols for f in TYPE_FIELDS[rta]):
            missing.append("transaction type")
    if missing:
        raise TxnFileError(f"Missing column: {'; '.join(missing)}. This does not match the {rta} transaction feed layout we know.")
    if not lines:
        raise TxnFileError("The table has a header but no rows")

    order, basis = date_order([cols.raw(line, "date") for line in lines], [cols.raw(line, "as_on") for line in lines], today)
    result.date_order, result.date_order_basis = order, basis
    if basis == "mixed":
        result.note(0, "warning", "some dates read day first and others month first; read as day first")
    elif basis == "guessed":
        result.note(0, "warning", "every date in the file can be read day first or month first, and both make sense; "
                                  "read as day first. Check a few dates against the registrar's statement.")
    elif basis == "checked":
        result.note(0, "info", f"every date in the file could be read either way; read {'month' if order == 'mdy' else 'day'} "
                               "first, the only order that keeps them all on or before today")

    if firm_arn_codes is None:
        firm_arn_codes = list(db.scalars(select(Arn.code).where(Arn.firm_id == firm_id)))
    firm_keys = {arn_key(c) for c in firm_arn_codes if c and arn_key(c)}
    if not firm_keys:
        result.note(0, "warning", "the firm has no ARN codes, so broker codes were not checked")

    resolve = resolve_scheme or default_resolver(db)
    recs: list[Rec] = []
    for line in lines:
        result.total += 1
        rec = _read(rta, cols, line, order, resolve, today, result, firm_keys)
        if rec is not None:
            recs.append(rec)

    _negative_sells(recs, result)
    seen: dict[str, int] = {}
    for rec in recs:  # rows with no number: the same contents twice in one file are two rows, numbered in file order
        if rec.unnumbered:
            result.unnumbered += 1
            seen[rec.ref] = seen.get(rec.ref, 0) + 1
            if seen[rec.ref] > 1:
                rec.ref = short_ref(f"{rec.ref}/{seen[rec.ref]}")
    if result.unnumbered:
        result.note(0, "warning", f"{result.unnumbered} rows have no transaction number; they are told apart by folio, scheme, "
                                  "type, units, amount and date")

    job = _Import(db, firm_id, rta, upload_id, result)
    refs = [r.ref for r in recs if r.ref]
    existing: set[str] = set()
    for i in range(0, len(refs), 1000):
        chunk = refs[i:i + 1000]
        existing.update(db.scalars(select(Transaction.rta_ref).where(Transaction.firm_id == firm_id, Transaction.rta_ref.in_(chunk))))
        existing.update(db.scalars(select(BrokerChange.rta_ref).where(BrokerChange.firm_id == firm_id, BrokerChange.rta_ref.in_(chunk))))
    # rows the old importer (rta_import) already saved under its own ref count as duplicates too
    legacy = [r.legacy_ref for r in recs if r.legacy_ref and r.ref not in existing]
    old: set[str] = set()
    for i in range(0, len(legacy), 1000):
        old.update(db.scalars(select(Transaction.rta_ref).where(Transaction.firm_id == firm_id,
                                                                Transaction.rta_ref.in_(legacy[i:i + 1000]))))
    for rec in recs:
        if rec.legacy_ref in old:
            existing.add(rec.ref)

    _pair_mergers(recs)
    for rec in recs:
        if rec.code.merger and rec.pair is None and not rec.reversal:
            result.note(rec.line, "warning", "merger row without its other half on the same day; imported as a plain switch")

    forward = sorted((r for r in recs if r.code.action == "txn" and not r.reversal),
                     key=lambda r: (r.date, r.code.merger and r.code.direction == IN, r.line))
    if forward:
        job.lock()  # before any row is written, so a CAS import of the same folios waits for this one
    for rec in forward:
        job.write(rec, existing)
    for rec in sorted((r for r in recs if r.code.action == "cob"), key=lambda r: (r.date, r.line)):
        job.write_broker_change(rec, existing, firm_keys)
    for rec in sorted((r for r in recs if r.code.action == "txn" and r.reversal), key=lambda r: (r.date, r.line)):
        job.write_reversal(rec, existing)
    for rec in (r for r in recs if r.is_balance):
        _, folio, why = job.owner(rec, create=True)
        if why:
            job.error(rec, why)
        elif folio:
            job.touch(folio, rec)

    job.retire_cas_rows()
    opened = job.open_lots()
    result.reconciliation = job.reconcile(opened)
    if result.dropped:
        result.note(0, "info", f"{result.dropped} more log entries are not kept")
    return result


def live_units(db: Session, firm_id: int, folio_id: int, scheme_id: int, as_on: date | None = None) -> Decimal:
    """Units a holding has by the rows that count (reversed and reversal rows left out)."""
    return units_of(db, firm_id, folio_id, scheme_id, *([Transaction.date <= as_on] if as_on is not None else []))


def units_of(db: Session, firm_id: int, folio_id: int, scheme_id: int, *where: Any) -> Decimal:
    """Net units of the live rows of one holding that also meet `where`."""
    q = select(Transaction.type, func.coalesce(func.sum(Transaction.units), 0)).where(
        Transaction.firm_id == firm_id, Transaction.folio_id == folio_id, Transaction.scheme_id == scheme_id, live(), *where)
    units = ZERO
    for kind, total in db.execute(q.group_by(Transaction.type)):
        units += Decimal(total) if kind in TXN_IN else -Decimal(total) if kind in TXN_OUT else ZERO
    return units


__all__ = [
    "LIVE_STATUSES", "PROFILES", "TYPE_REPLACED", "TYPE_REVERSAL", "TYPE_REVERSED", "SchemeRef", "TxnFileError",
    "TxnImportResult", "apply_transactions", "date_order", "dedupe_key", "default_resolver", "folio_rank", "legacy_ref",
    "live", "live_units", "parse_date", "units_of", "with_stamp_duty",
]
