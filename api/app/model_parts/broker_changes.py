"""Change of broker rows from the registrar feeds (CAMS TICOB / TOCOB and KFintech's equivalents).

A change of broker moves an existing holding from one distributor code to another. The units
were already counted under the folio's history, so these rows never become transactions;
they are kept here for the office's business figures (holdings won and lost).
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import Date, DateTime, ForeignKey, Index, Integer, Numeric, String, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base


class BrokerChange(Base):
    __tablename__ = "broker_changes"
    __table_args__ = (
        UniqueConstraint("firm_id", "rta_ref"),
        Index("ix_broker_changes_firm_date", "firm_id", "date"),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), index=True)
    client_id: Mapped[int | None] = mapped_column(ForeignKey("clients.id", ondelete="SET NULL"), index=True)
    folio_id: Mapped[int | None] = mapped_column(ForeignKey("folios.id", ondelete="SET NULL"), index=True)
    scheme_id: Mapped[int | None] = mapped_column(ForeignKey("schemes.id", ondelete="SET NULL"))
    upload_id: Mapped[int | None] = mapped_column(ForeignKey("rta_uploads.id", ondelete="SET NULL"))
    rta: Mapped[str] = mapped_column(String(10))  # CAMS | KFINTECH
    folio_no: Mapped[str] = mapped_column(String(30))
    scheme_code: Mapped[str | None] = mapped_column(String(40))  # the registrar's product code, kept when the scheme is unknown
    date: Mapped[date] = mapped_column(Date)
    direction: Mapped[str] = mapped_column(String(3))  # in (holding came to the firm) | out (holding left)
    from_arn: Mapped[str | None] = mapped_column(String(30))
    to_arn: Mapped[str | None] = mapped_column(String(30))
    units: Mapped[Decimal | None] = mapped_column(Numeric(18, 4))  # for information only, never counted
    amount: Mapped[Decimal | None] = mapped_column(Numeric(18, 2))
    raw_type: Mapped[str | None] = mapped_column(String(40))
    rta_ref: Mapped[str] = mapped_column(String(60))  # same dedupe key as a transaction row
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
