"""Reading a CAS PDF into plain data, kept apart from the database.

A statement PDF comes from the investor, so it is untrusted input to two C libraries (pdfium and,
through casparser, its parsers). `parse_in_subprocess` reads it in a child Python process with a
memory and CPU limit and a wall-clock timeout, so a damaged or hostile file can at worst kill that
child; the API and the job worker carry on. The child is this module run as
`python -m app.services.cas_parse`: it imports nothing from the database side.

Statements read:
- CAMS / KFintech detailed and summary CAS (casparser);
- NSDL / CDSL depository CAS (casparser): mutual fund holdings only, as balances (no history);
- MF Central's detailed CAS (our own reader of its text, `parse_mfcentral`).

Everything comes back in casparser's dict shape (see `import_cas`).
"""

from __future__ import annotations

import base64
import io
import json
import os
import re
import subprocess
import sys
from datetime import date, datetime
from decimal import Decimal
from enum import Enum
from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

API_ROOT = Path(__file__).resolve().parents[2]


class CasSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    env: str = "dev"  # ENV: dev | test | staging | prod
    cas_parse_memory_mb: int = 1024  # CAS_PARSE_MEMORY_MB: address-space cap of the child that reads a PDF
    cas_parse_cpu_seconds: int = 60  # CAS_PARSE_CPU_SECONDS: CPU time the child may use
    cas_parse_timeout_seconds: float = 120  # CAS_PARSE_TIMEOUT_SECONDS: wall-clock limit, then it is killed
    # CAS_PARSE_INLINE: "auto" runs the parse job inside the API process (in a background thread, still in
    # a limited child process) everywhere except ENV=prod, so a laptop without a job worker still works;
    # "never" always leaves it to `python -m app.jobs.worker`; "always" always runs it in the API.
    cas_parse_inline: str = "auto"
    cas_retention_days: int = 90  # CAS_RETENTION_DAYS: how long an uploaded statement PDF is kept


@lru_cache(maxsize=1)
def cas_settings() -> CasSettings:
    return CasSettings()


class CasReadError(ValueError):
    """The statement could not be read; the message is fit to show the investor."""


WRONG_PASSWORD = "The statement password is wrong. For a CAMS or KFintech statement it is the password you chose when requesting it."
NOT_A_PDF = "This file could not be opened as a PDF. Upload the statement exactly as it arrived by email."
NOT_A_CAS = ("This file could not be read as a consolidated account statement from CAMS, KFintech, MF Central, "
             "NSDL or CDSL. Check that it is the statement itself, not a covering letter or a scan.")
TOO_HEAVY = ("This statement could not be read: it is damaged, or too large to read here. Request a fresh detailed "
             "statement and upload that.")
TOO_SLOW = "Reading this statement took too long. Request a statement for a shorter period and upload that."


# ---------------------------------------------------------------- small helpers

def to_date(value) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    for fmt in ("%Y-%m-%d", "%d-%b-%Y", "%d-%m-%Y", "%d/%m/%Y", "%d-%B-%Y", "%d %b %Y"):
        try:
            return datetime.strptime(str(value).strip(), fmt).date()
        except ValueError:
            continue
    return None


def pdf_text(content: bytes, password: str) -> str:
    import pypdfium2 as pdfium

    try:
        doc = pdfium.PdfDocument(content, password=password or None)
    except pdfium.PdfiumError as exc:
        if "password" in str(exc).lower():
            raise CasReadError(WRONG_PASSWORD) from None
        raise CasReadError(NOT_A_PDF) from None
    try:
        return "\n".join(page.get_textpage().get_text_range() for page in doc)
    finally:
        doc.close()


# ---------------------------------------------------------------- MF Central layout
# MF Central's "Detail CAS" (file names like MFCentralDetailCAS_v1.2_…). One block per scheme:
#   <AMC> Mutual Fund
#   FOLIO NO: 1234567
#   <scheme name> (Advisor: ARN-123864/Name) ISIN: INF179K01CR2
#   Opening Unit Balance: 1,149.747
#   06-NOV-2026 SIP Purchase - Instalment 41/60 - via Edge360 4,999.75 24.549 203.66 1,174.296
#   Closing Unit Balance: 1,174.296 Nav as on 27-NOV-2026: INR 208.970 Valuation on 30-Nov-2026 : INR 2,45,392.64
# Checked against one real statement (November 2026, purchases only). Redemption and switch wording
# is matched by keyword and has not been seen in a real MF Central file yet.

_NUM = r"\(?-?[\d,]+\.?\d*\)?"
MFC_PERIOD = re.compile(r"From Date\s*:\s*(\d{2}-\w{3}-\d{4}).*?To Date\s*:\s*(\d{2}-\w{3}-\d{4})", re.S)
MFC_PAN = re.compile(r"PAN:\s*([A-Z]{5}\d{4}[A-Z])")
MFC_FOLIO = re.compile(r"^FOLIO NO:\s*(.+)$")
MFC_SCHEME = re.compile(r"^(?P<name>.+?)\s*\(Advisor:\s*(?P<advisor>[^)]*)\)\s*ISIN:\s*(?P<isin>IN[A-Z0-9]{10})")
MFC_OPEN = re.compile(r"^Opening Unit Balance:\s*([\d,.]+)")
MFC_CLOSE = re.compile(
    r"^Closing Unit Balance:\s*([\d,.]+)\s+Nav as on\s+(\d{2}-\w{3}-\d{4}):\s*INR\s*([\d,.]+)\s+Valuation on\s+(\d{2}-\w{3}-\d{4})\s*:\s*INR\s*([\d,.]+)"
)
MFC_TXN = re.compile(rf"^(\d{{2}}-[A-Za-z]{{3}}-\d{{4}})\s+(.+?)\s+({_NUM})\s+({_NUM})\s+([\d,]+\.\d+)\s+([\d,]+\.\d+)$")


def _dec(text: str) -> Decimal:
    neg = text.startswith("(") or text.startswith("-")
    value = Decimal(text.strip("()-").replace(",", ""))
    return -value if neg else value


def mfc_type(description: str, units: Decimal) -> str | None:
    """MF Central's description -> the transaction type names import_cas understands."""
    d = description.lower()
    if any(k in d for k in ("reversal", "rejection", "rejected", "payment not received", "insufficient balance")):
        return "REVERSAL"  # a bounced or rejected purchase: import_cas undoes the purchase it matches
    if "segregat" in d:
        return "SEGREGATION"
    if "switch" in d:
        return "SWITCH_OUT" if units < 0 or " out" in d else "SWITCH_IN"
    if "stp" in d or "systematic transfer" in d:
        return "STP_OUT" if units < 0 else "STP_IN"
    if "swp" in d or "systematic withdrawal" in d:
        return "SWP"
    if "redemption" in d or "redeem" in d:
        return "REDEMPTION"
    if ("idcw" in d or "dividend" in d) and "reinvest" in d:
        return "DIVIDEND_REINVEST"
    if "idcw" in d or "dividend" in d:
        return "DIVIDEND_PAYOUT"
    if "purchase" in d or "sip" in d or "systematic" in d or "investment" in d:
        if units < 0:
            return "REDEMPTION"
        return "PURCHASE_SIP" if ("sip" in d or "systematic" in d or "instalment" in d) else "PURCHASE"
    return None


def is_mfcentral(text: str) -> bool:
    return "MFCentral" in text or ("SoA Holdings" in text and "FOLIO NO:" in text)


def parse_mfcentral(text: str) -> dict:
    """Text of an MF Central detailed CAS -> the same shape casparser returns."""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    period = MFC_PERIOD.search(text)
    pan = MFC_PAN.search(text)
    name = None
    if pan:
        after = text[pan.end():].lstrip().splitlines()
        name = after[0].strip() if after else None
    folios: dict[tuple[str, str], dict] = {}
    amc = folio = scheme = None
    for ln in lines:
        if ln.endswith("Mutual Fund") and len(ln) < 80:
            amc = ln
            continue
        if m := MFC_FOLIO.match(ln):
            folio = m.group(1).strip()
            scheme = None
            continue
        if folio and (m := MFC_SCHEME.match(ln)):
            code, _, advisor_name = m.group("advisor").partition("/")
            scheme = {"scheme": m.group("name").strip(), "advisor": code.strip(), "advisor_name": advisor_name.strip() or None, "isin": m.group("isin"), "amfi": None,
                      "rta_code": "", "rta": "MFCentral", "open": Decimal(0), "close": None, "close_calculated": None,
                      "valuation": {}, "transactions": []}
            entry = folios.setdefault((amc or "", folio), {"folio": folio, "amc": amc or "", "PAN": pan.group(1) if pan else None, "schemes": []})
            entry["schemes"].append(scheme)
            continue
        if scheme is None:
            continue
        if m := MFC_OPEN.match(ln):
            scheme["open"] = _dec(m.group(1))
        elif m := MFC_CLOSE.match(ln):
            scheme["close"] = scheme["close_calculated"] = _dec(m.group(1))
            scheme["valuation"] = {"date": m.group(4), "nav": _dec(m.group(3)), "value": _dec(m.group(5)), "cost": None}
        elif m := MFC_TXN.match(ln):
            amount, units, nav, balance = (_dec(m.group(i)) for i in (3, 4, 5, 6))
            scheme["transactions"].append({
                "date": datetime.strptime(m.group(1).title(), "%d-%b-%Y").date(), "description": m.group(2),
                "amount": amount, "units": units, "nav": nav, "balance": balance, "type": mfc_type(m.group(2), units),
            })
    if not folios:
        raise CasReadError("No folios were found in this MF Central statement.")
    return {
        "statement_period": {"from": period.group(1) if period else None, "to": period.group(2) if period else None},
        "investor_info": {"name": name, "email": "", "address": "", "mobile": ""},
        "folios": list(folios.values()),
        "cas_type": "DETAILED",
        "file_type": "MFCENTRAL",
    }


# ---------------------------------------------------------------- NSDL / CDSL

def from_depository(data: dict) -> dict:
    """casparser's NSDL/CDSL result (demat accounts) -> the CAMS shape, mutual funds only.

    A depository CAS gives balances, not purchase history, so each fund becomes one holding at the
    statement's cost (a summary statement). Units held in a demat account get the demat account as
    their folio and "Demat account" as where they are held."""
    period = data.get("statement_period") or {}
    as_on = period.get("to")
    folios: dict[str, dict] = {}
    shares = bonds = 0
    for acct in data.get("accounts") or []:
        owners = acct.get("owners") or []
        pan = (owners[0].get("PAN") if owners else None) or None
        demat = "mutual fund folio" not in str(acct.get("type") or acct.get("name") or "").lower()
        shares += len(acct.get("equities") or [])
        bonds += len(acct.get("bonds") or [])
        for mf in acct.get("mutual_funds") or []:
            folio_no = (mf.get("folio") or "").strip() or f"{acct.get('dp_id') or ''}{acct.get('client_id') or ''}" or "DEMAT"
            entry = folios.setdefault(folio_no, {"folio": folio_no, "amc": "", "PAN": pan, "schemes": []})
            balance = mf.get("balance") or Decimal(0)
            entry["schemes"].append({
                "scheme": mf.get("name") or mf.get("isin"), "advisor": None, "isin": mf.get("isin"), "amfi": mf.get("amfi"),
                "rta_code": "", "rta": "", "open": Decimal(0), "close": balance, "close_calculated": balance,
                "platform": f"Demat account ({acct.get('name') or 'depository'})"[:80] if demat else None,
                "valuation": {"date": as_on, "nav": mf.get("nav"), "value": mf.get("value"), "cost": mf.get("total_cost")},
                "transactions": [],
            })
    notes = []
    if shares or bonds:
        notes.append("Shares and bonds in this statement are not imported; add them under other assets if you want them counted.")
    if not folios:
        raise CasReadError("This depository statement lists no mutual funds, so there is nothing to import.")
    return {
        "statement_period": period, "investor_info": data.get("investor_info") or {},
        "folios": list(folios.values()), "cas_type": "SUMMARY", "file_type": str(data.get("file_type") or "NSDL"),
        "parse_warnings": notes,
    }


# ---------------------------------------------------------------- the whole read

def parse_pdf(content: bytes, password: str) -> dict:
    """CAMS / KFintech / NSDL / CDSL CAS (via casparser) or an MF Central detailed CAS.
    Raises CasReadError (a ValueError) with a message fit to show the investor.
    Runs in this process: call `parse_in_subprocess` for anything uploaded."""
    import casparser

    try:
        data = casparser.read_cas_pdf(io.BytesIO(content), password)
    except Exception as exc:  # the library raises several types for bad password / not a CAS
        name = type(exc).__name__
        if "Password" in name or "password" in str(exc).lower():
            raise CasReadError(WRONG_PASSWORD) from None
    else:
        out = data.model_dump(by_alias=True) if hasattr(data, "model_dump") else dict(data)
        if "accounts" in out:  # NSDL / CDSL
            return from_depository(out)
        return out
    text = pdf_text(content, password)
    if is_mfcentral(text):
        return parse_mfcentral(text)
    raise CasReadError(NOT_A_CAS)


# ---------------------------------------------------------------- the child process

def _encode(value):
    if isinstance(value, Decimal):
        return {"$dec": str(value)}
    if isinstance(value, datetime):
        return {"$date": value.date().isoformat()}
    if isinstance(value, date):
        return {"$date": value.isoformat()}
    if isinstance(value, Enum):
        return value.name
    if isinstance(value, bytes):
        return base64.b64encode(value).decode()
    raise TypeError(f"cannot send {type(value).__name__}")


def _decode(obj: dict):
    if len(obj) == 1:
        if "$dec" in obj:
            return Decimal(obj["$dec"])
        if "$date" in obj:
            return date.fromisoformat(obj["$date"])
    return obj


def dumps(data) -> str:
    """JSON that keeps Decimals exact and dates as dates when read back with `loads`."""

    def walk(v):  # str-enums (casparser's TransactionType) would otherwise go out as plain strings anyway
        if isinstance(v, dict):
            return {k: walk(x) for k, x in v.items()}
        if isinstance(v, (list, tuple)):
            return [walk(x) for x in v]
        if isinstance(v, Enum):
            return v.name
        return v

    return json.dumps(walk(data), default=_encode)


def loads(text: str | bytes):
    return json.loads(text, object_hook=_decode)


def _limit(memory_mb: int, cpu_seconds: int) -> None:
    """Cap this process. RLIMIT_AS is enforced on Linux (production); macOS ignores or refuses it,
    so the CPU limit and the parent's timeout are what hold there."""
    import resource

    if memory_mb > 0:
        cap = memory_mb * 1024 * 1024
        for name in ("RLIMIT_AS", "RLIMIT_DATA"):
            which = getattr(resource, name, None)
            if which is None:
                continue
            try:
                resource.setrlimit(which, (cap, cap))
            except (ValueError, OSError):
                pass
    if cpu_seconds > 0:
        try:
            resource.setrlimit(resource.RLIMIT_CPU, (cpu_seconds, cpu_seconds + 5))
        except (ValueError, OSError):
            pass
    try:
        resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))  # it reads; it never writes a file
    except (ValueError, OSError):
        pass


def child_main() -> int:
    """stdin: one JSON line (password and limits), then the PDF bytes. stdout: one JSON object."""
    out = os.fdopen(os.dup(1), "w")
    sys.stdout = sys.stderr  # anything a library prints must not corrupt the answer
    raw = sys.stdin.buffer.read()
    head, _, content = raw.partition(b"\n")
    try:
        opts = json.loads(head)
    except ValueError:
        out.write(json.dumps({"ok": False, "error": NOT_A_PDF}))
        return 0
    _limit(int(opts.get("memory_mb") or 0), int(opts.get("cpu_seconds") or 0))
    try:
        data = parse_pdf(content, opts.get("password") or "")
        answer = dumps({"ok": True, "data": data})
    except CasReadError as exc:
        answer = json.dumps({"ok": False, "error": str(exc)})
    except MemoryError:
        answer = json.dumps({"ok": False, "error": TOO_HEAVY})
    except Exception as exc:  # anything else the parsers throw on a strange file
        print(f"cas parse failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        answer = json.dumps({"ok": False, "error": NOT_A_CAS})
    out.write(answer)
    out.flush()
    return 0


def _child_env() -> dict[str, str]:
    """The child gets no secrets: a path, a locale and nothing else."""
    keep = {k: os.environ[k] for k in ("PATH", "LANG", "LC_ALL", "SYSTEMROOT", "TMPDIR") if k in os.environ}
    return keep | {"PYTHONDONTWRITEBYTECODE": "1", "PYTHONUNBUFFERED": "1"}


def parse_in_subprocess(content: bytes, password: str, settings: CasSettings | None = None) -> dict:
    """`parse_pdf` in a child process with memory, CPU and time limits. Raises CasReadError."""
    s = settings or cas_settings()
    head = json.dumps({"password": password or "", "memory_mb": s.cas_parse_memory_mb, "cpu_seconds": s.cas_parse_cpu_seconds})
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "app.services.cas_parse"],
            input=head.encode() + b"\n" + content, capture_output=True, cwd=API_ROOT, env=_child_env(),
            timeout=s.cas_parse_timeout_seconds, check=False,
        )
    except subprocess.TimeoutExpired:
        raise CasReadError(TOO_SLOW) from None
    if proc.returncode != 0 or not proc.stdout:
        raise CasReadError(TOO_HEAVY)
    try:
        answer = loads(proc.stdout)
    except ValueError:
        raise CasReadError(TOO_HEAVY) from None
    if not answer.get("ok"):
        raise CasReadError(answer.get("error") or NOT_A_CAS)
    return answer["data"]


if __name__ == "__main__":
    sys.exit(child_main())
