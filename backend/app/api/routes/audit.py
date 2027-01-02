from __future__ import annotations

import uuid
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, Query, Response
from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session

from app.api.deps import AuthContext, get_auth_context, require_workspace_access
from app.core.errors import AppError
from app.db.session import get_db_session
from app.models.audit import AuditEvent
from app.schemas.audit import AuditEventResponse
from app.services.audit import (
    ActorType,
    AuditOutcome,
    sanitize_request_id,
    validate_event_type,
    validate_resource_type,
)

router = APIRouter(prefix="/workspaces", tags=["audit"])

_LEGACY_FAILED_EVENTS = ("auth.login_failed", "job.failed", "job.retry_scheduled")
_LEGACY_DENIED_EVENTS = ("security.access_denied", "security.csrf_failed")


@router.get("/{workspace_id}/audit-events", response_model=list[AuditEventResponse])
def list_audit_events(
    workspace_id: uuid.UUID,
    response: Response,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0, le=10000),
    event_type: str | None = Query(default=None, max_length=80),
    resource_type: str | None = Query(default=None, max_length=64),
    resource_id: uuid.UUID | None = Query(default=None),
    actor_id: uuid.UUID | None = Query(default=None),
    actor_type: ActorType | None = Query(default=None),
    outcome: AuditOutcome | None = Query(default=None),
    request_id: str | None = Query(default=None, max_length=64),
    date_from: datetime | None = Query(default=None),
    date_to: datetime | None = Query(default=None),
    auth: AuthContext = Depends(get_auth_context),
    db: Session = Depends(get_db_session),
) -> list[AuditEventResponse]:
    """List workspace-scoped audit events (owner-only, stable ordering, sanitized metadata)."""
    require_workspace_access(db, workspace_id=workspace_id, user_id=auth.user.id, min_role="owner")

    if date_from is not None and date_from.tzinfo is None:
        date_from = date_from.replace(tzinfo=UTC)
    if date_to is not None and date_to.tzinfo is None:
        date_to = date_to.replace(tzinfo=UTC)
    if date_from is not None and date_to is not None and date_from > date_to:
        raise AppError(
            status_code=422,
            code="invalid_date_range",
            message="'date_from' must be earlier than or equal to 'date_to'.",
        )

    filters = [AuditEvent.workspace_id == workspace_id]
    if event_type is not None:
        try:
            validated_event = validate_event_type(event_type)
        except ValueError as exc:
            raise AppError(
                status_code=422,
                code="invalid_event_type",
                message="Invalid event_type filter format.",
            ) from exc
        filters.append(AuditEvent.event_type == validated_event)

    if resource_type is not None:
        try:
            validated_resource = validate_resource_type(resource_type)
        except ValueError as exc:
            raise AppError(
                status_code=422,
                code="invalid_resource_type",
                message="Invalid resource_type filter format.",
            ) from exc
        filters.append(AuditEvent.resource_type == validated_resource)

    if resource_id is not None:
        filters.append(AuditEvent.resource_id == resource_id)
    if actor_id is not None:
        filters.append(AuditEvent.actor_id == actor_id)

    if actor_type is not None:
        meta_actor = AuditEvent.metadata_json["actor_type"].astext
        if actor_type == "user":
            filters.append(
                or_(
                    meta_actor == "user",
                    and_(meta_actor.is_(None), AuditEvent.actor_id.is_not(None)),
                )
            )
        elif actor_type == "anonymous":
            filters.append(
                or_(
                    meta_actor == "anonymous",
                    and_(
                        meta_actor.is_(None),
                        AuditEvent.actor_id.is_(None),
                        AuditEvent.event_type == "auth.login_failed",
                    ),
                )
            )
        else:
            filters.append(
                or_(
                    meta_actor == "system",
                    and_(
                        meta_actor.is_(None),
                        AuditEvent.actor_id.is_(None),
                        AuditEvent.event_type != "auth.login_failed",
                    ),
                )
            )

    if outcome is not None:
        meta_outcome = AuditEvent.metadata_json["outcome"].astext
        if outcome == "failed":
            filters.append(
                or_(
                    meta_outcome == "failed",
                    and_(meta_outcome.is_(None), AuditEvent.event_type.in_(_LEGACY_FAILED_EVENTS)),
                )
            )
        elif outcome == "denied":
            filters.append(
                or_(
                    meta_outcome == "denied",
                    and_(meta_outcome.is_(None), AuditEvent.event_type.in_(_LEGACY_DENIED_EVENTS)),
                )
            )
        else:
            filters.append(
                or_(
                    meta_outcome == "succeeded",
                    and_(
                        meta_outcome.is_(None),
                        AuditEvent.event_type.notin_(_LEGACY_FAILED_EVENTS + _LEGACY_DENIED_EVENTS),
                    ),
                )
            )

    if request_id is not None:
        sanitized_rid = sanitize_request_id(request_id)
        if sanitized_rid is None:
            raise AppError(
                status_code=422,
                code="invalid_request_id",
                message="Invalid request_id filter format.",
            )
        filters.append(AuditEvent.metadata_json["request_id"].astext == sanitized_rid)

    if date_from is not None:
        filters.append(AuditEvent.created_at >= date_from)
    if date_to is not None:
        filters.append(AuditEvent.created_at <= date_to)

    total = int(
        db.execute(select(func.count()).select_from(AuditEvent).where(*filters)).scalar_one()
    )
    response.headers["X-Total-Count"] = str(total)

    rows = (
        db.execute(
            select(AuditEvent)
            .where(*filters)
            .order_by(AuditEvent.created_at.desc(), AuditEvent.id.desc())
            .limit(limit)
            .offset(offset)
        )
        .scalars()
        .all()
    )
    return [AuditEventResponse.from_model(row) for row in rows]
