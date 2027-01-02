from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import DateTime, ForeignKey, Index, String, event, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Mapped, ORMExecuteState, Session, mapped_column
from sqlalchemy.sql.dml import Delete, Update

from app.db.base import Base


class AuditImmutabilityError(RuntimeError):
    """Raised when application code attempts to modify or delete an AuditEvent."""


class AuditEvent(Base):
    """Append-only security and lifecycle audit record.

    Never store plaintext secrets, passwords, session tokens, CSRF tokens,
    audio bytes, or full transcript text inside ``metadata_json``.
    """

    __tablename__ = "audit_events"
    __table_args__ = (
        Index("ix_audit_events_workspace_created", "workspace_id", "created_at"),
        Index("ix_audit_events_actor_id", "actor_id"),
        Index("ix_audit_events_event_type", "event_type"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=True
    )
    actor_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    event_type: Mapped[str] = mapped_column(String(80), nullable=False)
    resource_type: Mapped[str] = mapped_column(String(64), nullable=False)
    resource_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    ip_address: Mapped[str | None] = mapped_column(String(64), nullable=True)
    metadata_json: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


@event.listens_for(AuditEvent, "before_update")
def _prevent_audit_event_update(_mapper: Any, _connection: Any, _target: AuditEvent) -> None:
    raise AuditImmutabilityError("Audit events are append-only and cannot be updated.")


@event.listens_for(AuditEvent, "before_delete")
def _prevent_audit_event_delete(_mapper: Any, _connection: Any, _target: AuditEvent) -> None:
    raise AuditImmutabilityError("Audit events are append-only and cannot be deleted.")


def _targets_audit_events_table(target: Any, _seen: set[int] | None = None) -> bool:
    """Recursively unwrap SQLAlchemy Alias/CTE/Subquery/mapper wrappers."""
    if target is None:
        return False
    seen = set() if _seen is None else _seen
    obj_id = id(target)
    if obj_id in seen:
        return False
    seen.add(obj_id)

    element = getattr(target, "element", None)
    if element is not None:
        return _targets_audit_events_table(element, seen)

    for attr in ("original", "local_table", "persist_selectable"):
        inner = getattr(target, attr, None)
        if inner is not None and inner is not target and _targets_audit_events_table(inner, seen):
            return True

    name = getattr(target, "name", None)
    return bool(name == AuditEvent.__tablename__ and getattr(target, "is_selectable", False))


@event.listens_for(Session, "do_orm_execute")
def _prevent_audit_event_bulk_mutation(execute_state: ORMExecuteState) -> None:
    if not (execute_state.is_update or execute_state.is_delete):
        return
    stmt = execute_state.statement
    target_table = getattr(stmt, "table", None)
    if _targets_audit_events_table(target_table):
        raise AuditImmutabilityError(
            "Audit events are append-only and cannot be modified or deleted."
        )


@event.listens_for(Engine, "before_execute")
def _prevent_audit_event_engine_mutation(
    _conn: Any,
    clauseelement: Any,
    _multiparams: Any,
    _params: Any,
    _execution_options: Any,
) -> None:
    """Block Core/bulk Update and Delete DML (including bulk_update_mappings and aliases).

    Covers SQLAlchemy execution paths that bypass ``Session.do_orm_execute`` and
    ORM ``before_update``/``before_delete`` hooks. Raw SQL text, external DB
    clients, ``TRUNCATE``, and workspace ``ON DELETE CASCADE`` still require a
    database-level trigger/role migration to be blocked unconditionally.
    """
    if isinstance(clauseelement, (Update, Delete)):
        target_table = getattr(clauseelement, "table", None)
        if _targets_audit_events_table(target_table):
            raise AuditImmutabilityError(
                "Audit events are append-only and cannot be modified or deleted."
            )
