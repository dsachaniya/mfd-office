"""SIMULATED mailback: a practice registrar that accepts every request and later "mails" a synthetic file.

`MockMailback.request` returns a reference starting SIM- and talks to nobody. The delivery step
(services/mailback_schedule.deliver_mock, run as a `mailback.mock_deliver` job a little later) calls
`synthetic_file` and hands the result to the RTA pipeline (`new_upload` + `run_upload`) as a file
from the inbound mailbox would be, so the whole path is exercised end to end.

What the synthetic file holds
- Transaction reports (CAMS WBR2, KFintech MFSD201): rows in the registrar's layout built from the
  firm's own folios by `rta_import.sample_file`. Rows are made per business day of the period, at
  most MOCK_ROWS_PER_DAY a day: which folios trade on a day, and their transaction numbers, come from
  the firm, report, day, folio and scheme alone. So a rolling window that asks for overlapping days
  gets the same rows for those days again and they import as duplicates, as a registrar's resend
  does; only the newest day adds rows. The transactions are invented.
- Other reports (investor master, SIP register, brokerage): the layout's header and no rows, so
  nothing about a real investor is overwritten with invented data.
- The table sits inside a zip locked with the request's zip password, as a registrar sends it; the
  firm's saved passwords open it. Every name says SIMULATED.
"""

from __future__ import annotations

import csv
import hashlib
import io
import secrets
from datetime import date, timedelta

import pyzipper
from sqlalchemy.orm import Session

from .base import MailbackAdapter, MailbackError, Period, RequestResult

# Header-only layouts for the reports the mock does not fill (column names from services/rta/detect.py)
EMPTY_LAYOUTS: dict[str, list[str]] = {
    "WBR9": ["FOLIO_NO", "INV_NAME", "ADDRESS1", "PINCODE", "PAN_NO", "EMAIL", "BROKER_CODE"],
    "WBR49": ["FOLIO_NO", "PRODUCT", "AUT_TRNTYP", "AUTO_TRNO", "AUTO_AMOUNT", "FROM_DATE", "TO_DATE", "PERIODICITY"],
    "WBR77": ["FOLIO_NO", "BROKCODE", "BROKAMT", "TRXNNO", "TRADDATE", "BROK_TYPE"],
    "MFSD211": ["Folio Number", "Investor Name", "Address 1", "Pin Code", "PAN", "Email"],
    "MFSD243": ["Folio Number", "Scheme Code", "Start Date", "End Date", "Amount", "Frequency", "Status"],
    "MFSD205": ["Agent Code", "Folio Number", "Brokerage", "Brokerage Type", "Transaction Date"],
}
TRANSACTION_REPORTS = {"WBR2": "CAMS", "MFSD201": "KFINTECH"}
# invented transactions a day; kept small so a daily practice schedule adds little to the firm's folios
MOCK_ROWS_PER_DAY = 2


def business_days(period: Period) -> list[date]:
    out, d = [], period.start
    while d <= period.end:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out or [period.end]


def _number(*parts: object) -> str:
    """A 12-digit transaction number that is the same for the same inputs."""
    digest = hashlib.sha256("|".join(str(p) for p in parts).encode()).hexdigest()
    return str(int(digest[:15], 16) % 10**12).rjust(12, "0")


class MockMailback(MailbackAdapter):
    """SIMULATED. Accepts every request; nothing leaves this server."""

    name = "Simulated mailback"
    simulated = True

    def __init__(self, rta: str):
        self.rta = rta

    def request(self, report: str, period: Period, zip_password: str, email: str, *,
                options: dict | None = None) -> RequestResult:
        if not zip_password:
            raise MailbackError("A zip password is needed: the registrar locks the file with it.")
        if not email:
            raise MailbackError("The registered email is missing.")
        reference = f"SIM-{self.rta[:4]}-{report}-{secrets.token_hex(4).upper()}"
        return RequestResult(reference=reference, status="accepted", simulated=True,
                             message="Simulated request: nothing was sent to the registrar.", options=dict(options or {}))

    # ------------------------------------------------------------------ the "mailed" file

    def synthetic_table(self, db: Session, firm_id: int, report: str, period: Period) -> tuple[str, bytes]:
        """(file name, CSV bytes) of the report, SIMULATED."""
        stamp = f"{period.start:%Y%m%d}_{period.end:%Y%m%d}"
        if report in TRANSACTION_REPORTS:
            from ...services.rta_import import sample_file

            _name, text = sample_file(db, firm_id, TRANSACTION_REPORTS[report])
            text = self._redate(text, firm_id, report, period)
            return f"{report}_SIMULATED_{stamp}.csv", text.encode()
        header = EMPTY_LAYOUTS.get(report)
        if header is None:
            raise MailbackError(f"The simulated registrar has no layout for {report}.")
        buf = io.StringIO()
        csv.writer(buf, lineterminator="\n").writerow(header)
        return f"{report}_SIMULATED_{stamp}.csv", buf.getvalue().encode()

    def _redate(self, text: str, firm_id: int, report: str, period: Period) -> str:
        """Rows per business day of the period: on each day the folios the day's hash picks (at most
        MOCK_ROWS_PER_DAY), each with a transaction number keyed on the firm, report, day, folio and
        scheme, so the same day always gives the same rows whatever period it is asked in."""
        rows = list(csv.reader(io.StringIO(text)))
        if len(rows) < 2:
            return text
        header, body = rows[0], rows[1:]
        cams = self.rta == "CAMS"
        folio_col = header.index("FOLIO_NO" if cams else "TD_ACNO")
        isin_col = header.index("ISIN")
        out = io.StringIO()
        writer = csv.writer(out, lineterminator="\n")
        writer.writerow(header)
        for day in business_days(period):
            picked = sorted(body, key=lambda r: _number("mock-pick", firm_id, report, day, r[folio_col], r[isin_col]))
            for source in picked[:MOCK_ROWS_PER_DAY]:
                row = list(source)
                number = _number("mock-mailback", firm_id, report, day, row[folio_col], row[isin_col])
                if cams:
                    row[0], row[1], row[9] = f"9{number}", number, day.strftime("%d-%b-%Y").upper()
                else:
                    row[0], row[1], row[11] = f"K{number}", number, day.isoformat()
                writer.writerow(row)
        return out.getvalue()

    def synthetic_file(self, db: Session, firm_id: int, report: str, period: Period, zip_password: str,
                       reference: str) -> tuple[str, bytes]:
        """(zip name, zip bytes): the report's table in a zip locked with `zip_password`."""
        inner, data = self.synthetic_table(db, firm_id, report, period)
        buf = io.BytesIO()
        with pyzipper.AESZipFile(buf, "w", compression=pyzipper.ZIP_DEFLATED, encryption=pyzipper.WZ_AES) as zf:
            zf.setpassword(zip_password.encode())
            zf.writestr(inner, data)
        safe_ref = "".join(c for c in reference if c.isalnum() or c == "-")[:40]
        return f"{report}_SIMULATED_{safe_ref}.zip", buf.getvalue()
