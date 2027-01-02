from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from app.models.audit import AuditEvent
from app.schemas.common import ResponseModel
from app.services.audit import (
    ActorType,
    AuditOutcome,
    resolve_audit_envelope,
    sanitize_audit_metadata_for_read,
    sanitize_ip_address,
)


class AuditEventResponse(ResponseModel):
    id: uuid.UUID
    workspace_id: uuid.UUID | None
    actor_id: uuid.UUID | None
    actor_type: ActorType
    event_type: str
    resource_type: str
    resource_id: uuid.UUID | None
    outcome: AuditOutcome
    request_id: str | None
    ip_address: str | None
    metadata_json: dict[str, Any] | None
    created_at: datetime

    @classmethod
    def from_model(cls, row: AuditEvent) -> AuditEventResponse:
        actor_type, outcome, request_id = resolve_audit_envelope(row)
        return cls(
            id=row.id,
            workspace_id=row.workspace_id,
            actor_id=row.actor_id,
            actor_type=actor_type,
            event_type=row.event_type,
            resource_type=row.resource_type,
            resource_id=row.resource_id,
            outcome=outcome,
            request_id=request_id,
            ip_address=sanitize_ip_address(row.ip_address),
            metadata_json=sanitize_audit_metadata_for_read(row.metadata_json),
            created_at=row.created_at,
        )
