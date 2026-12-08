"""Task classification → agent selection.

The table is the default, not a rule: the orchestrator records why each agent
was selected or skipped, and the plan persists both lists so a reviewer can see
that (for example) the security reviewer was deliberately not involved.

Routing never trusts a job name. A red `build` job is classified by what the
evidence says failed, which is the whole point of the separation between the
Issue Fixer and the CI/CD Fixer.
"""

from __future__ import annotations

TASK_KINDS = (
    "documentation",
    "application_bug",
    "complex_application_bug",
    "workflow_config",
    "application_test_failure",
    "security_sensitive",
    "complex_feature",
)

# kind -> ordered agent types. Reviewers are added by the caller so a plan can
# skip a review only by explicit policy, never by omission.
ROUTES: dict[str, list[str]] = {
    "documentation": ["issue_fixer", "code_reviewer"],
    "application_bug": ["issue_fixer", "code_reviewer"],
    "complex_application_bug": [
        "investigator",
        "test_engineer",
        "issue_fixer",
        "code_reviewer",
    ],
    "workflow_config": ["cicd_fixer", "code_reviewer"],
    "application_test_failure": ["issue_fixer", "test_engineer", "code_reviewer"],
    "security_sensitive": [
        "investigator",
        "issue_fixer",
        "security_reviewer",
        "code_reviewer",
    ],
    "complex_feature": [
        "investigator",
        "test_engineer",
        "issue_fixer",
        "code_reviewer",
    ],
}

REASONS: dict[str, str] = {
    "documentation": (
        "the change is documentation-only, so a single implementation agent and "
        "a code review cover it"
    ),
    "application_bug": (
        "a single, contained application defect: one fixer plus an independent "
        "review"
    ),
    "complex_application_bug": (
        "the failure spans several areas, so investigation and regression "
        "coverage run before the fix"
    ),
    "workflow_config": (
        "the evidence points at pipeline configuration, not application code"
    ),
    "application_test_failure": (
        "a product defect surfaced through a failing test, so the fixer and a "
        "test engineer both have work"
    ),
    "security_sensitive": (
        "the change touches a trust boundary, so investigation precedes the fix "
        "and a security review is mandatory"
    ),
    "complex_feature": (
        "the issue asks for new behaviour across several areas, so investigation "
        "and coverage come before implementation"
    ),
}


def select(kind: str) -> tuple[list[str], str]:
    """Return (agent types, reason) for a task kind. Unknown kinds are refused."""
    if kind not in ROUTES:
        raise ValueError(
            f"unknown task kind {kind!r} (known: {', '.join(TASK_KINDS)})"
        )
    return list(ROUTES[kind]), REASONS[kind]


def skipped(kind: str) -> list[dict[str, str]]:
    """The specialists this kind deliberately does not use, with a reason."""
    selected = set(ROUTES.get(kind, []))
    catalogue = {
        "investigator": "the cause is already identified by the trigger evidence",
        "test_engineer": "the fix's own regression test is enough coverage",
        "cicd_fixer": "no pipeline configuration is implicated",
        "security_reviewer": "no trust boundary is touched by this change",
        "code_reviewer": "review is never skipped",
        "issue_fixer": "no application code change is required",
    }
    return [
        {"agent": agent, "reason": reason}
        for agent, reason in catalogue.items()
        if agent not in selected
    ]
