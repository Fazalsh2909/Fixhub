"""Stop button: POST /api/tasks/{id}/stop.

Contract under test:
- a QUEUED task is cancelled and its pending RQ jobs are removed, so it can
  never start later;
- a RUNNING task is stopped through the durable cancel flag; if the worker
  does not end it in time, the started job is force-stopped and the database
  state is finalized here;
- job ids of OTHER tasks are never touched;
- a stopped task is never re-enqueued by the reconciler or claimed by a
  worker (no silent restart);
- stopping is idempotent: a repeat stop is a no-op (`already_terminal`),
  and a stop racing a claim leaves exactly one CANCELLED end state;
- only the task owner may stop (404 otherwise); CSRF is enforced.
"""

from fastapi.testclient import TestClient

from app.db.models import AgentAssignment, AgentRun, OrchestrationRun, Task, TaskEvent
from app.main import app
from tests.conftest import make_user, session_cookies


def _task(db, user, *, status="QUEUED", **kw):
    t = Task(
        repository=kw.pop("repository", "acme/stop"),
        owner_id=user.id,
        trigger_type=kw.pop("trigger_type", "issue"),
        issue_number=kw.pop("issue_number", 1),
        issue_title="t",
        issue_body="b",
        status=status,
        **kw,
    )
    db.add(t)
    db.commit()
    db.refresh(t)
    return t


def _reload(db, task_id):
    db.expire_all()
    return db.query(Task).filter(Task.id == task_id).first()


def _events(db, task_id, type_="STOP_REQUESTED"):
    db.expire_all()
    return (
        db.query(TaskEvent)
        .filter(TaskEvent.task_id == task_id, TaskEvent.type == type_)
        .count()
    )


class _FakeJob:
    """Minimal RQ job double: only the surface the stop path uses."""

    def __init__(self, job_id, status="queued"):
        self.id = job_id
        self._status = status
        self.cancelled = False
        self.deleted = False
        self.worker_name = "worker-1" if status == "started" else ""

    def get_status(self, refresh=True):
        return self._status

    def cancel(self):
        self.cancelled = True
        self._status = "canceled"

    def delete(self):
        self.deleted = True
        self._status = "deleted"


class _FakeQueue:
    """In-memory queue stand-in with the registry attributes job_state reads."""

    def __init__(self, jobs=None):
        self.jobs = dict(jobs or {})
        self.started_job_registry = self
        self.scheduled_job_registry = self
        self.deferred_job_registry = self

    def fetch_job(self, job_id):
        return self.jobs.get(job_id)

    def get_expiration_time(self, job):
        return None

    def __len__(self):
        return len(self.jobs)


def _fake_queue(monkeypatch, jobs):
    from app.tasks import queue as _queue

    q = _FakeQueue(jobs)
    monkeypatch.setattr(_queue, "get_queue", lambda: q)
    return q


def _no_redis_wait(monkeypatch):
    """Keep the graceful/force waits instant: the fake worker ends at once."""
    from app.config import settings

    monkeypatch.setattr(settings, "TASK_STOP_GRACE_S", 0.05)
    monkeypatch.setattr(settings, "TASK_STOP_FORCE_WAIT_S", 0.05)


# --- QUEUED -------------------------------------------------------------------


def test_stop_queued_task_cancels_pending_job_and_task(db, monkeypatch):
    u = make_user(db, email="stop-queued@example.com")
    other = make_user(db, email="stop-queued-other@example.com")
    t = _task(db, u, status="QUEUED", issue_number=201)
    mine = _FakeJob(f"fixhub-task-{t.id}", "queued")
    unaffected = _FakeJob("fixhub-task-999999", "queued")
    q = _fake_queue(monkeypatch, {mine.id: mine, unaffected.id: unaffected})

    r = TestClient(app).post(f"/api/tasks/{t.id}/stop", cookies=session_cookies(db, u))

    assert r.status_code == 200, r.text
    body = r.json()
    assert body["stopped"] is True
    assert body["status"] == "CANCELLED"
    assert body["forced"] is False
    assert body["jobs_cancelled"] >= 1
    assert mine.cancelled is True
    # Unrelated work is untouched.
    assert unaffected.cancelled is False
    assert q.jobs[unaffected.id].deleted is False

    row = _reload(db, t.id)
    assert row.status == "CANCELLED"
    assert row.cancel_requested == 1
    assert row.dedupe_key is None
    assert _events(db, t.id) == 1
    assert _events(db, t.id, "CANCELLED") == 1


def test_stop_queued_task_without_redis_still_cancels_row(db, monkeypatch):
    """Redis down must not leave a stoppable task QUEUED: the cancel flag plus
    the terminal state are the durable record, and the reconciler skips them."""
    from app.tasks import queue as _queue

    u = make_user(db, email="stop-noredis@example.com")
    t = _task(db, u, status="QUEUED", issue_number=202)
    monkeypatch.setattr(_queue, "get_queue", lambda: None)

    r = TestClient(app).post(f"/api/tasks/{t.id}/stop", cookies=session_cookies(db, u))

    assert r.status_code == 200, r.text
    assert r.json()["status"] == "CANCELLED"
    assert _reload(db, t.id).status == "CANCELLED"


def test_stopped_queued_task_is_never_reenqueued(db, monkeypatch):
    """The reconciler must skip a stopped task even with Redis back."""
    from app.tasks import queue as _queue
    from app.tasks import reconciler as _reconciler

    u = make_user(db, email="stop-no-requeue@example.com")
    t = _task(db, u, status="QUEUED", issue_number=203)
    _fake_queue(monkeypatch, {})
    enqueued = []
    monkeypatch.setattr(
        _queue,
        "enqueue_for_task",
        lambda task_id: enqueued.append(task_id) or {"enqueued": True, "job_id": "x"},
    )
    # The repo must look connected for the reconciler to consider the row at all.
    from app.db.models import Repository

    db.add(
        Repository(
            github_full_name="acme/stop", installation_id="inst-stop", owner_id=u.id
        )
    )
    db.commit()

    r = TestClient(app).post(f"/api/tasks/{t.id}/stop", cookies=session_cookies(db, u))
    assert r.status_code == 200, r.text
    assert _reload(db, t.id).status == "CANCELLED"

    out = _reconciler.requeue_orphaned(grace_s=0)
    assert out["ok"] is True
    assert t.id not in (out.get("task_ids") or [])
    assert enqueued == []


def test_stop_deferred_and_scheduled_jobs_are_cancelled(db, monkeypatch):
    u = make_user(db, email="stop-deferred@example.com")
    t = _task(db, u, status="QUEUED", issue_number=204)
    deferred = _FakeJob(f"fixhub-task-{t.id}", "deferred")
    _fake_queue(monkeypatch, {deferred.id: deferred})

    r = TestClient(app).post(f"/api/tasks/{t.id}/stop", cookies=session_cookies(db, u))

    assert r.status_code == 200, r.text
    assert deferred.cancelled is True
    assert _reload(db, t.id).status == "CANCELLED"


# --- RUNNING ------------------------------------------------------------------


def test_stop_running_task_ends_gracefully_without_force(db, monkeypatch):
    """A worker that observes the cancel flag ends the run itself: no force."""
    from app.tasks import service as _svc

    u = make_user(db, email="stop-running@example.com")
    t = _task(db, u, status="RUNNING", issue_number=205)
    job = _FakeJob(f"fixhub-task-{t.id}", "started")
    _fake_queue(monkeypatch, {job.id: job})
    _no_redis_wait(monkeypatch)

    def _worker_ends(task_id, *, timeout_s, poll_s=0.25):
        # Simulate the worker loop: it sees the flag and writes CANCELLED.
        s = _svc.SessionLocal()
        try:
            row = s.query(Task).filter(Task.id == task_id).first()
            row.status = "CANCELLED"
            row.error = "stopped by user"
            s.commit()
        finally:
            s.close()
        return "CANCELLED"

    monkeypatch.setattr(_svc, "_wait_for_stop_finalization", _worker_ends)
    force_calls = []
    monkeypatch.setattr(
        _svc._queue if hasattr(_svc, "_queue") else __import__("app.tasks.queue", fromlist=["queue"]),
        "request_stop_started_job",
        lambda q, job_id: force_calls.append(job_id) or True,
    )

    r = TestClient(app).post(f"/api/tasks/{t.id}/stop", cookies=session_cookies(db, u))

    assert r.status_code == 200, r.text
    body = r.json()
    assert body["stopped"] is True
    assert body["forced"] is False
    assert body["status"] == "CANCELLED"
    assert force_calls == []
    row = _reload(db, t.id)
    assert row.status == "CANCELLED"
    assert row.cancel_requested == 1


def test_stop_running_task_forces_when_worker_does_not_end(db, monkeypatch):
    """Hung worker: the started job is force-stopped and the DB is finalized."""
    from app.tasks import queue as _queue
    from app.tasks import service as _svc

    u = make_user(db, email="stop-force@example.com")
    t = _task(db, u, status="RUNNING", issue_number=206)
    job = _FakeJob(f"fixhub-task-{t.id}", "started")
    _fake_queue(monkeypatch, {job.id: job})
    _no_redis_wait(monkeypatch)

    forced = []

    def _force(q, job_id):
        forced.append(job_id)
        return True

    monkeypatch.setattr(_queue, "request_stop_started_job", _force)
    # The worker never ends the run (hung), so both waits see RUNNING.
    monkeypatch.setattr(
        _svc, "_wait_for_stop_finalization", lambda task_id, *, timeout_s, poll_s=0.25: "RUNNING"
    )

    r = TestClient(app).post(f"/api/tasks/{t.id}/stop", cookies=session_cookies(db, u))

    assert r.status_code == 200, r.text
    body = r.json()
    assert body["stopped"] is True
    assert body["forced"] is True
    assert body["status"] == "CANCELLED"
    assert forced == [job.id]
    row = _reload(db, t.id)
    assert row.status == "CANCELLED"
    assert row.error == "stopped by user"
    assert _events(db, t.id) == 1


def test_crash_handler_does_not_relabel_a_user_stop_as_failure(db, monkeypatch):
    """job_failed must not overwrite a stop with FAILED."""
    from app.db.database import SessionLocal as _SL
    from app.tasks import queue as _queue

    u = make_user(db, email="stop-crash@example.com")
    t = _task(db, u, status="RUNNING", issue_number=207, cancel_requested=1)

    job = _FakeJob(f"fixhub-task-{t.id}", "started")
    job.args = (t.id,)
    _queue.job_failed(job, RuntimeError("killed"))

    row = _reload(db, t.id)
    assert row.status == "RUNNING"  # the stop endpoint owns the final state
    assert _events(db, t.id, "FAILED") == 0


# --- multiple active assignments ----------------------------------------------


def test_stop_cancels_all_active_assignments_and_runs(db, monkeypatch):
    u = make_user(db, email="stop-assignments@example.com")
    t = _task(db, u, status="RUNNING", issue_number=208)
    other_task = _task(db, u, status="RUNNING", issue_number=209, repository="acme/other")
    db.add_all(
        [
            AgentAssignment(task_id=t.id, agent_type="coder", status="RUNNING"),
            AgentAssignment(task_id=t.id, agent_type="reviewer", status="PENDING"),
            AgentAssignment(task_id=t.id, agent_type="done", status="COMPLETED"),
            AgentAssignment(task_id=other_task.id, agent_type="coder", status="RUNNING"),
            AgentRun(task_id=t.id, agent_type="coder", status="RUNNING"),
            AgentRun(task_id=t.id, agent_type="reviewer", status="QUEUED"),
            AgentRun(task_id=other_task.id, agent_type="coder", status="RUNNING"),
            OrchestrationRun(task_id=t.id, mode="multi", status="AGENTS_RUNNING"),
            OrchestrationRun(task_id=other_task.id, mode="multi", status="AGENTS_RUNNING"),
        ]
    )
    db.commit()
    _fake_queue(monkeypatch, {})
    _no_redis_wait(monkeypatch)
    from app.tasks import service as _svc

    monkeypatch.setattr(
        _svc, "_wait_for_stop_finalization", lambda task_id, *, timeout_s, poll_s=0.25: "RUNNING"
    )

    r = TestClient(app).post(f"/api/tasks/{t.id}/stop", cookies=session_cookies(db, u))

    assert r.status_code == 200, r.text
    body = r.json()
    assert body["assignments_cancelled"] == 2
    assert body["agent_runs_cancelled"] == 2
    assert body["orchestration_stopped"] is True

    db.expire_all()
    mine = (
        db.query(AgentAssignment)
        .filter(AgentAssignment.task_id == t.id, AgentAssignment.status == "CANCELLED")
        .count()
    )
    assert mine == 2
    done = (
        db.query(AgentAssignment)
        .filter(AgentAssignment.task_id == t.id, AgentAssignment.agent_type == "done")
        .one()
    )
    assert done.status == "COMPLETED"  # finished work keeps its state
    untouched = (
        db.query(AgentAssignment)
        .filter(AgentAssignment.task_id == other_task.id)
        .one()
    )
    assert untouched.status == "RUNNING"  # other task unaffected
    other_run = (
        db.query(AgentRun).filter(AgentRun.task_id == other_task.id).one()
    )
    assert other_run.status == "RUNNING"
    other_orch = (
        db.query(OrchestrationRun)
        .filter(OrchestrationRun.task_id == other_task.id)
        .one()
    )
    assert other_orch.status == "AGENTS_RUNNING"


# --- idempotence and races ----------------------------------------------------


def test_repeated_stop_is_idempotent(db, monkeypatch):
    u = make_user(db, email="stop-twice@example.com")
    t = _task(db, u, status="QUEUED", issue_number=210)
    job = _FakeJob(f"fixhub-task-{t.id}", "queued")
    _fake_queue(monkeypatch, {job.id: job})
    c = TestClient(app)
    cookies = session_cookies(db, u)

    r1 = c.post(f"/api/tasks/{t.id}/stop", cookies=cookies)
    r2 = c.post(f"/api/tasks/{t.id}/stop", cookies=cookies)
    r3 = c.post(f"/api/tasks/{t.id}/stop", cookies=cookies)

    assert r1.status_code == 200 and r2.status_code == 200 and r3.status_code == 200
    assert r1.json()["stopped"] is True
    assert r2.json()["stopped"] is False
    assert r2.json()["already_terminal"] is True
    assert r3.json()["already_terminal"] is True
    # Exactly one stop record and one terminal event.
    assert _events(db, t.id) == 1
    assert _events(db, t.id, "CANCELLED") == 1
    assert _reload(db, t.id).status == "CANCELLED"


def test_stop_racing_claim_leaves_one_cancelled_end_state(db, monkeypatch):
    """Stop claims the row first; a later worker claim must lose and the task
    must end CANCELLED exactly once (claim_task refuses flagged rows)."""
    from app.tasks.service import claim_task

    u = make_user(db, email="stop-race@example.com")
    t = _task(db, u, status="QUEUED", issue_number=211)
    _fake_queue(monkeypatch, {})

    r = TestClient(app).post(f"/api/tasks/{t.id}/stop", cookies=session_cookies(db, u))
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "CANCELLED"

    claimed = claim_task(db, t.id, worker_id="worker-race", job_id=f"fixhub-task-{t.id}")
    assert claimed is None
    row = _reload(db, t.id)
    assert row.status == "CANCELLED"
    assert _events(db, t.id, "CANCELLED") == 1


def test_stop_winning_over_a_late_claim_still_ends_cancelled(db, monkeypatch):
    """Claim lands first (RUNNING), stop second: the flag wins and the worker
    claim path reports CANCELLED without restarting execution."""
    from app.tasks.service import claim_task

    u = make_user(db, email="stop-race2@example.com")
    t = _task(db, u, status="QUEUED", issue_number=212)
    _fake_queue(monkeypatch, {})
    _no_redis_wait(monkeypatch)

    claimed = claim_task(db, t.id, worker_id="worker-early", job_id=f"fixhub-task-{t.id}")
    assert claimed is not None and claimed.status == "RUNNING"

    r = TestClient(app).post(f"/api/tasks/{t.id}/stop", cookies=session_cookies(db, u))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["stopped"] is True
    assert body["status"] == "CANCELLED"
    row = _reload(db, t.id)
    assert row.status == "CANCELLED"
    assert row.cancel_requested == 1


# --- permission and terminal states -------------------------------------------


def test_other_users_task_is_404_and_untouched(db, monkeypatch):
    u = make_user(db, email="stop-owner@example.com")
    intruder = make_user(db, email="stop-intruder@example.com")
    t = _task(db, u, status="QUEUED", issue_number=213)
    job = _FakeJob(f"fixhub-task-{t.id}", "queued")
    _fake_queue(monkeypatch, {job.id: job})

    r = TestClient(app).post(
        f"/api/tasks/{t.id}/stop", cookies=session_cookies(db, intruder)
    )

    assert r.status_code == 404, r.text
    assert job.cancelled is False
    row = _reload(db, t.id)
    assert row.status == "QUEUED"
    assert row.cancel_requested == 0
    assert _events(db, t.id) == 0


def test_cross_origin_stop_is_rejected_by_csrf(db, monkeypatch):
    u = make_user(db, email="stop-csrf@example.com")
    t = _task(db, u, status="QUEUED", issue_number=214)
    _fake_queue(monkeypatch, {})

    r = TestClient(app).post(
        f"/api/tasks/{t.id}/stop",
        cookies=session_cookies(db, u),
        headers={"Origin": "https://attacker.example"},
    )

    assert r.status_code == 403, r.text
    assert _reload(db, t.id).status == "QUEUED"


def test_stop_on_terminal_task_changes_nothing(db, monkeypatch):
    u = make_user(db, email="stop-terminal@example.com")
    t = _task(db, u, status="COMPLETED", issue_number=215)
    job = _FakeJob(f"fixhub-task-{t.id}", "queued")
    _fake_queue(monkeypatch, {job.id: job})

    r = TestClient(app).post(f"/api/tasks/{t.id}/stop", cookies=session_cookies(db, u))

    assert r.status_code == 200, r.text
    body = r.json()
    assert body["stopped"] is False
    assert body["already_terminal"] is True
    assert body["status"] == "COMPLETED"
    assert job.cancelled is False
    assert _events(db, t.id) == 0


def test_unauthenticated_stop_is_rejected(db, monkeypatch):
    u = make_user(db, email="stop-anon@example.com")
    t = _task(db, u, status="QUEUED", issue_number=216)
    _fake_queue(monkeypatch, {})

    r = TestClient(app).post(f"/api/tasks/{t.id}/stop")

    assert r.status_code == 401, r.text
    assert _reload(db, t.id).status == "QUEUED"
