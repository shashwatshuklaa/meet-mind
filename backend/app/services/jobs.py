from __future__ import annotations

import uuid
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.errors import AppError
from app.core.security import utcnow
from app.models.job import JobStage, ProcessingJob
from app.services.audit import record_audit_event

# Explicit finite-state machine for durable background jobs.
ALLOWED_JOB_TRANSITIONS: dict[str, frozenset[str]] = {
    "queued": frozenset({"leased", "cancelled"}),
    "leased": frozenset({"running", "queued", "failed", "cancelled"}),
    "running": frozenset(
        {"completed", "partial_completed", "awaiting_user", "queued", "failed", "cancelled"}
    ),
    "awaiting_user": frozenset({"queued", "cancelled"}),
    "partial_completed": frozenset({"queued", "completed", "cancelled"}),
    "failed": frozenset({"queued", "cancelled"}),
    "completed": frozenset(),
    "cancelled": frozenset({"queued"}),
}

TERMINAL_OR_NON_CANCELLABLE: frozenset[str] = frozenset({"completed", "cancelled", "failed"})
MANUAL_RETRYABLE_STATUSES: frozenset[str] = frozenset({"failed", "cancelled"})


class InvalidJobTransitionError(AppError):
    def __init__(self, current_status: str, target_status: str) -> None:
        super().__init__(
            status_code=409,
            code="invalid_job_transition",
            message=f"Cannot transition job from '{current_status}' to '{target_status}'.",
        )


def _ensure_transition_allowed(job: ProcessingJob, target_status: str) -> None:
    allowed = ALLOWED_JOB_TRANSITIONS.get(job.status, frozenset())
    if target_status not in allowed:
        raise InvalidJobTransitionError(job.status, target_status)


def _transition(job: ProcessingJob, target_status: str) -> None:
    _ensure_transition_allowed(job, target_status)
    job.status = target_status
    job.updated_at = utcnow()


def _backoff_seconds(attempt: int) -> int:
    return min(300, 15 * (2 ** max(0, attempt - 1)))


def enqueue_job(
    db: Session,
    *,
    workspace_id: uuid.UUID,
    meeting_id: uuid.UUID,
    stage: JobStage,
    audio_asset_id: uuid.UUID | None = None,
    idempotency_key: str | None = None,
    max_attempts: int = 3,
    created_by: uuid.UUID | None = None,
    available_at: datetime | None = None,
) -> tuple[ProcessingJob, bool]:
    """Create a durable queued job idempotently per (workspace_id, idempotency_key).

    Returns ``(job, created)``. When an identical idempotency key already exists
    in the workspace, returns the existing job with ``created=False``.
    """
    if idempotency_key is not None:
        existing = db.execute(
            select(ProcessingJob).where(
                ProcessingJob.workspace_id == workspace_id,
                ProcessingJob.idempotency_key == idempotency_key,
            )
        ).scalar_one_or_none()
        if existing is not None:
            return existing, False

    job = ProcessingJob(
        workspace_id=workspace_id,
        meeting_id=meeting_id,
        audio_asset_id=audio_asset_id,
        stage=stage,
        status="queued",
        idempotency_key=idempotency_key,
        attempt=0,
        max_attempts=max_attempts,
        available_at=available_at if available_at is not None else utcnow(),
        created_by=created_by,
    )
    try:
        with db.begin_nested():
            db.add(job)
            db.flush()
    except IntegrityError:
        if idempotency_key is None:
            raise
        existing = db.execute(
            select(ProcessingJob).where(
                ProcessingJob.workspace_id == workspace_id,
                ProcessingJob.idempotency_key == idempotency_key,
            )
        ).scalar_one()
        return existing, False

    return job, True


def acquire_next_job(
    db: Session,
    *,
    worker_id: str,
    lease_seconds: int = 120,
    stage: JobStage | None = None,
) -> ProcessingJob | None:
    """Atomically claim the next runnable job using ``FOR UPDATE SKIP LOCKED``."""
    now = utcnow()
    stmt = (
        select(ProcessingJob)
        .where(
            ProcessingJob.status == "queued",
            ProcessingJob.available_at <= now,
            ProcessingJob.cancel_requested_at.is_(None),
        )
        .order_by(ProcessingJob.available_at.asc(), ProcessingJob.created_at.asc())
        .limit(1)
        .with_for_update(skip_locked=True)
    )
    if stage is not None:
        stmt = stmt.where(ProcessingJob.stage == stage)

    job = db.execute(stmt).scalar_one_or_none()
    if job is None:
        return None

    _transition(job, "leased")
    job.attempt += 1
    job.lease_owner = worker_id[:120]
    job.lease_expires_at = now + timedelta(seconds=lease_seconds)
    job.heartbeat_at = now
    db.flush()
    return job


def worker_owns_active_lease(job: ProcessingJob | None, worker_id: str) -> bool:
    """Return True when ``job`` is active and holds an unexpired lease for ``worker_id``."""
    now = utcnow()
    return (
        job is not None
        and job.status in {"leased", "running"}
        and job.lease_owner == worker_id
        and job.lease_expires_at is not None
        and job.lease_expires_at > now
    )


def heartbeat_job(
    db: Session,
    *,
    job: ProcessingJob,
    worker_id: str,
    lease_seconds: int = 120,
) -> bool:
    """Extend a worker's active lease. Returns False if lease is lost/expired."""
    now = utcnow()
    if (
        job.status not in {"leased", "running"}
        or job.lease_owner != worker_id
        or job.lease_expires_at is None
        or job.lease_expires_at <= now
    ):
        return False

    job.heartbeat_at = now
    job.lease_expires_at = now + timedelta(seconds=lease_seconds)
    job.updated_at = now
    db.flush()
    return True


def _ensure_active_lease(job: ProcessingJob, worker_id: str) -> None:
    now = utcnow()
    if job.lease_owner != worker_id:
        raise AppError(
            status_code=409,
            code="lease_not_owned",
            message="Worker does not own the active lease for this job.",
        )
    if job.lease_expires_at is None or job.lease_expires_at <= now:
        raise AppError(
            status_code=409,
            code="lease_expired",
            message="Worker lease has expired for this job.",
        )


def start_job(db: Session, *, job: ProcessingJob, worker_id: str) -> ProcessingJob:
    _ensure_transition_allowed(job, "running")
    _ensure_active_lease(job, worker_id)
    _transition(job, "running")
    job.started_at = job.started_at or utcnow()
    db.flush()
    return job


def complete_job(
    db: Session,
    *,
    job: ProcessingJob,
    worker_id: str,
    checkpoint: dict[str, object] | None = None,
) -> ProcessingJob:
    _ensure_transition_allowed(job, "completed")
    _ensure_active_lease(job, worker_id)
    _transition(job, "completed")
    if checkpoint is not None:
        job.checkpoint = dict(checkpoint)
    job.lease_owner = None
    job.lease_expires_at = None
    job.error_code = None
    job.error_detail = None
    job.finished_at = utcnow()
    db.flush()
    return job


def fail_job(
    db: Session,
    *,
    job: ProcessingJob,
    error_code: str,
    error_detail: str,
    retryable: bool = True,
) -> ProcessingJob:
    """Fail a job or schedule a retry with exponential backoff metadata."""
    now = utcnow()
    job.error_code = error_code[:64]
    job.error_detail = error_detail[:1000]
    job.lease_owner = None
    job.lease_expires_at = None

    if retryable and job.attempt < job.max_attempts and job.cancel_requested_at is None:
        _transition(job, "queued")
        job.available_at = now + timedelta(seconds=_backoff_seconds(job.attempt))
        event_type = "job.retry_scheduled"
    else:
        _transition(job, "failed")
        job.finished_at = now
        event_type = "job.failed"
    record_audit_event(
        db,
        event_type=event_type,
        resource_type="processing_job",
        workspace_id=job.workspace_id,
        actor_type="system",
        outcome="failed",
        resource_id=job.id,
        metadata={
            "stage": job.stage,
            "attempt": job.attempt,
            "max_attempts": job.max_attempts,
            "error_code": job.error_code,
            "retryable": retryable,
            "resulting_status": job.status,
            "meeting_id": str(job.meeting_id),
        },
    )
    db.flush()
    return job


def request_cancel_job(db: Session, *, job: ProcessingJob) -> ProcessingJob:
    """Cancel a queued job immediately or mark an active job for cancellation."""
    if job.status in TERMINAL_OR_NON_CANCELLABLE:
        raise InvalidJobTransitionError(job.status, "cancelled")

    now = utcnow()
    job.cancel_requested_at = now
    if job.status in {"queued", "awaiting_user", "partial_completed"}:
        _transition(job, "cancelled")
        job.lease_owner = None
        job.lease_expires_at = None
        job.finished_at = now
    else:
        job.updated_at = now
    db.flush()
    return job


def retry_job(
    db: Session,
    *,
    job_id: uuid.UUID,
    workspace_id: uuid.UUID | None = None,
    max_manual_retries: int | None = None,
) -> ProcessingJob:
    """Atomically lock, validate, and manually re-queue a failed or cancelled job.

    Always reloads fresh state from PostgreSQL using ``SELECT ... FOR UPDATE``
    so concurrent retry requests or active worker leases can never race or be
    overwritten by a stale ORM object.
    """
    stmt = (
        select(ProcessingJob)
        .where(ProcessingJob.id == job_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if workspace_id is not None:
        stmt = stmt.where(ProcessingJob.workspace_id == workspace_id)

    locked_job = db.execute(stmt).scalar_one_or_none()
    if locked_job is None:
        raise AppError(
            status_code=404,
            code="job_not_found",
            message="Processing job not found.",
        )

    # Validate permitted manual-retry statuses against fresh locked DB state
    # first so active leased/running/queued/completed jobs can never be
    # overwritten (ALLOWED_JOB_TRANSITIONS allows leased/running -> queued only
    # for automatic worker retries and stale-lease recovery).
    if locked_job.status not in MANUAL_RETRYABLE_STATUSES:
        raise InvalidJobTransitionError(locked_job.status, "queued")

    if max_manual_retries is not None and locked_job.manual_retry_count >= max_manual_retries:
        raise AppError(
            status_code=409,
            code="retry_limit_exceeded",
            message=(
                f"Job has reached the maximum manual retry limit ({max_manual_retries} retries)."
            ),
        )

    _transition(locked_job, "queued")
    locked_job.manual_retry_count += 1
    locked_job.cancel_requested_at = None
    locked_job.lease_owner = None
    locked_job.lease_expires_at = None
    locked_job.finished_at = None
    locked_job.available_at = utcnow()
    locked_job.error_code = None
    locked_job.error_detail = None
    if locked_job.attempt >= locked_job.max_attempts:
        locked_job.max_attempts = locked_job.attempt + 1
    db.flush()
    return locked_job


def recover_stale_leases(db: Session) -> list[ProcessingJob]:
    """Reclaim jobs whose worker leases have expired.

    Jobs with remaining attempts are re-queued with backoff; jobs that have
    exhausted ``max_attempts`` are transitioned to ``failed``.
    """
    now = utcnow()
    stale_jobs = (
        db.execute(
            select(ProcessingJob)
            .where(
                ProcessingJob.status.in_(("leased", "running")),
                ProcessingJob.lease_expires_at.is_not(None),
                ProcessingJob.lease_expires_at < now,
            )
            .with_for_update(skip_locked=True)
        )
        .scalars()
        .all()
    )

    recovered: list[ProcessingJob] = []
    for job in stale_jobs:
        job.error_code = "lease_expired"
        job.error_detail = "Worker lease expired before job completion."
        job.lease_owner = None
        job.lease_expires_at = None
        if job.cancel_requested_at is not None:
            _transition(job, "cancelled")
            job.finished_at = now
        elif job.attempt < job.max_attempts:
            _transition(job, "queued")
            job.available_at = now + timedelta(seconds=_backoff_seconds(job.attempt))
        else:
            _transition(job, "failed")
            job.finished_at = now
        record_audit_event(
            db,
            event_type="job.lease_recovered",
            resource_type="processing_job",
            workspace_id=job.workspace_id,
            actor_type="system",
            outcome="failed",
            resource_id=job.id,
            metadata={
                "stage": job.stage,
                "attempt": job.attempt,
                "max_attempts": job.max_attempts,
                "error_code": "lease_expired",
                "resulting_status": job.status,
                "meeting_id": str(job.meeting_id),
            },
        )
        recovered.append(job)

    db.flush()
    return recovered
