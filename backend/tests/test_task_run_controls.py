"""Run / Retry controls for POST /api/tasks/{id}/run.

Contract under test:
- QUEUED tasks enqueue without a status change.
- FAILED/BLOCKED/CANCELLED/NEEDS_REVIEW retry through the atomic CAS into
  QUEUED, with the browser actor persisted before enqueue.
- RUNNING never creates a duplicate execution.
- AWAITING_CI and COMPLETED are refused with 409.
- Redis failure after the CAS leaves the row QUEUED (recoverable by the
  reconciler) and never reports a successful run.
- GitHub authorization is checked before any re-queue or enqueue.
- Cross-origin requests are rejected by CSRF, other owners get 404.
"""

from fastapi.testclient import TestClient

import app.github.install as _install
from app.db.models import Repository, Task
from app.main import app
from tests.conftest import make_github_identity, make_user, session_cookies

IID = "run-controls"
FULL = "acme/run-controls"
TOKEN = "ghu-run-controls"
GH_ID = 4200


def _seed(db, monkeypatch, *, login="run-owner", email=None):
    from app.github import client as _gh

    u = make_user(db, email=email or f"{login}@example.com")
    make_github_identity(
        db, u, github_user_id=GH_ID, login=login, installations=(IID,), token=TOKEN
    )
    db.add(
        Repository(
            github_full_name=FULL,
            installation_id=IID,
            owner_id=u.id,
            github_user_id=GH_ID,
        )
    )
    db.commit()

    def _installs(*, token):
        return [{"id": IID, "account": "auth-owner", "type": "User"}] if token == TOKEN else []

    def _repos(*, token, installation_id):
        if token != TOKEN or str(installation_id) != IID:
            return []
        return [{"full_name": FULL, "private": True}]

    monkeypatch.setattr(_gh, "list_user_installations", _installs)
    monkeypatch.setattr(_gh, "list_user_installation_repos", _repos)
    return u


def _task(db, user, *, status="FAILED", issue_number=1, **kw):
    t = Task(
        repository=FULL,
        owner_id=user.id,
        trigger_type=kw.pop("trigger_type", "issue"),
        issue_number=issue_number,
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


def _enqueue_ok(monkeypatch):
    from app.tasks import queue as _queue

    calls = []

    def _enqueue(task_id):
        calls.append(task_id)
        return {"enqueued": True, "job_id": f"job-{task_id}"}

    monkeypatch.setattr(_queue, "enqueue_for_task", _enqueue)
    return calls


def _enqueue_bomb(monkeypatch):
    from app.tasks import queue as _queue

    def _enqueue(task_id):
        raise AssertionError("refused run must not enqueue")

    monkeypatch.setattr(_queue, "enqueue_for_task", _enqueue)


# --- QUEUED -------------------------------------------------------------------


def test_queued_task_enqueues_without_status_change(db, monkeypatch):
    u = _seed(db, monkeypatch)
    t = _task(db, u, status="QUEUED", error="still waiting")
    calls = _enqueue_ok(monkeypatch)
    c = TestClient(app)

    r = c.post(f"/api/tasks/{t.id}/run", cookies=session_cookies(db, u))
    assert r.status_code == 200, r.text
    assert r.json() == {"task_id": t.id, "queued": True, "job_id": f"job-{t.id}"}
    assert calls == [t.id]

    row = _reload(db, t.id)
    assert row.status == "QUEUED"  # claim happens in the worker, never here
    assert row.run_origin == "user"
    assert row.run_actor_id == u.id


# --- retry from every supported terminal state --------------------------------


def _retry_case(db, monkeypatch, status, issue_number):
    u = _seed(db, monkeypatch, login=f"retry-{status.lower()}")
    t = _task(
        db,
        u,
        status=status,
        issue_number=issue_number,
        error="previous failure",
        branch="fixhub-fixes/issue-x",
        commit_sha="abc123",
    )
    calls = _enqueue_ok(monkeypatch)
    c = TestClient(app)
    r = c.post(f"/api/tasks/{t.id}/run", cookies=session_cookies(db, u))
    assert r.status_code == 200, r.text
    assert r.json()["queued"] is True
    assert calls == [t.id]
    row = _reload(db, t.id)
    assert row.status == "QUEUED"
    assert row.error == ""
    assert row.claimed_by in ("", None)
    assert row.run_origin == "user"
    assert row.run_actor_id == u.id
    assert row.active_issue_key.startswith("issue:")
    return row


def test_failed_task_retries(db, monkeypatch):
    _retry_case(db, monkeypatch, "FAILED", 101)


def test_blocked_task_retries(db, monkeypatch):
    _retry_case(db, monkeypatch, "BLOCKED", 102)


def test_cancelled_task_retries(db, monkeypatch):
    _retry_case(db, monkeypatch, "CANCELLED", 103)


def test_needs_review_task_retries_without_approval(db, monkeypatch):
    row = _retry_case(db, monkeypatch, "NEEDS_REVIEW", 104)
    # Retry resumes execution only: nothing is approved or published.
    assert row.pr_number is None
    assert row.pr_url in ("", None)


# --- invalid transitions --------------------------------------------------------


def test_completed_task_is_refused(db, monkeypatch):
    u = _seed(db, monkeypatch)
    t = _task(db, u, status="COMPLETED", issue_number=105)
    _enqueue_bomb(monkeypatch)
    r = TestClient(app).post(f"/api/tasks/{t.id}/run", cookies=session_cookies(db, u))
    assert r.status_code == 409, r.text
    assert r.json()["queued"] is False
    assert _reload(db, t.id).status == "COMPLETED"


def test_awaiting_ci_task_is_refused_with_repair_hint(db, monkeypatch):
    u = _seed(db, monkeypatch)
    t = _task(db, u, status="AWAITING_CI", issue_number=106)
    _enqueue_bomb(monkeypatch)
    r = TestClient(app).post(f"/api/tasks/{t.id}/run", cookies=session_cookies(db, u))
    assert r.status_code == 409, r.text
    assert "repaired automatically" in r.json()["error"]
    assert _reload(db, t.id).status == "AWAITING_CI"


# --- duplicate execution prevention ---------------------------------------------


def test_running_task_never_enqueues_a_duplicate(db, monkeypatch):
    """RUNNING still goes through enqueue_for_task (so a lost job can be
    re-driven), whose deterministic job id collapses to the live job. The
    endpoint itself never marks the row RUNNING."""
    from app.tasks import queue as _queue

    u = _seed(db, monkeypatch)
    t = _task(db, u, status="RUNNING", issue_number=107)
    seen = []

    def _enqueue(task_id):
        seen.append(task_id)
        return {"enqueued": True, "job_id": "existing", "duplicate": True}

    monkeypatch.setattr(_queue, "enqueue_for_task", _enqueue)
    r = TestClient(app).post(f"/api/tasks/{t.id}/run", cookies=session_cookies(db, u))
    assert r.status_code == 200, r.text
    assert r.json()["queued"] is True
    assert seen == [t.id]
    assert _reload(db, t.id).status == "RUNNING"


def test_double_run_collapses_to_one_job(db, monkeypatch):
    """Two rapid POSTs for one QUEUED task both succeed, but the deterministic
    job id means Redis holds one job. The recorder proves both calls reach the
    enqueue boundary; the dedupe itself is covered by test_queue.py."""
    u = _seed(db, monkeypatch)
    t = _task(db, u, status="FAILED", issue_number=108)
    calls = _enqueue_ok(monkeypatch)
    c = TestClient(app)
    cookies = session_cookies(db, u)

    r1 = c.post(f"/api/tasks/{t.id}/run", cookies=cookies)
    r2 = c.post(f"/api/tasks/{t.id}/run", cookies=cookies)
    assert r1.status_code == 200 and r2.status_code == 200
    assert r1.json()["queued"] is True and r2.json()["queued"] is True
    # Second call: status is QUEUED now, so it takes the enqueue-only path.
    assert calls == [t.id, t.id]
    assert _reload(db, t.id).status == "QUEUED"


# --- GitHub authorization --------------------------------------------------------


def test_github_authorization_rejection_blocks_retry(db, monkeypatch):
    from app.github import client as _gh

    u = _seed(db, monkeypatch)
    t = _task(db, u, status="FAILED", issue_number=109, error="old")
    monkeypatch.setattr(_gh, "list_user_installations", lambda *, token: [])
    _enqueue_bomb(monkeypatch)

    r = TestClient(app).post(f"/api/tasks/{t.id}/run", cookies=session_cookies(db, u))
    assert r.status_code == 400, r.text
    body = r.json()
    assert body["queued"] is False
    assert body["github_authorization_required"] is True
    assert body["start_url"] == _install.INSTALL_START_URL
    row = _reload(db, t.id)
    assert row.status == "FAILED"  # never re-queued
    assert row.error == "old"


def test_github_authorization_rejection_blocks_queued_run(db, monkeypatch):
    from app.github import client as _gh

    u = _seed(db, monkeypatch)
    t = _task(db, u, status="QUEUED", issue_number=110)
    monkeypatch.setattr(_gh, "list_user_installation_repos", lambda *, token, installation_id: [])
    _enqueue_bomb(monkeypatch)

    r = TestClient(app).post(f"/api/tasks/{t.id}/run", cookies=session_cookies(db, u))
    assert r.status_code == 400, r.text
    assert r.json()["github_authorization_required"] is True
    row = _reload(db, t.id)
    assert row.status == "QUEUED"
    # Provenance is stamped only after the authorization check passes, so a
    # refused browser run leaves the automation origin untouched.
    assert row.run_origin == "automation"
    assert row.run_actor_id is None


# --- Redis failure and recovery ---------------------------------------------------


def test_redis_failure_after_cas_leaves_recoverable_queued_row(db, monkeypatch):
    from app.tasks import queue as _queue
    from app.tasks import reconciler as _reconciler

    u = _seed(db, monkeypatch)
    t = _task(db, u, status="FAILED", issue_number=111, error="old failure")
    monkeypatch.setattr(
        _queue,
        "enqueue_for_task",
        lambda task_id: {
            "enqueued": False,
            "error": "redis unavailable (worker not running?)",
        },
    )
    r = TestClient(app).post(f"/api/tasks/{t.id}/run", cookies=session_cookies(db, u))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["queued"] is False  # never presented as a successful run
    assert "redis" in body["error"].lower()

    row = _reload(db, t.id)
    assert row.status == "QUEUED"  # recoverable by the reconciler / next Run

    # The reconciler re-enqueues the orphaned row once Redis is back: it finds
    # no live job for the deterministic id, then enqueues a fresh one.
    import app.tasks.queue as _q

    class _FakeQueue:
        def fetch_job(self, job_id):
            return None

        def __len__(self):
            return 0

    monkeypatch.setattr(_q, "get_queue", lambda: _FakeQueue())
    monkeypatch.setattr(
        _queue,
        "enqueue_for_task",
        lambda task_id: {"enqueued": True, "job_id": "job-111"},
    )
    out = _reconciler.requeue_orphaned(grace_s=0)
    assert out["ok"] is True
    assert t.id in out["task_ids"]


def test_concurrency_limit_is_429_and_row_stays_queued(db, monkeypatch):
    from app.tasks import queue as _queue

    u = _seed(db, monkeypatch)
    t = _task(db, u, status="FAILED", issue_number=112)
    monkeypatch.setattr(
        _queue,
        "enqueue_for_task",
        lambda task_id: {
            "enqueued": False,
            "error": "global concurrency limit reached",
            "limited": True,
        },
    )
    r = TestClient(app).post(f"/api/tasks/{t.id}/run", cookies=session_cookies(db, u))
    assert r.status_code == 429, r.text
    assert r.json()["queued"] is False
    assert _reload(db, t.id).status == "QUEUED"


# --- ownership and CSRF -----------------------------------------------------------


def test_other_users_task_is_404(db, monkeypatch):
    u = _seed(db, monkeypatch)
    t = _task(db, u, status="FAILED", issue_number=113)
    other = make_user(db, email="intruder-run@example.com")
    _enqueue_bomb(monkeypatch)

    r = TestClient(app).post(f"/api/tasks/{t.id}/run", cookies=session_cookies(db, other))
    assert r.status_code == 404, r.text
    assert _reload(db, t.id).status == "FAILED"


def test_cross_origin_request_is_rejected_by_csrf(db, monkeypatch):
    u = _seed(db, monkeypatch)
    t = _task(db, u, status="QUEUED", issue_number=114)
    _enqueue_bomb(monkeypatch)

    r = TestClient(app).post(
        f"/api/tasks/{t.id}/run",
        cookies=session_cookies(db, u),
        headers={"Origin": "https://attacker.example"},
    )
    assert r.status_code == 403, r.text
    assert _reload(db, t.id).status == "QUEUED"
