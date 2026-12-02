"""Self-serve agent signup (package P32).

- `signup_applications`: one row per firm that signed itself up. The firm, its partner login and its
  ARN are made at signup (the firm switched off, `firms.status = 'pending_review'`); this row keeps
  what the owner reviews and where the application stands:
      email_sent      the form was sent; the verify link is in the applicant's inbox
      verified        the email is proved; the ARN card is still to come
      pending_review  the ARN card is uploaded; the platform owner decides
      approved        the firm is switched on with a trial
      rejected        refused with a reason (emailed); the firm stays off and its ARN is freed
  An ARN is held by at most one application that is not rejected (`uq_signup_applications_arn_open`,
  on `arn_key`: the digits without leading zeros, so ARN-012345 and ARN-12345 are the same ARN, as the
  registrar and brokerage matchers treat them), and by no other firm (checked in app/services/signup.py).
  `upload_token_hash` is the SHA-256 of the short-lived token the applicant's browser gets after
  verifying, which is the only way to upload the ARN card (there is no session before approval).
- `signup_attempts`: signups, resends and failed resumes per caller address (hashed), for the
  per-IP throttle. Rows older than a day are deleted as new ones come in.
- `onboarding_skips`: checklist steps a firm chose to skip on /onboarding.

Every row goes with its firm (ON DELETE CASCADE); `signup_attempts` holds no personal data.
"""

from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import CheckConstraint, Date, DateTime, ForeignKey, Index, Integer, String, Text, func, text
from sqlalchemy.orm import Mapped, mapped_column

from ..db import Base

APPLICATION_STATES = ("email_sent", "verified", "pending_review", "approved", "rejected")
ONBOARDING_ITEMS = ("branding", "arns", "rta_passwords", "inbound_mailbox", "first_upload", "invite_staff", "investor_invites")


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


class SignupApplication(Base):
    __tablename__ = "signup_applications"
    __table_args__ = (
        CheckConstraint(_in("status", APPLICATION_STATES), name="ck_signup_applications_status"),
        Index("uq_signup_applications_arn_open", "arn_key", unique=True, postgresql_where=text("status <> 'rejected'")),
        Index("ix_signup_applications_status", "status", "submitted_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), unique=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    status: Mapped[str] = mapped_column(String(16), default="email_sent", server_default="email_sent")
    mobile: Mapped[str] = mapped_column(String(20))
    state_code: Mapped[str] = mapped_column(String(2))  # GST state code, "27" for Maharashtra
    gstin: Mapped[str | None] = mapped_column(String(15))
    arn_code: Mapped[str] = mapped_column(String(20))  # as the applicant wrote it, "ARN-012345"
    arn_key: Mapped[str] = mapped_column(String(10))  # "12345": services/signup.arn_key
    arn_valid_till: Mapped[date] = mapped_column(Date)
    euin: Mapped[str | None] = mapped_column(String(20))
    arn_card_file_id: Mapped[int | None] = mapped_column(ForeignKey("stored_files.id", ondelete="SET NULL"))
    upload_token_hash: Mapped[str | None] = mapped_column(String(64), unique=True)
    upload_token_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ip: Mapped[str | None] = mapped_column(String(64))
    user_agent: Mapped[str | None] = mapped_column(String(300))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    decided_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    reject_reason: Mapped[str | None] = mapped_column(Text)


class SignupAttempt(Base):
    __tablename__ = "signup_attempts"
    __table_args__ = (Index("ix_signup_attempts_key", "ip_hash", "kind", "at"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    ip_hash: Mapped[str] = mapped_column(String(64))
    kind: Mapped[str] = mapped_column(String(12))  # signup | resend | resume
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class OnboardingSkip(Base):
    __tablename__ = "onboarding_skips"
    __table_args__ = (CheckConstraint(_in("item", ONBOARDING_ITEMS), name="ck_onboarding_skips_item"),)

    firm_id: Mapped[int] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), primary_key=True)
    item: Mapped[str] = mapped_column(String(20), primary_key=True)
    by_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
