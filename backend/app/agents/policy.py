"""Server-side tool and path permissions for one agent assignment.

The registry decides which tools exist for an agent; this module decides which
calls are actually executed. It is the only place that can authorise a write,
so a prompt (or a malicious repository file the agent reads) cannot widen its
own permissions.

Repository content and model output are untrusted: every check here runs on
FixHub's side, before any filesystem or process action.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from app.agents.contracts import Scope
from app.agents.registry import AgentSpec

# Commands no agent may run, independent of its tool set. These are the actions
# FixHub reserves for itself (GitHub writes, credentials, environment escape).
_FORBIDDEN_COMMAND_PATTERNS = (
    re.compile(r"\bgit\s+(?:push|remote|fetch|pull|clone|config|credential)\b", re.I),
    re.compile(r"\bgh\s+\w+", re.I),
    re.compile(r"\b(?:curl|wget|http|https)\b\s", re.I),
    re.compile(r"\b(?:ssh|scp|rsync|ftp|telnet|nc|ncat|socat)\b", re.I),
    re.compile(r"\b(?:sudo|su|doas|pkexec)\b", re.I),
    re.compile(r"\b(?:npm|yarn|pnpm)\s+publish\b", re.I),
    re.compile(r"\b(?:pip|pip3|uv)\s+install\b.*--(?:user|target)\b", re.I),
    re.compile(r"\bdocker\b", re.I),
    re.compile(r"\b(?:systemctl|service|mount|umount|iptables|nft)\b", re.I),
    re.compile(r"/run/fixhub-netd|fixhub-netd\.sock", re.I),
    re.compile(r"\b(?:printenv|env)\b\s*\|", re.I),
    re.compile(r"\b(?:cat|less|head|tail|strings)\b[^\n]*\.env\b", re.I),
    re.compile(r"\brm\s+-rf\s+/(?:\s|$)", re.I),
)

# Tools that mutate the workspace. Only modifying agents receive them, and only
# inside their declared scope.
WRITE_TOOLS = ("write_file", "edit_file")


@dataclass(frozen=True)
class ToolPolicy:
    """The permission set for one agent run."""

    agent_type: str
    allowed_tools: tuple[str, ...]
    scope: Scope

    @classmethod
    def for_spec(cls, spec: AgentSpec, scope: Scope) -> "ToolPolicy":
        return cls(
            agent_type=spec.agent_type,
            allowed_tools=tuple(spec.allowed_tools),
            scope=scope,
        )

    def allows_tool(self, name: str) -> bool:
        return str(name or "") in self.allowed_tools

    def check(self, name: str, args: dict | None) -> str | None:
        """Return an ERROR string to send back to the model, or None to allow.

        Refusals are phrased as tool results so the model can correct itself
        without burning a turn on a crash, and they are recorded as blocked
        tool calls (never as a successful action).
        """
        tool = str(name or "")
        if not self.allows_tool(tool):
            return (
                f"ERROR: tool '{tool}' is not permitted for the "
                f"{self.agent_type} agent (read-only assignment)"
            )
        payload = args if isinstance(args, dict) else {}
        if tool in WRITE_TOOLS:
            path = str(payload.get("path", "") or "")
            if not path:
                return "ERROR: path is required"
            if not self.scope.allows(path):
                return (
                    f"ERROR: '{path}' is outside this assignment's scope. "
                    "Allowed: " + ", ".join(self.scope.allowed_paths[:6])
                )
        if tool in ("run_command", "execute_code"):
            # For execute_code the effective script is `code`; the sandbox
            # denylist still applies host-side and inside the guest. This
            # server-side pass is the multi-agent belt on top.
            command = str(
                payload.get("command", "") or payload.get("code", "") or ""
            )
            for pattern in _FORBIDDEN_COMMAND_PATTERNS:
                if pattern.search(command):
                    return (
                        "ERROR: blocked: this command is reserved for FixHub "
                        "(GitHub writes, credentials, networking and service "
                        "control are never available to an agent)"
                    )
            if re.search(r"(^|[;&|`]|\$\()\s*(?:git\s+push|gh\s+)", command, re.I):
                return "ERROR: blocked: agent may not push or operate GitHub"
        return None

    def to_dict(self) -> dict:
        return {
            "agent_type": self.agent_type,
            "allowed_tools": list(self.allowed_tools),
            "allowed_paths": list(self.scope.allowed_paths),
            "forbidden_paths": list(self.scope.forbidden_paths),
        }
