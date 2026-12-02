"""Holdings outside mutual funds that the platform works a value out for (package P38).

- other_holdings: one insurance policy, deposit (FD, RD), bond, small savings scheme (NSC, KVP,
  SCSS, MIS, SSY, post office deposits), balance (PPF, EPF, NPS), gold, property, or shares and ETFs
  with a hand-entered price. Which fields matter depends on `kind` (services/other_holdings.py
  checks them). The value is worked out on every read; a daily job (other_holdings.snapshot)
  writes it into the linked `other_assets` row (`other_asset_id`), which is what /wealth, net
  worth, reports and goal mappings read. The row is updated in place, never replaced, so goal
  mappings on it survive.
- The policy, account or folio number is personal data and is kept encrypted.
- Premiums: "Mark paid" (POST /other-holdings/{id}/paid) records the premium's due date in
  `last_paid_on` and moves `next_due_on` on by one step of the frequency.
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import JSON, Date, DateTime, ForeignKey, Index, Integer, Numeric, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from app.crypto import EncryptedString
from app.db import Base


class OtherHolding(Base):
    __tablename__ = "other_holdings"
    __table_args__ = (Index("ix_other_holdings_firm_status", "firm_id", "status"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), index=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("clients.id", ondelete="CASCADE"), index=True)
    # insurance | fd | rd | bond | small_savings | ppf | epf | nps | gold | real_estate | shares | other
    kind: Mapped[str] = mapped_column(String(20))
    # insurance: life | health | motor | other; small_savings: nsc | kvp | scss | mis | ssy | td | other;
    # shares: stock | etf; gold: physical | sgb | digital; others: free text or NULL
    subtype: Mapped[str | None] = mapped_column(String(30))
    name: Mapped[str] = mapped_column(String(160))
    provider: Mapped[str | None] = mapped_column(String(120))  # insurer, bank, issuer, post office, broker
    reference: Mapped[str | None] = mapped_column(EncryptedString(60))  # policy, account or certificate number
    status: Mapped[str] = mapped_column(String(12), default="active")  # active | closed

    # insurance
    premium: Mapped[Decimal | None] = mapped_column(Numeric(18, 2))
    premium_frequency: Mapped[str | None] = mapped_column(String(12))  # monthly | quarterly | half_yearly | yearly | single
    next_due_on: Mapped[date | None] = mapped_column(Date)  # the first premium not recorded as paid, as last entered
    last_paid_on: Mapped[date | None] = mapped_column(Date)  # due date of the last premium recorded as paid ("Mark paid")
    premium_until: Mapped[date | None] = mapped_column(Date)  # last premium date (premium paying term)
    sum_assured: Mapped[Decimal | None] = mapped_column(Numeric(18, 2))
    maturity_amount: Mapped[Decimal | None] = mapped_column(Numeric(18, 2))  # policy or bond payout at maturity, if known
    money_back: Mapped[list | None] = mapped_column(JSON)  # [{"on": "YYYY-MM-DD", "amount": 50000.0}]

    # deposits, bonds and small savings
    principal: Mapped[Decimal | None] = mapped_column(Numeric(18, 2))  # amount put in (face value for a bond)
    instalment: Mapped[Decimal | None] = mapped_column(Numeric(18, 2))  # RD: monthly deposit
    rate: Mapped[Decimal | None] = mapped_column(Numeric(6, 3))  # % a year
    compounding: Mapped[str | None] = mapped_column(String(12))  # monthly | quarterly | half_yearly | yearly | simple
    payout: Mapped[str | None] = mapped_column(String(12))  # cumulative | payout (interest paid out as it falls due)
    start_on: Mapped[date | None] = mapped_column(Date)
    maturity_on: Mapped[date | None] = mapped_column(Date)

    # balances, gold, property, shares: a value or a quantity and price entered by hand
    current_value: Mapped[Decimal | None] = mapped_column(Numeric(18, 2))
    quantity: Mapped[Decimal | None] = mapped_column(Numeric(18, 4))
    price: Mapped[Decimal | None] = mapped_column(Numeric(18, 4))
    value_as_on: Mapped[date | None] = mapped_column(Date)

    notes: Mapped[str | None] = mapped_column(Text)
    other_asset_id: Mapped[int | None] = mapped_column(ForeignKey("other_assets.id", ondelete="SET NULL"), index=True)
    snapshot_on: Mapped[date | None] = mapped_column(Date)  # when the linked other_assets row was last written
    created_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())
