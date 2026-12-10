"""0016: remove the cutoff row that 0015 inserted at upgrade time.

0015 inserted a cutoff stamped at the moment a database reached head. That
made a database created by a migration run treat every task created before
that run as old work: on PostgreSQL test databases the cutoff was minutes
old, so tasks created afterwards were fine but tasks written before the
migration run (same process, earlier test) were excluded and never claimed.

0015 stays untouched because it has already run on real databases. This
migration deletes only the row 0015 inserted (identified by its exact
`set_by='alembic'` and 0015 reason). An operator-set row is never touched:
that row is the auditable activation record.

After this, a database that migrated to head has an empty `dispatch_cutoff`
table and no cutoff is active until an operator activates one explicitly
(`python -m app.tasks.cutoff --set --reason "..." --by ...`).

Revision ID: 0016_cutoff_no_backfill
Revises: 0015_dispatch_cutoff
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0016_cutoff_no_backfill"
down_revision = "0015_dispatch_cutoff"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        sa.text(
            "DELETE FROM dispatch_cutoff "
            "WHERE set_by = 'alembic' "
            "AND reason = 'clean start (migration 0015)'"
        )
    )


def downgrade() -> None:
    # Re-inserting the 0015 row would stamp a *new* cutoff at downgrade time,
    # which is exactly the behaviour 0015 had and 0016 removes. Deleting the
    # automatic row cannot be undone by re-stamping; an operator re-activates
    # with the cutoff CLI instead.
    pass
