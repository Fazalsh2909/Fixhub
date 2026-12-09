"""Autonomous CI-failure execution: create -> enqueue -> claim, no clicking.

These tests pin the whole automatic path and every recovery branch that used
to leave a task QUEUED forever:

1. a valid failed `workflow_run` creates the task AND enqueues it;
2. a worker claims it with no frontend request;
3. RUNNING appears only after that claim;
4. duplicate delivery never duplicates execution;
5. a failed enqueue is recorded and recovered by the reconciler;
6. a job abandoned by a dead worker is replaced (the zombie "started" bug);
7. a worker restart recovers orphaned QUEUED work;
8. stale-lease recovery cannot run the same task twice;
9. reconciliation never duplicates a live job;
10. a shared installation still assigns the task to the repository owner;
11. capacity limits are backlog: the task runs when capacity frees;
12. queue wait is reported separately from task age, and a stall is explicit.

Everything is deterministic: no GitHub, no Redis, no LLM.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from datetime import timedelta

from fastapi.testclient import TestClient

import app.tasks.queue as _queue
from app.db.database import utcnow
from app.db.models import (
    GitHubConnection,
    Repository,
    Task,
    TaskEvent,
    WebhookDelivery,
)
from app.main import app
from tests.conftest import make_user, session_cookies

SECRET = "test-secret"
FULL = "acme/demo"
IID = "555"


# --- helpers ------------------------------------------------------------------


def _sig(body: bytes) -> str:
    return "sha256=" + hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()


def _post(c: TestClient, payload: dict, delivery: str, event: str = "workflow_run"):
    body = json.dumps(payload).encode()
    return c.post(
        "/webhooks/github",
        content=body,
        headers={
            "X-Hub-Signature-256": _sig(body),
            "X-GitHub-Delivery": delivery,
            "X-GitHub-Event": event,
        },
    )


def _workflow(*, run_id: int = 9001, sha: str = "abc123", conclusion: str = "failure") -> dict:
    return {
        "action": "completed",
        "workflow_run": {
            "id": run_id,
            "name": "CI",
            "path": ".github/workflows/ci.yml",
            "status": "completed",
            "conclusion": conclusion,
            "head_branch": "rc/public-app-v1",
            "head_sha": sha,
            "html_url": f"https://github.com/{FULL}/actions/runs/{run_id}",
            "pull_requests": [],
            "head_repository": {"full_name": FULL},
        },
        "repository": {"full_name": FULL, "default_branch": "main"},
        "installation": {"id": 555},
        "sender": {"login": "acme"},
    }


def _owner(db, *, email: str = "ci@example.com"):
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
        self.deleted = False

    def get_status(self, refresh: bool = False) -> str:
        return self._status

    def delete(self) -> None:
        self.deleted = True


class _FakeRegistry:
    def __init__(self, expires_at=None):
        self.expires_at = expires_at

    def get_expiration_time(self, job):
        return self.expires_at


class _FakeQueue:
    """Minimal RQ stand-in: real job ids, real status reporting."""

    def __init__(self, jobs: dict | None = None, *, started_expiry=None):
        self.jobs = dict(jobs or {})
        self.enqueued: list[int] = []
        now = utcnow()
        expires = now + timedelta(seconds=600) if started_expiry is None else started_expiry
        self.started_job_registry = _FakeRegistry(expires)
        self.scheduled_job_registry = _FakeRegistry(expires)
        self.deferred_job_registry = _FakeRegistry(None)

    def __len__(self) -> int:
        return len(self.jobs)

    def fetch_job(self, job_id):
        return self.jobs.get(job_id)

    def enqueue(self, fn, task_id, job_id=None, **kwargs):
        job = _FakeJob(job_id or f"job-{task_id}")
        self.jobs[job.id] = job
        self.enqueued.append(task_id)
        return job


def _task(db, *, status: str = "QUEUED", queued_ago_s: int = 0, **kw) -> Task:
    now = utcnow()
    t = Task(
        repository=FULL,
        trigger_type=kw.pop("trigger_type", "ci"),
        issue_number=kw.pop("issue_number", 7),
        issue_title="t",
        issue_body="b",
        status=status,
        queued_at=now - timedelta(seconds=queued_ago_s),
        created_at=now - timedelta(seconds=max(queued_ago_s, 0) + 30),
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


# --- 1: the webhook enqueues on its own ---------------------------------------


def test_failed_workflow_creates_and_enqueues_without_any_frontend_request(db, monkeypatch):
    _owner(db)
    q = _FakeQueue()
    monkeypatch.setattr(_queue, "get_queue", lambda: q)
    c = TestClient(app)

    r = _post(c, _workflow(), "auto-1")

    assert r.status_code == 200, r.text
    body = r.json()
    assert body["outcome"] == "task_created"
    assert body["queued"] is True
    task = db.query(Task).one()
    assert q.enqueued == [task.id]
    row = _reload(db, task.id)
    assert row.status == "QUEUED"
    assert row.queue_job_id == f"fixhub-task-{row.id}"
    assert row.queued_at is not None  # queue clock started at enqueue
    assert row.queue_attempts == 0
    assert _events(db, row.id, "QUEUED")
    # The delivery record proves the automatic enqueue, not a later click.
    delivery = (
        db.query(WebhookDelivery).filter(WebhookDelivery.delivery_id == "auto-1").one()
    )
    assert delivery.enqueued == 1


# --- 2 + 3: the worker claims, RUNNING only after the claim -------------------


def test_worker_claims_the_task_and_running_appears_only_after_it(db, monkeypatch):
    from app.tasks import service as _svc

    _owner(db)
    q = _FakeQueue()
    monkeypatch.setattr(_queue, "get_queue", lambda: q)
    c = TestClient(app)
    task_id = _post(c, _workflow(), "auto-claim").json()["task_id"]

    assert _reload(db, task_id).status == "QUEUED"  # nobody claimed it yet

    claimed = _svc.claim_task(db, task_id, worker_id="worker-a")
    assert claimed is not None
    row = _reload(db, task_id)
    assert row.status == "RUNNING"
    assert row.claimed_by == "worker-a"
    assert row.claimed_at is not None
    assert row.lease_expires_at is not None
    # The queue wait is frozen at claim time and is not the task age.
    from app.tasks import lifecycle as _lifecycle

    wait = _lifecycle.wait_s(row)
    assert wait is not None and wait >= 0
    assert wait < 60


# --- 4: duplicate delivery never duplicates execution -------------------------


def test_duplicate_delivery_creates_one_task_and_one_job(db, monkeypatch):
    _owner(db)
    q = _FakeQueue()
    monkeypatch.setattr(_queue, "get_queue", lambda: q)
    c = TestClient(app)

    first = _post(c, _workflow(), "dup-1")
    again = _post(c, _workflow(), "dup-2")

    assert first.json()["task_id"] == again.json()["task_id"]
    assert again.json()["outcome"] == "duplicate_task"
    assert db.query(Task).count() == 1
    assert len(q.enqueued) == 1


# --- 5: Redis failure is recorded and recovered -------------------------------


def test_enqueue_failure_is_recorded_and_recovered(db, monkeypatch):
    from app.tasks import reconciler as _rec

    _owner(db)
    monkeypatch.setattr(_queue, "get_queue", lambda: None)
    c = TestClient(app)
    task_id = _post(c, _workflow(), "fail-1").json()["task_id"]

    row = _reload(db, task_id)
    assert row.status == "QUEUED"
    assert row.error.startswith("not started:")
    assert row.queue_attempts == 1
    assert _events(db, task_id, "QUEUE_FAILED")

    # Automatic recovery respects the backoff window, so move the last attempt
    # past it (this is what the reconciler sees a minute later) instead of
    # hammering Redis on the very tick after the failure.
    row.queue_attempt_at = utcnow() - timedelta(minutes=5)
    db.commit()

    q = _FakeQueue()
    monkeypatch.setattr(_queue, "get_queue", lambda: q)
    out = _rec.requeue_orphaned(grace_s=0)

    assert out["ok"] is True
    assert out["requeued"] == 1
    row = _reload(db, task_id)
    assert row.error == ""
    assert row.queue_attempts == 0
    assert row.queue_job_id == f"fixhub-task-{task_id}"
    assert _events(db, task_id, "QUEUE_RETRIED")


# --- 6: a dead worker's job is replaced, not trusted --------------------------


def test_abandoned_started_job_is_replaced_by_the_reconciler(db, monkeypatch):
    from app.tasks import reconciler as _rec

    _owner(db)
    t = _task(db, queued_ago_s=120)
    job_id = f"fixhub-task-{t.id}"
    zombie = _FakeJob(job_id, status="started")
    q = _FakeQueue({job_id: zombie}, started_expiry=utcnow() - timedelta(seconds=5))
    monkeypatch.setattr(_queue, "get_queue", lambda: q)

    out = _rec.requeue_orphaned(grace_s=0)

    assert out["replaced_abandoned_jobs"] == 1
    assert out["requeued"] == 1
    assert zombie.deleted is True
    assert q.enqueued == [t.id]
    assert _reload(db, t.id).queue_job_id == job_id


def test_live_started_job_is_never_duplicated(db, monkeypatch):
    from app.tasks import reconciler as _rec

    _owner(db)
    t = _task(db, queued_ago_s=120)
    job_id = f"fixhub-task-{t.id}"
    q = _FakeQueue({job_id: _FakeJob(job_id, status="started")})
    monkeypatch.setattr(_queue, "get_queue", lambda: q)

    out = _rec.requeue_orphaned(grace_s=0)

    assert out["requeued"] == 0
    assert out["skipped"] == 1
    assert q.enqueued == []


# --- 7: worker restart recovers orphaned work --------------------------------


def test_worker_restart_recovers_orphaned_queued_work(db, monkeypatch):
    from app.tasks import reconciler as _rec

    _owner(db)
    t = _task(db, queued_ago_s=30)
    q = _FakeQueue()
    monkeypatch.setattr(_queue, "get_queue", lambda: q)

    out = _rec.recover_on_worker_start()

    assert out["requeued"] == 1
    assert q.enqueued == [t.id]


# --- 8: stale lease recovery cannot run twice --------------------------------


def test_stale_lease_recovery_allows_exactly_one_claim(db, monkeypatch):
    from app.main import _sweep_stale_running_tasks
    from app.tasks import service as _svc

    _owner(db)
    t = _task(db, status="RUNNING", queued_ago_s=600)
    t.claimed_by = "dead-worker"
    t.claimed_at = utcnow() - timedelta(minutes=5)
    t.lease_expires_at = utcnow() - timedelta(seconds=1)
    db.commit()
    monkeypatch.setattr(_queue, "get_queue", lambda: None)

    _sweep_stale_running_tasks()

    row = _reload(db, t.id)
    assert row.status == "QUEUED"
    assert row.lease_expires_at is None
    assert row.queue_attempts == 0
    assert _events(db, t.id, "QUEUED")

    first = _svc.claim_task(db, t.id, worker_id="worker-1")
    second = _svc.claim_task(db, t.id, worker_id="worker-2")
    assert first is not None
    assert second is None  # the live lease blocks the second worker


# --- 9: reconciliation does not create a second job ---------------------------


def test_reconciliation_never_creates_a_second_job(db, monkeypatch):
    from app.tasks import reconciler as _rec

    _owner(db)
    t = _task(db, queued_ago_s=60)
    q = _FakeQueue()
    monkeypatch.setattr(_queue, "get_queue", lambda: q)

    assert _rec.requeue_orphaned(grace_s=0)["requeued"] == 1
    assert _rec.requeue_orphaned(grace_s=0)["requeued"] == 0
    assert q.enqueued == [t.id]


# --- 10: shared installation keeps the repository owner ----------------------


def test_shared_installation_task_belongs_to_the_repository_owner(db, monkeypatch):
    owner = _owner(db)
    other = make_user(db, email="other@example.com")
    db.add(
        GitHubConnection(
            user_id=other.id, installation_id=IID, github_user_id=9999
        )
    )
    db.commit()
    monkeypatch.setattr(_queue, "get_queue", lambda: _FakeQueue())
    c = TestClient(app)

    task_id = _post(c, _workflow(run_id=77, sha="own"), "own-1").json()["task_id"]

    row = _reload(db, task_id)
    assert row.owner_id == owner.id
    # The other account cannot read the diagnostics of a task it does not own.
    denied = c.get(
        f"/api/tasks/{task_id}/queue-diagnostics", cookies=session_cookies(db, other)
    )
    assert denied.status_code == 404


# --- 11: capacity limits are backlog, not a dead end -------------------------


def test_capacity_limit_is_retried_until_execution_is_possible(db, monkeypatch):
    from app.tasks import reconciler as _rec

    _owner(db)
    t = _task(db, queued_ago_s=120)
    q = _FakeQueue()
    monkeypatch.setattr(_queue, "get_queue", lambda: q)
    monkeypatch.setattr(
        _queue,
        "enqueue_for_task",
        lambda task_id: {
            "enqueued": False,
            "error": "global concurrency limit reached",
            "limited": True,
        },
    )

    out = _rec.requeue_orphaned(grace_s=0)
    assert out["waiting"] == 1
    assert _reload(db, t.id).error == ""  # backlog is not a failure

    monkeypatch.setattr(
        _queue,
        "enqueue_for_task",
        lambda task_id: {"enqueued": True, "job_id": f"fixhub-task-{task_id}"},
    )
    out = _rec.requeue_orphaned(grace_s=0)
    assert out["requeued"] == 1
    assert _reload(db, t.id).queue_job_id == f"fixhub-task-{t.id}"


# --- 12: wait time, stall reporting and truthful readiness --------------------


def test_queue_wait_is_separate_from_task_age_and_stale_count(db, monkeypatch):
    from app.main import _task_summary

    _owner(db)
    now = utcnow()
    t = _task(db, queued_ago_s=120)
    t.created_at = now - timedelta(hours=3)
    db.commit()

    summary = _task_summary(_reload(db, t.id))
    assert summary["queue_wait_s"] is not None and 110 <= summary["queue_wait_s"] <= 130
    assert summary["created_at"] != summary["queued_at"]

    _total, stale = _queue._db_queued_counts(stale_after_s=60)
    assert stale == 1

    # A task re-queued a moment ago is not stale just because it is old.
    t.queued_at = now
    db.commit()
    _total, stale = _queue._db_queued_counts(stale_after_s=60)
    assert stale == 0


def test_stuck_queue_is_reported_once_with_a_real_reason(db, monkeypatch):
    from app.tasks import reconciler as _rec

    _owner(db)
    t = _task(db, queued_ago_s=1800)
    q = _FakeQueue()
    monkeypatch.setattr(_queue, "get_queue", lambda: q)
    monkeypatch.setattr(
        _queue, "worker_readiness", lambda: {"known": True, "ready": 0}
    )
    monkeypatch.setattr(
        _queue,
        "enqueue_for_task",
        lambda task_id: {"enqueued": False, "error": "redis unavailable"},
    )

    out = _rec.requeue_orphaned(grace_s=0)
    assert out["failed"] == 1
    assert out["stuck_reported"] == 1
    row = _reload(db, t.id)
    assert row.queue_stuck_at is not None
    assert row.error.startswith("not started:")
    stuck = _events(db, t.id, "QUEUE_STUCK")
    assert len(stuck) == 1
    payload = json.loads(stuck[0].data_json)
    assert "no worker is reporting ready" in payload["reason"]

    # Backoff: the next tick does not hammer Redis again.
    out = _rec.requeue_orphaned(grace_s=0)
    assert out["backed_off"] == 1
    assert len(_events(db, t.id, "QUEUE_STUCK")) == 1


def test_worker_readiness_comes_from_heartbeats_not_registration(db, monkeypatch):
    _owner(db)

    class _FakeRedis:
        def __init__(self, keys):
            self.keys = keys

        def pipe(self):  # pragma: no cover - unused
            raise AssertionError

        def scan_iter(self, match=None, count=None):
            return iter(self.keys)

    class _FakeRQQueue:
        def __len__(self):
            return 0

    monkeypatch.setattr(_queue, "get_queue", lambda: _FakeRQQueue())
    monkeypatch.setattr(_queue, "_redis_connection", lambda: _FakeRedis([]))
    monkeypatch.setattr(
        "rq.Worker.count", staticmethod(lambda queue=None: 1), raising=False
    )

    health = _queue.queue_health()
    assert health["workers_registered"] == 1
    assert health["workers_ready"] == 0  # registered is not ready
    assert health["workers_stale"] == 1

    monkeypatch.setattr(
        _queue,
        "_redis_connection",
        lambda: _FakeRedis([f"{_queue.HEARTBEAT_PREFIX}host:1"]),
    )
    health = _queue.queue_health()
    assert health["workers_ready"] == 1
    assert health["workers_stale"] == 0


# --- diagnostics --------------------------------------------------------------


def test_task_diagnostics_explains_the_exact_stage(db, monkeypatch):
    owner = _owner(db)
    monkeypatch.setattr(_queue, "get_queue", lambda: _FakeQueue())
    c = TestClient(app)
    task_id = _post(c, _workflow(), "diag-1").json()["task_id"]

    # Diagnostics require a session: unauthenticated is a 401, never data.
    assert c.get(f"/api/tasks/{task_id}/queue-diagnostics").status_code == 401

    q = _FakeQueue({f"fixhub-task-{task_id}": _FakeJob(f"fixhub-task-{task_id}")})
    monkeypatch.setattr(_queue, "get_queue", lambda: q)
    monkeypatch.setattr(_queue, "worker_readiness", lambda: {"known": True, "ready": 0})

    r = c.get(
        f"/api/tasks/{task_id}/queue-diagnostics",
        cookies=session_cookies(db, owner),
    )
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["task"]["id"] == task_id
    assert data["job"]["job_id"] == f"fixhub-task-{task_id}"
    assert data["job"]["live"] is True
    assert data["webhook"][0]["delivery_id"] == "diag-1"
    assert "no worker is reporting ready" in data["verdict"]
