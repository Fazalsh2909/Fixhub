"""Agent registry: the one place that maps an agent type to its behaviour.

Everything an agent is allowed to do is declared here as data — tools, prompt
document, budget, risk, context sections — so adding a specialist means adding
an entry (plus a prompt file), never editing the orchestration engine.

The registry is also the server-side authority for tool permissions: the
runtime builds the tool schema list from `AgentSpec.allowed_tools`, and
`ToolPolicy` re-checks every call, so a model cannot talk its way past the
declared permission set.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from pathlib import Path

from app.agents.contracts import ContractError

_PROMPT_DIR = Path(__file__).resolve().parent / "prompts"


class UnknownAgent(ValueError):
    """Raised for an unregistered agent type. Never defaulted silently."""


@dataclass(frozen=True)
class AgentSpec:
    """Static definition of one agent type."""

    agent_type: str
    role: str
    discipline: str
    prompt_doc: str
    allowed_tools: tuple[str, ...]
    modifying: bool
    risk: str  # low | medium | high
    max_model_calls: int
    max_tool_calls: int
    max_runtime_s: int
    max_tokens: int
    max_commands: int
    context_sections: tuple[str, ...]

    def to_dict(self) -> dict:
        data = asdict(self)
        data["allowed_tools"] = list(self.allowed_tools)
        data["context_sections"] = list(self.context_sections)
        return data

    def prompt(self) -> str:
        """The agent's instruction document, or "" when it is missing.

        A missing prompt is never fatal: the baseline system prompt still runs,
        and the runtime records a PROMPT_FALLBACK event so the degradation is
        visible instead of silent.
        """
        try:
            text = (_PROMPT_DIR / self.prompt_doc).read_text(encoding="utf-8")
        except OSError:
            return ""
        return text.strip()


# Read-only tools shared by every reviewer/investigator.
_READ_TOOLS = ("list_directory", "read_file", "search_code", "git_status", "git_diff")
_WRITE_TOOLS = _READ_TOOLS + ("write_file", "edit_file", "run_command")
_EXEC_TOOLS = _READ_TOOLS + ("run_command",)
# Batched execution is granted only to agents that may already execute
# commands. `available_tool_schemas` still removes `execute_code` when
# BATCHED_EXECUTION_ENABLED=0, even though the name is listed here, so
# disabled behaviour is exactly the previous behaviour.
_WRITE_BATCHED_TOOLS = _WRITE_TOOLS + ("execute_code",)
_EXEC_BATCHED_TOOLS = _EXEC_TOOLS + ("execute_code",)

REGISTRY: dict[str, AgentSpec] = {
    "orchestrator": AgentSpec(
        agent_type="orchestrator",
        role="Plan, delegate, review and approve; never edit code.",
        discipline="coordination",
        prompt_doc="orchestrator.md",
        allowed_tools=(),
        modifying=False,
        risk="medium",
        max_model_calls=8,
        max_tool_calls=0,
        max_runtime_s=120,
        max_tokens=60_000,
        max_commands=0,
        context_sections=("issue", "ci", "plan", "reviews", "verification"),
    ),
    "issue_fixer": AgentSpec(
        agent_type="issue_fixer",
        role="Fix application bugs and implement scoped feature requests.",
        discipline="application",
        prompt_doc="issue_fixer.md",
        allowed_tools=_WRITE_BATCHED_TOOLS,
        modifying=True,
        risk="medium",
        max_model_calls=60,
        max_tool_calls=90,
        max_runtime_s=900,
        max_tokens=400_000,
        max_commands=40,
        context_sections=("issue", "acceptance", "scope", "findings", "plan"),
    ),
    "cicd_fixer": AgentSpec(
        agent_type="cicd_fixer",
        role="Repair build, workflow, dependency and container pipeline failures.",
        discipline="ci",
        prompt_doc="cicd_fixer.md",
        allowed_tools=_WRITE_BATCHED_TOOLS,
        modifying=True,
        risk="high",
        max_model_calls=60,
        max_tool_calls=90,
        max_runtime_s=900,
        max_tokens=400_000,
        max_commands=40,
        context_sections=("ci", "acceptance", "scope", "findings", "plan"),
    ),
    "test_engineer": AgentSpec(
        agent_type="test_engineer",
        role="Add or repair regression coverage without weakening assertions.",
        discipline="quality",
        prompt_doc="test_engineer.md",
        allowed_tools=_WRITE_BATCHED_TOOLS,
        modifying=True,
        risk="medium",
        max_model_calls=45,
        max_tool_calls=70,
        max_runtime_s=700,
        max_tokens=300_000,
        max_commands=40,
        context_sections=("issue", "ci", "acceptance", "scope", "findings"),
    ),
    "code_reviewer": AgentSpec(
        agent_type="code_reviewer",
        role="Independently review correctness, scope and regressions of the diff.",
        discipline="review",
        prompt_doc="code_reviewer.md",
        allowed_tools=_EXEC_BATCHED_TOOLS,
        modifying=False,
        risk="low",
        max_model_calls=30,
        max_tool_calls=45,
        max_runtime_s=600,
        max_tokens=200_000,
        max_commands=15,
        context_sections=("issue", "ci", "diff", "reports", "acceptance"),
    ),
    "security_reviewer": AgentSpec(
        agent_type="security_reviewer",
        role="Review auth, secrets, sandbox and permission changes.",
        discipline="security",
        prompt_doc="security_reviewer.md",
        allowed_tools=("list_directory", "read_file", "search_code", "git_diff"),
        modifying=False,
        risk="low",
        max_model_calls=25,
        max_tool_calls=35,
        max_runtime_s=600,
        max_tokens=180_000,
        max_commands=0,
        context_sections=("issue", "diff", "reports"),
    ),
    "investigator": AgentSpec(
        agent_type="investigator",
        role="Read-only root-cause investigation with evidence-backed hypotheses.",
        discipline="analysis",
        prompt_doc="investigator.md",
        allowed_tools=_EXEC_BATCHED_TOOLS,
        modifying=False,
        risk="low",
        max_model_calls=30,
        max_tool_calls=45,
        max_runtime_s=600,
        max_tokens=200_000,
        max_commands=20,
        context_sections=("issue", "ci", "logs", "reports"),
    ),
}


def get(agent_type: str) -> AgentSpec:
    """Resolve an agent type. Unknown types raise (never a default agent)."""
    key = str(agent_type or "").strip().lower()
    spec = REGISTRY.get(key)
    if spec is None:
        raise UnknownAgent(
            f"unknown agent type {agent_type!r} "
            f"(known: {', '.join(sorted(REGISTRY))})"
        )
    return spec


def exists(agent_type: str) -> bool:
    return str(agent_type or "").strip().lower() in REGISTRY


def all_specs() -> list[AgentSpec]:
    return [REGISTRY[k] for k in sorted(REGISTRY)]


def modifying_agents() -> list[AgentSpec]:
    return [s for s in all_specs() if s.modifying]


def validate_agent_type(agent_type: str) -> None:
    """Contract-level check used by `AssignmentSpec.validate` callers."""
    if not exists(agent_type):
        raise ContractError(
            f"agent_type {agent_type!r} is not registered "
            f"(known: {', '.join(sorted(REGISTRY))})"
        )


def tool_schemas(spec: AgentSpec) -> list[dict]:
    """The OpenAI tool schemas this agent may call, in registry order.

    The schema list is the model's view; `ToolPolicy` is the enforcement point.
    Both are derived from the same tuple so they cannot drift apart.
    """
    from app.agent import tools as _tools

    return _tools.available_tool_schemas(spec.allowed_tools)
