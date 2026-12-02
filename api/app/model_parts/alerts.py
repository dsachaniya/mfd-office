"""Alerts: what the office (or the platform owner) should act on, found each morning by the
providers in app/services/alerts/providers.

- `alerts` holds one row per thing to act on. `dedupe_key` is unique within a firm (and among the
  platform's own alerts, whose firm_id is NULL), so a provider finding the same thing on every run
  keeps one row. State: open → snoozed (until a date, then open again) → done. A row closed by the
  engine because its condition went away has resolution "auto"; one closed because its rule was
  switched off has "off"; one the office closed has "user".
  `cleared_at` notes that the condition went away while the row stayed snoozed or done, so it opens
  again if the condition comes back.
- `alert_rules` holds a firm's changes to a rule (on/off and thresholds); a rule with no row uses
  the defaults in its provider.
- `alert_prefs` holds each office member's morning email choice and the day it was last sent.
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
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from ..db import Base

ALERT_STATES = ("open", "snoozed", "done")
ALERT_SEVERITIES = ("info", "warning", "critical")
DIGEST_CHOICES = ("all", "mine", "off")


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


class Alert(Base):
    __tablename__ = "alerts"
    __table_args__ = (
        CheckConstraint(_in("state", ALERT_STATES), name="ck_alerts_state"),
        CheckConstraint(_in("severity", ALERT_SEVERITIES), name="ck_alerts_severity"),
        Index("uq_alerts_firm_key", "firm_id", "dedupe_key", unique=True, postgresql_where=text("firm_id IS NOT NULL")),
        Index("uq_alerts_platform_key", "dedupe_key", unique=True, postgresql_where=text("firm_id IS NULL")),
        Index("ix_alerts_firm_state", "firm_id", "state"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    # NULL for the platform owner's own alerts (dead jobs, late NAVs, failing mail)
    firm_id: Mapped[int | None] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), index=True)
    client_id: Mapped[int | None] = mapped_column(ForeignKey("clients.id", ondelete="CASCADE"), index=True)
    arn_id: Mapped[int | None] = mapped_column(ForeignKey("arns.id", ondelete="SET NULL"), index=True)
    kind: Mapped[str] = mapped_column(String(30))
    severity: Mapped[str] = mapped_column(String(10), default="warning", server_default="warning")
    dedupe_key: Mapped[str] = mapped_column(String(200))
    title: Mapped[str] = mapped_column(String(300))
    detail: Mapped[str | None] = mapped_column(Text)
    due_on: Mapped[date | None] = mapped_column(Date)
    state: Mapped[str] = mapped_column(String(10), default="open", server_default="open")
    snoozed_until: Mapped[date | None] = mapped_column(Date)
    assignee_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), index=True)
    payload: Mapped[dict | None] = mapped_column(JSON)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    cleared_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    done_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    done_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    resolution: Mapped[str | None] = mapped_column(String(8))  # user | auto | off
    investor_mailed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class AlertRule(Base):
    __tablename__ = "alert_rules"
    __table_args__ = (UniqueConstraint("firm_id", "kind", name="uq_alert_rules_firm_kind"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(String(30))
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    params: Mapped[dict | None] = mapped_column(JSON)  # only the values changed from the defaults
    updated_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class AlertPref(Base):
    __tablename__ = "alert_prefs"
    __table_args__ = (CheckConstraint(_in("digest", DIGEST_CHOICES), name="ck_alert_prefs_digest"),)

    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), index=True)
    digest: Mapped[str] = mapped_column(String(8), default="all", server_default="all")
    last_digest_on: Mapped[date | None] = mapped_column(Date)  # the Indian date of the last morning email
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())
