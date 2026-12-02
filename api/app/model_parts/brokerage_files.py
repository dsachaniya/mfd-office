"""Brokerage files from the registrars (CAMS WBR77, KFintech MFSD205 / 206 / 207 / 208).

- `brokerage_batches`: one uploaded (or RTA-routed) file, the `brokerage.ingest` job that read it,
  its totals and, while a table in it has a layout the firm has not mapped yet, the mapping requests.
- `brokerage_lines`: every brokerage line read, one row per line, deduplicated per firm by
  `dedupe_key`. Columns the mapping did not use are kept in `raw`.
- `brokerage_line_batches`: which batches brought each line (a re-upload, an overlapping
  statement, the paid report for a line first seen unpaid), so deleting one batch keeps the lines
  another still holds.
- `brokerage_layout_profiles`: a firm's column mapping for one registrar layout, saved the first
  time a file of that layout comes in and used for every later file whose columns fit it.

The monthly `brokerage` table the business pages read is rebuilt from the lines for every month a
batch touches (app/services/rta/brokerage.py, `rollup`).
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    JSON, CheckConstraint, Date, DateTime, ForeignKey, Index, Integer, Numeric, String, UniqueConstraint, func,
)
from sqlalchemy.orm import Mapped, mapped_column

from ..db import Base

Money = Numeric(18, 2)

BATCH_STATUSES = ("queued", "processing", "needs_mapping", "processed", "partial", "failed")
LINE_TYPES = ("upfront", "trail", "incentive", "clawback")
LINE_STATUSES = ("paid", "unpaid", "forfeited")
BATCH_SOURCES = ("upload", "rta")


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


class BrokerageBatch(Base):
    __tablename__ = "brokerage_batches"
    __table_args__ = (
        CheckConstraint(_in("status", BATCH_STATUSES), name="ck_brokerage_batches_status"),
        CheckConstraint(_in("source", BATCH_SOURCES), name="ck_brokerage_batches_source"),
        Index("ix_brokerage_batches_firm_created", "firm_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), index=True)
    stored_file_id: Mapped[int | None] = mapped_column(ForeignKey("stored_files.id", ondelete="SET NULL"), index=True)
    # set when the RTA import found the brokerage table and sent it here
    rta_upload_id: Mapped[int | None] = mapped_column(ForeignKey("rta_uploads.id", ondelete="SET NULL"), index=True)
    job_id: Mapped[int | None] = mapped_column(ForeignKey("jobs.id", ondelete="SET NULL"))
    source: Mapped[str] = mapped_column(String(8), default="upload")  # upload | rta
    filename: Mapped[str] = mapped_column(String(255))
    rta: Mapped[str | None] = mapped_column(String(10))  # CAMS | KFINTECH, once read
    layout: Mapped[str | None] = mapped_column(String(20))  # WBR77 | MFSD205 … | OTHER | mixed
    status: Mapped[str] = mapped_column(String(16), default="queued")
    total_rows: Mapped[int] = mapped_column(Integer, default=0)
    imported: Mapped[int] = mapped_column(Integer, default=0)
    updated: Mapped[int] = mapped_column(Integer, default=0)  # unpaid lines now reported paid
    duplicates: Mapped[int] = mapped_column(Integer, default=0)
    set_aside: Mapped[int] = mapped_column(Integer, default=0)  # under a broker code that is not the firm's
    unmatched: Mapped[int] = mapped_column(Integer, default=0)  # lines whose scheme was not found
    not_counted: Mapped[int] = mapped_column(Integer, default=0)  # lines with no AMC, left out of the monthly figures
    errors: Mapped[int] = mapped_column(Integer, default=0)
    gross: Mapped[Decimal] = mapped_column(Money, default=0)
    tds: Mapped[Decimal] = mapped_column(Money, default=0)
    gst: Mapped[Decimal] = mapped_column(Money, default=0)
    net: Mapped[Decimal] = mapped_column(Money, default=0)
    period_from: Mapped[date | None] = mapped_column(Date)
    period_to: Mapped[date | None] = mapped_column(Date)
    months: Mapped[list | None] = mapped_column(JSON)  # ["2025-04-01", …] the months its lines fall in
    # while status is needs_mapping: [{table, source, sheet, header, sample, rta, layout, suggested}]
    pending: Mapped[list | None] = mapped_column(JSON)
    # {"tables": [...], "log": [...], "unmatched": [...], "error": "..."}
    result: Mapped[dict | None] = mapped_column(JSON)
    uploaded_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class BrokerageLine(Base):
    __tablename__ = "brokerage_lines"
    __table_args__ = (
        UniqueConstraint("firm_id", "dedupe_key", name="uq_brokerage_lines_firm_key"),
        CheckConstraint(_in("type", LINE_TYPES), name="ck_brokerage_lines_type"),
        CheckConstraint(_in("status", LINE_STATUSES), name="ck_brokerage_lines_status"),
        Index("ix_brokerage_lines_firm_month", "firm_id", "month"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), index=True)
    batch_id: Mapped[int] = mapped_column(ForeignKey("brokerage_batches.id", ondelete="CASCADE"), index=True)
    rta: Mapped[str] = mapped_column(String(10))
    layout: Mapped[str | None] = mapped_column(String(20))
    arn: Mapped[str | None] = mapped_column(String(30))  # as written in the file
    arn_id: Mapped[int | None] = mapped_column(ForeignKey("arns.id", ondelete="SET NULL"), index=True)
    sub_broker: Mapped[str | None] = mapped_column(String(30))
    euin: Mapped[str | None] = mapped_column(String(20))
    amc: Mapped[str | None] = mapped_column(String(160))  # the registrar's AMC code or name
    amc_id: Mapped[int | None] = mapped_column(ForeignKey("amcs.id", ondelete="SET NULL"), index=True)
    scheme_code: Mapped[str | None] = mapped_column(String(30))
    scheme_name: Mapped[str | None] = mapped_column(String(300))
    isin: Mapped[str | None] = mapped_column(String(12))
    scheme_id: Mapped[int | None] = mapped_column(ForeignKey("schemes.id", ondelete="SET NULL"), index=True)
    folio: Mapped[str | None] = mapped_column(String(30))
    investor_name: Mapped[str | None] = mapped_column(String(160))
    client_id: Mapped[int | None] = mapped_column(ForeignKey("clients.id", ondelete="SET NULL"), index=True)
    txn_no: Mapped[str | None] = mapped_column(String(40))
    txn_date: Mapped[date | None] = mapped_column(Date)
    txn_amount: Mapped[Decimal | None] = mapped_column(Money)
    type: Mapped[str] = mapped_column(String(10))  # upfront | trail | incentive | clawback
    raw_type: Mapped[str | None] = mapped_column(String(60))
    rate: Mapped[Decimal | None] = mapped_column(Numeric(10, 4))
    aum: Mapped[Decimal | None] = mapped_column(Money)
    gross: Mapped[Decimal] = mapped_column(Money)  # a clawback is negative
    tds: Mapped[Decimal] = mapped_column(Money, default=0)
    gst: Mapped[Decimal] = mapped_column(Money, default=0)
    net: Mapped[Decimal] = mapped_column(Money)
    month: Mapped[date] = mapped_column(Date)  # first of the month the brokerage is for
    period_from: Mapped[date | None] = mapped_column(Date)
    period_to: Mapped[date | None] = mapped_column(Date)
    paid_on: Mapped[date | None] = mapped_column(Date)
    payment_ref: Mapped[str | None] = mapped_column(String(60))
    status: Mapped[str] = mapped_column(String(10), default="paid")  # paid | unpaid | forfeited
    dedupe_key: Mapped[str] = mapped_column(String(64))
    row_number: Mapped[int | None] = mapped_column(Integer)
    raw: Mapped[dict | None] = mapped_column(JSON)  # the file's columns the mapping did not use
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class BrokerageLineBatch(Base):
    """Every batch that brought a line: the one that owns it (`brokerage_lines.batch_id`) and each
    later one in which it came back as a duplicate or was reported paid. Deleting a batch keeps a
    line another batch still holds and hands it to that batch."""

    __tablename__ = "brokerage_line_batches"

    line_id: Mapped[int] = mapped_column(ForeignKey("brokerage_lines.id", ondelete="CASCADE"), primary_key=True)
    batch_id: Mapped[int] = mapped_column(ForeignKey("brokerage_batches.id", ondelete="CASCADE"), primary_key=True,
                                          index=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), index=True)


class BrokerageLayoutProfile(Base):
    __tablename__ = "brokerage_layout_profiles"
    __table_args__ = (UniqueConstraint("firm_id", "rta", "layout", "header_key", name="uq_brokerage_profiles_header"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), index=True)
    rta: Mapped[str] = mapped_column(String(10))
    layout: Mapped[str] = mapped_column(String(20))
    header_key: Mapped[str] = mapped_column(String(64))  # sha256 of the sorted, normalised header
    columns: Mapped[list] = mapped_column(JSON)  # the header the mapping was made on
    mapping: Mapped[dict] = mapped_column(JSON)  # {field: column name as in the file}
    created_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
