from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Literal

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base

ExtractionRunStatus = Literal["running", "completed", "partial_completed", "failed"]
VerificationStatus = Literal["verified", "needs_review", "rejected"]
ReviewStatus = Literal["draft", "approved", "rejected"]
ReviewAction = Literal["approve", "reject", "edit", "reopen"]
DecisionKind = Literal["confirmed", "proposed"]
AssignmentStatus = Literal["assigned", "unassigned"]
ModelConfidence = Literal["high", "medium", "low"]


class ExtractionRun(Base):
    __tablename__ = "extraction_runs"
    __table_args__ = (
        ForeignKeyConstraint(
            ["meeting_id", "workspace_id"],
            ["meetings.id", "meetings.workspace_id"],
            name="fk_extraction_runs_meeting_workspace",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["transcript_id", "workspace_id"],
            ["transcripts.id", "transcripts.workspace_id"],
            name="fk_extraction_runs_transcript_workspace",
            ondelete="CASCADE",
        ),
        UniqueConstraint("meeting_id", "run_number", name="uq_extraction_runs_meeting_number"),
        UniqueConstraint("id", "workspace_id", name="uq_extraction_runs_id_workspace"),
        CheckConstraint("run_number >= 1", name="ck_extraction_runs_number_positive"),
        CheckConstraint(
            "status IN ('running', 'completed', 'partial_completed', 'failed')",
            name="ck_extraction_runs_status_valid",
        ),
        CheckConstraint("chunk_count >= 0", name="ck_extraction_runs_chunk_count_nonneg"),
        CheckConstraint("completed_chunks >= 0", name="ck_extraction_runs_completed_nonneg"),
        CheckConstraint("failed_chunks >= 0", name="ck_extraction_runs_failed_nonneg"),
        Index("ix_extraction_runs_meeting_created", "meeting_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    meeting_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    transcript_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    run_number: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="running")
    model_name: Mapped[str] = mapped_column(String(120), nullable=False)
    prompt_version: Mapped[str] = mapped_column(String(64), nullable=False)
    chunk_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    completed_chunks: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    failed_chunks: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    transcript_flags: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=list)
    latency_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    peak_rss_mib: Mapped[float | None] = mapped_column(Float, nullable=True)
    metadata_json: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    error_detail: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    summary: Mapped[MeetingSummary | None] = relationship(
        back_populates="extraction_run", uselist=False, cascade="all, delete-orphan"
    )
    decisions: Mapped[list[Decision]] = relationship(
        back_populates="extraction_run", cascade="all, delete-orphan"
    )
    action_items: Mapped[list[ActionItem]] = relationship(
        back_populates="extraction_run", cascade="all, delete-orphan"
    )


class MeetingSummary(Base):
    __tablename__ = "meeting_summaries"
    __table_args__ = (
        ForeignKeyConstraint(
            ["meeting_id", "workspace_id"],
            ["meetings.id", "meetings.workspace_id"],
            name="fk_meeting_summaries_meeting_workspace",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["extraction_run_id", "workspace_id"],
            ["extraction_runs.id", "extraction_runs.workspace_id"],
            name="fk_meeting_summaries_run_workspace",
            ondelete="CASCADE",
        ),
        UniqueConstraint("extraction_run_id", name="uq_meeting_summaries_run"),
        UniqueConstraint("id", "workspace_id", name="uq_meeting_summaries_id_workspace"),
        CheckConstraint(
            "verification_status IN ('verified', 'needs_review', 'rejected')",
            name="ck_meeting_summaries_ver_status",
        ),
        CheckConstraint(
            "review_status IN ('draft', 'approved', 'rejected')",
            name="ck_meeting_summaries_rev_status",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    meeting_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    extraction_run_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    overview: Mapped[str] = mapped_column(Text, nullable=False)
    original_overview: Mapped[str] = mapped_column(Text, nullable=False)
    discussion_topics: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=list)
    key_takeaways: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=list)
    unresolved_questions: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=list)
    key_outcomes: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=list)
    verification_status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="needs_review"
    )
    verification_flags: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=list)
    verification_reasons: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=list)
    review_status: Mapped[str] = mapped_column(String(32), nullable=False, default="draft")
    human_edited: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    edited_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    reviewed_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )

    extraction_run: Mapped[ExtractionRun] = relationship(back_populates="summary")
    evidence_references: Mapped[list[EvidenceReference]] = relationship(
        back_populates="summary",
        cascade="all, delete-orphan",
        overlaps="action_item,decision,evidence_references",
    )


class Decision(Base):
    __tablename__ = "decisions"
    __table_args__ = (
        ForeignKeyConstraint(
            ["meeting_id", "workspace_id"],
            ["meetings.id", "meetings.workspace_id"],
            name="fk_decisions_meeting_workspace",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["extraction_run_id", "workspace_id"],
            ["extraction_runs.id", "extraction_runs.workspace_id"],
            name="fk_decisions_run_workspace",
            ondelete="CASCADE",
        ),
        UniqueConstraint("id", "workspace_id", name="uq_decisions_id_workspace"),
        CheckConstraint("kind IN ('confirmed', 'proposed')", name="ck_decisions_kind_valid"),
        CheckConstraint(
            "model_confidence IN ('high', 'medium', 'low')",
            name="ck_decisions_confidence_valid",
        ),
        CheckConstraint(
            "verification_status IN ('verified', 'needs_review', 'rejected')",
            name="ck_decisions_ver_status",
        ),
        CheckConstraint(
            "review_status IN ('draft', 'approved', 'rejected')",
            name="ck_decisions_rev_status",
        ),
        Index("ix_decisions_meeting_run", "meeting_id", "extraction_run_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    meeting_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    extraction_run_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    statement: Mapped[str] = mapped_column(Text, nullable=False)
    original_statement: Mapped[str] = mapped_column(Text, nullable=False)
    context: Mapped[str | None] = mapped_column(Text, nullable=True)
    speaker_label: Mapped[str | None] = mapped_column(String(120), nullable=True)
    model_confidence: Mapped[str] = mapped_column(String(16), nullable=False, default="medium")
    verification_status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="needs_review"
    )
    verification_flags: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=list)
    verification_reasons: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=list)
    review_status: Mapped[str] = mapped_column(String(32), nullable=False, default="draft")
    human_edited: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    edited_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    reviewed_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )

    extraction_run: Mapped[ExtractionRun] = relationship(back_populates="decisions")
    evidence_references: Mapped[list[EvidenceReference]] = relationship(
        back_populates="decision",
        cascade="all, delete-orphan",
        overlaps="action_item,evidence_references,summary",
    )


class ActionItem(Base):
    __tablename__ = "action_items"
    __table_args__ = (
        ForeignKeyConstraint(
            ["meeting_id", "workspace_id"],
            ["meetings.id", "meetings.workspace_id"],
            name="fk_action_items_meeting_workspace",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["extraction_run_id", "workspace_id"],
            ["extraction_runs.id", "extraction_runs.workspace_id"],
            name="fk_action_items_run_workspace",
            ondelete="CASCADE",
        ),
        UniqueConstraint("id", "workspace_id", name="uq_action_items_id_workspace"),
        CheckConstraint(
            "assignment_status IN ('assigned', 'unassigned')",
            name="ck_action_items_assignment_valid",
        ),
        CheckConstraint(
            "model_confidence IN ('high', 'medium', 'low')",
            name="ck_action_items_confidence_valid",
        ),
        CheckConstraint(
            "verification_status IN ('verified', 'needs_review', 'rejected')",
            name="ck_action_items_ver_status",
        ),
        CheckConstraint(
            "review_status IN ('draft', 'approved', 'rejected')",
            name="ck_action_items_rev_status",
        ),
        # Hard database guarantee: AI action items can NEVER become auto-executable.
        CheckConstraint("executable = false", name="ck_action_items_non_executable"),
        Index("ix_action_items_meeting_run", "meeting_id", "extraction_run_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    meeting_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    extraction_run_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    task: Mapped[str] = mapped_column(Text, nullable=False)
    original_task: Mapped[str] = mapped_column(Text, nullable=False)
    owner_raw: Mapped[str | None] = mapped_column(String(120), nullable=True)
    owner_participant_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("participants.id", ondelete="SET NULL"), nullable=True
    )
    deadline_raw: Mapped[str | None] = mapped_column(String(120), nullable=True)
    assignment_status: Mapped[str] = mapped_column(String(32), nullable=False, default="unassigned")
    speaker_label: Mapped[str | None] = mapped_column(String(120), nullable=True)
    model_confidence: Mapped[str] = mapped_column(String(16), nullable=False, default="medium")
    verification_status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="needs_review"
    )
    verification_flags: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=list)
    verification_reasons: Mapped[list[str]] = mapped_column(JSONB, nullable=False, default=list)
    review_status: Mapped[str] = mapped_column(String(32), nullable=False, default="draft")
    human_edited: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    executable: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    edited_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    reviewed_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )

    extraction_run: Mapped[ExtractionRun] = relationship(back_populates="action_items")
    evidence_references: Mapped[list[EvidenceReference]] = relationship(
        back_populates="action_item",
        cascade="all, delete-orphan",
        overlaps="decision,evidence_references,summary",
    )


class EvidenceReference(Base):
    """Relationally enforceable exclusive-arc FK link to immutable transcript turns.

    Enforces ``num_nonnulls(summary_id, decision_id, action_item_id) = 1`` at the
    PostgreSQL level instead of unenforced polymorphic target_type/target_id columns.
    """

    __tablename__ = "evidence_references"
    __table_args__ = (
        ForeignKeyConstraint(
            ["summary_id", "workspace_id"],
            ["meeting_summaries.id", "meeting_summaries.workspace_id"],
            name="fk_evidence_summary_workspace",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["decision_id", "workspace_id"],
            ["decisions.id", "decisions.workspace_id"],
            name="fk_evidence_decision_workspace",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["action_item_id", "workspace_id"],
            ["action_items.id", "action_items.workspace_id"],
            name="fk_evidence_action_workspace",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["segment_id", "workspace_id"],
            ["transcript_segments.id", "transcript_segments.workspace_id"],
            name="fk_evidence_segment_workspace",
            ondelete="CASCADE",
        ),
        CheckConstraint(
            "num_nonnulls(summary_id, decision_id, action_item_id) = 1",
            name="ck_evidence_exclusive_arc",
        ),
        CheckConstraint("turn_index >= 0", name="ck_evidence_turn_nonneg"),
        CheckConstraint("start_ms >= 0", name="ck_evidence_start_nonneg"),
        CheckConstraint("end_ms >= start_ms", name="ck_evidence_end_ge_start"),
        Index("ix_evidence_summary_id", "summary_id"),
        Index("ix_evidence_decision_id", "decision_id"),
        Index("ix_evidence_action_item_id", "action_item_id"),
        Index("ix_evidence_segment_id", "segment_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    summary_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    decision_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    action_item_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    segment_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    turn_index: Mapped[int] = mapped_column(Integer, nullable=False)
    quote_snapshot: Mapped[str] = mapped_column(Text, nullable=False)
    speaker_label_snapshot: Mapped[str | None] = mapped_column(String(120), nullable=True)
    start_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    end_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    summary: Mapped[MeetingSummary | None] = relationship(
        back_populates="evidence_references",
        overlaps="action_item,decision,evidence_references",
    )
    decision: Mapped[Decision | None] = relationship(
        back_populates="evidence_references",
        overlaps="action_item,evidence_references,summary",
    )
    action_item: Mapped[ActionItem | None] = relationship(
        back_populates="evidence_references",
        overlaps="decision,evidence_references,summary",
    )


class ReviewRecord(Base):
    """Immutable human review/edit history using exclusive-arc relational FKs."""

    __tablename__ = "review_records"
    __table_args__ = (
        ForeignKeyConstraint(
            ["meeting_id", "workspace_id"],
            ["meetings.id", "meetings.workspace_id"],
            name="fk_review_records_meeting_workspace",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["summary_id", "workspace_id"],
            ["meeting_summaries.id", "meeting_summaries.workspace_id"],
            name="fk_review_summary_workspace",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["decision_id", "workspace_id"],
            ["decisions.id", "decisions.workspace_id"],
            name="fk_review_decision_workspace",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["action_item_id", "workspace_id"],
            ["action_items.id", "action_items.workspace_id"],
            name="fk_review_action_workspace",
            ondelete="CASCADE",
        ),
        CheckConstraint(
            "num_nonnulls(summary_id, decision_id, action_item_id) = 1",
            name="ck_review_exclusive_arc",
        ),
        CheckConstraint(
            "action IN ('approve', 'reject', 'edit', 'reopen')",
            name="ck_review_action_valid",
        ),
        Index("ix_review_records_meeting_created", "meeting_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    meeting_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    summary_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    decision_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    action_item_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    action: Mapped[str] = mapped_column(String(32), nullable=False)
    actor_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    previous_state: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    new_state: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    note: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
