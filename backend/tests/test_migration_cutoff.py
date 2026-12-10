"""A database that migrates to head must start with no cutoff.

Regression test for the PostgreSQL `test_pg_twenty_simultaneous_tasks`
failure: migration 0015 stamped `dispatch_cutoff` with the upgrade time, so
tasks created before that run in the same process were treated as old work
and refused by `claim_task` / `run_task_inline`.
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool


def _fresh_url(name: str) -> str:
    from app.config import settings

    return str(settings.DATABASE_URL).rsplit("/", 1)[0] + f"/{name}"


def _run_upgrade(url: str, revision: str = "head") -> None:
    from app.config import settings
    from app.db import migrate

    prev = settings.DATABASE_URL
    settings.DATABASE_URL = url
    try:
        assert migrate.upgrade_head(strict=True, revision=revision) is True
    finally:
        settings.DATABASE_URL = prev


def _run_downgrade(url: str, revision: str) -> None:
    import os

    from alembic import command
    from alembic.config import Config

    from app.config import settings

    prev = settings.DATABASE_URL
    settings.DATABASE_URL = url
    try:
        backend = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        cfg = Config(os.path.join(backend, "alembic.ini"))
        cfg.set_main_option("script_location", os.path.join(backend, "alembic"))
        command.downgrade(cfg, revision)
    finally:
        settings.DATABASE_URL = prev


@pytest.fixture(scope="module")
def migrated_pg():
    """A throwaway PostgreSQL database migrated to head via the `pg_url`
    fixture of test_phase4_pg (Docker). Skips without a live container."""
    try:
        import psycopg
    except Exception:  # pragma: no cover - psycopg is a test dependency
        pytest.skip("psycopg unavailable")

    # Reuse the container management from the Phase 4 module.
    from tests.test_phase4_pg import _container_running, _docker_ok, _pg_url, _wait_pg_ready

    if not _docker_ok():
        pytest.skip("docker unavailable")
    if not _container_running():
        pytest.skip("fixhub-pg-test container not running")

    base = _pg_url("fixhub")
    _wait_pg_ready(base)
    name = f"fixhub_cutoff_{uuid.uuid4().hex[:8]}"
    conn = psycopg.connect(base.replace("postgresql+psycopg://", "postgresql://"), autocommit=True)
    try:
        with conn.cursor() as cur:
            cur.execute(f'CREATE DATABASE "{name}"')
    finally:
        conn.close()
    url = _pg_url(name)
    _run_upgrade(url)
    yield url
    conn = psycopg.connect(base.replace("postgresql+psycopg://", "postgresql://"), autocommit=True)
    try:
        with conn.cursor() as cur:
            cur.execute(f'DROP DATABASE "{name}" WITH (FORCE)')
    finally:
        conn.close()


def test_migration_to_head_leaves_no_active_cutoff(migrated_pg):
    eng = create_engine(migrated_pg, poolclass=NullPool)
    try:
        with eng.connect() as conn:
            rows = conn.execute(text("SELECT COUNT(*) FROM dispatch_cutoff")).scalar()
        assert rows == 0
    finally:
        eng.dispose()


def test_0016_removes_only_the_automatic_0015_row(migrated_pg, monkeypatch):
    """0016 deletes the row 0015 inserted, never an operator's row."""
    from app.config import settings
    from app.tasks import cutoff as _cutoff

    eng = create_engine(migrated_pg, poolclass=NullPool)
    monkeypatch.setattr(settings, "DATABASE_URL", migrated_pg)
    try:
        # Recreate the state the original 0015 + 0016 saw on a real database:
        # first the operator row, then the automatic alembic row, at 0015.
        _run_downgrade(migrated_pg, "0015_dispatch_cutoff")
        with eng.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO dispatch_cutoff "
                    "(cutoff_at, reason, set_by, created_at, updated_at) "
                    "VALUES (now(), 'clean start', 'operator', now(), now())"
                )
            )
            conn.execute(
                text(
                    "INSERT INTO dispatch_cutoff "
                    "(cutoff_at, reason, set_by, created_at, updated_at) "
                    "VALUES (now(), 'clean start (migration 0015)', 'alembic', now(), now())"
                )
            )
        _run_upgrade(migrated_pg)
        with eng.connect() as conn:
            rows = conn.execute(
                text("SELECT reason, set_by FROM dispatch_cutoff ORDER BY id")
            ).fetchall()
        assert [(r[0], r[1]) for r in rows] == [("clean start", "operator")]
        # The operator value is now the only row and is what dispatch reads.
        factory = sessionmaker(bind=eng, autoflush=False, autocommit=False)
        session = factory()
        try:
            assert _cutoff.get_cutoff(force=True, db=session) is not None
        finally:
            session.close()
    finally:
        eng.dispose()
