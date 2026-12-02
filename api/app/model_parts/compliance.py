"""What a registrar holds on a folio that the client record does not, for the compliance reports
(app/services/compliance.py).

- `folio_details`: the PAN, email and mobile printed on the folio (and, for a minor's folio, the
  guardian's PAN), and whether a nominee was registered or the investor opted out of nomination. Rows
  come from the investor master import (`source="rta"`, through `compliance.record_folio_details`) or
  from the office recording a nomination opt-out by hand (`source="manual"`). Like the nominees, a row
  hangs off the client's folio number, with `folio_id` filled once the folio exists. It goes with its
  client (ON DELETE CASCADE), so an erased investor's folio details go too.
- `registrar_balances`: the latest unit balance the registrar reported for each holding (folio and
  scheme), every holding of every file, uncapped. The upload pipeline writes it through
  `compliance.record_registrar_balances` (the reconciliation list kept on the upload is cut at
  1,000 rows and cannot be used for this). A row goes with its folio and with the upload it came from.
- `registrar_balance_files`: the uploads whose balances were written to `registrar_balances`, so that
  the report reads older uploads (from before that) from their capped reconciliation list only.
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import Date, DateTime, ForeignKey, Integer, Numeric, String, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from ..crypto_fields import PanCipher
from ..db import Base

NOMINATION = ("registered", "opted_out")


class FolioDetail(Base):
    __tablename__ = "folio_details"
    __table_args__ = (UniqueConstraint("firm_id", "client_id", "folio_no"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), index=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("clients.id", ondelete="CASCADE"), index=True)
    folio_id: Mapped[int | None] = mapped_column(ForeignKey("folios.id", ondelete="SET NULL"), index=True)
    folio_no: Mapped[str] = mapped_column(String(30))
    pan: Mapped[str | None] = mapped_column(PanCipher(10))  # first holder's PAN as the registrar has it
    guardian_pan: Mapped[str | None] = mapped_column(PanCipher(10))  # a minor's folio: the guardian's PAN (GUARD_PAN)
    email: Mapped[str | None] = mapped_column(String(200))
    mobile: Mapped[str | None] = mapped_column(String(20))
    # None: not known · registered: the registrar holds a nomination · opted_out: a signed opt-out is on file
    nomination: Mapped[str | None] = mapped_column(String(12))
    nomination_source: Mapped[str | None] = mapped_column(String(8))  # rta | manual
    nomination_note: Mapped[str | None] = mapped_column(String(200))
    as_on: Mapped[date | None] = mapped_column(Date)  # date of the registrar file the contact details came from
    source: Mapped[str] = mapped_column(String(8), default="rta", server_default="rta")  # rta | manual
    updated_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class RegistrarBalance(Base):
    __tablename__ = "registrar_balances"
    __table_args__ = (UniqueConstraint("folio_id", "scheme_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), index=True)
    folio_id: Mapped[int] = mapped_column(ForeignKey("folios.id", ondelete="CASCADE"))
    scheme_id: Mapped[int] = mapped_column(ForeignKey("schemes.id", ondelete="CASCADE"), index=True)
    as_on: Mapped[date | None] = mapped_column(Date)  # the date the balance is as of (the file's last date for the holding)
    units: Mapped[Decimal] = mapped_column(Numeric(18, 4))
    upload_id: Mapped[int] = mapped_column(ForeignKey("rta_uploads.id", ondelete="CASCADE"), index=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class RegistrarBalanceFile(Base):
    __tablename__ = "registrar_balance_files"

    upload_id: Mapped[int] = mapped_column(ForeignKey("rta_uploads.id", ondelete="CASCADE"), primary_key=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), index=True)
    holdings: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
