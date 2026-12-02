"""RTA level 3: a firm's registrar mailback credentials, its mailback schedules and the request log.

- `rta_credentials`: one row per firm and registrar (CAMS, KFINTECH). Every value a person types is
  encrypted at rest (`EncryptedString`): the registered email, the CAMS mailback password, the KFintech
  DSS user id and password and the zip (self-extraction) password. The API never sends one back; it
  says only which are saved and shows the email masked. Saving needs a consent tick, kept with the
  time, the person and the wording's version.
- `mailback_schedules`: which reports to ask for, daily (weekdays) or weekly, at what time of day
  (IST), covering a rolling window of the last N business days.
- `mailback_requests`: one row per report asked for: the registrar's reference, its status, when the
  file is expected, and the upload it arrived as. A request with no file 36 hours on is overdue.
  `simulated` marks every request made by the mock adapter (and the file and upload it delivers).
"""

from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    SmallInteger,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from ..crypto import EncryptedString
from ..db import Base

MAILBACK_RTAS = ("CAMS", "KFINTECH")
FREQUENCIES = ("daily", "weekly")
REQUEST_STATUSES = ("requested", "arrived", "overdue", "failed", "not_enabled")


class RtaCredential(Base):
    __tablename__ = "rta_credentials"
    __table_args__ = (
        UniqueConstraint("firm_id", "rta", name="uq_rta_credentials_firm_rta"),
        CheckConstraint("rta IN ('CAMS', 'KFINTECH')", name="ck_rta_credentials_rta"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), index=True)
    rta: Mapped[str] = mapped_column(String(10))
    registered_email: Mapped[str | None] = mapped_column(EncryptedString(254))
    mailback_password: Mapped[str | None] = mapped_column(EncryptedString(200))  # CAMS
    dss_user_id: Mapped[str | None] = mapped_column(EncryptedString(120))  # KFintech DSS
    dss_password: Mapped[str | None] = mapped_column(EncryptedString(200))  # KFintech DSS
    zip_password: Mapped[str | None] = mapped_column(EncryptedString(200))  # self-extraction password
    consent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    consent_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    consent_version: Mapped[str | None] = mapped_column(String(20))
    updated_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class MailbackSchedule(Base):
    __tablename__ = "mailback_schedules"
    __table_args__ = (
        CheckConstraint("rta IN ('CAMS', 'KFINTECH')", name="ck_mailback_schedules_rta"),
        CheckConstraint("frequency IN ('daily', 'weekly')", name="ck_mailback_schedules_frequency"),
        CheckConstraint("window_days BETWEEN 1 AND 30", name="ck_mailback_schedules_window"),
        Index("ix_mailback_schedules_due", "next_run_at", postgresql_where="enabled"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), index=True)
    rta: Mapped[str] = mapped_column(String(10))
    reports: Mapped[list] = mapped_column(JSON, default=list)  # report codes, see services/mailback_schedule.REPORTS
    frequency: Mapped[str] = mapped_column(String(10), default="daily")
    weekday: Mapped[int | None] = mapped_column(SmallInteger)  # 0 Monday … 6 Sunday, for weekly
    time_of_day: Mapped[str] = mapped_column(String(5), default="21:00")  # HH:MM, IST
    window_days: Mapped[int] = mapped_column(SmallInteger, default=3)  # the last N business days
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    next_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class MailbackRequest(Base):
    __tablename__ = "mailback_requests"
    __table_args__ = (
        CheckConstraint("status IN ('requested', 'arrived', 'overdue', 'failed', 'not_enabled')",
                        name="ck_mailback_requests_status"),
        CheckConstraint("mode IN ('mock', 'live', 'off')", name="ck_mailback_requests_mode"),
        # one request per schedule run and report, so a repeated job cannot ask twice
        UniqueConstraint("dedupe_key", name="uq_mailback_requests_dedupe"),
        Index("ix_mailback_requests_firm_open", "firm_id", "status"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), index=True)
    schedule_id: Mapped[int | None] = mapped_column(ForeignKey("mailback_schedules.id", ondelete="SET NULL"), index=True)
    rta: Mapped[str] = mapped_column(String(10))
    report: Mapped[str] = mapped_column(String(12))
    period_from: Mapped[date] = mapped_column(Date)
    period_to: Mapped[date] = mapped_column(Date)
    mode: Mapped[str] = mapped_column(String(6))
    simulated: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    reference: Mapped[str | None] = mapped_column(String(80))
    status: Mapped[str] = mapped_column(String(12), default="requested")
    message: Mapped[str | None] = mapped_column(String(400))
    dedupe_key: Mapped[str] = mapped_column(String(160))
    requested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    expected_by: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    arrived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    overdue_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    upload_id: Mapped[int | None] = mapped_column(ForeignKey("rta_uploads.id", ondelete="SET NULL"))
    stored_file_id: Mapped[int | None] = mapped_column(ForeignKey("stored_files.id", ondelete="SET NULL"))
    password_id: Mapped[int | None] = mapped_column(ForeignKey("rta_passwords.id", ondelete="SET NULL"))
    created_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    details: Mapped[dict | None] = mapped_column(JSON)  # options sent (exclude TICOB), match notes
