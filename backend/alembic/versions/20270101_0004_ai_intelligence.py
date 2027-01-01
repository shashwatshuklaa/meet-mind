"""Add Phase 3A AI meeting intelligence tables with exclusive-arc relational FKs.

Revision ID: 20270101_0004
Revises: 20270101_0003
Create Date: 2027-01-01 19:00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "20270101_0004"
down_revision: str | Sequence[str] | None = "20270101_0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "extraction_runs",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("workspace_id", sa.Uuid(), nullable=False),
        sa.Column("meeting_id", sa.Uuid(), nullable=False),
        sa.Column("transcript_id", sa.Uuid(), nullable=False),
        sa.Column("run_number", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("model_name", sa.String(length=120), nullable=False),
        sa.Column("prompt_version", sa.String(length=64), nullable=False),
        sa.Column("chunk_count", sa.Integer(), nullable=False),
        sa.Column("completed_chunks", sa.Integer(), nullable=False),
        sa.Column("failed_chunks", sa.Integer(), nullable=False),
        sa.Column("transcript_flags", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("latency_ms", sa.Integer(), nullable=True),
        sa.Column("peak_rss_mib", sa.Float(), nullable=True),
        sa.Column("metadata_json", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("error_detail", sa.String(length=1000), nullable=True),
        sa.Column("created_by", sa.Uuid(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("run_number >= 1", name="ck_extraction_runs_number_positive"),
        sa.CheckConstraint(
            "status IN ('running', 'completed', 'partial_completed', 'failed')",
            name="ck_extraction_runs_status_valid",
        ),
        sa.CheckConstraint("chunk_count >= 0", name="ck_extraction_runs_chunk_count_nonneg"),
        sa.CheckConstraint("completed_chunks >= 0", name="ck_extraction_runs_completed_nonneg"),
        sa.CheckConstraint("failed_chunks >= 0", name="ck_extraction_runs_failed_nonneg"),
        sa.ForeignKeyConstraint(["created_by"], ["users.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(
            ["meeting_id", "workspace_id"],
            ["meetings.id", "meetings.workspace_id"],
            name="fk_extraction_runs_meeting_workspace",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["transcript_id", "workspace_id"],
            ["transcripts.id", "transcripts.workspace_id"],
            name="fk_extraction_runs_transcript_workspace",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(["workspace_id"], ["workspaces.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("id", "workspace_id", name="uq_extraction_runs_id_workspace"),
        sa.UniqueConstraint("meeting_id", "run_number", name="uq_extraction_runs_meeting_number"),
    )
    op.create_index(
        "ix_extraction_runs_meeting_created",
        "extraction_runs",
        ["meeting_id", "created_at"],
    )

    op.create_table(
        "meeting_summaries",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("workspace_id", sa.Uuid(), nullable=False),
        sa.Column("meeting_id", sa.Uuid(), nullable=False),
        sa.Column("extraction_run_id", sa.Uuid(), nullable=False),
        sa.Column("overview", sa.Text(), nullable=False),
        sa.Column("original_overview", sa.Text(), nullable=False),
        sa.Column("discussion_topics", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("key_takeaways", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("unresolved_questions", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("key_outcomes", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("verification_status", sa.String(length=32), nullable=False),
        sa.Column("verification_flags", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("verification_reasons", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("review_status", sa.String(length=32), nullable=False),
        sa.Column("human_edited", sa.Boolean(), nullable=False),
        sa.Column("edited_by", sa.Uuid(), nullable=True),
        sa.Column("reviewed_by", sa.Uuid(), nullable=True),
        sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True),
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
            "verification_status IN ('verified', 'needs_review', 'rejected')",
            name="ck_meeting_summaries_ver_status",
        ),
        sa.CheckConstraint(
            "review_status IN ('draft', 'approved', 'rejected')",
            name="ck_meeting_summaries_rev_status",
        ),
        sa.ForeignKeyConstraint(["edited_by"], ["users.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(
            ["extraction_run_id", "workspace_id"],
            ["extraction_runs.id", "extraction_runs.workspace_id"],
            name="fk_meeting_summaries_run_workspace",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["meeting_id", "workspace_id"],
            ["meetings.id", "meetings.workspace_id"],
            name="fk_meeting_summaries_meeting_workspace",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(["reviewed_by"], ["users.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["workspace_id"], ["workspaces.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("extraction_run_id", name="uq_meeting_summaries_run"),
        sa.UniqueConstraint("id", "workspace_id", name="uq_meeting_summaries_id_workspace"),
    )

    op.create_table(
        "decisions",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("workspace_id", sa.Uuid(), nullable=False),
        sa.Column("meeting_id", sa.Uuid(), nullable=False),
        sa.Column("extraction_run_id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.String(length=32), nullable=False),
        sa.Column("statement", sa.Text(), nullable=False),
        sa.Column("original_statement", sa.Text(), nullable=False),
        sa.Column("context", sa.Text(), nullable=True),
        sa.Column("speaker_label", sa.String(length=120), nullable=True),
        sa.Column("model_confidence", sa.String(length=16), nullable=False),
        sa.Column("verification_status", sa.String(length=32), nullable=False),
        sa.Column("verification_flags", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("verification_reasons", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("review_status", sa.String(length=32), nullable=False),
        sa.Column("human_edited", sa.Boolean(), nullable=False),
        sa.Column("edited_by", sa.Uuid(), nullable=True),
        sa.Column("reviewed_by", sa.Uuid(), nullable=True),
        sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True),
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
        sa.CheckConstraint("kind IN ('confirmed', 'proposed')", name="ck_decisions_kind_valid"),
        sa.CheckConstraint(
            "model_confidence IN ('high', 'medium', 'low')",
            name="ck_decisions_confidence_valid",
        ),
        sa.CheckConstraint(
            "verification_status IN ('verified', 'needs_review', 'rejected')",
            name="ck_decisions_ver_status",
        ),
        sa.CheckConstraint(
            "review_status IN ('draft', 'approved', 'rejected')",
            name="ck_decisions_rev_status",
        ),
        sa.ForeignKeyConstraint(["edited_by"], ["users.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(
            ["extraction_run_id", "workspace_id"],
            ["extraction_runs.id", "extraction_runs.workspace_id"],
            name="fk_decisions_run_workspace",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["meeting_id", "workspace_id"],
            ["meetings.id", "meetings.workspace_id"],
            name="fk_decisions_meeting_workspace",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(["reviewed_by"], ["users.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["workspace_id"], ["workspaces.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("id", "workspace_id", name="uq_decisions_id_workspace"),
    )
    op.create_index("ix_decisions_meeting_run", "decisions", ["meeting_id", "extraction_run_id"])

    op.create_table(
        "action_items",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("workspace_id", sa.Uuid(), nullable=False),
        sa.Column("meeting_id", sa.Uuid(), nullable=False),
        sa.Column("extraction_run_id", sa.Uuid(), nullable=False),
        sa.Column("task", sa.Text(), nullable=False),
        sa.Column("original_task", sa.Text(), nullable=False),
        sa.Column("owner_raw", sa.String(length=120), nullable=True),
        sa.Column("owner_participant_id", sa.Uuid(), nullable=True),
        sa.Column("deadline_raw", sa.String(length=120), nullable=True),
        sa.Column("assignment_status", sa.String(length=32), nullable=False),
        sa.Column("speaker_label", sa.String(length=120), nullable=True),
        sa.Column("model_confidence", sa.String(length=16), nullable=False),
        sa.Column("verification_status", sa.String(length=32), nullable=False),
        sa.Column("verification_flags", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("verification_reasons", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("review_status", sa.String(length=32), nullable=False),
        sa.Column("human_edited", sa.Boolean(), nullable=False),
        sa.Column("executable", sa.Boolean(), nullable=False),
        sa.Column("edited_by", sa.Uuid(), nullable=True),
        sa.Column("reviewed_by", sa.Uuid(), nullable=True),
        sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True),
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
            "assignment_status IN ('assigned', 'unassigned')",
            name="ck_action_items_assignment_valid",
        ),
        sa.CheckConstraint(
            "model_confidence IN ('high', 'medium', 'low')",
            name="ck_action_items_confidence_valid",
        ),
        sa.CheckConstraint(
            "verification_status IN ('verified', 'needs_review', 'rejected')",
            name="ck_action_items_ver_status",
        ),
        sa.CheckConstraint(
            "review_status IN ('draft', 'approved', 'rejected')",
            name="ck_action_items_rev_status",
        ),
        sa.CheckConstraint("executable = false", name="ck_action_items_non_executable"),
        sa.ForeignKeyConstraint(["edited_by"], ["users.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(
            ["extraction_run_id", "workspace_id"],
            ["extraction_runs.id", "extraction_runs.workspace_id"],
            name="fk_action_items_run_workspace",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["meeting_id", "workspace_id"],
            ["meetings.id", "meetings.workspace_id"],
            name="fk_action_items_meeting_workspace",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(["owner_participant_id"], ["participants.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["reviewed_by"], ["users.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["workspace_id"], ["workspaces.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("id", "workspace_id", name="uq_action_items_id_workspace"),
    )
    op.create_index(
        "ix_action_items_meeting_run", "action_items", ["meeting_id", "extraction_run_id"]
    )

    op.create_table(
        "evidence_references",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("workspace_id", sa.Uuid(), nullable=False),
        sa.Column("summary_id", sa.Uuid(), nullable=True),
        sa.Column("decision_id", sa.Uuid(), nullable=True),
        sa.Column("action_item_id", sa.Uuid(), nullable=True),
        sa.Column("segment_id", sa.Uuid(), nullable=False),
        sa.Column("turn_index", sa.Integer(), nullable=False),
        sa.Column("quote_snapshot", sa.Text(), nullable=False),
        sa.Column("speaker_label_snapshot", sa.String(length=120), nullable=True),
        sa.Column("start_ms", sa.Integer(), nullable=False),
        sa.Column("end_ms", sa.Integer(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "num_nonnulls(summary_id, decision_id, action_item_id) = 1",
            name="ck_evidence_exclusive_arc",
        ),
        sa.CheckConstraint("turn_index >= 0", name="ck_evidence_turn_nonneg"),
        sa.CheckConstraint("start_ms >= 0", name="ck_evidence_start_nonneg"),
        sa.CheckConstraint("end_ms >= start_ms", name="ck_evidence_end_ge_start"),
        sa.ForeignKeyConstraint(
            ["action_item_id", "workspace_id"],
            ["action_items.id", "action_items.workspace_id"],
            name="fk_evidence_action_workspace",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["decision_id", "workspace_id"],
            ["decisions.id", "decisions.workspace_id"],
            name="fk_evidence_decision_workspace",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["segment_id", "workspace_id"],
            ["transcript_segments.id", "transcript_segments.workspace_id"],
            name="fk_evidence_segment_workspace",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["summary_id", "workspace_id"],
            ["meeting_summaries.id", "meeting_summaries.workspace_id"],
            name="fk_evidence_summary_workspace",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(["workspace_id"], ["workspaces.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_evidence_summary_id", "evidence_references", ["summary_id"])
    op.create_index("ix_evidence_decision_id", "evidence_references", ["decision_id"])
    op.create_index("ix_evidence_action_item_id", "evidence_references", ["action_item_id"])
    op.create_index("ix_evidence_segment_id", "evidence_references", ["segment_id"])

    op.create_table(
        "review_records",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("workspace_id", sa.Uuid(), nullable=False),
        sa.Column("meeting_id", sa.Uuid(), nullable=False),
        sa.Column("summary_id", sa.Uuid(), nullable=True),
        sa.Column("decision_id", sa.Uuid(), nullable=True),
        sa.Column("action_item_id", sa.Uuid(), nullable=True),
        sa.Column("action", sa.String(length=32), nullable=False),
        sa.Column("actor_id", sa.Uuid(), nullable=True),
        sa.Column("previous_state", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("new_state", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("note", sa.String(length=1000), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "num_nonnulls(summary_id, decision_id, action_item_id) = 1",
            name="ck_review_exclusive_arc",
        ),
        sa.CheckConstraint(
            "action IN ('approve', 'reject', 'edit', 'reopen')",
            name="ck_review_action_valid",
        ),
        sa.ForeignKeyConstraint(
            ["action_item_id", "workspace_id"],
            ["action_items.id", "action_items.workspace_id"],
            name="fk_review_action_workspace",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(["actor_id"], ["users.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(
            ["decision_id", "workspace_id"],
            ["decisions.id", "decisions.workspace_id"],
            name="fk_review_decision_workspace",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["meeting_id", "workspace_id"],
            ["meetings.id", "meetings.workspace_id"],
            name="fk_review_records_meeting_workspace",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["summary_id", "workspace_id"],
            ["meeting_summaries.id", "meeting_summaries.workspace_id"],
            name="fk_review_summary_workspace",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(["workspace_id"], ["workspaces.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_review_records_meeting_created", "review_records", ["meeting_id", "created_at"]
    )


def downgrade() -> None:
    op.drop_index("ix_review_records_meeting_created", table_name="review_records")
    op.drop_table("review_records")

    op.drop_index("ix_evidence_segment_id", table_name="evidence_references")
    op.drop_index("ix_evidence_action_item_id", table_name="evidence_references")
    op.drop_index("ix_evidence_decision_id", table_name="evidence_references")
    op.drop_index("ix_evidence_summary_id", table_name="evidence_references")
    op.drop_table("evidence_references")

    op.drop_index("ix_action_items_meeting_run", table_name="action_items")
    op.drop_table("action_items")

    op.drop_index("ix_decisions_meeting_run", table_name="decisions")
    op.drop_table("decisions")

    op.drop_table("meeting_summaries")

    op.drop_index("ix_extraction_runs_meeting_created", table_name="extraction_runs")
    op.drop_table("extraction_runs")
