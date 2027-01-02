from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from pydantic import Field

from app.models.job import JobStage, JobStatus
from app.schemas.common import RequestModel, ResponseModel


class JobCreateRequest(RequestModel):
    stage: JobStage = "normalize"
    audio_asset_id: uuid.UUID | None = None
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)


class JobResponse(ResponseModel):
    id: uuid.UUID
    workspace_id: uuid.UUID
    meeting_id: uuid.UUID
    audio_asset_id: uuid.UUID | None
    stage: JobStage
    status: JobStatus
    idempotency_key: str | None
    attempt: int
    max_attempts: int
    manual_retry_count: int = 0
    available_at: datetime
    lease_expires_at: datetime | None
    heartbeat_at: datetime | None
    cancel_requested_at: datetime | None
    started_at: datetime | None
    finished_at: datetime | None
    checkpoint: dict[str, Any] | None
    error_code: str | None
    error_detail: str | None
    created_at: datetime
    updated_at: datetime
