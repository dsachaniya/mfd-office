"""Team hierarchy (package P37): branches, sub-brokers, relationship managers, custom roles and
which clients each person looks after.

- `branches`            a firm's offices.
- `sub_brokers`         people who bring business under the firm's ARN; `code` is the sub-broker
                        code the registrars print (CAMS/KFintech SUBBROK), so clients can be matched.
- `access_roles`        custom roles: view, edit, delete and export rights per menu (app/services/access.py).
- `team_profiles`       one row per office login that has a branch, a custom role, a sub-broker link
                        or a visibility other than its role's default.
- `client_assignments`  one row per assigned client: its RM, sub-broker and branch. Goes with the client
                        (ON DELETE CASCADE) and holds no personal data of its own.

User.role carries the kind of login: partner | staff | rm | subbroker (and client, owner).
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import JSON, Boolean, DateTime, ForeignKey, Integer, String, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base

SCOPES = ("all", "branch", "own")
ASSIGN_SOURCES = ("manual", "code", "created")


class Branch(Base):
    __tablename__ = "branches"
    __table_args__ = (UniqueConstraint("firm_id", "name", name="uq_branches_firm_name"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(120))
    code: Mapped[str | None] = mapped_column(String(20))
    city: Mapped[str | None] = mapped_column(String(80))
    head_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class SubBroker(Base):
    __tablename__ = "sub_brokers"
    __table_args__ = (UniqueConstraint("firm_id", "code", name="uq_sub_brokers_firm_code"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), index=True)
    code: Mapped[str] = mapped_column(String(30))  # registrar SUBBROK code, upper case
    name: Mapped[str] = mapped_column(String(160))
    arn_code: Mapped[str | None] = mapped_column(String(20))  # the sub-broker's own ARN, when they have one
    euin: Mapped[str | None] = mapped_column(String(20))
    branch_id: Mapped[int | None] = mapped_column(ForeignKey("branches.id", ondelete="SET NULL"), index=True)
    rm_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), index=True)  # the RM who looks after them
    user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))  # their own login, if any
    email: Mapped[str | None] = mapped_column(String(200))
    mobile: Mapped[str | None] = mapped_column(String(20))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class AccessRole(Base):
    __tablename__ = "access_roles"
    __table_args__ = (UniqueConstraint("firm_id", "name", name="uq_access_roles_firm_name"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(80))
    description: Mapped[str | None] = mapped_column(String(200))
    perms: Mapped[dict] = mapped_column(JSON, default=dict)  # {"clients": ["view", "edit"], ...}
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class TeamProfile(Base):
    __tablename__ = "team_profiles"
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), index=True)
    access_role_id: Mapped[int | None] = mapped_column(ForeignKey("access_roles.id", ondelete="SET NULL"), index=True)
    branch_id: Mapped[int | None] = mapped_column(ForeignKey("branches.id", ondelete="SET NULL"), index=True)
    sub_broker_id: Mapped[int | None] = mapped_column(ForeignKey("sub_brokers.id", ondelete="SET NULL"))
    scope: Mapped[str | None] = mapped_column(String(8))  # all | branch | own; NULL = the role's default
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())


class ClientAssignment(Base):
    __tablename__ = "client_assignments"
    client_id: Mapped[int] = mapped_column(ForeignKey("clients.id", ondelete="CASCADE"), primary_key=True)
    firm_id: Mapped[int] = mapped_column(ForeignKey("firms.id", ondelete="CASCADE"), index=True)
    rm_user_id: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"), index=True)
    sub_broker_id: Mapped[int | None] = mapped_column(ForeignKey("sub_brokers.id", ondelete="SET NULL"), index=True)
    branch_id: Mapped[int | None] = mapped_column(ForeignKey("branches.id", ondelete="SET NULL"), index=True)
    source: Mapped[str] = mapped_column(String(10), default="manual", server_default="manual")  # manual | code | created
    assigned_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    assigned_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    client = relationship("Client")
