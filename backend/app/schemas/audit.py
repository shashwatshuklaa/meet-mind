from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from app.schemas.common import ResponseModel


class AuditEventResponse(ResponseModel):
    id: uuid.UUID
    workspace_id: uuid.UUID | None
    actor_id: uuid.UUID | None
    event_type: str
    resource_type: str
    resource_id: uuid.UUID | None
    ip_address: str | None
    metadata_json: dict[str, Any] | None
    created_at: datetime
