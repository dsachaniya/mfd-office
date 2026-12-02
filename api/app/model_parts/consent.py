"""DPDP notice and consent (app/services/consent.py runs it).

- `consent_notices`: each version of a firm's privacy notice to its investors, built from the
  platform template with the firm's name, its grievance contact and the purposes. A version is
  never changed once published; a change is a new version, and a new version asks every
  investor again.
- `consents`: one row each time someone agrees to something:
  an investor (subject "client") to one purpose of a notice version, or a partner (subject
  "user") to the platform's Terms of Service or Data Processing Agreement for the firm.
  Rows are immutable apart from `withdrawn_at`, which is set once (a withdrawal, or a later
  row for the same purpose that replaces it: that row's `replaces_id` names this one). A purpose
  the investor left unticked is a row inserted with `withdrawn_at` equal to `given_at` (a refusal).
  At most one row per investor and purpose is open (uq_consents_open_client_purpose).

Database triggers hold both rules for whoever connects: `consent_notices` refuses every UPDATE;
`consents` refuses every UPDATE except setting `withdrawn_at` once, and both refuse DELETE unless
the firm (or, for an investor's row, the client) is gone, as when a firm or client is deleted
and the rows cascade, or the caller says `SET LOCAL consent.purge = 'on'`.

user_id and replaces_id are plain columns, not foreign keys: a record must outlive the login
that gave it, and SET NULL would be an update the trigger refuses.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    DDL,
    JSON,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    event,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from ..db import Base

# investors' purposes (from the firm's notice), then the partner's platform documents
NOTICE_PURPOSES = ("portfolio", "communications", "cas", "marketing")
TERMS_PURPOSES = ("terms", "dpa")
PURPOSES = NOTICE_PURPOSES + TERMS_PURPOSES
CHANNELS = ("web", "office", "email", "seed")


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


class ConsentNotice(Base):
    __tablename__ = "consent_notices"
    __table_args__ = (UniqueConstraint("firm_id", "version", name="uq_consent_notices_firm_version"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), index=True)
    version: Mapped[int] = mapped_column(Integer)  # 1, 2, 3 … per firm
    template_version: Mapped[str] = mapped_column(String(20))  # the platform template it was built from
    firm_name: Mapped[str] = mapped_column(String(160))
    grievance_name: Mapped[str | None] = mapped_column(String(160))
    grievance_email: Mapped[str | None] = mapped_column(String(200))
    grievance_phone: Mapped[str | None] = mapped_column(String(30))
    # [{"code", "label", "description", "required"}]
    purposes: Mapped[list] = mapped_column(JSON)
    # the words shown, exactly: [{"id", "heading", "body": [str]}]
    content: Mapped[list] = mapped_column(JSON)
    published_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    published_by: Mapped[int | None] = mapped_column(Integer)  # a user id; NULL when the platform built it


class Consent(Base):
    __tablename__ = "consents"
    __table_args__ = (
        CheckConstraint("subject_type IN ('client', 'user')", name="ck_consents_subject_type"),
        CheckConstraint(_in("purpose", PURPOSES), name="ck_consents_purpose"),
        CheckConstraint(_in("channel", CHANNELS), name="ck_consents_channel"),
        CheckConstraint(
            "(subject_type = 'client' AND client_id IS NOT NULL AND notice_id IS NOT NULL AND "
            + _in("purpose", NOTICE_PURPOSES) + ") OR "
            "(subject_type = 'user' AND user_id IS NOT NULL AND " + _in("purpose", TERMS_PURPOSES) + ")",
            name="ck_consents_subject",
        ),
        Index("ix_consents_client_purpose", "client_id", "purpose"),
        Index("ix_consents_firm_purpose", "firm_id", "purpose"),
        Index("ix_consents_open", "firm_id", "subject_type", "purpose", postgresql_where=text("withdrawn_at IS NULL")),
        # one open consent per investor and purpose (a double click or two tabs cannot make two)
        Index("uq_consents_open_client_purpose", "client_id", "purpose", unique=True,
              postgresql_where=text("subject_type = 'client' AND withdrawn_at IS NULL")),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), index=True)
    subject_type: Mapped[str] = mapped_column(String(8))  # client | user
    client_id: Mapped[int | None] = mapped_column(ForeignKey("clients.id", ondelete="CASCADE"))
    # the login that gave it (the investor's own, or the partner who accepted the Terms)
    user_id: Mapped[int | None] = mapped_column(Integer)
    notice_id: Mapped[int | None] = mapped_column(ForeignKey("consent_notices.id", ondelete="CASCADE"), index=True)
    # the firm notice's version number ("3"), or the platform Terms / DPA version ("2026-11-30")
    notice_version: Mapped[str] = mapped_column(String(40))
    purpose: Mapped[str] = mapped_column(String(16))
    given_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    withdrawn_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    channel: Mapped[str] = mapped_column(String(8))
    ip: Mapped[str | None] = mapped_column(String(45))
    user_agent: Mapped[str | None] = mapped_column(String(300))
    replaces_id: Mapped[int | None] = mapped_column(Integer)  # the earlier row for the same purpose this one ended


# The guards, also for the integrator's migration (op.execute(GUARD_SQL) / op.execute(DROP_GUARD_SQL)).
GUARD_SQL = """
CREATE OR REPLACE FUNCTION consent_notices_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        IF current_setting('consent.purge', true) = 'on'
           OR NOT EXISTS (SELECT 1 FROM firms WHERE id = OLD.firm_id) THEN
            RETURN OLD;
        END IF;
    END IF;
    RAISE EXCEPTION USING
        MESSAGE = 'consent_notices cannot be changed: ' || TG_OP || ' is not allowed',
        ERRCODE = 'insufficient_privilege';
END;
$$;
DROP TRIGGER IF EXISTS consent_notices_no_change ON consent_notices;
CREATE TRIGGER consent_notices_no_change BEFORE UPDATE OR DELETE ON consent_notices
    FOR EACH ROW EXECUTE FUNCTION consent_notices_guard();

CREATE OR REPLACE FUNCTION consents_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'UPDATE' THEN
        IF OLD.withdrawn_at IS NULL AND NEW.withdrawn_at IS NOT NULL
           AND (to_jsonb(NEW) - 'withdrawn_at') = (to_jsonb(OLD) - 'withdrawn_at') THEN
            RETURN NEW;
        END IF;
    ELSIF TG_OP = 'DELETE' THEN
        IF current_setting('consent.purge', true) = 'on'
           OR NOT EXISTS (SELECT 1 FROM firms WHERE id = OLD.firm_id)
           OR (OLD.client_id IS NOT NULL AND NOT EXISTS (SELECT 1 FROM clients WHERE id = OLD.client_id)) THEN
            RETURN OLD;
        END IF;
    END IF;
    RAISE EXCEPTION USING
        MESSAGE = 'consents are immutable apart from withdrawn_at: this ' || TG_OP || ' is not allowed',
        ERRCODE = 'insufficient_privilege';
END;
$$;
DROP TRIGGER IF EXISTS consents_no_change ON consents;
CREATE TRIGGER consents_no_change BEFORE UPDATE OR DELETE ON consents
    FOR EACH ROW EXECUTE FUNCTION consents_guard();
DROP TRIGGER IF EXISTS consents_no_truncate ON consents;
CREATE TRIGGER consents_no_truncate BEFORE TRUNCATE ON consents
    FOR EACH STATEMENT EXECUTE FUNCTION consents_guard();
"""

DROP_GUARD_SQL = """
DROP TRIGGER IF EXISTS consents_no_truncate ON consents;
DROP TRIGGER IF EXISTS consents_no_change ON consents;
DROP FUNCTION IF EXISTS consents_guard();
DROP TRIGGER IF EXISTS consent_notices_no_change ON consent_notices;
DROP FUNCTION IF EXISTS consent_notices_guard();
"""

# create_all (local development, tests) builds the guards with the second table.
event.listen(Consent.__table__, "after_create", DDL(GUARD_SQL).execute_if(dialect="postgresql"))
