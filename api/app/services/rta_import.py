"""Registrar (CAMS, KFintech) files: the old entry points, now a thin layer over the RTA pipeline.

The work happens in `app.services.rta.pipeline`: the file is kept in `stored_files`, read by
`rta.readers`, each table named by `rta.detect` and sent to its importer. What stays here:

- `import_file`: keep the bytes and import them at once, in this process (scripts and tests; the
  office's uploads go through the `rta.ingest_file` job instead);
- `sample_file`: a small synthetic file in the CAMS WBR2 or KFintech MFSD201 layout, built from the
  firm's own folios so it imports cleanly into the demo firm;
- `SchemeFinder` and `make_ref`, which `rta.transactions` uses to recognise rows the first
  importer saved, so they are never imported twice.

There is no mailback folder any more: a file reaches a firm only through its own upload, inbound
mail or mailback mailbox, each of which calls `pipeline.ingest_stored_file` with the firm's id.
"""

from __future__ import annotations

import csv
import hashlib
import io
import time
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..deps import Scope
from ..integrations.filestore import SIZE_CAPS, FileRejected, clean_name, save_file
from ..models import Arn, Client, RtaUpload, Scheme
from .portfolio import build_book
from .rta import pipeline

MAX_BYTES = SIZE_CAPS["rta_raw"]  # 50 MB a file
RTAS = ("CAMS", "KFINTECH")
Q2, Q4 = Decimal("0.01"), Decimal("0.0001")


def import_file(db: Session, firm_id: int, user_id: int | None, rta: str | None, filename: str | None, raw: bytes,
                source: str = "manual") -> RtaUpload:
    """Keep one file and import it now. Always leaves one committed RtaUpload, `failed` (with the
    reason in its log) when the file could not be kept or read. `rta` is ignored: which registrar
    and which report a table is comes from its columns."""
    file_source = pipeline.FILE_SOURCE.get(source, "upload")
    try:
        saved = save_file(db, firm_id=firm_id, kind="rta_raw", data=raw, original_name=filename, source=file_source,
                          created_by=user_id)
    except FileRejected as e:
        db.rollback()
        upload = RtaUpload(firm_id=firm_id, rta="?", file_type="unknown", filename=clean_name(filename, "upload")[:200],
                           source=pipeline.UPLOAD_SOURCE.get(file_source, "manual"), uploaded_by=user_id, status="failed",
                           errors=1, log=[{"row": 0, "level": "error", "message": str(e)}])
        db.add(upload)
        db.commit()
        return upload
    return pipeline.ingest_stored_file(db, firm_id, saved.file.id, file_source, user_id=user_id)


def failure_message(upload: RtaUpload) -> str:
    return next((e["message"] for e in upload.log or [] if e.get("level") == "error"), "The file could not be imported")


# ---------------------------------------------------------------- the first importer's keys

class SchemeFinder:
    """ISIN, then AMFI code, then exact name. A key that matches more than one scheme is not used."""

    def __init__(self, db: Session):
        self.db, self.cache = db, {}

    def one(self, condition) -> Scheme | None:
        found = list(self.db.scalars(select(Scheme).where(condition).limit(2)))
        return found[0] if len(found) == 1 else None

    def find(self, isin: str, amfi: str, name: str) -> Scheme | None:
        key = (isin.upper(), amfi, name.lower())
        if key not in self.cache:
            scheme = None
            if isin:
                scheme = self.one(Scheme.isin == isin.upper())
            if scheme is None and amfi.isdigit():
                scheme = self.one(Scheme.amfi_code == int(amfi))
            if scheme is None and name:
                scheme = self.one(func.lower(Scheme.name) == name.lower())
            self.cache[key] = scheme
        return self.cache[key]


def make_ref(rta: str, txn_no: str, folio_no: str, scheme: Scheme) -> str:
    """The rta_ref the first importer wrote; `rta.transactions.legacy_ref` checks against it."""
    ref = f"{rta[0]}:{txn_no}:{folio_no}:{scheme.amfi_code}"
    if len(ref) > 60:
        ref = f"{ref[:19]}:{hashlib.sha1(ref.encode()).hexdigest()}"
    return ref


# ---------------------------------------------------------------- sample files

# The registrars' own column names: CAMS WBR2 (CAMS_FORMAT1) and KFintech MFSD201 (format 1), as the
# readers' feed signatures know them, plus ISIN so the rows match AMFI schemes without a product code.
CAMS_HEADER = ["USRTRXNO", "TRNSERIALNO", "FOLIO_NO", "PRODCODE", "SCHEME_CODE", "SCHEME_NAME", "ISIN", "INVNAME",
               "PANNO", "TRADDATE", "TRXNTYPE", "TRXNMODE", "TRXN_NATUR", "UNITS", "AMOUNT", "NAV", "BROKCODE", "EMAIL",
               "MOBILE"]
KFIN_HEADER = ["INWARDNUM0", "TD_TRNO", "TD_PTRNO", "TD_FUND", "TD_ACNO", "FMCODE", "SCHPLN", "FUNDDESC", "ISIN",
               "INVNAME", "PAN1", "TD_TRDT", "TD_PURRED", "TD_TRTYPE", "TRNMODE", "TRDESC", "TD_UNITS", "TD_AMT",
               "TD_NAV", "TD_AGENT", "EMAIL", "MOBILE"]
KINDS = [("P", "NEW", "Purchase"), ("SIN", "SIN", "Systematic Investment"), ("P", "ADD", "Additional Purchase"),
         ("R", "RED", "Redemption")]


def business_day(d: date) -> date:
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d


def sample_file(db: Session, firm_id: int, rta: str, rows: int = 8) -> tuple[str, str]:
    """A small SYNTHETIC file in the registrar's layout (CAMS WBR2 or KFintech MFSD201), built from the
    firm's own folios and schemes with new transaction numbers and recent dates, so uploading it imports
    cleanly. The transactions are invented."""
    rta = "CAMS" if rta.upper() == "CAMS" else "KFINTECH"
    book = build_book(db, Scope(firm_id, None, None))
    holdings = sorted((h for h in book.open if book.schemes[h.scheme_id].nav and book.schemes[h.scheme_id].isin),
                      key=lambda h: (h.client_id, h.folio_id, h.scheme_id))
    holdings = holdings[(0 if rta == "CAMS" else 1)::2][:rows]
    clients = {c.id: c for c in db.scalars(select(Client).where(Client.id.in_({h.client_id for h in holdings})))} if holdings else {}
    arns = dict(db.execute(select(Arn.id, Arn.code).where(Arn.firm_id == firm_id)).all())
    primary = db.scalar(select(Arn.code).where(Arn.firm_id == firm_id).order_by(Arn.is_primary.desc(), Arn.id).limit(1)) or ""
    today, serial = date.today(), int(time.time() * 1000) % 10**12
    amounts = [Decimal(5000), Decimal(2500), Decimal(10000), Decimal(3000)]

    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(CAMS_HEADER if rta == "CAMS" else KFIN_HEADER)
    for i, h in enumerate(holdings):
        scheme, folio, client = book.schemes[h.scheme_id], book.folios[h.folio_id], clients[h.client_id]
        nav = scheme.nav.quantize(Q4)
        cams_type, kfin_type, description = KINDS[i % len(KINDS)]
        if cams_type == "R":
            units = (h.units / 100).quantize(Q4, ROUND_HALF_UP) or Q4
            amount = (units * nav).quantize(Q2, ROUND_HALF_UP)
        else:
            amount = amounts[i % len(amounts)]
            units = (amount / nav).quantize(Q4, ROUND_HALF_UP)
        when = business_day(today - timedelta(days=1 + i % 5))
        broker = arns.get(folio.arn_id) or primary
        number = f"{serial}{i:03d}"
        if rta == "CAMS":
            writer.writerow([
                f"9{number}", number, folio.folio_no, "", "", scheme.name, scheme.isin, client.name, client.pan or "",
                when.strftime("%d-%b-%Y").upper(), cams_type, "N", description, f"{units:.4f}", f"{amount:.2f}", f"{nav:.4f}",
                broker, client.email or "", client.mobile or "",
            ])
        else:
            writer.writerow([
                f"K{number}", number, "", "", folio.folio_no, "", "", scheme.name, scheme.isin, client.name, client.pan or "",
                when.isoformat(), "R" if cams_type == "R" else "P", kfin_type, "N", description, f"{units:.4f}",
                f"{amount:.2f}", f"{nav:.4f}", broker, client.email or "", client.mobile or "",
            ])
    name = f"{'WBR2' if rta == 'CAMS' else 'MFSD201'}_SYNTHETIC_sample_{today:%Y%m%d}.csv"
    return name, buffer.getvalue()


__all__ = ["MAX_BYTES", "RTAS", "SchemeFinder", "failure_message", "import_file", "make_ref", "sample_file"]
