from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Literal

from pydantic import Field

from app.models.intelligence import (
    AssignmentStatus,
    DecisionKind,
    ExtractionRunStatus,
    ModelConfidence,
    ReviewAction,
    ReviewStatus,
    VerificationStatus,
)
from app.schemas.common import RequestModel, ResponseModel


class LLMHealthResponse(ResponseModel):
    reachable: bool
    model_available: bool
    model_name: str
    available_models: list[str]
    detail: str | None = None


class EvidenceReferenceResponse(ResponseModel):
    id: uuid.UUID
    segment_id: uuid.UUID
    turn_index: int
    quote_snapshot: str
    speaker_label_snapshot: str | None
    start_ms: int
    end_ms: int


class ExtractionRunSummaryResponse(ResponseModel):
    id: uuid.UUID
    meeting_id: uuid.UUID
    transcript_id: uuid.UUID
    run_number: int
    status: ExtractionRunStatus
    model_name: str
    prompt_version: str
    chunk_count: int
    completed_chunks: int
    failed_chunks: int
    transcript_flags: list[str]
    latency_ms: int | None
    peak_rss_mib: float | None
    error_detail: str | None
    created_at: datetime
    completed_at: datetime | None


class MeetingSummaryResponse(ResponseModel):
    id: uuid.UUID
    meeting_id: uuid.UUID
    extraction_run_id: uuid.UUID
    overview: str
    original_overview: str
    discussion_topics: list[str]
    key_takeaways: list[str]
    unresolved_questions: list[str]
    key_outcomes: list[str]
    verification_status: VerificationStatus
    verification_flags: list[str]
    verification_reasons: list[str]
    review_status: ReviewStatus
    human_edited: bool
    edited_by: uuid.UUID | None
    reviewed_by: uuid.UUID | None
    reviewed_at: datetime | None
    updated_at: datetime


class DecisionResponse(ResponseModel):
    id: uuid.UUID
    meeting_id: uuid.UUID
    extraction_run_id: uuid.UUID
    kind: DecisionKind
    statement: str
    original_statement: str
    context: str | None
    speaker_label: str | None
    model_confidence: ModelConfidence
    verification_status: VerificationStatus
    verification_flags: list[str]
    verification_reasons: list[str]
    review_status: ReviewStatus
    human_edited: bool
    edited_by: uuid.UUID | None
    reviewed_by: uuid.UUID | None
    reviewed_at: datetime | None
    evidence_references: list[EvidenceReferenceResponse]
    updated_at: datetime


class ActionItemResponse(ResponseModel):
    id: uuid.UUID
    meeting_id: uuid.UUID
    extraction_run_id: uuid.UUID
    task: str
    original_task: str
    owner_raw: str | None
    owner_participant_id: uuid.UUID | None
    deadline_raw: str | None
    assignment_status: AssignmentStatus
    speaker_label: str | None
    model_confidence: ModelConfidence
    verification_status: VerificationStatus
    verification_flags: list[str]
    verification_reasons: list[str]
    review_status: ReviewStatus
    human_edited: bool
    executable: Literal[False]
    edited_by: uuid.UUID | None
    reviewed_by: uuid.UUID | None
    reviewed_at: datetime | None
    evidence_references: list[EvidenceReferenceResponse]
    updated_at: datetime


class ReviewRecordResponse(ResponseModel):
    id: uuid.UUID
    meeting_id: uuid.UUID
    summary_id: uuid.UUID | None
    decision_id: uuid.UUID | None
    action_item_id: uuid.UUID | None
    action: ReviewAction
    actor_id: uuid.UUID | None
    previous_state: dict[str, Any]
    new_state: dict[str, Any]
    note: str | None
    created_at: datetime


class IntelligencePayloadResponse(ResponseModel):
    run: ExtractionRunSummaryResponse
    summary: MeetingSummaryResponse | None
    decisions: list[DecisionResponse]
    action_items: list[ActionItemResponse]
    preserved_reviewed_decisions: list[DecisionResponse]
    preserved_reviewed_actions: list[ActionItemResponse]
    available_runs: list[ExtractionRunSummaryResponse]


class ReviewActionRequest(RequestModel):
    action: Literal["approve", "reject", "reopen"]
    note: str | None = Field(default=None, max_length=1000)


class SummaryUpdateRequest(RequestModel):
    overview: str | None = Field(default=None, min_length=1, max_length=5000)
    discussion_topics: list[str] | None = Field(default=None, max_length=30)
    key_takeaways: list[str] | None = Field(default=None, max_length=30)
    unresolved_questions: list[str] | None = Field(default=None, max_length=30)
    key_outcomes: list[str] | None = Field(default=None, max_length=30)
    note: str | None = Field(default=None, max_length=1000)


class DecisionUpdateRequest(RequestModel):
    statement: str | None = Field(default=None, min_length=1, max_length=2000)
    context: str | None = Field(default=None, max_length=2000)
    kind: DecisionKind | None = None
    note: str | None = Field(default=None, max_length=1000)


class ActionItemUpdateRequest(RequestModel):
    task: str | None = Field(default=None, min_length=1, max_length=2000)
    owner_raw: str | None = Field(default=None, max_length=120)
    deadline_raw: str | None = Field(default=None, max_length=120)
    assignment_status: AssignmentStatus | None = None
    note: str | None = Field(default=None, max_length=1000)
