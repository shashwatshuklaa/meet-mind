from __future__ import annotations

import uuid
from datetime import datetime
from typing import Literal

from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Computed,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import TSVECTOR
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.config import get_settings
from app.db.base import Base

IndexStatus = Literal["pending", "indexing", "indexed", "stale", "failed"]

_settings = get_settings()
CONFIGURED_EMBEDDING_DIM: int = _settings.ollama_embed_dim
CONFIGURED_FTS_CONFIG: str = _settings.search_fts_config


class TranscriptSearchChunk(Base):
    """Searchable grouped-turn transcript chunk with FTS vector and pgvector embedding.

    Derived from editable ``transcript_segments.display_text`` while preserving
    immutable ``raw_text`` provenance on the source segment rows.
    """

    __tablename__ = "transcript_search_chunks"
    __table_args__ = (
        ForeignKeyConstraint(
            ["meeting_id", "workspace_id"],
            ["meetings.id", "meetings.workspace_id"],
            name="fk_search_chunks_meeting_workspace",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["transcript_id", "meeting_id", "workspace_id"],
            ["transcripts.id", "transcripts.meeting_id", "transcripts.workspace_id"],
            name="fk_search_chunks_transcript_meeting_workspace",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["primary_segment_id", "transcript_id", "workspace_id"],
            [
                "transcript_segments.id",
                "transcript_segments.transcript_id",
                "transcript_segments.workspace_id",
            ],
            name="fk_search_chunks_primary_segment_provenance",
            ondelete="CASCADE",
        ),
        UniqueConstraint("id", "workspace_id", name="uq_search_chunks_id_workspace"),
        UniqueConstraint(
            "id",
            "transcript_id",
            "workspace_id",
            name="uq_search_chunks_id_transcript_workspace",
        ),
        UniqueConstraint(
            "transcript_id",
            "embedding_version",
            "chunk_index",
            name="uq_search_chunks_transcript_version_index",
        ),
        CheckConstraint("chunk_index >= 0", name="ck_search_chunks_index_nonneg"),
        CheckConstraint("start_ms >= 0", name="ck_search_chunks_start_nonneg"),
        CheckConstraint("end_ms >= start_ms", name="ck_search_chunks_end_ge_start"),
        CheckConstraint("length(btrim(content)) > 0", name="ck_search_chunks_content_nonempty"),
        CheckConstraint("length(btrim(content_hash)) > 0", name="ck_search_chunks_hash_nonempty"),
        CheckConstraint(
            "length(btrim(embedding_model)) > 0",
            name="ck_search_chunks_model_nonempty",
        ),
        CheckConstraint(
            "length(btrim(embedding_version)) > 0",
            name="ck_search_chunks_version_nonempty",
        ),
        CheckConstraint(
            f"embedding_dim = {CONFIGURED_EMBEDDING_DIM}",
            name="ck_search_chunks_dim_matches_config",
        ),
        CheckConstraint(
            "embedding_stale = true OR embedding IS NOT NULL",
            name="ck_search_chunks_fresh_has_embedding",
        ),
        Index(
            "ix_search_chunks_ws_meeting_version",
            "workspace_id",
            "meeting_id",
            "embedding_version",
        ),
        Index(
            "ix_search_chunks_transcript_version",
            "transcript_id",
            "embedding_version",
        ),
        Index("ix_search_chunks_primary_segment", "primary_segment_id"),
        Index(
            "ix_search_chunks_fts_gin",
            "search_vector",
            postgresql_using="gin",
        ),
        Index(
            "ix_search_chunks_embedding_hnsw",
            "embedding",
            postgresql_using="hnsw",
            postgresql_ops={"embedding": "vector_cosine_ops"},
            postgresql_with={"m": 16, "ef_construction": 64},
            postgresql_where=text("embedding_stale = false AND embedding IS NOT NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    meeting_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    transcript_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    primary_segment_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    chunk_index: Mapped[int] = mapped_column(Integer, nullable=False)
    start_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    end_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    embedding_model: Mapped[str] = mapped_column(String(120), nullable=False)
    embedding_version: Mapped[str] = mapped_column(String(64), nullable=False)
    embedding_dim: Mapped[int] = mapped_column(
        Integer, nullable=False, default=CONFIGURED_EMBEDDING_DIM
    )
    embedding: Mapped[list[float] | None] = mapped_column(
        Vector(CONFIGURED_EMBEDDING_DIM), nullable=True
    )
    search_vector: Mapped[str] = mapped_column(
        TSVECTOR,
        Computed(
            f"to_tsvector('{CONFIGURED_FTS_CONFIG}'::regconfig, coalesce(content, ''))",
            persisted=True,
        ),
        nullable=False,
    )
    embedding_stale: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )

    segment_links: Mapped[list[SearchChunkSegment]] = relationship(
        back_populates="chunk",
        cascade="all, delete-orphan",
        order_by="SearchChunkSegment.segment_order",
    )


class SearchChunkSegment(Base):
    """Provenance link mapping each search chunk to its source transcript segments."""

    __tablename__ = "search_chunk_segments"
    __table_args__ = (
        ForeignKeyConstraint(
            ["chunk_id", "transcript_id", "workspace_id"],
            [
                "transcript_search_chunks.id",
                "transcript_search_chunks.transcript_id",
                "transcript_search_chunks.workspace_id",
            ],
            name="fk_chunk_segments_chunk_provenance",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["segment_id", "transcript_id", "workspace_id"],
            [
                "transcript_segments.id",
                "transcript_segments.transcript_id",
                "transcript_segments.workspace_id",
            ],
            name="fk_chunk_segments_segment_provenance",
            ondelete="CASCADE",
        ),
        UniqueConstraint("chunk_id", "segment_order", name="uq_chunk_segments_chunk_order"),
        CheckConstraint("segment_order >= 0", name="ck_chunk_segments_order_nonneg"),
        Index("ix_chunk_segments_segment_id", "segment_id"),
        Index("ix_chunk_segments_transcript_segment", "transcript_id", "segment_id"),
    )

    chunk_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    segment_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    transcript_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    segment_order: Mapped[int] = mapped_column(Integer, nullable=False)

    chunk: Mapped[TranscriptSearchChunk] = relationship(back_populates="segment_links")


class TranscriptIndexState(Base):
    """Tracks search indexing lifecycle per transcript and embedding version."""

    __tablename__ = "transcript_index_states"
    __table_args__ = (
        ForeignKeyConstraint(
            ["meeting_id", "workspace_id"],
            ["meetings.id", "meetings.workspace_id"],
            name="fk_index_states_meeting_workspace",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["transcript_id", "meeting_id", "workspace_id"],
            ["transcripts.id", "transcripts.meeting_id", "transcripts.workspace_id"],
            name="fk_index_states_transcript_meeting_workspace",
            ondelete="CASCADE",
        ),
        UniqueConstraint(
            "transcript_id",
            "embedding_version",
            name="uq_index_states_transcript_version",
        ),
        CheckConstraint(
            "status IN ('pending', 'indexing', 'indexed', 'stale', 'failed')",
            name="ck_index_states_status_valid",
        ),
        CheckConstraint("chunk_count >= 0", name="ck_index_states_chunk_count_nonneg"),
        CheckConstraint(
            "length(btrim(embedding_model)) > 0",
            name="ck_index_states_model_nonempty",
        ),
        CheckConstraint(
            "length(btrim(embedding_version)) > 0",
            name="ck_index_states_version_nonempty",
        ),
        Index(
            "ix_index_states_ws_version_status",
            "workspace_id",
            "embedding_version",
            "status",
        ),
        Index("ix_index_states_meeting_id", "meeting_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    meeting_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    transcript_id: Mapped[uuid.UUID] = mapped_column(nullable=False)
    embedding_model: Mapped[str] = mapped_column(String(120), nullable=False)
    embedding_version: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="pending", server_default=text("'pending'")
    )
    content_digest: Mapped[str | None] = mapped_column(String(64), nullable=True)
    chunk_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    last_indexed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    last_error_detail: Mapped[str | None] = mapped_column(String(500), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )
