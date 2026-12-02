"""Every table. Money is Numeric(18,2), units Numeric(18,4), NAV Numeric(14,4).

Tenancy: a Firm (one MFD business) owns ARNs, users, clients and everything
under them. Schemes, NAVs, AMCs and news are shared by all firms.
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    JSON,
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .crypto_fields import AccountCipher, PanCipher
from .db import Base

Money = Numeric(18, 2)
Units = Numeric(18, 4)
Nav = Numeric(14, 4)


def pk() -> Mapped[int]:
    return mapped_column(Integer, primary_key=True)


def fk(target: str, **kw) -> Mapped[int]:
    return mapped_column(ForeignKey(target, ondelete=kw.pop("ondelete", "CASCADE")), index=True, **kw)


# ---------------------------------------------------------------- firm

class Firm(Base):
    __tablename__ = "firms"
    id: Mapped[int] = pk()
    name: Mapped[str] = mapped_column(String(160))
    # white-label: investors sign in at /p/<slug> and see this firm's name, logo and colour
    slug: Mapped[str | None] = mapped_column(String(40), unique=True)
    logo: Mapped[str | None] = mapped_column(Text)  # small image as a data: URL
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    status: Mapped[str] = mapped_column(String(16), default="active", server_default="active")  # pending_review | active | suspended | closing
    tagline: Mapped[str | None] = mapped_column(String(200))
    brand_color: Mapped[str] = mapped_column(String(9), default="#0f766e")
    contact_email: Mapped[str | None] = mapped_column(String(160))
    phone: Mapped[str | None] = mapped_column(String(30))
    address: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    # closing: requested by the partner, read-only until delete_after, then hard-deleted (data lifecycle)
    closing_requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    delete_after: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    arns: Mapped[list[Arn]] = relationship(back_populates="firm", cascade="all, delete-orphan")


class Arn(Base):
    __tablename__ = "arns"
    __table_args__ = (UniqueConstraint("firm_id", "code"),)
    id: Mapped[int] = pk()
    firm_id: Mapped[int] = fk("firms.id")
    code: Mapped[str] = mapped_column(String(20))  # ARN-12345
    holder_name: Mapped[str] = mapped_column(String(160))
    euin: Mapped[str | None] = mapped_column(String(20))
    valid_till: Mapped[date | None] = mapped_column(Date)
    euin_valid_till: Mapped[date | None] = mapped_column(Date)  # EUIN expiry; alerts warn before it
    is_primary: Mapped[bool] = mapped_column(Boolean, default=False)

    firm: Mapped[Firm] = relationship(back_populates="arns")


class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = pk()
    # NULL only for the platform owner (role "owner"), who belongs to no firm
    firm_id: Mapped[int | None] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), index=True)
    email: Mapped[str] = mapped_column(String(200), unique=True)
    name: Mapped[str] = mapped_column(String(160))
    password_hash: Mapped[str] = mapped_column(String(200))
    role: Mapped[str] = mapped_column(String(12))  # owner | partner | staff | rm | subbroker | client
    client_id: Mapped[int | None] = mapped_column(ForeignKey("clients.id", ondelete="CASCADE"))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    last_login: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # bumped to end every session at once (password change, "sign out everywhere", owner reset)
    token_version: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    email_verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))  # set by the verify link


# ---------------------------------------------------------------- clients

class Family(Base):
    __tablename__ = "families"
    id: Mapped[int] = pk()
    firm_id: Mapped[int] = fk("firms.id")
    name: Mapped[str] = mapped_column(String(160))

    members: Mapped[list[Client]] = relationship(back_populates="family")


class Client(Base):
    __tablename__ = "clients"
    __table_args__ = (UniqueConstraint("firm_id", "pan"),)
    id: Mapped[int] = pk()
    firm_id: Mapped[int] = fk("firms.id")
    family_id: Mapped[int | None] = mapped_column(ForeignKey("families.id", ondelete="SET NULL"), index=True)
    arn_id: Mapped[int | None] = mapped_column(ForeignKey("arns.id", ondelete="SET NULL"), index=True)
    name: Mapped[str] = mapped_column(String(160))
    pan: Mapped[str | None] = mapped_column(PanCipher(10))  # AES-SIV: exact matches work, LIKE does not
    email: Mapped[str | None] = mapped_column(String(200))
    mobile: Mapped[str | None] = mapped_column(String(20))
    dob: Mapped[date | None] = mapped_column(Date)
    anniversary: Mapped[date | None] = mapped_column(Date)
    address: Mapped[str | None] = mapped_column(Text)
    city: Mapped[str | None] = mapped_column(String(80))
    state: Mapped[str | None] = mapped_column(String(80))
    pincode: Mapped[str | None] = mapped_column(String(10))
    country: Mapped[str | None] = mapped_column(String(60))
    occupation: Mapped[str | None] = mapped_column(String(80))
    tax_status: Mapped[str] = mapped_column(String(30), default="Individual")
    risk_profile: Mapped[str | None] = mapped_column(String(30))  # Conservative … Aggressive
    kyc_status: Mapped[str] = mapped_column(String(20), default="pending")  # pending | verified
    # paperless onboarding on each exchange: none | submitted | active | rejected
    bse_status: Mapped[str] = mapped_column(String(12), default="none")
    bse_client_code: Mapped[str | None] = mapped_column(String(20))
    nse_status: Mapped[str] = mapped_column(String(12), default="none")
    nse_iin: Mapped[str | None] = mapped_column(String(20))
    is_family_head: Mapped[bool] = mapped_column(Boolean, default=False)
    # a minor's own record, linked to the guardian whose PAN the folio carries
    guardian_client_id: Mapped[int | None] = mapped_column(ForeignKey("clients.id", ondelete="SET NULL"), index=True)
    # profile fields the office has edited; RTA master imports never overwrite them
    locked_fields: Mapped[list | None] = mapped_column(JSON)
    notes: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    family: Mapped[Family | None] = relationship(back_populates="members")
    arn: Mapped[Arn | None] = relationship()
    bank_accounts: Mapped[list[BankAccount]] = relationship(cascade="all, delete-orphan")


class BankAccount(Base):
    __tablename__ = "bank_accounts"
    id: Mapped[int] = pk()
    client_id: Mapped[int] = fk("clients.id")
    bank_name: Mapped[str] = mapped_column(String(120))
    account_no: Mapped[str] = mapped_column(AccountCipher(30))  # encrypted, last four in clear
    ifsc: Mapped[str] = mapped_column(String(11))
    account_type: Mapped[str] = mapped_column(String(12), default="Savings")
    is_default: Mapped[bool] = mapped_column(Boolean, default=False)


class Mandate(Base):
    __tablename__ = "mandates"
    id: Mapped[int] = pk()
    client_id: Mapped[int] = fk("clients.id")
    bank_account_id: Mapped[int] = fk("bank_accounts.id")
    platform: Mapped[str] = mapped_column(String(4))  # BSE | NSE
    mandate_type: Mapped[str] = mapped_column(String(10), default="XSIP")  # XSIP | ISIP | ENACH
    amount_limit: Mapped[Decimal] = mapped_column(Money)
    status: Mapped[str] = mapped_column(String(12), default="submitted")  # submitted | approved | rejected | cancelled
    umrn: Mapped[str | None] = mapped_column(String(30))
    registered_on: Mapped[date | None] = mapped_column(Date)
    valid_till: Mapped[date | None] = mapped_column(Date)

    client: Mapped[Client] = relationship()
    bank_account: Mapped[BankAccount] = relationship()


class OtherAsset(Base):
    """Non-MF assets and liabilities a client declares, for the net worth report."""

    __tablename__ = "other_assets"
    id: Mapped[int] = pk()
    client_id: Mapped[int] = fk("clients.id")
    kind: Mapped[str] = mapped_column(String(10))  # asset | liability
    category: Mapped[str] = mapped_column(String(40))  # Fixed deposit, Equity, Gold, Property, PPF/EPF, Insurance, Loan …
    name: Mapped[str] = mapped_column(String(160))
    platform: Mapped[str | None] = mapped_column(String(80))  # where it is held: a bank, a broker, an app
    value: Mapped[Decimal] = mapped_column(Money)
    as_on: Mapped[date] = mapped_column(Date)


# ---------------------------------------------------------------- schemes

class Amc(Base):
    __tablename__ = "amcs"
    id: Mapped[int] = pk()
    name: Mapped[str] = mapped_column(String(160), unique=True)


class Scheme(Base):
    __tablename__ = "schemes"
    id: Mapped[int] = pk()
    amfi_code: Mapped[int] = mapped_column(Integer, unique=True)
    amc_id: Mapped[int] = fk("amcs.id")
    name: Mapped[str] = mapped_column(String(300), index=True)
    category: Mapped[str] = mapped_column(String(20), index=True)  # Equity | Debt | Hybrid | Other
    sub_category: Mapped[str | None] = mapped_column(String(80))
    plan: Mapped[str] = mapped_column(String(8), default="Regular")  # Regular | Direct
    option: Mapped[str] = mapped_column(String(8), default="Growth")  # Growth | IDCW
    isin: Mapped[str | None] = mapped_column(String(12), index=True)
    nav: Mapped[Decimal | None] = mapped_column(Nav)
    nav_date: Mapped[date | None] = mapped_column(Date)
    is_elss: Mapped[bool] = mapped_column(Boolean, default=False)
    is_closed_ended: Mapped[bool] = mapped_column(Boolean, default=False)
    maturity_date: Mapped[date | None] = mapped_column(Date)
    # fact sheet fields; empty until a data source fills them
    benchmark: Mapped[str | None] = mapped_column(String(120))
    fund_manager: Mapped[str | None] = mapped_column(String(160))
    expense_ratio: Mapped[Decimal | None] = mapped_column(Numeric(5, 2))
    aum_cr: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    riskometer: Mapped[str | None] = mapped_column(String(30))
    min_purchase: Mapped[Decimal | None] = mapped_column(Money)
    min_sip: Mapped[Decimal | None] = mapped_column(Money)
    exit_load: Mapped[str | None] = mapped_column(String(200))
    launch_date: Mapped[date | None] = mapped_column(Date)

    amc: Mapped[Amc] = relationship()


class NavHistory(Base):
    __tablename__ = "nav_history"
    scheme_id: Mapped[int] = mapped_column(ForeignKey("schemes.id", ondelete="CASCADE"), primary_key=True)
    date: Mapped[date] = mapped_column(Date, primary_key=True)
    nav: Mapped[Decimal] = mapped_column(Nav)


class SchemeHolding(Base):
    __tablename__ = "scheme_holdings"
    id: Mapped[int] = pk()
    # each firm uploads its own; NULL would be rows from a shared data feed
    firm_id: Mapped[int | None] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), index=True)
    scheme_id: Mapped[int] = fk("schemes.id")
    name: Mapped[str] = mapped_column(String(160))
    sector: Mapped[str | None] = mapped_column(String(80))
    weight: Mapped[Decimal] = mapped_column(Numeric(6, 2))


# ---------------------------------------------------------------- holdings

class Folio(Base):
    __tablename__ = "folios"
    __table_args__ = (UniqueConstraint("client_id", "amc_id", "folio_no"),)
    id: Mapped[int] = pk()
    client_id: Mapped[int] = fk("clients.id")
    amc_id: Mapped[int] = fk("amcs.id")
    arn_id: Mapped[int | None] = mapped_column(ForeignKey("arns.id", ondelete="SET NULL"), index=True)
    folio_no: Mapped[str] = mapped_column(String(30))
    holding_mode: Mapped[str] = mapped_column(String(20), default="Single")
    # "agent": bought through this firm (it is the firm's business).
    # "external": the investor holds it elsewhere and added it to see the whole picture.
    held_via: Mapped[str] = mapped_column(String(8), default="agent", server_default="agent", index=True)
    platform: Mapped[str | None] = mapped_column(String(80))  # for external folios: Direct with AMC, an app, another distributor
    broker_code: Mapped[str | None] = mapped_column(String(30))  # ARN / RIA code printed on the statement

    client: Mapped[Client] = relationship()
    amc: Mapped[Amc] = relationship()


# Transaction types. "In" types add units, "out" types remove them.
TXN_IN = ("purchase", "sip", "switch_in", "stp_in", "dividend_reinvest", "bonus")
TXN_OUT = ("redemption", "switch_out", "stp_out", "swp")
TXN_OTHER = ("dividend_payout",)


class Transaction(Base):
    __tablename__ = "transactions"
    __table_args__ = (
        UniqueConstraint("firm_id", "rta_ref"),
        Index("ix_txn_client_date", "client_id", "date"),
    )
    id: Mapped[int] = pk()
    firm_id: Mapped[int] = fk("firms.id")
    client_id: Mapped[int] = fk("clients.id")
    folio_id: Mapped[int] = fk("folios.id")
    scheme_id: Mapped[int] = fk("schemes.id")
    date: Mapped[date] = mapped_column(Date)
    type: Mapped[str] = mapped_column(String(20))
    amount: Mapped[Decimal] = mapped_column(Money)
    units: Mapped[Decimal] = mapped_column(Units)
    nav: Mapped[Decimal] = mapped_column(Nav)
    source: Mapped[str] = mapped_column(String(8), default="manual")  # rta | online | manual | cas
    rta_ref: Mapped[str | None] = mapped_column(String(60))  # RTA's own transaction number, for dedupe
    upload_id: Mapped[int | None] = mapped_column(ForeignKey("rta_uploads.id", ondelete="SET NULL"))
    order_id: Mapped[int | None] = mapped_column(ForeignKey("orders.id", ondelete="SET NULL"))
    raw_type: Mapped[str | None] = mapped_column(String(40))  # the registrar's own type code, e.g. CAMS TRXNTYPE "SIN"
    rta_status: Mapped[str | None] = mapped_column(String(20))  # ok | reversed | reversal | replaced (see services/rta/transactions.live)
    reversed_by_id: Mapped[int | None] = mapped_column(ForeignKey("transactions.id", ondelete="SET NULL"))
    locked: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")  # a manual correction: imports leave it alone
    euin: Mapped[str | None] = mapped_column(String(20))
    euin_declined: Mapped[bool | None] = mapped_column(Boolean)  # the investor signed the execution-only declaration
    sub_broker_code: Mapped[str | None] = mapped_column(String(30))
    stamp_duty: Mapped[Decimal | None] = mapped_column(Money)

    client: Mapped[Client] = relationship(foreign_keys=[client_id])
    folio: Mapped[Folio] = relationship()
    scheme: Mapped[Scheme] = relationship()


class Sip(Base):
    """A systematic instruction: SIP, STP or SWP."""

    __tablename__ = "sips"
    __table_args__ = (UniqueConstraint("firm_id", "rta_ref"),)
    id: Mapped[int] = pk()
    firm_id: Mapped[int] = fk("firms.id")
    client_id: Mapped[int] = fk("clients.id")
    folio_id: Mapped[int | None] = mapped_column(ForeignKey("folios.id", ondelete="SET NULL"))
    scheme_id: Mapped[int] = fk("schemes.id")
    target_scheme_id: Mapped[int | None] = mapped_column(ForeignKey("schemes.id", ondelete="SET NULL"))  # STP only
    kind: Mapped[str] = mapped_column(String(4), default="SIP")  # SIP | STP | SWP
    amount: Mapped[Decimal] = mapped_column(Money)
    frequency: Mapped[str] = mapped_column(String(12), default="Monthly")
    day: Mapped[int] = mapped_column(Integer, default=5)
    start_date: Mapped[date] = mapped_column(Date)
    end_date: Mapped[date | None] = mapped_column(Date)
    status: Mapped[str] = mapped_column(String(10), default="active")  # active | paused | ceased
    mandate_id: Mapped[int | None] = mapped_column(ForeignKey("mandates.id", ondelete="SET NULL"))
    platform: Mapped[str | None] = mapped_column(String(4))  # BSE | NSE | None (registered with the AMC)
    rta_ref: Mapped[str | None] = mapped_column(String(60))  # registrar's SIP registration number
    registered_on: Mapped[date | None] = mapped_column(Date)
    ceased_on: Mapped[date | None] = mapped_column(Date)
    ceased_reason: Mapped[str | None] = mapped_column(String(200))
    source: Mapped[str] = mapped_column(String(12), default="manual", server_default="manual")  # manual | rta | cas
    bank_last4: Mapped[str | None] = mapped_column(String(4))

    client: Mapped[Client] = relationship()
    scheme: Mapped[Scheme] = relationship(foreign_keys=[scheme_id])
    target_scheme: Mapped[Scheme | None] = relationship(foreign_keys=[target_scheme_id])


class Order(Base):
    """An online order sent to an exchange platform (BSE StAR MF or NSE NMF II)."""

    __tablename__ = "orders"
    id: Mapped[int] = pk()
    firm_id: Mapped[int] = fk("firms.id")
    client_id: Mapped[int] = fk("clients.id")
    scheme_id: Mapped[int] = fk("schemes.id")
    target_scheme_id: Mapped[int | None] = mapped_column(ForeignKey("schemes.id", ondelete="SET NULL"))  # switch
    folio_id: Mapped[int | None] = mapped_column(ForeignKey("folios.id", ondelete="SET NULL"))
    kind: Mapped[str] = mapped_column(String(12))  # purchase | redemption | switch | sip
    amount: Mapped[Decimal | None] = mapped_column(Money)
    units: Mapped[Decimal | None] = mapped_column(Units)
    all_units: Mapped[bool] = mapped_column(Boolean, default=False)
    platform: Mapped[str] = mapped_column(String(4))  # BSE | NSE
    # placed → payment_pending → allotted, or rejected / cancelled
    status: Mapped[str] = mapped_column(String(16), default="placed")
    exchange_order_id: Mapped[str | None] = mapped_column(String(40))
    payment_mode: Mapped[str | None] = mapped_column(String(20))  # Netbanking | UPI | Mandate
    mandate_id: Mapped[int | None] = mapped_column(ForeignKey("mandates.id", ondelete="SET NULL"))
    sip_day: Mapped[int | None] = mapped_column(Integer)
    sip_installments: Mapped[int | None] = mapped_column(Integer)
    placed_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    placed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    remark: Mapped[str | None] = mapped_column(String(300))

    client: Mapped[Client] = relationship()
    scheme: Mapped[Scheme] = relationship(foreign_keys=[scheme_id])
    target_scheme: Mapped[Scheme | None] = relationship(foreign_keys=[target_scheme_id])


# ---------------------------------------------------------------- goals

class Goal(Base):
    __tablename__ = "goals"
    id: Mapped[int] = pk()
    client_id: Mapped[int] = fk("clients.id")
    kind: Mapped[str] = mapped_column(String(20))  # retirement | education | marriage | house | car | travel | other
    name: Mapped[str] = mapped_column(String(160))
    present_cost: Mapped[Decimal] = mapped_column(Money)  # what it costs today
    target_date: Mapped[date] = mapped_column(Date)
    inflation: Mapped[Decimal] = mapped_column(Numeric(5, 2), default=6)  # % a year
    expected_return: Mapped[Decimal] = mapped_column(Numeric(5, 2), default=12)  # % a year
    priority: Mapped[str] = mapped_column(String(8), default="Medium")
    status: Mapped[str] = mapped_column(String(10), default="active")  # active | achieved | dropped
    notes: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    client: Mapped[Client] = relationship()
    mappings: Mapped[list[GoalMapping]] = relationship(cascade="all, delete-orphan")


class GoalMapping(Base):
    """Part of a holding (folio + scheme) earmarked for a goal."""

    __tablename__ = "goal_mappings"
    __table_args__ = (UniqueConstraint("goal_id", "folio_id", "scheme_id"),)
    id: Mapped[int] = pk()
    goal_id: Mapped[int] = fk("goals.id")
    folio_id: Mapped[int] = fk("folios.id")
    scheme_id: Mapped[int] = fk("schemes.id")
    allocation_pct: Mapped[Decimal] = mapped_column(Numeric(5, 2), default=100)


# ---------------------------------------------------------------- RTA, brokerage

class RtaUpload(Base):
    __tablename__ = "rta_uploads"
    id: Mapped[int] = pk()
    firm_id: Mapped[int] = fk("firms.id")
    rta: Mapped[str] = mapped_column(String(10))  # CAMS | KFINTECH
    file_type: Mapped[str] = mapped_column(String(20), default="transactions")
    filename: Mapped[str] = mapped_column(String(200))
    source: Mapped[str] = mapped_column(String(10), default="manual")  # manual | mailback
    uploaded_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    uploaded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    total_rows: Mapped[int] = mapped_column(Integer, default=0)
    imported: Mapped[int] = mapped_column(Integer, default=0)
    duplicates: Mapped[int] = mapped_column(Integer, default=0)
    errors: Mapped[int] = mapped_column(Integer, default=0)
    new_clients: Mapped[int] = mapped_column(Integer, default=0)
    new_folios: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(12), default="processed")  # processed | partial | failed
    log: Mapped[list | None] = mapped_column(JSON)  # [{row, message}]


class Brokerage(Base):
    __tablename__ = "brokerage"
    __table_args__ = (Index("ix_brokerage_firm_month", "firm_id", "month"),)
    id: Mapped[int] = pk()
    firm_id: Mapped[int] = fk("firms.id")
    arn_id: Mapped[int | None] = mapped_column(ForeignKey("arns.id", ondelete="SET NULL"))
    amc_id: Mapped[int] = fk("amcs.id")
    scheme_id: Mapped[int | None] = mapped_column(ForeignKey("schemes.id", ondelete="SET NULL"))
    client_id: Mapped[int | None] = mapped_column(ForeignKey("clients.id", ondelete="SET NULL"))
    month: Mapped[date] = mapped_column(Date)  # first of the month
    kind: Mapped[str] = mapped_column(String(10), default="trail")  # trail | upfront
    aum: Mapped[Decimal | None] = mapped_column(Money)
    amount: Mapped[Decimal] = mapped_column(Money)
    source: Mapped[str] = mapped_column(String(10), default="seed", server_default="seed")  # seed | import
    batch_id: Mapped[int | None] = mapped_column(ForeignKey("brokerage_batches.id", ondelete="SET NULL"), index=True)


# ---------------------------------------------------------------- engagement

class Article(Base):
    """Library item. firm_id NULL means it ships with the product for every firm."""

    __tablename__ = "articles"
    id: Mapped[int] = pk()
    firm_id: Mapped[int | None] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), index=True)
    category: Mapped[str] = mapped_column(String(60))
    title: Mapped[str] = mapped_column(String(200))
    summary: Mapped[str | None] = mapped_column(String(400))
    body: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class MessageTemplate(Base):
    """Greeting or reminder. With auto_send on, the daily job sends it itself."""

    __tablename__ = "message_templates"
    id: Mapped[int] = pk()
    firm_id: Mapped[int] = fk("firms.id")
    occasion: Mapped[str] = mapped_column(String(20))  # birthday | anniversary | festival | sip_due | maturity
    name: Mapped[str] = mapped_column(String(120))
    channel: Mapped[str] = mapped_column(String(10), default="email")
    subject: Mapped[str] = mapped_column(String(200))
    body: Mapped[str] = mapped_column(Text)  # {{client_name}}, {{firm_name}} are filled in
    auto_send: Mapped[bool] = mapped_column(Boolean, default=False)
    days_before: Mapped[int] = mapped_column(Integer, default=0)
    festival_date: Mapped[date | None] = mapped_column(Date)


class Campaign(Base):
    __tablename__ = "campaigns"
    id: Mapped[int] = pk()
    firm_id: Mapped[int] = fk("firms.id")
    name: Mapped[str] = mapped_column(String(160))
    subject: Mapped[str] = mapped_column(String(200))
    body: Mapped[str] = mapped_column(Text)
    channel: Mapped[str] = mapped_column(String(10), default="email")
    audience: Mapped[dict | None] = mapped_column(JSON)  # {"all": true} | {"client_ids": [...]} | {"city": ..}
    article_id: Mapped[int | None] = mapped_column(ForeignKey("articles.id", ondelete="SET NULL"))
    status: Mapped[str] = mapped_column(String(10), default="draft")  # draft | sent
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Message(Base):
    """One message to one client; the delivery report reads this table."""

    __tablename__ = "messages"
    id: Mapped[int] = pk()
    firm_id: Mapped[int] = fk("firms.id")
    campaign_id: Mapped[int | None] = mapped_column(ForeignKey("campaigns.id", ondelete="SET NULL"), index=True)
    client_id: Mapped[int | None] = mapped_column(ForeignKey("clients.id", ondelete="SET NULL"), index=True)
    kind: Mapped[str] = mapped_column(String(12))  # campaign | greeting | reminder | report
    channel: Mapped[str] = mapped_column(String(10), default="email")
    to_address: Mapped[str | None] = mapped_column(String(200))
    subject: Mapped[str] = mapped_column(String(200))
    body: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(10), default="queued")  # queued | sent | delivered | opened | bounced | failed
    error: Mapped[str | None] = mapped_column(String(300))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    client: Mapped[Client | None] = relationship()


class News(Base):
    __tablename__ = "news"
    id: Mapped[int] = pk()
    # NULL = shipped with the product (every firm reads it, none can change it)
    firm_id: Mapped[int | None] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), index=True)
    title: Mapped[str] = mapped_column(String(300))
    source: Mapped[str | None] = mapped_column(String(120))
    url: Mapped[str | None] = mapped_column(String(500))
    summary: Mapped[str | None] = mapped_column(Text)
    category: Mapped[str] = mapped_column(String(20), default="market")  # market | insight
    published_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class PortfolioSync(Base):
    """One "fetch my portfolio with an OTP" request. The OTP itself is never stored:
    the provider sends it and checks it."""

    __tablename__ = "portfolio_syncs"
    id: Mapped[int] = pk()
    firm_id: Mapped[int] = fk("firms.id")
    client_id: Mapped[int] = fk("clients.id")
    requested_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    provider: Mapped[str] = mapped_column(String(20))  # mock | mfcentral | aa
    provider_ref: Mapped[str | None] = mapped_column(String(120))
    sent_to: Mapped[str] = mapped_column(String(80))  # masked mobile or email
    status: Mapped[str] = mapped_column(String(12), default="otp_sent")  # otp_sent | done | failed | expired
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    result: Mapped[dict | None] = mapped_column(JSON)  # import counts, or the error shown


# tables added by feature packages (api/app/model_parts/<package>.py)
from . import model_parts  # noqa: E402,F401
