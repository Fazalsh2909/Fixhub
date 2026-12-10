"""Real production RQ worker consumption (external infrastructure).

These tests use the production worker class (`rq.Worker`, the forking one from
the pinned `rq==1.16.2`) against a real Redis. They are skipped unless
`FIXHUB_TEST_REDIS_URL` is set and the platform can fork (Linux), so the normal
suite never needs Redis. A `SimpleWorker` test is not a substitute: it runs the
job in-process and never exercises the fork/execute path production uses.

What is proven here, with no mocks in the worker path:

1. `queue.enqueue_task` puts the deterministic job id on the configured queue;
2. the production `Worker` consumes exactly that queue;
3. the job enters the real execution function (`run_task_job` ->
   `service.run_task_inline`);
4. the task is claimed (`claimed_by`, `claimed_at`, `lease_expires_at`);
5. the row is `QUEUED` until that claim happens (checked before the loop);
6. the task reaches a terminal state after the claim;
7. the same worker consumes a second job;
8. a new worker (a restart) still consumes the queue.

The task row points at a repository that does not exist, so the real pipeline
claims it and stops at the "no clone source" gate. That is a deterministic,
offline terminal state — no GitHub call, no LLM call, no sandbox.

Run it on a Linux host with Redis:

    FIXHUB_TEST_REDIS_URL=redis://127.0.0.1:6379/15 \
      python -m pytest tests/test_worker_production.py -v
"""

from __future__ import annotations

import os
import uuid

import pytest

REDIS_URL = os.environ.get("FIXHUB_TEST_REDIS_URL")

pytestmark = [
    pytest.mark.skipif(
        not REDIS_URL,
        reason="needs a real Redis: set FIXHUB_TEST_REDIS_URL to run",
    ),
    pytest.mark.skipif(
        not hasattr(os, "fork"),
        reason="the production RQ Worker forks; use Linux",
    ),
]


def _conn():
    from redis import Redis

    conn = Redis.from_url(REDIS_URL, socket_timeout=5)
    conn.ping()
    return conn


def _queue_name(monkeypatch) -> str:
    """A dedicated queue name, so a shared Redis is never drained."""
    from app.config import settings

    name = f"fixhub-prodtest-{uuid.uuid4().hex[:8]}"
    monkeypatch.setattr(settings, "QUEUE_NAME", name)
    return name


def _task(*, repository: str = "acme/absent", owner_id=None) -> int:
    """Insert one QUEUED task with a short-lived session. Returns its id."""
    from app.db.database import SessionLocal, utcnow
    from app.db.models import Task

    session = SessionLocal()
    try:
        task = Task(
            repository=repository,
            trigger_type="web",
            issue_number=1,
            issue_title="batch",
            issue_body="",
            status="QUEUED",
            queued_at=utcnow(),
            created_at=utcnow(),
            owner_id=owner_id,
        )
        session.add(task)
        session.commit()
        session.refresh(task)
        return int(task.id)
    finally:
        session.close()


def _row(task_id: int) -> dict:
    from app.db.database import SessionLocal
    from app.db.models import Task

    session = SessionLocal()
    try:
        task = session.query(Task).filter(Task.id == task_id).first()
        return {
            "status": task.status,
            "claimed_by": task.claimed_by,
            "claimed_at": task.claimed_at,
            "lease_expires_at": task.lease_expires_at,
            "queue_job_id": task.queue_job_id,
            "error": task.error,
        }
    finally:
        session.close()


def _reset_pool() -> None:
    """Drop pooled DB connections so each forked job opens a fresh one."""
    from app.db.database import SessionLocal

    bind = getattr(SessionLocal, "kw", {}).get("bind")
    if bind is not None:
        bind.dispose()


def test_production_worker_consumes_and_keeps_consuming(db, monkeypatch):
    from rq import Queue, Worker

    import app.tasks.queue as _queue

    conn = _conn()
    name = _queue_name(monkeypatch)
    try:
        first = _task()
        second = _task()

        # 1. The API path enqueues the deterministic id on the configured queue.
        out1 = _queue.enqueue_task(first)
        out2 = _queue.enqueue_task(second)
        assert out1["enqueued"] is True and out1["job_id"] == f"fixhub-task-{first}"
        assert out2["enqueued"] is True and out2["job_id"] == f"fixhub-task-{second}"

        queue = Queue(name, connection=conn)
        assert queue.key == _queue.queue_target()["queue_key"]
        assert len(queue) == 2

        # 5. Nothing is RUNNING before a worker claims it.
        assert _row(first)["status"] == "QUEUED"
        assert _row(first)["claimed_by"] in ("", None)
        assert _row(second)["status"] == "QUEUED"

        # 2 + 3 + 4 + 6 + 7: the production worker (forking RQ Worker) consumes
        # both jobs from this queue and the real pipeline claims each task.
        _reset_pool()
        worker = Worker([queue], connection=conn)
        assert worker.work(burst=True) is True

        for task_id, out in ((first, out1), (second, out2)):
            row = _row(task_id)
            assert row["status"] != "QUEUED", row
            assert row["claimed_by"], row
            assert row["claimed_at"] is not None, row
            assert row["lease_expires_at"] is not None, row
            assert row["queue_job_id"] == out["job_id"], row
            job = queue.fetch_job(out["job_id"])
            assert job is not None
            assert job.get_status(refresh=True) == "finished"
        # The claim happened and the pipeline ran to a terminal gate. This
        # test never reaches GitHub (the repository row does not exist).
        assert _row(first)["error"]
        assert len(queue) == 0

        # 8. A restart (a new worker process) still consumes the queue.
        third = _task()
        out3 = _queue.enqueue_task(third)
        assert out3["enqueued"] is True
        _reset_pool()
        restarted = Worker([Queue(name, connection=conn)], connection=conn)
        assert restarted.work(burst=True) is True

        row = _row(third)
        assert row["status"] != "QUEUED", row
        assert row["claimed_by"], row
        assert row["queue_job_id"] == out3["job_id"]
        assert len(Queue(name, connection=conn)) == 0
    finally:
        try:
            conn.delete(f"rq:queue:{name}")
        except Exception:
            pass
        conn.close()
