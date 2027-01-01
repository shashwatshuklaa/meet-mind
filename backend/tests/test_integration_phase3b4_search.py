from __future__ import annotations

import math
import os
import uuid
from collections.abc import Callable, Generator, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.exc import OperationalError, ProgrammingError
from sqlalchemy.orm import Session, sessionmaker

from app.api.deps import reset_auth_rate_limiters
from app.api.routes.search import get_embedding_provider
from app.core.config import get_settings
from app.core.errors import AppError
from app.db.session import dispose_engine
from app.main import create_app
from app.models.meeting import Meeting
from app.models.search import (
    CONFIGURED_EMBEDDING_DIM,
    SearchChunkSegment,
    TranscriptSearchChunk,
)
from app.models.transcript import Speaker, SpeakerAssignment, Transcript, TranscriptSegment
from app.models.workspace import Membership, Workspace
from app.providers.embedding import (
    EmbeddingBatchResult,
    EmbeddingError,
    EmbeddingHealth,
    EmbeddingQueryResult,
    OllamaEmbeddingProvider,
)
from app.services.pipeline import run_next_job
from app.services.search import execute_workspace_search
from app.services.search_indexing import enqueue_transcript_embed_job


def _pg_url() -> str | None:
    url = os.environ.get("TEST_DATABASE_URL") or os.environ.get("DATABASE_URL")
    if not url or not url.startswith("postgresql+psycopg://"):
        return None
    engine = create_engine(url, connect_args={"connect_timeout": 2})
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
            has_tables = bool(
                conn.execute(
                    text(
                        "SELECT count(*) = 3 FROM information_schema.tables "
                        "WHERE table_schema = 'public' AND table_name IN ("
                        "'transcript_search_chunks', "
                        "'search_chunk_segments', "
                        "'transcript_index_states'"
                        ")"
                    )
                ).scalar()
            )
            if not has_tables:
                return None
    except OperationalError:
        return None
    finally:
        engine.dispose()
    return url


PG_URL = _pg_url()
REQUIRE_PG_TESTS = os.environ.get("REQUIRE_PG_TESTS", "").strip().lower() in {
    "1",
    "true",
    "yes",
}
if PG_URL is None and REQUIRE_PG_TESTS:
    raise RuntimeError(
        "REQUIRE_PG_TESTS is enabled, but PostgreSQL with the migrated Phase 3B schema "
        "is not reachable via TEST_DATABASE_URL/DATABASE_URL."
    )

pytestmark = pytest.mark.skipif(
    PG_URL is None,
    reason="PostgreSQL with Phase 3B schema is not reachable via TEST_DATABASE_URL/DATABASE_URL.",
)


def _basis_vec(axis: int, dim: int = CONFIGURED_EMBEDDING_DIM) -> list[float]:
    vec = [0.0] * dim
    vec[axis % dim] = 1.0
    return vec


def _blend_vec(axes: dict[int, float], dim: int = CONFIGURED_EMBEDDING_DIM) -> list[float]:
    vec = [0.0] * dim
    for axis, weight in axes.items():
        vec[axis % dim] = weight
    norm = math.sqrt(sum(v * v for v in vec))
    return [v / norm for v in vec]


class _StubEmbeddingProvider:
    def __init__(
        self,
        *,
        query_vector: list[float] | None = None,
        error: EmbeddingError | None = None,
        healthy: bool = True,
        model_available: bool = True,
        on_query: Callable[[str], None] | None = None,
    ) -> None:
        self._query_vector = query_vector or _basis_vec(0)
        self._error = error
        self._healthy = healthy
        self._model_available = model_available
        self._on_query = on_query
        self.queries: list[str] = []

    @property
    def model_name(self) -> str:
        return "nomic-embed-text:latest"

    @property
    def embedding_dim(self) -> int:
        return CONFIGURED_EMBEDDING_DIM

    def check_health(self) -> EmbeddingHealth:
        return EmbeddingHealth(
            reachable=self._healthy,
            model_available=self._healthy and self._model_available,
            model_name=self.model_name,
            embedding_dim=self.embedding_dim,
            available_models=[self.model_name] if self._healthy and self._model_available else [],
            detail=None if self._healthy and self._model_available else "offline",
        )

    def embed_documents(
        self,
        texts: Sequence[str],
        *,
        keep_alive: str | int | None = None,
    ) -> EmbeddingBatchResult:
        return EmbeddingBatchResult(
            vectors=[_basis_vec(idx) for idx in range(len(texts))],
            model_name=self.model_name,
            embedding_dim=self.embedding_dim,
            prompt_tokens=len(texts),
            elapsed_seconds=0.01,
        )

    def embed_query(
        self,
        query: str,
        *,
        keep_alive: str | int | None = None,
    ) -> EmbeddingQueryResult:
        self.queries.append(query)
        if self._on_query is not None:
            self._on_query(query)
        if self._error is not None:
            raise self._error
        return EmbeddingQueryResult(
            vector=self._query_vector,
            model_name=self.model_name,
            embedding_dim=self.embedding_dim,
            prompt_tokens=1,
            elapsed_seconds=0.005,
        )

    def unload_model(self) -> None:
        return None


@pytest.fixture()
def pg_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Generator[dict[str, Any]]:
    assert PG_URL is not None
    monkeypatch.setenv("DATABASE_URL", PG_URL)
    monkeypatch.setenv("STORAGE_DIR", str(tmp_path / "storage"))
    monkeypatch.setenv("CORS_ORIGINS", "http://127.0.0.1:5173,http://testserver")
    get_settings.cache_clear()
    dispose_engine()
    reset_auth_rate_limiters()

    engine = create_engine(PG_URL, future=True)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    app = create_app()
    created_ws_ids: list[uuid.UUID] = []
    created_emails: list[str] = []

    yield {
        "app": app,
        "engine": engine,
        "session_factory": factory,
        "created_ws_ids": created_ws_ids,
        "created_emails": created_emails,
    }

    with factory() as db:
        for ws_id in created_ws_ids:
            ws = db.get(Workspace, ws_id)
            if ws is not None:
                db.delete(ws)
        db.commit()
    with factory() as db:
        for email in created_emails:
            db.execute(text("DELETE FROM users WHERE email = :email"), {"email": email})
        db.commit()
    engine.dispose()
    dispose_engine()
    get_settings.cache_clear()


def _register_user(client: TestClient, email: str) -> tuple[uuid.UUID, uuid.UUID, dict[str, str]]:
    resp = client.post(
        "/api/v1/auth/register",
        json={
            "email": email,
            "password": "strong-password-3b4",
            "display_name": email.split("@")[0].title(),
        },
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    ws_id = uuid.UUID(client.get("/api/v1/workspaces").json()[0]["id"])
    return uuid.UUID(body["user"]["id"]), ws_id, {"X-CSRF-Token": body["csrf_token"]}


def _insert_chunk(
    db: Session,
    *,
    ws_id: uuid.UUID,
    mtg_id: uuid.UUID,
    tx_id: uuid.UUID,
    seg_index: int,
    content: str,
    embedding: list[float] | None,
    embedding_version: str | None = None,
    embedding_stale: bool = False,
    speaker_id: uuid.UUID | None = None,
    start_ms: int = 0,
    end_ms: int = 4000,
) -> tuple[uuid.UUID, uuid.UUID]:
    ev = embedding_version or get_settings().embedding_version
    seg = TranscriptSegment(
        workspace_id=ws_id,
        transcript_id=tx_id,
        segment_index=seg_index,
        start_ms=start_ms,
        end_ms=end_ms,
        raw_text=content,
        display_text=content,
    )
    db.add(seg)
    db.flush()
    if speaker_id is not None:
        db.add(
            SpeakerAssignment(
                workspace_id=ws_id,
                segment_id=seg.id,
                speaker_id=speaker_id,
                source="manual",
            )
        )
    chunk = TranscriptSearchChunk(
        workspace_id=ws_id,
        meeting_id=mtg_id,
        transcript_id=tx_id,
        primary_segment_id=seg.id,
        chunk_index=seg_index,
        start_ms=start_ms,
        end_ms=end_ms,
        content=content,
        content_hash=uuid.uuid4().hex + uuid.uuid4().hex,
        embedding_model="nomic-embed-text:latest",
        embedding_version=ev,
        embedding_dim=CONFIGURED_EMBEDDING_DIM,
        embedding=embedding,
        embedding_stale=embedding_stale,
    )
    db.add(chunk)
    db.flush()
    db.add(
        SearchChunkSegment(
            chunk_id=chunk.id,
            segment_id=seg.id,
            transcript_id=tx_id,
            workspace_id=ws_id,
            segment_order=0,
        )
    )
    db.flush()
    return chunk.id, seg.id


def test_hybrid_rrf_ranking_stale_handling_and_version_dedup(
    pg_env: dict[str, Any],
) -> None:
    app = pg_env["app"]
    factory: sessionmaker[Session] = pg_env["session_factory"]
    settings = get_settings()
    email = f"p3b4-rrf-{uuid.uuid4().hex[:8]}@example.com"
    pg_env["created_emails"].append(email)

    with TestClient(app) as client:
        _, ws_id, csrf = _register_user(client, email)
        pg_env["created_ws_ids"].append(ws_id)

        with factory() as db:
            mtg = Meeting(
                workspace_id=ws_id,
                title="Architecture Sync",
                recorded_at=datetime(2027, 1, 5, 10, 0, tzinfo=UTC),
            )
            db.add(mtg)
            db.flush()
            tx = Transcript(workspace_id=ws_id, meeting_id=mtg.id, version=1, is_active=True)
            db.add(tx)
            db.flush()

            # Hybrid match (matches both FTS "cursor" and semantic axis 0).
            c_both, _ = _insert_chunk(
                db,
                ws_id=ws_id,
                mtg_id=mtg.id,
                tx_id=tx.id,
                seg_index=0,
                content="We agreed on cursor pagination for list endpoints.",
                embedding=_basis_vec(0),
            )
            # Lexical-only match (contains "cursor", orthogonal vector axis 1).
            c_lex, _ = _insert_chunk(
                db,
                ws_id=ws_id,
                mtg_id=mtg.id,
                tx_id=tx.id,
                seg_index=1,
                content="Fix cursor cursor alignment bug in editor toolbar.",
                embedding=_basis_vec(1),
            )
            # Semantic-only match (no "cursor" keyword, close vector).
            c_sem, _ = _insert_chunk(
                db,
                ws_id=ws_id,
                mtg_id=mtg.id,
                tx_id=tx.id,
                seg_index=2,
                content="Switch API listings to keyset token iteration.",
                embedding=_blend_vec({0: 0.9, 1: 0.43}),
            )
            # Stale chunk with NULL embedding: MUST appear in FTS, NEVER in semantic.
            c_stale, _ = _insert_chunk(
                db,
                ws_id=ws_id,
                mtg_id=mtg.id,
                tx_id=tx.id,
                seg_index=3,
                content="Updated cursor pagination rollout note.",
                embedding=None,
                embedding_stale=True,
            )
            # Stale chunk WITH old vector aligned to axis 0: MUST STILL be excluded from semantic!
            c_stale_vec, _ = _insert_chunk(
                db,
                ws_id=ws_id,
                mtg_id=mtg.id,
                tx_id=tx.id,
                seg_index=4,
                content="Unrelated parking garage reminder.",
                embedding=_basis_vec(0),
                embedding_stale=True,
            )
            # Old embedding version row matching text & axis 0: MUST NOT duplicate FTS or score vec.
            _insert_chunk(
                db,
                ws_id=ws_id,
                mtg_id=mtg.id,
                tx_id=tx.id,
                seg_index=5,
                content="Legacy cursor pagination duplicate.",
                embedding=_basis_vec(0),
                embedding_version="legacy-v0",
            )
            db.commit()

        # Verify query embedding executes with NO open DB transaction.
        tx_open_during_embed: list[bool] = []
        provider = _StubEmbeddingProvider(query_vector=_basis_vec(0))
        app.dependency_overrides[get_embedding_provider] = lambda: provider
        try:
            resp = client.post(
                f"/api/v1/workspaces/{ws_id}/search",
                json={"query": "cursor pagination", "limit": 10},
                headers=csrf,
            )
            assert resp.status_code == 200, resp.text
            body = resp.json()
            assert body["effective_mode"] == "hybrid"
            assert body["degraded_reason"] is None
            assert body["rrf_k"] == settings.search_rrf_k

            ids = [uuid.UUID(item["chunk_id"]) for item in body["items"]]
            assert ids[0] == c_both
            assert c_lex in ids
            assert c_sem in ids
            assert c_stale in ids
            assert c_stale_vec not in ids
            assert len(ids) == len(set(ids))

            by_id = {uuid.UUID(item["chunk_id"]): item for item in body["items"]}
            assert by_id[c_both]["match_type"] == "hybrid"
            assert by_id[c_both]["scores"]["lexical_rank"] is not None
            assert by_id[c_both]["scores"]["semantic_rank"] is not None
            assert by_id[c_both]["scores"]["rrf"] == pytest.approx(
                1.0 / (60 + by_id[c_both]["scores"]["lexical_rank"])
                + 1.0 / (60 + by_id[c_both]["scores"]["semantic_rank"]),
                rel=1e-5,
            )
            assert by_id[c_stale]["match_type"] == "lexical"
            assert by_id[c_stale]["embedding_stale"] is True
            assert by_id[c_stale]["scores"]["semantic_rank"] is None
            assert by_id[c_sem]["match_type"] == "semantic"
            assert by_id[c_sem]["scores"]["lexical_rank"] is None

            # Stopword-only query in FTS mode returns empty result set cleanly.
            stop_resp = client.post(
                f"/api/v1/workspaces/{ws_id}/search",
                json={"query": "the and of", "mode": "fts"},
                headers=csrf,
            )
            assert stop_resp.status_code == 200
            assert stop_resp.json()["items"] == []
            assert stop_resp.json()["total_candidates"] == 0
        finally:
            app.dependency_overrides.clear()

        # Confirm directly via execute_workspace_search that DB tx is closed during embed_query.
        with factory() as db:
            obs_provider = _StubEmbeddingProvider(
                query_vector=_basis_vec(0),
                on_query=lambda _q: tx_open_during_embed.append(db.in_transaction()),
            )
            execute_workspace_search(
                db,
                workspace_id=ws_id,
                query="cursor pagination",
                settings=settings,
                embedding_provider=obs_provider,
            )
        assert tx_open_during_embed == [False]


def test_filters_live_speakers_pagination_and_tenant_isolation(
    pg_env: dict[str, Any],
) -> None:
    app = pg_env["app"]
    factory: sessionmaker[Session] = pg_env["session_factory"]
    e_a = f"p3b4-a-{uuid.uuid4().hex[:8]}@example.com"
    e_b = f"p3b4-b-{uuid.uuid4().hex[:8]}@example.com"
    e_v = f"p3b4-v-{uuid.uuid4().hex[:8]}@example.com"
    pg_env["created_emails"].extend([e_a, e_b, e_v])

    with TestClient(app) as client_a, TestClient(app) as client_b, TestClient(app) as viewer:
        _, ws_a, csrf_a = _register_user(client_a, e_a)
        _, ws_b, csrf_b = _register_user(client_b, e_b)
        viewer_id, ws_v, csrf_v = _register_user(viewer, e_v)
        pg_env["created_ws_ids"].extend([ws_a, ws_b, ws_v])

        with factory() as db:
            db.add(Membership(workspace_id=ws_a, user_id=viewer_id, role="viewer"))
            mtg_old = Meeting(
                workspace_id=ws_a,
                title="Old Planning",
                recorded_at=datetime(2027, 1, 1, 9, 0, tzinfo=UTC),
            )
            mtg_new = Meeting(
                workspace_id=ws_a,
                title="New Review",
                recorded_at=datetime(2027, 1, 10, 9, 0, tzinfo=UTC),
            )
            mtg_b = Meeting(
                workspace_id=ws_b,
                title="Secret Tenant B",
                recorded_at=datetime(2027, 1, 10, 9, 0, tzinfo=UTC),
            )
            db.add_all([mtg_old, mtg_new, mtg_b])
            db.flush()

            tx_old = Transcript(workspace_id=ws_a, meeting_id=mtg_old.id, version=1, is_active=True)
            tx_new = Transcript(workspace_id=ws_a, meeting_id=mtg_new.id, version=1, is_active=True)
            tx_b = Transcript(workspace_id=ws_b, meeting_id=mtg_b.id, version=1, is_active=True)
            sp_maya = Speaker(workspace_id=ws_a, meeting_id=mtg_new.id, label="Maya")
            sp_b = Speaker(workspace_id=ws_b, meeting_id=mtg_b.id, label="Mallory")
            db.add_all([tx_old, tx_new, tx_b, sp_maya, sp_b])
            db.flush()

            c_old, _ = _insert_chunk(
                db,
                ws_id=ws_a,
                mtg_id=mtg_old.id,
                tx_id=tx_old.id,
                seg_index=0,
                content="Roadmap discussion about backup automation.",
                embedding=_basis_vec(2),
            )
            c_new, _ = _insert_chunk(
                db,
                ws_id=ws_a,
                mtg_id=mtg_new.id,
                tx_id=tx_new.id,
                seg_index=0,
                content="Maya confirmed backup automation shipped. <script>alert(1)</script>",
                embedding=_basis_vec(2),
                speaker_id=sp_maya.id,
            )
            _insert_chunk(
                db,
                ws_id=ws_b,
                mtg_id=mtg_b.id,
                tx_id=tx_b.id,
                seg_index=0,
                content="Confidential backup automation credentials in Tenant B.",
                embedding=_basis_vec(2),
                speaker_id=sp_b.id,
            )
            mtg_old_id, mtg_new_id, mtg_b_id = mtg_old.id, mtg_new.id, mtg_b.id
            sp_maya_id, sp_b_id = sp_maya.id, sp_b.id
            db.commit()

        app.dependency_overrides[get_embedding_provider] = lambda: _StubEmbeddingProvider(
            query_vector=_basis_vec(2)
        )
        try:
            # Viewer role can search WS A (CSRF required!).
            no_csrf = viewer.post(
                f"/api/v1/workspaces/{ws_a}/search",
                json={"query": "backup automation"},
            )
            assert no_csrf.status_code == 403

            ok_v = viewer.post(
                f"/api/v1/workspaces/{ws_a}/search",
                json={"query": "backup automation"},
                headers=csrf_v,
            )
            assert ok_v.status_code == 200
            items = ok_v.json()["items"]
            assert {uuid.UUID(i["chunk_id"]) for i in items} == {c_old, c_new}
            # Zero Tenant B leakage!
            assert all("Tenant B" not in i["snippet"] for i in items)

            # Safe snippet: zero server-added HTML tags and script tag stripped by ts_headline.
            new_item = next(i for i in items if uuid.UUID(i["chunk_id"]) == c_new)
            assert "<b>" not in new_item["snippet"]
            assert "<mark>" not in new_item["snippet"]
            assert "<script>" not in new_item["snippet"]
            assert "alert(1)" not in new_item["snippet"]
            assert "backup automation" in new_item["snippet"].lower()
            highlighted = [
                new_item["snippet"][sp["start"] : sp["end"]].lower()
                for sp in new_item["snippet_highlights"]
            ]
            assert "backup" in highlighted
            assert "automation" in highlighted

            # Rename speaker directly -> immediately reflected in search with zero re-embed!
            with factory() as db:
                sp = db.get(Speaker, sp_maya_id)
                assert sp is not None
                sp.label = "Maya Lin"
                db.commit()

            # Speaker filter works via live join.
            ws_speakers = viewer.get(f"/api/v1/workspaces/{ws_a}/speakers")
            assert ws_speakers.status_code == 200
            assert ws_speakers.json() == [
                {
                    "id": str(sp_maya_id),
                    "meeting_id": str(mtg_new_id),
                    "meeting_title": "New Review",
                    "label": "Maya Lin",
                }
            ]
            assert client_b.get(f"/api/v1/workspaces/{ws_a}/speakers").status_code == 404

            sp_resp = client_a.post(
                f"/api/v1/workspaces/{ws_a}/search",
                json={"query": "backup automation", "speaker_id": str(sp_maya_id)},
                headers=csrf_a,
            )
            assert sp_resp.status_code == 200
            assert [uuid.UUID(i["chunk_id"]) for i in sp_resp.json()["items"]] == [c_new]
            assert sp_resp.json()["items"][0]["speakers"] == [
                {"speaker_id": str(sp_maya_id), "label": "Maya Lin"}
            ]

            # Meeting filter & date range filter.
            mtg_resp = client_a.post(
                f"/api/v1/workspaces/{ws_a}/search",
                json={"query": "backup automation", "meeting_id": str(mtg_old_id)},
                headers=csrf_a,
            )
            assert mtg_resp.status_code == 200
            assert [uuid.UUID(i["chunk_id"]) for i in mtg_resp.json()["items"]] == [c_old]

            date_resp = client_a.post(
                f"/api/v1/workspaces/{ws_a}/search",
                json={
                    "query": "backup automation",
                    "date_from": "2027-01-05T00:00:00Z",
                    "date_to": "2027-01-12T00:00:00Z",
                },
                headers=csrf_a,
            )
            assert date_resp.status_code == 200
            assert [uuid.UUID(i["chunk_id"]) for i in date_resp.json()["items"]] == [c_new]

            # Pagination
            page_resp = client_a.post(
                f"/api/v1/workspaces/{ws_a}/search",
                json={"query": "backup automation", "limit": 1, "offset": 1},
                headers=csrf_a,
            )
            assert page_resp.status_code == 200
            assert page_resp.json()["total_candidates"] == 2
            assert len(page_resp.json()["items"]) == 1

            # Limit exceeding configured max_limit rejected with 422.
            over_limit = client_a.post(
                f"/api/v1/workspaces/{ws_a}/search",
                json={"query": "backup", "limit": 51},
                headers=csrf_a,
            )
            assert over_limit.status_code == 422

            # Cross-workspace access & cross-workspace filters return 404.
            assert (
                client_b.post(
                    f"/api/v1/workspaces/{ws_a}/search",
                    json={"query": "backup"},
                    headers=csrf_b,
                ).status_code
                == 404
            )
            assert client_b.get(f"/api/v1/workspaces/{ws_a}/search/health").status_code == 404
            assert (
                client_a.post(
                    f"/api/v1/workspaces/{ws_a}/search",
                    json={"query": "backup", "meeting_id": str(mtg_b_id)},
                    headers=csrf_a,
                ).status_code
                == 404
            )
            assert (
                client_a.post(
                    f"/api/v1/workspaces/{ws_a}/search",
                    json={"query": "backup", "speaker_id": str(sp_b_id)},
                    headers=csrf_a,
                ).status_code
                == 404
            )
            # Speaker from mtg_new with meeting_id=mtg_old returns 404.
            assert (
                client_a.post(
                    f"/api/v1/workspaces/{ws_a}/search",
                    json={
                        "query": "backup",
                        "meeting_id": str(mtg_old_id),
                        "speaker_id": str(sp_maya_id),
                    },
                    headers=csrf_a,
                ).status_code
                == 404
            )
            assert mtg_new_id != mtg_old_id

            # SQL injection strings handled safely via websearch_to_tsquery + bound params.
            sqli = client_a.post(
                f"/api/v1/workspaces/{ws_a}/search",
                json={"query": "' OR 1=1; DROP TABLE meetings; -- (((&&&|"},
                headers=csrf_a,
            )
            assert sqli.status_code == 200
            assert isinstance(sqli.json()["items"], list)
        finally:
            app.dependency_overrides.clear()

    # Unauthenticated requests return 401.
    with TestClient(app) as anon:
        assert (
            anon.post(f"/api/v1/workspaces/{ws_a}/search", json={"query": "x"}).status_code == 401
        )
        assert anon.get(f"/api/v1/workspaces/{ws_a}/search/health").status_code == 401


@pytest.mark.parametrize(
    "error_code",
    ["ollama_unreachable", "ollama_timeout", "ollama_invalid_response"],
)
def test_embedding_failure_falls_back_to_fts_and_health_reports_degraded(
    pg_env: dict[str, Any],
    error_code: str,
) -> None:
    app = pg_env["app"]
    factory: sessionmaker[Session] = pg_env["session_factory"]
    email = f"p3b4-fb-{uuid.uuid4().hex[:8]}@example.com"
    pg_env["created_emails"].append(email)

    with TestClient(app) as client:
        _, ws_id, csrf = _register_user(client, email)
        pg_env["created_ws_ids"].append(ws_id)

        with factory() as db:
            mtg = Meeting(workspace_id=ws_id, title="Fallback Test")
            db.add(mtg)
            db.flush()
            tx = Transcript(workspace_id=ws_id, meeting_id=mtg.id, version=1, is_active=True)
            db.add(tx)
            db.flush()
            chunk_id, _ = _insert_chunk(
                db,
                ws_id=ws_id,
                mtg_id=mtg.id,
                tx_id=tx.id,
                seg_index=0,
                content="Postgres backup restore validation passed.",
                embedding=_basis_vec(0),
            )
            db.commit()

        bad_provider = _StubEmbeddingProvider(
            error=EmbeddingError(code=error_code, message="offline", retryable=True),
            healthy=False,
        )
        app.dependency_overrides[get_embedding_provider] = lambda: bad_provider
        try:
            resp = client.post(
                f"/api/v1/workspaces/{ws_id}/search",
                json={"query": "backup restore"},
                headers=csrf,
            )
            assert resp.status_code == 200
            body = resp.json()
            assert body["requested_mode"] == "hybrid"
            assert body["effective_mode"] == "fts_fallback"
            assert body["degraded_reason"] == error_code
            assert [uuid.UUID(i["chunk_id"]) for i in body["items"]] == [chunk_id]
            assert body["items"][0]["match_type"] == "lexical"

            health = client.get(f"/api/v1/workspaces/{ws_id}/search/health")
            assert health.status_code == 200
            hbody = health.json()
            assert hbody["status"] == "degraded"
            assert hbody["database_ok"] is True
            assert hbody["fts_available"] is True
            assert hbody["pgvector_available"] is True
            assert hbody["semantic_available"] is False
            # Never expose internal URLs or credentials.
            assert "11434" not in str(hbody)
            assert "postgresql" not in str(hbody)
        finally:
            app.dependency_overrides.clear()


def test_database_failure_is_not_misreported_as_ollama_fallback(
    pg_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    factory: sessionmaker[Session] = pg_env["session_factory"]
    settings = get_settings()
    ws_id = uuid.uuid4()
    with factory() as db:
        ws = Workspace(id=ws_id, name="DB Err WS", slug=f"db-err-{uuid.uuid4().hex[:8]}")
        db.add(ws)
        db.commit()
    pg_env["created_ws_ids"].append(ws_id)

    def boom(*_args: Any, **_kwargs: Any) -> Any:
        raise ProgrammingError("SELECT 1", {}, Exception("simulated db failure"))

    with factory() as db:
        monkeypatch.setattr(db, "execute", boom)
        with pytest.raises(ProgrammingError):
            execute_workspace_search(
                db,
                workspace_id=ws_id,
                query="anything",
                settings=settings,
                embedding_provider=_StubEmbeddingProvider(),
            )


def test_pagination_bounds_overlap_and_candidate_pool_contract(
    pg_env: dict[str, Any],
) -> None:
    app = pg_env["app"]
    factory: sessionmaker[Session] = pg_env["session_factory"]
    settings = get_settings()
    email = f"p3b4-page-{uuid.uuid4().hex[:8]}@example.com"
    pg_env["created_emails"].append(email)

    with TestClient(app) as client:
        _, ws_id, csrf = _register_user(client, email)
        pg_env["created_ws_ids"].append(ws_id)

        with factory() as db:
            mtg = Meeting(
                workspace_id=ws_id,
                title="Pagination Corpus",
                recorded_at=datetime(2027, 1, 5, 10, 0, tzinfo=UTC),
            )
            db.add(mtg)
            db.flush()
            tx = Transcript(workspace_id=ws_id, meeting_id=mtg.id, version=1, is_active=True)
            db.add(tx)
            db.flush()

            # Seed 105 overlapping chunks matching BOTH FTS ("paginationtoken") and semantic axis 0.
            for idx in range(105):
                _insert_chunk(
                    db,
                    ws_id=ws_id,
                    mtg_id=mtg.id,
                    tx_id=tx.id,
                    seg_index=idx,
                    content=f"Discussion entry {idx:03d} covering paginationtoken details.",
                    embedding=_basis_vec(0),
                    start_ms=idx * 1000,
                    end_ms=idx * 1000 + 500,
                )

            # Seed 3 distinct chunks for sparse query test (< valid offset).
            for idx in range(3):
                _insert_chunk(
                    db,
                    ws_id=ws_id,
                    mtg_id=mtg.id,
                    tx_id=tx.id,
                    seg_index=200 + idx,
                    content=f"Sparse note {idx} mentioning rareneedle.",
                    embedding=_basis_vec(3),
                    start_ms=(200 + idx) * 1000,
                    end_ms=(200 + idx) * 1000 + 500,
                )
            db.commit()

        app.dependency_overrides[get_embedding_provider] = lambda: _StubEmbeddingProvider(
            query_vector=_basis_vec(0)
        )
        try:
            # 1. First page.
            p1 = client.post(
                f"/api/v1/workspaces/{ws_id}/search",
                json={"query": "paginationtoken", "limit": 15, "offset": 0},
                headers=csrf,
            )
            assert p1.status_code == 200, p1.text
            b1 = p1.json()
            assert len(b1["items"]) == 15
            assert b1["total_candidates"] <= 100
            assert b1["candidates_truncated"] is True
            assert all(item["match_type"] == "hybrid" for item in b1["items"])

            # 2. Subsequent supported pages (disjoint, exact requested counts).
            p2 = client.post(
                f"/api/v1/workspaces/{ws_id}/search",
                json={"query": "paginationtoken", "limit": 15, "offset": 15},
                headers=csrf,
            )
            assert p2.status_code == 200
            b2 = p2.json()
            assert len(b2["items"]) == 15
            p1_ids = {i["chunk_id"] for i in b1["items"]}
            p2_ids = {i["chunk_id"] for i in b2["items"]}
            assert p1_ids.isdisjoint(p2_ids)

            # Deep page hitting exact boundary offset + limit == 100 with 100% overlap.
            p_tail = client.post(
                f"/api/v1/workspaces/{ws_id}/search",
                json={"query": "paginationtoken", "limit": 15, "offset": 85},
                headers=csrf,
            )
            assert p_tail.status_code == 200
            b_tail = p_tail.json()
            assert len(b_tail["items"]) == 15
            assert b_tail["total_candidates"] == 100
            assert b_tail["candidates_truncated"] is True
            assert all(item["match_type"] == "hybrid" for item in b_tail["items"])

            # 3. Maximum supported offset (offset=99, limit=1) returns rank-100 item cleanly.
            p_max = client.post(
                f"/api/v1/workspaces/{ws_id}/search",
                json={"query": "paginationtoken", "limit": 1, "offset": 99},
                headers=csrf,
            )
            assert p_max.status_code == 200
            b_max = p_max.json()
            assert len(b_max["items"]) == 1
            assert b_max["total_candidates"] == 100
            assert b_max["candidates_truncated"] is True
            assert b_max["items"][0]["chunk_id"] == b_tail["items"][-1]["chunk_id"]

            # 4. Offsets / windows beyond supported range are rejected with 422 (never silent []).
            too_deep = client.post(
                f"/api/v1/workspaces/{ws_id}/search",
                json={"query": "paginationtoken", "limit": 1, "offset": 100},
                headers=csrf,
            )
            assert too_deep.status_code == 422

            window_overflow = client.post(
                f"/api/v1/workspaces/{ws_id}/search",
                json={"query": "paginationtoken", "limit": 15, "offset": 90},
                headers=csrf,
            )
            assert window_overflow.status_code == 422

            # Direct service-layer guard enforces the same range without Pydantic.
            with factory() as db:
                with pytest.raises(AppError) as off_exc:
                    execute_workspace_search(
                        db,
                        workspace_id=ws_id,
                        query="paginationtoken",
                        settings=settings,
                        embedding_provider=_StubEmbeddingProvider(query_vector=_basis_vec(0)),
                        offset=100,
                        limit=1,
                    )
                assert off_exc.value.status_code == 422
                assert off_exc.value.code == "invalid_search_offset"

                with pytest.raises(AppError) as win_exc:
                    execute_workspace_search(
                        db,
                        workspace_id=ws_id,
                        query="paginationtoken",
                        settings=settings,
                        embedding_provider=_StubEmbeddingProvider(query_vector=_basis_vec(0)),
                        offset=90,
                        limit=15,
                    )
                assert win_exc.value.status_code == 422
                assert win_exc.value.code == "search_pagination_out_of_range"

            # 5. Valid offset beyond actual matching rows returns honest empty page (not truncated).
            sparse = client.post(
                f"/api/v1/workspaces/{ws_id}/search",
                json={"query": "rareneedle", "mode": "fts", "limit": 5, "offset": 10},
                headers=csrf,
            )
            assert sparse.status_code == 200
            b_sparse = sparse.json()
            assert b_sparse["items"] == []
            assert b_sparse["total_candidates"] == 3
            assert b_sparse["candidates_truncated"] is False
        finally:
            app.dependency_overrides.clear()


@pytest.mark.ollama
def test_real_local_ollama_hybrid_search_api_smoke(pg_env: dict[str, Any]) -> None:
    app = pg_env["app"]
    factory: sessionmaker[Session] = pg_env["session_factory"]
    settings = get_settings()
    provider = OllamaEmbeddingProvider(
        base_url=settings.ollama_base_url,
        model=settings.ollama_embed_model,
        embedding_dim=settings.ollama_embed_dim,
        batch_size=settings.ollama_embed_batch_size,
        num_ctx=settings.ollama_embed_num_ctx,
        timeout_seconds=settings.ollama_embed_timeout_seconds,
        query_timeout_seconds=15,
        query_keep_alive=0,
    )
    health = provider.check_health()
    if not (health.reachable and health.model_available):
        pytest.skip("Local Ollama embedding model not available.")

    email = f"p3b4-live-{uuid.uuid4().hex[:8]}@example.com"
    pg_env["created_emails"].append(email)

    with TestClient(app) as client:
        _, ws_id, csrf = _register_user(client, email)
        pg_env["created_ws_ids"].append(ws_id)

        with factory() as db:
            mtg = Meeting(workspace_id=ws_id, title="Live Hybrid Sync", status="ready")
            db.add(mtg)
            db.flush()
            tx = Transcript(workspace_id=ws_id, meeting_id=mtg.id, version=1, is_active=True)
            db.add(tx)
            db.flush()
            passages = [
                ("We agreed to use cursor pagination for list endpoints.", 0, 2000),
                ("Automated speaker diarization is deferred until after MVP.", 7000, 9500),
                ("Visitor parking validation expires at six pm in east garage.", 15000, 17500),
            ]
            for idx, (text_val, s_ms, e_ms) in enumerate(passages):
                db.add(
                    TranscriptSegment(
                        workspace_id=ws_id,
                        transcript_id=tx.id,
                        segment_index=idx,
                        start_ms=s_ms,
                        end_ms=e_ms,
                        raw_text=text_val,
                        display_text=text_val,
                    )
                )
            db.flush()
            enqueue_transcript_embed_job(
                db,
                workspace_id=ws_id,
                meeting_id=mtg.id,
                transcript_id=tx.id,
                embedding_model=provider.model_name,
                embedding_version=settings.embedding_version,
            )
            db.commit()

        idx_res = run_next_job(
            factory, worker_id="w-live", settings=settings, embedding_provider=provider
        )
        assert idx_res is not None and idx_res.status == "completed"

        app.dependency_overrides[get_embedding_provider] = lambda: provider
        try:
            h = client.get(f"/api/v1/workspaces/{ws_id}/search/health")
            assert h.status_code == 200 and h.json()["status"] == "ok"

            # Conceptual query matches diarization chunk semantically.
            s_resp = client.post(
                f"/api/v1/workspaces/{ws_id}/search",
                json={"query": "postpone automatic speaker separation"},
                headers=csrf,
            )
            assert s_resp.status_code == 200
            s_body = s_resp.json()
            assert s_body["effective_mode"] == "hybrid"
            assert "diarization" in s_body["items"][0]["snippet"].lower()

            # Exact + semantic query hits cursor pagination as hybrid rank 1.
            h_resp = client.post(
                f"/api/v1/workspaces/{ws_id}/search",
                json={"query": "cursor pagination"},
                headers=csrf,
            )
            assert h_resp.status_code == 200
            top = h_resp.json()["items"][0]
            assert top["match_type"] == "hybrid"
            assert top["scores"]["lexical_rank"] == 1
        finally:
            provider.unload_model()
            app.dependency_overrides.clear()
