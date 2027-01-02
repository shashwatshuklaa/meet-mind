from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Query, Request, Response, status
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.api.deps import (
    AuthContext,
    enforce_rate_limit,
    get_auth_context,
    get_client_ip,
    get_transcribe_rate_limiter,
    require_csrf,
    require_meeting_access,
)
from app.core.config import Settings, get_settings
from app.core.errors import AppError
from app.core.rate_limit import SlidingWindowRateLimiter
from app.db.session import get_db_session
from app.models.meeting import AudioAsset
from app.models.transcript import (
    Speaker,
    SpeakerAssignment,
    Transcript,
    TranscriptSegment,
)
from app.schemas.job import JobResponse
from app.schemas.transcript import (
    SegmentSpeakerResponse,
    SpeakerResponse,
    TranscriptResponse,
    TranscriptSegmentResponse,
    TranscriptSegmentUpdateRequest,
)
from app.services.audit import record_audit_event
from app.services.jobs import enqueue_job
from app.services.search_indexing import invalidate_on_segment_edit

router = APIRouter(tags=["transcripts"])


def _serialize_segment(segment: TranscriptSegment) -> TranscriptSegmentResponse:
    assignment = segment.speaker_assignment
    speaker_payload: SegmentSpeakerResponse | None = None
    if assignment is not None:
        sp = assignment.speaker
        speaker_payload = SegmentSpeakerResponse(
            speaker_id=assignment.speaker_id,
            label=sp.label if sp is not None else None,
            color_token=sp.color_token if sp is not None else None,
            source=assignment.source,  # type: ignore[arg-type]
            assigned_by=assignment.assigned_by,
            assigned_at=assignment.assigned_at,
        )
    return TranscriptSegmentResponse(
        id=segment.id,
        transcript_id=segment.transcript_id,
        segment_index=segment.segment_index,
        start_ms=segment.start_ms,
        end_ms=segment.end_ms,
        raw_text=segment.raw_text,
        display_text=segment.display_text,
        channel=segment.channel,
        is_overlap=segment.is_overlap,
        words=segment.words_json,
        speaker=speaker_payload,
        updated_at=segment.updated_at,
    )


@router.get("/meetings/{meeting_id}/transcript", response_model=TranscriptResponse | None)
def get_meeting_transcript(
    meeting_id: uuid.UUID,
    version: int | None = Query(default=None, ge=1),
    auth: AuthContext = Depends(get_auth_context),
    db: Session = Depends(get_db_session),
) -> TranscriptResponse | None:
    meeting, workspace, _ = require_meeting_access(
        db, meeting_id=meeting_id, user_id=auth.user.id, min_role="viewer"
    )
    available_versions = (
        db.execute(
            select(Transcript.version)
            .where(Transcript.meeting_id == meeting.id, Transcript.workspace_id == workspace.id)
            .order_by(Transcript.version.asc())
        )
        .scalars()
        .all()
    )
    if not available_versions:
        return None

    stmt = (
        select(Transcript)
        .options(
            selectinload(Transcript.segments)
            .selectinload(TranscriptSegment.speaker_assignment)
            .selectinload(SpeakerAssignment.speaker)
        )
        .where(Transcript.meeting_id == meeting.id, Transcript.workspace_id == workspace.id)
    )
    if version is not None:
        stmt = stmt.where(Transcript.version == version)
    else:
        stmt = stmt.where(Transcript.is_active.is_(True))

    transcript = db.execute(stmt).scalar_one_or_none()
    if transcript is None:
        raise AppError(
            status_code=404,
            code="transcript_version_not_found",
            message="Requested transcript version was not found.",
        )

    speakers = (
        db.execute(
            select(Speaker)
            .where(Speaker.meeting_id == meeting.id, Speaker.workspace_id == workspace.id)
            .order_by(Speaker.label.asc())
        )
        .scalars()
        .all()
    )

    return TranscriptResponse(
        id=transcript.id,
        meeting_id=transcript.meeting_id,
        audio_asset_id=transcript.audio_asset_id,
        version=transcript.version,
        source=transcript.source,  # type: ignore[arg-type]
        language=transcript.language,
        model_version=transcript.model_version,
        duration_seconds=transcript.duration_seconds,
        is_active=transcript.is_active,
        metadata_json=transcript.metadata_json,
        created_at=transcript.created_at,
        segments=[_serialize_segment(seg) for seg in transcript.segments],
        speakers=[SpeakerResponse.model_validate(sp) for sp in speakers],
        available_versions=list(available_versions),
    )


@router.post(
    "/meetings/{meeting_id}/transcribe",
    response_model=JobResponse,
    status_code=status.HTTP_201_CREATED,
)
def trigger_transcription(
    meeting_id: uuid.UUID,
    request: Request,
    response: Response,
    auth: AuthContext = Depends(require_csrf),
    db: Session = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
    limiter: SlidingWindowRateLimiter = Depends(get_transcribe_rate_limiter),
) -> JobResponse:
    meeting, workspace, _ = require_meeting_access(
        db, meeting_id=meeting_id, user_id=auth.user.id, min_role="editor"
    )
    enforce_rate_limit(
        limiter,
        f"transcribe:ws:{workspace.id}:u:{auth.user.id}",
        message="Too many transcription requests. Please try again shortly.",
    )
    original_asset = db.execute(
        select(AudioAsset)
        .where(
            AudioAsset.meeting_id == meeting.id,
            AudioAsset.workspace_id == workspace.id,
            AudioAsset.kind == "original",
        )
        .order_by(AudioAsset.created_at.desc())
        .limit(1)
    ).scalar_one_or_none()
    if original_asset is None:
        raise AppError(
            status_code=400,
            code="no_audio_uploaded",
            message="Upload an audio recording before requesting transcription.",
        )

    has_derived = (
        db.execute(
            select(AudioAsset.id)
            .where(
                AudioAsset.meeting_id == meeting.id,
                AudioAsset.source_asset_id == original_asset.id,
                AudioAsset.kind.in_(("normalized_mono", "normalized_ch0", "normalized_ch1")),
            )
            .limit(1)
        ).scalar_one_or_none()
        is not None
    )

    stage = "transcribe" if has_derived else "normalize"
    job, created = enqueue_job(
        db,
        workspace_id=workspace.id,
        meeting_id=meeting.id,
        audio_asset_id=original_asset.id,
        stage=stage,
        idempotency_key=f"{stage}:{original_asset.id}",
        max_attempts=settings.job_default_max_attempts,
        created_by=auth.user.id,
    )
    if created:
        if meeting.status in {"draft", "uploaded", "failed"}:
            meeting.status = "queued"
        record_audit_event(
            db,
            event_type="transcript.requested",
            resource_type="processing_job",
            workspace_id=workspace.id,
            actor_id=auth.user.id,
            resource_id=job.id,
            ip_address=get_client_ip(request),
            metadata={"stage": stage},
        )
    else:
        response.status_code = status.HTTP_200_OK
    db.commit()
    db.refresh(job)
    return JobResponse.model_validate(job)


@router.patch(
    "/meetings/{meeting_id}/transcript/segments/{segment_id}",
    response_model=TranscriptSegmentResponse,
)
def update_transcript_segment(
    meeting_id: uuid.UUID,
    segment_id: uuid.UUID,
    payload: TranscriptSegmentUpdateRequest,
    request: Request,
    auth: AuthContext = Depends(require_csrf),
    db: Session = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
) -> TranscriptSegmentResponse:
    meeting, workspace, _ = require_meeting_access(
        db, meeting_id=meeting_id, user_id=auth.user.id, min_role="editor"
    )
    segment = db.execute(
        select(TranscriptSegment)
        .join(Transcript, Transcript.id == TranscriptSegment.transcript_id)
        .options(
            selectinload(TranscriptSegment.speaker_assignment).selectinload(
                SpeakerAssignment.speaker
            )
        )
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

    # Preserve immutable raw_text; only update display_text.
    new_text = payload.display_text.strip()
    old_length = len(segment.display_text)
    changed = segment.display_text != new_text
    if changed:
        segment.display_text = new_text
        db.flush()
        invalidate_on_segment_edit(
            db,
            workspace_id=workspace.id,
            meeting_id=meeting.id,
            transcript_id=segment.transcript_id,
            segment_id=segment.id,
            embedding_model=settings.ollama_embed_model,
            embedding_version=settings.embedding_version,
            max_attempts=settings.job_default_max_attempts,
            actor_id=auth.user.id,
        )
        record_audit_event(
            db,
            event_type="transcript.segment_edited",
            resource_type="transcript_segment",
            workspace_id=workspace.id,
            actor_id=auth.user.id,
            resource_id=segment.id,
            ip_address=get_client_ip(request),
            metadata={
                "meeting_id": str(meeting.id),
                "transcript_id": str(segment.transcript_id),
                "changed_fields": ["display_text"],
                "text_length_delta": len(new_text) - old_length,
            },
        )
        db.commit()
        db.refresh(segment)
    return _serialize_segment(segment)
