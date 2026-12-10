"""Specialist runtime: one assignment in, one validated report out.

It reuses the single-agent loop (`app/agent/loop.run_agent`) rather than
reimplementing it, and adds only what multi-agent execution needs:

- the registry's tool set and a server-side `ToolPolicy`,
- per-assignment budgets (model calls, tool calls, wall clock, tokens),
- an isolated workspace copy (modifying agents) or a shared snapshot
  (read-only agents),
- a patch artifact and a structured, evidence-backed report.

Anything the model says is data. Every fact in the report — modified files,
commands, exit codes — comes from what FixHub observed, and a claim without
evidence is dropped before the report is returned.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone

from app.agents import artifacts, budgets, context, events, policy, registry
from app.agents.contracts import (
    CommandEvidence,
    ContractError,
    SpecialistReport,
)
from app.workspaces import manager as _ws_manager
from app.workspaces import patches as _patches

_JSON_BLOCK = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL)
_TEST_PATH = re.compile(
    r"(^|/)(tests?|spec|__tests__)/|(^|/)test_[^/]*\.py$|_test\.(py|go)$|"
    r"\.(test|spec)\.(js|jsx|ts|tsx)$",
    re.IGNORECASE,
)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


@dataclass
class RunOutcome:
    """Everything the orchestrator needs to judge one agent run."""

    run_id: int = 0
    assignment_id: int = 0
    agent_type: str = ""
    status: str = "FAILED"
    report: SpecialistReport = field(default_factory=SpecialistReport)
    budget: dict = field(default_factory=dict)
    patch_ref: str = ""
    patch_checksum: str = ""
    patch_files: list[str] = field(default_factory=list)
    events: list[dict] = field(default_factory=list)
    error: str = ""
    workspace: str = ""

    def to_dict(self) -> dict:
        return {
            "run_id": self.run_id,
            "assignment_id": self.assignment_id,
            "agent_type": self.agent_type,
            "status": self.status,
            "report": self.report.to_dict(),
            "budget": self.budget,
            "patch_ref": self.patch_ref,
            "patch_checksum": self.patch_checksum,
            "patch_files": list(self.patch_files),
            "error": self.error,
        }


def _extract_json(text: str) -> dict:
    """Best-effort structured tail from a model's final message."""
    value = str(text or "")
    blocks = _JSON_BLOCK.findall(value)
    candidates = list(reversed(blocks))
    stripped = value.strip()
    if stripped.startswith("{") and stripped.endswith("}"):
        candidates.insert(0, stripped)
    for candidate in candidates:
        try:
            parsed = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(parsed, dict):
            return parsed
    return {}


def _as_tuple(value, limit: int = 20) -> tuple[str, ...]:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, tuple)):
        return ()
    out = [str(v).strip() for v in value if str(v).strip()]
    return tuple(out[:limit])


def _is_test_path(path: str) -> bool:
    return bool(_TEST_PATH.search(str(path or "")))


def _remote_sandbox() -> bool:
    """True when agent edits happen inside a microVM, not on the host copy."""
    try:
        from app.sandbox.backend import active_backend_name

        return active_backend_name() == "firecracker"
    except Exception:
        return False


def _sync_guest_edits(workspace: str) -> None:
    """Reconcile a microVM's guest tree into its host workspace copy.

    The patch is computed from the host copy, so this must succeed before
    extraction. It raises on any failure: a silent failure would produce an
    empty or stale patch that looks like "the agent changed nothing".
    """
    if not workspace or not _remote_sandbox():
        return
    from app.sandbox.backend import get_backend

    backend = get_backend("firecracker")
    sync = getattr(backend, "sync_to_host", None)
    if sync is None:  # pragma: no cover - capability canary
        raise RuntimeError(
            "the active sandbox backend cannot return agent edits to the host"
        )
    sync(workspace)


def _release_vm(workspace: str) -> None:
    """Destroy the per-run microVM. Best effort: never raises."""
    if not workspace or not _remote_sandbox():
        return
    try:
        from app.sandbox.backend import get_backend

        get_backend("firecracker").destroy(workspace)
    except Exception:
        pass


def _assign_run_id(db, run) -> int:
    db.add(run)
    db.commit()
    db.refresh(run)
    return int(run.id)


def _token_reader(buf):
    def _read():
        inp = sum(
            int(r.get("input_tokens") or 0)
            for r in (buf or [])
            if r.get("input_tokens") is not None
        )
        out = sum(
            int(r.get("output_tokens") or 0)
            for r in (buf or [])
            if r.get("output_tokens") is not None
        )
        return inp, out

    return _read


def run_assignment(
    db,
    *,
    task,
    assignment_row,
    knowledge: context.TaskKnowledge,
    canonical: str,
    llm_scope=None,
    provider: str = "",
    model: str = "",
    parent_run_id: int | None = None,
    lease_guard=None,
    is_cancelled=None,
    diff: str = "",
) -> RunOutcome:
    """Execute one assignment and return a report derived from real evidence."""
    from app.agent import loop as _loop
    from app.db.models import AgentArtifact, AgentRun
    from app.llm import client as _llm

    try:
        spec = registry.get(assignment_row.agent_type)
    except registry.UnknownAgent as exc:
        return RunOutcome(
            assignment_id=int(getattr(assignment_row, "id", 0) or 0),
            agent_type=str(getattr(assignment_row, "agent_type", "") or ""),
            error=str(exc),
            report=SpecialistReport(status="FAILED", summary=str(exc)),
        )
    try:
        assignment = registry_contract(assignment_row)
        assignment.validate()
        registry.validate_agent_type(assignment.agent_type)
    except ContractError as exc:
        return RunOutcome(
            assignment_id=int(getattr(assignment_row, "id", 0) or 0),
            agent_type=spec.agent_type,
            error=str(exc),
            report=SpecialistReport(
                status="FAILED", summary=f"invalid assignment: {exc}"
            ),
        )

    run = AgentRun(
        task_id=task.id,
        orchestration_id=assignment_row.orchestration_id,
        assignment_id=assignment_row.id,
        parent_run_id=parent_run_id,
        agent_type=spec.agent_type,
        role=spec.role[:64],
        status="RUNNING",
        provider=provider or "",
        model=model or "",
        attempt=int(getattr(assignment_row, "revision", 0) or 0) + 1,
        started_at=_utcnow(),
    )
    run_id = _assign_run_id(db, run)
    events.emit(
        db,
        task_id=task.id,
        type_="RUN_STARTED",
        data={
            "run_id": run_id,
            "agent_type": spec.agent_type,
            "role": spec.role,
            "assignment_id": assignment_row.id,
            "objective": assignment.objective[:500],
            "modifying": spec.modifying,
        },
        agent_run_id=run_id,
        assignment_id=assignment_row.id,
    )

    budget = budgets.budget_for(spec, overrides=assignment.budget or None)
    buf = _llm.start_usage_collection()
    tracker = budgets.BudgetTracker(budget, token_source=_token_reader(buf))
    tool_events: list[dict] = []
    workspace = ""
    outcome = RunOutcome(
        run_id=run_id,
        assignment_id=int(assignment_row.id),
        agent_type=spec.agent_type,
    )
    started_mono = time.monotonic()
    result = None
    error = ""

    def _on_tool(ev: dict) -> None:
        try:
            if ev.get("phase") == "completed" or ev.get("phase") is None:
                if ev.get("phase") != "model_completed":
                    duration_s = (int(ev.get("duration_ms") or 0) / 1000.0) if ev.get("tool") == "execute_code" else 0.0
                    tracker.note_tool_call(str(ev.get("tool") or ""), duration_s=duration_s)
                tool_events.append(ev)
            events.emit(
                db,
                task_id=task.id,
                type_="TOOL_CALL",
                data={
                    "agent_type": spec.agent_type,
                    "run_id": run_id,
                    "assignment_id": assignment_row.id,
                    "tool": ev.get("tool"),
                    "phase": ev.get("phase"),
                    "invocation_id": ev.get("invocation_id"),
                    "error": ev.get("error"),
                    "args": ev.get("args"),
                    "ok": bool(ev.get("ok")),
                    "blocked": bool(ev.get("blocked")),
                    "step": ev.get("step"),
                    "exit_code": ev.get("exit_code"),
                    "duration_ms": ev.get("duration_ms"),
                    "language": ev.get("language"),
                    "cancelled": ev.get("cancelled"),
                    "truncated": ev.get("truncated"),
                    "timed_out": ev.get("timed_out"),
                    "output": ev.get("output"),
                    "output_preview": ev.get("output_preview"),
                    "stdout_preview": ev.get("stdout_preview"),
                    "stderr_preview": ev.get("stderr_preview"),
                    "output_truncated": ev.get("output_truncated"),
                    "note": ev.get("note"),
                    "summary": str(ev.get("summary") or "")[:300],
                },
                agent_run_id=run_id,
                assignment_id=assignment_row.id,
            )
        except Exception:
            pass

    def _guard() -> str:
        # Fail closed: a budget that cannot be evaluated stops the run.
        reason = tracker.limit_reason()
        if reason:
            return reason
        try:
            from app.tasks import service as _svc

            return _svc._usage_limit_reason(db, task, buf) or ""
        except Exception as exc:
            return (
                f"task usage budget unreadable ({type(exc).__name__}); "
                "refusing further provider calls"
            )

    try:
        if spec.modifying:
            workspace = _ws_manager.prepare(
                canonical, task_id=task.id, run_id=run_id
            )
        else:
            workspace = _ws_manager.prepare_snapshot(canonical, task_id=task.id)
        tool_policy = policy.ToolPolicy.for_spec(spec, assignment.scope)
        bundle = context.build_context(spec, assignment, knowledge, diff=diff)
        if not spec.prompt():
            events.emit(
                db,
                task_id=task.id,
                type_="PROMPT_FALLBACK",
                data={"agent_type": spec.agent_type, "doc": spec.prompt_doc},
                agent_run_id=run_id,
                assignment_id=assignment_row.id,
            )
        result = _loop.run_agent(
            workspace=workspace,
            trigger_type=task.trigger_type or "issue",
            repository=task.repository,
            default_branch=knowledge.default_branch or "main",
            issue_title=task.issue_title or "",
            issue_body=task.issue_body or "",
            ci_info=knowledge.failure_logs,
            on_tool=_on_tool,
            is_cancelled=is_cancelled,
            deadline_mono=time.monotonic() + float(budget.max_runtime_s),
            lease_guard=lease_guard,
            request_guard=_guard,
            system_prompt=bundle.system_prompt,
            first_message=bundle.user_message,
            allowed_tools=spec.allowed_tools,
            tool_policy=tool_policy,
            max_tool_calls=budget.max_tool_calls,
            max_iterations=budget.max_model_calls,
        )
    except Exception as exc:  # agent crash: report it, never leak the traceback
        error = f"{type(exc).__name__}: {exc}"[:800]
        result = None

    records: list[dict] = []
    try:
        records = _llm.stop_usage_collection(buf) or []
    except Exception:
        records = []

    latency_ms = int((time.monotonic() - started_mono) * 1000)
    commands = _command_evidence(tool_events)
    patch = _patches.PatchResult()
    patch_meta: dict = {}
    if spec.modifying and result is not None and workspace:
        synced = True
        try:
            # Firecracker: the agent's edits live in its own microVM, so yank
            # them onto the host copy before diffing. A failed reconcile is an
            # error, never an empty patch.
            _sync_guest_edits(workspace)
        except Exception as exc:
            synced = False
            error = error or f"guest result sync failed: {exc}"[:400]
        try:
            patch = _patches.extract(canonical, workspace) if synced else patch
            if patch.ok and not patch.is_empty:
                stored = artifacts.write_text(
                    task_id=task.id,
                    run_id=run_id,
                    artifact_type="patch",
                    text=patch.text,
                )
                patch_meta = stored
                outcome.patch_ref = stored["ref"]
                outcome.patch_checksum = stored["checksum"]
                # The row is the durable index into the artifact file; the
                # orchestrator re-reads the patch from it and re-checks the
                # checksum before anything is applied to the canonical tree.
                try:
                    db.add(
                        AgentArtifact(
                            task_id=task.id,
                            agent_run_id=run_id,
                            artifact_type="patch",
                            storage_ref=str(stored["ref"])[:512],
                            checksum=str(stored["checksum"])[:64],
                            size_bytes=int(stored.get("size") or 0),
                            metadata_json=json.dumps(
                                {"files": list(patch.files)[:50]}
                            ),
                        )
                    )
                    db.commit()
                except Exception:
                    db.rollback()
            elif patch.error:
                error = error or patch.error
        except Exception as exc:
            error = error or f"patch extraction failed: {exc}"[:400]

    report = _build_report(
        spec=spec,
        result=result,
        error=error,
        patch=patch,
        commands=commands,
        tracker=tracker,
        patch_ref=outcome.patch_ref,
        patch_checksum=outcome.patch_checksum,
    )
    status = _run_status(report, result, error)
    outcome.status = status
    outcome.report = report
    outcome.budget = tracker.snapshot()
    outcome.patch_files = list(patch.files)
    outcome.events = tool_events
    outcome.error = error
    outcome.workspace = workspace

    try:
        run.status = status
        run.finished_at = _utcnow()
        run.latency_ms = latency_ms
        run.model_calls = len(records)
        run.tool_calls = int(getattr(result, "tool_calls", 0) or 0)
        run.commands_run = len(commands)
        run.input_tokens = _sum_or_none(records, "input_tokens")
        run.output_tokens = _sum_or_none(records, "output_tokens")
        run.total_tokens = _sum_or_none(records, "total_tokens")
        run.stop_reason = (report.stop_reason or "")[:64]
        run.error = (error or "")[:1000]
        run.summary = (report.summary or "")[:4000]
        run.workspace = (workspace or "")[:512]
        run.patch_sha256 = (outcome.patch_checksum or "")[:64]
        db.commit()
    except Exception:
        db.rollback()

    if spec.modifying and workspace:
        # The patch artifact is the durable record; the copy (and the microVM
        # that served it) are disposable.
        _release_vm(workspace)
        _ws_manager.cleanup(workspace)

    _record_usage(db, task, provider, model, records, result, report)
    events.emit(
        db,
        task_id=task.id,
        type_="RUN_FINISHED",
        data={
            "run_id": run_id,
            "agent_type": spec.agent_type,
            "status": status,
            "stop_reason": report.stop_reason,
            "model_calls": int(getattr(result, "model_calls", 0) or 0) or len(records),
            "model_time_s": float(getattr(result, "model_time_s", 0.0) or 0.0),
            "time_to_first_patch_s": getattr(result, "time_to_first_patch_s", None),
            "failed_tool_calls": int(getattr(result, "failed_tool_calls", 0) or 0),
            "tool_calls": int(getattr(result, "tool_calls", 0) or 0),
            "commands": len(commands),
            "patch": patch_meta.get("ref", ""),
            "error": error[:300],
            "budget": outcome.budget,
        },
        agent_run_id=run_id,
        assignment_id=assignment_row.id,
    )
    return outcome


def registry_contract(assignment_row):
    """Rebuild the validated contract from a persisted assignment row."""
    from app.agents.contracts import AssignmentSpec, Scope

    def _load(text: str, default):
        try:
            return json.loads(text or "null") or default
        except ValueError:
            return default

    scope_data = _load(getattr(assignment_row, "scope_json", ""), {}) or {}
    scope = Scope(
        allowed_paths=tuple(scope_data.get("allowed_paths") or ("**",)),
        forbidden_paths=tuple(scope_data.get("forbidden_paths") or ()),
        forbidden_actions=tuple(scope_data.get("forbidden_actions") or ()),
    )
    return AssignmentSpec(
        task_id=int(assignment_row.task_id),
        agent_type=str(assignment_row.agent_type),
        objective=str(assignment_row.objective or ""),
        base_commit=str(getattr(assignment_row, "base_commit", "") or ""),
        scope=scope,
        acceptance_criteria=tuple(_load(assignment_row.acceptance_json, [])),
        dependencies=tuple(_load(assignment_row.dependencies_json, [])),
        budget=dict(_load(assignment_row.budget_json, {}) or {}),
        revision=int(getattr(assignment_row, "revision", 0) or 0),
        parent_run_id=getattr(assignment_row, "parent_run_id", None),
        dedupe_key=str(getattr(assignment_row, "dedupe_key", "") or ""),
    )


def _sum_or_none(records: list[dict], key: str) -> int | None:
    values = [r.get(key) for r in records if r.get(key) is not None]
    return sum(int(v) for v in values) if values else None


def _command_evidence(tool_events: list[dict]) -> list[CommandEvidence]:
    out: list[CommandEvidence] = []
    for ev in tool_events or ():
        if ev.get("tool") not in ("run_command", "execute_code"):
            continue
        # `_summarise_args` never carries script bodies, so an
        # `execute_code` event has no `command` arg. Use its language as the
        # evidence label rather than persisting any script text.
        command = str((ev.get("args") or {}).get("command", "") or "").strip()
        if not command and ev.get("tool") == "execute_code":
            command = f"execute_code[{ev.get('language') or 'script'}]"
        if not command:
            continue
        out.append(
            CommandEvidence(
                command=command[:500],
                exit_code=ev.get("exit_code"),
                duration_ms=int(ev.get("duration_ms") or 0),
                timed_out=bool(ev.get("timed_out")),
            )
        )
    return out


def _build_report(
    *,
    spec: registry.AgentSpec,
    result,
    error: str,
    patch: "_patches.PatchResult",
    commands: list[CommandEvidence],
    tracker: budgets.BudgetTracker,
    patch_ref: str,
    patch_checksum: str,
) -> SpecialistReport:
    summary = str(getattr(result, "summary", "") or "")
    extra = _extract_json(text=summary) if summary else {}
    stop_reason = tracker.stop_reason or (
        "finished" if getattr(result, "finished", False) else "loop_stopped"
    )
    if error and not stop_reason:
        stop_reason = "error"
    status = "COMPLETED"
    if result is None:
        status = "FAILED"
    elif getattr(result, "cancelled", False):
        status = "BLOCKED"
        stop_reason = "cancelled"
    elif getattr(result, "lease_lost", False):
        status = "BLOCKED"
        stop_reason = "lease_lost"
    elif getattr(result, "usage_limited", False):
        status = "PARTIAL"
        stop_reason = "task_usage_limit"
    elif not getattr(result, "finished", False):
        status = "PARTIAL" if (patch.files or commands) else "FAILED"
    if error:
        status = "FAILED" if not patch.files else "PARTIAL"
        stop_reason = stop_reason or "error"

    root_causes = _as_tuple(extra.get("root_causes"), limit=3)
    root_cause = str(extra.get("root_cause") or "").strip()
    if not root_cause and root_causes:
        root_cause = root_causes[0]
    tests_added = _as_tuple(extra.get("tests_added"), limit=20)
    if not tests_added:
        tests_added = tuple(p for p in patch.files if _is_test_path(p))

    report = SpecialistReport(
        status=status,
        summary=(summary or error or f"{spec.agent_type} produced no report")[:4000],
        root_cause=root_cause[:1200],
        modified_files=tuple(patch.files),
        tests_added=tests_added,
        commands=tuple(commands),
        verification={
            "tests_passed": any(c.passed for c in commands),
            "commands_run": len(commands),
            "failed_commands": sum(
                1 for c in commands if not c.passed
            ),
            "patch_files": len(patch.files),
            "patch_available": bool(patch_ref),
            "budget": tracker.snapshot(),
        },
        known_risks=_as_tuple(extra.get("known_risks"), limit=10),
        outstanding=_as_tuple(extra.get("outstanding"), limit=10),
        handoff=str(extra.get("handoff") or "")[:500],
        patch_ref=patch_ref,
        patch_sha256=patch_checksum,
        agent_type=spec.agent_type,
        stop_reason=stop_reason[:64],
    )
    try:
        report.validate()
    except ContractError:
        # Never let a model's unsupported claim survive into the record.
        report.verification["tests_passed"] = False
        report.verification["claim_rejected"] = True
        report.validate()
    return report


def _run_status(report: SpecialistReport, result, error: str) -> str:
    if report.status == "BLOCKED":
        return "BLOCKED"
    if report.status == "FAILED" or result is None:
        return "FAILED"
    if report.status == "PARTIAL":
        return "PARTIAL"
    return "COMPLETED"


def _record_usage(db, task, provider, model, records, result, report) -> None:
    """Persist an LLMUsage row so cross-agent and per-task budgets both bind."""
    try:
        from app.tasks import service as _svc

        started = _utcnow()
        _svc._record_llm_usage(
            db,
            task,
            provider=provider or "",
            model=model or "",
            started=started,
            records=records or [],
            tool_calls=int(getattr(result, "tool_calls", 0) or 0),
            success=bool(report.is_success),
            error_category=(report.stop_reason or "")[:64],
        )
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass
