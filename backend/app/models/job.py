from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Literal

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base

JobStage = Literal["normalize", "transcribe", "extract", "verify", "embed"]
JobStatus = Literal[
    "queued",
    "leased",
    "running",
    "awaiting_user",
    "partial_completed",
    "completed",
    "failed",
    "cancelled",
]


class ProcessingJob(Base):
    __tablename__ = "processing_jobs"
    __table_args__ = (
        ForeignKeyConstraint(
            ["meeting_id", "workspace_id"],
            ["meetings.id", "meetings.workspace_id"],
            name="fk_processing_jobs_meeting_workspace",
            ondelete="CASCADE",
        ),
        UniqueConstraint(
            "workspace_id", "idempotency_key", name="uq_processing_jobs_workspace_idempotency"
        ),
        CheckConstraint(
            "stage IN ('normalize', 'transcribe', 'extract', 'verify', 'embed')",
            name="ck_processing_jobs_stage_valid",
        ),
        CheckConstraint(
            "status IN ('queued', 'leased', 'running', 'awaiting_user', "
            "'partial_completed', 'completed', 'failed', 'cancelled')",
            name="ck_processing_jobs_status_valid",
        ),
        CheckConstraint("attempt >= 0", name="ck_processing_jobs_attempt_nonneg"),
        CheckConstraint("max_attempts >= 1", name="ck_processing_jobs_max_attempts_positive"),
        CheckConstraint("manual_retry_count >= 0", name="ck_processing_jobs_manual_retry_nonneg"),
        Index("ix_processing_jobs_meeting_created", "meeting_id", "created_at"),
        Index(
            "ix_processing_jobs_runnable",
            "available_at",
            "created_at",
            postgresql_where=text("status = 'queued' AND cancel_requested_at IS NULL"),
        ),
        Index(
            "ix_processing_jobs_expired_leases",
            "lease_expires_at",
            postgresql_where=text("status IN ('leased', 'running')"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    meeting_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    audio_asset_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("audio_assets.id", ondelete="SET NULL"), nullable=True
    )
    stage: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="queued")
    idempotency_key: Mapped[str | None] = mapped_column(String(128), nullable=True)
    attempt: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=3)
    manual_retry_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    available_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    lease_owner: Mapped[str | None] = mapped_column(String(120), nullable=True)
    lease_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    cancel_requested_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    checkpoint: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error_detail: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )
