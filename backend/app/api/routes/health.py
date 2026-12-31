from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Response, status
from pydantic import BaseModel

from app.core.config import get_settings
from app.db.session import check_database_readiness

router = APIRouter(prefix="/health", tags=["health"])


class LivenessResponse(BaseModel):
    status: Literal["ok"]
    service: str
    environment: str


class ReadinessResponse(BaseModel):
    status: Literal["ready", "unavailable"]
    database: Literal["ok", "unavailable"]
    pgvector_enabled: bool


@router.get("/live", response_model=LivenessResponse, status_code=status.HTTP_200_OK)
def liveness() -> LivenessResponse:
    """Report whether the API process is running."""
    settings = get_settings()
    return LivenessResponse(
        status="ok",
        service=settings.app_name,
        environment=settings.app_env,
    )


@router.get("/ready", response_model=ReadinessResponse)
def readiness(response: Response) -> ReadinessResponse:
    """Report whether the API and PostgreSQL database are ready to serve traffic."""
    health = check_database_readiness()
    if not health.connected:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        return ReadinessResponse(
            status="unavailable",
            database="unavailable",
            pgvector_enabled=False,
        )
    response.status_code = status.HTTP_200_OK
    return ReadinessResponse(
        status="ready",
        database="ok",
        pgvector_enabled=health.pgvector_enabled,
    )
