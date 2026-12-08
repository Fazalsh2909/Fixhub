"""Map a failed verification check to the specialist responsible for it.

This is what makes a verification failure actionable instead of a dead end: the
orchestrator re-dispatches a revision to the agent that can actually fix the
class of failure, with the check output as consolidated feedback.
"""

from __future__ import annotations

_FIXER_FOR_CHECK = {
    "git_state": "issue_fixer",
    "base_commit": "issue_fixer",
    "final_diff": "issue_fixer",
    "allowed_paths": "issue_fixer",
    "secrets": "issue_fixer",
    "generated_files": "issue_fixer",
    "focused_tests": "test_engineer",
    "replay_command": "test_engineer",
    "workflow_integrity": "cicd_fixer",
    "backend_tests": "test_engineer",
    "frontend_tests": "test_engineer",
    "lint": "issue_fixer",
    "types": "issue_fixer",
    "build": "issue_fixer",
}


def responsible_agent(check: dict, *, default: str = "issue_fixer") -> str:
    """The agent type that should own a failed check."""
    name = str((check or {}).get("name") or "")
    if name in _FIXER_FOR_CHECK:
        return _FIXER_FOR_CHECK[name]
    detail = str((check or {}).get("detail") or "").lower()
    if ".github/workflows" in detail or "workflow" in detail:
        return "cicd_fixer"
    if "test" in detail:
        return "test_engineer"
    return default


def feedback_for(check: dict) -> str:
    """Consolidated revision instruction from one failed check."""
    name = str((check or {}).get("name") or "check")
    detail = str((check or {}).get("detail") or "")[:400]
    evidence = str((check or {}).get("evidence") or "")[:600]
    parts = [f"[{name}] {detail}"]
    if evidence:
        parts.append(f"evidence: {evidence}")
    return "\n".join(parts)


def summary(failures: list[dict]) -> str:
    """One-line, human-readable summary of the mandatory failures."""
    names = [str((f or {}).get("name") or "check") for f in failures]
    if not names:
        return "all mandatory checks passed"
    return "failed: " + ", ".join(names[:5]) + (
        f" (+{len(names) - 5} more)" if len(names) > 5 else ""
    )
