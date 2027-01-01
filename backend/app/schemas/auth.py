from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import Field, field_validator

from app.core.security import normalize_email
from app.schemas.common import RequestModel, ResponseModel


class RegisterRequest(RequestModel):
    email: str = Field(min_length=3, max_length=320)
    password: str = Field(min_length=10, max_length=128)
    display_name: str = Field(min_length=1, max_length=120)
    workspace_name: str | None = Field(default=None, min_length=1, max_length=120)

    @field_validator("email")
    @classmethod
    def check_email(cls, value: str) -> str:
        return normalize_email(value)


class LoginRequest(RequestModel):
    email: str = Field(min_length=3, max_length=320)
    password: str = Field(min_length=1, max_length=128)

    @field_validator("email")
    @classmethod
    def check_email(cls, value: str) -> str:
        return normalize_email(value)


class UserResponse(ResponseModel):
    id: uuid.UUID
    email: str
    display_name: str
    created_at: datetime


class AuthSessionResponse(ResponseModel):
    user: UserResponse
    csrf_token: str
    session_expires_at: datetime


class SessionInfoResponse(ResponseModel):
    user: UserResponse
    session_expires_at: datetime
    csrf_header_name: str


class CsrfResponse(ResponseModel):
    csrf_token: str
    csrf_header_name: str
