from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Request, Response, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.deps import (
    AuthContext,
    enforce_rate_limit,
    get_auth_context,
    get_client_ip,
    get_embed_rate_limiter,
    get_extract_rate_limiter,
    get_job_retry_rate_limiter,
    get_transcribe_rate_limiter,
    get_upload_rate_limiter,
    require_csrf,
    require_meeting_access,
)
from app.core.config import Settings, get_settings
from app.core.errors import AppError
from app.core.rate_limit import SlidingWindowRateLimiter
from app.db.session import get_db_session
from app.models.job import ProcessingJob
from app.models.meeting import AudioAsset
from app.models.workspace import ROLE_RANK, Membership
from app.schemas.job import JobCreateRequest, JobResponse
from app.services.audit import record_audit_event, record_security_audit_event
from app.services.jobs import enqueue_job, request_cancel_job, retry_job

router = APIRouter(tags=["jobs"])


def _get_job_for_user(
    db: Session,
    *,
    job_id: uuid.UUID,
    user_id: uuid.UUID,
    min_role: str = "viewer",
) -> ProcessingJob:
    row = db.execute(
        select(ProcessingJob, Membership)
        .join(Membership, Membership.workspace_id == ProcessingJob.workspace_id)
        .where(ProcessingJob.id == job_id, Membership.user_id == user_id)
    ).one_or_none()
    if row is None:
        raise AppError(
            status_code=404,
            code="job_not_found",
            message="Processing job not found.",
        )

    job, membership = row
    if ROLE_RANK[membership.role] < ROLE_RANK[min_role]:
        record_security_audit_event(
            db,
            event_type="security.access_denied",
            resource_type="processing_job",
            rate_limit_key=f"authz:{user_id}:{job.workspace_id}",
            workspace_id=job.workspace_id,
            actor_id=user_id,
            actor_type="user",
            outcome="denied",
            resource_id=job.id,
            metadata={
                "reason": "insufficient_permissions",
                "required_role": min_role,
                "actual_role": membership.role,
            },
        )
        raise AppError(
            status_code=403,
            code="insufficient_permissions",
            message=f"This action requires the '{min_role}' role or higher.",
        )
    return job


@router.get("/meetings/{meeting_id}/jobs", response_model=list[JobResponse])
def list_meeting_jobs(
    meeting_id: uuid.UUID,
    auth: AuthContext = Depends(get_auth_context),
    db: Session = Depends(get_db_session),
) -> list[JobResponse]:
    meeting, _, _ = require_meeting_access(
        db, meeting_id=meeting_id, user_id=auth.user.id, min_role="viewer"
    )
    rows = (
        db.execute(
            select(ProcessingJob)
            .where(ProcessingJob.meeting_id == meeting.id)
            .order_by(ProcessingJob.created_at.desc())
        )
        .scalars()
        .all()
    )
    return [JobResponse.model_validate(row) for row in rows]


_SUPPORTED_ENQUEUE_STAGES: frozenset[str] = frozenset(
    {"normalize", "transcribe", "extract", "embed"}
)


@router.post(
    "/meetings/{meeting_id}/jobs",
    response_model=JobResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_meeting_job(
    meeting_id: uuid.UUID,
    payload: JobCreateRequest,
    request: Request,
    response: Response,
    auth: AuthContext = Depends(require_csrf),
    db: Session = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
    upload_limiter: SlidingWindowRateLimiter = Depends(get_upload_rate_limiter),
    transcribe_limiter: SlidingWindowRateLimiter = Depends(get_transcribe_rate_limiter),
    extract_limiter: SlidingWindowRateLimiter = Depends(get_extract_rate_limiter),
    embed_limiter: SlidingWindowRateLimiter = Depends(get_embed_rate_limiter),
) -> JobResponse:
    meeting, workspace, _ = require_meeting_access(
        db, meeting_id=meeting_id, user_id=auth.user.id, min_role="editor"
    )
    if payload.stage not in _SUPPORTED_ENQUEUE_STAGES:
        raise AppError(
            status_code=400,
            code="unsupported_job_stage",
            message=f"Job stage '{payload.stage}' cannot be enqueued directly.",
        )

    # Share scoped workspace/user rate-limit buckets with dedicated endpoints so
    # callers cannot bypass throttling by hitting /meetings/{id}/jobs with new keys.
    if payload.stage == "normalize":
        enforce_rate_limit(
            upload_limiter,
            f"upload:ws:{workspace.id}:u:{auth.user.id}",
            message="Too many audio processing requests. Please try again shortly.",
        )
    elif payload.stage == "transcribe":
        enforce_rate_limit(
            transcribe_limiter,
            f"transcribe:ws:{workspace.id}:u:{auth.user.id}",
            message="Too many transcription requests. Please try again shortly.",
        )
    elif payload.stage == "extract":
        enforce_rate_limit(
            extract_limiter,
            f"extract:ws:{workspace.id}:u:{auth.user.id}",
            message="Too many AI extraction requests. Please try again shortly.",
        )
    else:  # embed
        enforce_rate_limit(
            embed_limiter,
            f"embed:ws:{workspace.id}:u:{auth.user.id}",
            message="Too many indexing requests. Please try again shortly.",
        )
    if payload.audio_asset_id is not None:
        asset = db.execute(
            select(AudioAsset.id).where(
                AudioAsset.id == payload.audio_asset_id,
                AudioAsset.meeting_id == meeting.id,
                AudioAsset.workspace_id == workspace.id,
            )
        ).scalar_one_or_none()
        if asset is None:
            raise AppError(
                status_code=404,
                code="audio_asset_not_found",
                message="Audio asset not found for this meeting.",
            )

    job, created = enqueue_job(
        db,
        workspace_id=workspace.id,
        meeting_id=meeting.id,
        audio_asset_id=payload.audio_asset_id,
        stage=payload.stage,
        idempotency_key=payload.idempotency_key,
        max_attempts=settings.job_default_max_attempts,
        created_by=auth.user.id,
    )
    if created:
        record_audit_event(
            db,
            event_type="job.enqueued",
            resource_type="processing_job",
            workspace_id=workspace.id,
            actor_id=auth.user.id,
            resource_id=job.id,
            ip_address=get_client_ip(request),
            metadata={"stage": job.stage, "meeting_id": str(meeting.id)},
        )
    else:
        response.status_code = status.HTTP_200_OK
    db.commit()
    db.refresh(job)
    return JobResponse.model_validate(job)


@router.get("/jobs/{job_id}", response_model=JobResponse)
def get_job(
    job_id: uuid.UUID,
    auth: AuthContext = Depends(get_auth_context),
    db: Session = Depends(get_db_session),
) -> JobResponse:
    job = _get_job_for_user(db, job_id=job_id, user_id=auth.user.id, min_role="viewer")
    return JobResponse.model_validate(job)


@router.post("/jobs/{job_id}/retry", response_model=JobResponse)
def retry_meeting_job(
    job_id: uuid.UUID,
    request: Request,
    auth: AuthContext = Depends(require_csrf),
    db: Session = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
    limiter: SlidingWindowRateLimiter = Depends(get_job_retry_rate_limiter),
) -> JobResponse:
    job = _get_job_for_user(db, job_id=job_id, user_id=auth.user.id, min_role="editor")
    enforce_rate_limit(
        limiter,
        f"job_retry:ws:{job.workspace_id}:u:{auth.user.id}",
        message="Too many job retry requests. Please try again shortly.",
    )
    retried = retry_job(
        db,
        job_id=job.id,
        workspace_id=job.workspace_id,
        max_manual_retries=settings.job_max_manual_retries,
    )
    record_audit_event(
        db,
        event_type="job.retried",
        resource_type="processing_job",
        workspace_id=retried.workspace_id,
        actor_id=auth.user.id,
        resource_id=retried.id,
        ip_address=get_client_ip(request),
        metadata={
            "stage": retried.stage,
            "manual_retry_count": retried.manual_retry_count,
            "max_attempts": retried.max_attempts,
            "meeting_id": str(retried.meeting_id),
        },
    )
    db.commit()
    db.refresh(retried)
    return JobResponse.model_validate(retried)


@router.post("/jobs/{job_id}/cancel", response_model=JobResponse)
def cancel_meeting_job(
    job_id: uuid.UUID,
    request: Request,
    auth: AuthContext = Depends(require_csrf),
    db: Session = Depends(get_db_session),
) -> JobResponse:
    job = _get_job_for_user(db, job_id=job_id, user_id=auth.user.id, min_role="editor")
    request_cancel_job(db, job=job)
    cancel_mode = "immediate" if job.status == "cancelled" else "requested"
    record_audit_event(
        db,
        event_type="job.cancelled",
        resource_type="processing_job",
        workspace_id=job.workspace_id,
        actor_id=auth.user.id,
        resource_id=job.id,
        ip_address=get_client_ip(request),
        metadata={
            "stage": job.stage,
            "cancel_mode": cancel_mode,
            "resulting_status": job.status,
            "meeting_id": str(job.meeting_id),
        },
    )
    db.commit()
    db.refresh(job)
    return JobResponse.model_validate(job)
