from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.deps import AuthContext, get_auth_context, require_workspace_access
from app.db.session import get_db_session
from app.models.audit import AuditEvent
from app.schemas.audit import AuditEventResponse

router = APIRouter(prefix="/workspaces", tags=["audit"])


@router.get("/{workspace_id}/audit-events", response_model=list[AuditEventResponse])
def list_audit_events(
    workspace_id: uuid.UUID,
    limit: int = Query(default=50, ge=1, le=200),
    auth: AuthContext = Depends(get_auth_context),
    db: Session = Depends(get_db_session),
) -> list[AuditEventResponse]:
    require_workspace_access(db, workspace_id=workspace_id, user_id=auth.user.id, min_role="owner")
    rows = (
        db.execute(
            select(AuditEvent)
            .where(AuditEvent.workspace_id == workspace_id)
            .order_by(AuditEvent.created_at.desc())
            .limit(limit)
        )
        .scalars()
        .all()
    )
    return [AuditEventResponse.model_validate(row) for row in rows]
