"""Raw files a firm keeps: registrar files, CAS PDFs, exports, logos, documents, invoices and
inbound mail, each stored once on local disk or S3 and described by one `stored_files` row.

The bytes live in the storage backend under `storage_key`; this row is the only way to reach them.
A file is soft-deleted first (`deleted_at`, with a short `retention_until`) and its bytes are
removed later by the lifecycle job (`purged_at`).
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import BigInteger, CheckConstraint, DateTime, ForeignKey, Index, Integer, String, func
from sqlalchemy.orm import Mapped, mapped_column

from ..db import Base

FILE_KINDS = ("rta_raw", "cas_pdf", "export", "logo", "document", "invoice", "inbound_mime")
FILE_SOURCES = ("upload", "inbound", "mailback", "system")


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


class StoredFile(Base):
    __tablename__ = "stored_files"
    __table_args__ = (
        CheckConstraint(_in("kind", FILE_KINDS), name="ck_stored_files_kind"),
        CheckConstraint(_in("source", FILE_SOURCES), name="ck_stored_files_source"),
        CheckConstraint("backend IN ('local', 's3')", name="ck_stored_files_backend"),
        CheckConstraint("size >= 0", name="ck_stored_files_size"),
        # exact duplicates are found by (firm, kind, sha256)
        Index("ix_stored_files_firm_kind_sha", "firm_id", "kind", "sha256"),
        Index("ix_stored_files_retention", "retention_until", postgresql_where="purged_at IS NULL"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(String(20))
    original_name: Mapped[str] = mapped_column(String(255))
    content_type: Mapped[str] = mapped_column(String(100))  # sniffed from the bytes, never from the name
    size: Mapped[int] = mapped_column(BigInteger)
    sha256: Mapped[str] = mapped_column(String(64))
    backend: Mapped[str] = mapped_column(String(8), default="local")  # where the bytes are: local | s3
    storage_key: Mapped[str] = mapped_column(String(400), unique=True)
    source: Mapped[str] = mapped_column(String(12), default="upload")
    created_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    # the client a file is about (a CAS PDF, a document), when there is one
    client_id: Mapped[int | None] = mapped_column(ForeignKey("clients.id", ondelete="SET NULL"), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    retention_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    purged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
