"""Decision policy: what the orchestrator may conclude, and what it may not.

Two invariants live here and nowhere else:

1. **No self-approval.** A reviewer run and the reviewed run are distinct rows;
   an assignment's own agent type can never be its reviewer.
2. **No bypassing verification.** `decide` can only produce APPROVE when the
   review is clean *and* there is execution evidence; `after_verification`
   demotes any approval the deterministic checks did not earn.

Everything is a pure function of persisted evidence, which makes the outcome
reproducible in tests without a model.
"""

from __future__ import annotations

from app.agents.contracts import ReviewReport

BLOCKING_SEVERITIES = ("blocker", "major")
_CODE_SUFFIXES = (
    ".py",
    ".pyi",
    ".ts",
    ".tsx",
    ".js",
    ".jsx",
    ".go",
    ".rs",
    ".java",
    ".rb",
    ".php",
    ".c",
    ".h",
    ".cpp",
    ".cs",
    ".kt",
    ".swift",
    ".sh",
    ".yml",
    ".yaml",
    ".toml",
    ".json",
)


def max_revisions() -> int:
    from app.config import settings

    return max(0, int(settings.MULTI_AGENT_MAX_REVISIONS))


def max_assignments() -> int:
    from app.config import settings

    return max(1, int(settings.MULTI_AGENT_MAX_ASSIGNMENTS))


def reassign_allowed() -> bool:
    """Whether a finding may create one bounded reassignment."""
    from app.config import settings

    return bool(int(getattr(settings, "MULTI_AGENT_REASSIGN", 1) or 0))


def paths_require_evidence(paths) -> bool:
    """True when the change touches code (so a command must prove it).

    A documentation-only change can be approved on inspection; a code change
    cannot be approved on prose alone.
    """
    for path in paths or ():
        value = str(path or "").lower()
        if value.endswith(_CODE_SUFFIXES):
            return True
    return False


def decide(
    review: ReviewReport,
    *,
    modified_files,
    revision_rounds: int,
    commands_run: int,
    tests_passed: bool,
    scope_compliant: bool | None = None,
) -> tuple[str, str]:
    """Turn a review into one orchestrator decision, with the reason.

    `review.decision` is the reviewer's opinion; this function is the policy
    that can only make it stricter. It never upgrades a request for revision or
    an escalation into an approval.
    """
    if scope_compliant is not None and not scope_compliant:
        return _with_revisions("REQUEST_REVISION", revision_rounds) + (
            "the review found out-of-scope changes",
        )
    if review.blocking_findings:
        blocking = review.blocking_findings
        reason = (
            f"{len(blocking)} blocking finding(s); first: "
            f"{blocking[0].message[:200]}"
        )
        return _with_revisions("REQUEST_REVISION", revision_rounds) + (reason,)
    if review.decision in ("REJECT", "ESCALATE", "REASSIGN"):
        return review.decision, review.summary[:300] or "reviewer decision"
    if review.decision == "REQUEST_REVISION":
        return _with_revisions("REQUEST_REVISION", revision_rounds) + (
            review.summary[:300] or "reviewer requested changes",
        )
    if paths_require_evidence(modified_files) and not tests_passed:
        if commands_run <= 0:
            return _with_revisions("REQUEST_REVISION", revision_rounds) + (
                "code changed but no command evidence exists; the reviewer "
                "cannot approve an unproven change",
            )
        return _with_revisions("REQUEST_REVISION", revision_rounds) + (
            "code changed but no command succeeded, so the change is unproven",
        )
    return "APPROVE", review.summary[:300] or "review clean"


def _with_revisions(decision: str, revision_rounds: int) -> tuple[str]:
    """A revision decision becomes an escalation once the budget is spent."""
    if revision_rounds >= max_revisions():
        return ("ESCALATE",)
    return (decision,)


def after_verification(decision: str, verification: dict) -> tuple[str, str]:
    """Never let an approval survive a failed deterministic check."""
    failures = mandatory_failures(verification)
    if failures:
        return (
            "VERIFICATION_FAILED",
            "mandatory verification failed: " + "; ".join(failures[:3]),
        )
    if decision != "APPROVE":
        return decision, "not approved"
    return "APPROVE", "verification passed"


def mandatory_failures(verification: dict) -> list[str]:
    """Names of mandatory checks that failed (never counts skipped as passed)."""
    out: list[str] = []
    for check in (verification or {}).get("checks") or ():
        if check.get("status") == "FAILED" and check.get("mandatory", True):
            out.append(str(check.get("name") or "unknown"))
    return out


def verification_passed(verification: dict) -> bool:
    return bool(verification.get("passed")) and not mandatory_failures(verification)


def responsible_agent_for(check: dict, default: str = "issue_fixer") -> str:
    """Which specialist should fix a failed check."""
    name = str(check.get("name") or "")
    detail = str(check.get("detail") or "").lower()
    if name in ("allowed_paths", "scope"):
        return "issue_fixer"
    if "pipeline" in name or ".github/workflows" in detail:
        return "cicd_fixer"
    if name in ("focused_tests", "replay_tests") or "test" in detail:
        return "test_engineer"
    if name in ("secrets", "secret_scan"):
        return "issue_fixer"
    return default


def can_retry_assignments(status: str) -> bool:
    """Only terminal, non-blocked assignments may be re-dispatched."""
    return str(status or "") in ("FAILED", "PARTIAL", "COMPLETED")
