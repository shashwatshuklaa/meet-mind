"""Add manual_retry_count to processing_jobs for explicit manual-retry caps.

Revision ID: 20270102_0006
Revises: 20270101_0005
Create Date: 2027-01-02 00:05:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "20270102_0006"
down_revision: str | Sequence[str] | None = "20270101_0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "processing_jobs",
        sa.Column(
            "manual_retry_count",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
    )
    op.create_check_constraint(
        "ck_processing_jobs_manual_retry_nonneg",
        "processing_jobs",
        "manual_retry_count >= 0",
    )


def downgrade() -> None:
    op.drop_constraint(
        "ck_processing_jobs_manual_retry_nonneg",
        "processing_jobs",
        type_="check",
    )
    op.drop_column("processing_jobs", "manual_retry_count")
