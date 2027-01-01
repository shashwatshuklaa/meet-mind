"""Add transcripts, transcript segments, speakers, speaker assignments, and audio asset metadata.

Revision ID: 20270101_0003
Revises: 20270101_0002
Create Date: 2027-01-01 16:00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "20270101_0003"
down_revision: str | Sequence[str] | None = "20270101_0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("audio_assets", sa.Column("source_asset_id", sa.Uuid(), nullable=True))
    op.add_column(
        "audio_assets",
        sa.Column("metadata_json", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )
    op.create_foreign_key(
        "fk_audio_assets_source_asset",
        "audio_assets",
        "audio_assets",
        ["source_asset_id"],
        ["id"],
        ondelete="SET NULL",
    )

    op.create_table(
        "speakers",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("workspace_id", sa.Uuid(), nullable=False),
        sa.Column("meeting_id", sa.Uuid(), nullable=False),
        sa.Column("participant_id", sa.Uuid(), nullable=True),
        sa.Column("label", sa.String(length=120), nullable=False),
        sa.Column("color_token", sa.String(length=32), nullable=True),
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
        sa.CheckConstraint("length(btrim(label)) > 0", name="ck_speakers_label_nonempty"),
        sa.ForeignKeyConstraint(
            ["meeting_id", "workspace_id"],
            ["meetings.id", "meetings.workspace_id"],
            name="fk_speakers_meeting_workspace",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(["participant_id"], ["participants.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["workspace_id"], ["workspaces.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("id", "workspace_id", name="uq_speakers_id_workspace"),
        sa.UniqueConstraint("meeting_id", "label", name="uq_speakers_meeting_label"),
    )
    op.create_index("ix_speakers_meeting_id", "speakers", ["meeting_id"])

    op.create_table(
        "transcripts",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("workspace_id", sa.Uuid(), nullable=False),
        sa.Column("meeting_id", sa.Uuid(), nullable=False),
        sa.Column("audio_asset_id", sa.Uuid(), nullable=True),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("source", sa.String(length=32), nullable=False),
        sa.Column("language", sa.String(length=16), nullable=False),
        sa.Column("model_version", sa.String(length=120), nullable=True),
        sa.Column("duration_seconds", sa.Float(), nullable=True),
        sa.Column("is_active", sa.Boolean(), nullable=False),
        sa.Column("metadata_json", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("created_by", sa.Uuid(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("version >= 1", name="ck_transcripts_version_positive"),
        sa.CheckConstraint(
            "source IN ('tinyasr', 'user_edited')",
            name="ck_transcripts_source_valid",
        ),
        sa.CheckConstraint(
            "duration_seconds IS NULL OR duration_seconds >= 0",
            name="ck_transcripts_duration_nonneg",
        ),
        sa.ForeignKeyConstraint(["audio_asset_id"], ["audio_assets.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["created_by"], ["users.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(
            ["meeting_id", "workspace_id"],
            ["meetings.id", "meetings.workspace_id"],
            name="fk_transcripts_meeting_workspace",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(["workspace_id"], ["workspaces.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("id", "workspace_id", name="uq_transcripts_id_workspace"),
        sa.UniqueConstraint("meeting_id", "version", name="uq_transcripts_meeting_version"),
    )
    op.create_index(
        "uq_transcripts_meeting_active",
        "transcripts",
        ["meeting_id"],
        unique=True,
        postgresql_where=sa.text("is_active = true"),
    )
    op.create_index("ix_transcripts_meeting_audio", "transcripts", ["meeting_id", "audio_asset_id"])

    op.create_table(
        "transcript_segments",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("workspace_id", sa.Uuid(), nullable=False),
        sa.Column("transcript_id", sa.Uuid(), nullable=False),
        sa.Column("segment_index", sa.Integer(), nullable=False),
        sa.Column("start_ms", sa.Integer(), nullable=False),
        sa.Column("end_ms", sa.Integer(), nullable=False),
        sa.Column("raw_text", sa.Text(), nullable=False),
        sa.Column("display_text", sa.Text(), nullable=False),
        sa.Column("channel", sa.Integer(), nullable=True),
        sa.Column("is_overlap", sa.Boolean(), nullable=False),
        sa.Column("words_json", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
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
        sa.CheckConstraint("segment_index >= 0", name="ck_segments_index_nonneg"),
        sa.CheckConstraint("start_ms >= 0", name="ck_segments_start_nonneg"),
        sa.CheckConstraint("end_ms >= start_ms", name="ck_segments_end_ge_start"),
        sa.CheckConstraint("channel IS NULL OR channel >= 0", name="ck_segments_channel_nonneg"),
        sa.ForeignKeyConstraint(
            ["transcript_id", "workspace_id"],
            ["transcripts.id", "transcripts.workspace_id"],
            name="fk_transcript_segments_transcript_workspace",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(["workspace_id"], ["workspaces.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("id", "workspace_id", name="uq_segments_id_workspace"),
        sa.UniqueConstraint("transcript_id", "segment_index", name="uq_segments_transcript_index"),
    )
    op.create_index(
        "ix_transcript_segments_transcript_start",
        "transcript_segments",
        ["transcript_id", "start_ms"],
    )

    op.create_table(
        "speaker_assignments",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("workspace_id", sa.Uuid(), nullable=False),
        sa.Column("segment_id", sa.Uuid(), nullable=False),
        sa.Column("speaker_id", sa.Uuid(), nullable=True),
        sa.Column("source", sa.String(length=32), nullable=False),
        sa.Column("assigned_by", sa.Uuid(), nullable=True),
        sa.Column(
            "assigned_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "source IN ('auto_channel', 'manual')",
            name="ck_speaker_assignments_source_valid",
        ),
        sa.ForeignKeyConstraint(["assigned_by"], ["users.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(
            ["segment_id", "workspace_id"],
            ["transcript_segments.id", "transcript_segments.workspace_id"],
            name="fk_speaker_assignments_segment_workspace",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(["speaker_id"], ["speakers.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["workspace_id"], ["workspaces.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("segment_id", name="uq_speaker_assignments_segment"),
    )
    op.create_index("ix_speaker_assignments_speaker_id", "speaker_assignments", ["speaker_id"])


def downgrade() -> None:
    op.drop_index("ix_speaker_assignments_speaker_id", table_name="speaker_assignments")
    op.drop_table("speaker_assignments")

    op.drop_index("ix_transcript_segments_transcript_start", table_name="transcript_segments")
    op.drop_table("transcript_segments")

    op.drop_index("ix_transcripts_meeting_audio", table_name="transcripts")
    op.drop_index("uq_transcripts_meeting_active", table_name="transcripts")
    op.drop_table("transcripts")

    op.drop_index("ix_speakers_meeting_id", table_name="speakers")
    op.drop_table("speakers")

    op.drop_constraint("fk_audio_assets_source_asset", "audio_assets", type_="foreignkey")
    op.drop_column("audio_assets", "metadata_json")
    op.drop_column("audio_assets", "source_asset_id")
