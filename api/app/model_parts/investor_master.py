"""Tables filled from the registrars' investor master and SIP registration feeds
(app/services/rta/investor_master.py and sip_register.py).

Nominees and joint holders hang off a client's folio number rather than a folio row,
because a master row can name a folio whose scheme we cannot match yet; `folio_id`
is filled when the folio exists. SIP events are the bounce, rejection and pause rows
the alerts read.
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import Date, DateTime, ForeignKey, Integer, Numeric, String, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from ..crypto_fields import PanCipher
from ..db import Base


class FolioNominee(Base):
    __tablename__ = "folio_nominees"
    __table_args__ = (UniqueConstraint("firm_id", "client_id", "folio_no", "position"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), index=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("clients.id", ondelete="CASCADE"), index=True)
    folio_id: Mapped[int | None] = mapped_column(ForeignKey("folios.id", ondelete="SET NULL"), index=True)
    folio_no: Mapped[str] = mapped_column(String(30))
    position: Mapped[int] = mapped_column(Integer)  # 1, 2, 3 as the registrar lists them
    name: Mapped[str] = mapped_column(String(160))
    relation: Mapped[str | None] = mapped_column(String(40))
    share_pct: Mapped[Decimal | None] = mapped_column(Numeric(5, 2))
    dob: Mapped[date | None] = mapped_column(Date)
    guardian_name: Mapped[str | None] = mapped_column(String(160))  # when the nominee is a minor
    source: Mapped[str] = mapped_column(String(12), default="rta", server_default="rta")  # rta | manual
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class FolioJointHolder(Base):
    """The second and third holders of a client's folio. They stay holders of that folio and are
    never merged into the first holder; `holder_client_id` points at their own client record
    when the firm has one with the same PAN."""

    __tablename__ = "folio_joint_holders"
    __table_args__ = (UniqueConstraint("firm_id", "client_id", "folio_no", "position"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), index=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("clients.id", ondelete="CASCADE"), index=True)  # first holder
    folio_id: Mapped[int | None] = mapped_column(ForeignKey("folios.id", ondelete="SET NULL"), index=True)
    folio_no: Mapped[str] = mapped_column(String(30))
    position: Mapped[int] = mapped_column(Integer)  # 2 or 3
    name: Mapped[str] = mapped_column(String(160))
    pan: Mapped[str | None] = mapped_column(PanCipher(10))
    dob: Mapped[date | None] = mapped_column(Date)
    holder_client_id: Mapped[int | None] = mapped_column(ForeignKey("clients.id", ondelete="SET NULL"), index=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class SipEvent(Base):
    """A bounce, rejection or pause reported by a registrar, for alerts."""

    __tablename__ = "sip_events"
    __table_args__ = (UniqueConstraint("firm_id", "event_ref"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), index=True)
    sip_id: Mapped[int | None] = mapped_column(ForeignKey("sips.id", ondelete="SET NULL"), index=True)
    client_id: Mapped[int | None] = mapped_column(ForeignKey("clients.id", ondelete="SET NULL"), index=True)
    kind: Mapped[str] = mapped_column(String(10))  # bounce | rejected | paused
    event_date: Mapped[date | None] = mapped_column(Date)
    reason: Mapped[str | None] = mapped_column(String(200))
    amount: Mapped[Decimal | None] = mapped_column(Numeric(18, 2))
    rta: Mapped[str] = mapped_column(String(10))  # CAMS | KFINTECH
    sip_ref: Mapped[str | None] = mapped_column(String(60))  # the registrar's SIP registration number, as sent
    folio_no: Mapped[str | None] = mapped_column(String(30))
    layout: Mapped[str | None] = mapped_column(String(20))  # MFSD244, MFSD218, WBR49 …
    event_ref: Mapped[str] = mapped_column(String(120))  # dedupe key: one event per registrar row
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))  # the office has looked at the alert
