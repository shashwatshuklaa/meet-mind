from __future__ import annotations

import logging
import uuid
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.errors import AppError
from app.models.meeting import Meeting
from app.models.search import SearchChunkSegment
from app.models.transcript import Speaker, SpeakerAssignment
from app.providers.embedding import EmbeddingError, EmbeddingProvider
from app.schemas.search import (
    MAX_SEARCH_CANDIDATE_POOL,
    MAX_SEARCH_OFFSET,
    EffectiveSearchMode,
    MatchType,
    SearchHealthResponse,
    SearchMode,
    SearchResponse,
    SearchResultItem,
    SearchScores,
    SearchSpeakerInfo,
    SnippetHighlight,
)
from app.services.search_indexing import default_embedding_provider

logger = logging.getLogger(__name__)

# Private-use Unicode delimiters passed to ts_headline so no raw HTML tags are emitted.
_HL_START = "\ue000"
_HL_END = "\ue001"
_MIN_CANDIDATE_POOL = 40


@dataclass(frozen=True)
class RankedCandidate:
    chunk_id: uuid.UUID
    meeting_id: uuid.UUID
    meeting_title: str
    meeting_date: datetime
    transcript_id: uuid.UUID
    primary_segment_id: uuid.UUID
    start_ms: int
    end_ms: int
    content: str
    snippet_raw: str
    embedding_stale: bool
    rank: int


@dataclass(frozen=True)
class FusedCandidate:
    chunk_id: uuid.UUID
    meeting_id: uuid.UUID
    meeting_title: str
    meeting_date: datetime
    transcript_id: uuid.UUID
    primary_segment_id: uuid.UUID
    start_ms: int
    end_ms: int
    snippet: str
    snippet_highlights: list[SnippetHighlight]
    embedding_stale: bool
    match_type: MatchType
    rrf_score: float
    lexical_rank: int | None
    semantic_rank: int | None


def normalize_search_query(raw: str, *, max_length: int) -> str:
    """Validate and normalize a raw user search query."""
    if "\x00" in raw:
        raise AppError(
            status_code=422,
            code="invalid_search_query",
            message="Search query must not contain null bytes.",
        )
    normalized = " ".join(raw.split())
    if not normalized:
        raise AppError(
            status_code=422,
            code="invalid_search_query",
            message="Search query must not be empty.",
        )
    if len(normalized) > max_length:
        raise AppError(
            status_code=422,
            code="search_query_too_long",
            message=f"Search query exceeds the maximum length of {max_length} characters.",
        )
    return normalized


def compute_rrf_score(
    *,
    lexical_rank: int | None,
    semantic_rank: int | None,
    k: int,
) -> float:
    """Compute Reciprocal Rank Fusion score: sum(1 / (k + rank))."""
    if k < 1:
        raise ValueError("RRF constant k must be at least 1.")
    score = 0.0
    if lexical_rank is not None:
        if lexical_rank < 1:
            raise ValueError("Rank values must be 1-indexed positive integers.")
        score += 1.0 / (k + lexical_rank)
    if semantic_rank is not None:
        if semantic_rank < 1:
            raise ValueError("Rank values must be 1-indexed positive integers.")
        score += 1.0 / (k + semantic_rank)
    return score


def parse_highlighted_snippet(raw: str) -> tuple[str, list[SnippetHighlight]]:
    """Strip internal highlight markers and return plain text + safe offset spans."""
    cleaned_source = raw.replace("\x00", "")
    out: list[str] = []
    highlights: list[SnippetHighlight] = []
    cursor = 0
    out_len = 0

    while cursor < len(cleaned_source):
        start_idx = cleaned_source.find(_HL_START, cursor)
        if start_idx == -1:
            tail = cleaned_source[cursor:].replace(_HL_END, "")
            out.append(tail)
            out_len += len(tail)
            break

        before = cleaned_source[cursor:start_idx].replace(_HL_END, "")
        out.append(before)
        out_len += len(before)

        end_idx = cleaned_source.find(_HL_END, start_idx + 1)
        if end_idx == -1:
            rest = cleaned_source[start_idx + 1 :].replace(_HL_START, "")
            out.append(rest)
            out_len += len(rest)
            break

        segment = cleaned_source[start_idx + 1 : end_idx].replace(_HL_START, "")
        span_start = out_len
        out.append(segment)
        out_len += len(segment)
        if segment:
            highlights.append(SnippetHighlight(start=span_start, end=out_len))
        cursor = end_idx + 1

    return "".join(out), highlights


def build_plain_snippet(content: str, *, max_chars: int = 260) -> str:
    """Return a clean word-boundary plain-text snippet without HTML markup."""
    cleaned = content.replace("\x00", "").replace(_HL_START, "").replace(_HL_END, "")
    cleaned = " ".join(cleaned.split())
    if len(cleaned) <= max_chars:
        return cleaned
    window = cleaned[:max_chars]
    space = window.rfind(" ")
    if space >= max_chars // 2:
        return window[:space].rstrip() + "..."
    return window.rstrip() + "..."


def _sort_timestamp(dt: datetime) -> float:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC).timestamp()
    return dt.astimezone(UTC).timestamp()


def fuse_rrf_rankings(
    lexical_candidates: Sequence[RankedCandidate],
    semantic_candidates: Sequence[RankedCandidate],
    *,
    k: int,
) -> list[FusedCandidate]:
    """Deduplicate and merge lexical + semantic candidate lists using RRF."""
    by_chunk: dict[uuid.UUID, dict[str, Any]] = {}

    for cand in lexical_candidates:
        entry = by_chunk.setdefault(
            cand.chunk_id,
            {"lexical": None, "semantic": None, "base": cand},
        )
        # Keep best (lowest) rank if duplicates somehow occur.
        if entry["lexical"] is None or cand.rank < entry["lexical"].rank:
            entry["lexical"] = cand
            entry["base"] = cand

    for cand in semantic_candidates:
        entry = by_chunk.setdefault(
            cand.chunk_id,
            {"lexical": None, "semantic": None, "base": cand},
        )
        if entry["semantic"] is None or cand.rank < entry["semantic"].rank:
            entry["semantic"] = cand

    fused: list[FusedCandidate] = []
    for chunk_id, entry in by_chunk.items():
        lex: RankedCandidate | None = entry["lexical"]
        sem: RankedCandidate | None = entry["semantic"]
        base: RankedCandidate = lex if lex is not None else sem  # type: ignore[assignment]
        lex_rank = lex.rank if lex is not None else None
        sem_rank = sem.rank if sem is not None else None

        if lex_rank is not None and sem_rank is not None:
            match_type: MatchType = "hybrid"
            snippet, highlights = parse_highlighted_snippet(lex.snippet_raw)  # type: ignore[union-attr]
        elif lex_rank is not None:
            match_type = "lexical"
            snippet, highlights = parse_highlighted_snippet(lex.snippet_raw)  # type: ignore[union-attr]
        else:
            match_type = "semantic"
            snippet = build_plain_snippet(base.content)
            highlights = []

        rrf_score = compute_rrf_score(
            lexical_rank=lex_rank,
            semantic_rank=sem_rank,
            k=k,
        )
        fused.append(
            FusedCandidate(
                chunk_id=chunk_id,
                meeting_id=base.meeting_id,
                meeting_title=base.meeting_title,
                meeting_date=base.meeting_date,
                transcript_id=base.transcript_id,
                primary_segment_id=base.primary_segment_id,
                start_ms=base.start_ms,
                end_ms=base.end_ms,
                snippet=snippet,
                snippet_highlights=highlights,
                embedding_stale=base.embedding_stale,
                match_type=match_type,
                rrf_score=round(rrf_score, 8),
                lexical_rank=lex_rank,
                semantic_rank=sem_rank,
            )
        )

    fused.sort(
        key=lambda item: (
            -round(item.rrf_score, 12),
            -_sort_timestamp(item.meeting_date),
            item.start_ms,
            str(item.chunk_id),
        )
    )
    return fused


def _format_vector_literal(vector: Sequence[float]) -> str:
    return "[" + ",".join(f"{float(v):.8f}" for v in vector) + "]"


def _validate_filter_references(
    db: Session,
    *,
    workspace_id: uuid.UUID,
    meeting_id: uuid.UUID | None,
    speaker_id: uuid.UUID | None,
) -> None:
    if meeting_id is not None:
        meeting_ok = db.execute(
            select(Meeting.id).where(
                Meeting.id == meeting_id,
                Meeting.workspace_id == workspace_id,
                Meeting.deleted_at.is_(None),
            )
        ).scalar_one_or_none()
        if meeting_ok is None:
            raise AppError(
                status_code=404,
                code="meeting_not_found",
                message="Meeting not found.",
            )

    if speaker_id is not None:
        stmt = (
            select(Speaker.id)
            .join(
                Meeting,
                (Meeting.id == Speaker.meeting_id) & (Meeting.workspace_id == Speaker.workspace_id),
            )
            .where(
                Speaker.id == speaker_id,
                Speaker.workspace_id == workspace_id,
                Meeting.deleted_at.is_(None),
            )
        )
        if meeting_id is not None:
            stmt = stmt.where(Speaker.meeting_id == meeting_id)
        speaker_ok = db.execute(stmt).scalar_one_or_none()
        if speaker_ok is None:
            raise AppError(
                status_code=404,
                code="speaker_not_found",
                message="Speaker not found.",
            )


def _fetch_lexical_candidates(
    db: Session,
    *,
    workspace_id: uuid.UUID,
    query: str,
    fts_config: str,
    embedding_version: str,
    meeting_id: uuid.UUID | None,
    speaker_id: uuid.UUID | None,
    date_from: datetime | None,
    date_to: datetime | None,
    candidate_limit: int,
) -> list[RankedCandidate]:
    # Check whether websearch_to_tsquery yields any searchable lexemes (e.g., reject stopword-only).
    has_lexemes = bool(
        db.execute(
            text(
                "SELECT numnode(websearch_to_tsquery(CAST(:fts_config AS regconfig), :query)) > 0"
            ),
            {"fts_config": fts_config, "query": query},
        ).scalar()
    )
    if not has_lexemes:
        return []

    headline_opts = (
        f"StartSel={_HL_START}, StopSel={_HL_END}, MaxWords=32, MinWords=14, MaxFragments=1"
    )
    rows = db.execute(
        text(
            """
            WITH q AS (
                SELECT websearch_to_tsquery(CAST(:fts_config AS regconfig), :query) AS tsq
            ),
            tx_fts_version AS (
                SELECT DISTINCT ON (c.transcript_id)
                    c.transcript_id,
                    c.embedding_version
                FROM transcript_search_chunks c
                JOIN meetings m
                  ON m.id = c.meeting_id AND m.workspace_id = c.workspace_id
                JOIN transcripts t
                  ON t.id = c.transcript_id AND t.workspace_id = c.workspace_id
                WHERE c.workspace_id = :workspace_id
                  AND m.deleted_at IS NULL
                  AND t.is_active = true
                ORDER BY
                    c.transcript_id,
                    (c.embedding_version = :embedding_version) DESC,
                    c.updated_at DESC
            )
            SELECT
                c.id AS chunk_id,
                c.meeting_id,
                m.title AS meeting_title,
                COALESCE(m.recorded_at, m.created_at) AS meeting_date,
                c.transcript_id,
                c.primary_segment_id,
                c.start_ms,
                c.end_ms,
                c.content,
                ts_headline(
                    CAST(:fts_config AS regconfig),
                    replace(replace(c.content, :hl_start, ''), :hl_end, ''),
                    q.tsq,
                    :headline_opts
                ) AS snippet_raw,
                c.embedding_stale,
                ROW_NUMBER() OVER (
                    ORDER BY ts_rank_cd(c.search_vector, q.tsq, 32) DESC, c.id ASC
                ) AS rank
            FROM transcript_search_chunks c
            JOIN tx_fts_version tv
              ON tv.transcript_id = c.transcript_id
             AND tv.embedding_version = c.embedding_version
            JOIN meetings m
              ON m.id = c.meeting_id AND m.workspace_id = c.workspace_id
            JOIN transcripts t
              ON t.id = c.transcript_id AND t.workspace_id = c.workspace_id
            CROSS JOIN q
            WHERE c.workspace_id = :workspace_id
              AND m.deleted_at IS NULL
              AND t.is_active = true
              AND c.search_vector @@ q.tsq
              AND (CAST(:meeting_id AS uuid) IS NULL OR c.meeting_id = CAST(:meeting_id AS uuid))
              AND (
                  CAST(:date_from AS timestamptz) IS NULL
                  OR COALESCE(m.recorded_at, m.created_at) >= CAST(:date_from AS timestamptz)
              )
              AND (
                  CAST(:date_to AS timestamptz) IS NULL
                  OR COALESCE(m.recorded_at, m.created_at) <= CAST(:date_to AS timestamptz)
              )
              AND (
                  CAST(:speaker_id AS uuid) IS NULL OR EXISTS (
                      SELECT 1
                      FROM search_chunk_segments scs
                      JOIN speaker_assignments sa
                        ON sa.segment_id = scs.segment_id
                       AND sa.workspace_id = scs.workspace_id
                      JOIN speakers sp
                        ON sp.id = sa.speaker_id
                       AND sp.workspace_id = sa.workspace_id
                      WHERE scs.chunk_id = c.id
                        AND scs.transcript_id = c.transcript_id
                        AND scs.workspace_id = :workspace_id
                        AND sp.id = CAST(:speaker_id AS uuid)
                  )
              )
            ORDER BY rank ASC
            LIMIT :candidate_limit
            """
        ),
        {
            "workspace_id": workspace_id,
            "query": query,
            "fts_config": fts_config,
            "embedding_version": embedding_version,
            "meeting_id": meeting_id,
            "speaker_id": speaker_id,
            "date_from": date_from,
            "date_to": date_to,
            "hl_start": _HL_START,
            "hl_end": _HL_END,
            "headline_opts": headline_opts,
            "candidate_limit": candidate_limit,
        },
    ).mappings()

    return [
        RankedCandidate(
            chunk_id=row["chunk_id"],
            meeting_id=row["meeting_id"],
            meeting_title=row["meeting_title"],
            meeting_date=row["meeting_date"],
            transcript_id=row["transcript_id"],
            primary_segment_id=row["primary_segment_id"],
            start_ms=int(row["start_ms"]),
            end_ms=int(row["end_ms"]),
            content=row["content"],
            snippet_raw=row["snippet_raw"],
            embedding_stale=bool(row["embedding_stale"]),
            rank=int(row["rank"]),
        )
        for row in rows
    ]


def _fetch_semantic_candidates(
    db: Session,
    *,
    workspace_id: uuid.UUID,
    query_vector: Sequence[float],
    embedding_version: str,
    embedding_dim: int,
    meeting_id: uuid.UUID | None,
    speaker_id: uuid.UUID | None,
    date_from: datetime | None,
    date_to: datetime | None,
    candidate_limit: int,
) -> list[RankedCandidate]:
    # Transaction-local pgvector 1.0.0 iterative scan preserves filtered multi-tenant recall.
    db.execute(text("SET LOCAL hnsw.iterative_scan = strict_order"))

    vec_literal = _format_vector_literal(query_vector)
    rows = db.execute(
        text(
            f"""
            SELECT
                c.id AS chunk_id,
                c.meeting_id,
                m.title AS meeting_title,
                COALESCE(m.recorded_at, m.created_at) AS meeting_date,
                c.transcript_id,
                c.primary_segment_id,
                c.start_ms,
                c.end_ms,
                c.content,
                c.embedding_stale,
                ROW_NUMBER() OVER (
                    ORDER BY c.embedding <=> CAST(:query_vec AS vector({embedding_dim})) ASC,
                             c.id ASC
                ) AS rank
            FROM transcript_search_chunks c
            JOIN meetings m
              ON m.id = c.meeting_id AND m.workspace_id = c.workspace_id
            JOIN transcripts t
              ON t.id = c.transcript_id AND t.workspace_id = c.workspace_id
            WHERE c.workspace_id = :workspace_id
              AND m.deleted_at IS NULL
              AND t.is_active = true
              AND c.embedding_version = :embedding_version
              AND c.embedding_stale = false
              AND c.embedding IS NOT NULL
              AND (CAST(:meeting_id AS uuid) IS NULL OR c.meeting_id = CAST(:meeting_id AS uuid))
              AND (
                  CAST(:date_from AS timestamptz) IS NULL
                  OR COALESCE(m.recorded_at, m.created_at) >= CAST(:date_from AS timestamptz)
              )
              AND (
                  CAST(:date_to AS timestamptz) IS NULL
                  OR COALESCE(m.recorded_at, m.created_at) <= CAST(:date_to AS timestamptz)
              )
              AND (
                  CAST(:speaker_id AS uuid) IS NULL OR EXISTS (
                      SELECT 1
                      FROM search_chunk_segments scs
                      JOIN speaker_assignments sa
                        ON sa.segment_id = scs.segment_id
                       AND sa.workspace_id = scs.workspace_id
                      JOIN speakers sp
                        ON sp.id = sa.speaker_id
                       AND sp.workspace_id = sa.workspace_id
                      WHERE scs.chunk_id = c.id
                        AND scs.transcript_id = c.transcript_id
                        AND scs.workspace_id = :workspace_id
                        AND sp.id = CAST(:speaker_id AS uuid)
                  )
              )
            ORDER BY c.embedding <=> CAST(:query_vec AS vector({embedding_dim})) ASC, c.id ASC
            LIMIT :candidate_limit
            """
        ),
        {
            "workspace_id": workspace_id,
            "query_vec": vec_literal,
            "embedding_version": embedding_version,
            "meeting_id": meeting_id,
            "speaker_id": speaker_id,
            "date_from": date_from,
            "date_to": date_to,
            "candidate_limit": candidate_limit,
        },
    ).mappings()

    return [
        RankedCandidate(
            chunk_id=row["chunk_id"],
            meeting_id=row["meeting_id"],
            meeting_title=row["meeting_title"],
            meeting_date=row["meeting_date"],
            transcript_id=row["transcript_id"],
            primary_segment_id=row["primary_segment_id"],
            start_ms=int(row["start_ms"]),
            end_ms=int(row["end_ms"]),
            content=row["content"],
            snippet_raw=row["content"],
            embedding_stale=bool(row["embedding_stale"]),
            rank=int(row["rank"]),
        )
        for row in rows
    ]


def _hydrate_provenance(
    db: Session,
    *,
    workspace_id: uuid.UUID,
    chunk_ids: Sequence[uuid.UUID],
) -> tuple[dict[uuid.UUID, list[uuid.UUID]], dict[uuid.UUID, list[SearchSpeakerInfo]]]:
    if not chunk_ids:
        return {}, {}

    rows = db.execute(
        select(
            SearchChunkSegment.chunk_id,
            SearchChunkSegment.segment_id,
            Speaker.id.label("speaker_id"),
            Speaker.label.label("speaker_label"),
        )
        .outerjoin(
            SpeakerAssignment,
            (SpeakerAssignment.segment_id == SearchChunkSegment.segment_id)
            & (SpeakerAssignment.workspace_id == SearchChunkSegment.workspace_id),
        )
        .outerjoin(
            Speaker,
            (Speaker.id == SpeakerAssignment.speaker_id)
            & (Speaker.workspace_id == SpeakerAssignment.workspace_id),
        )
        .where(
            SearchChunkSegment.workspace_id == workspace_id,
            SearchChunkSegment.chunk_id.in_(list(chunk_ids)),
        )
        .order_by(SearchChunkSegment.chunk_id.asc(), SearchChunkSegment.segment_order.asc())
    ).all()

    segments_by_chunk: dict[uuid.UUID, list[uuid.UUID]] = defaultdict(list)
    speakers_by_chunk: dict[uuid.UUID, list[SearchSpeakerInfo]] = defaultdict(list)
    seen_speakers: dict[uuid.UUID, set[uuid.UUID]] = defaultdict(set)

    for chunk_id, segment_id, speaker_id, speaker_label in rows:
        segments_by_chunk[chunk_id].append(segment_id)
        if (
            speaker_id is not None
            and speaker_label is not None
            and speaker_id not in seen_speakers[chunk_id]
        ):
            seen_speakers[chunk_id].add(speaker_id)
            speakers_by_chunk[chunk_id].append(
                SearchSpeakerInfo(speaker_id=speaker_id, label=speaker_label)
            )

    return segments_by_chunk, speakers_by_chunk


def execute_workspace_search(
    db: Session,
    *,
    workspace_id: uuid.UUID,
    query: str,
    settings: Settings,
    embedding_provider: EmbeddingProvider | None = None,
    meeting_id: uuid.UUID | None = None,
    speaker_id: uuid.UUID | None = None,
    date_from: datetime | None = None,
    date_to: datetime | None = None,
    mode: SearchMode = "hybrid",
    limit: int = 15,
    offset: int = 0,
) -> SearchResponse:
    """Execute workspace-scoped hybrid search (PostgreSQL FTS + pgvector + RRF)."""
    normalized_query = normalize_search_query(query, max_length=settings.search_max_query_length)
    if limit < 1 or limit > settings.search_max_limit:
        raise AppError(
            status_code=422,
            code="invalid_search_limit",
            message=f"Result limit must be between 1 and {settings.search_max_limit}.",
        )
    if offset < 0 or offset > MAX_SEARCH_OFFSET:
        raise AppError(
            status_code=422,
            code="invalid_search_offset",
            message=f"Result offset must be between 0 and {MAX_SEARCH_OFFSET}.",
        )
    if offset + limit > MAX_SEARCH_CANDIDATE_POOL:
        raise AppError(
            status_code=422,
            code="search_pagination_out_of_range",
            message=(
                f"Requested page (offset={offset}, limit={limit}) exceeds the maximum "
                f"supported candidate pool depth of {MAX_SEARCH_CANDIDATE_POOL}. "
                "Narrow your query or filters."
            ),
        )
    if date_from is not None and date_to is not None and date_from > date_to:
        raise AppError(
            status_code=422,
            code="invalid_date_range",
            message="date_from must not be after date_to.",
        )

    _validate_filter_references(
        db,
        workspace_id=workspace_id,
        meeting_id=meeting_id,
        speaker_id=speaker_id,
    )
    # Close read transaction before calling Ollama so no DB connection sits idle during HTTP I/O.
    db.rollback()

    effective_mode: EffectiveSearchMode = mode
    degraded_reason: str | None = None
    query_vector: list[float] | None = None
    embedding_dim = settings.ollama_embed_dim

    if mode == "hybrid":
        provider = embedding_provider or default_embedding_provider(settings)
        embedding_dim = provider.embedding_dim
        try:
            q_res = provider.embed_query(normalized_query)
            query_vector = q_res.vector
        except EmbeddingError as exc:
            # Never catch database exceptions here; only degrade on embedding provider failures.
            logger.warning(
                "Query embedding unavailable; falling back to FTS (error_code=%s).",
                exc.code,
            )
            effective_mode = "fts_fallback"
            degraded_reason = exc.code

    candidate_limit = min(max((limit + offset) * 2, _MIN_CANDIDATE_POOL), MAX_SEARCH_CANDIDATE_POOL)

    lexical_candidates = _fetch_lexical_candidates(
        db,
        workspace_id=workspace_id,
        query=normalized_query,
        fts_config=settings.search_fts_config,
        embedding_version=settings.embedding_version,
        meeting_id=meeting_id,
        speaker_id=speaker_id,
        date_from=date_from,
        date_to=date_to,
        candidate_limit=candidate_limit,
    )

    semantic_candidates: list[RankedCandidate] = []
    if query_vector is not None:
        semantic_candidates = _fetch_semantic_candidates(
            db,
            workspace_id=workspace_id,
            query_vector=query_vector,
            embedding_version=settings.embedding_version,
            embedding_dim=embedding_dim,
            meeting_id=meeting_id,
            speaker_id=speaker_id,
            date_from=date_from,
            date_to=date_to,
            candidate_limit=candidate_limit,
        )

    fused = fuse_rrf_rankings(
        lexical_candidates,
        semantic_candidates,
        k=settings.search_rrf_k,
    )
    page = fused[offset : offset + limit]
    page_ids = [item.chunk_id for item in page]
    segments_by_chunk, speakers_by_chunk = _hydrate_provenance(
        db,
        workspace_id=workspace_id,
        chunk_ids=page_ids,
    )

    items = [
        SearchResultItem(
            chunk_id=item.chunk_id,
            meeting_id=item.meeting_id,
            meeting_title=item.meeting_title,
            meeting_date=item.meeting_date,
            transcript_id=item.transcript_id,
            primary_segment_id=item.primary_segment_id,
            segment_ids=segments_by_chunk.get(item.chunk_id, [item.primary_segment_id]),
            start_ms=item.start_ms,
            end_ms=item.end_ms,
            speakers=speakers_by_chunk.get(item.chunk_id, []),
            snippet=item.snippet,
            snippet_highlights=item.snippet_highlights,
            match_type=item.match_type,
            embedding_stale=item.embedding_stale,
            scores=SearchScores(
                rrf=item.rrf_score,
                lexical_rank=item.lexical_rank,
                semantic_rank=item.semantic_rank,
            ),
        )
        for item in page
    ]
    candidates_truncated = len(lexical_candidates) >= candidate_limit or (
        query_vector is not None and len(semantic_candidates) >= candidate_limit
    )
    return SearchResponse(
        query=normalized_query,
        requested_mode=mode,
        effective_mode=effective_mode,
        degraded_reason=degraded_reason,
        embedding_version=settings.embedding_version,
        rrf_k=settings.search_rrf_k,
        total_candidates=len(fused),
        candidates_truncated=candidates_truncated,
        limit=limit,
        offset=offset,
        items=items,
    )


def check_search_health(
    db: Session,
    *,
    settings: Settings,
    embedding_provider: EmbeddingProvider | None = None,
) -> SearchHealthResponse:
    """Report database/FTS and semantic embedding readiness without exposing secrets."""
    database_ok = False
    fts_available = False
    pgvector_available = False
    detail: str | None = None

    try:
        db.execute(text("SELECT 1"))
        database_ok = True
        has_search_table = bool(
            db.execute(
                text(
                    "SELECT EXISTS ("
                    "SELECT 1 FROM information_schema.tables "
                    "WHERE table_schema = 'public' AND table_name = 'transcript_search_chunks'"
                    ")"
                )
            ).scalar()
        )
        fts_available = has_search_table
        pgvector_available = bool(
            db.execute(
                text("SELECT EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'vector')")
            ).scalar()
        )
    except Exception:
        logger.warning("Search health database check failed.")
        detail = "Database search check failed."
    finally:
        db.rollback()

    provider = embedding_provider or default_embedding_provider(settings)
    emb_health = provider.check_health()
    semantic_available = bool(
        pgvector_available and emb_health.reachable and emb_health.model_available
    )

    if not database_ok or not fts_available:
        overall = "unavailable"
        detail = detail or "Full-text search schema is unavailable."
    elif semantic_available:
        overall = "ok"
    else:
        overall = "degraded"
        if not pgvector_available:
            detail = "pgvector extension is unavailable; lexical search remains active."
        elif not emb_health.reachable:
            detail = "Embedding provider unreachable; lexical search fallback active."
        else:
            detail = "Configured embedding model is unavailable; lexical search fallback active."

    return SearchHealthResponse(
        status=overall,  # type: ignore[arg-type]
        database_ok=database_ok,
        fts_available=fts_available,
        pgvector_available=pgvector_available,
        semantic_available=semantic_available,
        model_name=provider.model_name,
        embedding_dim=provider.embedding_dim,
        embedding_version=settings.embedding_version,
        detail=detail,
    )
