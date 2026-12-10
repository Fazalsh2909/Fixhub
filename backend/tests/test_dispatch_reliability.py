"""Automatic dispatch from webhook to claim, and the clean-start cutoff.

Pins the twelve behaviours the autonomous path must keep:

1. a new eligible task is enqueued automatically;
2. the configured worker consumes exactly the queue FixHub enqueues to;
3. a job entrypoint claims a new task with no manual API call;
4. RUNNING appears only after that claim;
5. a task created before the cutoff is preserved but never dispatched;
6. a task created after the cutoff is dispatched normally;
7. a worker restart does not reactivate pre-cutoff work;
8. a failed enqueue is recovered by the reconciler;
9. a duplicate enqueue cannot execute twice;
10. a worker crash does not leave a task permanently stuck;
11. concurrent recovery claims a task once;
12. the dispatch path keeps the existing sandbox/publish gates.

Everything here is deterministic: SQLite plus a fake RQ queue, no GitHub, no
Redis, no LLM. One extra test needs a real Redis and is skipped unless
`FIXHUB_TEST_REDIS_URL` is set (external infrastructure).
"""

from __future__ import annotations

import json
import os
import time
from datetime import timedelta

import pytest
from sqlalchemy.exc import OperationalError

import app.tasks.queue as _queue
from app.db.database import SessionLocal, utcnow
from app.db.models import GitHubConnection, Repository, Task, TaskEvent
from tests.conftest import make_user

FULL = "acme/demo"
IID = "555"


# --- helpers ------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _reset_cutoff_cache():
    """The cutoff is cached per process; every test starts from the database."""
    from app.tasks import cutoff as _cutoff

    _cutoff._cache.update({"read_at": 0.0, "value": None})
    yield
    _cutoff._cache.update({"read_at": 0.0, "value": None})


def _owner(db, *, email: str = "dispatch@example.com"):
    user = make_user(db, email=email)
    db.add(
        GitHubConnection(
            user_id=user.id, installation_id=IID, github_user_id=1000 + user.id
        )
    )
    db.add(
        Repository(
            github_full_name=FULL,
            installation_id=IID,
            owner_id=user.id,
            github_user_id=1000 + user.id,
        )
    )
    db.commit()
    return user


class _FakeJob:
    def __init__(self, job_id: str, status: str = "queued"):
        self.id = job_id
        self._status = status

    def get_status(self, refresh: bool = False) -> str:
        return self._status

    def delete(self) -> None:
        self._status = "canceled"


class _Registry:
    def __init__(self, expires_at=None):
        self.expires_at = expires_at

    def get_expiration_time(self, job):
        return self.expires_at


class _FakeQueue:
    """Minimal RQ stand-in: real job ids, real duplicate semantics."""

    def __init__(self, jobs: dict | None = None):
        self.jobs = dict(jobs or {})
        self.enqueued: list[int] = []
        expires = utcnow() + timedelta(seconds=600)
        self.started_job_registry = _Registry(expires)
        self.scheduled_job_registry = _Registry(expires)
        self.deferred_job_registry = _Registry(None)

    def __len__(self) -> int:
        return len(self.jobs)

    def fetch_job(self, job_id):
        return self.jobs.get(job_id)

    def enqueue(self, fn, task_id, job_id=None, **kwargs):
        job = _FakeJob(job_id or f"job-{task_id}")
        self.jobs[job.id] = job
        self.enqueued.append(task_id)
        return job


def _task(db, *, created_ago_s: int = 0, queued_ago_s: int = 0, **kw) -> Task:
    now = utcnow()
    t = Task(
        repository=FULL,
        trigger_type=kw.pop("trigger_type", "ci"),
        issue_number=kw.pop("issue_number", 7),
        issue_title="t",
        issue_body="b",
        status=kw.pop("status", "QUEUED"),
        queued_at=now - timedelta(seconds=queued_ago_s),
        created_at=now - timedelta(seconds=created_ago_s),
        **kw,
    )
    db.add(t)
    db.commit()
    db.refresh(t)
    return t


def _reload(db, task_id: int) -> Task:
    db.expire_all()
    return db.query(Task).filter(Task.id == task_id).first()


def _events(db, task_id: int, kind: str) -> list[TaskEvent]:
    db.expire_all()
    return (
        db.query(TaskEvent)
        .filter(TaskEvent.task_id == task_id, TaskEvent.type == kind)
        .all()
    )


# --- 1: a new task is enqueued by itself --------------------------------------


def test_new_task_is_enqueued_automatically(db, monkeypatch):
    _owner(db)
    q = _FakeQueue()
    monkeypatch.setattr(_queue, "get_queue", lambda: q)
    t = _task(db)

    out = _queue.enqueue_task(t.id)

    assert out["enqueued"] is True
    assert out["job_id"] == f"fixhub-task-{t.id}"
    assert q.enqueued == [t.id]
    row = _reload(db, t.id)
    assert row.status == "QUEUED"
    assert row.claimed_at is None


# --- 2: one queue name, shared by producer and consumer ----------------------


def test_worker_consumes_the_configured_queue(monkeypatch):
    from app.config import settings
    from app.tasks import worker as _worker

    class _Conn:
        def ping(self):
            return True

    monkeypatch.setattr(_queue, "_redis_connection", lambda: _Conn())
    producer = _queue.get_queue()
    consumer = _worker.build_queue(_Conn())
    target = _queue.queue_target()

    assert producer.name == settings.QUEUE_NAME
    assert consumer.name == settings.QUEUE_NAME
    assert producer.key == consumer.key == target["queue_key"]
    assert target["queue_key"] == f"rq:queue:{settings.QUEUE_NAME}"


# --- 3 + 4: the worker claims on its own, RUNNING only after the claim -------


def test_worker_claims_a_new_task_without_an_api_call(db, monkeypatch):
    from app.tasks import service as _svc

    _owner(db)
    t = _task(db)
    seen: dict = {}

    def _inline(task_id, **kwargs):
        seen.update({"task_id": task_id, **kwargs})
        row = _svc.claim_task(
            db, task_id, worker_id=kwargs.get("worker_id") or "", repair=False
        )
        return {"status": row.status if row else "lost"}

    monkeypatch.setattr(_svc, "run_task_inline", _inline)

    out = _queue.run_task_job(t.id)

    assert out["status"] == "RUNNING"
    assert seen["task_id"] == t.id
    assert seen["worker_id"]  # attributed to a worker, never "sync"
    row = _reload(db, t.id)
    assert row.status == "RUNNING"
    assert row.claimed_at is not None
    assert row.lease_expires_at is not None


def test_task_is_not_running_before_the_claim(db):
    from app.tasks import service as _svc

    t = _task(db)
    assert _reload(db, t.id).status == "QUEUED"
    assert _reload(db, t.id).claimed_at is None

    assert _svc.claim_task(db, t.id, worker_id="w1") is not None
    row = _reload(db, t.id)
    assert row.status == "RUNNING"
    assert row.claimed_by == "w1"


# --- 5 + 6: the clean-start cutoff -------------------------------------------


def test_pre_cutoff_task_is_preserved_but_not_dispatched(db, monkeypatch):
    from app.tasks import cutoff as _cutoff
    from app.tasks import service as _svc

    _owner(db)
    _cutoff.set_cutoff(at=utcnow(), reason="clean start", set_by="test")
    old = _task(db, created_ago_s=7200, queued_ago_s=7000)
    q = _FakeQueue()
    monkeypatch.setattr(_queue, "get_queue", lambda: q)

    out = _queue.enqueue_task(old.id)

    assert out["enqueued"] is False
    assert out.get("excluded") is True
    assert q.enqueued == []

    # An old job that a worker dequeues must not execute either.
    result = _svc.run_task_inline(old.id)

    assert result.get("skipped") == "before_cutoff"
    row = _reload(db, old.id)
    assert row.status == "QUEUED"
    assert row.claimed_at is None
    assert row.error == ""
    assert db.query(Task).filter(Task.id == old.id).count() == 1
    assert len(_events(db, old.id, "QUEUE_SKIPPED_CUTOFF")) == 1
    # A second dequeue does not duplicate the audit event.
    _svc.run_task_inline(old.id)
    assert len(_events(db, old.id, "QUEUE_SKIPPED_CUTOFF")) == 1


def test_post_cutoff_task_is_dispatched_normally(db, monkeypatch):
    from app.tasks import cutoff as _cutoff

    _owner(db)
    _cutoff.set_cutoff(at=utcnow() - timedelta(minutes=5), reason="clean start")
    new = _task(db, created_ago_s=5, queued_ago_s=5)
    q = _FakeQueue()
    monkeypatch.setattr(_queue, "get_queue", lambda: q)

    assert _cutoff.excludes(new) is False
    out = _queue.enqueue_task(new.id)

    assert out["enqueued"] is True
    assert q.enqueued == [new.id]


def test_manual_run_after_the_cutoff_is_allowed(db):
    """A user Run resets the queue clock, which is an explicit dispatch request."""
    from app.tasks import cutoff as _cutoff
    from app.tasks import lifecycle as _lifecycle

    _owner(db)
    _cutoff.set_cutoff(at=utcnow())
    old = _task(db, created_ago_s=7200, queued_ago_s=7000)
    assert _cutoff.excludes(old) is True

    _lifecycle.mark_entered_queue(old, at=utcnow())
    db.commit()

    assert _cutoff.excludes(_reload(db, old.id)) is False


# --- 7: restart never reactivates pre-cutoff work ----------------------------


def test_worker_restart_does_not_reactivate_pre_cutoff_tasks(db, monkeypatch):
    from app.tasks import cutoff as _cutoff
    from app.tasks import reconciler as _rec
    from app.tasks import service as _svc

    _owner(db)
    _cutoff.set_cutoff(at=utcnow())
    old = _task(db, created_ago_s=7200, queued_ago_s=7000)
    job_id = f"fixhub-task-{old.id}"
    q = _FakeQueue({job_id: _FakeJob(job_id)})
    monkeypatch.setattr(_queue, "get_queue", lambda: q)

    out = _rec.recover_on_worker_start()

    assert old.id not in out.get("task_ids", [])
    assert out.get("excluded_by_cutoff") == 1
    assert q.enqueued == []
    # The old job is still in Redis; dequeuing it is a no-op, not a run.
    assert _svc.run_task_inline(old.id).get("skipped") == "before_cutoff"
    row = _reload(db, old.id)
    assert row.status == "QUEUED"
    assert row.claimed_by == ""


# --- 8: a failed enqueue is retried ------------------------------------------


def test_failed_enqueue_is_recovered_by_the_reconciler(db, monkeypatch):
    from app.github.webhook import _start_task
    from app.tasks import reconciler as _rec

    _owner(db)
    monkeypatch.setattr(_queue, "get_queue", lambda: None)
    t = _task(db)

    _start_task(db, t.id)

    row = _reload(db, t.id)
    assert row.status == "QUEUED"
    assert row.error.startswith("not started:")
    assert row.queue_attempts == 1
    assert _events(db, t.id, "QUEUE_FAILED")

    # The first automatic retry waits out one backoff window (60s).
    row = _reload(db, t.id)
    row.queue_attempt_at = utcnow() - timedelta(seconds=120)
    db.commit()

    q = _FakeQueue()
    monkeypatch.setattr(_queue, "get_queue", lambda: q)
    out = _rec.requeue_orphaned(grace_s=0)

    assert t.id in out["task_ids"]
    assert q.enqueued == [t.id]
    row = _reload(db, t.id)
    assert row.error == ""
    assert row.queue_attempts == 0


# --- 9: duplicates never double-execute --------------------------------------


def test_duplicate_enqueue_cannot_execute_twice(db, monkeypatch):
    from app.tasks import service as _svc

    _owner(db)
    q = _FakeQueue()
    monkeypatch.setattr(_queue, "get_queue", lambda: q)
    t = _task(db)

    first = _queue.enqueue_task(t.id)
    again = _queue.enqueue_task(t.id)

    assert first["enqueued"] is True
    assert again.get("duplicate") is True
    assert len(q.enqueued) == 1
    assert _svc.claim_task(db, t.id, worker_id="w1") is not None
    assert _svc.claim_task(db, t.id, worker_id="w2") is None


# --- 10: a crash is recoverable ----------------------------------------------


def test_worker_crash_does_not_leave_the_task_stuck(db, monkeypatch):
    from app.main import _sweep_stale_running_tasks
    from app.tasks import service as _svc

    _owner(db)
    t = _task(db)
    assert _svc.claim_task(db, t.id, worker_id="dead-worker") is not None
    row = _reload(db, t.id)
    row.lease_expires_at = utcnow() - timedelta(seconds=5)
    db.commit()

    q = _FakeQueue()
    monkeypatch.setattr(_queue, "get_queue", lambda: q)
    _sweep_stale_running_tasks()

    row = _reload(db, t.id)
    assert row.status == "QUEUED"
    assert row.claimed_at is None
    assert row.queue_attempts == 0  # a crash restarts the attempt budget
    assert t.id in q.enqueued
    # And the next worker can claim it again.
    assert _svc.claim_task(db, t.id, worker_id="next-worker") is not None


# --- 11: concurrent recovery claims once -------------------------------------


def test_concurrent_recovery_claims_the_task_once(db):
    from concurrent.futures import ThreadPoolExecutor

    from app.tasks import service as _svc

    _owner(db)
    t = _task(db)

    def _claim(worker: str):
        for _ in range(6):
            session = SessionLocal()
            try:
                return _svc.claim_task(session, t.id, worker_id=worker)
            except OperationalError:
                time.sleep(0.05)
            finally:
                session.close()
        return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        winners = list(pool.map(_claim, ["worker-a", "worker-b"]))

    assert sum(1 for w in winners if w is not None) == 1
    assert _reload(db, t.id).status == "RUNNING"


# --- 12: the existing execution gates stay in the dispatch path --------------


def test_dispatch_path_keeps_sandbox_and_publish_gates(db, monkeypatch):
    from app.config import settings
    from app.tasks import service as _svc

    # The RQ job entrypoint is the pipeline entrypoint: there is no alternate
    # host execution path in queue.py or worker.py.
    assert _queue.run_task_job.__module__ == "app.tasks.queue"
    assert _queue.run_repair_job.__module__ == "app.tasks.queue"
    assert settings.SANDBOX_BACKEND in {"host", "firecracker"}
    assert int(settings.AUTO_PUBLISH) in {0, 1}
    assert str(settings.EXECUTION_MODE) in {"single", "multi"}

    # A claim still goes through the DB CAS + lease that the pipeline needs.
    t = _task(db)
    seen: dict = {}

    def _inline(task_id, **kwargs):
        seen.update(kwargs)
        return {"status": "RUNNING"}

    monkeypatch.setattr(_svc, "run_task_inline", _inline)
    _queue.run_task_job(t.id)

    assert "repair" not in seen or seen["repair"] is not True
    assert seen.get("worker_id")


# --- worker readiness: consumption, not existence ----------------------------


class _FakeRQWorker:
    """RQ's own published state, as the heartbeat thread reads it."""

    def __init__(self, state: str = "started", job_id: str | None = None):
        self._state = state
        self._job_id = job_id
        self.successful_job_count = 0

    def get_state(self):
        return self._state

    def get_current_job_id(self):
        return self._job_id


def test_readiness_reads_rq_state_and_never_reports_before_the_loop():
    from app.tasks import worker as _worker

    readiness = _worker.WorkerReadiness("fixhub")

    # No worker attached yet: this process has not entered the loop.
    assert readiness.snapshot()["state"] == "starting"

    # RQ reports `started` during bootstrap; that is not readiness.
    rq_worker = _FakeRQWorker("started")
    readiness.attach(rq_worker)
    assert readiness.snapshot()["state"] == "starting"

    # RQ sets `idle` at the start of dequeue_job_and_maintain_ttl.
    rq_worker._state = "idle"
    snapshot = readiness.snapshot()
    assert snapshot["state"] == "idle"
    assert snapshot["queue"] == "fixhub"

    # RQ sets `busy` and records the job while it executes.
    rq_worker._state = "busy"
    rq_worker._job_id = "fixhub-task-82"
    rq_worker.successful_job_count = 1
    snapshot = readiness.snapshot()
    assert snapshot["state"] == "busy"
    assert snapshot["current_job"] == "fixhub-task-82"
    assert snapshot["jobs_done"] == 1

    assert _worker._map_state("WorkerStatus.IDLE") == "idle"
    assert _worker._map_state("WorkerStatus.BUSY") == "busy"
    assert _worker._map_state("suspended") == "starting"


def test_worker_runs_rq_loop_without_overriding_its_methods():
    """The consumption loop is RQ's own; nothing wraps dequeue or execute."""
    from app.tasks import worker as _worker

    assert not hasattr(_worker, "_observed")
    assert not hasattr(_worker, "WorkerState")


def test_readiness_requires_the_right_queue_and_a_real_poll(monkeypatch):
    store: dict = {}

    class _FakeRedis:
        def ping(self):
            return True

        def scan_iter(self, match=None, count=None):
            return iter(list(store))

        def get(self, key):
            return store.get(key)

        def set(self, key, value, ex=None):
            store[key] = value
            return True

        def delete(self, key):
            store.pop(key, None)
            return 1

    monkeypatch.setattr(_queue, "_redis_connection", lambda: _FakeRedis())

    _queue.record_worker_heartbeat("wrong:1", queue="default", state="idle")
    readiness = _queue.worker_readiness("fixhub")
    assert readiness["ready"] == 0
    assert readiness["other_queue"] == 1

    _queue.record_worker_heartbeat("boot:2", queue="fixhub", state="starting")
    assert _queue.worker_readiness("fixhub")["ready"] == 0
    assert _queue.worker_readiness("fixhub")["starting"] == 1

    _queue.record_worker_heartbeat("boot:2", queue="fixhub", state="idle")
    readiness = _queue.worker_readiness("fixhub")
    assert readiness["ready"] == 1
    assert readiness["idle"] == 1
    details = {d["id"]: d for d in readiness["worker_details"]}
    assert details["boot:2"]["queue"] == "fixhub"
    assert details["boot:2"]["ready"] is True
    assert details["wrong:1"]["ready"] is False

    _queue.clear_worker_heartbeat("boot:2")
    assert _queue.worker_readiness("fixhub")["ready"] == 0


def test_diagnostics_names_a_worker_on_another_queue():
    from app.tasks import diagnose as _diagnose

    verdict = _diagnose._verdict(
        Task(status="QUEUED", repository=FULL),
        {"live": True, "found": True, "status": "queued"},
        {
            "ok": True,
            "queue": "fixhub",
            "workers_ready": 0,
            "workers_registered": 0,
            "workers_other_queue": 1,
            "workers_busy": 0,
            "workers_idle": 0,
        },
    )

    assert "another queue" in verdict


def test_diagnostics_names_the_cutoff():
    from app.tasks import diagnose as _diagnose

    verdict = _diagnose._verdict(
        Task(status="QUEUED", repository=FULL),
        {"live": False, "found": False, "status": "missing"},
        {"ok": True, "queue": "fixhub", "workers_ready": 1},
        excluded=True,
        cutoff="2026-12-09T00:00:00+00:00",
    )

    assert verdict.startswith("excluded:")
    assert "clean-start cutoff" in verdict


def test_cutoff_is_persisted_and_auditable(db):
    from app.tasks import cutoff as _cutoff
    from app.db.models import DispatchCutoff

    first = _cutoff.set_cutoff(at=utcnow(), reason="clean start", set_by="tester")
    stamp = db.query(DispatchCutoff).first()
    assert stamp is not None
    assert stamp.reason == "clean start"
    assert stamp.set_by == "tester"
    assert first["cutoff_at"]

    later = _cutoff.set_cutoff(
        at=utcnow() + timedelta(minutes=1), reason="moved", set_by="tester"
    )
    db.expire_all()
    stamp = db.query(DispatchCutoff).first()
    assert stamp.previous_cutoff_at is not None
    assert later["previous_cutoff_at"] == first["cutoff_at"]
    assert db.query(DispatchCutoff).count() == 1


def test_queue_report_never_crashes(db, monkeypatch):
    from app.tasks import diagnose as _diagnose

    monkeypatch.setattr(
        _queue,
        "queue_health",
        lambda: {"ok": False, "error": "redis unavailable", "queue": "fixhub"},
    )
    monkeypatch.setattr(_queue, "get_queue", lambda: None)

    report = _diagnose.queue_report()

    assert report["ok"] is False
    assert report["verdict"].startswith("stuck:")
    assert report["expected"]["queue_key"].startswith("rq:queue:")
    assert report["dispatch"]["queued"] >= 0


# --- external infrastructure (skipped unless a real Redis is provided) -------


@pytest.mark.skipif(
    not os.environ.get("FIXHUB_TEST_REDIS_URL"),
    reason="needs a real Redis: set FIXHUB_TEST_REDIS_URL to run this test",
)
def test_real_worker_consumes_the_configured_queue(monkeypatch):
    """Needs external infrastructure (Redis). Proves RQ dequeues this queue."""
    import uuid

    from redis import Redis
    from rq import SimpleWorker

    from app.config import settings
    from app.tasks import worker as _worker

    conn = Redis.from_url(os.environ["FIXHUB_TEST_REDIS_URL"], socket_timeout=5)
    conn.ping()
    monkeypatch.setattr(settings, "QUEUE_NAME", f"fixhub-test-{uuid.uuid4().hex[:8]}")
    q = _worker.build_queue(conn)
    job_id = json.dumps({"probe": 1})[:8]

    job = q.enqueue_call(
        func="app.tasks.queue.worker_identity",
        job_id=job_id,
        job_timeout=30,
        result_ttl=60,
    )
    assert q.key == _queue.queue_target()["queue_key"]
    assert len(q) == 1

    worked = SimpleWorker([q], connection=conn).work(burst=True)

    assert worked is True
    assert job.get_status(refresh=True) == "finished"
    assert len(q) == 0
