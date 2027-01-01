from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from pydantic import Field

from app.models.transcript import SpeakerAssignmentSource, TranscriptSource
from app.schemas.common import RequestModel, ResponseModel


class SpeakerCreateRequest(RequestModel):
    label: str = Field(min_length=1, max_length=120)
    participant_id: uuid.UUID | None = None
    color_token: str | None = Field(default=None, max_length=32)


class SpeakerUpdateRequest(RequestModel):
    label: str | None = Field(default=None, min_length=1, max_length=120)
    participant_id: uuid.UUID | None = None
    color_token: str | None = Field(default=None, max_length=32)


class SpeakerResponse(ResponseModel):
    id: uuid.UUID
    meeting_id: uuid.UUID
    participant_id: uuid.UUID | None
    label: str
    color_token: str | None
    created_at: datetime
    updated_at: datetime


class WorkspaceSpeakerResponse(ResponseModel):
    id: uuid.UUID
    meeting_id: uuid.UUID
    meeting_title: str
    label: str


class SpeakerAssignmentUpdateRequest(RequestModel):
    speaker_id: uuid.UUID | None = None


class BulkSpeakerAssignRequest(RequestModel):
    segment_ids: list[uuid.UUID] = Field(min_length=1, max_length=500)
    speaker_id: uuid.UUID | None = None


class SegmentSpeakerResponse(ResponseModel):
    speaker_id: uuid.UUID | None
    label: str | None
    color_token: str | None
    source: SpeakerAssignmentSource
    assigned_by: uuid.UUID | None
    assigned_at: datetime


class TranscriptSegmentUpdateRequest(RequestModel):
    display_text: str = Field(min_length=1, max_length=10000)


class TranscriptSegmentResponse(ResponseModel):
    id: uuid.UUID
    transcript_id: uuid.UUID
    segment_index: int
    start_ms: int
    end_ms: int
    raw_text: str
    display_text: str
    channel: int | None
    is_overlap: bool
    words: list[dict[str, Any]] | None
    speaker: SegmentSpeakerResponse | None
    updated_at: datetime


class TranscriptResponse(ResponseModel):
    id: uuid.UUID
    meeting_id: uuid.UUID
    audio_asset_id: uuid.UUID | None
    version: int
    source: TranscriptSource
    language: str
    model_version: str | None
    duration_seconds: float | None
    is_active: bool
    metadata_json: dict[str, Any] | None
    created_at: datetime
    segments: list[TranscriptSegmentResponse]
    speakers: list[SpeakerResponse]
    available_versions: list[int]
