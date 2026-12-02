"""Data lifecycle (package P23): data-principal requests and data exports.

- `data_requests`: what an investor (or the office on an investor's behalf) asks of the firm about
  their personal data under the DPDP Act: a copy (access), a fix (correction), erasure, or a
  grievance. Each has a status and a due date (`due_at`, 90 days after it was made by default,
  DATA_REQUEST_DUE_DAYS); the office works them from a queue that flags overdue ones.
- `data_exports`: one ZIP of a firm's data (scope "firm") or of one investor's own scope
  ("client"), made by the `data.export` job, kept as a `stored_files` row of kind "export" for 24
  hours (DATA_EXPORT_LINK_HOURS) and then purged by the `data.retention` job.

- `erased_subjects`: the firm's list of erased investors, kept as one-way codes (HMAC, app.crypto
  `lookup_hash`) of their PAN, folio numbers and email, so registrar feeds that keep sending the
  same folio do not bring the person back (`data_erasure.suppressed`). No PAN or name is stored.
- `retained_billing_records`: the platform's own GST invoices, payments and billing details for a
  firm that was hard-deleted, kept DATA_BILLING_RETENTION_YEARS (8) for tax law. They belong to the
  platform, not the firm, so the column is `former_firm_id` (no foreign key) and the bytes sit
  under the platform's own storage prefix `0/`.

Firm closure lives on the firm itself (`firms.closing_requested_at`, `firms.delete_after`).
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from ..db import Base

REQUEST_KINDS = ("access", "correction", "erasure", "grievance")
REQUEST_STATUSES = ("open", "in_progress", "completed", "rejected", "withdrawn")
OPEN_REQUEST_STATUSES = ("open", "in_progress")
EXPORT_SCOPES = ("firm", "client")
EXPORT_STATUSES = ("queued", "running", "ready", "failed", "expired")
SUBJECT_KINDS = ("pan", "folio", "email")
RETAINED_KINDS = ("billing_profile", "subscription", "payment", "invoice")


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


class DataRequest(Base):
    __tablename__ = "data_requests"
    __table_args__ = (
        CheckConstraint(_in("kind", REQUEST_KINDS), name="ck_data_requests_kind"),
        CheckConstraint(_in("status", REQUEST_STATUSES), name="ck_data_requests_status"),
        Index("ix_data_requests_firm_open", "firm_id", "due_at", postgresql_where=text("status IN ('open', 'in_progress')")),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), index=True)
    # the investor it is about; NULL once that investor's record is deleted outright
    client_id: Mapped[int | None] = mapped_column(ForeignKey("clients.id", ondelete="SET NULL"), index=True)
    kind: Mapped[str] = mapped_column(String(12))
    status: Mapped[str] = mapped_column(String(12), default="open", server_default="open")
    details: Mapped[str | None] = mapped_column(Text)  # what the investor asked, in their words
    response: Mapped[str | None] = mapped_column(Text)  # what the office answered; shown to the investor
    # "investor" (from /my/data) or "office" (logged by the team: a call, a letter, an email)
    channel: Mapped[str] = mapped_column(String(10), default="investor", server_default="investor")
    requested_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    # who in the office is handling it
    assigned_to: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    closed_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    # what an erasure did: {"mode": "anonymised" | "deleted", "hold": bool, "removed": {...}}
    result: Mapped[dict | None] = mapped_column(JSON)
    # the last day an "overdue" reminder went to the office, so it is sent once a day at most
    reminded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class DataExport(Base):
    __tablename__ = "data_exports"
    __table_args__ = (
        CheckConstraint(_in("scope", EXPORT_SCOPES), name="ck_data_exports_scope"),
        CheckConstraint(_in("status", EXPORT_STATUSES), name="ck_data_exports_status"),
        Index("ix_data_exports_expiry", "expires_at", postgresql_where=text("status = 'ready'")),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), index=True)
    scope: Mapped[str] = mapped_column(String(8))  # firm | client
    # scope "client": the investor whose data it is (with their family when they are its head)
    client_id: Mapped[int | None] = mapped_column(ForeignKey("clients.id", ondelete="CASCADE"), index=True)
    requested_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    include_raw: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    status: Mapped[str] = mapped_column(String(10), default="queued", server_default="queued")
    job_id: Mapped[int | None] = mapped_column(Integer)
    stored_file_id: Mapped[int | None] = mapped_column(ForeignKey("stored_files.id", ondelete="SET NULL"))
    counts: Mapped[dict | None] = mapped_column(JSON)  # rows per table, as written in the ZIP's manifest
    size: Mapped[int | None] = mapped_column(BigInteger)
    error: Mapped[str | None] = mapped_column(String(300))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ErasedSubject(Base):
    """One identifier of an erased investor, as a one-way code. A registrar row whose PAN or folio
    matches one is skipped (or, for a kept anonymised record, applied without its personal fields)."""

    __tablename__ = "erased_subjects"
    __table_args__ = (
        CheckConstraint(_in("kind", SUBJECT_KINDS), name="ck_erased_subjects_kind"),
        Index("ix_erased_subjects_lookup", "firm_id", "kind", "lookup"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(String(8))  # pan | folio | email
    # app.crypto.lookup_hash of the PAN, the folio key (app.services.rta.folio.folio_key) or the email
    lookup: Mapped[str] = mapped_column(String(64))
    # for a folio: its fund house, since the same number can exist at two AMCs; NULL matches any
    amc_id: Mapped[int | None] = mapped_column(ForeignKey("amcs.id", ondelete="SET NULL"))
    # the anonymised record kept under a retention hold; NULL when the investor was deleted outright
    client_id: Mapped[int | None] = mapped_column(ForeignKey("clients.id", ondelete="SET NULL"), index=True)
    data_request_id: Mapped[int | None] = mapped_column(ForeignKey("data_requests.id", ondelete="SET NULL"))
    erased_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class RetainedBillingRecord(Base):
    """A deleted firm's billing record the platform must keep (GST invoices for 72 months and more)."""

    __tablename__ = "retained_billing_records"
    __table_args__ = (
        CheckConstraint(_in("kind", RETAINED_KINDS), name="ck_retained_billing_records_kind"),
        Index("ix_retained_billing_records_until", "retain_until"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    former_firm_id: Mapped[int] = mapped_column(Integer, index=True)  # no foreign key: the firm is gone
    firm_name: Mapped[str] = mapped_column(String(200))
    kind: Mapped[str] = mapped_column(String(16))
    record: Mapped[dict] = mapped_column(JSON)  # the row as it was (payments.raw left out)
    # an invoice's PDF, copied under the platform's prefix (0/retained_invoice/...)
    backend: Mapped[str | None] = mapped_column(String(10))
    storage_key: Mapped[str | None] = mapped_column(String(300))
    original_name: Mapped[str | None] = mapped_column(String(255))
    retain_until: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
