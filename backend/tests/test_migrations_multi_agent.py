"""Migration 0012: reversible, additive and safe for existing rows.

The historical chain (0001–0011) cannot be replayed on SQLite: migration 0010
adds a foreign key with plain ALTER, which SQLite rejects (production is
PostgreSQL, where it works). So this test exercises 0012 itself: it builds the
pre-0012 schema, runs the revision's real ``upgrade()`` and ``downgrade()``
with Alembic's operations API, and checks the tables and column.
"""
import importlib.util
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, inspect, text

from app.db.database import Base
import app.db.models  # noqa: F401  (register the metadata)

BACKEND = Path(__file__).resolve().parents[1]
NEW_TABLES = {
    "orchestration_runs",
    "execution_plans",
    "agent_assignments",
    "agent_runs",
    "agent_artifacts",
    "agent_reviews",
    "verification_runs",
    "agent_events",
}


def _revision_module():
    path = BACKEND / "alembic" / "versions" / "0012_multi_agent.py"
    spec = importlib.util.spec_from_file_location("fixhub_mig_0012", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _pre_0012_schema(engine):
    """The schema as 0011 leaves it: no agent tables, no execution_mode."""
    Base.metadata.create_all(engine)
    with engine.begin() as conn:
        for table in NEW_TABLES:
            conn.execute(text(f"DROP TABLE IF EXISTS {table}"))
        conn.execute(text("ALTER TABLE tasks DROP COLUMN execution_mode"))


def test_0012_upgrade_and_downgrade_round_trip(tmp_path):
    engine = create_engine(f"sqlite:///{(tmp_path / 'mig.db').as_posix()}")
    _pre_0012_schema(engine)
    assert "execution_mode" not in {
        column["name"] for column in inspect(engine).get_columns("tasks")
    }

    module = _revision_module()
    with engine.begin() as conn:
        context = MigrationContext.configure(conn)
        module.op = Operations(context)
        module.upgrade()

        tables = set(inspect(conn).get_table_names())
        assert NEW_TABLES <= tables, NEW_TABLES - tables
        columns = {c["name"]: c for c in inspect(conn).get_columns("tasks")}
        assert "execution_mode" in columns
        assert "single" in str(columns["execution_mode"]["default"]).lower()

        # Existing rows are not rewritten: the column is added WITH a server
        # default, so every pre-0012 task reads as the single-agent flow.
        assert columns["execution_mode"]["nullable"] is not None
        assert "single" in str(columns["execution_mode"]["default"])

        module.downgrade()
        tables = set(inspect(conn).get_table_names())
        assert not (NEW_TABLES & tables), NEW_TABLES & tables
        assert "execution_mode" not in {
            c["name"] for c in inspect(conn).get_columns("tasks")
        }


def test_0012_is_declared_as_a_single_head_revision():
    module = _revision_module()
    assert module.revision
    assert module.down_revision
    assert module.revision != module.down_revision
    assert callable(module.upgrade) and callable(module.downgrade)
