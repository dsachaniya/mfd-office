"""Build synthetic registrar mailback files for the RTA reader tests.

Every value here is invented (no real investor, folio, PAN or ARN). The files are built in memory
by `build_all()`; run this script to also write them to a folder for a look by hand:

    cd api && .venv/bin/python tests/fixtures/rta_files/make_fixtures.py /some/scratch/dir

Writers that the installed libraries lack are written here, small and only good enough for tests:
a dBase III writer, an XLS (BIFF8 in an OLE2 compound file) writer and a ZipCrypto zip writer.
AES zips come from pyzipper, XLSX from openpyxl.
"""

from __future__ import annotations

import io
import random
import struct
import sys
import zipfile
import zlib
from datetime import date, datetime
from pathlib import Path

import openpyxl
import pyzipper

# --------------------------------------------------------------------------- the shared dataset
# One CAMS WBR2C-style transaction table. Every format below carries exactly these rows, so a
# reader that is right returns the same header and rows from each. Names fit DBF's 10 characters.

# (name, DBF type, DBF length, DBF decimals)
MAIN_FIELDS = [
    ("USRTRXNO", "C", 12, 0), ("FOLIO_NO", "C", 15, 0), ("PRODCODE", "C", 8, 0), ("SCHEME", "C", 40, 0),
    ("AMC_CODE", "C", 4, 0), ("TRXNNO", "C", 10, 0), ("TRXNTYPE", "C", 4, 0), ("TRXNMODE", "C", 2, 0),
    ("TRXN_NATUR", "C", 30, 0), ("TRADDATE", "D", 8, 0), ("UNITS", "N", 14, 3), ("AMOUNT", "N", 14, 2),
    ("PURPRICE", "N", 12, 4), ("STAMP_DUTY", "N", 10, 2), ("INV_NAME", "C", 30, 0), ("PAN", "C", 10, 0),
    ("BROK_CODE", "C", 12, 0),
]
MAIN_HEADER = [f[0] for f in MAIN_FIELDS]
NUMERIC = {"UNITS", "AMOUNT", "PURPRICE", "STAMP_DUTY"}
DATES = {"TRADDATE"}

# As the reader must return them (text; dates ISO; numbers without trailing zeros).
MAIN_ROWS: list[dict[str, str]] = [
    dict(zip(MAIN_HEADER, r)) for r in [
        ("910000001", "1234567/89", "B12G", "Demo Flexi Cap Fund - Growth", "B", "50001", "P", "N", "Purchase",
         "2024-01-05", "123.456", "5000.25", "40.5007", "0.25", "RENÉ DEMO", "ABCDE1234F", "ARN-000000"),
        ("910000002", "1234567/89", "B12G", "Demo Flexi Cap Fund - Growth", "B", "50002", "P", "N",
         "Systematic Investment", "2024-02-05", "98.7", "4000", "40.52", "0.2", "RENÉ DEMO", "ABCDE1234F",
         "ARN-000000"),
        ("910000003", "7654321", "K55D", "Demo, Liquid Fund - Direct", "K", "50003", "R", "N", "Redemption",
         "2024-03-11", "-10.5", "-10300.75", "980.1", "0", "SAMPLE INVESTOR", "PQRSX6789K", "ARN-000000"),
    ]
]

PASSWORDS = {"zipcrypto": "demo-pass-2", "aes": "demo-aes-pass", "inner": "inner-pass-9"}


def _typed(name: str, text: str):
    if name in DATES:
        return datetime.strptime(text, "%Y-%m-%d")
    if name in NUMERIC:
        value = float(text)
        return int(value) if value.is_integer() else value
    return text


def _dbf_text(ftype: str, length: int, dec: int, text: str) -> str:
    if ftype == "D":
        return text.replace("-", "") if text else " " * 8
    if ftype == "N":  # DBF pads numbers to the field's decimals, right-aligned
        return (f"{float(text):.{dec}f}" if text else "").rjust(length)
    return text


# --------------------------------------------------------------------------- DBF (dBase III)


def write_dbf(fields: list[tuple[str, str, int, int]], rows: list[dict[str, str]], encoding: str = "cp1252",
              deleted: list[dict[str, str]] | None = None) -> bytes:
    records = [(b" ", r) for r in rows] + [(b"*", r) for r in (deleted or [])]
    header_len = 32 + 32 * len(fields) + 1
    record_len = 1 + sum(f[2] for f in fields)
    out = bytearray(struct.pack("<BBBBIHH20x", 0x03, 124, 11, 30, len(records), header_len, record_len))
    for name, ftype, length, dec in fields:
        out += struct.pack("<11sc4xBB14x", name.encode("ascii"), ftype.encode("ascii"), length, dec)
    out += b"\x0d"
    for flag, row in records:
        out += flag
        for name, ftype, length, dec in fields:
            value = _dbf_text(ftype, length, dec, row.get(name, "")).encode(encoding)[:length]
            out += value.ljust(length, b" ")
    out += b"\x1a"
    return bytes(out)


# --------------------------------------------------------------------------- XLS (BIFF8 in OLE2)


def _rec(op: int, data: bytes) -> bytes:
    return struct.pack("<HH", op, len(data)) + data


def _biff8(sheets: list[tuple[str, list[list[str]]]]) -> bytes:
    """A workbook stream with text cells only (LABEL records), enough for xlrd."""
    bof = lambda kind: _rec(0x0809, struct.pack("<HHHHII", 0x0600, kind, 0x0DBB, 0x07CC, 0, 6))  # noqa: E731
    sheet_streams = []
    for _, grid in sheets:
        body = bof(0x0010)
        ncols = max((len(r) for r in grid), default=0)
        body += _rec(0x0200, struct.pack("<IIHHH", 0, len(grid), 0, ncols, 0))
        for r, row in enumerate(grid):
            for c, text in enumerate(row):
                if text == "":
                    continue
                body += _rec(0x0204, struct.pack("<HHH", r, c, 0) + struct.pack("<HB", len(text), 1)
                             + text.encode("utf-16-le"))
        body += _rec(0x000A, b"")
        sheet_streams.append(body)

    def boundsheet(offset: int, name: str) -> bytes:
        return _rec(0x0085, struct.pack("<IBB", offset, 0, 0) + struct.pack("<BB", len(name), 1)
                    + name.encode("utf-16-le"))

    fixed = bof(0x0005) + _rec(0x0042, struct.pack("<H", 1200))
    globals_len = len(fixed) + sum(len(boundsheet(0, n)) for n, _ in sheets) + 4
    stream = fixed
    offset = globals_len
    for (name, _), body in zip(sheets, sheet_streams):
        stream += boundsheet(offset, name)
        offset += len(body)
    stream += _rec(0x000A, b"")
    stream += b"".join(sheet_streams)
    # Streams under 4096 bytes would live in the mini stream; pad past it (xlrd ignores the tail).
    return stream.ljust(4096, b"\x00")


def write_xls(sheets: list[tuple[str, list[list[str]]]]) -> bytes:
    stream = _biff8(sheets)
    sector = 512
    stream = stream.ljust(-(-len(stream) // sector) * sector, b"\x00")
    n = len(stream) // sector
    dir_sid, fat_sid = n, n + 1
    end, free, fatsect, nostream = 0xFFFFFFFE, 0xFFFFFFFF, 0xFFFFFFFD, 0xFFFFFFFF
    assert n + 2 <= 128, "fixture too big for one FAT sector"
    fat = [i + 1 for i in range(n - 1)] + [end, end, fatsect]
    fat += [free] * (128 - len(fat))
    header = struct.pack(
        "<8s16sHHHHH6sIIIIIIIII", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1", b"\x00" * 16, 0x003E, 0x0003, 0xFFFE, 9, 6,
        b"\x00" * 6, 0, 1, dir_sid, 0, 4096, end, 0, end, 0,
    ) + struct.pack("<109I", fat_sid, *([free] * 108))

    def entry(name: str, kind: int, child: int, start: int, size: int) -> bytes:
        raw = (name + "\x00").encode("utf-16-le") if name else b""
        return struct.pack("<64sHBBIII16sIQQIII", raw, len(raw), kind, 1 if kind else 0, nostream, nostream, child,
                           b"\x00" * 16, 0, 0, 0, start, size, 0)

    directory = (entry("Root Entry", 5, 1, end, 0) + entry("Workbook", 2, nostream, 0, len(_biff8(sheets)))
                 + entry("", 0, nostream, 0, 0) * 2)
    return header + stream + directory + struct.pack("<128I", *fat)


# --------------------------------------------------------------------------- zips


_CRC_TABLE = [0] * 256
for _i in range(256):
    _c = _i
    for _ in range(8):
        _c = (_c >> 1) ^ 0xEDB88320 if _c & 1 else _c >> 1
    _CRC_TABLE[_i] = _c


def _zc_update(keys: list[int], byte: int) -> None:
    keys[0] = (keys[0] >> 8) ^ _CRC_TABLE[(keys[0] ^ byte) & 0xFF]
    keys[1] = ((keys[1] + (keys[0] & 0xFF)) * 134775813 + 1) & 0xFFFFFFFF
    keys[2] = (keys[2] >> 8) ^ _CRC_TABLE[(keys[2] ^ (keys[1] >> 24)) & 0xFF]


def _zc_encrypt(data: bytes, password: bytes, crc: int, rng: random.Random) -> bytes:
    keys = [0x12345678, 0x23456789, 0x34567890]
    for b in password:
        _zc_update(keys, b)
    plain = bytes(rng.randrange(256) for _ in range(11)) + bytes([(crc >> 24) & 0xFF]) + data
    out = bytearray()
    for p in plain:
        t = (keys[2] | 2) & 0xFFFF
        out.append(p ^ (((t * (t ^ 1)) >> 8) & 0xFF))
        _zc_update(keys, p)
    return bytes(out)


def zipcrypto_zip(entries: dict[str, bytes], password: str) -> bytes:
    """A zip whose entries use the old PKWARE ("ZipCrypto") encryption, deflated."""
    rng = random.Random(7)
    out, central = bytearray(), bytearray()
    dos_time, dos_date = (12 << 11), ((2024 - 1980) << 9) | (1 << 5) | 5
    for name, data in entries.items():
        crc = zlib.crc32(data)
        comp = zlib.compressobj(9, zlib.DEFLATED, -15)
        packed = _zc_encrypt(comp.compress(data) + comp.flush(), password.encode(), crc, rng)
        raw = name.encode()
        offset = len(out)
        out += struct.pack("<4sHHHHHIIIHH", b"PK\x03\x04", 20, 1, 8, dos_time, dos_date, crc, len(packed), len(data),
                           len(raw), 0) + raw + packed
        central += struct.pack("<4sHHHHHHIIIHHHHHII", b"PK\x01\x02", 20, 20, 1, 8, dos_time, dos_date, crc,
                               len(packed), len(data), len(raw), 0, 0, 0, 0, 0, offset) + raw
    cd_offset = len(out)
    out += central
    out += struct.pack("<4sHHHHIIH", b"PK\x05\x06", 0, 0, len(entries), len(entries), len(central), cd_offset, 0)
    return bytes(out)


def aes_zip(entries: dict[str, bytes], password: str) -> bytes:
    buf = io.BytesIO()
    with pyzipper.AESZipFile(buf, "w", compression=pyzipper.ZIP_DEFLATED, encryption=pyzipper.WZ_AES) as zf:
        zf.setpassword(password.encode())
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


def plain_zip(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


def sfx_exe(zip_bytes: bytes) -> bytes:
    """A made-up 'self-extracting' file: an MZ stub, the zip, then 70 KB of trailing bytes (as a
    signature block would add) so a plain zip reader cannot find the end record by itself."""
    stub = b"MZ" + b"\x90\x00" * 30 + b"This is a synthetic stub, not a program." + b"\x00" * 3000
    tail = bytes(random.Random(3).randrange(256) for _ in range(70_000)).replace(b"PK", b"pk")
    return stub + zip_bytes + tail


def zip_bomb(size: int = 64 * 1024 * 1024) -> bytes:
    """One entry of zeros that packs about 1000 to 1."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        with zf.open("WBR2.csv", "w") as fh:
            chunk = b"\x00" * (1024 * 1024)
            for _ in range(size // len(chunk)):
                fh.write(chunk)
    return buf.getvalue()


def xlsx_bytes(rows: list[list], title: str = "Sheet1") -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = title
    for row in rows:
        ws.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def sparse_xlsx(far_row: int, far_col: int) -> bytes:
    """A tiny workbook (a header, one row) with one more cell far down and to the right."""
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["FOLIO_NO", "AMOUNT"])
    ws.append(["1/1", 10])
    ws.cell(far_row, far_col, "x")
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def with_dimension(xlsx: bytes, ref: str) -> bytes:
    """The same workbook with every sheet's <dimension ref> rewritten (some generators write "A1")."""
    import re

    src = zipfile.ZipFile(io.BytesIO(xlsx))
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as out:
        for info in src.infolist():
            data = src.read(info)
            if info.filename.startswith("xl/worksheets/"):
                data = re.sub(rb'<dimension ref="[^"]*"', b'<dimension ref="' + ref.encode() + b'"', data)
            out.writestr(info, data)
    return buf.getvalue()


def big_xlsx(rows: int, seed: int = 1) -> bytes:
    """A workbook whose sheet XML unpacks to roughly 120 bytes a row, packing about 10 to 1."""
    rng = random.Random(seed)
    return xlsx_bytes([["FOLIO_NO", "AMOUNT", "UNITS"]]
                      + [[f"{rng.randrange(10**7)}/{i}", rng.randrange(10**6), rng.random()] for i in range(rows)])


def many_entries(n: int = 201) -> bytes:
    return plain_zip({f"part{i:03}.csv": b"A,B\n1,2\n" for i in range(n)})


def deep_zip(levels: int = 5) -> bytes:
    data = plain_zip({"WBR2.csv": main_csv()})
    for i in range(levels - 1):
        data = plain_zip({f"level{i}.zip": data})
    return data


# --------------------------------------------------------------------------- the main dataset in each format


def main_dbf() -> bytes:
    junk = dict(MAIN_ROWS[0], USRTRXNO="999999999")  # a deleted record the reader must leave out
    return write_dbf(MAIN_FIELDS, MAIN_ROWS, deleted=[junk])


def main_xls() -> bytes:
    grid = [["Transaction report (synthetic)"], []] + [MAIN_HEADER] + [[r[h] for h in MAIN_HEADER] for r in MAIN_ROWS]
    return write_xls([("WBR2C", grid)])


def main_xlsx() -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "WBR2C"
    ws.append(["Transaction report (synthetic)"])
    ws.append([])
    ws.append(MAIN_HEADER)
    for r in MAIN_ROWS:
        ws.append([_typed(h, r[h]) for h in MAIN_HEADER])
    notes = wb.create_sheet("Notes")  # a second sheet: read too, as its own table
    notes.append(["Field", "Meaning"])
    notes.append(["UNITS", "Units allotted or redeemed"])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _delimited(delimiter: str, quote: str = '"', title: bool = False) -> str:
    def cell(text: str) -> str:
        if quote == "'":
            return f"'{text}'"
        return f'"{text}"' if delimiter in text or '"' in text else text

    lines = []
    if title:
        lines += ["CAMS-style transaction report (synthetic data)", "Period: 01-Jan-2024 to 31-Mar-2024", ""]
    lines.append(delimiter.join(cell(h) for h in MAIN_HEADER))
    lines += [delimiter.join(cell(r[h]) for h in MAIN_HEADER) for r in MAIN_ROWS]
    return "\r\n".join(lines) + "\r\n"


def main_csv() -> bytes:  # comma, UTF-8 with a BOM, two title lines and a blank one above the header
    return _delimited(",", title=True).encode("utf-8-sig")


def main_pipe_txt() -> bytes:  # pipe, cp1252
    return _delimited("|").encode("cp1252")


def main_tab_txt() -> bytes:  # tab, UTF-16 with a BOM
    return _delimited("\t").encode("utf-16")


def main_quoted_csv() -> bytes:  # comma, single-quoted headers and cells, cp1252
    return _delimited(",", quote="'").encode("cp1252")


def main_semicolon_csv() -> bytes:  # semicolon, cp1252
    return _delimited(";").encode("cp1252")


def main_html_xls() -> bytes:  # an ".xls" that is really a web page, as some report screens save
    cells = lambda tag, values: "".join(f"<{tag}>{v.replace('&', '&amp;')}</{tag}>" for v in values)  # noqa: E731
    rows = "".join(f"<tr>{cells('td', [r[h] for h in MAIN_HEADER])}</tr>" for r in MAIN_ROWS)
    return (f"<html><body><table><tr>{cells('th', MAIN_HEADER)}</tr>{rows}</table></body></html>").encode("utf-8")


def main_zipcrypto() -> bytes:
    return zipcrypto_zip({"WBR2C.dbf": main_dbf()}, PASSWORDS["zipcrypto"])


def main_aes() -> bytes:
    return aes_zip({"WBR2C.csv": main_csv()}, PASSWORDS["aes"])


def main_nested() -> bytes:
    inner = zipcrypto_zip({"WBR2C.xls": main_xls()}, PASSWORDS["inner"])
    return plain_zip({"__MACOSX/._inner.zip": b"\x00\x05\x16\x07", "inner.zip": inner})


def main_sfx() -> bytes:
    return sfx_exe(main_zipcrypto())


MAIN_FORMATS = {
    "WBR2C.dbf": main_dbf, "WBR2C.xls": main_xls, "WBR2C.xlsx": main_xlsx, "WBR2C.csv": main_csv,
    "WBR2C_pipe.txt": main_pipe_txt, "WBR2C_tab.txt": main_tab_txt, "WBR2C_quoted.csv": main_quoted_csv,
    "WBR2C_semicolon.csv": main_semicolon_csv, "WBR2C_web.xls": main_html_xls, "zipcrypto.zip": main_zipcrypto,
    "aes.zip": main_aes, "nested.zip": main_nested, "mailback.exe": main_sfx,
}

# --------------------------------------------------------------------------- one file per feed layout
# Headers as each layout is believed to look (see app/services/rta/detect.py for which are verified).

LAYOUTS: dict[str, list[str]] = {
    "cams_wbr2": ["USRTRXNO", "FOLIO_NO", "PRODCODE", "SCHEME_CODE", "INVNAME", "PANNO", "TRXNTYPE", "TRXNMODE",
                  "TRNSERIALNO", "TRADDATE", "UNITS", "AMOUNT", "NAV", "BROKCODE", "REINVEST_F"],
    "cams_wbr2c": MAIN_HEADER,
    "cams_wbr9": ["FOLIOCHK", "INV_NAME", "ADDRESS1", "ADDRESS2", "ADDRESS3", "CITY", "PINCODE", "PRODUCT",
                  "SCH_NAME", "REP_DATE", "CLOS_BAL", "RUPEE_BAL", "JNT_NAME1", "JNT_NAME2", "EMAIL", "HOLDING_NA",
                  "PAN_NO", "TAX_STATUS", "BROKER_COD", "BANK_NAME", "AC_NO", "INV_DOB", "MOBILE_NO", "NOM_NAME",
                  "IFSC_CODE"],
    "cams_wbr49": ["AMC_CODE", "PRODUCT", "SCHEME", "FOLIO_NO", "INV_NAME", "AUT_TRNTYP", "AUTO_TRNO", "AUTO_AMOUN",
                   "FROM_DATE", "TO_DATE", "CEASE_DATE", "PERIODICIT", "PERIOD_DAY", "REG_DATE", "SUBBROKER",
                   "TARGET_SCH", "PAN", "EUIN"],
    "cams_wbr77": ["AMC_CODE", "BROK_CODE", "FOLIO_NO", "INV_NAME", "PRODCODE", "SCHEME", "TRXNNO", "TRADDATE",
                   "AMOUNT", "BROK_TYPE", "BROK_PERC", "BROKAMT", "PROCESS_DT"],
    "kfin_txn_format1": ["INWARDNUM0", "TD_TRNO", "TD_PTRNO", "TD_ACNO", "FMCODE", "SCHPLN", "FUNDDESC", "INV_NAME",
                         "PANNO", "TD_TRDT", "TD_UNITS", "TD_AMT", "TD_NAV", "TRNMODE", "TD_PURRED", "TRFLAG",
                         "TD_TRTYPE", "TRDESC", "BROK_CODE", "DIVOPT"],
    "kfin_txn_format2": ["INWARDNO", "TD_TRNO", "TD_ACNO", "FMCODE", "SCHPLN", "TD_TRDT", "TD_UNITS", "TD_AMT",
                         "TD_NAV", "TRNMODE", "TD_TRTYPE", "PANNO", "INV_NAME", "BROK_CODE"],
    "kfin_txn_english": ["Inward Number", "Transaction Number", "Parent Transaction Number", "Folio Number",
                         "AMC Code", "Scheme Code", "Investor Name", "PAN", "Transaction Date", "Transaction Type",
                         "Transaction Purred", "Transfer Flag", "Transaction Mode", "Units", "Amount", "NAV",
                         "Broker Code"],
    "kfin_txn_detailed": ["Inward Number", "Transaction Number", "Purchase Transaction No", "Folio Number",
                          "Product Code", "Scheme Code", "Investor Name", "PAN1", "Transaction Date",
                          "Transaction Head", "Transaction Flag", "Transaction Type", "Transaction Mode", "Units",
                          "Amount", "Nav", "Agent Code", "Stamp Duty Charges"],
    "kfin_mfsd307": ["Fund", "Fund Description", "Scheme Code", "Folio Number", "Investor Name", "PAN",
                     "Transaction Number", "Transaction Date", "Transaction Description", "Units", "Amount", "NAV",
                     "Broker Code", "Sub Broker", "EUIN"],
    "kfin_master": ["Folio Number", "Investor Name", "Address 1", "Address 2", "City", "Pin Code", "PAN",
                    "Joint Holder 1", "Date of Birth", "Mobile", "Email", "Bank Name", "Bank Account Number", "IFSC",
                    "Nominee Name", "Tax Status", "Broker Code"],
    "kfin_sip": ["Product Code", "Scheme", "Folio Number", "Investor Name", "PAN", "SIP Registration Date",
                 "Start Date", "End Date", "Frequency", "Amount", "No of Installments", "Status", "SIP Type",
                 "Broker Code"],
    "kfin_aum": ["Folio Number", "Investor Name", "PAN", "Scheme Code", "Scheme Name", "ISIN", "Balance Units", "NAV",
                 "NAV Date", "AUM", "Broker Code"],
    "kfin_brokerage": ["Agent Code", "Folio Number", "Investor Name", "Scheme", "Transaction Number",
                       "Transaction Date", "Amount", "Units", "Brokerage Type", "Brokerage Rate", "Brokerage Amount",
                       "Brokerage Period", "Sub Broker", "EUIN"],
}
# Which layouts are written as DBF and XLSX rather than CSV (to cover each reader).
LAYOUT_AS_DBF = {"cams_wbr9", "kfin_txn_format1", "cams_wbr49"}
LAYOUT_AS_XLSX = {"kfin_txn_detailed", "kfin_sip"}


def layout_file(kind: str) -> tuple[str, bytes]:
    header = LAYOUTS[kind]
    rows = [{h: f"V{i}-{j}" for j, h in enumerate(header)} for i in range(2)]
    if kind in LAYOUT_AS_DBF:
        fields = [(h[:10], "C", 12, 0) for h in header]
        return f"{kind}.dbf", write_dbf(fields, [{h[:10]: v for h, v in r.items()} for r in rows])
    if kind in LAYOUT_AS_XLSX:
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.append(header)
        for r in rows:
            ws.append([r[h] for h in header])
        buf = io.BytesIO()
        wb.save(buf)
        return f"{kind}.xlsx", buf.getvalue()
    lines = [",".join(header)] + [",".join(r[h] for h in header) for r in rows]
    return f"{kind}.csv", ("\n".join(lines) + "\n").encode()


CAS_PDF = b"%PDF-1.4\n% synthetic placeholder, not a real statement\n1 0 obj << >> endobj\ntrailer << >>\n%%EOF\n"
RANDOM_CSV = b"city,temperature,humidity\nPune,31,40\nNagpur,38,22\n"


def build_all() -> dict[str, bytes]:
    files = {name: make() for name, make in MAIN_FORMATS.items()}
    for kind in LAYOUTS:
        name, data = layout_file(kind)
        files[f"layouts/{name}"] = data
    files["layouts/cas.pdf"] = CAS_PDF
    files["random.csv"] = RANDOM_CSV
    files["bomb.zip"] = zip_bomb()
    files["many.zip"] = many_entries()
    files["deep.zip"] = deep_zip()
    return files


if __name__ == "__main__":
    out = Path(sys.argv[1] if len(sys.argv) > 1 else Path(__file__).parent / "built")
    for name, data in build_all().items():
        path = out / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        print(f"{path}  {len(data):>9} bytes")
    print(f"(built {date.today().isoformat()})")
