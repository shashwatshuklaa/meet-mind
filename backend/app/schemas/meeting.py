from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import Field, field_validator

from app.core.security import normalize_email
from app.models.meeting import MeetingStatus
from app.schemas.audio import AudioAssetResponse
from app.schemas.common import RequestModel, ResponseModel


class ParticipantCreateRequest(RequestModel):
    display_name: str = Field(min_length=1, max_length=120)
    email: str | None = Field(default=None, max_length=320)
    role_label: str | None = Field(default=None, max_length=80)

    @field_validator("email")
    @classmethod
    def check_email(cls, value: str | None) -> str | None:
        if value is None or not value.strip():
            return None
        return normalize_email(value)


class ParticipantUpdateRequest(RequestModel):
    display_name: str | None = Field(default=None, min_length=1, max_length=120)
    email: str | None = Field(default=None, max_length=320)
    role_label: str | None = Field(default=None, max_length=80)

    @field_validator("email")
    @classmethod
    def check_email(cls, value: str | None) -> str | None:
        if value is None or not value.strip():
            return None
        return normalize_email(value)


class ParticipantResponse(ResponseModel):
    id: uuid.UUID
    meeting_id: uuid.UUID
    display_name: str
    email: str | None
    role_label: str | None
    created_at: datetime


class MeetingCreateRequest(RequestModel):
    title: str = Field(min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=4000)
    language: str = Field(default="en", min_length=2, max_length=16)
    recorded_at: datetime | None = None


class MeetingUpdateRequest(RequestModel):
    title: str | None = Field(default=None, min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=4000)
    language: str | None = Field(default=None, min_length=2, max_length=16)
    recorded_at: datetime | None = None
    status: MeetingStatus | None = None


class MeetingResponse(ResponseModel):
    id: uuid.UUID
    workspace_id: uuid.UUID
    title: str
    description: str | None
    language: str
    recorded_at: datetime | None
    duration_seconds: float | None
    status: MeetingStatus
    created_by: uuid.UUID | None
    created_at: datetime
    updated_at: datetime


class MeetingDetailResponse(MeetingResponse):
    participants: list[ParticipantResponse]
    audio_assets: list[AudioAssetResponse]


class MeetingListResponse(ResponseModel):
    items: list[MeetingResponse]
    total: int
    limit: int
    offset: int
