"""0013 webhook inbox diagnostics: what happened to each delivery?

Additive only. Existing rows keep working: every new column has a default, so
pre-migration deliveries read back as empty diagnostics ("processed, no
details recorded") instead of failing.

Revision ID: 0013_webhook_diag
Revises: 0012_multi_agent
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0013_webhook_diag"
down_revision = "0012_multi_agent"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "webhook_deliveries",
        sa.Column("event_action", sa.String(64), nullable=False, server_default=""),
    )
    op.add_column(
        "webhook_deliveries",
        sa.Column("repository", sa.String(255), nullable=False, server_default=""),
    )
    op.add_column(
        "webhook_deliveries",
        sa.Column("run_id", sa.String(128), nullable=False, server_default=""),
    )
    op.add_column(
        "webhook_deliveries",
        sa.Column("commit_sha", sa.String(128), nullable=False, server_default=""),
    )
    op.add_column(
        "webhook_deliveries",
        sa.Column("branch", sa.String(255), nullable=False, server_default=""),
    )
    op.add_column(
        "webhook_deliveries",
        sa.Column("conclusion", sa.String(64), nullable=False, server_default=""),
    )
    op.add_column(
        "webhook_deliveries",
        sa.Column("outcome", sa.String(32), nullable=False, server_default=""),
    )
    op.add_column(
        "webhook_deliveries",
        sa.Column("reason", sa.String(255), nullable=False, server_default=""),
    )
    op.add_column("webhook_deliveries", sa.Column("task_id", sa.Integer(), nullable=True))
    op.add_column(
        "webhook_deliveries",
        sa.Column("deduplicated", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column(
        "webhook_deliveries",
        sa.Column("enqueued", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column(
        "webhook_deliveries",
        sa.Column("queue_error", sa.String(512), nullable=False, server_default=""),
    )
    op.create_index(
        "ix_webhook_deliveries_outcome", "webhook_deliveries", ["outcome"]
    )


def downgrade() -> None:
    op.drop_index("ix_webhook_deliveries_outcome", table_name="webhook_deliveries")
    op.drop_column("webhook_deliveries", "queue_error")
    op.drop_column("webhook_deliveries", "enqueued")
    op.drop_column("webhook_deliveries", "deduplicated")
    op.drop_column("webhook_deliveries", "task_id")
    op.drop_column("webhook_deliveries", "reason")
    op.drop_column("webhook_deliveries", "outcome")
    op.drop_column("webhook_deliveries", "conclusion")
    op.drop_column("webhook_deliveries", "branch")
    op.drop_column("webhook_deliveries", "commit_sha")
    op.drop_column("webhook_deliveries", "run_id")
    op.drop_column("webhook_deliveries", "repository")
    op.drop_column("webhook_deliveries", "event_action")
