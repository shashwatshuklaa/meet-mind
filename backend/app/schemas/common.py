from __future__ import annotations

from pydantic import BaseModel, ConfigDict


class RequestModel(BaseModel):
    """Strict base schema rejecting unexpected fields on API inputs."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class ResponseModel(BaseModel):
    """Base schema for ORM-backed API responses."""

    model_config = ConfigDict(from_attributes=True)
