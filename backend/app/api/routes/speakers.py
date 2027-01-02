from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Request, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.api.deps import (
    AuthContext,
    get_auth_context,
    get_client_ip,
    require_csrf,
    require_meeting_access,
    require_workspace_access,
)
from app.core.config import Settings, get_settings
from app.core.errors import AppError
from app.core.security import utcnow
from app.db.session import get_db_session
from app.models.meeting import Meeting, Participant
from app.models.transcript import Speaker, SpeakerAssignment, Transcript, TranscriptSegment
from app.schemas.transcript import (
    BulkSpeakerAssignRequest,
    SegmentSpeakerResponse,
    SpeakerAssignmentUpdateRequest,
    SpeakerCreateRequest,
    SpeakerResponse,
    SpeakerUpdateRequest,
    WorkspaceSpeakerResponse,
)
from app.services.audit import record_audit_event
from app.services.search_indexing import invalidate_on_speaker_change

router = APIRouter(tags=["speakers"])


def _validate_participant_in_meeting(
    db: Session, *, meeting_id: uuid.UUID, participant_id: uuid.UUID | None
) -> None:
    if participant_id is None:
        return
    found = db.execute(
        select(Participant.id).where(
            Participant.id == participant_id,
            Participant.meeting_id == meeting_id,
        )
    ).scalar_one_or_none()
    if found is None:
        raise AppError(
            status_code=404,
            code="participant_not_found",
            message="Participant not found in this meeting.",
        )


def _validate_speaker_in_meeting(
    db: Session,
    *,
    meeting_id: uuid.UUID,
    workspace_id: uuid.UUID,
    speaker_id: uuid.UUID | None,
) -> Speaker | None:
    if speaker_id is None:
        return None
    speaker = db.execute(
        select(Speaker).where(
            Speaker.id == speaker_id,
            Speaker.meeting_id == meeting_id,
            Speaker.workspace_id == workspace_id,
        )
    ).scalar_one_or_none()
    if speaker is None:
        raise AppError(
            status_code=404,
            code="speaker_not_found",
            message="Speaker not found in this meeting.",
        )
    return speaker


@router.get(
    "/workspaces/{workspace_id}/speakers",
    response_model=list[WorkspaceSpeakerResponse],
)
def list_workspace_speakers(
    workspace_id: uuid.UUID,
    auth: AuthContext = Depends(get_auth_context),
    db: Session = Depends(get_db_session),
) -> list[WorkspaceSpeakerResponse]:
    """List speakers across non-deleted meetings in an accessible workspace."""
    workspace, _ = require_workspace_access(
        db, workspace_id=workspace_id, user_id=auth.user.id, min_role="viewer"
    )
    rows = db.execute(
        select(Speaker.id, Speaker.meeting_id, Meeting.title, Speaker.label)
        .join(
            Meeting,
            (Meeting.id == Speaker.meeting_id) & (Meeting.workspace_id == Speaker.workspace_id),
        )
        .where(Speaker.workspace_id == workspace.id, Meeting.deleted_at.is_(None))
        .order_by(Speaker.label.asc(), Meeting.title.asc(), Speaker.id.asc())
    ).all()
    return [
        WorkspaceSpeakerResponse(
            id=row.id,
            meeting_id=row.meeting_id,
            meeting_title=row.title,
            label=row.label,
        )
        for row in rows
    ]


@router.get("/meetings/{meeting_id}/speakers", response_model=list[SpeakerResponse])
def list_speakers(
    meeting_id: uuid.UUID,
    auth: AuthContext = Depends(get_auth_context),
    db: Session = Depends(get_db_session),
) -> list[SpeakerResponse]:
    meeting, workspace, _ = require_meeting_access(
        db, meeting_id=meeting_id, user_id=auth.user.id, min_role="viewer"
    )
    rows = (
        db.execute(
            select(Speaker)
            .where(Speaker.meeting_id == meeting.id, Speaker.workspace_id == workspace.id)
            .order_by(Speaker.label.asc())
        )
        .scalars()
        .all()
    )
    return [SpeakerResponse.model_validate(sp) for sp in rows]


@router.post(
    "/meetings/{meeting_id}/speakers",
    response_model=SpeakerResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_speaker(
    meeting_id: uuid.UUID,
    payload: SpeakerCreateRequest,
    request: Request,
    auth: AuthContext = Depends(require_csrf),
    db: Session = Depends(get_db_session),
) -> SpeakerResponse:
    meeting, workspace, _ = require_meeting_access(
        db, meeting_id=meeting_id, user_id=auth.user.id, min_role="editor"
    )
    _validate_participant_in_meeting(
        db, meeting_id=meeting.id, participant_id=payload.participant_id
    )

    speaker = Speaker(
        workspace_id=workspace.id,
        meeting_id=meeting.id,
        participant_id=payload.participant_id,
        label=payload.label.strip(),
        color_token=payload.color_token,
    )
    db.add(speaker)
    try:
        db.flush()
        record_audit_event(
            db,
            event_type="speaker.created",
            resource_type="speaker",
            workspace_id=workspace.id,
            actor_id=auth.user.id,
            resource_id=speaker.id,
            ip_address=get_client_ip(request),
            metadata={
                "meeting_id": str(meeting.id),
                "has_participant": speaker.participant_id is not None,
            },
        )
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise AppError(
            status_code=409,
            code="speaker_label_exists",
            message="A speaker with that label already exists in this meeting.",
        ) from exc
    db.refresh(speaker)
    return SpeakerResponse.model_validate(speaker)


@router.patch(
    "/meetings/{meeting_id}/speakers/{speaker_id}",
    response_model=SpeakerResponse,
)
def update_speaker(
    meeting_id: uuid.UUID,
    speaker_id: uuid.UUID,
    payload: SpeakerUpdateRequest,
    request: Request,
    auth: AuthContext = Depends(require_csrf),
    db: Session = Depends(get_db_session),
) -> SpeakerResponse:
    meeting, workspace, _ = require_meeting_access(
        db, meeting_id=meeting_id, user_id=auth.user.id, min_role="editor"
    )
    speaker = _validate_speaker_in_meeting(
        db, meeting_id=meeting.id, workspace_id=workspace.id, speaker_id=speaker_id
    )
    assert speaker is not None

    fields_set = payload.model_fields_set
    changed_fields: list[str] = []
    if "participant_id" in fields_set and payload.participant_id != speaker.participant_id:
        _validate_participant_in_meeting(
            db, meeting_id=meeting.id, participant_id=payload.participant_id
        )
        speaker.participant_id = payload.participant_id
        changed_fields.append("participant_id")
    if "label" in fields_set and payload.label is not None:
        new_label = payload.label.strip()
        if new_label != speaker.label:
            speaker.label = new_label
            changed_fields.append("label")
    if "color_token" in fields_set and payload.color_token != speaker.color_token:
        speaker.color_token = payload.color_token
        changed_fields.append("color_token")

    if changed_fields:
        try:
            record_audit_event(
                db,
                event_type="speaker.updated",
                resource_type="speaker",
                workspace_id=workspace.id,
                actor_id=auth.user.id,
                resource_id=speaker.id,
                ip_address=get_client_ip(request),
                metadata={"meeting_id": str(meeting.id), "changed_fields": changed_fields},
            )
            db.commit()
        except IntegrityError as exc:
            db.rollback()
            raise AppError(
                status_code=409,
                code="speaker_label_exists",
                message="A speaker with that label already exists in this meeting.",
            ) from exc
        db.refresh(speaker)
    return SpeakerResponse.model_validate(speaker)


@router.delete(
    "/meetings/{meeting_id}/speakers/{speaker_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
def delete_speaker(
    meeting_id: uuid.UUID,
    speaker_id: uuid.UUID,
    request: Request,
    auth: AuthContext = Depends(require_csrf),
    db: Session = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> None:
    meeting, workspace, _ = require_meeting_access(
        db, meeting_id=meeting_id, user_id=auth.user.id, min_role="editor"
    )
    speaker = _validate_speaker_in_meeting(
        db, meeting_id=meeting.id, workspace_id=workspace.id, speaker_id=speaker_id
    )
    assert speaker is not None
    affected_segment_ids = (
        db.execute(
            select(SpeakerAssignment.segment_id).where(
                SpeakerAssignment.speaker_id == speaker.id,
                SpeakerAssignment.workspace_id == workspace.id,
            )
        )
        .scalars()
        .all()
    )
    speaker_id_val = speaker.id
    db.delete(speaker)
    db.flush()
    if affected_segment_ids:
        invalidate_on_speaker_change(
            db,
            workspace_id=workspace.id,
            meeting_id=meeting.id,
            segment_ids=affected_segment_ids,
            embedding_model=settings.ollama_embed_model,
            embedding_version=settings.embedding_version,
            max_attempts=settings.job_default_max_attempts,
            actor_id=auth.user.id,
        )
    record_audit_event(
        db,
        event_type="speaker.deleted",
        resource_type="speaker",
        workspace_id=workspace.id,
        actor_id=auth.user.id,
        resource_id=speaker_id_val,
        ip_address=get_client_ip(request),
        metadata={
            "meeting_id": str(meeting.id),
            "affected_segment_count": len(affected_segment_ids),
        },
    )
    db.commit()


@router.put(
    "/meetings/{meeting_id}/segments/{segment_id}/speaker",
    response_model=SegmentSpeakerResponse,
)
def assign_segment_speaker(
    meeting_id: uuid.UUID,
    segment_id: uuid.UUID,
    payload: SpeakerAssignmentUpdateRequest,
    request: Request,
    auth: AuthContext = Depends(require_csrf),
    db: Session = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> SegmentSpeakerResponse:
    meeting, workspace, _ = require_meeting_access(
        db, meeting_id=meeting_id, user_id=auth.user.id, min_role="editor"
    )
    segment = db.execute(
        select(TranscriptSegment)
        .join(Transcript, Transcript.id == TranscriptSegment.transcript_id)
        .where(
            TranscriptSegment.id == segment_id,
            Transcript.meeting_id == meeting.id,
            Transcript.workspace_id == workspace.id,
        )
    ).scalar_one_or_none()
    if segment is None:
        raise AppError(
            status_code=404,
            code="segment_not_found",
            message="Transcript segment not found.",
        )

    speaker = _validate_speaker_in_meeting(
        db, meeting_id=meeting.id, workspace_id=workspace.id, speaker_id=payload.speaker_id
    )

    assignment = db.execute(
        select(SpeakerAssignment).where(SpeakerAssignment.segment_id == segment.id)
    ).scalar_one_or_none()
    now = utcnow()
    new_speaker_id = speaker.id if speaker is not None else None
    previous_speaker_id = assignment.speaker_id if assignment is not None else None
    speaker_changed = assignment is None or previous_speaker_id != new_speaker_id
    if assignment is None:
        assignment = SpeakerAssignment(
            workspace_id=workspace.id,
            segment_id=segment.id,
            speaker_id=new_speaker_id,
            source="manual",
            assigned_by=auth.user.id,
            assigned_at=now,
        )
        db.add(assignment)
    else:
        assignment.speaker_id = new_speaker_id
        assignment.source = "manual"
        assignment.assigned_by = auth.user.id
        assignment.assigned_at = now
    db.flush()
    if speaker_changed:
        invalidate_on_speaker_change(
            db,
            workspace_id=workspace.id,
            meeting_id=meeting.id,
            segment_ids=[segment.id],
            embedding_model=settings.ollama_embed_model,
            embedding_version=settings.embedding_version,
            max_attempts=settings.job_default_max_attempts,
            actor_id=auth.user.id,
        )

    if speaker_changed:
        record_audit_event(
            db,
            event_type="speaker.assigned",
            resource_type="transcript_segment",
            workspace_id=workspace.id,
            actor_id=auth.user.id,
            resource_id=segment.id,
            ip_address=get_client_ip(request),
            metadata={
                "meeting_id": str(meeting.id),
                "previous_speaker_id": str(previous_speaker_id) if previous_speaker_id else None,
                "speaker_id": str(new_speaker_id) if new_speaker_id is not None else None,
            },
        )
    db.commit()
    db.refresh(assignment)
    return SegmentSpeakerResponse(
        speaker_id=assignment.speaker_id,
        label=speaker.label if speaker is not None else None,
        color_token=speaker.color_token if speaker is not None else None,
        source="manual",
        assigned_by=assignment.assigned_by,
        assigned_at=assignment.assigned_at,
    )


@router.put(
    "/meetings/{meeting_id}/speakers/bulk-assign",
    status_code=status.HTTP_200_OK,
)
def bulk_assign_speaker(
    meeting_id: uuid.UUID,
    payload: BulkSpeakerAssignRequest,
    request: Request,
    auth: AuthContext = Depends(require_csrf),
    db: Session = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> dict[str, int]:
    meeting, workspace, _ = require_meeting_access(
        db, meeting_id=meeting_id, user_id=auth.user.id, min_role="editor"
    )
    speaker = _validate_speaker_in_meeting(
        db, meeting_id=meeting.id, workspace_id=workspace.id, speaker_id=payload.speaker_id
    )
    segments = (
        db.execute(
            select(TranscriptSegment)
            .join(Transcript, Transcript.id == TranscriptSegment.transcript_id)
            .where(
                TranscriptSegment.id.in_(payload.segment_ids),
                Transcript.meeting_id == meeting.id,
                Transcript.workspace_id == workspace.id,
            )
        )
        .scalars()
        .all()
    )
    if len(segments) != len(set(payload.segment_ids)):
        raise AppError(
            status_code=404,
            code="segment_not_found",
            message="One or more transcript segments were not found in this meeting.",
        )

    now = utcnow()
    new_speaker_id = speaker.id if speaker is not None else None
    changed_segment_ids: list[uuid.UUID] = []
    for segment in segments:
        assignment = db.execute(
            select(SpeakerAssignment).where(SpeakerAssignment.segment_id == segment.id)
        ).scalar_one_or_none()
        if assignment is None:
            changed_segment_ids.append(segment.id)
            db.add(
                SpeakerAssignment(
                    workspace_id=workspace.id,
                    segment_id=segment.id,
                    speaker_id=new_speaker_id,
                    source="manual",
                    assigned_by=auth.user.id,
                    assigned_at=now,
                )
            )
        else:
            if assignment.speaker_id != new_speaker_id:
                changed_segment_ids.append(segment.id)
            assignment.speaker_id = new_speaker_id
            assignment.source = "manual"
            assignment.assigned_by = auth.user.id
            assignment.assigned_at = now
    db.flush()
    if changed_segment_ids:
        invalidate_on_speaker_change(
            db,
            workspace_id=workspace.id,
            meeting_id=meeting.id,
            segment_ids=changed_segment_ids,
            embedding_model=settings.ollama_embed_model,
            embedding_version=settings.embedding_version,
            max_attempts=settings.job_default_max_attempts,
            actor_id=auth.user.id,
        )
        record_audit_event(
            db,
            event_type="speaker.bulk_assigned",
            resource_type="meeting",
            workspace_id=workspace.id,
            actor_id=auth.user.id,
            resource_id=meeting.id,
            ip_address=get_client_ip(request),
            metadata={
                "speaker_id": str(new_speaker_id) if new_speaker_id is not None else None,
                "updated_count": len(segments),
                "changed_count": len(changed_segment_ids),
            },
        )
    db.commit()
    return {"updated_count": len(segments)}
