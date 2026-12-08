"""Review policy: who reviews, what counts, and what may never be approved.

The rules are intentionally mechanical:

- a reviewer agent type must differ from the agent type it reviews;
- a security-sensitive task always gets a security review;
- merging several reviews takes the strictest verdict, never the friendliest;
- blocking findings are consolidated into one revision request.
"""

from __future__ import annotations

from app.agents.contracts import ReviewFinding, ReviewReport

_SEVERITY_ORDER = {"blocker": 0, "major": 1, "minor": 2, "info": 3}
_DECISION_STRICTNESS = {
    "APPROVE": 0,
    "REQUEST_REVISION": 1,
    "REASSIGN": 2,
    "REJECT": 3,
    "ESCALATE": 4,
}


def reviewer_agents(profile) -> list[str]:
    """The reviewers a task needs, strongest first."""
    agents = ["code_reviewer"]
    if getattr(profile, "security_sensitive", False):
        agents.insert(0, "security_reviewer")
    return agents


def is_self_review(reviewer_agent: str, reviewed_agent: str) -> bool:
    """A reviewer may never review its own agent type."""
    return str(reviewer_agent or "") == str(reviewed_agent or "")


def merge(reviews: list[ReviewReport]) -> ReviewReport:
    """Combine reviewer verdicts, keeping the strictest decision and all findings."""
    if not reviews:
        return ReviewReport(
            decision="REQUEST_REVISION",
            summary="no reviewer produced a verdict",
            findings=(
                ReviewFinding(
                    severity="major",
                    category="review",
                    message="no structured review was produced",
                ),
            ),
        )
    findings: list[ReviewFinding] = []
    seen: set[tuple[str, str]] = set()
    for review in reviews:
        for finding in review.findings:
            key = (finding.severity, finding.message[:200])
            if key in seen:
                continue
            seen.add(key)
            findings.append(finding)
    findings.sort(key=lambda f: _SEVERITY_ORDER.get(f.severity, 9))
    strictest = max(
        (r.decision for r in reviews),
        key=lambda d: _DECISION_STRICTNESS.get(d, 1),
    )
    blocking = [f for f in findings if f.blocking]
    if blocking and strictest == "APPROVE":
        strictest = "REQUEST_REVISION"
    scope_ok = all(r.scope_compliant for r in reviews)
    if not scope_ok and strictest == "APPROVE":
        strictest = "REQUEST_REVISION"
    summary = " | ".join(r.summary[:200] for r in reviews if r.summary)[:900]
    return ReviewReport(
        decision=strictest,
        summary=summary or "combined review",
        findings=tuple(findings),
        scope_compliant=scope_ok,
        reviewer_agent="+".join(sorted({r.reviewer_agent for r in reviews})),
    )


def consolidate(findings) -> list[str]:
    """One consolidated revision instruction per finding (bounded)."""
    out: list[str] = []
    for finding in list(findings)[:10]:
        severity = str(getattr(finding, "severity", "info"))
        message = str(getattr(finding, "message", "") or "")[:300]
        suggestion = str(getattr(finding, "suggestion", "") or "")[:200]
        paths = ", ".join(getattr(finding, "paths", ()) or ())
        text = f"[{severity}] {message}"
        if paths:
            text += f" ({paths[:200]})"
        if suggestion:
            text += f" -> {suggestion}"
        out.append(text)
    return out


def scope_finding(files) -> ReviewFinding:
    """Build a finding for out-of-scope changes (defence in depth)."""
    paths = list(files or [])[:10]
    return ReviewFinding(
        severity="major",
        category="scope",
        message="changes outside the assigned scope: " + ", ".join(paths),
        paths=tuple(paths),
        suggestion="revert the unrelated changes or reassign them explicitly",
    )
