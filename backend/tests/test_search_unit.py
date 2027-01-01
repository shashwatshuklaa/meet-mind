from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from app.core.errors import AppError
from app.schemas.search import SearchRequest
from app.services.search import (
    _HL_END,
    _HL_START,
    RankedCandidate,
    build_plain_snippet,
    compute_rrf_score,
    fuse_rrf_rankings,
    normalize_search_query,
    parse_highlighted_snippet,
)


def _cand(
    chunk_id: uuid.UUID,
    rank: int,
    *,
    content: str = "We agreed on cursor pagination.",
    snippet_raw: str | None = None,
    meeting_date: datetime | None = None,
    start_ms: int = 1000,
    stale: bool = False,
) -> RankedCandidate:
    return RankedCandidate(
        chunk_id=chunk_id,
        meeting_id=uuid.uuid4(),
        meeting_title="Kickoff",
        meeting_date=meeting_date or datetime(2027, 1, 5, 10, 0, tzinfo=UTC),
        transcript_id=uuid.uuid4(),
        primary_segment_id=uuid.uuid4(),
        start_ms=start_ms,
        end_ms=start_ms + 3000,
        content=content,
        snippet_raw=snippet_raw if snippet_raw is not None else content,
        embedding_stale=stale,
        rank=rank,
    )


def test_normalize_search_query() -> None:
    assert normalize_search_query("  cursor   pagination\n", max_length=300) == "cursor pagination"
    with pytest.raises(AppError) as empty_exc:
        normalize_search_query("   \t  ", max_length=300)
    assert empty_exc.value.status_code == 422

    with pytest.raises(AppError) as null_exc:
        normalize_search_query("abc\x00def", max_length=300)
    assert null_exc.value.status_code == 422

    with pytest.raises(AppError) as len_exc:
        normalize_search_query("a" * 301, max_length=300)
    assert len_exc.value.code == "search_query_too_long"


def test_compute_rrf_score_formula_and_bounds() -> None:
    assert compute_rrf_score(lexical_rank=1, semantic_rank=1, k=60) == pytest.approx(2.0 / 61.0)
    assert compute_rrf_score(lexical_rank=2, semantic_rank=None, k=60) == pytest.approx(1.0 / 62.0)
    assert compute_rrf_score(lexical_rank=None, semantic_rank=3, k=60) == pytest.approx(1.0 / 63.0)
    assert compute_rrf_score(lexical_rank=None, semantic_rank=None, k=60) == 0.0

    with pytest.raises(ValueError):
        compute_rrf_score(lexical_rank=1, semantic_rank=None, k=0)
    with pytest.raises(ValueError):
        compute_rrf_score(lexical_rank=0, semantic_rank=None, k=60)
    with pytest.raises(ValueError):
        compute_rrf_score(lexical_rank=None, semantic_rank=-1, k=60)


def test_fuse_rrf_rankings_merges_deduplicates_and_breaks_ties_deterministically() -> None:
    id_both = uuid.UUID("00000000-0000-0000-0000-000000000001")
    id_lex = uuid.UUID("00000000-0000-0000-0000-000000000002")
    id_sem = uuid.UUID("00000000-0000-0000-0000-000000000003")

    d_new = datetime(2027, 1, 6, 10, 0, tzinfo=UTC)
    d_old = datetime(2027, 1, 4, 10, 0, tzinfo=UTC)

    lexical = [
        _cand(
            id_lex,
            rank=1,
            snippet_raw=f"Exact {_HL_START}backup{_HL_END} audit",
            meeting_date=d_new,
        ),
        _cand(
            id_both,
            rank=2,
            snippet_raw=f"Agreed on {_HL_START}cursor{_HL_END} pagination",
            meeting_date=d_old,
        ),
        # Duplicate worse rank should be ignored in favor of rank 2.
        _cand(id_both, rank=9, snippet_raw="worse duplicate", meeting_date=d_old),
    ]
    semantic = [
        _cand(id_both, rank=1, content="Agreed on cursor pagination", meeting_date=d_old),
        _cand(id_sem, rank=2, content="Defer speaker separation", meeting_date=d_new),
    ]

    fused = fuse_rrf_rankings(lexical, semantic, k=60)
    assert [item.chunk_id for item in fused] == [id_both, id_lex, id_sem]

    assert fused[0].match_type == "hybrid"
    assert fused[0].lexical_rank == 2
    assert fused[0].semantic_rank == 1
    assert fused[0].rrf_score == pytest.approx(1 / 62 + 1 / 61, rel=1e-6)
    assert fused[0].snippet == "Agreed on cursor pagination"
    assert [(h.start, h.end) for h in fused[0].snippet_highlights] == [(10, 16)]

    assert fused[1].match_type == "lexical"
    assert fused[1].lexical_rank == 1
    assert fused[1].semantic_rank is None

    assert fused[2].match_type == "semantic"
    assert fused[2].lexical_rank is None
    assert fused[2].semantic_rank == 2
    assert fused[2].snippet_highlights == []


def test_parse_highlighted_snippet_and_plain_snippet_are_safe() -> None:
    raw = (
        f"<script>alert(1)</script> {_HL_START}cursor{_HL_END} and "
        f"{_HL_START}pagination{_HL_END}{_HL_START}"
    )
    snippet, spans = parse_highlighted_snippet(raw)
    assert snippet == "<script>alert(1)</script> cursor and pagination"
    assert _HL_START not in snippet and _HL_END not in snippet
    assert [snippet[s.start : s.end] for s in spans] == ["cursor", "pagination"]

    long_text = "word " * 100
    truncated = build_plain_snippet(f"bad\x00{_HL_START}{long_text}", max_chars=80)
    assert truncated.endswith("...")
    assert len(truncated) <= 84
    assert "\x00" not in truncated and _HL_START not in truncated


def test_search_request_validation() -> None:
    req = SearchRequest(
        query="  hello   world ",
        date_from=datetime(2027, 1, 1, 0, 0),
        date_to=datetime(2027, 1, 2, 0, 0),
    )
    assert req.query == "hello world"
    assert req.date_from is not None and req.date_from.tzinfo == UTC

    with pytest.raises(ValidationError):
        SearchRequest(
            query="ok",
            date_from=datetime(2027, 1, 5, tzinfo=UTC),
            date_to=datetime(2027, 1, 2, tzinfo=UTC),
        )

    with pytest.raises(ValidationError):
        SearchRequest(query="ok", extra_field="nope")  # type: ignore[call-arg]

    with pytest.raises(ValidationError):
        SearchRequest(query="   ")

    with pytest.raises(ValidationError):
        SearchRequest(query="ok\x00evil")

    with pytest.raises(ValidationError):
        SearchRequest(query="ok", limit=0)

    # Pagination bounds strictly aligned with MAX_SEARCH_CANDIDATE_POOL (100).
    max_ok = SearchRequest(query="ok", offset=99, limit=1)
    assert max_ok.offset == 99 and max_ok.limit == 1

    edge_ok = SearchRequest(query="ok", offset=85, limit=15)
    assert edge_ok.offset + edge_ok.limit == 100

    with pytest.raises(ValidationError):
        SearchRequest(query="ok", offset=-1, limit=10)

    with pytest.raises(ValidationError):
        SearchRequest(query="ok", offset=100, limit=1)

    with pytest.raises(ValidationError):
        SearchRequest(query="ok", offset=90, limit=15)
