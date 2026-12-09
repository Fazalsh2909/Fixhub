"""0015 dispatch cutoff: one persisted clean-start timestamp.

Additive only: a new table, nothing is deleted or rewritten. With no row the
cutoff is "unset" and dispatch behaves exactly as before.

Revision ID: 0015_dispatch_cutoff
Revises: 0014_queue_lifecycle
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0015_dispatch_cutoff"
down_revision = "0014_queue_lifecycle"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "dispatch_cutoff",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("cutoff_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("previous_cutoff_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("reason", sa.String(length=255), nullable=False, server_default=""),
        sa.Column("set_by", sa.String(length=255), nullable=False, server_default=""),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_table("dispatch_cutoff")
