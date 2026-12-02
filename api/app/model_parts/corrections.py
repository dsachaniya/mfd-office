"""The corrections journal (P42, portfolio corrections).

Every correction an office makes to what the feeds brought in (a hand-entered or edited transaction,
a transmission or gift re-mapped as a transfer, two clients merged, a folio moved to another client or
switched between held through the firm and held elsewhere) writes one row here, next to its audit
event. The row keeps the exact steps taken (`ops`: rows updated with their values before and after,
rows inserted, rows deleted with their full contents, foreign keys repointed with the ids moved) so the
change can be undone, and undoing a merge is the demerge.

`ops` holds personal data (a merged client's whole record, for one), so it is encrypted, and the row
goes with its clients: both client columns cascade, so erasing or deleting either investor removes it.
Once a change is undone its `ops` are cleared, since nothing can be redone from them.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import JSON, DateTime, ForeignKey, Index, Integer, String, func
from sqlalchemy.orm import Mapped, mapped_column

from ..crypto import EncryptedString
from ..db import Base


class Correction(Base):
    __tablename__ = "corrections"
    __table_args__ = (Index("ix_corrections_firm_created", "firm_id", "created_at"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), index=True)
    # the client the change is filed under (the one kept, for a merge; the giver, for a transfer)
    client_id: Mapped[int | None] = mapped_column(ForeignKey("clients.id", ondelete="CASCADE"), index=True)
    # the other client of a transfer or a folio move
    other_client_id: Mapped[int | None] = mapped_column(ForeignKey("clients.id", ondelete="CASCADE"), index=True)
    # txn_add | txn_edit | txn_remove | transfer | merge | folio_move | held_via
    kind: Mapped[str] = mapped_column(String(20))
    summary: Mapped[str] = mapped_column(String(300))
    # every client id the change touched, a merged client's too: a later change that touches any of
    # them has to be undone first
    client_ids: Mapped[list] = mapped_column(JSON)
    ops: Mapped[str | None] = mapped_column(EncryptedString())  # JSON list of steps, see services/corrections.py
    detail: Mapped[dict | None] = mapped_column(JSON)  # counts and notes shown on the page (no personal data)
    audit_event_id: Mapped[int | None] = mapped_column(Integer)
    created_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    undone_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    undone_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
