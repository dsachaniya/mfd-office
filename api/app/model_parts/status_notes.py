"""Incident notes the platform owner posts on the public status page (/status).

A note is open until `resolved_at` is set; open notes show at the top of the page and their
`impact` can lower the page's overall state. Resolved notes stay listed for a week as recent history.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Integer, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from ..db import Base

NOTE_IMPACTS = ("info", "degraded", "outage")


class StatusNote(Base):
    __tablename__ = "status_notes"
    __table_args__ = (CheckConstraint("impact IN ('info', 'degraded', 'outage')", name="ck_status_notes_impact"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    title: Mapped[str] = mapped_column(String(160))
    body: Mapped[str | None] = mapped_column(Text)
    impact: Mapped[str] = mapped_column(String(10), default="info", server_default="info")
    created_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
