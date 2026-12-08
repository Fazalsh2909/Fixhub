"""Multi-agent API: owner-scoped reads and bounded controls."""
from fastapi.testclient import TestClient

from app.db.models import AgentAssignment, AgentEvent, AgentRun, ExecutionPlan, Task
from app.main import app
from app.orchestration import state_machine as _sm
from tests.conftest import make_user, session_cookies


def _seed(db, owner, *, status="AGENTS_RUNNING"):
    task = Task(
        repository="acme/app",
        trigger_type="issue",
        issue_number=12,
        issue_title="pagination returns the wrong page",
        issue_body="page 2 repeats page 1",
        status="RUNNING",
        owner_id=owner.id,
    )
    db.add(task)
    db.commit()
    db.refresh(task)
    run = _sm.get_or_create(db, task.id)
    for step in ("ORCHESTRATING", "PLANNED", "AGENTS_RUNNING"):
        _sm.transition(db, run, step)
    assignment = AgentAssignment(
        task_id=task.id,
        orchestration_id=run.id,
        agent_type="issue_fixer",
        objective="Fix the pagination offset in the list endpoint",
        scope_json='{"allowed_paths": ["**"], "forbidden_paths": [".env"]}',
        acceptance_json='["page 2 shows the next records"]',
        dependencies_json="[]",
        budget_json='{"max_model_calls": 20}',
        base_commit="a" * 40,
        status="COMPLETED" if status != "AGENTS_RUNNING" else "RUNNING",
        revision=0,
        dedupe_key="issue_fixer-1",
    )
    db.add(assignment)
    db.add(
        ExecutionPlan(
            task_id=task.id,
            orchestration_id=run.id,
            version=1,
            plan_json='{"steps": [{"agent_type": "issue_fixer", "key": "issue_fixer-1"}], "skipped": []}',
            status="ACTIVE",
        )
    )
    db.commit()
    db.refresh(assignment)
    agent_run = AgentRun(
        task_id=task.id,
        orchestration_id=run.id,
        assignment_id=assignment.id,
        agent_type="issue_fixer",
        role="implementer",
        status="COMPLETED",
        model_calls=3,
        tool_calls=5,
        input_tokens=1200,
        output_tokens=300,
        summary="fixed the offset",
    )
    db.add(agent_run)
    db.commit()
    db.refresh(agent_run)
    db.add(
        AgentEvent(
            task_id=task.id,
            agent_run_id=agent_run.id,
            assignment_id=assignment.id,
            type="TOOL_CALL",
            data_json='{"tool": "run_command"}',
        )
    )
    db.commit()
    return task, run, assignment, agent_run


def test_task_agent_view_is_owner_scoped(db):
    owner = make_user(db, email="owner@example.com")
    other = make_user(db, email="other@example.com")
    task, run, assignment, agent_run = _seed(db, owner)
    client = TestClient(app)

    response = client.get(f"/api/tasks/{task.id}/agents")
    assert response.status_code in (401, 403)

    cookies = session_cookies(db, owner)
    response = client.get(f"/api/tasks/{task.id}/agents", cookies=cookies)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["enabled"] is True
    assert body["run"]["status"] == "AGENTS_RUNNING"
    assert [a["agent_type"] for a in body["assignments"]] == ["issue_fixer"]
    assert body["plan"]["steps"][0]["agent_type"] == "issue_fixer"
    assert body["totals"]["model_calls"] == 3

    plan = client.get(f"/api/tasks/{task.id}/agents/plan", cookies=cookies).json()
    assert plan["version"] == 1

    events = client.get(f"/api/tasks/{task.id}/agents/events", cookies=cookies).json()
    assert events["events"][0]["type"] == "TOOL_CALL"

    detail = client.get(f"/api/agents/runs/{agent_run.id}", cookies=cookies)
    assert detail.status_code == 200, detail.text
    assert detail.json()["run"]["tool_calls"] == 5

    # Another user's task is indistinguishable from a missing one.
    other_cookies = session_cookies(db, other)
    assert (
        client.get(f"/api/tasks/{task.id}/agents", cookies=other_cookies).status_code
        == 404
    )
    assert (
        client.get(f"/api/agents/runs/{agent_run.id}", cookies=other_cookies).status_code
        == 404
    )


def test_cancel_only_affects_a_live_assignment(db):
    owner = make_user(db, email="cancel@example.com")
    task, run, assignment, _ = _seed(db, owner, status="AGENT_REVIEW")
    cookies = session_cookies(db, owner)
    client = TestClient(app)

    done = client.post(
        f"/api/tasks/{task.id}/agents/assignments/{assignment.id}/cancel",
        cookies=cookies,
    )
    assert done.status_code == 200, done.text
    assert done.json()["cancelled"] is False

    assignment.status = "RUNNING"
    db.commit()
    cancelled = client.post(
        f"/api/tasks/{task.id}/agents/assignments/{assignment.id}/cancel",
        cookies=cookies,
    )
    assert cancelled.status_code == 200, cancelled.text
    assert cancelled.json()["cancelled"] is True
    db.expire_all()
    assert (
        db.query(Task).filter(Task.id == task.id).one().cancel_requested == 1
    )


def test_retry_refuses_a_running_task(db):
    owner = make_user(db, email="retry@example.com")
    task, run, assignment, _ = _seed(db, owner)
    cookies = session_cookies(db, owner)
    client = TestClient(app)

    response = client.post(
        f"/api/tasks/{task.id}/agents/assignments/{assignment.id}/retry",
        cookies=cookies,
    )
    assert response.status_code == 200, response.text
    assert response.json()["retried"] is False
    assert "not retryable" in response.json()["reason"]


def test_escalate_hands_the_task_to_a_human(db):
    owner = make_user(db, email="escalate@example.com")
    task, run, assignment, _ = _seed(db, owner)
    cookies = session_cookies(db, owner)
    client = TestClient(app)

    response = client.post(f"/api/tasks/{task.id}/agents/escalate", cookies=cookies)
    assert response.status_code == 200, response.text
    assert response.json()["escalated"] is True
    db.expire_all()
    row = db.query(Task).filter(Task.id == task.id).one()
    assert row.status == "NEEDS_REVIEW"
    assert row.cancel_requested == 1
    orchestration = _sm.get_or_create(db, task.id)
    assert orchestration.status == "NEEDS_HUMAN"


def test_view_is_disabled_for_a_single_agent_task(db):
    owner = make_user(db, email="single@example.com")
    task = Task(
        repository="acme/app",
        trigger_type="issue",
        status="COMPLETED",
        owner_id=owner.id,
    )
    db.add(task)
    db.commit()
    cookies = session_cookies(db, owner)
    body = TestClient(app).get(f"/api/tasks/{task.id}/agents", cookies=cookies).json()
    assert body["enabled"] is False
    assert body["status"] == ""
