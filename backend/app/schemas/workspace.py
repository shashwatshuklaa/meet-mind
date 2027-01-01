from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import Field, field_validator

from app.core.security import normalize_email
from app.models.workspace import WorkspaceRole
from app.schemas.common import RequestModel, ResponseModel


class WorkspaceCreateRequest(RequestModel):
    name: str = Field(min_length=1, max_length=120)


class WorkspaceUpdateRequest(RequestModel):
    name: str = Field(min_length=1, max_length=120)


class WorkspaceResponse(ResponseModel):
    id: uuid.UUID
    name: str
    slug: str
    storage_quota_bytes: int
    role: WorkspaceRole
    created_at: datetime
    updated_at: datetime


class MemberAddRequest(RequestModel):
    email: str = Field(min_length=3, max_length=320)
    role: WorkspaceRole = "viewer"

    @field_validator("email")
    @classmethod
    def check_email(cls, value: str) -> str:
        return normalize_email(value)


class MemberUpdateRequest(RequestModel):
    role: WorkspaceRole


class MemberResponse(ResponseModel):
    workspace_id: uuid.UUID
    user_id: uuid.UUID
    email: str
    display_name: str
    role: WorkspaceRole
    created_at: datetime
