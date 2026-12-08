"""Verification reports: persisted, human-readable, bounded.

The database row carries the summary; the full report (with command output) is
written as an artifact so a 20 KB failure log never becomes a column value.
"""

from __future__ import annotations

from app.agents import artifacts


def render_markdown(
    *,
    task_id: int,
    attempt: int,
    checks: list[dict],
    passed: bool,
    base_commit: str = "",
) -> str:
    """Markdown report for humans and for the review artifact list."""
    lines = [
        f"# Verification report — task {task_id}, attempt {attempt}",
        "",
        f"- Result: **{'PASSED' if passed else 'FAILED'}**",
        f"- Base commit: `{(base_commit or 'n/a')[:12]}`",
        f"- Checks: {len(checks)}",
        "",
        "| check | status | mandatory | detail |",
        "| --- | --- | --- | --- |",
    ]
    for check in checks:
        detail = str(check.get("detail") or "").replace("|", "\\|")[:300]
        lines.append(
            f"| {check.get('name', '')} | {check.get('status', '')} | "
            f"{'yes' if check.get('mandatory', True) else 'no'} | {detail} |"
        )
    evidence = [
        (check.get("name"), check.get("evidence"))
        for check in checks
        if check.get("evidence")
    ]
    if evidence:
        lines.extend(["", "## Evidence", ""])
        for name, body in evidence:
            lines.append(f"### {name}")
            lines.append("```text")
            lines.append(str(body)[-4000:])
            lines.append("```")
            lines.append("")
    return "\n".join(lines) + "\n"


def write_report(
    *, task_id: int, run_id: int | None, attempt: int, checks: list[dict], passed: bool
) -> dict:
    """Persist the rendered report; returns the artifact metadata."""
    text = render_markdown(
        task_id=task_id, attempt=attempt, checks=checks, passed=passed
    )
    return artifacts.write_text(
        task_id=task_id,
        run_id=run_id,
        artifact_type=f"verification-{attempt}",
        text=text,
        ext=".md",
    )


def summary_dict(
    *, checks: list[dict], passed: bool, failures: list[dict], duration_ms: int
) -> dict:
    """Compact, JSON-safe summary for `verification_runs.summary_json`."""
    by_status: dict[str, int] = {}
    for check in checks:
        status = str(check.get("status") or "UNKNOWN")
        by_status[status] = by_status.get(status, 0) + 1
    return {
        "passed": bool(passed),
        "duration_ms": int(duration_ms),
        "counts": by_status,
        "checks": [
            {
                "name": check.get("name"),
                "status": check.get("status"),
                "mandatory": bool(check.get("mandatory", True)),
                "detail": str(check.get("detail") or "")[:400],
                "command": str(check.get("command") or "")[:200],
            }
            for check in checks
        ],
        "failures": [str(f.get("name") or "") for f in failures],
    }
