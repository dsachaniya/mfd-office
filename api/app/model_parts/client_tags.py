"""Client tags and saved segments (P36, client management).

A tag is a short label the office puts on a client ("HNI", "Retired", "NRI") to find and group them;
it is internal and never shown to the investor. A tag row goes with its client (ON DELETE CASCADE),
so erasing or deleting a client removes their tags.

A segment is a saved set of rules (AUM, category held, SIP status, city, age, tags) combined with
AND / OR, evaluated by app/services/segments.py. It holds no personal data, only the rules.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import JSON, DateTime, ForeignKey, Integer, String, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from ..db import Base


class ClientTag(Base):
    __tablename__ = "client_tags"
    __table_args__ = (UniqueConstraint("client_id", "tag", name="uq_client_tags_client_tag"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), index=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("clients.id", ondelete="CASCADE"), index=True)
    tag: Mapped[str] = mapped_column(String(40))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ClientSegment(Base):
    __tablename__ = "client_segments"
    __table_args__ = (UniqueConstraint("firm_id", "name", name="uq_client_segments_firm_name"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(80))
    rules: Mapped[dict] = mapped_column(JSON)  # {"match": "all" | "any", "rules": [...]}, see services/segments.py
    created_by_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())
