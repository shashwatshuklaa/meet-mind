from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy.orm import Session

from app.models.audit import AuditEvent


def record_audit_event(
    db: Session,
    *,
    event_type: str,
    resource_type: str,
    workspace_id: uuid.UUID | None = None,
    actor_id: uuid.UUID | None = None,
    resource_id: uuid.UUID | None = None,
    ip_address: str | None = None,
    metadata: dict[str, Any] | None = None,
) -> AuditEvent:
    """Append an audit event within the caller's database transaction.

    Callers must never pass plaintext passwords, tokens, audio bytes, or raw
    transcript content in ``metadata``.
    """
    event = AuditEvent(
        workspace_id=workspace_id,
        actor_id=actor_id,
        event_type=event_type,
        resource_type=resource_type,
        resource_id=resource_id,
        ip_address=ip_address[:64] if ip_address else None,
        metadata_json=metadata,
    )
    db.add(event)
    return event
