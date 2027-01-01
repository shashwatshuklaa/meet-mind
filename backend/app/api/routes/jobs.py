from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Request, Response, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.deps import (
    AuthContext,
    get_auth_context,
    get_client_ip,
    require_csrf,
    require_meeting_access,
)
from app.core.config import Settings, get_settings
from app.core.errors import AppError
from app.db.session import get_db_session
from app.models.job import ProcessingJob
from app.models.meeting import AudioAsset
from app.models.workspace import ROLE_RANK, Membership
from app.schemas.job import JobCreateRequest, JobResponse
from app.services.audit import record_audit_event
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
) -> JobResponse:
    meeting, workspace, _ = require_meeting_access(
        db, meeting_id=meeting_id, user_id=auth.user.id, min_role="editor"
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
            metadata={"stage": job.stage},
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
) -> JobResponse:
    job = _get_job_for_user(db, job_id=job_id, user_id=auth.user.id, min_role="editor")
    retry_job(db, job=job)
    record_audit_event(
        db,
        event_type="job.retried",
        resource_type="processing_job",
        workspace_id=job.workspace_id,
        actor_id=auth.user.id,
        resource_id=job.id,
        ip_address=get_client_ip(request),
    )
    db.commit()
    db.refresh(job)
    return JobResponse.model_validate(job)


@router.post("/jobs/{job_id}/cancel", response_model=JobResponse)
def cancel_meeting_job(
    job_id: uuid.UUID,
    request: Request,
    auth: AuthContext = Depends(require_csrf),
    db: Session = Depends(get_db_session),
) -> JobResponse:
    job = _get_job_for_user(db, job_id=job_id, user_id=auth.user.id, min_role="editor")
    request_cancel_job(db, job=job)
    record_audit_event(
        db,
        event_type="job.cancelled",
        resource_type="processing_job",
        workspace_id=job.workspace_id,
        actor_id=auth.user.id,
        resource_id=job.id,
        ip_address=get_client_ip(request),
    )
    db.commit()
    db.refresh(job)
    return JobResponse.model_validate(job)
