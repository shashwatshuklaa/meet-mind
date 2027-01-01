from __future__ import annotations

import hashlib
import math
import os
import uuid
from collections.abc import Callable, Generator, Sequence
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from app.api.deps import reset_auth_rate_limiters
from app.core.config import get_settings
from app.core.security import utcnow
from app.db.session import dispose_engine
from app.main import create_app
from app.models.audit import AuditEvent
from app.models.job import ProcessingJob
from app.models.meeting import Meeting
from app.models.search import (
    CONFIGURED_EMBEDDING_DIM,
    SearchChunkSegment,
    TranscriptIndexState,
    TranscriptSearchChunk,
)
from app.models.transcript import Speaker, SpeakerAssignment, Transcript, TranscriptSegment
from app.models.workspace import Workspace
from app.providers.embedding import (
    EmbeddingBatchResult,
    EmbeddingError,
    EmbeddingHealth,
    EmbeddingQueryResult,
    OllamaEmbeddingProvider,
)
from app.services.jobs import enqueue_job
from app.services.pipeline import run_next_job
from app.services.search_indexing import (
    enqueue_transcript_embed_job,
    execute_embed_stage,
    handle_segment_deletion,
)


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
        "REQUIRE_PG_TESTS is enabled, but PostgreSQL with the migrated Phase 3B.2 schema "
        "is not reachable via TEST_DATABASE_URL/DATABASE_URL."
    )

pytestmark = pytest.mark.skipif(
    PG_URL is None,
    reason="PostgreSQL with Phase 3B.2 schema is not reachable via TEST_DATABASE_URL/DATABASE_URL.",
)


def _deterministic_vec(text_value: str, dim: int = CONFIGURED_EMBEDDING_DIM) -> list[float]:
    digest = hashlib.sha256(text_value.encode("utf-8")).digest()
    raw = [float((digest[i % len(digest)] + i) % 100 + 1) for i in range(dim)]
    norm = math.sqrt(sum(v * v for v in raw))
    return [v / norm for v in raw]


class _FakeEmbeddingProvider:
    def __init__(
        self,
        *,
        model: str = "nomic-embed-text:latest",
        dim: int = CONFIGURED_EMBEDDING_DIM,
        error: EmbeddingError | None = None,
        fail_times: int = 0,
        on_embed: Callable[[list[str]], None] | None = None,
    ) -> None:
        self._model = model
        self._dim = dim
        self._error = error
        self._fail_times = fail_times
        self._on_embed = on_embed
        self.calls: list[tuple[list[str], str | int | None]] = []
        self.unload_calls = 0

    @property
    def model_name(self) -> str:
        return self._model

    @property
    def embedding_dim(self) -> int:
        return self._dim

    def check_health(self) -> EmbeddingHealth:
        return EmbeddingHealth(True, True, self._model, self._dim, [self._model])

    def embed_documents(
        self,
        texts: Sequence[str],
        *,
        keep_alive: str | int | None = None,
    ) -> EmbeddingBatchResult:
        items = list(texts)
        self.calls.append((items, keep_alive))
        if self._on_embed is not None:
            self._on_embed(items)
        if self._error is not None and len(self.calls) <= self._fail_times:
            raise self._error
        return EmbeddingBatchResult(
            vectors=[_deterministic_vec(t, self._dim) for t in items],
            model_name=self._model,
            embedding_dim=self._dim,
            prompt_tokens=sum(max(1, len(t.split())) for t in items),
            elapsed_seconds=0.01,
        )

    def embed_query(
        self,
        query: str,
        *,
        keep_alive: str | int | None = None,
    ) -> EmbeddingQueryResult:
        return EmbeddingQueryResult(
            vector=_deterministic_vec(query, self._dim),
            model_name=self._model,
            embedding_dim=self._dim,
            prompt_tokens=max(1, len(query.split())),
            elapsed_seconds=0.005,
        )

    def unload_model(self) -> None:
        self.unload_calls += 1


@pytest.fixture()
def pg_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Generator[dict[str, Any]]:
    assert PG_URL is not None
    storage_dir = tmp_path / "storage"
    monkeypatch.setenv("DATABASE_URL", PG_URL)
    monkeypatch.setenv("STORAGE_DIR", str(storage_dir))
    monkeypatch.setenv("CORS_ORIGINS", "http://127.0.0.1:5173,http://testserver")
    monkeypatch.setenv("OLLAMA_EMBED_BATCH_SIZE", "2")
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
        for email in created_emails:
            db.execute(text("DELETE FROM users WHERE email = :email"), {"email": email})
        db.commit()
    engine.dispose()
    dispose_engine()
    get_settings.cache_clear()


def _make_meeting_with_segments(
    factory: sessionmaker[Session],
    created_ws_ids: list[uuid.UUID],
    texts: list[tuple[str, int, int, uuid.UUID | None]],
    *,
    raw_texts: list[str] | None = None,
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID, list[uuid.UUID]]:
    tag = uuid.uuid4().hex[:10]
    with factory() as db:
        ws = Workspace(name=f"WS {tag}", slug=f"ws-{tag}")
        db.add(ws)
        db.flush()
        created_ws_ids.append(ws.id)

        mtg = Meeting(workspace_id=ws.id, title=f"Meeting {tag}", status="ready")
        db.add(mtg)
        db.flush()

        tx = Transcript(workspace_id=ws.id, meeting_id=mtg.id, version=1, is_active=True)
        db.add(tx)
        db.flush()

        seg_ids: list[uuid.UUID] = []
        for idx, (display_text, start_ms, end_ms, speaker_id) in enumerate(texts):
            seg = TranscriptSegment(
                workspace_id=ws.id,
                transcript_id=tx.id,
                segment_index=idx,
                start_ms=start_ms,
                end_ms=end_ms,
                raw_text=(raw_texts[idx] if raw_texts else f"raw {display_text}"),
                display_text=display_text,
            )
            db.add(seg)
            db.flush()
            seg_ids.append(seg.id)
            if speaker_id is not None:
                db.add(
                    SpeakerAssignment(
                        workspace_id=ws.id,
                        segment_id=seg.id,
                        speaker_id=speaker_id,
                        source="manual",
                    )
                )
        db.commit()
        return ws.id, mtg.id, tx.id, seg_ids


def test_embed_worker_batches_reuses_unchanged_and_handles_versions(
    pg_env: dict[str, Any],
) -> None:
    factory: sessionmaker[Session] = pg_env["session_factory"]
    settings = get_settings()

    # 5 separate pause-delimited segments -> 5 chunks -> 3 batches with batch_size=2.
    ws_id, mtg_id, tx_id, seg_ids = _make_meeting_with_segments(
        factory,
        pg_env["created_ws_ids"],
        [
            (f"Secret meeting statement number {i}.", i * 5000, i * 5000 + 1000, None)
            for i in range(5)
        ],
    )
    with factory() as db:
        _job, created = enqueue_transcript_embed_job(
            db,
            workspace_id=ws_id,
            meeting_id=mtg_id,
            transcript_id=tx_id,
            embedding_model=settings.ollama_embed_model,
            embedding_version="v1",
            use_stable_idempotency_key=True,
        )
        assert created is True
        db.commit()

    # Force version "v1" for this test.
    s_v1 = settings.model_copy(update={"embedding_version": "v1"})
    provider = _FakeEmbeddingProvider()
    res = run_next_job(factory, worker_id="w-emb", settings=s_v1, embedding_provider=provider)
    assert res is not None and res.stage == "embed" and res.status == "completed"
    assert res.detail["chunk_count"] == 5
    assert res.detail["embedded_count"] == 5
    assert res.detail["reused_count"] == 0
    assert [len(items) for items, _ka in provider.calls] == [2, 2, 1]
    assert provider.calls[-1][1] == 0
    assert provider.unload_calls == 1

    # Verify primary segment membership, index state, and non-leaking audit log.
    with factory() as db:
        chunks = (
            db.execute(
                select(TranscriptSearchChunk)
                .where(
                    TranscriptSearchChunk.transcript_id == tx_id,
                    TranscriptSearchChunk.embedding_version == "v1",
                )
                .order_by(TranscriptSearchChunk.chunk_index.asc())
            )
            .scalars()
            .all()
        )
        assert len(chunks) == 5
        for chunk, expected_seg in zip(chunks, seg_ids, strict=True):
            assert chunk.primary_segment_id == expected_seg
            assert chunk.embedding_stale is False
            assert chunk.embedding is not None
            links = (
                db.execute(
                    select(SearchChunkSegment.segment_id).where(
                        SearchChunkSegment.chunk_id == chunk.id
                    )
                )
                .scalars()
                .all()
            )
            assert expected_seg in links

        state = db.execute(
            select(TranscriptIndexState).where(
                TranscriptIndexState.transcript_id == tx_id,
                TranscriptIndexState.embedding_version == "v1",
            )
        ).scalar_one()
        assert state.status == "indexed"
        assert state.chunk_count == 5
        assert state.last_indexed_at is not None
        assert state.content_digest is not None

        audit = db.execute(
            select(AuditEvent).where(
                AuditEvent.event_type == "search.index_completed",
                AuditEvent.workspace_id == ws_id,
            )
        ).scalar_one()
        assert "Secret meeting statement" not in str(audit.metadata_json)

    # Idempotent re-indexing reuses all 5 embeddings with ZERO provider calls!
    with factory() as db:
        enqueue_transcript_embed_job(
            db,
            workspace_id=ws_id,
            meeting_id=mtg_id,
            transcript_id=tx_id,
            embedding_model=settings.ollama_embed_model,
            embedding_version="v1",
        )
        db.commit()
    provider_reuse = _FakeEmbeddingProvider()
    res_reuse = run_next_job(
        factory, worker_id="w-emb", settings=s_v1, embedding_provider=provider_reuse
    )
    assert res_reuse is not None and res_reuse.status == "completed"
    assert res_reuse.detail["reused_count"] == 5
    assert res_reuse.detail["embedded_count"] == 0
    assert provider_reuse.calls == []

    # Embedding version change does NOT reuse v1 vectors and creates separate v2 state/chunks.
    s_v2 = settings.model_copy(update={"embedding_version": "v2"})
    with factory() as db:
        enqueue_transcript_embed_job(
            db,
            workspace_id=ws_id,
            meeting_id=mtg_id,
            transcript_id=tx_id,
            embedding_model=settings.ollama_embed_model,
            embedding_version="v2",
        )
        db.commit()
    provider_v2 = _FakeEmbeddingProvider()
    res_v2 = run_next_job(factory, worker_id="w-emb", settings=s_v2, embedding_provider=provider_v2)
    assert res_v2 is not None and res_v2.status == "completed"
    assert res_v2.detail["embedded_count"] == 5
    assert res_v2.detail["reused_count"] == 0
    with factory() as db:
        v1_state = db.execute(
            select(TranscriptIndexState).where(
                TranscriptIndexState.transcript_id == tx_id,
                TranscriptIndexState.embedding_version == "v1",
            )
        ).scalar_one()
        v2_state = db.execute(
            select(TranscriptIndexState).where(
                TranscriptIndexState.transcript_id == tx_id,
                TranscriptIndexState.embedding_version == "v2",
            )
        ).scalar_one()
        assert v1_state.status == "indexed"
        assert v2_state.status == "indexed"
        assert v1_state.chunk_count == 5
        assert v2_state.chunk_count == 5


def test_empty_transcript_and_provider_failures_leave_no_partial_state(
    pg_env: dict[str, Any],
) -> None:
    factory: sessionmaker[Session] = pg_env["session_factory"]
    settings = get_settings()

    # 1. Whitespace-only transcript indexes cleanly with 0 chunks and zero Ollama calls.
    ws_id, mtg_id, tx_id, _ = _make_meeting_with_segments(
        factory,
        pg_env["created_ws_ids"],
        [("   ", 0, 1000, None)],
    )
    with factory() as db:
        enqueue_transcript_embed_job(
            db,
            workspace_id=ws_id,
            meeting_id=mtg_id,
            transcript_id=tx_id,
            embedding_model=settings.ollama_embed_model,
            embedding_version=settings.embedding_version,
        )
        db.commit()
    p_empty = _FakeEmbeddingProvider()
    empty_res = run_next_job(factory, worker_id="w1", settings=settings, embedding_provider=p_empty)
    assert empty_res is not None and empty_res.status == "completed"
    assert empty_res.detail["chunk_count"] == 0
    assert p_empty.calls == []

    # 2. Retryable failure -> job queued with backoff, state stale + error recorded, then succeeds.
    ws2, mtg2, tx2, _ = _make_meeting_with_segments(
        factory,
        pg_env["created_ws_ids"],
        [("First line.", 0, 1000, None), ("Second line.", 6000, 7000, None)],
    )
    with factory() as db:
        enqueue_transcript_embed_job(
            db,
            workspace_id=ws2,
            meeting_id=mtg2,
            transcript_id=tx2,
            embedding_model=settings.ollama_embed_model,
            embedding_version=settings.embedding_version,
            max_attempts=2,
        )
        db.commit()

    p_retry = _FakeEmbeddingProvider(
        error=EmbeddingError(code="ollama_timeout", message="Timed out.", retryable=True),
        fail_times=1,
    )
    r_fail = run_next_job(factory, worker_id="w1", settings=settings, embedding_provider=p_retry)
    assert r_fail is not None and r_fail.status == "queued"
    with factory() as db:
        st = db.execute(
            select(TranscriptIndexState).where(TranscriptIndexState.transcript_id == tx2)
        ).scalar_one()
        assert st.status == "stale"
        assert st.last_error_code == "ollama_timeout"
        chunks = (
            db.execute(
                select(TranscriptSearchChunk).where(TranscriptSearchChunk.transcript_id == tx2)
            )
            .scalars()
            .all()
        )
        assert chunks == []
        job = db.get(ProcessingJob, r_fail.job_id)
        assert job is not None
        job.available_at = utcnow()
        db.commit()

    r_ok = run_next_job(factory, worker_id="w1", settings=settings, embedding_provider=p_retry)
    assert r_ok is not None and r_ok.status == "completed"
    with factory() as db:
        st = db.execute(
            select(TranscriptIndexState).where(TranscriptIndexState.transcript_id == tx2)
        ).scalar_one()
        assert st.status == "indexed"
        assert st.last_error_code is None

    # 3. Non-retryable failure -> terminal failed, existing indexed chunks remain intact!
    with factory() as db:
        seg = db.execute(
            select(TranscriptSegment).where(TranscriptSegment.transcript_id == tx2).limit(1)
        ).scalar_one()
        seg.display_text = "Changed line requiring re-embed."
        enqueue_transcript_embed_job(
            db,
            workspace_id=ws2,
            meeting_id=mtg2,
            transcript_id=tx2,
            embedding_model=settings.ollama_embed_model,
            embedding_version=settings.embedding_version,
        )
        db.commit()

    p_bad = _FakeEmbeddingProvider(
        error=EmbeddingError(
            code="embedding_dim_mismatch", message="Expected 768 got 384.", retryable=False
        ),
        fail_times=5,
    )
    r_bad = run_next_job(factory, worker_id="w1", settings=settings, embedding_provider=p_bad)
    assert r_bad is not None and r_bad.status == "failed"
    with factory() as db:
        st = db.execute(
            select(TranscriptIndexState).where(TranscriptIndexState.transcript_id == tx2)
        ).scalar_one()
        assert st.status == "failed"
        assert st.last_error_code == "embedding_dim_mismatch"
        # Previously committed chunks were NOT wiped or partially modified.
        assert (
            len(
                db.execute(
                    select(TranscriptSearchChunk).where(TranscriptSearchChunk.transcript_id == tx2)
                )
                .scalars()
                .all()
            )
            == 2
        )


def test_concurrent_edit_and_delete_during_inference_discard_stale_snapshot(
    pg_env: dict[str, Any],
) -> None:
    factory: sessionmaker[Session] = pg_env["session_factory"]
    settings = get_settings()

    ws_id, mtg_id, tx_id, seg_ids = _make_meeting_with_segments(
        factory,
        pg_env["created_ws_ids"],
        [("Initial draft text.", 0, 1000, None)],
    )
    with factory() as db:
        enqueue_transcript_embed_job(
            db,
            workspace_id=ws_id,
            meeting_id=mtg_id,
            transcript_id=tx_id,
            embedding_model=settings.ollama_embed_model,
            embedding_version=settings.embedding_version,
        )
        db.commit()

    def mutate_during_embed(_texts: list[str]) -> None:
        with factory() as inner_db:
            seg = inner_db.get(TranscriptSegment, seg_ids[0])
            assert seg is not None
            seg.display_text = "Updated text while Ollama was running."
            inner_db.commit()

    provider_race = _FakeEmbeddingProvider(on_embed=mutate_during_embed)
    res_race = run_next_job(
        factory, worker_id="w-race", settings=settings, embedding_provider=provider_race
    )
    assert res_race is not None
    assert res_race.detail["status"] == "discarded_stale_snapshot"
    assert res_race.detail["requeued"] is True

    with factory() as db:
        chunks = (
            db.execute(
                select(TranscriptSearchChunk).where(TranscriptSearchChunk.transcript_id == tx_id)
            )
            .scalars()
            .all()
        )
        assert chunks == []
        state = db.execute(
            select(TranscriptIndexState).where(TranscriptIndexState.transcript_id == tx_id)
        ).scalar_one()
        assert state.status == "stale"

    # Follow-up job indexes the fresh text cleanly.
    res_fresh = run_next_job(
        factory, worker_id="w-race", settings=settings, embedding_provider=_FakeEmbeddingProvider()
    )
    assert res_fresh is not None and res_fresh.status == "completed"
    with factory() as db:
        chunk = db.execute(
            select(TranscriptSearchChunk).where(TranscriptSearchChunk.transcript_id == tx_id)
        ).scalar_one()
        assert chunk.content == "Updated text while Ollama was running."
        state = db.execute(
            select(TranscriptIndexState).where(TranscriptIndexState.transcript_id == tx_id)
        ).scalar_one()
        assert state.status == "indexed"

    # Delete segment mid-inference -> obsolete snapshot discarded, requeued, clean empty index.
    with factory() as db:
        enqueue_transcript_embed_job(
            db,
            workspace_id=ws_id,
            meeting_id=mtg_id,
            transcript_id=tx_id,
            embedding_model=settings.ollama_embed_model,
            embedding_version=settings.embedding_version,
        )
        db.commit()

    def delete_during_embed(_texts: list[str]) -> None:
        with factory() as inner_db:
            seg = inner_db.get(TranscriptSegment, seg_ids[0])
            assert seg is not None
            inner_db.delete(seg)
            inner_db.commit()

    # Force an embed call by updating chunk stale flag first.
    with factory() as db:
        c = db.execute(
            select(TranscriptSearchChunk).where(TranscriptSearchChunk.transcript_id == tx_id)
        ).scalar_one()
        c.embedding_stale = True
        c.embedding = None
        db.commit()

    res_del = run_next_job(
        factory,
        worker_id="w-race",
        settings=settings,
        embedding_provider=_FakeEmbeddingProvider(on_embed=delete_during_embed),
    )
    assert res_del is not None and res_del.detail["status"] == "discarded_stale_snapshot"


def test_cancellation_and_lease_expiry_prevent_commits(pg_env: dict[str, Any]) -> None:
    factory: sessionmaker[Session] = pg_env["session_factory"]
    settings = get_settings()

    ws_id, mtg_id, tx_id, _ = _make_meeting_with_segments(
        factory,
        pg_env["created_ws_ids"],
        [(f"Line {i}.", i * 5000, i * 5000 + 1000, None) for i in range(4)],
    )
    with factory() as db:
        job, _ = enqueue_transcript_embed_job(
            db,
            workspace_id=ws_id,
            meeting_id=mtg_id,
            transcript_id=tx_id,
            embedding_model=settings.ollama_embed_model,
            embedding_version=settings.embedding_version,
        )
        job_id = job.id
        db.commit()

    def cancel_mid_batch(_texts: list[str]) -> None:
        with factory() as inner_db:
            j = inner_db.get(ProcessingJob, job_id)
            assert j is not None
            j.cancel_requested_at = utcnow()
            inner_db.commit()

    res_cancel = run_next_job(
        factory,
        worker_id="w-cancel",
        settings=settings,
        embedding_provider=_FakeEmbeddingProvider(on_embed=cancel_mid_batch),
    )
    assert res_cancel is not None and res_cancel.status == "cancelled"
    with factory() as db:
        assert (
            db.execute(
                select(TranscriptSearchChunk).where(TranscriptSearchChunk.transcript_id == tx_id)
            )
            .scalars()
            .all()
            == []
        )

    # Lease expiry mid-inference prevents committing chunks.
    with factory() as db:
        job2, _ = enqueue_transcript_embed_job(
            db,
            workspace_id=ws_id,
            meeting_id=mtg_id,
            transcript_id=tx_id,
            embedding_model=settings.ollama_embed_model,
            embedding_version=settings.embedding_version,
        )
        job2_id = job2.id
        db.commit()

    def expire_lease(_texts: list[str]) -> None:
        with factory() as inner_db:
            j = inner_db.get(ProcessingJob, job2_id)
            assert j is not None
            j.lease_expires_at = utcnow() - timedelta(seconds=60)
            j.lease_owner = "other-worker"
            inner_db.commit()

    res_lease = run_next_job(
        factory,
        worker_id="w-old",
        settings=settings,
        embedding_provider=_FakeEmbeddingProvider(on_embed=expire_lease),
    )
    assert res_lease is not None and res_lease.status == "lease_lost"
    with factory() as db:
        assert (
            db.execute(
                select(TranscriptSearchChunk).where(TranscriptSearchChunk.transcript_id == tx_id)
            )
            .scalars()
            .all()
            == []
        )


def test_api_edits_speakers_debounce_fts_sync_and_segment_deletion(
    pg_env: dict[str, Any],
) -> None:
    app = pg_env["app"]
    factory: sessionmaker[Session] = pg_env["session_factory"]
    settings = get_settings()

    email = f"p3b3-{uuid.uuid4().hex[:8]}@example.com"
    pg_env["created_emails"].append(email)

    with TestClient(app) as client:
        reg = client.post(
            "/api/v1/auth/register",
            json={"email": email, "password": "strong-password-3b3", "display_name": "Editor"},
        )
        assert reg.status_code == 201
        csrf = {"X-CSRF-Token": reg.json()["csrf_token"]}
        ws_id = uuid.UUID(client.get("/api/v1/workspaces").json()[0]["id"])
        pg_env["created_ws_ids"].append(ws_id)

        mtg_id = uuid.UUID(
            client.post(
                f"/api/v1/workspaces/{ws_id}/meetings",
                json={"title": "Mutation Meeting", "language": "en"},
                headers=csrf,
            ).json()["id"]
        )

        with factory() as db:
            tx = Transcript(workspace_id=ws_id, meeting_id=mtg_id, version=1, is_active=True)
            db.add(tx)
            db.flush()
            seg0 = TranscriptSegment(
                workspace_id=ws_id,
                transcript_id=tx.id,
                segment_index=0,
                start_ms=0,
                end_ms=2000,
                raw_text="original raw zero",
                display_text="Original backup policy text.",
            )
            seg1 = TranscriptSegment(
                workspace_id=ws_id,
                transcript_id=tx.id,
                segment_index=1,
                start_ms=2100,
                end_ms=4000,
                raw_text="original raw one",
                display_text="Second sentence same chunk.",
            )
            db.add_all([seg0, seg1])
            db.flush()
            enqueue_transcript_embed_job(
                db,
                workspace_id=ws_id,
                meeting_id=mtg_id,
                transcript_id=tx.id,
                embedding_model=settings.ollama_embed_model,
                embedding_version=settings.embedding_version,
            )
            tx_id = tx.id
            seg0_id = seg0.id
            seg1_id = seg1.id
            db.commit()

        # Initial index produces 1 grouped chunk containing both seg0 and seg1.
        r0 = run_next_job(
            factory,
            worker_id="w-mut",
            settings=settings,
            embedding_provider=_FakeEmbeddingProvider(),
        )
        assert r0 is not None and r0.status == "completed" and r0.detail["chunk_count"] == 1

        # Two rapid segment edits debounce into ONE queued embed job and keep FTS synced!
        e1 = client.patch(
            f"/api/v1/meetings/{mtg_id}/transcript/segments/{seg0_id}",
            json={"display_text": "Updated retention policy text."},
            headers=csrf,
        )
        e2 = client.patch(
            f"/api/v1/meetings/{mtg_id}/transcript/segments/{seg1_id}",
            json={"display_text": "Revised archival schedule."},
            headers=csrf,
        )
        assert e1.status_code == 200 and e2.status_code == 200
        assert e1.json()["raw_text"] == "original raw zero"

        with factory() as db:
            queued_jobs = (
                db.execute(
                    select(ProcessingJob).where(
                        ProcessingJob.meeting_id == mtg_id,
                        ProcessingJob.stage == "embed",
                        ProcessingJob.status == "queued",
                    )
                )
                .scalars()
                .all()
            )
            assert len(queued_jobs) == 1
            assert queued_jobs[0].available_at > utcnow() - timedelta(seconds=1)

            chunk = db.execute(
                select(TranscriptSearchChunk).where(TranscriptSearchChunk.transcript_id == tx_id)
            ).scalar_one()
            assert chunk.embedding_stale is True
            assert chunk.embedding is None
            assert "Updated retention policy" in chunk.content
            # FTS immediately matches new text even while embedding is NULL/stale!
            hits = (
                db.execute(
                    text(
                        "SELECT id FROM transcript_search_chunks "
                        "WHERE workspace_id = :ws "
                        "AND search_vector @@ websearch_to_tsquery('english', 'retention archival')"
                    ),
                    {"ws": ws_id},
                )
                .scalars()
                .all()
            )
            assert hits == [chunk.id]

        # Re-run embed job after fast-forwarding debounce -> fresh indexed vector.
        with factory() as db:
            qj = db.get(ProcessingJob, queued_jobs[0].id)
            assert qj is not None
            qj.available_at = utcnow()
            db.commit()
        r1 = run_next_job(
            factory,
            worker_id="w-mut",
            settings=settings,
            embedding_provider=_FakeEmbeddingProvider(),
        )
        assert r1 is not None and r1.status == "completed"

        # Assign speaker to seg1 only -> splits chunk into 2 speaker-aligned chunks on reindex!
        sp_id = uuid.UUID(
            client.post(
                f"/api/v1/meetings/{mtg_id}/speakers",
                json={"label": "Maya"},
                headers=csrf,
            ).json()["id"]
        )
        assign = client.put(
            f"/api/v1/meetings/{mtg_id}/segments/{seg1_id}/speaker",
            json={"speaker_id": str(sp_id)},
            headers=csrf,
        )
        assert assign.status_code == 200
        with factory() as db:
            st = db.execute(
                select(TranscriptIndexState).where(TranscriptIndexState.transcript_id == tx_id)
            ).scalar_one()
            assert st.status == "stale"
            qj = db.execute(
                select(ProcessingJob).where(
                    ProcessingJob.meeting_id == mtg_id,
                    ProcessingJob.stage == "embed",
                    ProcessingJob.status == "queued",
                )
            ).scalar_one()
            qj.available_at = utcnow()
            db.commit()
        r2 = run_next_job(
            factory,
            worker_id="w-mut",
            settings=settings,
            embedding_provider=_FakeEmbeddingProvider(),
        )
        assert r2 is not None and r2.detail["chunk_count"] == 2

        # Deleting a non-primary segment removes its mapping and updates chunk content/FTS safely.
        with factory() as db:
            # First merge back via speaker unassign and re-index to test non-primary deletion.
            sp = db.get(Speaker, sp_id)
            assert sp is not None
            db.delete(sp)
            db.commit()
        with factory() as db:
            enqueue_transcript_embed_job(
                db,
                workspace_id=ws_id,
                meeting_id=mtg_id,
                transcript_id=tx_id,
                embedding_model=settings.ollama_embed_model,
                embedding_version=settings.embedding_version,
            )
            db.commit()
        r_merge = run_next_job(
            factory,
            worker_id="w-mut",
            settings=settings,
            embedding_provider=_FakeEmbeddingProvider(),
        )
        assert r_merge is not None and r_merge.detail["chunk_count"] == 1

        with factory() as db:
            handle_segment_deletion(
                db,
                workspace_id=ws_id,
                meeting_id=mtg_id,
                transcript_id=tx_id,
                segment_id=seg1_id,
                embedding_model=settings.ollama_embed_model,
                embedding_version=settings.embedding_version,
                debounce_seconds=0,
            )
            db.commit()
            chunk = db.execute(
                select(TranscriptSearchChunk).where(TranscriptSearchChunk.transcript_id == tx_id)
            ).scalar_one()
            assert chunk.content == "Updated retention policy text."
            assert chunk.embedding_stale is True
            assert chunk.embedding is None

        # Deleting the primary segment removes the chunk with zero invalid leftovers.
        with factory() as db:
            handle_segment_deletion(
                db,
                workspace_id=ws_id,
                meeting_id=mtg_id,
                transcript_id=tx_id,
                segment_id=seg0_id,
                embedding_model=settings.ollama_embed_model,
                embedding_version=settings.embedding_version,
                debounce_seconds=0,
            )
            db.commit()
            assert (
                db.execute(
                    select(TranscriptSearchChunk).where(
                        TranscriptSearchChunk.transcript_id == tx_id
                    )
                )
                .scalars()
                .all()
                == []
            )


def test_security_rejects_cross_workspace_and_invalid_transcript_scope(
    pg_env: dict[str, Any],
) -> None:
    factory: sessionmaker[Session] = pg_env["session_factory"]
    settings = get_settings()

    ws_a, mtg_a, tx_a, _ = _make_meeting_with_segments(
        factory, pg_env["created_ws_ids"], [("Tenant A private note.", 0, 1000, None)]
    )
    ws_b, mtg_b, tx_b, _ = _make_meeting_with_segments(
        factory, pg_env["created_ws_ids"], [("Tenant B private note.", 0, 1000, None)]
    )

    # Mismatched expected_transcript_id in checkpoint rejected non-retryably.
    with factory() as db:
        job, _ = enqueue_job(
            db,
            workspace_id=ws_a,
            meeting_id=mtg_a,
            stage="embed",
            idempotency_key=f"bad-scope:{uuid.uuid4().hex}",
        )
        job.checkpoint = {"expected_transcript_id": str(tx_b)}
        job.status = "leased"
        job.lease_owner = "w-sec"
        job.lease_expires_at = utcnow() + timedelta(seconds=60)
        job_id = job.id
        db.commit()

    status_out, detail = execute_embed_stage(
        factory,
        job_id=job_id,
        worker_id="w-sec",
        settings=settings,
        embedding_provider=_FakeEmbeddingProvider(),
    )
    assert status_out == "failed"
    assert detail["error_code"] == "invalid_transcript_scope"

    # Cross-workspace isolation: indexing A never writes chunks or states into B.
    with factory() as db:
        enqueue_transcript_embed_job(
            db,
            workspace_id=ws_a,
            meeting_id=mtg_a,
            transcript_id=tx_a,
            embedding_model=settings.ollama_embed_model,
            embedding_version=settings.embedding_version,
        )
        db.commit()
    ok = run_next_job(
        factory, worker_id="w-sec", settings=settings, embedding_provider=_FakeEmbeddingProvider()
    )
    assert ok is not None and ok.status == "completed"
    with factory() as db:
        assert (
            db.execute(
                select(TranscriptSearchChunk).where(TranscriptSearchChunk.workspace_id == ws_b)
            )
            .scalars()
            .all()
            == []
        )
        assert (
            db.execute(
                select(TranscriptIndexState).where(TranscriptIndexState.workspace_id == ws_b)
            )
            .scalars()
            .all()
            == []
        )
        assert mtg_b != mtg_a


@pytest.mark.ollama
def test_real_local_ollama_end_to_end_indexing_smoke(pg_env: dict[str, Any]) -> None:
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

    ws_id, mtg_id, tx_id, _ = _make_meeting_with_segments(
        factory,
        pg_env["created_ws_ids"],
        [
            ("We agreed to use cursor pagination for list endpoints.", 0, 2500, None),
            ("Automated speaker diarization is deferred until after MVP.", 7000, 10000, None),
            ("Visitor parking permits expire at six pm in the east garage.", 15000, 18000, None),
        ],
    )
    with factory() as db:
        enqueue_transcript_embed_job(
            db,
            workspace_id=ws_id,
            meeting_id=mtg_id,
            transcript_id=tx_id,
            embedding_model=provider.model_name,
            embedding_version=settings.embedding_version,
        )
        db.commit()

    res = run_next_job(
        factory, worker_id="w-ollama", settings=settings, embedding_provider=provider
    )
    assert res is not None and res.status == "completed"
    assert res.detail["chunk_count"] == 3
    assert res.detail["embedded_count"] == 3

    q = provider.embed_query("postpone automatic speaker separation")
    provider.unload_model()
    with factory() as db:
        top_chunk = db.execute(
            select(TranscriptSearchChunk)
            .where(
                TranscriptSearchChunk.transcript_id == tx_id,
                TranscriptSearchChunk.embedding_stale.is_(False),
            )
            .order_by(TranscriptSearchChunk.embedding.cosine_distance(q.vector))
            .limit(1)
        ).scalar_one()
        assert "diarization" in top_chunk.content.lower()
