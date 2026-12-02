"""Which registrar feed a table is, from its header row alone.

Each feed has a signature: groups of column names that must all be present (each group lists the
names the same column goes by), optionally groups of which at least one must be present (the
"discriminators" that tell two close layouts apart), and columns that only raise the confidence.
When several signatures match, the higher priority wins (a more specific layout outranks a looser
one), then the higher confidence.

Where the names come from:
- The CAMS WBR2 / WBR2C and KFintech format 1, format 2, English and detailed transaction layouts
  follow the adapters of openreversefeed (Apache-2.0), which were written against real files.
- The others (CAMS WBR9, WBR49, WBR77; KFintech MFSD307, the investor master, SIP, AUM and
  brokerage reports) are written from the registrars' distributor-services report lists as
  remembered and HAVE NOT BEEN CHECKED AGAINST REAL FILES. When a real file comes back as
  "unknown" with missing_columns, add the header it actually uses to the matching group below.

Header names are compared after upper-casing and turning every run of spaces or punctuation into
one underscore ("Folio No." and "FOLIO_NO" are the same; "INVNAME" and "INV_NAME" are not). A DBF
field name is at most 10 characters, so every DBF-style name longer than that also matches its
first 10 characters ("TRXN_NATURE" matches "TRXN_NATUR").
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

# --------------------------------------------------------------------------- normalising names


def norm_header(text: str) -> str:
    """'Folio No.' -> 'FOLIO_NO', "'TRXNNO'" -> 'TRXNNO'."""
    return re.sub(r"[^A-Z0-9]+", "_", str(text).upper()).strip("_")


def _variants(name: str) -> set[str]:
    out = {norm_header(name)}
    # A DBF-style name (no spaces, upper case) may arrive cut to 10 characters.
    if " " not in name and name.upper() == name and len(name) > 10:
        out.add(norm_header(name[:10]))
    return out


Group = tuple[str, ...]


@dataclass(frozen=True)
class Signature:
    kind: str
    rta: str  # "CAMS" | "KFINTECH"
    category: str  # transactions | master | sip | aum | brokerage
    priority: int
    required: tuple[Group, ...]
    any_of: tuple[Group, ...] = ()
    support: tuple[Group, ...] = ()
    verified: bool = False  # True only for layouts taken from code written against real files
    note: str = ""


def _g(*names: str) -> Group:
    return tuple(names)


def _gs(*items: str | Group) -> tuple[Group, ...]:
    return tuple(item if isinstance(item, tuple) else (item,) for item in items)


# Columns several layouts share.
_K_FOLIO = _g("Folio Number", "Folio No", "Account Number", "ACNO", "TD_ACNO", "FOLIO")
_K_SCHEME = _g("Scheme Code", "Product Code", "Scheme", "SCHEME", "FMCODE", "SCHCODE", "SCHPLN", "Fund Code")

SIGNATURES: tuple[Signature, ...] = (
    # ---------------------------------------------------------------- CAMS
    Signature(
        kind="cams_wbr2c", rta="CAMS", category="transactions", priority=110, verified=True,
        note="WBR2C transaction feed: SCHEME and AMC_CODE / TRXNNO columns (openreversefeed CamsWbr2cAdapter)",
        required=_gs("USRTRXNO", "FOLIO_NO", "PRODCODE", "SCHEME", "UNITS", "AMOUNT", "TRADDATE", "TRXNMODE",
                     "TRXNTYPE"),
        any_of=_gs("AMC_CODE", "TRXNNO"),
        support=_gs(("INV_NAME", "INVNAME"), ("PAN", "PANNO"), "PURPRICE", "STAMP_DUTY", ("BROK_CODE", "BROKCODE"),
                    "TRXN_NATURE", "POSTDATE", "SCHEME_TYPE", "REINVEST_FLAG"),
    ),
    Signature(
        kind="cams_wbr2", rta="CAMS", category="transactions", priority=100, verified=True,
        note="WBR2 transaction feed, CAMS_FORMAT1 (openreversefeed CamsAdapter)",
        required=_gs("USRTRXNO", "FOLIO_NO", "PRODCODE", "SCHEME_CODE", "UNITS", "AMOUNT", "TRADDATE", "TRXNMODE",
                     "TRXNTYPE"),
        support=_gs("TRNSERIALNO", "NAV", "BROKCODE", "PANNO", "INVNAME", "REINVEST_F"),
    ),
    Signature(
        kind="cams_wbr9", rta="CAMS", category="master", priority=95,
        note="WBR9 investor / folio master (unverified)",
        required=_gs(("FOLIOCHK", "FOLIO_NO"), "INV_NAME", "ADDRESS1", ("PINCODE", "PIN"), ("PAN_NO", "PAN")),
        any_of=_gs("JNT_NAME1", "BANK_NAME", "AC_NO", ("BROKER_CODE", "BROKER_COD"), ("HOLDING_NATURE", "HOLDING_NA"),
                   "TAX_STATUS", "EMAIL", "MOBILE_NO", "INV_DOB"),
        support=_gs("ADDRESS2", "ADDRESS3", "CITY", "PRODUCT", "SCH_NAME", "CLOS_BAL", "RUPEE_BAL", "REP_DATE",
                    "NOM_NAME", "IFSC_CODE", "INV_IIN", "OCCUPATION", "JNT_NAME2"),
    ),
    Signature(
        kind="cams_wbr49", rta="CAMS", category="sip", priority=95,
        note="WBR49 SIP / STP / SWP registrations (unverified)",
        required=_gs("FOLIO_NO", ("PRODUCT", "PRODCODE", "SCHEME_CODE"), ("AUT_TRNTYP", "AUTO_TRNTYPE"), "AUTO_TRNO",
                     "AUTO_AMOUNT", "FROM_DATE", "TO_DATE"),
        support=_gs("CEASE_DATE", "PERIODICITY", "PERIOD_DAY", "INV_NAME", "PAN", "REG_DATE", "TARGET_SCH",
                    "SUBBROKER", "AMC_CODE", "SCHEME", "TOP_UP_FRQ", "TOP_UP_AMT", "EUIN", "INV_IIN"),
    ),
    Signature(
        kind="cams_wbr77", rta="CAMS", category="brokerage", priority=90,
        note="WBR77 brokerage details (unverified)",
        required=_gs("FOLIO_NO", ("BROK_CODE", "BROKCODE", "BROKER_CODE", "ARN_NO"),
                     ("BROKAMT", "BROK_AMT", "BROKERAGE_AMT", "BROKERAGE"), ("TRXNNO", "TRXN_NO"),
                     ("TRADDATE", "TRXN_DATE", "TRAN_DATE")),
        any_of=_gs(("BROK_TYPE", "BROKTYPE", "BROKERAGE_TYPE"), ("BROK_PERC", "BROK_RATE", "BROKERAGE_RATE"),
                   ("PROCESS_DATE", "PROCESS_DT", "PAY_DATE", "PAYMENT_DATE")),
        support=_gs("AMC_CODE", "PRODCODE", "SCHEME", "INV_NAME", "PAN", "AMOUNT", "UNITS", "SUBBROKER", "EUIN"),
    ),
    # ---------------------------------------------------------------- KFintech transactions
    Signature(
        kind="kfin_txn_format1", rta="KFINTECH", category="transactions", priority=90, verified=True,
        note="MFSD201-style DBF feed, INWARDNUM0 (openreversefeed KFintechFormat1Adapter)",
        required=_gs("INWARDNUM0", "TD_TRNO", "TD_ACNO", "FMCODE", "TD_UNITS", "TD_AMT", "TRNMODE"),
        any_of=_gs("TD_PURRED", "TRFLAG"),
        support=_gs("TD_PTRNO", "SCHPLN", "TD_NAV", "TD_TRDT", "TD_TRTYPE", ("PANNO", "PAN1"), ("INV_NAME", "INVNAME"),
                    ("BROK_CODE", "TD_AGENT"), "DIVOPT", "FUNDDESC", "TRDESC"),
    ),
    Signature(
        kind="kfin_txn_format2", rta="KFINTECH", category="transactions", priority=80, verified=True,
        note="Transaction feed with INWARDNO (openreversefeed KFintechFormat2Adapter)",
        required=_gs("INWARDNO", "TD_ACNO", "TD_UNITS", "TD_NAV"),
        support=_gs("TD_TRNO", "TD_PTRNO", "FMCODE", "SCHPLN", "TD_AMT", "TD_TRDT", "TRNMODE", "TD_PURRED", "TRFLAG",
                    "TD_TRTYPE", "PANNO", "INV_NAME", "BROK_CODE", "DIVOPT"),
    ),
    Signature(
        kind="kfin_txn_detailed", rta="KFINTECH", category="transactions", priority=75, verified=True,
        note="English headers as exported by broker portals: Transaction Head, PAN1 (KFintechDetailedCsvAdapter)",
        required=_gs("Inward Number", "Folio Number", "Units", "Transaction Date"),
        any_of=_gs("Transaction Head", "PAN1"),
        support=_gs("Transaction Number", "Purchase Transaction No", "Product Code", "Scheme Code", "Amount", "Nav",
                    "Transaction Mode", "Transaction Flag", "Transaction Type", "Investor Name", "Agent Code",
                    "Stamp Duty Charges"),
    ),
    Signature(
        kind="kfin_txn_english", rta="KFINTECH", category="transactions", priority=70, verified=True,
        note="English-header CSV (openreversefeed KFintechCsvAdapter)",
        required=_gs("Inward Number", "Folio Number", "Units", "NAV"),
        support=_gs("Transaction Number", "Parent Transaction Number", "AMC Code", "Scheme Code", "Amount",
                    "Transaction Date", "Transaction Mode", "Transaction Purred", "Transfer Flag", "Transaction Type",
                    "PAN", "Investor Name", "Broker Code"),
    ),
    Signature(
        kind="kfin_mfsd307", rta="KFINTECH", category="transactions", priority=60,
        note="MFSD307 transaction report without an inward number (unverified)",
        required=_gs(("Fund", "Fund Code", "TD_FUND"), ("Folio Number", "Account Number", "TD_ACNO", "ACNO"),
                     ("Transaction Number", "TD_TRNO", "TRNO"), ("Transaction Date", "TD_TRDT", "TRDT"),
                     ("Units", "TD_UNITS"), ("Amount", "TD_AMT")),
        any_of=_gs(("Transaction Description", "TRDESC"), ("Fund Description", "FUNDDESC", "Scheme Description")),
        support=_gs("Scheme Code", "Investor Name", "PAN", "NAV", "Broker Code", "Sub Broker", "EUIN", "ISIN"),
    ),
    # ---------------------------------------------------------------- KFintech other reports
    Signature(
        kind="kfin_master", rta="KFINTECH", category="master", priority=55,
        note="Investor master, MFSD211 / MFSD311 / MFSD221 (unverified)",
        required=_gs(_K_FOLIO, ("Investor Name", "INVNAME", "Name"), ("Address 1", "Address1", "ADD1", "ADDR1"),
                     ("Pin Code", "Pincode", "PIN"), ("PAN", "PANGNO", "PAN1", "PAN Number")),
        any_of=_gs(("Joint Holder 1", "Joint Name 1", "JTNAME1", "JOINT1"), ("Bank Name", "BNAME", "BANKNAME"),
                   ("Bank Account Number", "Bank Account No", "BNKACNO"), ("Nominee Name", "NOMINEE", "NOMINEE1"),
                   ("Date of Birth", "DOB"), ("Mobile", "Mobile Number", "MOBILE"), ("Email", "Email ID", "EMAIL"),
                   ("Tax Status", "TAXSTATUS"), ("Broker Code", "Agent Code", "BROKCODE")),
        support=_gs(("Address 2", "ADD2"), ("Address 3", "ADD3"), "City", "State", "IFSC", "Occupation"),
    ),
    Signature(
        kind="kfin_sip", rta="KFINTECH", category="sip", priority=55,
        note="SIP registrations, MFSD243 / 313 / 230 / 227 / 229 / 231 (unverified)",
        required=_gs(_K_FOLIO, _K_SCHEME,
                     ("Start Date", "SIP Start Date", "STARTDATE", "START_DATE", "From Date"),
                     ("End Date", "SIP End Date", "ENDDATE", "END_DATE", "To Date"),
                     ("Amount", "SIP Amount", "Installment Amount", "Instalment Amount", "SIPAMOUNT", "SIP_AMT"),
                     ("Frequency", "SIP Frequency", "Periodicity", "FREQ")),
        any_of=_gs(("Registration Date", "SIP Registration Date", "Registered Date", "Regn Date", "REGDATE"),
                   ("SIP Type", "SIPTYPE", "Systematic Type"),
                   ("No of Installments", "No of Instalments", "Installments", "NOOFINST"),
                   ("Status", "SIP Status"), ("Cancelled Date", "Termination Date", "Cease Date", "CANCEL_DATE")),
        support=_gs("Investor Name", "PAN", "Bank Name", "Broker Code", "Sub Broker", "EUIN", "Target Scheme"),
    ),
    Signature(
        kind="kfin_brokerage", rta="KFINTECH", category="brokerage", priority=52,
        note="Brokerage, MFSD205 / 206 / 207 / 208 (unverified)",
        required=_gs(("Agent Code", "Broker Code", "ARN Code", "ARN", "BROKCODE", "TD_AGENT"), _K_FOLIO,
                     ("Brokerage", "Brokerage Amount", "Brokerage Amt", "Brok Amount", "Gross Brokerage", "BRKAGE",
                      "Commission Amount"),
                     ("Brokerage Type", "Brok Type", "Commission Type", "BRKTYPE", "Brokerage Rate", "Brok Rate",
                      "Rate", "BROKPER")),
        any_of=_gs(("Transaction Date", "Trxn Date", "TD_TRDT", "TRDT"),
                   ("Brokerage Period", "Period", "Process Date", "Payment Date", "PROCDATE")),
        support=_gs("Scheme", "Investor Name", "Amount", "Units", "Transaction Number", "Sub Broker", "EUIN", "TDS",
                    "GST"),
    ),
    Signature(
        kind="kfin_aum", rta="KFINTECH", category="aum", priority=50,
        note="AUM / unit balances, MFSD203 / MFSD310 (unverified)",
        required=_gs(_K_FOLIO, _K_SCHEME,
                     ("Balance Units", "Unit Balance", "Closing Units", "BALUNITS", "Units"),
                     ("AUM", "AUM Value", "AUM Amount", "Market Value", "Current Value", "Value", "MKTVALUE")),
        any_of=_gs(("NAV Date", "As On Date", "Report Date", "Valuation Date", "NAVDATE", "ASONDATE"), ("NAV", "TD_NAV")),
        support=_gs("Investor Name", "PAN", "Broker Code", "ISIN", "Scheme Name"),
    ),
)

KINDS = tuple(s.kind for s in SIGNATURES) + ("cas_pdf", "unknown")
_BY_KIND = {s.kind: s for s in SIGNATURES}


def _compile(groups: tuple[Group, ...]) -> list[tuple[str, frozenset[str]]]:
    """Each group as (the name shown when it is missing, every accepted normalised spelling)."""
    return [(" or ".join(g), frozenset(v for name in g for v in _variants(name))) for g in groups]


_COMPILED = {s.kind: (_compile(s.required), _compile(s.any_of), _compile(s.support)) for s in SIGNATURES}

#: Every normalised column name any signature knows; the readers use it to find the header row.
KNOWN_COLUMNS: frozenset[str] = frozenset(
    v for req, anyof, sup in _COMPILED.values() for _, names in (*req, *anyof, *sup) for v in names
)


# --------------------------------------------------------------------------- matching


@dataclass
class FeedMatch:
    kind: str
    confidence: float
    missing_columns: list[str] = field(default_factory=list)
    rta: str | None = None  # "CAMS" | "KFINTECH" | None
    category: str | None = None  # transactions | master | sip | aum | brokerage | cas | None
    closest: str | None = None  # for "unknown": the layout it came nearest to
    verified: bool = False  # the layout's names were checked against real files

    @property
    def known(self) -> bool:
        return self.kind != "unknown"


def _score(kind: str, present: set[str]) -> tuple[bool, float, list[str]]:
    required, any_of, support = _COMPILED[kind]
    missing = [label for label, names in required if not names & present]
    if any_of and not any(names & present for _, names in any_of):
        missing.append("one of: " + "; ".join(label for label, _ in any_of))
    have = len(required) - sum(1 for label, names in required if not names & present)
    if missing:
        return False, have / max(len(required), 1), missing
    extra = [names for _, names in (*any_of, *support)]
    extra_share = sum(1 for names in extra if names & present) / len(extra) if extra else 1.0
    return True, round(0.7 + 0.3 * extra_share, 3), []


def _is_pdf(table: Any) -> bool:
    if getattr(table, "format", None) == "pdf":
        return True
    content = getattr(table, "content", None)
    return isinstance(content, (bytes, bytearray)) and bytes(content[:1024]).lstrip().startswith(b"%PDF-")


def detect_feed(table: Any) -> FeedMatch:
    """Label a table (a RawTable, or anything with `header`) with the registrar feed it is."""
    if _is_pdf(table):
        return FeedMatch("cas_pdf", 1.0, [], rta=None, category="cas", verified=True)
    present = {norm_header(h) for h in (getattr(table, "header", None) or []) if str(h).strip()}
    matched: list[tuple[int, float, int, Signature]] = []
    nearest: tuple[float, int, Signature, list[str]] | None = None
    for order, sig in enumerate(SIGNATURES):
        ok, conf, missing = _score(sig.kind, present)
        if ok:
            matched.append((sig.priority, conf, -order, sig))
        elif nearest is None or (conf, sig.priority) > (nearest[0], nearest[1]):
            nearest = (conf, sig.priority, sig, missing)
    if matched:
        _, conf, _, sig = max(matched, key=lambda m: (m[0], m[1], m[2]))
        return FeedMatch(sig.kind, conf, [], rta=sig.rta, category=sig.category, verified=sig.verified)
    assert nearest is not None
    _, _, sig, missing = nearest
    return FeedMatch("unknown", 0.0, missing, closest=sig.kind)


def signature(kind: str) -> Signature:
    return _BY_KIND[kind]
