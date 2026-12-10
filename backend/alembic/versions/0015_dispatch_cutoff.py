"""0015 dispatch cutoff: one persisted clean-start timestamp.

Additive only: a new table plus exactly one audit row. Nothing is deleted or
rewritten, and no existing task row is touched.

The migration run IS the clean start: it inserts the cutoff at the moment the
schema is upgraded, so `alembic upgrade head` both creates the table and makes
the policy active. That is the "exactly once" mechanism — a guarded insert that
cannot create a second row, recorded with `reason`/`set_by` so the activation
is auditable in the table itself and in the Alembic version.

Reading the policy is still explicit: dispatch code asks
`app.tasks.cutoff.get_cutoff()`, which returns None when no row exists (a
development database built by `create_all`), so the table's existence alone
never activates or excludes anything.

Revision ID: 0015_dispatch_cutoff
Revises: 0014_queue_lifecycle
"""

from __future__ import annotations

from datetime import datetime, timezone

import sqlalchemy as sa
from alembic import op

revision = "0015_dispatch_cutoff"
down_revision = "0014_queue_lifecycle"
branch_labels = None
depends_on = None

#: The cutoff this migration activates, fixed at upgrade time.
CLEAN_START_REASON = "clean start (migration 0015)"
CLEAN_START_BY = "alembic"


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
    _activate_once()


def _activate_once() -> None:
    """Insert the cutoff unless one already exists. Idempotent and auditable.

    `WHERE NOT EXISTS` makes the statement safe if the table was created by
    another path first (for example a partially applied migration retried by
    hand); an existing row is the operator's value and is never overwritten.
    """
    stamp = datetime.now(timezone.utc)
    op.execute(
        sa.text(
            "INSERT INTO dispatch_cutoff "
            "(cutoff_at, previous_cutoff_at, reason, set_by, created_at, updated_at) "
            "SELECT :at, NULL, :reason, :by, :at, :at "
            "WHERE NOT EXISTS (SELECT 1 FROM dispatch_cutoff)"
        ).bindparams(at=stamp, reason=CLEAN_START_REASON, by=CLEAN_START_BY)
    )


def downgrade() -> None:
    op.drop_table("dispatch_cutoff")
