"""Review schemas: parsing a reviewer's structured verdict.

The reviewer is an LLM, so its output is parsed defensively. A missing or
malformed verdict is never read as an approval: it becomes a REQUEST_REVISION
with an explicit finding, which the orchestrator then treats like any other.
"""

from __future__ import annotations

import json
import re

from app.agents.contracts import ReviewFinding, ReviewReport

_JSON_BLOCK = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL)


def parse_review(text: str) -> ReviewReport | None:
    """Extract a ReviewReport from a reviewer's final message, or None."""
    value = str(text or "")
    candidates = list(reversed(_JSON_BLOCK.findall(value)))
    stripped = value.strip()
    if stripped.startswith("{") and stripped.endswith("}"):
        candidates.insert(0, stripped)
    for candidate in candidates:
        try:
            data = json.loads(candidate)
        except ValueError:
            continue
        if not isinstance(data, dict):
            continue
        if "decision" not in data and "findings" not in data:
            continue
        report = ReviewReport(
            decision=str(data.get("decision") or "REQUEST_REVISION").upper(),
            summary=str(data.get("summary") or ""),
            findings=tuple(
                ReviewFinding.from_dict(f) for f in (data.get("findings") or [])
            ),
            scope_compliant=bool(data.get("scope_compliant", True)),
        )
        if report.decision not in (
            "APPROVE",
            "REQUEST_REVISION",
            "REJECT",
            "REASSIGN",
            "ESCALATE",
        ):
            report.decision = "REQUEST_REVISION"
        if not report.summary:
            report.summary = "reviewer returned a verdict without a summary"
        try:
            report.validate()
        except Exception:
            continue
        return report
    return None


def missing_verdict(reviewer_agent: str) -> ReviewReport:
    """The conservative result of a reviewer that produced no verdict."""
    return ReviewReport(
        decision="REQUEST_REVISION",
        summary=(
            f"{reviewer_agent} returned no structured verdict, so the change "
            "cannot be approved"
        ),
        findings=(
            ReviewFinding(
                severity="major",
                category="review",
                message="reviewer output was not a structured verdict",
                suggestion="re-run the review and return the required JSON block",
            ),
        ),
        reviewer_agent=reviewer_agent,
    )


def review_objective(knowledge, *, reviewer_agent: str) -> str:
    """The objective handed to a reviewer assignment."""
    target = (
        f"issue #{knowledge.issue_number}" if knowledge.trigger_type == "issue"
        else f"CI failure in '{knowledge.ci_job or 'unknown job'}'"
    )
    return (
        f"Review the integrated diff for {target}. Inspect the actual patch and "
        "the command evidence FixHub recorded; do not trust the author's "
        f"summary. Return the structured {reviewer_agent} verdict."
    )
