from __future__ import annotations

import logging
import uuid

from fastapi import APIRouter, Depends, Query, Request, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from app.api.deps import (
    AuthContext,
    get_audio_storage,
    get_auth_context,
    get_client_ip,
    require_csrf,
    require_meeting_access,
    require_workspace_access,
)
from app.core.errors import AppError
from app.db.session import get_db_session
from app.models.meeting import AudioAsset, Meeting, Participant
from app.schemas.meeting import (
    MeetingCreateRequest,
    MeetingDetailResponse,
    MeetingListResponse,
    MeetingResponse,
    MeetingUpdateRequest,
    ParticipantCreateRequest,
    ParticipantResponse,
    ParticipantUpdateRequest,
)
from app.services.audit import record_audit_event
from app.services.storage import LocalAudioStorage

logger = logging.getLogger(__name__)
router = APIRouter(tags=["meetings"])


@router.get("/workspaces/{workspace_id}/meetings", response_model=MeetingListResponse)
def list_meetings(
    workspace_id: uuid.UUID,
    limit: int = Query(default=25, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    auth: AuthContext = Depends(get_auth_context),
    db: Session = Depends(get_db_session),
) -> MeetingListResponse:
    require_workspace_access(db, workspace_id=workspace_id, user_id=auth.user.id, min_role="viewer")
    total = int(
        db.execute(
            select(func.count())
            .select_from(Meeting)
            .where(Meeting.workspace_id == workspace_id, Meeting.deleted_at.is_(None))
        ).scalar_one()
    )
    rows = (
        db.execute(
            select(Meeting)
            .where(Meeting.workspace_id == workspace_id, Meeting.deleted_at.is_(None))
            .order_by(Meeting.created_at.desc())
            .limit(limit)
            .offset(offset)
        )
        .scalars()
        .all()
    )
    return MeetingListResponse(
        items=[MeetingResponse.model_validate(row) for row in rows],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.post(
    "/workspaces/{workspace_id}/meetings",
    response_model=MeetingResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_meeting(
    workspace_id: uuid.UUID,
    payload: MeetingCreateRequest,
    request: Request,
    auth: AuthContext = Depends(require_csrf),
    db: Session = Depends(get_db_session),
) -> MeetingResponse:
    workspace, _ = require_workspace_access(
        db, workspace_id=workspace_id, user_id=auth.user.id, min_role="editor"
    )
    meeting = Meeting(
        workspace_id=workspace.id,
        title=payload.title.strip(),
        description=payload.description.strip() if payload.description else None,
        language=payload.language.strip().lower(),
        recorded_at=payload.recorded_at,
        status="draft",
        created_by=auth.user.id,
    )
    db.add(meeting)
    db.flush()
    record_audit_event(
        db,
        event_type="meeting.created",
        resource_type="meeting",
        workspace_id=workspace.id,
        actor_id=auth.user.id,
        resource_id=meeting.id,
        ip_address=get_client_ip(request),
    )
    db.commit()
    db.refresh(meeting)
    return MeetingResponse.model_validate(meeting)


@router.get("/meetings/{meeting_id}", response_model=MeetingDetailResponse)
def get_meeting(
    meeting_id: uuid.UUID,
    auth: AuthContext = Depends(get_auth_context),
    db: Session = Depends(get_db_session),
) -> MeetingDetailResponse:
    require_meeting_access(db, meeting_id=meeting_id, user_id=auth.user.id, min_role="viewer")
    meeting = db.execute(
        select(Meeting)
        .options(selectinload(Meeting.participants), selectinload(Meeting.audio_assets))
        .where(Meeting.id == meeting_id, Meeting.deleted_at.is_(None))
    ).scalar_one()
    return MeetingDetailResponse.model_validate(meeting)


@router.patch("/meetings/{meeting_id}", response_model=MeetingResponse)
def update_meeting(
    meeting_id: uuid.UUID,
    payload: MeetingUpdateRequest,
    request: Request,
    auth: AuthContext = Depends(require_csrf),
    db: Session = Depends(get_db_session),
) -> MeetingResponse:
    meeting, workspace, _ = require_meeting_access(
        db, meeting_id=meeting_id, user_id=auth.user.id, min_role="editor"
    )
    fields_set = payload.model_fields_set
    if "title" in fields_set and payload.title is not None:
        meeting.title = payload.title.strip()
    if "description" in fields_set:
        meeting.description = payload.description.strip() if payload.description else None
    if "language" in fields_set and payload.language is not None:
        meeting.language = payload.language.strip().lower()
    if "recorded_at" in fields_set:
        meeting.recorded_at = payload.recorded_at
    if "status" in fields_set and payload.status is not None:
        meeting.status = payload.status

    record_audit_event(
        db,
        event_type="meeting.updated",
        resource_type="meeting",
        workspace_id=workspace.id,
        actor_id=auth.user.id,
        resource_id=meeting.id,
        ip_address=get_client_ip(request),
    )
    db.commit()
    db.refresh(meeting)
    return MeetingResponse.model_validate(meeting)


@router.delete("/meetings/{meeting_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_meeting(
    meeting_id: uuid.UUID,
    request: Request,
    auth: AuthContext = Depends(require_csrf),
    db: Session = Depends(get_db_session),
    storage: LocalAudioStorage = Depends(get_audio_storage),
) -> None:
    meeting, workspace, _ = require_meeting_access(
        db, meeting_id=meeting_id, user_id=auth.user.id, min_role="owner"
    )
    storage_keys = (
        db.execute(select(AudioAsset.storage_key).where(AudioAsset.meeting_id == meeting.id))
        .scalars()
        .all()
    )
    record_audit_event(
        db,
        event_type="meeting.deleted",
        resource_type="meeting",
        workspace_id=workspace.id,
        actor_id=auth.user.id,
        resource_id=meeting.id,
        ip_address=get_client_ip(request),
        metadata={"deleted_audio_assets": len(storage_keys)},
    )
    db.delete(meeting)
    db.commit()

    for key in storage_keys:
        try:
            storage.delete(key)
        except Exception as exc:
            logger.warning("Failed to remove stored audio asset during meeting delete (%s).", exc)


@router.get("/meetings/{meeting_id}/participants", response_model=list[ParticipantResponse])
def list_participants(
    meeting_id: uuid.UUID,
    auth: AuthContext = Depends(get_auth_context),
    db: Session = Depends(get_db_session),
) -> list[ParticipantResponse]:
    meeting, _, _ = require_meeting_access(
        db, meeting_id=meeting_id, user_id=auth.user.id, min_role="viewer"
    )
    rows = (
        db.execute(
            select(Participant)
            .where(Participant.meeting_id == meeting.id)
            .order_by(Participant.created_at.asc())
        )
        .scalars()
        .all()
    )
    return [ParticipantResponse.model_validate(row) for row in rows]


@router.post(
    "/meetings/{meeting_id}/participants",
    response_model=ParticipantResponse,
    status_code=status.HTTP_201_CREATED,
)
def add_participant(
    meeting_id: uuid.UUID,
    payload: ParticipantCreateRequest,
    auth: AuthContext = Depends(require_csrf),
    db: Session = Depends(get_db_session),
) -> ParticipantResponse:
    meeting, _, _ = require_meeting_access(
        db, meeting_id=meeting_id, user_id=auth.user.id, min_role="editor"
    )
    participant = Participant(
        meeting_id=meeting.id,
        display_name=payload.display_name.strip(),
        email=payload.email,
        role_label=payload.role_label.strip() if payload.role_label else None,
    )
    db.add(participant)
    db.commit()
    db.refresh(participant)
    return ParticipantResponse.model_validate(participant)


@router.patch(
    "/meetings/{meeting_id}/participants/{participant_id}",
    response_model=ParticipantResponse,
)
def update_participant(
    meeting_id: uuid.UUID,
    participant_id: uuid.UUID,
    payload: ParticipantUpdateRequest,
    auth: AuthContext = Depends(require_csrf),
    db: Session = Depends(get_db_session),
) -> ParticipantResponse:
    meeting, _, _ = require_meeting_access(
        db, meeting_id=meeting_id, user_id=auth.user.id, min_role="editor"
    )
    participant = db.execute(
        select(Participant).where(
            Participant.id == participant_id,
            Participant.meeting_id == meeting.id,
        )
    ).scalar_one_or_none()
    if participant is None:
        raise AppError(
            status_code=404,
            code="participant_not_found",
            message="Participant not found.",
        )

    fields_set = payload.model_fields_set
    if "display_name" in fields_set and payload.display_name is not None:
        participant.display_name = payload.display_name.strip()
    if "email" in fields_set:
        participant.email = payload.email
    if "role_label" in fields_set:
        participant.role_label = payload.role_label.strip() if payload.role_label else None
    db.commit()
    db.refresh(participant)
    return ParticipantResponse.model_validate(participant)


@router.delete(
    "/meetings/{meeting_id}/participants/{participant_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
def delete_participant(
    meeting_id: uuid.UUID,
    participant_id: uuid.UUID,
    auth: AuthContext = Depends(require_csrf),
    db: Session = Depends(get_db_session),
) -> None:
    meeting, _, _ = require_meeting_access(
        db, meeting_id=meeting_id, user_id=auth.user.id, min_role="editor"
    )
    participant = db.execute(
        select(Participant).where(
            Participant.id == participant_id,
            Participant.meeting_id == meeting.id,
        )
    ).scalar_one_or_none()
    if participant is None:
        raise AppError(
            status_code=404,
            code="participant_not_found",
            message="Participant not found.",
        )
    db.delete(participant)
    db.commit()
