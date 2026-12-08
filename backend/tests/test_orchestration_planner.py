"""Classification and planning: deterministic, auditable, no invented agents."""
from types import SimpleNamespace

from app.agents.context import TaskKnowledge
from app.orchestration import planner, router


def _task(**kw):
    base = dict(
        id=1,
        repository="acme/app",
        trigger_type="issue",
        issue_number=3,
        issue_title="Something is wrong",
        issue_body="",
        ci_workflow="",
        ci_job="",
        ci_excerpt="",
        ci_attempt_count=0,
    )
    base.update(kw)
    return SimpleNamespace(**base)


def test_ci_failure_with_assertion_is_an_application_defect():
    task = _task(trigger_type="ci", ci_job="build", ci_excerpt="")
    knowledge = TaskKnowledge(
        trigger_type="ci",
        failure_logs="FAILED tests/test_api.py::test_list - assert 3 == 4",
        failure_signal="FAILED tests/test_api.py::test_list - assert 3 == 4",
    )
    profile = planner.classify(task, knowledge)
    assert profile.kind == "application_test_failure"
    assert "issue_fixer" in router.select(profile.kind)[0]


def test_ci_failure_from_configuration_routes_to_the_cicd_fixer():
    task = _task(trigger_type="ci", ci_job="build")
    knowledge = TaskKnowledge(
        trigger_type="ci",
        failure_logs=(
            ".github/workflows/ci.yml step setup-node: no such file or directory\n"
            "npm ERR! missing script: build"
        ),
    )
    profile = planner.classify(task, knowledge)
    assert profile.kind == "workflow_config"
    agents, reason = router.select(profile.kind)
    assert agents[0] == "cicd_fixer"
    assert "pipeline" in reason


def test_documentation_only_issue():
    task = _task(issue_title="README typo", issue_body="fix the typo in README.md")
    profile = planner.classify(task, TaskKnowledge())
    assert profile.kind == "documentation"
    assert profile.documentation_only is True


def test_security_language_escalates_the_kind():
    task = _task(
        issue_title="Session cookie is not invalidated on logout",
        issue_body="authentication session token remains valid",
    )
    profile = planner.classify(task, TaskKnowledge())
    assert profile.kind == "security_sensitive"
    assert profile.security_sensitive is True


def test_feature_request_is_complex():
    task = _task(
        issue_title="Add support for pagination",
        issue_body=(
            "We should be able to paginate results. Involves "
            "app/api/tasks.py, app/tasks/service.py and frontend/src/App.tsx."
        ),
    )
    profile = planner.classify(task, TaskKnowledge())
    assert profile.kind in ("complex_feature", "complex_application_bug")
    assert profile.complexity in ("medium", "high")


def test_plan_for_an_application_test_failure_is_sequenced():
    task = _task(trigger_type="ci", ci_job="test")
    knowledge = TaskKnowledge(
        trigger_type="ci", failure_logs="FAILED tests/test_api.py - assert 1 == 2"
    )
    plan = planner.build_plan(task, knowledge)
    agents = [step.agent_type for step in plan.steps]
    # Review is the Gate 1 phase, never a scheduled step.
    assert agents == ["issue_fixer", "test_engineer"]
    by_key = {step.key: step for step in plan.steps}
    assert by_key["test_engineer-1"].depends_on == ("issue_fixer-1",)
    assert any(item["agent"] == "code_reviewer" for item in plan.skipped)


def test_plan_for_a_pipeline_failure_only_lets_the_ci_fixer_touch_workflows():
    task = _task(trigger_type="ci", ci_job="build")
    knowledge = TaskKnowledge(
        trigger_type="ci", failure_logs=".github/workflows/ci.yml: no such file"
    )
    plan = planner.build_plan(task, knowledge)
    cicd = next(step for step in plan.steps if step.agent_type == "cicd_fixer")
    assert any(path.startswith(".github") for path in cicd.allowed_paths)


def test_plan_skips_agents_it_does_not_need_with_reasons():
    task = _task(issue_title="README typo", issue_body="docs fix")
    plan = planner.build_plan(task, TaskKnowledge())
    skipped = {item["agent"]: item["reason"] for item in plan.skipped}
    assert "security_reviewer" in skipped
    assert skipped["security_reviewer"]
    # The reviewer is not "skipped work": it runs as the Gate 1 approval.
    assert "Gate 1" in skipped["code_reviewer"]


def test_plans_only_schedule_implementers():
    for kind in router.TASK_KINDS:
        task = _task(issue_title="fix the crash", issue_body="traceback")
        knowledge = TaskKnowledge(failure_logs="assert 1 == 2")
        profile = planner.classify(task, knowledge)
        plan = planner.build_plan(task, knowledge, profile=profile)
        assert all(
            step.agent_type not in planner._GATE_STEPS for step in plan.steps
        ), plan.steps


def test_every_plan_is_valid_and_bounded():
    for kind in router.TASK_KINDS:
        agents, _ = router.select(kind)
        assert agents
        assert "code_reviewer" in agents
        assert len(agents) <= 5


def test_unknown_kind_is_refused():
    try:
        router.select("magic")
    except ValueError as exc:
        assert "unknown task kind" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("unknown task kind must raise")
