"""0014 queue lifecycle: when did a task queue, and did recovery give up?

Additive only. Every new column has a default, so pre-migration rows keep
working. `queued_at` is backfilled from `created_at` for rows that are still
waiting, so an existing QUEUED task immediately shows a real wait time.

Revision ID: 0014_queue_lifecycle
Revises: 0013_webhook_diag
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0014_queue_lifecycle"
down_revision = "0013_webhook_diag"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("tasks", sa.Column("queued_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column(
        "tasks", sa.Column("queue_attempt_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.add_column(
        "tasks",
        sa.Column(
            "queue_attempts", sa.Integer(), nullable=False, server_default="0"
        ),
    )
    op.add_column(
        "tasks", sa.Column("queue_stuck_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.execute(
        "UPDATE tasks SET queued_at = created_at "
        "WHERE queued_at IS NULL AND status = 'QUEUED'"
    )


def downgrade() -> None:
    op.drop_column("tasks", "queue_stuck_at")
    op.drop_column("tasks", "queue_attempts")
    op.drop_column("tasks", "queue_attempt_at")
    op.drop_column("tasks", "queued_at")
