"""Registry, budgets and the server-side tool policy."""
import pytest

from app.agents import budgets, policy, registry
from app.agents.contracts import Scope


def test_every_discipline_is_registered():
    for name in (
        "orchestrator",
        "issue_fixer",
        "cicd_fixer",
        "test_engineer",
        "code_reviewer",
        "security_reviewer",
        "investigator",
    ):
        spec = registry.get(name)
        assert spec.agent_type == name
        assert spec.role


def test_unknown_agent_raises():
    with pytest.raises(registry.UnknownAgent):
        registry.get("swarm_leader")


def test_every_prompt_document_loads():
    for spec in registry.all_specs():
        text = spec.prompt()
        assert text, f"{spec.agent_type} has no prompt document"
        assert "FixHub" in text


def test_modifying_agents_are_the_implementers():
    modifiers = {spec.agent_type for spec in registry.modifying_agents()}
    assert modifiers == {"issue_fixer", "cicd_fixer", "test_engineer"}


def test_tool_schemas_follow_the_registry():
    investigator = {
        schema["function"]["name"]
        for schema in registry.tool_schemas(registry.get("investigator"))
    }
    assert "write_file" not in investigator
    assert "edit_file" not in investigator
    assert "read_file" in investigator

    fixer = {
        schema["function"]["name"]
        for schema in registry.tool_schemas(registry.get("issue_fixer"))
    }
    assert {"write_file", "edit_file", "run_command", "git_diff"} <= fixer


def test_budget_is_clamped_by_deployment_caps(monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "AGENT_MAX_MODEL_CALLS", 5)
    monkeypatch.setattr(settings, "AGENT_MAX_TOOL_CALLS", 7)
    budget = budgets.budget_for(registry.get("issue_fixer"))
    assert budget.max_model_calls == 5
    assert budget.max_tool_calls == 7


def test_assignment_override_can_only_tighten(monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "AGENT_MAX_MODEL_CALLS", 40)
    budget = budgets.budget_for(
        registry.get("issue_fixer"), overrides={"max_model_calls": 3}
    )
    assert budget.max_model_calls == 3


def test_tracker_enforces_model_calls():
    budget = budgets.AgentBudget(
        max_model_calls=2,
        max_tool_calls=10,
        max_runtime_s=60,
        max_tokens=10_000,
        max_commands=5,
    )
    tracker = budgets.BudgetTracker(budget, now=lambda: 0.0)
    assert tracker.limit_reason() == ""
    tracker.note_model_call()
    assert tracker.limit_reason() == ""
    tracker.note_model_call()
    assert "model-call budget" in tracker.limit_reason()
    assert tracker.stop_reason == "model_calls_exhausted"


def test_tracker_enforces_tokens_from_provider_usage():
    budget = budgets.AgentBudget(
        max_model_calls=10,
        max_tool_calls=10,
        max_runtime_s=60,
        max_tokens=100,
        max_commands=5,
    )
    tracker = budgets.BudgetTracker(
        budget, token_source=lambda: (80, 40), now=lambda: 0.0
    )
    assert "token budget" in tracker.limit_reason()


def test_read_only_agent_cannot_write():
    spec = registry.get("code_reviewer")
    tool_policy = policy.ToolPolicy.for_spec(spec, Scope())
    refusal = tool_policy.check("write_file", {"path": "app/x.py", "content": "x"})
    assert refusal and "not permitted" in refusal


def test_writes_are_limited_to_the_scope():
    tool_policy = policy.ToolPolicy.for_spec(
        registry.get("issue_fixer"), Scope(allowed_paths=("src/**",))
    )
    assert tool_policy.check("write_file", {"path": "src/a.py", "content": "x"}) is None
    outside = tool_policy.check("write_file", {"path": "docs/a.md", "content": "x"})
    assert outside and "outside this assignment's scope" in outside


def test_reserved_commands_are_blocked():
    tool_policy = policy.ToolPolicy.for_spec(registry.get("issue_fixer"), Scope())
    for command in (
        "git push origin fixhub-fixes/issue-1-task-1",
        "gh pr create --title x",
        "curl https://api.github.com/user",
        "sudo systemctl restart fixhub-api",
        "docker run --rm alpine",
    ):
        refusal = tool_policy.check("run_command", {"command": command})
        assert refusal and "blocked" in refusal, command


def test_ordinary_test_commands_are_allowed():
    tool_policy = policy.ToolPolicy.for_spec(registry.get("issue_fixer"), Scope())
    assert tool_policy.check("run_command", {"command": "pytest -q tests/"}) is None
    assert tool_policy.check("run_command", {"command": "npm test"}) is None


def test_unknown_tool_is_refused():
    tool_policy = policy.ToolPolicy.for_spec(registry.get("issue_fixer"), Scope())
    refusal = tool_policy.check("deploy_to_prod", {})
    assert refusal and "not permitted" in refusal
