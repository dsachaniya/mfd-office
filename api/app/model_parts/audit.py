"""The audit log: who did what, from where (app/audit.py writes it).

Rows are append-only. A database trigger refuses every UPDATE and TRUNCATE, and
every DELETE except the retention purge, which must say so with
`SET LOCAL audit.purge = 'on'` and may only remove rows older than a year
(app/jobs/handlers/audit.py). It holds whoever connects, the table's owner
included, so it does not depend on how the app role was granted.

firm_id and the user ids are plain columns, not foreign keys: the record must
outlive the firm, user or client it mentions, and a cascading delete could not
run against the trigger anyway.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import DDL, JSON, DateTime, Index, Integer, String, event, func
from sqlalchemy.orm import Mapped, mapped_column

from ..db import Base


class AuditEvent(Base):
    __tablename__ = "audit_events"
    __table_args__ = (
        Index("ix_audit_events_firm_at", "firm_id", "at"),
        Index("ix_audit_events_at", "at"),
        Index("ix_audit_events_actor_at", "actor_user_id", "at"),
        Index("ix_audit_events_entity", "entity", "entity_id"),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    # NULL for the platform owner's own actions and for sign-ins with an unknown email
    firm_id: Mapped[int | None] = mapped_column(Integer)
    actor_user_id: Mapped[int | None] = mapped_column(Integer)
    actor_role: Mapped[str | None] = mapped_column(String(12))
    # set when someone acted while signed in as another user
    impersonator_user_id: Mapped[int | None] = mapped_column(Integer)
    action: Mapped[str] = mapped_column(String(80))  # client.delete, auth.login, auth.login.failed …
    method: Mapped[str | None] = mapped_column(String(8))
    route: Mapped[str | None] = mapped_column(String(200))  # the template: /api/clients/{client_id}
    path: Mapped[str | None] = mapped_column(String(400))  # what was asked for: /api/clients/42
    params: Mapped[dict | None] = mapped_column(JSON)  # path parameters
    entity: Mapped[str | None] = mapped_column(String(60))
    entity_id: Mapped[str | None] = mapped_column(String(64))
    ip: Mapped[str | None] = mapped_column(String(45))
    user_agent: Mapped[str | None] = mapped_column(String(300))
    request_id: Mapped[str | None] = mapped_column(String(64), index=True)
    status_code: Mapped[int | None] = mapped_column(Integer)
    note: Mapped[str | None] = mapped_column(String(300))  # the error shown, for a failure
    body: Mapped[dict | list | None] = mapped_column(JSON)  # what was sent, with secrets taken out
    before: Mapped[dict | list | None] = mapped_column(JSON)
    after: Mapped[dict | list | None] = mapped_column(JSON)


# The guard, also for the integrator's migration (op.execute(GUARD_SQL) / op.execute(DROP_GUARD_SQL)).
MIN_RETENTION_DAYS = 365

GUARD_SQL = f"""
CREATE OR REPLACE FUNCTION audit_events_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE'
       AND current_setting('audit.purge', true) = 'on'
       AND OLD.at < now() - interval '{MIN_RETENTION_DAYS} days' THEN
        RETURN OLD;
    END IF;
    RAISE EXCEPTION USING
        MESSAGE = 'audit_events is append-only: ' || TG_OP || ' is not allowed',
        ERRCODE = 'insufficient_privilege';
END;
$$;
DROP TRIGGER IF EXISTS audit_events_no_change ON audit_events;
CREATE TRIGGER audit_events_no_change BEFORE UPDATE OR DELETE ON audit_events
    FOR EACH ROW EXECUTE FUNCTION audit_events_guard();
DROP TRIGGER IF EXISTS audit_events_no_truncate ON audit_events;
CREATE TRIGGER audit_events_no_truncate BEFORE TRUNCATE ON audit_events
    FOR EACH STATEMENT EXECUTE FUNCTION audit_events_guard();
"""

DROP_GUARD_SQL = """
DROP TRIGGER IF EXISTS audit_events_no_truncate ON audit_events;
DROP TRIGGER IF EXISTS audit_events_no_change ON audit_events;
DROP FUNCTION IF EXISTS audit_events_guard();
"""

# create_all (local development, tests) builds the guard with the table.
event.listen(AuditEvent.__table__, "after_create", DDL(GUARD_SQL).execute_if(dialect="postgresql"))
