"""Small registrar transaction tables for tests of app.services.rta.transactions.

Each builder returns a `Table` with `.header` and `.rows` (dicts), the shape the RTA readers
produce. Investors, folios and numbers are invented. Codes are the test resolver's product
codes: OLD and NEW (same fund house, for a merger) and LIQ.

Run `python tests/fixtures/rta_txn/build.py <dir>` to write the tables out as CSV files.
"""

from __future__ import annotations

import csv
import sys
from dataclasses import dataclass, field
from pathlib import Path

ARN = "ARN-000001"
OTHER_ARN = "ARN-999999"
PAN_A, PAN_B = "ABCPA1234K", "ABCPB5678L"
SAMPLE = Path(__file__).resolve().parents[3] / "app" / "sample_data" / "cams_wbr2_layout.csv"

CAMS_HEADER = ["USRTRXNO", "TRXNNO", "FOLIO_NO", "PRODCODE", "AMC_CODE", "SCHEME", "INV_NAME", "PAN", "TRADDATE", "TRXNMODE",
               "TRXNTYPE", "TRXN_NATUR", "UNITS", "AMOUNT", "PURPRICE", "BROKCODE", "SUBBROK", "EUIN", "REINVEST_F",
               "STAMP_DUTY", "STT", "SRC_BRK_CO", "CLOS_BAL"]
KFIN_HEADER = ["INWARDNUM0", "TD_TRNO", "TD_PTRNO", "TD_ACNO", "FMCODE", "SCHPLN", "FUNDDESC", "INV_NAME", "PAN1", "TD_TRDT",
               "TRNMODE", "TD_PURRED", "TRFLAG", "TD_TRTYPE", "TRDESC", "TD_UNITS", "TD_AMT", "TD_NAV", "BROK_CODE", "DIVOPT",
               "STAMPDUTY"]


@dataclass
class Table:
    header: list[str]
    rows: list[dict] = field(default_factory=list)


def cams_row(usr: str, trxn: str, when: str, trxntype: str, nature: str, units: str, amount: str, nav: str, *,
             folio: str = "1234567/89", code: str = "OLD", pan: str = PAN_A, mode: str = "N", broker: str = ARN,
             reinvest: str = "", stamp: str = "", other: str = "", balance: str = "", name: str = "Test Investor A") -> dict:
    return {"USRTRXNO": usr, "TRXNNO": trxn, "FOLIO_NO": folio, "PRODCODE": code, "AMC_CODE": "T", "SCHEME": "",
            "INV_NAME": name, "PAN": pan, "TRADDATE": when, "TRXNMODE": mode, "TRXNTYPE": trxntype, "TRXN_NATUR": nature,
            "UNITS": units, "AMOUNT": amount, "PURPRICE": nav, "BROKCODE": broker, "SUBBROK": "SUB-01", "EUIN": "E123456",
            "REINVEST_F": reinvest, "STAMP_DUTY": stamp, "STT": "", "SRC_BRK_CO": other, "CLOS_BAL": balance}


def kfin_row(trno: str, when: str, *, ptrno: str = "", flag: str = "", purred: str = "", trtype: str = "", desc: str = "",
             units: str = "0", amount: str = "0", nav: str = "0", folio: str = "5550001234", code: str = "LIQ",
             pan: str = PAN_B, mode: str = "N", broker: str = ARN, divopt: str = "") -> dict:
    return {"INWARDNUM0": f"IN{trno}", "TD_TRNO": trno, "TD_PTRNO": ptrno, "TD_ACNO": folio, "FMCODE": code, "SCHPLN": "RG",
            "FUNDDESC": "", "INV_NAME": "Test Investor B", "PAN1": pan, "TD_TRDT": when, "TRNMODE": mode, "TD_PURRED": purred,
            "TRFLAG": flag, "TD_TRTYPE": trtype, "TRDESC": desc, "TD_UNITS": units, "TD_AMT": amount, "TD_NAV": nav,
            "BROK_CODE": broker, "DIVOPT": divopt, "STAMPDUTY": ""}


def cams(*rows: dict) -> Table:
    return Table(list(CAMS_HEADER), list(rows))


def kfin(*rows: dict) -> Table:
    return Table(list(KFIN_HEADER), list(rows))


def sample_cams(lines: tuple[int, ...] | None = None) -> Table:
    """The repo's CAMS layout sample; `lines` are file line numbers (the header is line 1)."""
    with SAMPLE.open(newline="") as fh:
        reader = csv.reader(fh)
        header = next(reader)
        rows = [dict(zip(header, cells, strict=False)) for cells in reader]
    if lines:
        rows = [rows[n - 2] for n in lines]
    return Table(header, rows)


# ---------------------------------------------------------------- scenarios

def redemption_reversal() -> Table:
    return cams(
        cams_row("5001", "1", "01-OCT-2026", "P", "Purchase", "100.0000", "1000.00", "10.0000"),
        cams_row("5002", "2", "10-OCT-2026", "R", "Redemption", "40.0000", "480.00", "12.0000"),
        cams_row("5002", "3", "12-OCT-2026", "R", "Redemption Reversal", "-40.0000", "-480.00", "12.0000", mode="R"),
    )


def change_of_broker() -> Table:
    return cams(
        cams_row("6001", "11", "01-OCT-2026", "P", "Purchase", "100.0000", "1000.00", "10.0000"),
        cams_row("6002", "12", "15-OCT-2026", "TICOB", "Transfer In - Change of Broker", "100.0000", "1100.00", "11.0000",
                 other="ARN-555555"),
    )


def merger() -> Table:
    return cams(
        cams_row("7001", "21", "01-OCT-2026", "P", "Purchase", "100.0000", "1000.00", "10.0000"),
        cams_row("7002", "22", "20-OCT-2026", "SOM", "Scheme Merger Out", "100.0000", "1500.00", "15.0000"),
        cams_row("7002", "23", "20-OCT-2026", "SIM", "Scheme Merger In", "75.0000", "1500.00", "20.0000", code="NEW"),
    )


def kfin_transfer_out() -> Table:
    return kfin(
        kfin_row("K1", "01/10/2026", purred="P", trtype="NEW", desc="Purchase", units="50.0000", amount="5000.00", nav="100.0000"),
        kfin_row("K2", "15/10/2026", flag="TO", purred="P", trtype="ADD", desc="Transfer Out", units="20.0000",
                 amount="2100.00", nav="105.0000"),
    )


def kfin_month_first() -> Table:
    return kfin(
        kfin_row("M1", "11/04/2026", purred="P", trtype="NEW", desc="Purchase", units="10.0000", amount="1000.00", nav="100.0000"),
        kfin_row("M2", "11/13/2026", purred="P", trtype="ADD", desc="Purchase", units="5.0000", amount="510.00", nav="102.0000"),
    )


def foreign_broker() -> Table:
    return cams(
        cams_row("8001", "31", "01-OCT-2026", "P", "Purchase", "10.0000", "100.00", "10.0000", broker=OTHER_ARN),
        cams_row("8002", "32", "02-OCT-2026", "P", "Purchase", "10.0000", "100.00", "10.0000", broker=""),
        cams_row("8003", "33", "03-OCT-2026", "P", "Purchase", "10.0000", "100.00", "10.0000"),
    )


def everything() -> Table:
    """One file with most cases, for the import-twice check."""
    return cams(*redemption_reversal().rows, *change_of_broker().rows[1:], *merger().rows[1:],
                cams_row("9001", "41", "05-OCT-2026", "P", "Purchase", "10.0000", "999.50", "99.9500", stamp="0.50",
                         folio="7777777", code="LIQ", pan=PAN_B, name="Test Investor B", balance="10.0000"),
                cams_row("9002", "42", "06-OCT-2026", "DR", "IDCW Reinvestment", "1.0000", "100.00", "100.0000", reinvest="Y",
                         folio="7777777", code="LIQ", pan=PAN_B, name="Test Investor B", balance="11.0000"))


SCENARIOS = {"cams_redemption_reversal": redemption_reversal, "cams_change_of_broker": change_of_broker, "cams_merger": merger,
             "kfin_transfer_out": kfin_transfer_out, "kfin_month_first": kfin_month_first, "cams_foreign_broker": foreign_broker,
             "cams_everything": everything}


def write_csv(table: Table, path: Path) -> None:
    with path.open("w", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=table.header)
        writer.writeheader()
        writer.writerows(table.rows)


if __name__ == "__main__":
    out = Path(sys.argv[1] if len(sys.argv) > 1 else ".")
    out.mkdir(parents=True, exist_ok=True)
    for name, build in SCENARIOS.items():
        write_csv(build(), out / f"{name}.csv")
        print(out / f"{name}.csv")
