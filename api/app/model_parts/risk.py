"""Risk profiling tables (package P40).

- risk_questionnaires: the firm's own scored questionnaire, at most one per firm. With no row the
  built-in default (services/risk.DEFAULT_QUESTIONS) is used. `questions` is a list of
  {"key", "text", "options": [{"label", "score"}]}; `bands` maps the total score to the five
  profiles ([{"profile", "min"}], lowest first). `version` goes up on every save.
- risk_assessments: one questionnaire sent to or answered by a client. A request ("requested")
  is the link the office sent; it becomes "submitted" when the investor answers, or "cancelled".
  A submission keeps a copy of the questions it answered, so editing the questionnaire later
  never changes an old score. `valid_until` is when the profile is due for review.
- risk_models: the firm's model portfolio for one profile, as weights (percent) per allocation
  bucket (services/risk.BUCKETS). With no row the built-in default for the profile is used.
"""

from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import JSON, Date, DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base

ASSESSMENT_STATUSES = ("requested", "submitted", "cancelled")


class RiskQuestionnaire(Base):
    __tablename__ = "risk_questionnaires"
    __table_args__ = (UniqueConstraint("firm_id", name="uq_risk_questionnaires_firm"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), index=True)
    title: Mapped[str] = mapped_column(String(160))
    questions: Mapped[list] = mapped_column(JSON)
    bands: Mapped[list] = mapped_column(JSON)
    review_months: Mapped[int] = mapped_column(Integer, default=12, server_default="12")
    version: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    updated_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class RiskAssessment(Base):
    __tablename__ = "risk_assessments"
    __table_args__ = (Index("ix_risk_assessments_firm_client", "firm_id", "client_id"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), index=True)
    # goes with the client when they are erased
    client_id: Mapped[int] = mapped_column(ForeignKey("clients.id", ondelete="CASCADE"), index=True)
    status: Mapped[str] = mapped_column(String(12), default="requested")  # requested | submitted | cancelled
    requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    requested_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    submitted_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    filled_by: Mapped[str | None] = mapped_column(String(10))  # investor | office
    questionnaire_version: Mapped[int | None] = mapped_column(Integer)
    questions: Mapped[list | None] = mapped_column(JSON)  # the questions answered, as they were then
    answers: Mapped[dict | None] = mapped_column(JSON)  # question key -> chosen option's index
    score: Mapped[int | None] = mapped_column(Integer)
    max_score: Mapped[int | None] = mapped_column(Integer)
    profile: Mapped[str | None] = mapped_column(String(30))
    valid_until: Mapped[date | None] = mapped_column(Date)
    notes: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class RiskModel(Base):
    __tablename__ = "risk_models"
    __table_args__ = (UniqueConstraint("firm_id", "profile", name="uq_risk_models_firm_profile"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), index=True)
    profile: Mapped[str] = mapped_column(String(30))
    weights: Mapped[dict] = mapped_column(JSON)  # bucket key -> percent, adding up to 100
    notes: Mapped[str | None] = mapped_column(Text)
    updated_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())
