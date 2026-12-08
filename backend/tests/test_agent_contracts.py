"""Contracts: assignments, reports, reviews and plans are validated, not trusted."""
import pytest

from app.agents.contracts import (
    AssignmentSpec,
    CommandEvidence,
    ContractError,
    ExecutionPlanSpec,
    PlanStep,
    ReviewFinding,
    ReviewReport,
    Scope,
    SpecialistReport,
)


def _assignment(**kw):
    base = dict(
        task_id=1,
        agent_type="issue_fixer",
        objective="Fix the pagination bug in the list endpoint",
        acceptance_criteria=("Pagination returns the expected records",),
        scope=Scope(allowed_paths=("src/**",)),
    )
    base.update(kw)
    return AssignmentSpec(**base)


def test_assignment_defaults_are_valid():
    _assignment().validate()


def test_unknown_agent_type_is_refused():
    with pytest.raises(ContractError, match="agent_type"):
        _assignment(agent_type="wizard").validate()


def test_objective_must_be_substantial():
    with pytest.raises(ContractError, match="objective"):
        _assignment(objective="fix").validate()


def test_base_commit_must_be_a_sha():
    with pytest.raises(ContractError, match="base_commit"):
        _assignment(base_commit="not-a-sha!").validate()
    _assignment(base_commit="a" * 40).validate()


def test_acceptance_criteria_required():
    with pytest.raises(ContractError, match="acceptance_criteria"):
        _assignment(acceptance_criteria=()).validate()


def test_scope_rejects_escape_and_absolute_paths():
    with pytest.raises(ContractError, match="repository-relative"):
        Scope(allowed_paths=("/etc/passwd",)).validate()
    with pytest.raises(ContractError, match="escapes"):
        Scope(allowed_paths=("../outside/**",)).validate()


def test_scope_unknown_forbidden_action():
    with pytest.raises(ContractError, match="forbidden_actions"):
        Scope(forbidden_actions=("delete_everything",)).validate()


def test_scope_allows_inside_and_blocks_baseline_secrets():
    scope = Scope(allowed_paths=("src/**", "*.md"))
    assert scope.allows("src/app/main.py")
    assert scope.allows("README.md")
    assert not scope.allows("infra/deploy.sh")
    # baseline-forbidden even though it matches the allowed glob
    assert not Scope(allowed_paths=("**",)).allows(".env")
    assert not Scope(allowed_paths=("**",)).allows("keys/fixhub-app.pem")


def test_scope_violations_lists_only_offenders():
    scope = Scope(allowed_paths=("tests/**",))
    assert scope.violations(["tests/a.py", "app/b.py", "app/b.py"]) == ["app/b.py"]


def test_report_rejects_unsupported_test_claim():
    report = SpecialistReport(
        status="COMPLETED",
        summary="fixed it",
        verification={"tests_passed": True},
        commands=(),
    )
    with pytest.raises(ContractError, match="no successful"):
        report.validate()


def test_report_accepts_claim_with_evidence():
    report = SpecialistReport(
        status="COMPLETED",
        summary="fixed it",
        verification={"tests_passed": True},
        commands=(CommandEvidence(command="pytest -q tests/test_a.py", exit_code=0),),
    )
    report.validate()


def test_report_rejects_unknown_status():
    with pytest.raises(ContractError, match="status"):
        SpecialistReport(status="MAYBE", summary="x").validate()


def test_review_requires_valid_decision():
    with pytest.raises(ContractError, match="decision"):
        ReviewReport(decision="SHIP_IT", summary="x").validate()


def test_blocking_findings_detected():
    review = ReviewReport(
        decision="REQUEST_REVISION",
        summary="nope",
        findings=(
            ReviewFinding(severity="major", message="swallows the error"),
            ReviewFinding(severity="info", message="style"),
        ),
    )
    assert len(review.blocking_findings) == 1


def test_plan_rejects_unknown_dependency():
    plan = ExecutionPlanSpec(
        steps=(
            PlanStep(
                agent_type="issue_fixer",
                objective="Fix it",
                acceptance_criteria=("works",),
                depends_on=("missing-1",),
                key="issue_fixer-1",
            ),
        )
    )
    with pytest.raises(ContractError, match="unknown step"):
        plan.validate()


def test_plan_with_reviewer_is_valid():
    plan = ExecutionPlanSpec(
        steps=(
            PlanStep(
                agent_type="issue_fixer",
                objective="Fix it",
                acceptance_criteria=("works",),
                key="issue_fixer-1",
            ),
            PlanStep(
                agent_type="code_reviewer",
                objective="Review it",
                acceptance_criteria=("reviewed",),
                depends_on=("issue_fixer-1",),
                key="code_reviewer-1",
            ),
        )
    )
    plan.validate()
    round_trip = ExecutionPlanSpec.from_dict(plan.to_dict())
    round_trip.validate()
    assert round_trip.steps[1].depends_on == ("issue_fixer-1",)


def test_assignment_survives_dict_round_trip():
    original = _assignment()
    restored = AssignmentSpec.from_dict(original.to_dict())
    restored.validate()
    assert restored.scope.allowed_paths == original.scope.allowed_paths
    assert restored.acceptance_criteria == original.acceptance_criteria
