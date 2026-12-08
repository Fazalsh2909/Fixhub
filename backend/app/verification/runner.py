"""Gate 2: run every deterministic check over the integrated workspace.

The runner is the only caller of `checks`, and it is the component that decides
`passed`. Its rule is simple and enforced in one place: a mandatory check that
did not pass (FAILED or ERROR) fails verification; a check that could not run is
SKIPPED with its reason and never counted as a pass.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import datetime, timezone

from app.verification import checks as _checks
from app.verification import classifier, reports


@dataclass
class VerificationOutcome:
    passed: bool = False
    status: str = "FAILED"
    attempt: int = 1
    checks: list[dict] = field(default_factory=list)
    failures: list[dict] = field(default_factory=list)
    report_ref: str = ""
    summary: dict = field(default_factory=dict)
    duration_ms: int = 0

    def to_dict(self) -> dict:
        return {
            "passed": self.passed,
            "status": self.status,
            "attempt": self.attempt,
            "checks": self.checks,
            "failures": [f.get("name") for f in self.failures],
            "report_ref": self.report_ref,
            "summary": self.summary,
            "duration_ms": self.duration_ms,
        }

    def feedback(self) -> list[str]:
        """Consolidated revision instructions for the responsible agent."""
        return [classifier.feedback_for(check) for check in self.failures[:5]]

    def responsible_agent(self, default: str = "issue_fixer") -> str:
        if not self.failures:
            return default
        return classifier.responsible_agent(self.failures[0], default=default)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def run(
    db,
    *,
    task,
    orchestration_id: int | None,
    canonical: str,
    scopes: list,
    base_commit: str,
    commands: list,
    attempt: int = 1,
    trigger_type: str | None = None,
) -> VerificationOutcome:
    """Execute every check, persist the report, and return the verdict."""
    from app.agents import events
    from app.db.models import VerificationRun

    started = time.monotonic()
    row = VerificationRun(
        task_id=int(task.id),
        orchestration_id=orchestration_id,
        attempt=int(attempt),
        status="RUNNING",
        started_at=_utcnow(),
    )
    try:
        db.add(row)
        db.commit()
        db.refresh(row)
    except Exception:
        db.rollback()

    files = _checks.changed_files(canonical)
    ctx = _checks.CheckContext(
        canonical=canonical,
        files=files,
        scopes=scopes,
        base_commit=base_commit,
        commands=commands,
        trigger_type=str(trigger_type or getattr(task, "trigger_type", "issue")),
    )

    results: list[_checks.CheckResult] = [
        _checks.check_git_state(ctx),
        _checks.check_base_commit(ctx),
        _checks.check_diff(ctx),
        _checks.check_allowed_paths(ctx),
        _checks.check_secrets(ctx),
        _checks.check_generated(ctx),
        _checks.check_workflow_gate(ctx),
    ]
    results.extend(_checks.check_replay(ctx))
    results.append(
        _checks.check_configured(ctx, "backend_tests", "VERIFICATION_BACKEND_TEST_CMD")
    )
    results.append(
        _checks.check_configured(
            ctx, "frontend_tests", "VERIFICATION_FRONTEND_TEST_CMD"
        )
    )
    results.append(_checks.check_configured(ctx, "lint", "VERIFICATION_LINT_CMD"))
    results.append(_checks.check_configured(ctx, "types", "VERIFICATION_TYPE_CMD"))
    results.append(_checks.check_configured(ctx, "build", "VERIFICATION_BUILD_CMD"))

    # Test runs leave caches behind; they are not part of the change and must
    # never be committed by the publication step that follows.
    try:
        _checks.clean_transient(canonical)
    except Exception:
        pass

    payload = [r.to_dict() for r in results]
    failures = [
        check
        for check in payload
        if check.get("status") in (_checks.FAILED, _checks.ERROR)
        and check.get("mandatory", True)
    ]
    passed = not failures
    duration_ms = int((time.monotonic() - started) * 1000)
    outcome = VerificationOutcome(
        passed=passed,
        status="PASSED" if passed else "FAILED",
        attempt=int(attempt),
        checks=payload,
        failures=failures,
        duration_ms=duration_ms,
    )
    outcome.summary = reports.summary_dict(
        checks=payload,
        passed=passed,
        failures=failures,
        duration_ms=duration_ms,
    )
    try:
        stored = reports.write_report(
            task_id=int(task.id),
            run_id=int(row.id) if row.id else None,
            attempt=int(attempt),
            checks=payload,
            passed=passed,
        )
        outcome.report_ref = stored.get("ref", "")
        outcome.summary["report_ref"] = outcome.report_ref
        outcome.summary["report_checksum"] = stored.get("checksum", "")
    except Exception as exc:
        outcome.summary["report_error"] = str(exc)[:200]

    try:
        row.status = outcome.status
        row.finished_at = _utcnow()
        row.summary_json = _json(outcome.summary)
        row.report_ref = outcome.report_ref[:512]
        db.commit()
    except Exception:
        db.rollback()

    events.emit(
        db,
        task_id=int(task.id),
        type_="VERIFICATION_" + outcome.status,
        data={
            "attempt": int(attempt),
            "passed": passed,
            "failures": [str(f.get("name") or "") for f in failures][:10],
            "report": outcome.report_ref,
            "duration_ms": duration_ms,
        },
    )
    return outcome


def _json(data: dict) -> str:
    import json

    try:
        return json.dumps(data)[:20000]
    except (TypeError, ValueError):
        return "{}"
