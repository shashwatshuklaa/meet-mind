from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

SearchMode = Literal["hybrid", "fts"]
EffectiveSearchMode = Literal["hybrid", "fts", "fts_fallback"]
MatchType = Literal["hybrid", "lexical", "semantic"]

# Maximum candidate rows retrieved per retrieval branch (lexical / semantic).
# Bounding pagination strictly to ``offset + limit <= MAX_SEARCH_CANDIDATE_POOL``
# guarantees deterministic paging without silently returning empty tail pages.
MAX_SEARCH_CANDIDATE_POOL = 100
MAX_SEARCH_OFFSET = MAX_SEARCH_CANDIDATE_POOL - 1


def _as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


class SearchRequest(BaseModel):
    """Workspace-scoped historical meeting search request."""

    model_config = ConfigDict(extra="forbid")

    query: str = Field(min_length=1, max_length=1000)
    meeting_id: uuid.UUID | None = None
    speaker_id: uuid.UUID | None = None
    date_from: datetime | None = None
    date_to: datetime | None = None
    mode: SearchMode = "hybrid"
    limit: int = Field(default=15, ge=1, le=MAX_SEARCH_CANDIDATE_POOL)
    offset: int = Field(
        default=0,
        ge=0,
        le=MAX_SEARCH_OFFSET,
        description=(
            f"Zero-based offset within the retrieved candidate pool "
            f"(0..{MAX_SEARCH_OFFSET}; offset + limit must not exceed "
            f"{MAX_SEARCH_CANDIDATE_POOL})."
        ),
    )

    @field_validator("query")
    @classmethod
    def validate_and_normalize_query(cls, value: str) -> str:
        if "\x00" in value:
            raise ValueError("Search query must not contain null bytes.")
        normalized = " ".join(value.split())
        if not normalized:
            raise ValueError("Search query must not be empty.")
        return normalized

    @model_validator(mode="after")
    def validate_bounds(self) -> SearchRequest:
        if self.date_from is not None:
            self.date_from = _as_utc(self.date_from)
        if self.date_to is not None:
            self.date_to = _as_utc(self.date_to)
        if (
            self.date_from is not None
            and self.date_to is not None
            and self.date_from > self.date_to
        ):
            raise ValueError("date_from must not be after date_to.")
        if self.offset + self.limit > MAX_SEARCH_CANDIDATE_POOL:
            raise ValueError(
                f"offset + limit must not exceed {MAX_SEARCH_CANDIDATE_POOL} "
                "(maximum retrieved candidate pool size per branch)."
            )
        return self


class SnippetHighlight(BaseModel):
    """Character offset span inside ``snippet`` to render safely as highlighted text."""

    start: int = Field(ge=0)
    end: int = Field(ge=0)


class SearchSpeakerInfo(BaseModel):
    speaker_id: uuid.UUID
    label: str


class SearchScores(BaseModel):
    rrf: float
    lexical_rank: int | None = None
    semantic_rank: int | None = None


class SearchResultItem(BaseModel):
    chunk_id: uuid.UUID
    meeting_id: uuid.UUID
    meeting_title: str
    meeting_date: datetime
    transcript_id: uuid.UUID
    primary_segment_id: uuid.UUID
    segment_ids: list[uuid.UUID]
    start_ms: int
    end_ms: int
    speakers: list[SearchSpeakerInfo]
    snippet: str
    snippet_highlights: list[SnippetHighlight]
    match_type: MatchType
    embedding_stale: bool
    scores: SearchScores


class SearchResponse(BaseModel):
    query: str
    requested_mode: SearchMode
    effective_mode: EffectiveSearchMode
    degraded_reason: str | None = None
    embedding_version: str
    rrf_k: int
    total_candidates: int = Field(
        description=(
            "Number of deduplicated candidates in the retrieved candidate pool "
            "(bounded per branch), not the total number of matching database rows."
        )
    )
    candidates_truncated: bool = Field(
        default=False,
        description=(
            "True when at least one retrieval branch filled its candidate pool limit, "
            "indicating additional matching rows may exist beyond the retrieved pool."
        ),
    )
    limit: int
    offset: int
    items: list[SearchResultItem]


class SearchHealthResponse(BaseModel):
    status: Literal["ok", "degraded", "unavailable"]
    database_ok: bool
    fts_available: bool
    pgvector_available: bool
    semantic_available: bool
    model_name: str
    embedding_dim: int
    embedding_version: str
    detail: str | None = None
