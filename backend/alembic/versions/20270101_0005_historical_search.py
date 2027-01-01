"""Add Phase 3B.2 historical search tables with transcript-level provenance FKs.

Revision ID: 20270101_0005
Revises: 20270101_0004
Create Date: 2027-01-01 21:00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from pgvector.sqlalchemy import Vector
from sqlalchemy.dialects import postgresql

from app.core.config import get_settings

revision: str = "20270101_0005"
down_revision: str | Sequence[str] | None = "20270101_0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    settings = get_settings()
    embed_dim = settings.ollama_embed_dim
    fts_config = settings.search_fts_config

    # Add additive composite unique keys enabling strict transcript/meeting provenance FKs.
    op.create_unique_constraint(
        "uq_transcripts_id_meeting_workspace",
        "transcripts",
        ["id", "meeting_id", "workspace_id"],
    )
    op.create_unique_constraint(
        "uq_segments_id_transcript_workspace",
        "transcript_segments",
        ["id", "transcript_id", "workspace_id"],
    )

    op.create_table(
        "transcript_search_chunks",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("workspace_id", sa.Uuid(), nullable=False),
        sa.Column("meeting_id", sa.Uuid(), nullable=False),
        sa.Column("transcript_id", sa.Uuid(), nullable=False),
        sa.Column("primary_segment_id", sa.Uuid(), nullable=False),
        sa.Column("chunk_index", sa.Integer(), nullable=False),
        sa.Column("start_ms", sa.Integer(), nullable=False),
        sa.Column("end_ms", sa.Integer(), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("content_hash", sa.String(length=64), nullable=False),
        sa.Column("embedding_model", sa.String(length=120), nullable=False),
        sa.Column("embedding_version", sa.String(length=64), nullable=False),
        sa.Column("embedding_dim", sa.Integer(), nullable=False),
        sa.Column("embedding", Vector(embed_dim), nullable=True),
        sa.Column(
            "search_vector",
            postgresql.TSVECTOR(),
            sa.Computed(
                f"to_tsvector('{fts_config}'::regconfig, coalesce(content, ''))",
                persisted=True,
            ),
            nullable=False,
        ),
        sa.Column(
            "embedding_stale",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("chunk_index >= 0", name="ck_search_chunks_index_nonneg"),
        sa.CheckConstraint("start_ms >= 0", name="ck_search_chunks_start_nonneg"),
        sa.CheckConstraint("end_ms >= start_ms", name="ck_search_chunks_end_ge_start"),
        sa.CheckConstraint("length(btrim(content)) > 0", name="ck_search_chunks_content_nonempty"),
        sa.CheckConstraint(
            "length(btrim(content_hash)) > 0", name="ck_search_chunks_hash_nonempty"
        ),
        sa.CheckConstraint(
            "length(btrim(embedding_model)) > 0",
            name="ck_search_chunks_model_nonempty",
        ),
        sa.CheckConstraint(
            "length(btrim(embedding_version)) > 0",
            name="ck_search_chunks_version_nonempty",
        ),
        sa.CheckConstraint(
            f"embedding_dim = {embed_dim}",
            name="ck_search_chunks_dim_matches_config",
        ),
        sa.CheckConstraint(
            "embedding_stale = true OR embedding IS NOT NULL",
            name="ck_search_chunks_fresh_has_embedding",
        ),
        sa.ForeignKeyConstraint(
            ["meeting_id", "workspace_id"],
            ["meetings.id", "meetings.workspace_id"],
            name="fk_search_chunks_meeting_workspace",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["primary_segment_id", "transcript_id", "workspace_id"],
            [
                "transcript_segments.id",
                "transcript_segments.transcript_id",
                "transcript_segments.workspace_id",
            ],
            name="fk_search_chunks_primary_segment_provenance",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["transcript_id", "meeting_id", "workspace_id"],
            ["transcripts.id", "transcripts.meeting_id", "transcripts.workspace_id"],
            name="fk_search_chunks_transcript_meeting_workspace",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(["workspace_id"], ["workspaces.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("id", "workspace_id", name="uq_search_chunks_id_workspace"),
        sa.UniqueConstraint(
            "id",
            "transcript_id",
            "workspace_id",
            name="uq_search_chunks_id_transcript_workspace",
        ),
        sa.UniqueConstraint(
            "transcript_id",
            "embedding_version",
            "chunk_index",
            name="uq_search_chunks_transcript_version_index",
        ),
    )
    op.create_index(
        "ix_search_chunks_ws_meeting_version",
        "transcript_search_chunks",
        ["workspace_id", "meeting_id", "embedding_version"],
    )
    op.create_index(
        "ix_search_chunks_transcript_version",
        "transcript_search_chunks",
        ["transcript_id", "embedding_version"],
    )
    op.create_index(
        "ix_search_chunks_primary_segment",
        "transcript_search_chunks",
        ["primary_segment_id"],
    )
    op.create_index(
        "ix_search_chunks_fts_gin",
        "transcript_search_chunks",
        ["search_vector"],
        postgresql_using="gin",
    )
    op.create_index(
        "ix_search_chunks_embedding_hnsw",
        "transcript_search_chunks",
        ["embedding"],
        postgresql_using="hnsw",
        postgresql_ops={"embedding": "vector_cosine_ops"},
        postgresql_with={"m": 16, "ef_construction": 64},
        postgresql_where=sa.text("embedding_stale = false AND embedding IS NOT NULL"),
    )

    op.create_table(
        "search_chunk_segments",
        sa.Column("chunk_id", sa.Uuid(), nullable=False),
        sa.Column("segment_id", sa.Uuid(), nullable=False),
        sa.Column("transcript_id", sa.Uuid(), nullable=False),
        sa.Column("workspace_id", sa.Uuid(), nullable=False),
        sa.Column("segment_order", sa.Integer(), nullable=False),
        sa.CheckConstraint("segment_order >= 0", name="ck_chunk_segments_order_nonneg"),
        sa.ForeignKeyConstraint(
            ["chunk_id", "transcript_id", "workspace_id"],
            [
                "transcript_search_chunks.id",
                "transcript_search_chunks.transcript_id",
                "transcript_search_chunks.workspace_id",
            ],
            name="fk_chunk_segments_chunk_provenance",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["segment_id", "transcript_id", "workspace_id"],
            [
                "transcript_segments.id",
                "transcript_segments.transcript_id",
                "transcript_segments.workspace_id",
            ],
            name="fk_chunk_segments_segment_provenance",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(["workspace_id"], ["workspaces.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("chunk_id", "segment_id"),
        sa.UniqueConstraint("chunk_id", "segment_order", name="uq_chunk_segments_chunk_order"),
    )
    op.create_index("ix_chunk_segments_segment_id", "search_chunk_segments", ["segment_id"])
    op.create_index(
        "ix_chunk_segments_transcript_segment",
        "search_chunk_segments",
        ["transcript_id", "segment_id"],
    )

    op.create_table(
        "transcript_index_states",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("workspace_id", sa.Uuid(), nullable=False),
        sa.Column("meeting_id", sa.Uuid(), nullable=False),
        sa.Column("transcript_id", sa.Uuid(), nullable=False),
        sa.Column("embedding_model", sa.String(length=120), nullable=False),
        sa.Column("embedding_version", sa.String(length=64), nullable=False),
        sa.Column(
            "status",
            sa.String(length=32),
            server_default=sa.text("'pending'"),
            nullable=False,
        ),
        sa.Column("content_digest", sa.String(length=64), nullable=True),
        sa.Column(
            "chunk_count",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column("last_indexed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error_code", sa.String(length=64), nullable=True),
        sa.Column("last_error_detail", sa.String(length=500), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'indexing', 'indexed', 'stale', 'failed')",
            name="ck_index_states_status_valid",
        ),
        sa.CheckConstraint("chunk_count >= 0", name="ck_index_states_chunk_count_nonneg"),
        sa.CheckConstraint(
            "length(btrim(embedding_model)) > 0",
            name="ck_index_states_model_nonempty",
        ),
        sa.CheckConstraint(
            "length(btrim(embedding_version)) > 0",
            name="ck_index_states_version_nonempty",
        ),
        sa.ForeignKeyConstraint(
            ["meeting_id", "workspace_id"],
            ["meetings.id", "meetings.workspace_id"],
            name="fk_index_states_meeting_workspace",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["transcript_id", "meeting_id", "workspace_id"],
            ["transcripts.id", "transcripts.meeting_id", "transcripts.workspace_id"],
            name="fk_index_states_transcript_meeting_workspace",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(["workspace_id"], ["workspaces.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "transcript_id",
            "embedding_version",
            name="uq_index_states_transcript_version",
        ),
    )
    op.create_index(
        "ix_index_states_ws_version_status",
        "transcript_index_states",
        ["workspace_id", "embedding_version", "status"],
    )
    op.create_index(
        "ix_index_states_meeting_id",
        "transcript_index_states",
        ["meeting_id"],
    )


def downgrade() -> None:
    op.drop_index("ix_index_states_meeting_id", table_name="transcript_index_states")
    op.drop_index("ix_index_states_ws_version_status", table_name="transcript_index_states")
    op.drop_table("transcript_index_states")

    op.drop_index("ix_chunk_segments_transcript_segment", table_name="search_chunk_segments")
    op.drop_index("ix_chunk_segments_segment_id", table_name="search_chunk_segments")
    op.drop_table("search_chunk_segments")

    op.drop_index("ix_search_chunks_embedding_hnsw", table_name="transcript_search_chunks")
    op.drop_index("ix_search_chunks_fts_gin", table_name="transcript_search_chunks")
    op.drop_index("ix_search_chunks_primary_segment", table_name="transcript_search_chunks")
    op.drop_index("ix_search_chunks_transcript_version", table_name="transcript_search_chunks")
    op.drop_index("ix_search_chunks_ws_meeting_version", table_name="transcript_search_chunks")
    op.drop_table("transcript_search_chunks")

    op.drop_constraint(
        "uq_segments_id_transcript_workspace",
        "transcript_segments",
        type_="unique",
    )
    op.drop_constraint(
        "uq_transcripts_id_meeting_workspace",
        "transcripts",
        type_="unique",
    )
