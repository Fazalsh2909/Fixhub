"""End-to-end webhook pipeline: delivery -> task -> owner -> queue -> API.

These tests pin the stages a real failed ``workflow_run.completed`` must pass:
signature, durable inbox, trigger policy, repository/installation gate, dedupe,
task ownership, enqueue outcome, recovery and visibility on ``/api/tasks``.
Every external service is mocked: no GitHub, no Redis, no LLM.
"""

from __future__ import annotations

import hashlib
import hmac
import json

import pytest
from fastapi.testclient import TestClient

from app.config import settings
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


def _sig(body: bytes, secret: str = SECRET) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def _post(c: TestClient, payload: dict, delivery: str, event: str, *, secret=SECRET):
    body = json.dumps(payload).encode()
    return c.post(
        "/webhooks/github",
        content=body,
        headers={
            "X-Hub-Signature-256": _sig(body, secret),
            "X-GitHub-Delivery": delivery,
            "X-GitHub-Event": event,
        },
    )


def _workflow(
    *,
    run_id: int = 9001,
    sha: str = "abc123",
    branch: str = "rc/public-app-v1",
    conclusion: str = "failure",
    repo: str = "acme/demo",
    installation_id: int = 555,
    action: str = "completed",
) -> dict:
    return {
        "action": action,
        "workflow_run": {
            "id": run_id,
            "name": "CI",
            "path": ".github/workflows/ci.yml",
            "status": "completed",
            "conclusion": conclusion,
            "head_branch": branch,
            "head_sha": sha,
            "html_url": f"https://github.com/{repo}/actions/runs/{run_id}",
            "pull_requests": [],
            "head_repository": {"full_name": repo},
        },
        "repository": {"full_name": repo, "default_branch": "main"},
        "installation": {"id": installation_id},
        "sender": {"login": "acme"},
    }


def _owner(db, *, email="ci@example.com", repo="acme/demo", installation_id="555"):
    user = make_user(db, email=email)
    db.add(
        GitHubConnection(
            user_id=user.id,
            installation_id=installation_id,
            github_user_id=1000 + user.id,
        )
    )
    db.add(
        Repository(
            github_full_name=repo,
            installation_id=installation_id,
            owner_id=user.id,
            github_user_id=1000 + user.id,
        )
    )
    db.commit()
    return user


def _enqueue_ok(monkeypatch, *, job_id="fixhub-task-1"):
    import app.tasks.queue as _queue

    monkeypatch.setattr(
        _queue,
        "enqueue_task",
        lambda task_id, **kwargs: {"enqueued": True, "job_id": job_id},
    )


def _enqueue_down(monkeypatch):
    import app.tasks.queue as _queue

    monkeypatch.setattr(
        _queue,
        "enqueue_task",
        lambda task_id, **kwargs: {
            "enqueued": False,
            "error": "redis unavailable (worker not running?)",
        },
    )


def _delivery(db, delivery_id: str) -> WebhookDelivery:
    db.expire_all()
    return (
        db.query(WebhookDelivery)
        .filter(WebhookDelivery.delivery_id == delivery_id)
        .one()
    )


# 1 -------------------------------------------------------------------------
def test_failed_workflow_creates_exactly_one_queued_owned_task(db, monkeypatch):
    owner = _owner(db)
    _enqueue_ok(monkeypatch, job_id="fixhub-task-1")
    c = TestClient(app)

    r = _post(c, _workflow(), "pipe-1", "workflow_run")

    assert r.status_code == 200, r.text
    body = r.json()
    assert body["outcome"] == "task_created"
    assert body["queued"] is True

    tasks = db.query(Task).all()
    assert len(tasks) == 1
    task = tasks[0]
    assert task.trigger_type == "ci"
    assert task.owner_id == owner.id
    assert task.ci_sha == "abc123"
    assert task.status == "QUEUED"

    row = _delivery(db, "pipe-1")
    assert row.state == "processed"
    assert row.outcome == "task_created"
    assert row.task_id == task.id
    assert row.enqueued == 1
    assert row.repository == "acme/demo"
    assert row.run_id == "9001"
    assert row.commit_sha == "abc123"
    assert row.branch == "rc/public-app-v1"
    assert row.conclusion == "failure"
    assert row.event_action == "completed"


# 2 -------------------------------------------------------------------------
def test_successful_workflow_creates_no_task(db, monkeypatch):
    _owner(db)
    _enqueue_ok(monkeypatch)
    c = TestClient(app)

    r = _post(c, _workflow(conclusion="success"), "pipe-ok", "workflow_run")

    assert r.status_code == 200
    assert r.json()["outcome"] == "ignored"
    assert db.query(Task).count() == 0
    row = _delivery(db, "pipe-ok")
    assert row.state == "processed"
    assert row.outcome == "ignored"
    assert row.reason.startswith("workflow_run.")


# 3 -------------------------------------------------------------------------
def test_in_progress_workflow_creates_no_task(db, monkeypatch):
    _owner(db)
    _enqueue_ok(monkeypatch)
    c = TestClient(app)

    r = _post(c, _workflow(action="in_progress"), "pipe-run", "workflow_run")

    assert r.json()["outcome"] == "ignored"
    assert r.json()["reason"] == "workflow_run.in_progress"
    assert db.query(Task).count() == 0


# 4 -------------------------------------------------------------------------
def test_unconnected_repository_is_rejected_with_a_visible_reason(
    db, monkeypatch
):
    _owner(db)
    _enqueue_ok(monkeypatch)
    c = TestClient(app)

    r = _post(
        c, _workflow(repo="acme/not-connected"), "pipe-un", "workflow_run"
    )

    # Not a green 200: GitHub must show this delivery as failed.
    assert r.status_code == 422
    assert r.json()["outcome"] == "rejected"
    assert r.json()["reason"] == "repository_not_connected"
    assert db.query(Task).count() == 0
    row = _delivery(db, "pipe-un")
    assert row.state == "rejected"
    assert row.reason == "repository_not_connected"


# 5 -------------------------------------------------------------------------
def test_mismatched_installation_is_rejected(db, monkeypatch):
    _owner(db)
    _enqueue_ok(monkeypatch)
    c = TestClient(app)

    r = _post(c, _workflow(installation_id=999), "pipe-inst", "workflow_run")

    assert r.status_code == 422
    assert r.json()["reason"] == "installation_mismatch"
    assert db.query(Task).count() == 0
    assert _delivery(db, "pipe-inst").state == "rejected"


# 6 -------------------------------------------------------------------------
def test_duplicate_delivery_does_not_create_a_second_task(db, monkeypatch):
    _owner(db)
    _enqueue_ok(monkeypatch)
    c = TestClient(app)
    payload = _workflow()

    first = _post(c, payload, "pipe-dup", "workflow_run")
    again = _post(c, payload, "pipe-dup", "workflow_run")

    assert first.json()["task_id"] == again.json()["task_id"]
    assert again.json()["outcome"] == "duplicate_delivery"
    assert db.query(Task).count() == 1
    assert (
        db.query(WebhookDelivery)
        .filter(WebhookDelivery.delivery_id == "pipe-dup")
        .count()
        == 1
    )


# 7 -------------------------------------------------------------------------
def test_second_failing_run_dedupes_while_the_revision_is_active(db, monkeypatch):
    """Same revision + active task = no second task; a new revision = new task."""
    _owner(db)
    _enqueue_ok(monkeypatch)
    c = TestClient(app)

    first = _post(c, _workflow(run_id=1, sha="same"), "pipe-a", "workflow_run")
    second = _post(c, _workflow(run_id=2, sha="same"), "pipe-b", "workflow_run")
    other = _post(c, _workflow(run_id=3, sha="new"), "pipe-c", "workflow_run")

    assert second.json()["task_id"] == first.json()["task_id"]
    assert second.json()["outcome"] == "duplicate_task"
    assert second.json()["reason"] == "dedupe_key"
    assert other.json()["task_id"] != first.json()["task_id"]
    assert db.query(Task).count() == 2
    assert _delivery(db, "pipe-b").deduplicated == 1


# 8 -------------------------------------------------------------------------
def test_queue_failure_is_visible_and_recoverable(db, monkeypatch):
    _owner(db)
    _enqueue_down(monkeypatch)
    c = TestClient(app)

    r = _post(c, _workflow(), "pipe-q", "workflow_run")

    # The task exists, so the delivery is accepted; it must NOT read as a
    # success, and the inbox must flag the failed enqueue.
    assert r.status_code == 200
    assert r.json()["ok"] is False
    assert r.json()["outcome"] == "enqueue_failed"
    assert "redis unavailable" in r.json()["error"]
    task = db.query(Task).one()
    assert task.status == "QUEUED"
    assert task.error.startswith("not started:")
    row = _delivery(db, "pipe-q")
    assert row.state == "processed"
    assert row.outcome == "enqueue_failed"
    assert "redis unavailable" in row.queue_error
    assert (
        db.query(TaskEvent)
        .filter(TaskEvent.task_id == task.id, TaskEvent.type == "QUEUE_FAILED")
        .count()
        == 1
    )

    # Recovery: the queued reconciler re-enqueues the row and clears the error.
    import app.tasks.reconciler as reconciler
    import app.tasks.queue as _queue

    class FakeQueue:
        def fetch_job(self, job_id):
            return None

        def enqueue(self, *args, **kwargs):  # pragma: no cover - not reached
            raise AssertionError("requeue must go through enqueue_for_task")

    monkeypatch.setattr(_queue, "get_queue", lambda: FakeQueue())
    monkeypatch.setattr(
        _queue,
        "enqueue_for_task",
        lambda task_id: {"enqueued": True, "job_id": f"fixhub-task-{task_id}"},
    )
    from datetime import timedelta

    from app.db.database import utcnow

    # The queue clock starts at the enqueue attempt, and automatic retries
    # respect the backoff window: this is the state one wait later.
    earlier = utcnow() - timedelta(minutes=5)
    task.created_at = earlier
    task.queued_at = earlier
    task.queue_attempt_at = earlier
    db.commit()

    out = reconciler.requeue_orphaned()
    assert out["ok"] is True
    assert out["requeued"] == 1
    db.expire_all()
    recovered = db.query(Task).one()
    assert recovered.error == ""
    assert recovered.queue_job_id == f"fixhub-task-{recovered.id}"
    assert (
        db.query(TaskEvent)
        .filter(TaskEvent.task_id == recovered.id, TaskEvent.type == "QUEUE_RETRIED")
        .count()
        == 1
    )


# 9 -------------------------------------------------------------------------
def test_task_belongs_to_the_user_who_owns_the_repository(db, monkeypatch):
    """Two accounts, one installation: the repository owner gets the task."""
    first = _owner(db, email="first@example.com", repo="acme/demo")
    second = make_user(db, email="second@example.com")
    # Same installation shared by a second FixHub account (unique key is
    # (user_id, installation_id), so this is a normal multi-user setup).
    db.add(
        GitHubConnection(
            user_id=second.id, installation_id="555", github_user_id=9999
        )
    )
    db.commit()
    _enqueue_ok(monkeypatch)
    c = TestClient(app)

    r = _post(c, _workflow(), "pipe-own", "workflow_run")

    task = db.query(Task).filter(Task.id == r.json()["task_id"]).one()
    assert task.owner_id == first.id


def test_ambiguous_installation_without_owner_is_rejected(db, monkeypatch):
    """Never assign a task to an arbitrary one of two connected accounts."""
    repo_user = make_user(db, email="repo@example.com")
    db.add(Repository(github_full_name="acme/demo", installation_id="555"))
    db.add(
        GitHubConnection(user_id=repo_user.id, installation_id="555", github_user_id=1)
    )
    other = make_user(db, email="other2@example.com")
    db.add(
        GitHubConnection(user_id=other.id, installation_id="555", github_user_id=2)
    )
    db.commit()
    _enqueue_ok(monkeypatch)
    c = TestClient(app)

    r = _post(c, _workflow(), "pipe-amb", "workflow_run")

    assert r.status_code == 422
    assert r.json()["reason"] == "unconnected_installation"
    assert db.query(Task).count() == 0


# 10 ------------------------------------------------------------------------
def test_api_tasks_returns_the_ci_task_only_to_its_owner(db, monkeypatch):
    owner = _owner(db)
    outsider = make_user(db, email="outsider@example.com")
    _enqueue_ok(monkeypatch)
    c = TestClient(app)
    created = _post(c, _workflow(), "pipe-api", "workflow_run").json()

    owner_c = TestClient(app)
    owner_c.cookies.update(session_cookies(db, owner))
    listed = owner_c.get("/api/tasks").json()
    assert [t["id"] for t in listed] == [created["task_id"]]
    assert listed[0]["trigger_type"] == "ci"

    other_c = TestClient(app)
    other_c.cookies.update(session_cookies(db, outsider))
    assert other_c.get("/api/tasks").json() == []
    assert other_c.get(f"/api/tasks/{created['task_id']}").status_code == 404


# 11 ------------------------------------------------------------------------
def test_fixhub_repair_branch_failure_is_left_to_the_watcher(db, monkeypatch):
    _owner(db)
    _enqueue_ok(monkeypatch)
    c = TestClient(app)

    r = _post(
        c,
        _workflow(branch="fixhub-fixes/ci-abc-task-4", sha="repairsha"),
        "pipe-repair",
        "workflow_run",
    )

    assert r.status_code == 200
    assert r.json()["outcome"] == "ignored"
    assert r.json()["reason"] == "fixhub_branch"
    assert db.query(Task).count() == 0
    assert _delivery(db, "pipe-repair").reason == "fixhub_branch"


# 12 ------------------------------------------------------------------------
def test_missing_webhook_secret_is_reported_as_misconfiguration(db, monkeypatch):
    """An unset secret is not a spoofed signature; say so instead of 401."""
    _owner(db)
    monkeypatch.setattr(settings, "GITHUB_WEBHOOK_SECRET", "")
    c = TestClient(app)

    r = _post(c, _workflow(), "pipe-nosecret", "workflow_run")

    assert r.status_code == 503
    assert r.json()["outcome"] == "misconfigured"
    assert r.json()["reason"] == "webhook_secret_missing"
    assert db.query(Task).count() == 0
    assert db.query(WebhookDelivery).count() == 0


def test_wrong_secret_still_returns_401(db):
    _owner(db)
    c = TestClient(app)

    r = _post(c, _workflow(), "pipe-badsecret", "workflow_run", secret="not-it")

    assert r.status_code == 401
    assert r.json()["reason"] == "bad_signature"
    assert db.query(Task).count() == 0


# Diagnostics ---------------------------------------------------------------
def _admin(db, email="admin@example.com"):
    user = make_user(db, email=email)
    user.is_admin = True
    db.commit()
    return user


def test_admin_diagnostics_explains_the_pipeline_without_secrets(db, monkeypatch):
    import app.tasks.queue as _queue

    _owner(db)
    _enqueue_ok(monkeypatch)
    monkeypatch.setattr(
        _queue,
        "queue_health",
        lambda: {
            "ok": True,
            "queue": "fixhub",
            "count": 0,
            "workers": 1,
            "db_queued": 0,
            "db_queued_stale": 0,
            "redis_url": "redis://user:secret@host:6379/0",
        },
    )
    c = TestClient(app)
    _post(c, _workflow(), "diag-1", "workflow_run")
    _post(c, _workflow(conclusion="success"), "diag-2", "workflow_run")

    admin = _admin(db)
    admin_c = TestClient(app)
    admin_c.cookies.update(session_cookies(db, admin))
    r = admin_c.get("/api/admin/diagnostics")

    assert r.status_code == 200, r.text
    body = r.json()
    assert body["database"]["ok"] is True
    assert body["queue"]["workers"] == 1
    assert body["webhook"]["secret_configured"] is True
    assert [d["delivery_id"] for d in body["webhook"]["recent"]][:2] == [
        "diag-2",
        "diag-1",
    ]
    assert body["webhook"]["recent"][1]["outcome"] == "task_created"
    assert body["webhook"]["recent"][0]["outcome"] == "ignored"
    assert body["tasks"]["enqueue_failures"] == []
    assert "secret" not in json.dumps(body["queue"]).lower()
    assert "redis://" not in json.dumps(body)


def test_diagnostics_is_admin_only(db):
    user = make_user(db, email="plain@example.com")
    c = TestClient(app)
    c.cookies.update(session_cookies(db, user))

    assert c.get("/api/admin/diagnostics").status_code == 403
    assert c.get("/api/queue/health").status_code == 403


def test_queue_status_is_safe_for_any_signed_in_user(db, monkeypatch):
    import app.tasks.queue as _queue

    user = make_user(db, email="plain2@example.com")
    monkeypatch.setattr(
        _queue,
        "queue_health",
        lambda: {
            "ok": True,
            "queue": "fixhub",
            "count": 3,
            "workers": 1,
            "db_queued": 3,
            "db_queued_stale": 1,
            "redis_url": "redis://user:secret@host:6379/0",
        },
    )
    c = TestClient(app)
    c.cookies.update(session_cookies(db, user))

    r = c.get("/api/queue/status")

    assert r.status_code == 200
    body = r.json()
    assert body == {
        "ok": True,
        "workers": 1,
        "count": 3,
        "db_queued": 3,
        "db_queued_stale": 1,
        # Readiness fields: unreadable here, so they stay null (never a guess).
        "workers_ready": None,
        "workers_registered": None,
        "workers_stale": None,
        "workers_busy": None,
        "workers_other_queue": None,
        "worker_heartbeat": None,
        "queue_key": None,
        "cutoff_at": None,
    }
    # No credentials may ever leak through the status endpoint.
    assert "secret" not in r.text


@pytest.mark.parametrize("event", ["push", "installation"])
def test_unhandled_events_are_recorded_as_ignored(db, monkeypatch, event):
    _owner(db)
    _enqueue_ok(monkeypatch)
    c = TestClient(app)

    r = _post(c, {"action": "created"}, f"ev-{event}", event)

    assert r.status_code == 200
    assert r.json()["outcome"] == "ignored"
    assert _delivery(db, f"ev-{event}").reason == "unsupported_event"
