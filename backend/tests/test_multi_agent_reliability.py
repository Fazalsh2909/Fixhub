"""Reliability: duplicate delivery, crashes, resumes, cancellation, budgets."""
import subprocess
from types import SimpleNamespace

from app.agents.contracts import ExecutionPlanSpec, PlanStep, Scope
from app.config import settings
from app.db.models import AgentAssignment, AgentRun, ExecutionPlan, Task
from app.orchestration import assignments as _assignments
from app.orchestration import service as _service
from app.orchestration import state_machine as _sm
from app.orchestration.planner import TaskProfile


def _task(db, **kw):
    row = Task(
        repository="acme/app",
        trigger_type="issue",
        issue_number=3,
        issue_title="list endpoint duplicates the first page",
        issue_body="page 2 repeats page 1",
        status="RUNNING",
        **kw,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


def _plan():
    return ExecutionPlanSpec(
        steps=(
            PlanStep(
                agent_type="issue_fixer",
                objective="Fix the pagination offset",
                acceptance_criteria=("page 2 shows the next records",),
                allowed_paths=("**",),
                key="issue_fixer-1",
            ),
        ),
        task_profile=TaskProfile(kind="application_bug").to_dict(),
    )


def test_assignment_creation_is_idempotent(db):
    task = _task(db)
    run = _sm.get_or_create(db, task.id)
    first = _assignments.create(
        db,
        task_id=task.id,
        orchestration_id=run.id,
        agent_type="issue_fixer",
        objective="Fix the pagination offset",
        scope=Scope(allowed_paths=("**",)),
        acceptance=("page 2 shows the next records",),
        tag="issue_fixer-1",
    )
    again = _assignments.create(
        db,
        task_id=task.id,
        orchestration_id=run.id,
        agent_type="issue_fixer",
        objective="Fix the pagination offset",
        scope=Scope(allowed_paths=("**",)),
        acceptance=("page 2 shows the next records",),
        tag="issue_fixer-1",
    )
    assert first.id == again.id
    assert db.query(AgentAssignment).filter_by(task_id=task.id).count() == 1


def test_materialising_the_same_plan_twice_adds_no_rows(db):
    task = _task(db)
    run = _sm.get_or_create(db, task.id)
    plan = _plan()
    first = _assignments.materialise(
        db,
        task_id=task.id,
        orchestration_id=run.id,
        plan=plan,
        base_commit="a" * 40,
    )
    second = _assignments.materialise(
        db,
        task_id=task.id,
        orchestration_id=run.id,
        plan=plan,
        base_commit="a" * 40,
    )
    assert [r.id for r in first] == [r.id for r in second]
    assert db.query(AgentAssignment).filter_by(task_id=task.id).count() == len(first)


def test_resume_returns_a_stranded_run_to_agents_running(db):
    task = _task(db)
    run = _sm.get_or_create(db, task.id)
    for step in ("ORCHESTRATING", "PLANNED", "AGENTS_RUNNING"):
        _sm.transition(db, run, step)
    # A worker died mid-verification: no declared edge goes back.
    for step in ("AGENT_REVIEW", "APPROVED_FOR_VERIFICATION", "VERIFYING"):
        _sm.transition(db, run, step)
    assert _sm.resume(db, run) is True
    db.refresh(run)
    assert run.status == "AGENTS_RUNNING"


def test_resume_never_revives_a_terminal_run(db):
    task = _task(db)
    run = _sm.get_or_create(db, task.id)
    _sm.transition(db, run, "ORCHESTRATING")
    _sm.transition(db, run, "FAILED", expect={"ORCHESTRATING"}, error="boom")
    assert _sm.resume(db, run) is False
    db.refresh(run)
    assert run.status == "FAILED"


def test_cancellation_stops_before_any_agent_runs(db, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "WORKSPACE_ROOT", str(tmp_path / "ws"))
    monkeypatch.setattr(settings, "ARTIFACT_ROOT", str(tmp_path / "art"))
    task = _task(db)
    outcome = _service.run_multi_agent(
        db,
        task=task,
        path=str(tmp_path),
        ctx=None,
        is_cancelled=lambda: True,
    )
    assert outcome.status == "CANCELLED"
    assert db.query(AgentRun).count() == 0


def test_a_terminal_orchestration_is_not_run_twice(db):
    task = _task(db)
    run = _sm.get_or_create(db, task.id)
    _sm.transition(db, run, "ORCHESTRATING")
    _sm.transition(db, run, "FAILED", expect={"ORCHESTRATING"}, error="first failure")

    outcome = _service.run_multi_agent(db, task=task, path=".", ctx=None)

    assert outcome.status == "FAILED"
    assert outcome.error == "first failure"
    assert db.query(AgentRun).count() == 0


def test_agent_budget_stops_a_runaway_agent():
    from app.agents import budgets, registry

    budget = budgets.AgentBudget(
        max_model_calls=2,
        max_tool_calls=2,
        max_runtime_s=30,
        max_tokens=1000,
        max_commands=2,
    )
    tracker = budgets.BudgetTracker(budget, now=lambda: 0.0)
    tracker.note_model_call()
    tracker.note_model_call()
    assert tracker.limit_reason()
    spec = registry.get("issue_fixer")
    assert budgets.budget_for(spec).max_model_calls > 0


def test_verification_is_required_before_readiness(db):
    """The state machine itself forbids skipping Gate 2."""
    task = _task(db)
    run = _sm.get_or_create(db, task.id)
    for step in ("ORCHESTRATING", "PLANNED", "AGENTS_RUNNING", "AGENT_REVIEW"):
        _sm.transition(db, run, step)
    # AGENT_REVIEW cannot jump straight to READY_FOR_PR.
    assert _sm.can_transition("AGENT_REVIEW", "READY_FOR_PR") is False
    assert _sm.can_transition("AGENTS_RUNNING", "READY_FOR_PR") is False


def test_stale_worker_cannot_overwrite_newer_state(db):
    task = _task(db)
    run = _sm.get_or_create(db, task.id)
    _sm.transition(db, run, "ORCHESTRATING", expect={"RECEIVED"})
    _sm.transition(db, run, "PLANNED", expect={"ORCHESTRATING"})
    # The first worker's stale expectation no longer holds.
    assert _sm.transition(db, run, "AGENTS_RUNNING", expect={"ORCHESTRATING"}) is False
    db.refresh(run)
    assert run.status == "PLANNED"


def test_worker_restart_reuses_persisted_plan(db, tmp_path, monkeypatch):
    """A crashed run resumes from its plan instead of re-planning from scratch."""
    monkeypatch.setattr(settings, "WORKSPACE_ROOT", str(tmp_path / "ws"))
    monkeypatch.setattr(settings, "ARTIFACT_ROOT", str(tmp_path / "art"))
    task = _task(db)
    outcome = _service.run_multi_agent(
        db, task=task, path=str(tmp_path), ctx=None, is_cancelled=lambda: True
    )
    assert outcome.status == "CANCELLED"
    first_plan = db.query(ExecutionPlan).filter_by(task_id=task.id).one()

    run = _sm.get_or_create(db, task.id)
    assert run.status == "FAILED"
    run.status = "AGENTS_RUNNING"
    db.commit()

    outcome = _service.run_multi_agent(
        db, task=task, path=str(tmp_path), ctx=None, is_cancelled=lambda: True
    )
    assert outcome.status == "CANCELLED"
    db.expire_all()
    plans = db.query(ExecutionPlan).filter_by(task_id=task.id).all()
    assert len(plans) == 1
    assert plans[0].id == first_plan.id
