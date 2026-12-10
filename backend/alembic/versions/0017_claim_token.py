"""0017 claim token: per-claim fencing token on tasks.

Additive only: one new column, nullable-free with an empty-string default.
Existing rows keep ``claim_token=''`` (legacy: lease checks fall back to
expiry only). Every new claim writes a fresh random token; lease guards and
the run-start recovery gate compare against it, so a worker fenced by a
reclaim can never pass a later check even while the row is RUNNING again
under a new owner with a future lease.

Revision ID: 0017_claim_token
Revises: 0016_cutoff_no_backfill
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0017_claim_token"
down_revision = "0016_cutoff_no_backfill"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "tasks",
        sa.Column("claim_token", sa.String(64), nullable=False, server_default=""),
    )


def downgrade() -> None:
    op.drop_column("tasks", "claim_token")
