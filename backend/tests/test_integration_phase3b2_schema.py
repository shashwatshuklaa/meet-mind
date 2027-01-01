from __future__ import annotations

import os
import uuid
from collections.abc import Generator
from dataclasses import dataclass

import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.exc import DataError, IntegrityError, OperationalError
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import get_settings
from app.models.meeting import Meeting
from app.models.search import (
    CONFIGURED_EMBEDDING_DIM,
    SearchChunkSegment,
    TranscriptIndexState,
    TranscriptSearchChunk,
)
from app.models.transcript import Transcript, TranscriptSegment
from app.models.workspace import Workspace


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


def _unit_vec(value: float = 1.0, dim: int = CONFIGURED_EMBEDDING_DIM) -> list[float]:
    vec = [0.0] * dim
    vec[0] = value
    return vec


@dataclass(frozen=True)
class _Seed:
    ws_a: uuid.UUID
    ws_b: uuid.UUID
    mtg_a1: uuid.UUID
    mtg_a2: uuid.UUID
    mtg_b1: uuid.UUID
    tx_a1_v1: uuid.UUID
    tx_a1_v2: uuid.UUID
    tx_a2_v1: uuid.UUID
    tx_b1_v1: uuid.UUID
    seg_a1_v1_0: uuid.UUID
    seg_a1_v1_1: uuid.UUID
    seg_a1_v2_0: uuid.UUID
    seg_a2_v1_0: uuid.UUID
    seg_b1_v1_0: uuid.UUID


@pytest.fixture()
def db_session_factory() -> Generator[sessionmaker[Session]]:
    assert PG_URL is not None
    engine = create_engine(PG_URL, future=True)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    yield factory
    engine.dispose()


@pytest.fixture()
def seed(db_session_factory: sessionmaker[Session]) -> Generator[_Seed]:
    tag = uuid.uuid4().hex[:10]
    with db_session_factory() as db:
        ws_a = Workspace(name=f"WS A {tag}", slug=f"ws-a-{tag}")
        ws_b = Workspace(name=f"WS B {tag}", slug=f"ws-b-{tag}")
        db.add_all([ws_a, ws_b])
        db.flush()

        mtg_a1 = Meeting(workspace_id=ws_a.id, title="Meeting A1")
        mtg_a2 = Meeting(workspace_id=ws_a.id, title="Meeting A2")
        mtg_b1 = Meeting(workspace_id=ws_b.id, title="Meeting B1")
        db.add_all([mtg_a1, mtg_a2, mtg_b1])
        db.flush()

        tx_a1_v1 = Transcript(
            workspace_id=ws_a.id, meeting_id=mtg_a1.id, version=1, is_active=False
        )
        tx_a1_v2 = Transcript(workspace_id=ws_a.id, meeting_id=mtg_a1.id, version=2, is_active=True)
        tx_a2_v1 = Transcript(workspace_id=ws_a.id, meeting_id=mtg_a2.id, version=1, is_active=True)
        tx_b1_v1 = Transcript(workspace_id=ws_b.id, meeting_id=mtg_b1.id, version=1, is_active=True)
        db.add_all([tx_a1_v1, tx_a1_v2, tx_a2_v1, tx_b1_v1])
        db.flush()

        seg_a1_v1_0 = TranscriptSegment(
            workspace_id=ws_a.id,
            transcript_id=tx_a1_v1.id,
            segment_index=0,
            start_ms=0,
            end_ms=4000,
            raw_text="raw cursor pagination",
            display_text="We decided on cursor pagination for list endpoints.",
        )
        seg_a1_v1_1 = TranscriptSegment(
            workspace_id=ws_a.id,
            transcript_id=tx_a1_v1.id,
            segment_index=1,
            start_ms=4000,
            end_ms=8000,
            raw_text="raw backup audit",
            display_text="Devon will audit the backup restore script by Friday.",
        )
        seg_a1_v2_0 = TranscriptSegment(
            workspace_id=ws_a.id,
            transcript_id=tx_a1_v2.id,
            segment_index=0,
            start_ms=0,
            end_ms=4000,
            raw_text="raw v2",
            display_text="Second transcript version segment.",
        )
        seg_a2_v1_0 = TranscriptSegment(
            workspace_id=ws_a.id,
            transcript_id=tx_a2_v1.id,
            segment_index=0,
            start_ms=0,
            end_ms=4000,
            raw_text="raw a2",
            display_text="Different meeting in same workspace.",
        )
        seg_b1_v1_0 = TranscriptSegment(
            workspace_id=ws_b.id,
            transcript_id=tx_b1_v1.id,
            segment_index=0,
            start_ms=0,
            end_ms=4000,
            raw_text="raw b1",
            display_text="Private meeting in another workspace.",
        )
        db.add_all([seg_a1_v1_0, seg_a1_v1_1, seg_a1_v2_0, seg_a2_v1_0, seg_b1_v1_0])
        db.commit()

        data = _Seed(
            ws_a=ws_a.id,
            ws_b=ws_b.id,
            mtg_a1=mtg_a1.id,
            mtg_a2=mtg_a2.id,
            mtg_b1=mtg_b1.id,
            tx_a1_v1=tx_a1_v1.id,
            tx_a1_v2=tx_a1_v2.id,
            tx_a2_v1=tx_a2_v1.id,
            tx_b1_v1=tx_b1_v1.id,
            seg_a1_v1_0=seg_a1_v1_0.id,
            seg_a1_v1_1=seg_a1_v1_1.id,
            seg_a1_v2_0=seg_a1_v2_0.id,
            seg_a2_v1_0=seg_a2_v1_0.id,
            seg_b1_v1_0=seg_b1_v1_0.id,
        )

    try:
        yield data
    finally:
        with db_session_factory() as db:
            for ws_id in (data.ws_a, data.ws_b):
                ws = db.get(Workspace, ws_id)
                if ws is not None:
                    db.delete(ws)
            db.commit()


def test_tables_columns_vector_dim_and_indexes_exist(
    db_session_factory: sessionmaker[Session],
) -> None:
    expected_dim = get_settings().ollama_embed_dim
    with db_session_factory() as db:
        tables = set(
            db.execute(
                text(
                    "SELECT table_name FROM information_schema.tables "
                    "WHERE table_schema = 'public' AND table_name IN ("
                    "'transcript_search_chunks', "
                    "'search_chunk_segments', "
                    "'transcript_index_states'"
                    ")"
                )
            )
            .scalars()
            .all()
        )
        assert tables == {
            "transcript_search_chunks",
            "search_chunk_segments",
            "transcript_index_states",
        }

        # Verify pgvector column dimension matches configured dimension.
        vec_type = db.execute(
            text(
                "SELECT format_type(a.atttypid, a.atttypmod) "
                "FROM pg_attribute a "
                "JOIN pg_class c ON c.oid = a.attrelid "
                "JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = 'public' "
                "AND c.relname = 'transcript_search_chunks' "
                "AND a.attname = 'embedding'"
            )
        ).scalar_one()
        assert vec_type == f"vector({expected_dim})"

        # Verify search_vector is a stored generated tsvector column.
        gen_info = db.execute(
            text(
                "SELECT data_type, is_generated "
                "FROM information_schema.columns "
                "WHERE table_schema = 'public' "
                "AND table_name = 'transcript_search_chunks' "
                "AND column_name = 'search_vector'"
            )
        ).one()
        assert gen_info[0] == "tsvector"
        assert gen_info[1] == "ALWAYS"

        # Verify GIN index and HNSW cosine index with operator class & partial predicate.
        indexes = {
            row[0]: row[1]
            for row in db.execute(
                text(
                    "SELECT indexname, indexdef FROM pg_indexes "
                    "WHERE schemaname = 'public' AND tablename IN ("
                    "'transcript_search_chunks', "
                    "'search_chunk_segments', "
                    "'transcript_index_states'"
                    ")"
                )
            ).all()
        }
        assert "USING gin (search_vector)" in indexes["ix_search_chunks_fts_gin"]
        hnsw_def = indexes["ix_search_chunks_embedding_hnsw"]
        assert "USING hnsw (embedding vector_cosine_ops)" in hnsw_def
        assert "embedding_stale = false" in hnsw_def
        assert "embedding IS NOT NULL" in hnsw_def
        assert "ix_search_chunks_ws_meeting_version" in indexes
        assert "ix_search_chunks_transcript_version" in indexes
        assert "ix_chunk_segments_segment_id" in indexes
        assert "ix_chunk_segments_transcript_segment" in indexes
        assert "ix_index_states_ws_version_status" in indexes
        assert "ix_index_states_meeting_id" in indexes

        # Verify HNSW operator class in pg_catalog.
        opclass_name = db.execute(
            text(
                "SELECT opc.opcname "
                "FROM pg_class i "
                "JOIN pg_index ix ON ix.indexrelid = i.oid "
                "JOIN pg_opclass opc ON opc.oid = ix.indclass[0] "
                "WHERE i.relname = 'ix_search_chunks_embedding_hnsw'"
            )
        ).scalar_one()
        assert opclass_name == "vector_cosine_ops"


def test_chunk_unique_dimension_and_freshness_constraints(
    db_session_factory: sessionmaker[Session],
    seed: _Seed,
) -> None:
    with db_session_factory() as db:
        chunk = TranscriptSearchChunk(
            workspace_id=seed.ws_a,
            meeting_id=seed.mtg_a1,
            transcript_id=seed.tx_a1_v1,
            primary_segment_id=seed.seg_a1_v1_0,
            chunk_index=0,
            start_ms=0,
            end_ms=4000,
            content="We decided on cursor pagination.",
            content_hash="a" * 64,
            embedding_model="nomic-embed-text:latest",
            embedding_version="v1",
            embedding_dim=CONFIGURED_EMBEDDING_DIM,
            embedding=_unit_vec(1.0),
            embedding_stale=False,
        )
        db.add(chunk)
        db.commit()

    # Duplicate (transcript_id, embedding_version, chunk_index) rejected.
    with db_session_factory() as db:
        db.add(
            TranscriptSearchChunk(
                workspace_id=seed.ws_a,
                meeting_id=seed.mtg_a1,
                transcript_id=seed.tx_a1_v1,
                primary_segment_id=seed.seg_a1_v1_0,
                chunk_index=0,
                start_ms=0,
                end_ms=4000,
                content="Duplicate index row.",
                content_hash="b" * 64,
                embedding_model="nomic-embed-text:latest",
                embedding_version="v1",
                embedding_dim=CONFIGURED_EMBEDDING_DIM,
                embedding=_unit_vec(1.0),
                embedding_stale=False,
            )
        )
        with pytest.raises(IntegrityError):
            db.commit()
        db.rollback()

    # Fresh row (embedding_stale = false) without embedding rejected.
    with db_session_factory() as db:
        db.add(
            TranscriptSearchChunk(
                workspace_id=seed.ws_a,
                meeting_id=seed.mtg_a1,
                transcript_id=seed.tx_a1_v1,
                primary_segment_id=seed.seg_a1_v1_0,
                chunk_index=1,
                start_ms=0,
                end_ms=4000,
                content="Missing vector while fresh.",
                content_hash="c" * 64,
                embedding_model="nomic-embed-text:latest",
                embedding_version="v1",
                embedding_dim=CONFIGURED_EMBEDDING_DIM,
                embedding=None,
                embedding_stale=False,
            )
        )
        with pytest.raises(IntegrityError):
            db.commit()
        db.rollback()

    # Mismatched embedding_dim metadata rejected.
    with db_session_factory() as db:
        db.add(
            TranscriptSearchChunk(
                workspace_id=seed.ws_a,
                meeting_id=seed.mtg_a1,
                transcript_id=seed.tx_a1_v1,
                primary_segment_id=seed.seg_a1_v1_0,
                chunk_index=2,
                start_ms=0,
                end_ms=4000,
                content="Wrong metadata dim.",
                content_hash="d" * 64,
                embedding_model="nomic-embed-text:latest",
                embedding_version="v1",
                embedding_dim=CONFIGURED_EMBEDDING_DIM - 1,
                embedding=_unit_vec(1.0),
                embedding_stale=False,
            )
        )
        with pytest.raises(IntegrityError):
            db.commit()
        db.rollback()

    # Wrong pgvector literal dimension rejected by PostgreSQL.
    with db_session_factory() as db:
        db.add(
            TranscriptSearchChunk(
                workspace_id=seed.ws_a,
                meeting_id=seed.mtg_a1,
                transcript_id=seed.tx_a1_v1,
                primary_segment_id=seed.seg_a1_v1_0,
                chunk_index=3,
                start_ms=0,
                end_ms=4000,
                content="Wrong vector length.",
                content_hash="e" * 64,
                embedding_model="nomic-embed-text:latest",
                embedding_version="v1",
                embedding_dim=CONFIGURED_EMBEDDING_DIM,
                embedding=[1.0, 0.0, 0.0],
                embedding_stale=False,
            )
        )
        with pytest.raises((DataError, IntegrityError)):
            db.commit()
        db.rollback()


def test_cross_workspace_and_cross_transcript_provenance_rejected(
    db_session_factory: sessionmaker[Session],
    seed: _Seed,
) -> None:
    # 1. Cross-workspace meeting on chunk rejected.
    with db_session_factory() as db:
        db.add(
            TranscriptSearchChunk(
                workspace_id=seed.ws_a,
                meeting_id=seed.mtg_b1,  # WS B meeting!
                transcript_id=seed.tx_a1_v1,
                primary_segment_id=seed.seg_a1_v1_0,
                chunk_index=0,
                start_ms=0,
                end_ms=1000,
                content="Cross workspace meeting.",
                content_hash="1" * 64,
                embedding_model="nomic-embed-text:latest",
                embedding_version="v1",
                embedding_dim=CONFIGURED_EMBEDDING_DIM,
                embedding=_unit_vec(),
            )
        )
        with pytest.raises(IntegrityError):
            db.commit()
        db.rollback()

    # 2. Same workspace, WRONG meeting for transcript rejected.
    with db_session_factory() as db:
        db.add(
            TranscriptSearchChunk(
                workspace_id=seed.ws_a,
                meeting_id=seed.mtg_a2,  # Meeting A2, but tx_a1_v1 belongs to A1!
                transcript_id=seed.tx_a1_v1,
                primary_segment_id=seed.seg_a1_v1_0,
                chunk_index=0,
                start_ms=0,
                end_ms=1000,
                content="Wrong meeting for transcript.",
                content_hash="2" * 64,
                embedding_model="nomic-embed-text:latest",
                embedding_version="v1",
                embedding_dim=CONFIGURED_EMBEDDING_DIM,
                embedding=_unit_vec(),
            )
        )
        with pytest.raises(IntegrityError):
            db.commit()
        db.rollback()

    # 3. Invalid primary_segment_id from another transcript in SAME meeting rejected.
    with db_session_factory() as db:
        db.add(
            TranscriptSearchChunk(
                workspace_id=seed.ws_a,
                meeting_id=seed.mtg_a1,
                transcript_id=seed.tx_a1_v1,
                primary_segment_id=seed.seg_a1_v2_0,  # Belongs to tx_a1_v2!
                chunk_index=0,
                start_ms=0,
                end_ms=1000,
                content="Wrong transcript primary segment.",
                content_hash="3" * 64,
                embedding_model="nomic-embed-text:latest",
                embedding_version="v1",
                embedding_dim=CONFIGURED_EMBEDDING_DIM,
                embedding=_unit_vec(),
            )
        )
        with pytest.raises(IntegrityError):
            db.commit()
        db.rollback()

    # 4. Invalid primary_segment_id from another workspace rejected.
    with db_session_factory() as db:
        db.add(
            TranscriptSearchChunk(
                workspace_id=seed.ws_a,
                meeting_id=seed.mtg_a1,
                transcript_id=seed.tx_a1_v1,
                primary_segment_id=seed.seg_b1_v1_0,  # WS B segment!
                chunk_index=0,
                start_ms=0,
                end_ms=1000,
                content="Cross workspace primary segment.",
                content_hash="4" * 64,
                embedding_model="nomic-embed-text:latest",
                embedding_version="v1",
                embedding_dim=CONFIGURED_EMBEDDING_DIM,
                embedding=_unit_vec(),
            )
        )
        with pytest.raises(IntegrityError):
            db.commit()
        db.rollback()

    # Create valid chunk in tx_a1_v1 for search_chunk_segments tests.
    with db_session_factory() as db:
        chunk = TranscriptSearchChunk(
            workspace_id=seed.ws_a,
            meeting_id=seed.mtg_a1,
            transcript_id=seed.tx_a1_v1,
            primary_segment_id=seed.seg_a1_v1_0,
            chunk_index=0,
            start_ms=0,
            end_ms=8000,
            content="Valid chunk.",
            content_hash="5" * 64,
            embedding_model="nomic-embed-text:latest",
            embedding_version="v1",
            embedding_dim=CONFIGURED_EMBEDDING_DIM,
            embedding=_unit_vec(),
        )
        db.add(chunk)
        db.flush()
        db.add(
            SearchChunkSegment(
                chunk_id=chunk.id,
                transcript_id=seed.tx_a1_v1,
                segment_id=seed.seg_a1_v1_0,
                workspace_id=seed.ws_a,
                segment_order=0,
            )
        )
        db.commit()
        chunk_id = chunk.id

    # 5. Duplicate segment_order inside same chunk rejected.
    with db_session_factory() as db:
        db.add(
            SearchChunkSegment(
                chunk_id=chunk_id,
                transcript_id=seed.tx_a1_v1,
                segment_id=seed.seg_a1_v1_1,
                workspace_id=seed.ws_a,
                segment_order=0,  # Already used!
            )
        )
        with pytest.raises(IntegrityError):
            db.commit()
        db.rollback()

    # 6. Cross-transcript segment link (same meeting & workspace!) rejected.
    with db_session_factory() as db:
        db.add(
            SearchChunkSegment(
                chunk_id=chunk_id,
                transcript_id=seed.tx_a1_v1,
                segment_id=seed.seg_a1_v2_0,  # Belongs to tx_a1_v2!
                workspace_id=seed.ws_a,
                segment_order=1,
            )
        )
        with pytest.raises(IntegrityError):
            db.commit()
        db.rollback()

    # 7. Cross-meeting segment link (same workspace!) rejected.
    with db_session_factory() as db:
        db.add(
            SearchChunkSegment(
                chunk_id=chunk_id,
                transcript_id=seed.tx_a1_v1,
                segment_id=seed.seg_a2_v1_0,  # Belongs to meeting A2!
                workspace_id=seed.ws_a,
                segment_order=1,
            )
        )
        with pytest.raises(IntegrityError):
            db.commit()
        db.rollback()

    # 8. Cross-workspace segment link rejected.
    with db_session_factory() as db:
        db.add(
            SearchChunkSegment(
                chunk_id=chunk_id,
                transcript_id=seed.tx_b1_v1,
                segment_id=seed.seg_b1_v1_0,
                workspace_id=seed.ws_b,
                segment_order=1,
            )
        )
        with pytest.raises(IntegrityError):
            db.commit()
        db.rollback()


def test_fts_preserved_when_embedding_stale_and_vector_distance_works(
    db_session_factory: sessionmaker[Session],
    seed: _Seed,
) -> None:
    v_match = _unit_vec(1.0)
    v_other = [0.0] * CONFIGURED_EMBEDDING_DIM
    v_other[1] = 1.0

    with db_session_factory() as db:
        fresh_chunk = TranscriptSearchChunk(
            workspace_id=seed.ws_a,
            meeting_id=seed.mtg_a1,
            transcript_id=seed.tx_a1_v1,
            primary_segment_id=seed.seg_a1_v1_0,
            chunk_index=0,
            start_ms=0,
            end_ms=4000,
            content="We decided on cursor pagination for list endpoints.",
            content_hash="f" * 64,
            embedding_model="nomic-embed-text:latest",
            embedding_version="v1",
            embedding_dim=CONFIGURED_EMBEDDING_DIM,
            embedding=v_match,
            embedding_stale=False,
        )
        stale_chunk = TranscriptSearchChunk(
            workspace_id=seed.ws_a,
            meeting_id=seed.mtg_a1,
            transcript_id=seed.tx_a1_v1,
            primary_segment_id=seed.seg_a1_v1_1,
            chunk_index=1,
            start_ms=4000,
            end_ms=8000,
            content="Devon will audit the backup restore script by Friday.",
            content_hash="0" * 64,
            embedding_model="nomic-embed-text:latest",
            embedding_version="v1",
            embedding_dim=CONFIGURED_EMBEDDING_DIM,
            embedding=None,
            embedding_stale=True,
        )
        other_chunk = TranscriptSearchChunk(
            workspace_id=seed.ws_a,
            meeting_id=seed.mtg_a2,
            transcript_id=seed.tx_a2_v1,
            primary_segment_id=seed.seg_a2_v1_0,
            chunk_index=0,
            start_ms=0,
            end_ms=4000,
            content="Quarterly roadmap parking notes.",
            content_hash="9" * 64,
            embedding_model="nomic-embed-text:latest",
            embedding_version="v1",
            embedding_dim=CONFIGURED_EMBEDDING_DIM,
            embedding=v_other,
            embedding_stale=False,
        )
        db.add_all([fresh_chunk, stale_chunk, other_chunk])
        db.commit()

        # FTS finds the stale chunk whose embedding is NULL.
        fts_hits = (
            db.execute(
                text(
                    "SELECT id FROM transcript_search_chunks "
                    "WHERE workspace_id = :ws "
                    "AND search_vector @@ websearch_to_tsquery('english', :q)"
                ),
                {"ws": seed.ws_a, "q": "backup restore audit"},
            )
            .scalars()
            .all()
        )
        assert fts_hits == [stale_chunk.id]

        # Updating content updates generated search_vector automatically.
        stale_chunk.content = "Devon updated the disaster recovery runbook."
        db.commit()
        fts_old = (
            db.execute(
                text(
                    "SELECT id FROM transcript_search_chunks "
                    "WHERE workspace_id = :ws "
                    "AND search_vector @@ websearch_to_tsquery('english', 'backup')"
                ),
                {"ws": seed.ws_a},
            )
            .scalars()
            .all()
        )
        assert fts_old == []
        fts_new = (
            db.execute(
                text(
                    "SELECT id FROM transcript_search_chunks "
                    "WHERE workspace_id = :ws "
                    "AND search_vector @@ websearch_to_tsquery('english', 'disaster recovery')"
                ),
                {"ws": seed.ws_a},
            )
            .scalars()
            .all()
        )
        assert fts_new == [stale_chunk.id]

        # Vector cosine ordering excludes stale rows and ranks exact match first.
        vec_hits = (
            db.execute(
                select(TranscriptSearchChunk.id)
                .where(
                    TranscriptSearchChunk.workspace_id == seed.ws_a,
                    TranscriptSearchChunk.embedding_stale.is_(False),
                    TranscriptSearchChunk.embedding.is_not(None),
                )
                .order_by(TranscriptSearchChunk.embedding.cosine_distance(v_match))
            )
            .scalars()
            .all()
        )
        assert vec_hits == [fresh_chunk.id, other_chunk.id]


def test_index_state_uniqueness_checks_and_cascading_deletes(
    db_session_factory: sessionmaker[Session],
    seed: _Seed,
) -> None:
    with db_session_factory() as db:
        state = TranscriptIndexState(
            workspace_id=seed.ws_a,
            meeting_id=seed.mtg_a1,
            transcript_id=seed.tx_a1_v1,
            embedding_model="nomic-embed-text:latest",
            embedding_version="v1",
            status="indexed",
            content_digest="a" * 64,
            chunk_count=2,
        )
        chunk = TranscriptSearchChunk(
            workspace_id=seed.ws_a,
            meeting_id=seed.mtg_a1,
            transcript_id=seed.tx_a1_v1,
            primary_segment_id=seed.seg_a1_v1_0,
            chunk_index=0,
            start_ms=0,
            end_ms=8000,
            content="Chunk spanning two segments.",
            content_hash="7" * 64,
            embedding_model="nomic-embed-text:latest",
            embedding_version="v1",
            embedding_dim=CONFIGURED_EMBEDDING_DIM,
            embedding=_unit_vec(),
        )
        db.add_all([state, chunk])
        db.flush()
        db.add_all(
            [
                SearchChunkSegment(
                    chunk_id=chunk.id,
                    transcript_id=seed.tx_a1_v1,
                    segment_id=seed.seg_a1_v1_0,
                    workspace_id=seed.ws_a,
                    segment_order=0,
                ),
                SearchChunkSegment(
                    chunk_id=chunk.id,
                    transcript_id=seed.tx_a1_v1,
                    segment_id=seed.seg_a1_v1_1,
                    workspace_id=seed.ws_a,
                    segment_order=1,
                ),
            ]
        )
        db.commit()
        chunk_id = chunk.id

    # Duplicate (transcript_id, embedding_version) rejected.
    with db_session_factory() as db:
        db.add(
            TranscriptIndexState(
                workspace_id=seed.ws_a,
                meeting_id=seed.mtg_a1,
                transcript_id=seed.tx_a1_v1,
                embedding_model="nomic-embed-text:latest",
                embedding_version="v1",
                status="pending",
            )
        )
        with pytest.raises(IntegrityError):
            db.commit()
        db.rollback()

    # Cross-meeting transcript rejected on transcript_index_states.
    with db_session_factory() as db:
        db.add(
            TranscriptIndexState(
                workspace_id=seed.ws_a,
                meeting_id=seed.mtg_a2,
                transcript_id=seed.tx_a1_v1,
                embedding_model="nomic-embed-text:latest",
                embedding_version="v2",
                status="pending",
            )
        )
        with pytest.raises(IntegrityError):
            db.commit()
        db.rollback()

    # Cross-workspace meeting rejected on transcript_index_states.
    with db_session_factory() as db:
        db.add(
            TranscriptIndexState(
                workspace_id=seed.ws_a,
                meeting_id=seed.mtg_b1,
                transcript_id=seed.tx_a1_v1,
                embedding_model="nomic-embed-text:latest",
                embedding_version="v2",
                status="pending",
            )
        )
        with pytest.raises(IntegrityError):
            db.commit()
        db.rollback()

    # Invalid status and negative chunk_count rejected.
    with db_session_factory() as db:
        db.add(
            TranscriptIndexState(
                workspace_id=seed.ws_a,
                meeting_id=seed.mtg_a1,
                transcript_id=seed.tx_a1_v1,
                embedding_model="nomic-embed-text:latest",
                embedding_version="v2",
                status="bogus",
            )
        )
        with pytest.raises(IntegrityError):
            db.commit()
        db.rollback()

    with db_session_factory() as db:
        db.add(
            TranscriptIndexState(
                workspace_id=seed.ws_a,
                meeting_id=seed.mtg_a1,
                transcript_id=seed.tx_a1_v1,
                embedding_model="nomic-embed-text:latest",
                embedding_version="v2",
                status="pending",
                chunk_count=-1,
            )
        )
        with pytest.raises(IntegrityError):
            db.commit()
        db.rollback()

    # Deleting a non-primary segment removes only its mapping row, keeping the chunk.
    with db_session_factory() as db:
        seg1 = db.get(TranscriptSegment, seed.seg_a1_v1_1)
        assert seg1 is not None
        db.delete(seg1)
        db.commit()
        assert db.get(TranscriptSearchChunk, chunk_id) is not None
        remaining_links = (
            db.execute(
                select(SearchChunkSegment.segment_id).where(SearchChunkSegment.chunk_id == chunk_id)
            )
            .scalars()
            .all()
        )
        assert remaining_links == [seed.seg_a1_v1_0]

    # Deleting the meeting cascades to chunks, segment links, and index states.
    with db_session_factory() as db:
        mtg = db.get(Meeting, seed.mtg_a1)
        assert mtg is not None
        db.delete(mtg)
        db.commit()
        assert (
            db.execute(
                select(TranscriptSearchChunk).where(TranscriptSearchChunk.meeting_id == seed.mtg_a1)
            )
            .scalars()
            .all()
            == []
        )
        assert (
            db.execute(
                select(SearchChunkSegment).where(SearchChunkSegment.transcript_id == seed.tx_a1_v1)
            )
            .scalars()
            .all()
            == []
        )
        assert (
            db.execute(
                select(TranscriptIndexState).where(TranscriptIndexState.meeting_id == seed.mtg_a1)
            )
            .scalars()
            .all()
            == []
        )
