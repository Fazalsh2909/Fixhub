"""0012 multi-agent: orchestration, assignments, runs, reviews, verification.

Revision ID: 0012_multi_agent
Revises: 0011_social_auth_identities

Purely additive. Existing rows keep working: `tasks.execution_mode` defaults to
'single' (the original one-agent path), and every new table is empty until a
multi-agent task runs. The downgrade drops only what this revision created.
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0012_multi_agent"
down_revision = "0011_social_auth_identities"
branch_labels = None
depends_on = None


def _created_at() -> sa.Column:
    return sa.Column(
        "created_at",
        sa.DateTime(timezone=True),
        nullable=False,
        server_default=sa.text("CURRENT_TIMESTAMP"),
    )


def upgrade() -> None:
    op.add_column(
        "tasks",
        sa.Column(
            "execution_mode",
            sa.String(16),
            nullable=False,
            server_default="single",
        ),
    )

    op.create_table(
        "orchestration_runs",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("task_id", sa.Integer(), nullable=False),
        sa.Column("mode", sa.String(16), nullable=False, server_default="multi"),
        sa.Column(
            "status", sa.String(24), nullable=False, server_default="RECEIVED"
        ),
        sa.Column("plan_version", sa.Integer(), nullable=False, server_default="0"),
        sa.Column(
            "revision_rounds", sa.Integer(), nullable=False, server_default="0"
        ),
        sa.Column("repair_rounds", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("error", sa.Text(), nullable=False, server_default=""),
        sa.Column(
            "started_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("CURRENT_TIMESTAMP"),
        ),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("CURRENT_TIMESTAMP"),
        ),
        sa.ForeignKeyConstraint(["task_id"], ["tasks.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("task_id", name="uq_orchestration_runs_task_id"),
    )
    op.create_index(
        "ix_orchestration_runs_task_id", "orchestration_runs", ["task_id"]
    )
    op.create_index(
        "ix_orchestration_runs_status", "orchestration_runs", ["status"]
    )

    op.create_table(
        "execution_plans",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("task_id", sa.Integer(), nullable=False),
        sa.Column("orchestration_id", sa.Integer(), nullable=True),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("plan_json", sa.Text(), nullable=False, server_default="{}"),
        sa.Column(
            "status", sa.String(16), nullable=False, server_default="ACTIVE"
        ),
        _created_at(),
        sa.ForeignKeyConstraint(["task_id"], ["tasks.id"]),
        sa.ForeignKeyConstraint(["orchestration_id"], ["orchestration_runs.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "task_id", "version", name="uq_execution_plan_task_version"
        ),
    )
    op.create_index("ix_execution_plans_task_id", "execution_plans", ["task_id"])
    op.create_index(
        "ix_execution_plans_orchestration_id", "execution_plans", ["orchestration_id"]
    )

    op.create_table(
        "agent_assignments",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("task_id", sa.Integer(), nullable=False),
        sa.Column("orchestration_id", sa.Integer(), nullable=True),
        sa.Column("parent_run_id", sa.Integer(), nullable=True),
        sa.Column("agent_type", sa.String(32), nullable=False),
        sa.Column("objective", sa.Text(), nullable=False, server_default=""),
        sa.Column("scope_json", sa.Text(), nullable=False, server_default="{}"),
        sa.Column("acceptance_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column(
            "dependencies_json", sa.Text(), nullable=False, server_default="[]"
        ),
        sa.Column("budget_json", sa.Text(), nullable=False, server_default="{}"),
        sa.Column(
            "status", sa.String(16), nullable=False, server_default="PENDING"
        ),
        sa.Column("revision", sa.Integer(), nullable=False, server_default="0"),
        sa.Column(
            "base_commit", sa.String(64), nullable=False, server_default=""
        ),
        sa.Column("dedupe_key", sa.String(256), nullable=True),
        sa.Column("deadline_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("error", sa.Text(), nullable=False, server_default=""),
        _created_at(),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("CURRENT_TIMESTAMP"),
        ),
        sa.ForeignKeyConstraint(["task_id"], ["tasks.id"]),
        sa.ForeignKeyConstraint(["orchestration_id"], ["orchestration_runs.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_agent_assignments_task_id", "agent_assignments", ["task_id"]
    )
    op.create_index(
        "ix_agent_assignments_orchestration_id",
        "agent_assignments",
        ["orchestration_id"],
    )
    op.create_index(
        "ix_agent_assignments_agent_type", "agent_assignments", ["agent_type"]
    )
    op.create_index("ix_agent_assignments_status", "agent_assignments", ["status"])
    op.create_index(
        "ix_agent_assignments_dedupe_key",
        "agent_assignments",
        ["dedupe_key"],
        unique=True,
    )
    op.create_index(
        "ix_agent_assignments_task_status",
        "agent_assignments",
        ["task_id", "status"],
    )

    op.create_table(
        "agent_runs",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("task_id", sa.Integer(), nullable=False),
        sa.Column("orchestration_id", sa.Integer(), nullable=True),
        sa.Column("assignment_id", sa.Integer(), nullable=True),
        sa.Column("parent_run_id", sa.Integer(), nullable=True),
        sa.Column("agent_type", sa.String(32), nullable=False),
        sa.Column("role", sa.String(64), nullable=False, server_default=""),
        sa.Column(
            "status", sa.String(16), nullable=False, server_default="QUEUED"
        ),
        sa.Column("provider", sa.String(32), nullable=False, server_default=""),
        sa.Column("model", sa.String(128), nullable=False, server_default=""),
        sa.Column("attempt", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("latency_ms", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("model_calls", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("tool_calls", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("commands_run", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("input_tokens", sa.Integer(), nullable=True),
        sa.Column("output_tokens", sa.Integer(), nullable=True),
        sa.Column("total_tokens", sa.Integer(), nullable=True),
        sa.Column(
            "stop_reason", sa.String(64), nullable=False, server_default=""
        ),
        sa.Column("error", sa.Text(), nullable=False, server_default=""),
        sa.Column("summary", sa.Text(), nullable=False, server_default=""),
        sa.Column(
            "workspace", sa.String(512), nullable=False, server_default=""
        ),
        sa.Column(
            "patch_sha256", sa.String(64), nullable=False, server_default=""
        ),
        _created_at(),
        sa.ForeignKeyConstraint(["task_id"], ["tasks.id"]),
        sa.ForeignKeyConstraint(["orchestration_id"], ["orchestration_runs.id"]),
        sa.ForeignKeyConstraint(["assignment_id"], ["agent_assignments.id"]),
        sa.ForeignKeyConstraint(["parent_run_id"], ["agent_runs.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_agent_runs_task_id", "agent_runs", ["task_id"])
    op.create_index(
        "ix_agent_runs_orchestration_id", "agent_runs", ["orchestration_id"]
    )
    op.create_index("ix_agent_runs_assignment_id", "agent_runs", ["assignment_id"])
    op.create_index("ix_agent_runs_agent_type", "agent_runs", ["agent_type"])
    op.create_index("ix_agent_runs_status", "agent_runs", ["status"])
    op.create_index("ix_agent_runs_task_id_id", "agent_runs", ["task_id", "id"])

    op.create_table(
        "agent_artifacts",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("task_id", sa.Integer(), nullable=False),
        sa.Column("agent_run_id", sa.Integer(), nullable=True),
        sa.Column(
            "artifact_type", sa.String(32), nullable=False, server_default="patch"
        ),
        sa.Column(
            "storage_ref", sa.String(512), nullable=False, server_default=""
        ),
        sa.Column("checksum", sa.String(64), nullable=False, server_default=""),
        sa.Column("size_bytes", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("metadata_json", sa.Text(), nullable=False, server_default="{}"),
        _created_at(),
        sa.ForeignKeyConstraint(["task_id"], ["tasks.id"]),
        sa.ForeignKeyConstraint(["agent_run_id"], ["agent_runs.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_agent_artifacts_task_id", "agent_artifacts", ["task_id"])
    op.create_index(
        "ix_agent_artifacts_agent_run_id", "agent_artifacts", ["agent_run_id"]
    )

    op.create_table(
        "agent_reviews",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("task_id", sa.Integer(), nullable=False),
        sa.Column("agent_run_id", sa.Integer(), nullable=True),
        sa.Column("reviewer_run_id", sa.Integer(), nullable=True),
        sa.Column("assignment_id", sa.Integer(), nullable=True),
        sa.Column("round", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("decision", sa.String(24), nullable=False, server_default=""),
        sa.Column("findings_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("notes", sa.Text(), nullable=False, server_default=""),
        _created_at(),
        sa.ForeignKeyConstraint(["task_id"], ["tasks.id"]),
        sa.ForeignKeyConstraint(["agent_run_id"], ["agent_runs.id"]),
        sa.ForeignKeyConstraint(["reviewer_run_id"], ["agent_runs.id"]),
        sa.ForeignKeyConstraint(["assignment_id"], ["agent_assignments.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_agent_reviews_task_id", "agent_reviews", ["task_id"])
    op.create_index(
        "ix_agent_reviews_agent_run_id", "agent_reviews", ["agent_run_id"]
    )

    op.create_table(
        "verification_runs",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("task_id", sa.Integer(), nullable=False),
        sa.Column("orchestration_id", sa.Integer(), nullable=True),
        sa.Column("attempt", sa.Integer(), nullable=False, server_default="1"),
        sa.Column(
            "status", sa.String(16), nullable=False, server_default="RUNNING"
        ),
        sa.Column("summary_json", sa.Text(), nullable=False, server_default="{}"),
        sa.Column(
            "report_ref", sa.String(512), nullable=False, server_default=""
        ),
        sa.Column(
            "started_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("CURRENT_TIMESTAMP"),
        ),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        _created_at(),
        sa.ForeignKeyConstraint(["task_id"], ["tasks.id"]),
        sa.ForeignKeyConstraint(["orchestration_id"], ["orchestration_runs.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_verification_runs_task_id", "verification_runs", ["task_id"])
    op.create_index(
        "ix_verification_runs_status", "verification_runs", ["status"]
    )

    op.create_table(
        "agent_events",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("task_id", sa.Integer(), nullable=False),
        sa.Column("agent_run_id", sa.Integer(), nullable=True),
        sa.Column("assignment_id", sa.Integer(), nullable=True),
        sa.Column("type", sa.String(48), nullable=False),
        sa.Column("data_json", sa.Text(), nullable=False, server_default="{}"),
        _created_at(),
        sa.ForeignKeyConstraint(["task_id"], ["tasks.id"]),
        sa.ForeignKeyConstraint(["agent_run_id"], ["agent_runs.id"]),
        sa.ForeignKeyConstraint(["assignment_id"], ["agent_assignments.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_agent_events_task_id", "agent_events", ["task_id"])
    op.create_index("ix_agent_events_agent_run_id", "agent_events", ["agent_run_id"])
    op.create_index("ix_agent_events_type", "agent_events", ["type"])
    op.create_index("ix_agent_events_task_poll", "agent_events", ["task_id", "id"])


def downgrade() -> None:
    op.drop_index("ix_agent_events_task_poll", table_name="agent_events")
    op.drop_index("ix_agent_events_type", table_name="agent_events")
    op.drop_index("ix_agent_events_agent_run_id", table_name="agent_events")
    op.drop_index("ix_agent_events_task_id", table_name="agent_events")
    op.drop_table("agent_events")

    op.drop_index("ix_verification_runs_status", table_name="verification_runs")
    op.drop_index("ix_verification_runs_task_id", table_name="verification_runs")
    op.drop_table("verification_runs")

    op.drop_index("ix_agent_reviews_agent_run_id", table_name="agent_reviews")
    op.drop_index("ix_agent_reviews_task_id", table_name="agent_reviews")
    op.drop_table("agent_reviews")

    op.drop_index("ix_agent_artifacts_agent_run_id", table_name="agent_artifacts")
    op.drop_index("ix_agent_artifacts_task_id", table_name="agent_artifacts")
    op.drop_table("agent_artifacts")

    op.drop_index("ix_agent_runs_task_id_id", table_name="agent_runs")
    op.drop_index("ix_agent_runs_status", table_name="agent_runs")
    op.drop_index("ix_agent_runs_agent_type", table_name="agent_runs")
    op.drop_index("ix_agent_runs_assignment_id", table_name="agent_runs")
    op.drop_index("ix_agent_runs_orchestration_id", table_name="agent_runs")
    op.drop_index("ix_agent_runs_task_id", table_name="agent_runs")
    op.drop_table("agent_runs")

    op.drop_index(
        "ix_agent_assignments_task_status", table_name="agent_assignments"
    )
    op.drop_index(
        "ix_agent_assignments_dedupe_key", table_name="agent_assignments"
    )
    op.drop_index("ix_agent_assignments_status", table_name="agent_assignments")
    op.drop_index(
        "ix_agent_assignments_agent_type", table_name="agent_assignments"
    )
    op.drop_index(
        "ix_agent_assignments_orchestration_id", table_name="agent_assignments"
    )
    op.drop_index("ix_agent_assignments_task_id", table_name="agent_assignments")
    op.drop_table("agent_assignments")

    op.drop_index(
        "ix_execution_plans_orchestration_id", table_name="execution_plans"
    )
    op.drop_index("ix_execution_plans_task_id", table_name="execution_plans")
    op.drop_table("execution_plans")

    op.drop_index("ix_orchestration_runs_status", table_name="orchestration_runs")
    op.drop_index("ix_orchestration_runs_task_id", table_name="orchestration_runs")
    op.drop_table("orchestration_runs")

    op.drop_column("tasks", "execution_mode")
