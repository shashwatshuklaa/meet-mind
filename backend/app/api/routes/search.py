from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.api.deps import (
    AuthContext,
    enforce_rate_limit,
    get_auth_context,
    get_search_rate_limiter,
    require_csrf,
    require_workspace_access,
)
from app.core.config import Settings, get_settings
from app.core.rate_limit import SlidingWindowRateLimiter
from app.db.session import get_db_session
from app.providers.embedding import EmbeddingProvider
from app.schemas.search import SearchHealthResponse, SearchRequest, SearchResponse
from app.services.search import check_search_health, execute_workspace_search
from app.services.search_indexing import default_embedding_provider

router = APIRouter(tags=["search"])


def get_embedding_provider(
    settings: Settings = Depends(get_settings),
) -> EmbeddingProvider:
    return default_embedding_provider(settings)


@router.get("/workspaces/{workspace_id}/search/health", response_model=SearchHealthResponse)
def get_search_health(
    workspace_id: uuid.UUID,
    auth: AuthContext = Depends(get_auth_context),
    db: Session = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
    embedding_provider: EmbeddingProvider = Depends(get_embedding_provider),
) -> SearchHealthResponse:
    require_workspace_access(db, workspace_id=workspace_id, user_id=auth.user.id, min_role="viewer")
    return check_search_health(db, settings=settings, embedding_provider=embedding_provider)


@router.post("/workspaces/{workspace_id}/search", response_model=SearchResponse)
def search_workspace_meetings(
    workspace_id: uuid.UUID,
    payload: SearchRequest,
    auth: AuthContext = Depends(require_csrf),
    db: Session = Depends(get_db_session),
    settings: Settings = Depends(get_settings),
    embedding_provider: EmbeddingProvider = Depends(get_embedding_provider),
    limiter: SlidingWindowRateLimiter = Depends(get_search_rate_limiter),
) -> SearchResponse:
    workspace, _ = require_workspace_access(
        db, workspace_id=workspace_id, user_id=auth.user.id, min_role="viewer"
    )
    enforce_rate_limit(
        limiter,
        f"search:ws:{workspace.id}:u:{auth.user.id}",
        message="Too many search requests. Please try again shortly.",
    )
    return execute_workspace_search(
        db,
        workspace_id=workspace.id,
        query=payload.query,
        settings=settings,
        embedding_provider=embedding_provider,
        meeting_id=payload.meeting_id,
        speaker_id=payload.speaker_id,
        date_from=payload.date_from,
        date_to=payload.date_to,
        mode=payload.mode,
        limit=payload.limit,
        offset=payload.offset,
    )
