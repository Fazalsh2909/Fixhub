"""Per-assignment execution budgets and their enforcement.

Budgets are the only thing standing between "many specialists" and "unbounded
spend", so they are enforced at three points:

1. before every provider request (model calls, wall clock, tokens),
2. before every tool execution (tool calls, commands),
3. after the run (recorded snapshot for the audit trail).

A budget that cannot be evaluated fails closed: the caller refuses further
provider calls rather than assuming permission.
"""

from __future__ import annotations

import time
from dataclasses import asdict, dataclass

from app.agents.registry import AgentSpec


@dataclass
class AgentBudget:
    max_model_calls: int = 60
    max_tool_calls: int = 90
    max_runtime_s: int = 900
    max_tokens: int = 400_000
    max_commands: int = 40
    max_revisions: int = 2
    max_child_assignments: int = 0

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict | None) -> "AgentBudget":
        payload = {
            k: int(v)
            for k, v in (data or {}).items()
            if k in cls.__dataclass_fields__ and v is not None
        }
        budget = cls(**payload)
        budget.validate()
        return budget

    def validate(self) -> None:
        # A read-only agent legitimately has no tools and no commands (the
        # security reviewer has max_commands=0); zero means "none allowed" and
        # `can_run_command()` then always refuses. A run with no model calls or
        # no runtime is meaningless, so those stay strictly positive.
        for name in ("max_model_calls", "max_runtime_s", "max_tokens"):
            if int(getattr(self, name)) <= 0:
                raise ValueError(f"budget.{name} must be > 0")
        for name in ("max_tool_calls", "max_commands"):
            if int(getattr(self, name)) < 0:
                raise ValueError(f"budget.{name} must be >= 0")
        if int(self.max_revisions) < 0:
            raise ValueError("budget.max_revisions must be >= 0")
        if int(self.max_child_assignments) < 0:
            raise ValueError("budget.max_child_assignments must be >= 0")


def budget_for(spec: AgentSpec, *, overrides: dict | None = None) -> AgentBudget:
    """The effective budget for one assignment.

    The registry default is clamped by the deployment-wide caps in `settings`,
    so an operator raising an agent's ceiling never exceeds the global one, and
    an assignment-specific override can only be tighter than the result.
    """
    from app.config import settings

    base = AgentBudget(
        max_model_calls=min(int(spec.max_model_calls), int(settings.AGENT_MAX_MODEL_CALLS)),
        max_tool_calls=min(int(spec.max_tool_calls), int(settings.AGENT_MAX_TOOL_CALLS)),
        max_runtime_s=min(int(spec.max_runtime_s), int(settings.AGENT_MAX_RUNTIME_S)),
        max_tokens=min(int(spec.max_tokens), int(settings.AGENT_MAX_TOKENS)),
        max_commands=min(int(spec.max_commands), int(settings.AGENT_MAX_COMMANDS)),
        max_revisions=min(2, int(settings.MULTI_AGENT_MAX_REVISIONS)),
        max_child_assignments=0,
    )
    if overrides:
        tighter = AgentBudget.from_dict({**base.to_dict(), **overrides})
        base = tighter
    base.validate()
    return base


class BudgetTracker:
    """Live counters for one assignment.

    `token_source` is a callable returning `(input_tokens, output_tokens)` from
    the provider's usage buffer. It is read on every guard check, which is how
    a token cap stops a run mid-flight instead of after the fact.
    """

    def __init__(self, budget: AgentBudget, *, token_source=None, now=None):
        self.budget = budget
        self._token_source = token_source
        self._clock = now or time.monotonic
        self.started = self._clock()
        self.model_calls = 0
        self.tool_calls = 0
        self.commands = 0
        self.execute_code_calls = 0
        self.script_time_s = 0.0
        self.input_tokens = 0
        self.output_tokens = 0
        self.stop_reason = ""

    def note_model_call(self) -> None:
        self.model_calls += 1

    def note_tool_call(self, tool_name: str = "", duration_s: float = 0.0) -> None:
        self.tool_calls += 1
        if tool_name == "run_command":
            self.commands += 1
        elif tool_name == "execute_code":
            # One batched script is one command against the command budget;
            # the per-call counter exists so benchmarking can credit the
            # round trips saved separately.
            self.commands += 1
            self.execute_code_calls += 1
            if duration_s and duration_s > 0:
                self.script_time_s += float(duration_s)

    def refresh_tokens(self) -> None:
        if self._token_source is None:
            return
        try:
            inp, out = self._token_source()
        except Exception:
            return
        self.input_tokens = int(inp or 0)
        self.output_tokens = int(out or 0)

    @property
    def elapsed_s(self) -> float:
        return max(0.0, self._clock() - self.started)

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens

    def remaining_s(self) -> float:
        return max(0.0, float(self.budget.max_runtime_s) - self.elapsed_s)

    def limit_reason(self) -> str:
        """`""` when another provider request is allowed, else the reason.

        Never raises: a tracker that cannot read its counters returns a reason
        (fail closed), matching the existing per-task usage guard.
        """
        try:
            self.refresh_tokens()
            if self.model_calls >= self.budget.max_model_calls:
                self.stop_reason = "model_calls_exhausted"
                return f"agent model-call budget reached ({self.budget.max_model_calls})"
            if self.tool_calls >= self.budget.max_tool_calls:
                self.stop_reason = "tool_calls_exhausted"
                return f"agent tool-call budget reached ({self.budget.max_tool_calls})"
            if self.elapsed_s >= self.budget.max_runtime_s:
                self.stop_reason = "runtime_exhausted"
                return f"agent runtime budget reached ({self.budget.max_runtime_s}s)"
            if self.total_tokens >= self.budget.max_tokens:
                self.stop_reason = "tokens_exhausted"
                return f"agent token budget reached ({self.budget.max_tokens})"
            return ""
        except Exception as exc:  # pragma: no cover - defensive
            self.stop_reason = "budget_unreadable"
            return (
                f"agent budget check failed ({type(exc).__name__}); "
                "refusing further provider calls"
            )

    def can_run_command(self) -> bool:
        return self.commands < self.budget.max_commands

    def snapshot(self) -> dict:
        self.refresh_tokens()
        return {
            "budget": self.budget.to_dict(),
            "model_calls": self.model_calls,
            "tool_calls": self.tool_calls,
            "commands": self.commands,
            "execute_code_calls": self.execute_code_calls,
            "script_time_s": round(self.script_time_s, 3),
            "input_tokens": self.input_tokens or None,
            "output_tokens": self.output_tokens or None,
            "elapsed_s": round(self.elapsed_s, 3),
            "stop_reason": self.stop_reason,
        }
