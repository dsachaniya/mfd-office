"""Registrar transaction codes and what they mean for units.

CAMS (WBR2) is read by TRXNTYPE, matched by prefix, longest prefix first, so 'SIN' is a
SIP, 'SIM' a merger in and 'TICOB' a change of broker, not a transfer in. KFintech
(MFSD201 / MFSD307) is read by TRFLAG first, then TD_PURRED (P or R), then TD_TRTYPE.
The description (TRXN_NATUR / TRDESC) refines the kind (SIP, STP, SWP …) but never
turns a buy into a sell.

THESE TABLES MUST BE CHECKED AGAINST REAL MAILBACK FILES. They follow the openreversefeed
reading of the feeds; a code not listed here is logged as unknown and not imported.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

IN, OUT, NONE = 1, -1, 0

# (prefix, direction, our kind, flags). Matched longest prefix first.
CAMS_PREFIXES: list[tuple[str, int, str | None, str]] = sorted(
    [
        ("TICOB", IN, None, "cob"),
        ("TOCOB", OUT, None, "cob"),
        ("BON", IN, "bonus", ""),
        ("NFO", IN, "purchase", ""),
        ("SIM", IN, "switch_in", "merger"),
        ("SOM", OUT, "switch_out", "merger"),
        ("SIN", IN, "sip", ""),
        ("SI", IN, "switch_in", ""),
        ("TI", IN, "switch_in", "transfer"),
        ("SO", OUT, "switch_out", ""),
        ("TO", OUT, "switch_out", "transfer"),
        ("DP", OUT, "redemption", "dividend"),
        ("P", IN, "purchase", ""),
        ("R", OUT, "redemption", ""),
        ("D", IN, "dividend_reinvest", "dividend"),
        ("N", NONE, None, ""),
        ("J", NONE, None, ""),
    ],
    key=lambda p: -len(p[0]),
)

# KFintech TRFLAG (and TD_TRTYPE) codes, matched exactly first, then by prefix.
KFIN_FLAGS: dict[str, tuple[int, str | None, str]] = {
    "TICOB": (IN, None, "cob"),
    "TOCOB": (OUT, None, "cob"),
    "TI": (IN, "switch_in", "transfer"),
    "TO": (OUT, "switch_out", "transfer"),
    "SIM": (IN, "switch_in", "merger"),
    "SOM": (OUT, "switch_out", "merger"),
    "TRMI": (IN, "switch_in", "merger"),
    "TRMO": (OUT, "switch_out", "merger"),
    "SI": (IN, "switch_in", ""),
    "SWIN": (IN, "switch_in", ""),
    "LTIN": (IN, "switch_in", ""),
    "STPI": (IN, "stp_in", ""),
    "SO": (OUT, "switch_out", ""),
    "SWOF": (OUT, "switch_out", ""),
    "SWOP": (OUT, "switch_out", ""),
    "LTOF": (OUT, "switch_out", ""),
    "STPO": (OUT, "stp_out", ""),
    "DR": (IN, "dividend_reinvest", "dividend"),
    "DIR": (IN, "dividend_reinvest", "dividend"),
    "DP": (OUT, "redemption", "dividend"),
    "B": (IN, "bonus", ""),
    "BON": (IN, "bonus", ""),
    "BNS": (IN, "bonus", ""),
    "P": (IN, "purchase", ""),
    "NEW": (IN, "purchase", ""),
    "ADD": (IN, "purchase", ""),
    "IPO": (IN, "purchase", ""),
    "NFO": (IN, "purchase", ""),
    "SIN": (IN, "sip", ""),
    "SIP": (IN, "sip", ""),
    "R": (OUT, "redemption", ""),
    "RED": (OUT, "redemption", ""),
    "FUL": (OUT, "redemption", ""),
    "SWD": (OUT, "swp", ""),
    "SWP": (OUT, "swp", ""),
}
# KFintech reversal transaction types: the forward code with an R on the end.
KFIN_REVERSAL_TYPES = {code + "R" for code in ("NEW", "ADD", "IPO", "NFO", "SIN", "RED", "FUL", "SWIN", "SWOF",
                                                "LTIN", "LTOF", "STPI", "STPO", "SWD", "DIR")}
# CAMS reversal TRXNTYPEs: the forward code with an R on the end (the repo sample's rejection is 'PR').
# Their prefix still gives the forward code's direction, which is what the original is looked up by.
CAMS_REVERSAL_TYPES = {"PR", "RR", "SIR", "SOR", "TIR", "TOR", "SINR"}

REVERSAL_WORDS = ("rejection", "rejected", "reject", "reversal", "reversed", "reverse", "cancelled", "cancellation",
                  "dishonour", "dishonoured", "dishonor", "bounce", "bounced", "returned", "failed")
MERGER_WORDS = ("merger", "merged", "scheme merger", "consolidation")
COB_WORDS = ("change of broker", "broker change", "change in broker", "cob")
DIVIDEND_WORDS = ("dividend", "idcw", "div")

# Text that refines the kind within a direction: (kind, phrases). Checked top to bottom.
REFINE_IN = [
    ("stp_in", ("stp in", "stp", "systematic transfer")),
    ("sip", ("sip", "systematic investment", "systematic purchase", "sys investment", "xsip", "isip")),
    ("dividend_reinvest", ("dividend reinvest", "dividend reinvestment", "idcw reinvest", "idcw reinvestment",
                           "div reinvestment", "reinvestment")),
    ("bonus", ("bonus",)),
]
REFINE_OUT = [
    ("stp_out", ("stp out", "stp", "systematic transfer")),
    ("swp", ("swp", "systematic withdrawal")),
    ("dividend_payout", ("dividend payout", "dividend paid", "idcw payout", "idcw paid", "div payout")),
]
# Used only when the codes say nothing: description alone.
TEXT_RULES: list[tuple[str, int, tuple[str, ...]]] = [
    ("stp_in", IN, ("stp in", "systematic transfer in")),
    ("stp_out", OUT, ("stp out", "systematic transfer out")),
    ("switch_in", IN, ("switch in", "switch over in", "lateral shift in", "transfer in")),
    ("switch_out", OUT, ("switch out", "switch over out", "lateral shift out", "transfer out")),
    ("swp", OUT, ("swp", "systematic withdrawal")),
    ("sip", IN, ("sip", "systematic investment", "systematic purchase")),
    ("dividend_reinvest", IN, ("dividend reinvest", "dividend reinvestment", "idcw reinvest", "idcw reinvestment")),
    ("dividend_payout", OUT, ("dividend payout", "dividend paid", "idcw payout", "idcw paid")),
    ("redemption", OUT, ("redemption", "redeem", "repurchase")),
    ("purchase", IN, ("purchase", "subscription", "nfo allotment", "initial allotment")),
    ("bonus", IN, ("bonus",)),
]


@dataclass(frozen=True)
class Code:
    """What a row does. action: txn (moves units or pays cash), cob (change of broker: no units),
    none (no effect: N, J), unknown."""

    action: str
    direction: int = NONE
    kind: str | None = None
    merger: bool = False
    transfer: bool = False
    why: str = ""


def words(*texts: str) -> str:
    return " " + " ".join(re.sub(r"[^a-z0-9]+", " ", (t or "").lower()).strip() for t in texts) + " "


def has_any(text: str, phrases: tuple[str, ...]) -> bool:
    return any(f" {p} " in text for p in phrases)


def reinvest_choice(value: str) -> str | None:
    """REINVEST_F / DIVOPT: 'reinvest', 'payout' or None when it does not say."""
    v = re.sub(r"[^A-Z]", "", (value or "").upper())
    if not v:
        return None
    if v in ("Y", "R", "RE", "DR") or v.startswith(("REINV", "DIVIDENDREINV", "IDCWREINV")):
        return "reinvest"
    if v in ("N", "P", "PO", "DP") or "PAYOUT" in v or v.startswith(("PAY", "DIVIDENDPAY", "IDCWPAY")):
        return "payout"
    return None


def refine(kind: str, direction: int, text: str, fixed: str) -> str:
    """A more exact kind from the description, within the same direction. Codes that already name
    a precise kind (switch, transfer, merger, bonus) are left as they are."""
    if fixed or kind in ("switch_in", "switch_out", "bonus", "stp_in", "stp_out", "swp", "sip"):
        if kind == "switch_in" and not fixed and has_any(text, ("stp", "systematic transfer")):
            return "stp_in"
        if kind == "switch_out" and not fixed and has_any(text, ("stp", "systematic transfer")):
            return "stp_out"
        return kind
    for new, phrases in REFINE_IN if direction == IN else REFINE_OUT:
        if has_any(text, phrases):
            return new
    return kind


def dividend_kind(direction: int, reinvest: str | None, units_zero: bool, text: str) -> str:
    choice = reinvest
    if choice is None:
        if has_any(text, ("payout", "paid", "pay out")):
            choice = "payout"
        elif has_any(text, ("reinvest", "reinvestment", "reinvested")):
            choice = "reinvest"
    if choice is None:
        choice = "payout" if units_zero or direction == OUT else "reinvest"
    if choice == "reinvest" and units_zero:
        choice = "payout"
    return "dividend_reinvest" if choice == "reinvest" else "dividend_payout"


def by_text(text: str) -> Code:
    for kind, direction, phrases in TEXT_RULES:
        if has_any(text, phrases):
            return Code("txn", direction, kind, merger=has_any(text, MERGER_WORDS))
    return Code("unknown", why="the transaction type is not one we know")


def classify_cams(trxntype: str, nature: str, reinvest: str, units_zero: bool) -> Code:
    code = re.sub(r"[^A-Z]", "", (trxntype or "").upper())
    text = words(nature)
    if code:
        for prefix, direction, kind, flags in CAMS_PREFIXES:
            if code.startswith(prefix):
                if flags == "cob":
                    return Code("cob", direction)
                if direction == NONE:
                    return Code("none", why=f"type {trxntype} has no effect on units")
                if flags == "dividend":
                    is_div = prefix == "D" or has_any(text, DIVIDEND_WORDS) or units_zero
                    if is_div:
                        return Code("txn", direction, dividend_kind(direction, reinvest_choice(reinvest), units_zero, text))
                merger = flags == "merger" or has_any(text, MERGER_WORDS) and kind in ("switch_in", "switch_out")
                return Code("txn", direction, refine(kind, direction, text, flags if flags != "dividend" else ""),
                            merger=merger, transfer=flags == "transfer")
    if has_any(text, COB_WORDS):
        return Code("cob", OUT if has_any(text, ("out",)) else IN)
    found = by_text(text)
    if found.kind and found.kind.startswith("dividend"):
        return Code("txn", found.direction, dividend_kind(found.direction, reinvest_choice(reinvest), units_zero, text))
    return found


def _kfin_lookup(code: str) -> tuple[int, str | None, str] | None:
    if not code:
        return None
    if code in KFIN_FLAGS:
        return KFIN_FLAGS[code]
    for prefix in sorted(KFIN_FLAGS, key=len, reverse=True):
        if len(prefix) >= 3 and code.startswith(prefix):
            return KFIN_FLAGS[prefix]
    return None


def classify_kfin(flag: str, purred: str, trtype: str, nature: str, divopt: str, units_zero: bool) -> Code:
    """Direction from TRFLAG, then TD_PURRED, then TD_TRTYPE; the kind from the first of those
    that names one, refined by TD_TRTYPE and the description."""
    flag_c = re.sub(r"[^A-Z]", "", (flag or "").upper())
    pr = re.sub(r"[^A-Z]", "", (purred or "").upper())[:1]
    type_c = re.sub(r"[^A-Z]", "", (trtype or "").upper())
    text = words(nature)

    if "COB" in flag_c or "COB" in type_c or has_any(text, COB_WORDS):
        source = flag_c if "COB" in flag_c else type_c
        if source.startswith("TO") or has_any(text, ("out",)) or (not source and pr == "R"):
            return Code("cob", OUT)
        return Code("cob", IN)

    from_flag = _kfin_lookup(flag_c)
    from_type = _kfin_lookup(type_c.removesuffix("R") if type_c in KFIN_REVERSAL_TYPES else type_c)
    if from_flag:
        direction, kind, flags = from_flag
    elif pr in ("P", "R"):
        direction, kind, flags = (IN, "purchase", "") if pr == "P" else (OUT, "redemption", "")
        if from_type and from_type[0] == direction:  # the transaction type may name it more exactly
            kind, flags = from_type[1], from_type[2]
    elif from_type:
        direction, kind, flags = from_type
    else:
        found = by_text(text)
        if found.kind and found.kind.startswith("dividend"):
            return Code("txn", found.direction, dividend_kind(found.direction, reinvest_choice(divopt), units_zero, text))
        return found

    if from_flag and from_type and from_type[0] == direction and not flags:
        kind, flags = from_type[1], from_type[2]  # TRFLAG gave the direction, TD_TRTYPE says what kind
    if flags == "dividend" or has_any(text, DIVIDEND_WORDS) and kind in ("purchase", "redemption") and (
            has_any(text, ("reinvest", "reinvestment", "payout", "paid")) or units_zero):
        return Code("txn", direction, dividend_kind(direction, reinvest_choice(divopt), units_zero, text))
    merger = flags == "merger" or has_any(text, MERGER_WORDS) and kind in ("switch_in", "switch_out")
    return Code("txn", direction, refine(kind or "", direction, text, flags), merger=merger, transfer=flags == "transfer")


def is_reversal(mode: str, nature: str, trtype: str = "", *, rta: str = "CAMS") -> bool:
    """CAMS: TRXNMODE R or a reversal TRXNTYPE (PR, RR, SIR, SOR, TIR, TOR, SINR). KFintech: TRNMODE R
    or a reversal type (ADDR, REDR …). Either: the description says rejection, reversal, dishonour or
    bounce. Negative units are checked by the caller."""
    m = (mode or "").strip().upper()
    if m in ("R", "REV", "REVERSAL"):
        return True
    code = re.sub(r"[^A-Z]", "", (trtype or "").upper())
    if code in (CAMS_REVERSAL_TYPES if rta == "CAMS" else KFIN_REVERSAL_TYPES):
        return True
    return has_any(words(nature), REVERSAL_WORDS)
