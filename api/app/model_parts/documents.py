"""The client document vault: KYC papers, insurance policies, property papers and statements a firm
keeps for each client, and that the investor may see when the office shares them.

A `documents` row describes one document; its bytes are one `stored_files` row (kind "document",
tied to the same client), kept through the storage backend (S3 with server-side encryption in
production). Erasing a client, or purging the file, removes the row with it (ON DELETE CASCADE).

The investor sees a document when `shared_with_investor` is true or when they uploaded it themself
(`source` = "investor"); the office sees every document of the firm.
"""

from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import Boolean, CheckConstraint, Date, DateTime, ForeignKey, Index, Integer, String, func
from sqlalchemy.orm import Mapped, mapped_column

from ..db import Base

DOCUMENT_CATEGORIES = ("kyc", "insurance", "property", "statement", "other")
DOCUMENT_SOURCES = ("office", "investor")


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


class Document(Base):
    __tablename__ = "documents"
    __table_args__ = (
        CheckConstraint(_in("category", DOCUMENT_CATEGORIES), name="ck_documents_category"),
        CheckConstraint(_in("source", DOCUMENT_SOURCES), name="ck_documents_source"),
        Index("ix_documents_firm_client", "firm_id", "client_id"),
        # the expiry reminder list reads only documents that have a date
        Index("ix_documents_firm_expires", "firm_id", "expires_on", postgresql_where="expires_on IS NOT NULL"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), index=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("clients.id", ondelete="CASCADE"), index=True)
    category: Mapped[str] = mapped_column(String(12), default="other", server_default="other")
    title: Mapped[str] = mapped_column(String(200))
    stored_file_id: Mapped[int] = mapped_column(ForeignKey("stored_files.id", ondelete="CASCADE"), index=True)
    expires_on: Mapped[date | None] = mapped_column(Date)
    shared_with_investor: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    source: Mapped[str] = mapped_column(String(10), default="office", server_default="office")
    uploaded_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())
