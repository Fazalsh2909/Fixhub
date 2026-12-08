"""Routing: which specialist owns a finding, decided from its full context.

These are unit tests: no database, no model, no workspace. They pin the
behaviour the orchestrator relies on — a finding reaches the agent that can fix
it, a misleading category cannot hijack that, and no decision can name an agent
that is unable to act on it.
"""

from __future__ import annotations

import pytest

from app.agents import registry, routing
from app.verification import classifier


def _route(**fields) -> routing.RouteDecision:
    return routing.route(routing.FindingContext(**fields))


def test_workflow_finding_routes_to_the_cicd_fixer():
    decision = _route(
        category="pipeline",
        detail="the workflow cannot resolve setup-node@v4",
    )

    assert decision.owner == "cicd_fixer"
    assert decision.actor == "cicd_fixer"
    assert decision.requires_attestation is False


def test_workflow_path_routes_to_the_cicd_fixer_without_a_category():
    decision = _route(
        category="",
        detail="the job definition is invalid",
        paths=(".github/workflows/ci.yml",),
    )

    assert decision.owner == "cicd_fixer"


def test_test_failure_routes_to_the_test_engineer():
    decision = _route(
        category="tests",
        detail="assertion does not cover add(2, 3)",
        paths=("test_calc.py",),
    )

    assert decision.owner == "test_engineer"
    assert decision.actor == "test_engineer"


def test_security_finding_routes_to_the_security_reviewer_and_an_implementer():
    decision = _route(
        category="security",
        detail="the authorization token is written to the log",
        evidence="log line contains the installation token",
    )

    assert decision.owner == "security_reviewer"
    # A reviewer cannot edit code, so the change is the implementer's job...
    assert decision.actor == "issue_fixer"
    # ...and the reviewer's attestation is required before approval.
    assert decision.requires_attestation is True


def test_misleading_category_is_overridden_by_the_full_context():
    """A wrong label never wins against concrete paths and description."""
    decision = _route(
        category="correctness",
        detail="the CI workflow ci.yml has an invalid key",
        paths=(".github/workflows/ci.yml",),
        suggestion="fix the workflow step",
    )

    assert decision.owner == "cicd_fixer"
    assert any("path:" in signal for signal in decision.signals)


def test_incomplete_category_still_uses_the_evidence():
    decision = _route(
        category="n/a",
        detail="the suite reports a failure",
        evidence="AssertionError: assert add(2, 3) == 5",
        paths=("tests/test_api.py",),
    )

    assert decision.owner == "test_engineer"


def test_an_empty_finding_falls_back_to_the_application_owner_explicitly():
    decision = _route()

    assert decision.owner == "issue_fixer"
    assert "no routing signal" in decision.reason
    assert decision.scores  # the (all-zero) scores are still recorded


def test_routing_is_deterministic_for_the_same_context():
    context = routing.FindingContext(
        category="tests",
        title="weak coverage",
        detail="the new branch is untested",
        evidence="coverage 61%",
        paths=("tests/test_calc.py",),
        suggestion="add a case for add(2, 3)",
    )

    first = routing.route(context)
    second = routing.route(context)

    assert first == second
    assert first.to_dict() == second.to_dict()


def test_an_exact_tie_is_broken_by_the_fixed_priority_order():
    """`tests` category (4) vs two workflow hits (2+2) is a true tie."""
    decision = _route(
        category="tests",
        detail="the workflow is wrong",
        evidence="workflow fails",
    )

    assert dict(decision.scores)["test_engineer"] == dict(decision.scores)["cicd_fixer"]
    assert decision.owner == "cicd_fixer", "tie-break order must be stable"


@pytest.mark.parametrize(
    "context",
    [
        routing.FindingContext(),
        routing.FindingContext(category=None, detail=None, evidence=None),
        routing.FindingContext(category="TESTS", detail="ASSERTION FAILED"),
        routing.FindingContext(detail="x" * 5000, paths=("a/b/c.py",)),
        routing.FindingContext(category="unknown", paths=("../escape.py",)),
    ],
)
def test_every_decision_names_a_registered_owner_and_a_modifying_actor(context):
    decision = routing.route(context)

    assert registry.exists(decision.owner)
    assert registry.exists(decision.actor)
    assert registry.get(decision.actor).modifying is True
    # The recorded scores always cover the candidate specialists.
    assert {agent for agent, _ in decision.scores} == set(routing._PRIORITY)


def test_for_agent_refuses_a_read_only_specialist():
    with pytest.raises(routing.RouteError):
        routing.for_agent("security_reviewer")
    with pytest.raises(routing.RouteError):
        routing.for_agent("code_reviewer")

    decision = routing.for_agent("cicd_fixer", reason="its patch conflicted")

    assert decision.owner == "cicd_fixer"
    assert decision.actor == "cicd_fixer"


def test_verification_classifier_keeps_known_checks_and_routes_unknown_ones():
    # Known checks keep their explicit owner: a secrets finding is repaired by
    # the implementer, not by the security reviewer.
    assert classifier.responsible_agent({"name": "secrets", "detail": "x"}) == "issue_fixer"
    assert (
        classifier.responsible_agent({"name": "workflow_integrity", "detail": "x"})
        == "cicd_fixer"
    )
    # An unknown check is routed from its full context.
    assert (
        classifier.responsible_agent(
            {"name": "coverage_gate", "detail": "line coverage 61% < 80%"}
        )
        == "test_engineer"
    )
    assert (
        classifier.responsible_agent(
            {
                "name": "custom_pipeline",
                "detail": "cannot resolve the cache key",
                "files": [".github/workflows/release.yml"],
            }
        )
        == "cicd_fixer"
    )
