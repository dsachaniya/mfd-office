"""Registrar file intake: which stored file and job an RTA upload came from, what each table in it
did, and the firm's saved zip passwords.

- `rta_upload_files` sits beside `rta_uploads` (one row each, same id) and links the upload to the
  raw file kept in `stored_files`, the `rta.ingest_file` job that read it, the feeds found in it and
  the full per-table result (quarantined rows, unmatched schemes, reconciliation).
- `rta_passwords` holds the passwords a firm's registrar zips open with, encrypted at rest. The API
  never sends one back; it shows only the last two characters (`hint`).
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import JSON, CheckConstraint, DateTime, ForeignKey, Integer, String, func
from sqlalchemy.orm import Mapped, mapped_column

from ..crypto import EncryptedString
from ..db import Base

PASSWORD_RTAS = ("CAMS", "KFINTECH", "ANY")


class RtaUploadFile(Base):
    __tablename__ = "rta_upload_files"

    upload_id: Mapped[int] = mapped_column(ForeignKey("rta_uploads.id", ondelete="CASCADE"), primary_key=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), index=True)
    stored_file_id: Mapped[int | None] = mapped_column(ForeignKey("stored_files.id", ondelete="SET NULL"), index=True)
    job_id: Mapped[int | None] = mapped_column(ForeignKey("jobs.id", ondelete="SET NULL"))
    # the feed found (cams_wbr2, kfin_master …), "mixed" when a zip held several, None before reading
    feed_kind: Mapped[str | None] = mapped_column(String(30))
    quarantined_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # {"tables": [...], "skipped": [...], "quarantined": [...], "unmatched": [...], "reconciliation": [...], ...}
    result: Mapped[dict | None] = mapped_column(JSON)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class RtaPassword(Base):
    __tablename__ = "rta_passwords"
    __table_args__ = (CheckConstraint("rta IN ('CAMS', 'KFINTECH', 'ANY')", name="ck_rta_passwords_rta"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), index=True)
    rta: Mapped[str] = mapped_column(String(10), default="ANY")
    label: Mapped[str] = mapped_column(String(80))
    secret: Mapped[str] = mapped_column(EncryptedString(200))
    hint: Mapped[str] = mapped_column(String(2))  # the last two characters, all that is ever shown
    created_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
