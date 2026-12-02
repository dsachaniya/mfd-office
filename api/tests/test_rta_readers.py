"""RTA file readers and feed detection (app/services/rta). No database: every file is synthetic and
built in memory by tests/fixtures/rta_files/make_fixtures.py."""

from __future__ import annotations

import importlib.util
import io
import logging
import tempfile
import time
import traceback
import zipfile
from datetime import date, datetime
from pathlib import Path

import pytest

from app.services.rta import (
    Corrupt,
    Limits,
    RawTable,
    Skipped,
    TooLarge,
    Unsupported,
    Upload,
    WrongPassword,
    detect_feed,
    open_upload,
)
from app.services.rta import readers

_spec = importlib.util.spec_from_file_location(
    "rta_make_fixtures", Path(__file__).parent / "fixtures" / "rta_files" / "make_fixtures.py"
)
mf = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mf)

ALL_PASSWORDS = {"old": "not-it", "cams": mf.PASSWORDS["zipcrypto"], "kfin": mf.PASSWORDS["aes"],
                 "inner": mf.PASSWORDS["inner"]}


@pytest.fixture
def tmp_root(tmp_path, monkeypatch):
    """Point tempfile at an empty folder we can inspect afterwards."""
    root = tmp_path / "tmp"
    root.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(root))
    return root


# --------------------------------------------------------------------------- same rows from every format


@pytest.mark.parametrize("name", list(mf.MAIN_FORMATS))
def test_every_format_gives_the_same_rows(name, tmp_root):
    tables = open_upload(mf.MAIN_FORMATS[name](), name, ALL_PASSWORDS)
    table = tables[0]
    assert table.header == mf.MAIN_HEADER
    assert table.rows == mf.MAIN_ROWS
    match = detect_feed(table)
    assert (match.kind, match.rta, match.category) == ("cams_wbr2c", "CAMS", "transactions")
    assert list(tmp_root.iterdir()) == []  # the per-call temp dir is gone


def test_formats_and_encodings_are_reported():
    def first(name, passwords=None):
        return open_upload(mf.MAIN_FORMATS[name](), name, passwords)[0]

    assert (first("WBR2C.dbf").format, first("WBR2C.dbf").encoding) == ("dbf", "cp1252")
    assert first("WBR2C_tab.txt").encoding == "utf-16"
    assert first("WBR2C.csv").encoding == "utf-8-sig"
    assert first("WBR2C_pipe.txt").encoding == "cp1252"
    assert first("WBR2C_web.xls").format == "html"
    xls = first("WBR2C.xls")
    assert (xls.format, xls.sheet) == ("xls", "WBR2C")
    nested = first("nested.zip", ALL_PASSWORDS)
    assert nested.source_name == "nested.zip/inner.zip/WBR2C.xls"  # the __MACOSX entry is skipped


def test_xlsx_reads_every_sheet():
    tables = open_upload(mf.main_xlsx(), "WBR2C.xlsx")
    assert [t.sheet for t in tables] == ["WBR2C", "Notes"]
    assert tables[1].header == ["Field", "Meaning"]
    assert detect_feed(tables[1]).kind == "unknown"


# --------------------------------------------------------------------------- passwords


def test_reports_which_password_worked():
    assert open_upload(mf.main_zipcrypto(), "a.zip", ["nope", "also-no", mf.PASSWORDS["zipcrypto"]])[0].password_used == 2
    assert open_upload(mf.main_aes(), "b.zip", ALL_PASSWORDS)[0].password_used == "kfin"
    assert open_upload(mf.main_nested(), "c.zip", ALL_PASSWORDS)[0].password_used == "inner"
    assert open_upload(mf.main_csv(), "plain.csv", ALL_PASSWORDS)[0].password_used is None


def test_zipcrypto_uses_zipfile_and_aes_uses_pyzipper(monkeypatch):
    calls = []
    real = readers.pyzipper.AESZipFile

    def spy(*args, **kwargs):
        calls.append(1)
        return real(*args, **kwargs)

    zipcrypto, aes = mf.main_zipcrypto(), mf.main_aes()  # built before the spy goes in
    monkeypatch.setattr(readers.pyzipper, "AESZipFile", spy)
    open_upload(zipcrypto, "zc.zip", ALL_PASSWORDS)
    assert calls == []
    open_upload(aes, "aes.zip", ALL_PASSWORDS)
    assert calls == [1]


@pytest.mark.parametrize("make", [mf.main_zipcrypto, mf.main_aes, mf.main_nested, mf.main_sfx])
def test_wrong_password_does_not_leak_what_was_tried(make, caplog, tmp_root):
    tried = ["Secret-Alpha-1", "Secret-Beta-22", "ABCDE1234F"]
    caplog.set_level(logging.DEBUG)
    with pytest.raises(WrongPassword) as info:
        open_upload(make(), "mailback.zip", tried)
    exc = info.value
    text = " ".join([str(exc), repr(exc), repr(exc.args), "".join(traceback.format_exception(exc)), caplog.text])
    for pw in tried:
        assert pw not in text
    assert "none of the 3 saved passwords" in str(exc)
    assert exc.__cause__ is None and (exc.__context__ is None or exc.__suppress_context__)
    assert list(tmp_root.iterdir()) == []


def test_no_saved_password():
    with pytest.raises(WrongPassword, match="no password is saved"):
        open_upload(mf.main_aes(), "aes.zip")


# --------------------------------------------------------------------------- zip bombs and limits


def test_zip_bomb_is_refused_quickly():
    bomb = mf.zip_bomb()
    assert len(bomb) < 200_000
    started = time.monotonic()
    with pytest.raises(TooLarge, match="packed too tightly"):
        open_upload(bomb, "bomb.zip")
    assert time.monotonic() - started < 2


def test_total_size_is_capped_while_unpacking():
    # Ratio check off: the running total must still stop the read before it finishes.
    limits = Limits(max_total_bytes=8 * 1024 * 1024, max_ratio=10**9)
    with pytest.raises(TooLarge, match="unpacks to more than 8 MB"):
        open_upload(mf.zip_bomb(), "bomb.zip", limits=limits)


def test_declared_size_over_the_total_is_refused_before_reading(monkeypatch):
    with pytest.raises(TooLarge):
        open_upload(mf.zip_bomb(16 * 1024 * 1024), "bomb.zip", limits=Limits(max_total_bytes=4 * 1024 * 1024))


def test_too_many_entries_and_too_deep():
    with pytest.raises(TooLarge, match="more than 200 files"):
        open_upload(mf.many_entries(201), "many.zip")
    assert len(open_upload(mf.many_entries(5), "few.zip")) == 5
    with pytest.raises(TooLarge, match="nested more than 3 deep"):
        open_upload(mf.deep_zip(5), "deep.zip")
    assert open_upload(mf.deep_zip(3), "ok.zip")[0].rows == mf.MAIN_ROWS


def test_upload_itself_too_large():
    with pytest.raises(TooLarge):
        open_upload(b"A,B\n" * 100, "big.csv", limits=Limits(max_total_bytes=100))


# --------------------------------------------------------------------------- self-extracting .exe


def test_exe_is_searched_for_its_zip():
    exe = mf.main_sfx()
    with pytest.raises(zipfile.BadZipFile):  # the trailing block hides the end record from zipfile
        zipfile.ZipFile(io.BytesIO(exe))
    table = open_upload(exe, "MAILBACK.EXE", ALL_PASSWORDS)[0]
    assert table.rows == mf.MAIN_ROWS
    with pytest.raises(Unsupported, match="is a program"):
        open_upload(b"MZ" + b"\x00" * 500, "setup.exe")


# --------------------------------------------------------------------------- detection


@pytest.mark.parametrize("kind", list(mf.LAYOUTS))
def test_detect_labels_every_layout(kind):
    name, data = mf.layout_file(kind)
    table = open_upload(data, name)[0]
    match = detect_feed(table)
    assert match.kind == kind
    assert match.missing_columns == []
    assert 0.7 <= match.confidence <= 1.0


def test_detect_cas_pdf_by_magic_bytes():
    table = open_upload(mf.CAS_PDF, "statement.bin")[0]  # the name does not matter
    assert table.format == "pdf" and table.content == mf.CAS_PDF and table.header == []
    assert detect_feed(table).kind == "cas_pdf"


def test_detect_unknown_lists_missing_columns():
    table = open_upload(mf.RANDOM_CSV, "random.csv")[0]
    assert table.header == ["city", "temperature", "humidity"]
    match = detect_feed(table)
    assert match.kind == "unknown" and match.confidence == 0.0
    assert match.missing_columns and match.closest


def test_detect_near_miss_names_the_missing_column():
    header = [h for h in mf.MAIN_HEADER if h != "TRADDATE"]
    match = detect_feed(RawTable("x.csv", header, []))
    assert (match.kind, match.closest, match.missing_columns) == ("unknown", "cams_wbr2c", ["TRADDATE"])


def test_detect_works_on_a_plain_object_and_ignores_case_and_spacing():
    class Plain:
        header = ["inward number", "FOLIO NUMBER", "units ", "Nav"]
        rows: list = []

    assert detect_feed(Plain()).kind == "kfin_txn_english"


def test_detect_dbf_truncated_names():
    header = ["INWARDNUM0", "TD_TRNO", "TD_ACNO", "FMCODE", "TD_UNITS", "TD_AMT", "TRNMODE", "TD_PURRED"]
    assert detect_feed(RawTable("t.dbf", header, [])).kind == "kfin_txn_format1"
    header = ["FOLIO_NO", "PRODUCT", "AUT_TRNTYP", "AUTO_TRNO", "AUTO_AMOUN", "FROM_DATE", "TO_DATE"]
    assert detect_feed(RawTable("t.dbf", header, [])).kind == "cams_wbr49"


# --------------------------------------------------------------------------- temp files


def test_temp_dir_is_per_call_and_always_removed(tmp_root, monkeypatch):
    made = []
    real = tempfile.mkdtemp

    def spy(*args, **kwargs):
        path = real(*args, **kwargs)
        made.append(path)
        return path

    monkeypatch.setattr(readers.tempfile, "mkdtemp", spy)
    open_upload(mf.main_dbf(), "a.dbf")
    open_upload(mf.main_zipcrypto(), "b.zip", ALL_PASSWORDS)
    open_upload(mf.main_csv(), "c.csv")  # no DBF: no temp dir at all
    bad_field = bytearray(mf.main_dbf())
    bad_field[32 + 11] = ord("Z")  # an unknown DBF field type
    with pytest.raises(Unsupported):
        open_upload(bytes(bad_field), "bad.dbf")
    two_dbfs = mf.plain_zip({"a.dbf": mf.main_dbf(), "b.dbf": mf.main_dbf()})
    assert len(open_upload(two_dbfs, "two.zip")) == 2
    assert len(made) == 4
    assert all(Path(p).parent == tmp_root for p in made)
    assert list(tmp_root.iterdir()) == []


# --------------------------------------------------------------------------- typed errors and odd files


def test_typed_errors():
    with pytest.raises(Corrupt, match="empty"):
        open_upload(b"", "empty.csv")
    with pytest.raises(Corrupt, match="damaged zip"):
        open_upload(mf.main_aes()[:200], "cut.zip")
    with pytest.raises(Corrupt, match="damaged Excel"):
        open_upload(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 600, "bad.xls")
    with pytest.raises(Unsupported, match="RAR"):
        open_upload(b"Rar!\x1a\x07\x00" + b"\x00" * 50, "x.rar")
    with pytest.raises(Unsupported):
        open_upload(bytes(range(256)) * 4, "blob.bin")
    with pytest.raises(Unsupported, match="separated"):
        open_upload(b"just one line of words\nand another\n", "note.txt")


def test_unreadable_entries_in_a_zip_are_skipped_and_reported():
    mixed = mf.plain_zip({"readme.bin": bytes(range(256)) * 4, "WBR2C.csv": mf.main_csv()})
    tables = open_upload(mixed, "mixed.zip")
    assert isinstance(tables, Upload) and isinstance(tables, list)
    assert [t.source_name for t in tables] == ["mixed.zip/WBR2C.csv"]
    assert [(s.source_name, s.error) for s in tables.skipped] == [("mixed.zip/readme.bin", "Unsupported")]
    assert "not a file type we read" in tables.skipped[0].reason
    assert open_upload(mf.main_csv(), "plain.csv").skipped == []
    with pytest.raises(Unsupported, match="holds no file we can read"):
        open_upload(mf.plain_zip({"readme.bin": bytes(range(256)) * 4}), "junk.zip")


def test_empty_or_damaged_member_does_not_sink_the_zip():
    bad_field = bytearray(mf.main_dbf())
    bad_field[32 + 11] = ord("Z")  # a DBF field type dbfread rejects
    one_col = b"just one line of words\nand another\n"
    data = mf.plain_zip({"empty.txt": b"", "blank.csv": b"  \r\n", "WBR2C.csv": mf.main_csv(),
                         "bad.dbf": bytes(bad_field), "note.txt": one_col,
                         "broken.xlsx": mf.main_xlsx()[:300] + b"\x00" * 50})
    tables = open_upload(data, "e.zip")
    assert [t.source_name for t in tables] == ["e.zip/WBR2C.csv"]
    assert tables[0].rows == mf.MAIN_ROWS
    skipped = {s.source_name: s for s in tables.skipped}
    assert set(skipped) == {"e.zip/empty.txt", "e.zip/blank.csv", "e.zip/bad.dbf", "e.zip/note.txt",
                            "e.zip/broken.xlsx"}
    assert skipped["e.zip/empty.txt"] == Skipped("e.zip/empty.txt", "e.zip/empty.txt is empty", "Corrupt")
    # Nothing readable at all: the upload fails, as Corrupt when every member was damaged or empty.
    with pytest.raises(Corrupt, match="holds no file we can read"):
        open_upload(mf.plain_zip({"empty.txt": b""}), "only-empty.zip")
    # At the top level an empty file still raises.
    with pytest.raises(Corrupt, match="is empty"):
        open_upload(b"  \n", "empty.csv")


def test_skipped_members_of_a_nested_zip_are_reported():
    inner = mf.plain_zip({"empty.txt": b""})
    tables = open_upload(mf.plain_zip({"inner.zip": inner, "WBR2C.csv": mf.main_csv()}), "outer.zip")
    assert [t.source_name for t in tables] == ["outer.zip/WBR2C.csv"]
    assert [s.source_name for s in tables.skipped] == ["outer.zip/inner.zip/empty.txt"]


def test_dbf_falls_back_to_latin1_and_skips_deleted_records():
    fields = [("NAME", "C", 10, 0), ("AMT", "N", 8, 2)]
    data = bytearray(mf.write_dbf(fields, [{"NAME": "AB", "AMT": "1.5"}]))
    at = data.index(b"AB")
    data[at + 1] = 0x81  # undefined in cp1252
    table = open_upload(bytes(data), "x.dbf")[0]
    assert table.encoding == "latin-1" and table.rows == [{"NAME": "A\x81", "AMT": "1.5"}]
    assert "999999999" not in str(open_upload(mf.main_dbf(), "m.dbf")[0].rows)


def test_header_found_anywhere_in_the_first_20_rows():
    body = "\n".join(["Report title"] * 15 + ["", "FOLIO_NO,INV_NAME,AMOUNT", "1/1,A,10", "2/2,B,20"])
    table = open_upload(body.encode(), "t.csv")[0]
    assert table.header == ["FOLIO_NO", "INV_NAME", "AMOUNT"] and len(table.rows) == 2


def test_utf16_without_bom_duplicate_and_unnamed_columns():
    text = "A\tA\tB\n1\t2\t3\t4\n"
    table = open_upload(text.encode("utf-16-le"), "t.txt")[0]
    assert table.encoding == "utf-16-le"
    assert table.header == ["A", "A_2", "B", "COLUMN_4"]
    assert table.rows == [{"A": "1", "A_2": "2", "B": "3", "COLUMN_4": "4"}]


def test_cell_text():
    assert readers.cell_text(12345678.91) == "12345678.91"
    assert readers.cell_text(25000000.37) == "25000000.37"
    assert readers.cell_text(1234567.891) == "1234567.891"
    assert readers.cell_text(-98765432.1) == "-98765432.1"
    assert readers.cell_text(1e-7) == "0.0000001"
    assert readers.cell_text(1.5e20) == "150000000000000000000"
    assert readers.cell_text(1234.5) == "1234.5"
    assert readers.cell_text(5000.0) == "5000"
    assert readers.cell_text(0.1 + 0.2) == "0.3"
    assert readers.cell_text(-0.0) == "0"
    assert readers.cell_text(datetime(2024, 1, 5)) == "2024-01-05"
    assert readers.cell_text(datetime(2024, 1, 5, 9, 30)) == "2024-01-05 09:30:00"
    assert readers.cell_text(date(2024, 1, 5)) == "2024-01-05"
    assert readers.cell_text(True) == "TRUE"
    assert readers.cell_text(None) == ""
    assert readers.cell_text("  x ") == "x"


# --------------------------------------------------------------------------- stray quotes and single quotes


@pytest.mark.parametrize("tail", [5, 20_000])
def test_a_stray_double_quote_spoils_only_its_own_line(tail):
    good = "".join(f"{i},NAME {i:06},{i}\r\n" for i in range(tail))
    body = 'FOLIO_NO,INV_NAME,AMOUNT\r\n1,"OPEN QUOTE NAME,10\r\n2,12" ROAD,20\r\n' + good
    assert len(body) > 128 * 1024 or tail == 5
    table = open_upload(body.encode(), "t.csv")[0]
    assert len(table.rows) == tail + 2
    assert table.rows[0] == {"FOLIO_NO": "1", "INV_NAME": '"OPEN QUOTE NAME', "AMOUNT": "10"}
    assert table.rows[1] == {"FOLIO_NO": "2", "INV_NAME": '12" ROAD', "AMOUNT": "20"}
    assert table.rows[-1] == {"FOLIO_NO": str(tail - 1), "INV_NAME": f"NAME {tail - 1:06}", "AMOUNT": str(tail - 1)}
    assert table.header == ["FOLIO_NO", "INV_NAME", "AMOUNT"]


def test_quoted_cells_still_keep_their_delimiters():
    body = 'FOLIO_NO,SCHEME,AMOUNT\n1,"Demo, Liquid Fund",10\n2,"Say ""hi""",20\n'
    rows = open_upload(body.encode(), "t.csv")[0].rows
    assert [r["SCHEME"] for r in rows] == ["Demo, Liquid Fund", 'Say "hi"']


def test_an_overlong_cell_is_a_typed_error():
    body = 'FOLIO_NO,INV_NAME\n1,"' + "x" * 200_000 + '"\n'
    with pytest.raises(Corrupt, match="cannot be read"):
        open_upload(body.encode(), "t.csv")


def test_single_quotes_with_a_title_line_and_apostrophes_in_names():
    body = "\r\n".join([
        "Transaction report (synthetic data)",
        "'FOLIO_NO','INV_NAME','SCHEME','AMOUNT'",
        "'1','RENE DEMO','Demo, Liquid Fund','10'",
        "'2','D'SOUZA','Demo Fund','20'",
        "'3','O'BRIEN, JOHN','Demo Fund','30'",
        "'4', 'D'COSTA' , 'X','40'",
        "'5','','Demo Fund',50",
    ]) + "\r\n"
    table = open_upload(body.encode(), "q.csv")[0]
    assert table.header == ["FOLIO_NO", "INV_NAME", "SCHEME", "AMOUNT"]
    assert table.rows == [
        {"FOLIO_NO": "1", "INV_NAME": "RENE DEMO", "SCHEME": "Demo, Liquid Fund", "AMOUNT": "10"},
        {"FOLIO_NO": "2", "INV_NAME": "D'SOUZA", "SCHEME": "Demo Fund", "AMOUNT": "20"},
        {"FOLIO_NO": "3", "INV_NAME": "O'BRIEN, JOHN", "SCHEME": "Demo Fund", "AMOUNT": "30"},
        {"FOLIO_NO": "4", "INV_NAME": "D'COSTA", "SCHEME": "X", "AMOUNT": "40"},
        {"FOLIO_NO": "5", "INV_NAME": "", "SCHEME": "Demo Fund", "AMOUNT": "50"},
    ]


def test_single_quoted_header_with_plain_rows():
    body = "'FOLIO_NO'|'INV_NAME'|'AMOUNT'\n1|O'BRIEN, JOHN|10\n"
    assert open_upload(body.encode(), "q.txt")[0].rows == [
        {"FOLIO_NO": "1", "INV_NAME": "O'BRIEN, JOHN", "AMOUNT": "10"}]


def test_apostrophes_in_a_double_quote_file_are_left_alone():
    body = "FOLIO_NO,INV_NAME,AMOUNT\n1,D'SOUZA,10\n2,'QUOTED',20\n"
    rows = open_upload(body.encode(), "t.csv")[0].rows
    assert [r["INV_NAME"] for r in rows] == ["D'SOUZA", "QUOTED"]


# --------------------------------------------------------------------------- spreadsheet shapes and sizes


def test_xlsx_with_a_wrong_dimension_keeps_every_column():
    for ref in ("A1:A1", "A1", "A1:B2"):
        tables = open_upload(mf.with_dimension(mf.main_xlsx(), ref), "dim.xlsx")
        assert tables[0].header == mf.MAIN_HEADER and tables[0].rows == mf.MAIN_ROWS


@pytest.mark.parametrize("far", [(200_000, 200), (1_048_576, 16_384)])
def test_sparse_xlsx_is_quick_and_small(far):
    data = mf.sparse_xlsx(*far)
    assert len(data) < 10_000
    started = time.monotonic()
    table = open_upload(data, "sparse.xlsx")[0]
    assert time.monotonic() - started < 1
    assert table.header[:2] == ["FOLIO_NO", "AMOUNT"]
    assert table.rows[0]["FOLIO_NO"] == "1/1" and table.rows[0]["AMOUNT"] == "10"
    # The blank rows between are not kept; a cell past column 1024 is ignored, so its row is blank.
    assert len(table.rows) == (2 if far[1] <= Limits().max_columns else 1)
    assert len(table.header) <= Limits().max_columns


def test_sparse_xls_is_quick():
    grid = [["FOLIO_NO", "AMOUNT"], ["1/1", "10"]] + [[] for _ in range(60_000)] + [[""] * 250 + ["x"]]
    data = mf.write_xls([("S", grid)])
    started = time.monotonic()
    table = open_upload(data, "sparse.xls")[0]
    assert time.monotonic() - started < 1
    assert table.rows[0] == {"FOLIO_NO": "1/1", "AMOUNT": "10", **{h: "" for h in table.header[2:]}}
    assert len(table.rows) == 2


def test_cell_budget_stops_a_sheet_of_far_out_cells():
    rows = [[None] * 999 + ["x"] for _ in range(300)]  # 300 short rows of XML, 300,000 cells
    data = mf.xlsx_bytes([["FOLIO_NO", "AMOUNT"]] + rows)
    with pytest.raises(TooLarge, match="cells"):
        open_upload(data, "wide.xlsx", limits=Limits(max_cells=100_000))
    assert len(open_upload(data, "wide.xlsx")[0].rows) == 300


@pytest.fixture(scope="module")
def big_xlsx():
    return mf.big_xlsx(20_000)  # about 0.7 MB packed, 3.3 MB unpacked


def test_xlsx_parts_count_toward_the_total(big_xlsx):
    limits = Limits(max_total_bytes=8 * 1024 * 1024)
    assert len(open_upload(big_xlsx, "one.xlsx", limits=limits)[0].rows) == 20_000
    four = mf.plain_zip({f"part{i}.xlsx": big_xlsx for i in range(4)})
    assert len(four) < 4 * 1024 * 1024
    with pytest.raises(TooLarge, match="unpacks to more than 8 MB"):
        open_upload(four, "four.zip", limits=limits)
    with pytest.raises(TooLarge):  # a lone workbook bigger than the total
        open_upload(big_xlsx, "one.xlsx", limits=Limits(max_total_bytes=2 * 1024 * 1024))
