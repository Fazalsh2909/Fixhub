"""Deterministic agent loop: observe -> reason -> act.

The LLM chooses actions; FixHub controls execution. Tool calls are executed as
requested and their results are appended to the conversation. The loop stops
only on the hard caps (iterations, runtime, usage budget), lease loss,
cancellation, or the model finishing on its own.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import os
import re
import stat as _stat
import time
from collections import deque
from dataclasses import dataclass, field

from app.agent import observability as _obs
from app.agent import prompt as _prompt
from app.agent import tools as _tools
from app.config import settings
from app.llm import client as _llm


@dataclass
class LoopResult:
    finished: bool
    summary: str
    iterations: int
    tool_calls: int = 0
    events: list[dict] = field(
        default_factory=list
    )  # TOOL_CALL metadata for persistence
    cancelled: bool = False
    # True when a command ended cancellation-uncertain: termination was NOT
    # confirmed (transport failure / kill failure). Service maps this to
    # FAILED (never CANCELLED), emits CANCEL_UNCERTAIN, and cleanup keeps
    # the workspace quarantined until VM destruction is confirmed.
    cancelled_uncertain: bool = False
    cancel_reason: str = ""
    # execution lease. Service maps this to FAILED/lease_lost (never a silent
    # retry) so a fenced worker never performs further side effects.
    lease_lost: bool = False
    # Final hardening: set when a per-user usage limit fired. Service maps
    # this to FAILED/usage_limit with a USAGE_LIMIT_HIT event; no further
    # provider calls are made after the limit.
    usage_limited: bool = False
    usage_limit_reason: str = ""
    # Measured performance metrics for benchmarking. All values come from
    # real events/timers in this process; tokens stay None (unavailable)
    # here and are read from provider usage records by the caller.
    model_calls: int = 0
    model_time_s: float = 0.0
    execute_code_calls: int = 0
    script_time_s: float = 0.0
    failed_tool_calls: int = 0
    time_to_first_patch_s: float | None = None


@dataclass
class AgentState:
    """Explicit runtime state shared with the service layer."""

    workspace_root: str = ""
    branch: str = ""
    base_commit: str = ""
    changed_files: list[str] = field(default_factory=list)
    commands_run: int = 0
    ci_attempt: int = 0
    last_failure: str = ""
    last_successful_action: str = ""


def run_agent(
    *,
    workspace: str,
    trigger_type: str,
    repository: str,
    default_branch: str = "main",
    issue_title: str = "",
    issue_body: str = "",
    ci_info: str = "",
    on_tool=None,
    is_cancelled=None,
    ctx=None,
    deadline_mono: float | None = None,
    lease_guard=None,
    request_guard=None,
    system_prompt: str | None = None,
    first_message: str | None = None,
    allowed_tools=None,
    tool_policy=None,
    max_iterations: int | None = None,
    max_tool_calls: int | None = None,
) -> LoopResult:
    """Run the deterministic observe -> reason -> act loop.

    `on_tool` (optional) receives each TOOL_CALL event dict immediately after
    execution (live progress persistence). `is_cancelled` (optional callable)
    is checked every iteration and before every tool call; on cancel the loop
    stops with ``LoopResult.cancelled=True``. `ctx` (optional TaskContext)
    becomes the authoritative run context; loose kwargs are kept for callers
    that build it inline. `deadline_mono` (optional monotonic timestamp, Phase
    4.5) caps this invocation against a task-wide agent budget; the tighter
    of it and LLM_MAX_RUNTIME_S wins.
    `lease_guard` (optional callable -> bool, final hardening) is verified
    before every LLM request and after every tool execution; on loss the loop
    stops with ``LoopResult.lease_lost=True`` so the worker performs no
    further provider calls or side effects.
    `request_guard` (optional callable -> str, final hardening) is verified
    before every LLM request; it returns "" when another provider call is
    allowed or a non-empty limit reason when the per-user budget is spent.
    On a limit the loop stops with ``LoopResult.usage_limited=True`` without
    making the call.

    Multi-agent parameters (all optional; leaving them unset reproduces the
    single-agent behaviour exactly): `system_prompt` and `first_message`
    replace the built-in prompt and task message, `allowed_tools` narrows the
    tool schema list, `tool_policy` re-checks every call server-side,
    `max_iterations` / `max_tool_calls` apply per-assignment budgets.
    """
    from app.agent import context as _ctxmod

    if ctx is None:
        ctx = _ctxmod.TaskContext(
            workspace_root=workspace,
            repository=repository,
            default_branch=default_branch,
            trigger_type=trigger_type,
            issue=_ctxmod.IssueContext(title=issue_title, body=issue_body),
        )
        if trigger_type == "ci":
            ctx.ci = _ctxmod.CIContext(failure_logs=ci_info)
    # Phase 1: deterministic skill routing layered on the baseline prompt.
    # Unknown/unsupported triggers fail safely here (loop-level) as well as
    # service-level; never default to the wrong skill.
    from app.agent.skills import registry as _skills

    try:
        _skill = _skills.resolve_skill(ctx.trigger_type or trigger_type)
    except _skills.UnknownSkill as exc:
        return LoopResult(
            False, f"blocked: unknown trigger ({exc})", 0, 0, [], cancelled=False
        )
    if not ctx.skill:
        ctx.skill = _skill.name
    if not ctx.skill_instructions:
        try:
            ctx.skill_instructions = _skills.skill_prompt(_skill)
        except Exception:
            ctx.skill_instructions = ""
    workspace = ctx.workspace_root or workspace
    repository = ctx.repository or repository
    state = AgentState(
        workspace_root=workspace,
        branch=ctx.branch,
        base_commit=ctx.base_commit,
    )
    system_text = (
        str(system_prompt)
        if system_prompt is not None
        else _prompt.SYSTEM_PROMPT.format(repository=repository)
    )
    first_text = (
        str(first_message)
        if first_message is not None
        else _ctxmod.build_task_message(ctx)
    )
    messages = [
        {"role": "system", "content": system_text},
        {"role": "user", "content": first_text},
    ]
    # Multi-agent: an agent only sees the tools its registry entry declares.
    # `execute_code` additionally requires BATCHED_EXECUTION_ENABLED=1; the
    # flag is checked here (and again in tools.execute_code itself) so the
    # schema can never appear while the feature is off.
    tool_schemas = _tools.available_tool_schemas(allowed_tools)
    events: list[dict] = []
    tool_calls = 0
    model_calls = 0
    model_time_ms = 0
    execute_code_calls = 0
    script_time_ms = 0
    failed_tool_calls = 0
    first_patch_at: float | None = None
    # Fingerprint of the workspace at run start. After every tool call the
    # workspace is re-fingerprinted; the first run whose fingerprint differs
    # from the previous one marks time-to-first-patch, regardless of which
    # tool (write_file, edit_file, run_command, execute_code) or execution
    # method produced the change. Detection is bounded (see
    # _workspace_fingerprint): an oversized tree yields None and timing
    # falls back to the explicit write/edit rule below. Firecracker guests
    # reconcile into the host workspace only at sync points (git_status/
    # git_diff/tools completion paths), so a guest-only edit is detected at
    # the first sync that lands it on the host -- the same moment the host
    # workspace actually changes, and never earlier than that.
    _patch_baseline = _workspace_fingerprint(workspace)
    diagnosis = _diagnosis_brief(ctx)
    started = time.monotonic()
    iterations = 0

    def _emit(ev: dict) -> None:
        # Lifecycle markers (model/tool started) are transient progress
        # signals, not tool outcomes: they carry their own summaries and
        # must not pollute the event history the window compactor reads.
        if ev.get("phase") in ("started", "model_started"):
            if on_tool is not None:
                try:
                    on_tool(ev)
                except Exception:
                    pass
            return
        ev["summary"] = summarize_event(ev)
        if ev.get("phase") == "model_completed":
            ev["summary"] = "Model responded"
        events.append(ev)
        if on_tool is not None:
            try:
                on_tool(ev)
            except Exception:
                pass

    def _metrics_snapshot() -> dict:
        return {
            "model_calls": int(model_calls),
            "model_time_s": round(model_time_ms / 1000.0, 3),
            "execute_code_calls": int(execute_code_calls),
            "script_time_s": round(script_time_ms / 1000.0, 3),
            "failed_tool_calls": int(failed_tool_calls),
            "time_to_first_patch_s": (
                round(first_patch_at - started, 3) if first_patch_at is not None else None
            ),
        }

    def _cancelled() -> bool:
        try:
            return bool(is_cancelled and is_cancelled())
        except Exception:
            return False

    def _lease_ok() -> bool:
        if lease_guard is None:
            return True
        try:
            return bool(lease_guard())
        except Exception:
            return False

    def _lease_lost_result() -> LoopResult:
        _emit(
            {
                "tool": "lease_fence",
                "args": {"at": "pre_llm_request"},
                "ok": False,
                "blocked": True,
                "fenced": True,
                "step": tool_calls,
            }
        )
        return LoopResult(
            False,
            "lease lost before LLM request; stopping without side effects",
            iterations,
            tool_calls,
            events,
            lease_lost=True,
            **_metrics_snapshot(),
        )

    iteration_limit = int(settings.LLM_MAX_ITERATIONS)
    if (ctx.trigger_type or trigger_type) == "ci":
        iteration_limit = min(
            iteration_limit,
            max(1, int(getattr(settings, "LLM_CI_MAX_ITERATIONS", 24))),
        )
    if max_iterations is not None:
        iteration_limit = max(1, min(iteration_limit, int(max_iterations)))

    governor = _Governor()
    # Honesty-guard flag: a degenerate stop may be re-asked once per run.
    finish_reported = False
    for i in range(iteration_limit):
        iterations = i + 1
        if _cancelled():
            return LoopResult(
                False,
                "cancelled by user",
                iterations,
                tool_calls,
                events,
                cancelled=True,
                **_metrics_snapshot(),
            )
        # Final hardening: verify lease ownership before every LLM request.
        if not _lease_ok():
            return _lease_lost_result()
        # Final hardening: verify per-user usage budget before every LLM
        # request. The guard returns "" (allowed) or a limit reason. A guard
        # exception is fatal (fail closed): an unverifiable budget must never
        # authorize another paid provider call.
        if request_guard is not None:
            try:
                _limit_reason = request_guard()
            except Exception as exc:
                _limit_reason = (
                    f"budget check failed ({type(exc).__name__}); "
                    "stopping without further provider calls"
                )
            if _limit_reason:
                _emit(
                    {
                        "tool": "usage_limit",
                        "args": {"reason": _limit_reason},
                        "ok": False,
                        "blocked": True,
                        "limited": True,
                        "step": tool_calls,
                    }
                )
                return LoopResult(
                    False,
                    f"usage limit reached ({_limit_reason}); stopping without "
                    "further provider calls",
                    iterations,
                    tool_calls,
                    events,
                    usage_limited=True,
                    usage_limit_reason=_limit_reason,
                    **_metrics_snapshot(),
                )
        elapsed = time.monotonic() - started
        cap = settings.LLM_MAX_RUNTIME_S
        if deadline_mono is not None:
            cap = min(cap, max(0.0, deadline_mono - time.monotonic()))
        # NOTE: >= (not >): coarse clocks can return identical readings, and
        # a zero/negative remaining budget must stop immediately, every time.
        if elapsed >= cap:
            return LoopResult(
                False,
                "agent stopped: max runtime exceeded",
                iterations,
                tool_calls,
                events,
                **_metrics_snapshot(),
            )
        outbound = _window(messages, events, diagnosis)
        _model_started = time.monotonic()
        try:
            _model_label = _llm._active()[2]  # provider/model id, no key
        except Exception:
            _model_label = ""
        _emit(
            {
                "tool": "model",
                "phase": "model_started",
                "args": {"model": _model_label} if _model_label else {},
                "ok": True,
                "step": tool_calls,
            }
        )
        try:
            assistant = _llm.chat_completion(outbound, tools=tool_schemas)
            model_calls += 1
            model_time_ms += int((time.monotonic() - _model_started) * 1000)
        except Exception as exc:
            _emit(
                {
                    "tool": "model",
                    "phase": "model_completed",
                    "args": {},
                    "ok": False,
                    "error": _obs.redact_text(f"{type(exc).__name__}: {exc}")[:300],
                    "duration_ms": int((time.monotonic() - _model_started) * 1000),
                    "step": tool_calls,
                }
            )
            raise
        _emit(
            {
                "tool": "model",
                "phase": "model_completed",
                "args": {"model": _model_label} if _model_label else {},
                "ok": True,
                "duration_ms": int((time.monotonic() - _model_started) * 1000),
                "tool_call_count": len(assistant.tool_calls or []),
                "has_content": bool(assistant.content),
                "step": tool_calls,
            }
        )
        if not assistant.tool_calls:
            # Content-only reply ends the loop for every trigger. The loop
            # never coerces an edit and the summary makes no claim about the
            # workspace: the service verifies what actually changed and
            # routes CI reality — a green revision completes, a red one with
            # a zero diff goes to NEEDS_REVIEW (_no_changes_outcome).
            summary = (assistant.content or "").strip()[: settings.LLM_MAX_OUTPUT_BYTES]
            messages.append({"role": "assistant", "content": assistant.content or ""})
            # Honesty guard (production task #76): an agent that stops with
            # no workspace change and an empty "report" is a degenerate end
            # — no one can act on it. Re-ask ONCE for the report itself;
            # this never demands an edit (an explicit no-safe-fix statement
            # with evidence is a complete finish). A run that produced work
            # (state.changed_files) is never nagged, and a second
            # degenerate stop ends exactly as before.
            if (
                not finish_reported
                and not state.changed_files
                and not _substantial(summary)
            ):
                finish_reported = True
                _emit(
                    {
                        "tool": "finish_report",
                        "args": {},
                        "ok": True,
                        "guarded": True,
                        "step": tool_calls,
                    }
                )
                messages.append({"role": "user", "content": FINISH_REPORT_TEXT})
                continue
            return LoopResult(
                True,
                summary or "(agent finished without a final report)",
                iterations,
                tool_calls,
                events,
                **_metrics_snapshot(),
            )
        # execute tools
        messages.append(
            {
                "role": "assistant",
                "content": assistant.content or "",
                "tool_calls": [
                    {
                        "id": tc.id,
                        "type": "function",
                        "function": {
                            "name": tc.name,
                            "arguments": json.dumps(tc.arguments),
                        },
                    }
                    for tc in assistant.tool_calls
                ],
            }
        )
        for tc in assistant.tool_calls:
            # Per-assignment tool budget: stop before executing, never after.
            if max_tool_calls is not None and tool_calls >= int(max_tool_calls):
                _emit(
                    {
                        "tool": "budget",
                        "args": {"limit": int(max_tool_calls)},
                        "ok": False,
                        "blocked": True,
                        "budget": True,
                        "step": tool_calls,
                    }
                )
                return LoopResult(
                    False,
                    "agent stopped: tool-call budget reached",
                    iterations,
                    tool_calls,
                    events,
                    **_metrics_snapshot(),
                )
            if _cancelled():
                return LoopResult(
                    False,
                    "cancelled by user",
                    iterations,
                    tool_calls,
                    events,
                    cancelled=True,
                    **_metrics_snapshot(),
                )
            tool_calls += 1
            args = tc.arguments or {}
            # Observability: narration is the agent's visible progress text
            # beside this batch of calls. Provider text only, never hidden
            # reasoning; emitted on the first call event of the batch.
            batch_note = _batch_note(assistant.content)
            _tool_started = time.monotonic()
            # Tool-start marker: the feed shows this call as running before
            # its result exists. Args are the same sanitised operational
            # metadata the completion event carries (never file bodies).
            _emit(
                {
                    "tool": tc.name,
                    "phase": "started",
                    "invocation_id": tc.id or "",
                    "args": _summarise_args(args),
                    "ok": True,
                    "step": tool_calls,
                }
            )
            blocked = governor.before(tc.name, args)
            if blocked is not None:
                result = blocked
                meta: dict = {}
                ok = False
                governor.blocked_step(tc.name, args)
            else:
                cached = governor.cached(tc.name, args)
                _kwargs: dict = {}
                if is_cancelled is not None and _call_accepts_cancel(_execute):
                    _kwargs["is_cancelled"] = _cancelled
                # A batched script may run for minutes; it must never outlive
                # the task's runtime budget. The deadline is threaded into the
                # tool so its timeout is clamped to the time actually left.
                if deadline_mono is not None and _accepts_kwarg(
                    _execute, "deadline_mono"
                ):
                    _kwargs["deadline_mono"] = deadline_mono
                _raw_result = (
                    cached
                    if cached is not None
                    else (
                        _execute(workspace, tc.name, args, **_kwargs)
                        if tool_policy is None
                        else _execute(workspace, tc.name, args, tool_policy, **_kwargs)
                    )
                )
                result = _compact_tool_result(tc.name, _raw_result)
                meta = {}
                if tc.name in ("run_command", "execute_code"):
                    # Parse the RAW result: compaction clips the middle and
                    # can cut the exit_code/label block the parse needs.
                    meta = _parse_command_result(_raw_result)
                if meta:
                    _script_body = (
                        str(args.get("command", "")) if tc.name == "run_command"
                        else str(args.get("code", ""))
                    )
                    excerpt = (
                        ""
                        if _command_reads_files(_script_body)
                        else _output_excerpt(result, command=_script_body)
                    )
                    if excerpt:
                        meta["output"] = excerpt
                    elif not _command_reads_files(_script_body):
                        # Bounded, redacted split previews. A script that
                        # dumps files gets no preview at all, matching the
                        # run_command rule that file content never persists.
                        _out, _err, _trunc = _obs.stdout_stderr_preview(result)
                        if _out:
                            meta["stdout_preview"] = _out
                        if _err:
                            meta["stderr_preview"] = _err
                        if _trunc:
                            meta["output_truncated"] = True
                elif tc.name != "run_command":
                    # Bounded, redacted output preview for every other tool
                    # (search hits, listings, git output, write results).
                    # read_file/git_diff are reduced inside output_preview
                    # so file bodies and full diffs never enter an event.
                    # execute_code lands here only when it did not produce a
                    # parseable command block (ERROR/timeout rendering), which
                    # is still bounded and redacted.
                    _preview, _trunc = _obs.output_preview(result, name=tc.name)
                    if _preview:
                        meta["output_preview"] = _preview
                    if _trunc:
                        meta["output_truncated"] = True
                # exit_code is authoritative (null = timeout). A non-zero
                # command is a failed command, not a successful action: it must
                # never count as progress or investigation evidence.
                failed_command = bool(meta) and (
                    meta.get("timed_out") is True
                    or meta.get("cancelled_uncertain") is True
                    or meta.get("cancelled") is True
                    or (
                        meta.get("exit_code") is not None
                        and meta.get("exit_code") != 0
                    )
                )
                ok = not result.startswith("ERROR") and not failed_command
                governor.after(tc.name, args, result, ok)
            if ok:
                state.last_successful_action = tc.name
                if tc.name in ("write_file", "edit_file"):
                    p = str(args.get("path", ""))
                    if p and p not in state.changed_files:
                        state.changed_files.append(p)
                if tc.name in ("run_command", "execute_code"):
                    state.commands_run += 1
            else:
                state.last_failure = result[:500]
            ev = {
                "tool": tc.name,
                "phase": "completed",
                "invocation_id": tc.id or "",
                "args": _summarise_args(args),
                "ok": ok,
                "step": tool_calls,
                # Observability: real measured execution time of this call
                # (cached reads included), for every tool, not just commands.
                "duration_ms": int((time.monotonic() - _tool_started) * 1000),
            }
            if batch_note:
                ev["note"] = batch_note
                batch_note = ""
            ev.update(meta)
            if blocked is not None:
                ev["blocked"] = True
                ev["governor"] = True
            if tc.name == "execute_code" and blocked is None:
                execute_code_calls += 1
                script_time_ms += int(ev.get("duration_ms") or 0)
            if not ok and blocked is None:
                failed_tool_calls += 1
            if ok and tc.name in ("write_file", "edit_file") and first_patch_at is None:
                first_patch_at = time.monotonic()
            # Tool-agnostic first-patch detection: fingerprint once after each
            # completed tool call (blocked/cancelled calls never ran, so skip
            # them; once a patch is timed, fingerprinting stops entirely).
            # A fingerprint change from ANY tool/method counts. A None result
            # (oversized bound) simply keeps the explicit rule above; a real
            # filesystem error propagates instead of masquerading as no patch.
            if (
                first_patch_at is None
                and blocked is None
                and not meta.get("cancelled")
                and not meta.get("cancelled_uncertain")
            ):
                _now_fp = _workspace_fingerprint(workspace)
                if _now_fp is not None:
                    if _patch_baseline is not None and _now_fp != _patch_baseline:
                        first_patch_at = time.monotonic()
                    _patch_baseline = _now_fp
            _emit(ev)
            messages.append({"role": "tool", "tool_call_id": tc.id, "content": result})
            # Cancellation-uncertain: stop now, never continue the batch.
            # Termination was not confirmed; the service maps this to
            # FAILED/CANCEL_UNCERTAIN (never a clean CANCELLED) and keeps
            # the workspace quarantined until destruction is confirmed.
            if meta.get("cancelled_uncertain"):
                return LoopResult(
                    False,
                    "cancellation uncertain: termination not confirmed; workspace quarantined",
                    iterations,
                    tool_calls,
                    events,
                    cancelled=False,
                    cancelled_uncertain=True,
                    cancel_reason=str(result[:300]),
                    **_metrics_snapshot(),
                )
            # A cancelled command (Stop during execution) ends the run here:
            # never feed its result to the model or start another tool.
            if meta.get("cancelled") or _cancelled():
                return LoopResult(
                    False,
                    "cancelled by user",
                    iterations,
                    tool_calls,
                    events,
                    cancelled=True,
                    **_metrics_snapshot(),
                )
            # Recovery nudge after a stretch of redundant activity; stop
            # honestly if the run cannot produce new evidence.
            note = governor.nudge()
            if note:
                messages.append({"role": "user", "content": note})
            if governor.stalled():
                _emit(
                    {
                        "tool": "stall",
                        "args": {},
                        "ok": False,
                        "blocked": True,
                        "stalled": True,
                        "step": tool_calls,
                    }
                )
                return LoopResult(
                    False,
                    "stalled: repeated actions produced no new evidence",
                    iterations,
                    tool_calls,
                    events,
                    **_metrics_snapshot(),
                )
            # Final hardening: revalidate after every tool execution. A slow
            # tool (or a reap during execution) must not continue the batch
            # or reach the next LLM request on a dead lease.
            if not _lease_ok():
                _emit(
                    {
                        "tool": "lease_fence",
                        "args": {"at": "post_tool", "after": tc.name},
                        "ok": False,
                        "blocked": True,
                        "fenced": True,
                        "step": tool_calls,
                    }
                )
                return LoopResult(
                    False,
                    "lease lost after tool execution; stopping without " "side effects",
                    iterations,
                    tool_calls,
                    events,
                    lease_lost=True,
                    **_metrics_snapshot(),
                )
    return LoopResult(
        False,
        "agent stopped: max iterations exceeded",
        iterations,
        tool_calls,
        events,
        **_metrics_snapshot(),
    )


def _clip_middle(text: str, limit: int) -> str:
    """Bound context while preserving both the beginning and the diagnostic tail."""
    text = str(text or "")
    limit = max(0, int(limit))
    if len(text) <= limit:
        return text
    marker = f"\n...[omitted {len(text) - limit} characters]...\n"
    if limit <= len(marker):
        return text[:limit]
    budget = limit - len(marker)
    head = int(budget * 0.65)
    tail = budget - head
    return text[:head] + marker + (text[-tail:] if tail else "")


def _message_size(message: dict) -> int:
    """Approximate serialized request size in characters (includes tool args)."""
    try:
        return len(json.dumps(message, ensure_ascii=False, separators=(",", ":")))
    except (TypeError, ValueError):
        return len(str(message))


def _compact_tool_result(name: str, result: str) -> str:
    """Keep tool output useful, but prevent one log/diff from dominating context."""
    base = max(1000, int(getattr(settings, "LLM_TOOL_RESULT_MAX_CHARS", 3000) or 3000))
    # A targeted read of the file the failure points to must survive the
    # generic clip: a 3000-char read_file cut off the exact lines the model
    # had to edit, forcing blind edits or re-read loops (production CI run).
    read_cap = max(
        base, int(getattr(settings, "LLM_READ_RESULT_MAX_CHARS", 10000) or 10000)
    )
    limits = {
        "list_directory": min(base, 1800),
        "read_file": read_cap,
        "search_code": min(base, 3000),
        "write_file": min(base, 500),
        "edit_file": min(base, 500),
        "run_command": min(base, 4000),
        "execute_code": min(base, 4000),
        "git_status": min(base, 1800),
        "git_diff": read_cap,
    }
    return _clip_middle(result, limits.get(name, base))


def _compact_history_message(
    message: dict, call_names: dict[str, str] | None = None
) -> dict:
    """Copy a historical message, omitting bulky payloads already applied to disk.

    `call_names` maps tool_call_id -> tool name so historical role "tool"
    results are compacted with the cap of the tool that produced them (a
    historical read_file keeps its larger read allowance instead of the
    generic baseline).
    """
    import copy as _copy

    out = _copy.deepcopy(message)
    if isinstance(out.get("content"), str):
        cap = 600 if out.get("role") == "assistant" and out.get("tool_calls") else 1200
        out["content"] = _clip_middle(out["content"], cap)
    calls = out.get("tool_calls") or []
    for call in calls:
        fn = call.get("function") or {}
        name = str(fn.get("name") or "")
        raw = fn.get("arguments") or "{}"
        try:
            args = json.loads(raw) if isinstance(raw, str) else dict(raw)
        except (TypeError, ValueError):
            fn["arguments"] = "{}"
            continue
        if name == "write_file":
            content = args.get("content")
            if isinstance(content, str) and len(content) > 160:
                args["content"] = f"[{len(content)} characters omitted from history; file was written]"
        elif name == "edit_file":
            for field_name in ("old", "new"):
                value = args.get(field_name)
                if isinstance(value, str):
                    args[field_name] = _clip_middle(value, 240)
        elif name == "run_command" and isinstance(args.get("command"), str):
            args["command"] = _clip_middle(args["command"], 500)
        elif name == "execute_code" and isinstance(args.get("code"), str):
            args["code"] = _clip_middle(args["code"], 500)
        elif name == "search_code" and isinstance(args.get("pattern"), str):
            args["pattern"] = _clip_middle(args["pattern"], 240)
        fn["arguments"] = json.dumps(args, ensure_ascii=False, separators=(",", ":"))
    if out.get("role") == "tool" and isinstance(out.get("content"), str):
        name = (call_names or {}).get(str(out.get("tool_call_id") or ""))
        out["content"] = _compact_tool_result(name, out["content"])
    return out


def _fit_history_span(span: list[dict], budget: int) -> list[dict] | None:
    """Shrink a single exchange enough to fit without breaking tool-call pairing."""
    import copy as _copy

    fitted = _copy.deepcopy(span)
    tool_messages = [m for m in fitted if m.get("role") == "tool"]
    if not tool_messages:
        return fitted if sum(_message_size(m) for m in fitted) <= budget else None
    # Tool outputs share the remaining budget. Keep both ends (test failures often
    # appear at the end of stderr), and keep every response paired to its call ID.
    fixed = sum(_message_size(m) for m in fitted if m.get("role") != "tool")
    per_result = max(120, (budget - fixed - 200) // max(1, len(tool_messages)))
    for message in tool_messages:
        message["content"] = _clip_middle(str(message.get("content", "")), per_result)
    if sum(_message_size(m) for m in fitted) <= budget:
        return fitted
    return None


# Sliding-window repeat detection. Cycling through previously seen reads and
# commands (interleaved with novel ones) is the observed production failure
# mode: task #66 re-explored the whole repo after a successful edit until the
# token budget died, while the consecutive no-evidence counter kept resetting
# on every novel key. Unlike that counter, this window survives novel
# interludes and cannot be reset by pointless exploration.
REPEAT_NUDGE_WINDOW = 12
REPEAT_NUDGE_LIMIT = 8
REPEAT_STOP_WINDOW = 20
REPEAT_STOP_LIMIT = 13

# Honesty guard for degenerate finishes (production task #76): when the loop
# ends on a content-only reply with zero successful workspace mutations, the
# reply must carry a real report. Below this length it is re-asked for once;
# a second degenerate stop ends the run as before. The pressure is toward
# REPORTING the outcome — never toward editing.
FINISH_MIN_SUMMARY_CHARS = 40
FINISH_REPORT_TEXT = (
    "Runtime note: your last reply was empty or not a report. End now with "
    "the conclusion: the root cause and what changed in the workspace (if "
    "anything), or — if no safe fix exists — say so explicitly with the "
    "evidence that justifies it. Do not start new exploration and do not "
    "edit anything new."
)


def _substantial(summary: str, *, min_chars: int = FINISH_MIN_SUMMARY_CHARS) -> bool:
    """True when a final reply is substantive enough to act on."""
    return len((summary or "").strip()) >= min_chars


def _read_digest(content: str, head: int = 10, tail: int = 8, cap: int = 1400) -> str:
    """Bounded head/tail digest of a cached read.

    Returning the full content again on every identical read re-injects the
    whole file into context (the production run burned its budget re-reading
    the same workflow). The digest keeps orientation anchors without the token
    cost.
    """
    lines = content.split("\n")
    if len(lines) <= head + tail + 2:
        return content[:cap]
    omitted = len(lines) - head - tail
    out = (
        "\n".join(lines[:head])
        + f"\n... [{omitted} middle lines omitted; identical to the first read] ...\n"
        + "\n".join(lines[-tail:])
    )
    return out[:cap]


class _Governor:
    """General-purpose runtime safeguards (never dictates the plan).

    Observes tool activity and refuses *redundant execution*: repeated reads
    are answered from a mutation-invalidated cache, identical failing
    commands/edits are bounded, and a run with no new evidence is nudged once
    and then stopped honestly. The model remains free to choose any action.
    """

    READ_TOOLS = {
        "read_file",
        "list_directory",
        "search_code",
        "git_status",
        "git_diff",
    }
    MUTATION_TOOLS = {"write_file", "edit_file"}

    def __init__(self) -> None:
        self.read_cache: dict[str, str] = {}
        self.read_hits: dict[str, int] = {}
        self.failed_edits: dict[str, int] = {}
        self.cmd_results: dict[str, str] = {}
        self.cmd_failures: dict[str, int] = {}
        self.no_evidence = 0
        self.nudges = 0
        self.recent: deque[str] = deque(maxlen=REPEAT_STOP_WINDOW)
        self.path_reads: dict[str, int] = {}

    @staticmethod
    def _key(name: str, args: dict) -> str:
        try:
            return name + ":" + json.dumps(args, sort_keys=True, ensure_ascii=False)
        except (TypeError, ValueError):
            return name + ":" + str(args)

    @staticmethod
    def _window_key(name: str, args: dict) -> str:
        """Repeat-window key, path-normalized for the read/list tools.

        Jittered offset/limit arguments must not make re-reads of the same
        path look novel: production task #68 paged one 77-line workflow ~30
        times with varying offset/limit, and every call was a brand-new
        exact-args key that evaded repeat detection while burning budget.
        """
        if name in ("read_file", "list_directory"):
            return name + ":" + str((args or {}).get("path", ""))
        return _Governor._key(name, args)

    def before(self, name: str, args: dict) -> str | None:
        """Return a suppression/block message, or None to execute."""
        key = self._key(name, args)
        if name == "edit_file":
            if self.failed_edits.get(key, 0) >= int(
                getattr(settings, "LLM_REPEAT_SUPPRESS_FAILED_EDITS", 5)
            ):
                return (
                    "ERROR: this exact edit already failed repeatedly. Re-read the "
                    "file (or the closest lines from the last error), then make a "
                    "different edit."
                )
        if name in ("run_command", "execute_code"):
            if self.cmd_failures.get(key, 0) >= int(
                getattr(settings, "LLM_REPEAT_SUPPRESS_COMMANDS", 3)
            ):
                return (
                    "ERROR: this exact command already failed repeatedly. Change "
                    "the command, inspect the error, or take a different approach."
                )
        if name in ("read_file", "list_directory"):
            path = str((args or {}).get("path", ""))
            seen = self.path_reads.get(path, 0)
            cap = max(1, int(getattr(settings, "LLM_MAX_READS_PER_PATH", 4)))
            if path and seen >= cap:
                return (
                    f"ERROR: '{path}' has already been read {seen} times; further "
                    "reads of this path are blocked. You already have its content: "
                    "act on what you have — make the edit, verify it with the "
                    "git_diff tool, or finish the task."
                )
        if name in self.READ_TOOLS:
            hits = self.read_hits.get(key, 0)
            cap = int(getattr(settings, "LLM_REPEAT_SUPPRESS_READS", 3))
            if hits > cap:
                return (
                    "ERROR: identical read suppressed (already returned "
                    f"{cap + 1} times). The workspace has not changed; use a "
                    "different path/range or act on what you have."
                )
        return None

    def cached(self, name: str, args: dict) -> str | None:
        """Cached read result (with a provenance note), or None to execute."""
        if name not in self.READ_TOOLS:
            return None
        key = self._key(name, args)
        if key not in self.read_cache:
            return None
        self.read_hits[key] = self.read_hits.get(key, 0) + 1
        return (
            _read_digest(self.read_cache[key])
            + "\n[cached: identical read; workspace unchanged since the first result]"
        )

    def after(self, name: str, args: dict, result: str, ok: bool) -> None:
        key = self._key(name, args)
        self.recent.append(self._window_key(name, args))
        if name in ("read_file", "list_directory"):
            path = str((args or {}).get("path", ""))
            if path:
                self.path_reads[path] = self.path_reads.get(path, 0) + 1
        evidence = False
        if name in self.MUTATION_TOOLS:
            if ok:
                # A real mutation invalidates every cached read.
                self.read_cache.clear()
                self.read_hits.clear()
                self.failed_edits.pop(key, None)
                # The workspace changed, so per-path read counts no longer
                # describe what the model has seen: fresh reads of the NEW
                # content (paging the file it just fixed) are legitimate
                # work, not the chunked-paging loop this cap was built for.
                self.path_reads.clear()
                evidence = True
            else:
                if name == "edit_file":
                    self.failed_edits[key] = self.failed_edits.get(key, 0) + 1
        elif name in self.READ_TOOLS:
            if key not in self.read_cache:
                self.read_cache[key] = result
                evidence = True
            self.read_hits[key] = self.read_hits.get(key, 0) + 1
        elif name in ("run_command", "execute_code"):
            # Commands can mutate the workspace (formatters, git checkout,
            # codegen), so a cached read may be stale afterwards. Drop the
            # cached content but keep hit counts: the anti-repeat bounds and
            # stall detector must still apply.
            self.read_cache.clear()
            previous = self.cmd_results.get(key)
            if previous is None or previous != result:
                evidence = True
            self.cmd_results[key] = result
            if ok:
                self.cmd_failures.pop(key, None)
            else:
                self.cmd_failures[key] = self.cmd_failures.get(key, 0) + 1
        if evidence:
            self.no_evidence = 0
            self.nudges = 0
        else:
            self.no_evidence += 1

    def blocked_step(self, name: str = "", args: dict | None = None) -> None:
        """A suppressed/blocked tool call produced no new evidence.

        Without this, a model looping on a suppressed read would never trip
        the stall detector (blocked calls skip `after`), spinning until the
        hard iteration cap.
        """
        if name:
            self.recent.append(self._window_key(name, args or {}))
        self.no_evidence += 1

    def _repeat_count(self, window: int) -> tuple[int, int]:
        """(repeats, total) over the last `window` tool keys.

        A repeat is a key already seen earlier inside the window.
        """
        items = list(self.recent)[-window:]
        if not items:
            return 0, 0
        seen: set[str] = set()
        repeats = 0
        for k in items:
            if k in seen:
                repeats += 1
            else:
                seen.add(k)
        return repeats, len(items)

    def nudge(self) -> str | None:
        window = max(2, int(getattr(settings, "LLM_STALL_WINDOW", 8)))
        if self.nudges >= 2:
            return None
        if self.no_evidence >= window:
            self.nudges += 1
            return (
                "Runtime note: the last several actions produced no new evidence "
                "(identical reads/commands or rejected edits). Stop repeating them: "
                "read a different region, change the command, or make the concrete "
                "edit you already have enough information for."
            )
        repeats, total = self._repeat_count(REPEAT_NUDGE_WINDOW)
        if total >= REPEAT_NUDGE_WINDOW and repeats >= REPEAT_NUDGE_LIMIT:
            self.nudges += 1
            return (
                "Runtime note: most of your recent tool calls repeated earlier "
                "reads/commands. Cycling through the same files will not finish "
                "the task: make the concrete edit you already have enough "
                "information for, verify it once with the git_diff tool, and "
                "finish."
            )
        return None

    def stalled(self) -> bool:
        window = max(2, int(getattr(settings, "LLM_STALL_WINDOW", 8)))
        if self.no_evidence >= 2 * window:
            return True
        repeats, total = self._repeat_count(REPEAT_STOP_WINDOW)
        return total >= REPEAT_STOP_WINDOW and repeats >= REPEAT_STOP_LIMIT


def _diagnosis_brief(ctx) -> str:
    """One-line failure pointer that survives every compaction.

    The task message is clipped when large and older exchanges are condensed,
    so without this the model loses the error it is meant to fix and re-reads
    the same file. Deterministic, bounded, never raises.
    """
    try:
        if (getattr(ctx, "trigger_type", "") or "") != "ci":
            return ""
        from app.agent import context as _ctxmod

        ci = getattr(ctx, "ci", None)
        if ci is None:
            return ""
        parts: list[str] = []
        if ci.job:
            parts.append(f"job={str(ci.job)[:80]}")
        if ci.step:
            parts.append(f"step={str(ci.step)[:120]}")
        signal = _ctxmod.failure_signal(ci.failure_logs)
        if signal:
            parts.append(f"error={signal}")
        if ci.changed_files:
            parts.append(f"files={str(ci.changed_files)[:160]}")
        if not parts:
            return ""
        return _clip_middle("CI failure — " + "; ".join(parts), 500)
    except Exception:
        return ""


def _state_brief(events: list[dict], brief: str = "") -> str:
    """Deterministic state brief from persisted tool events (no LLM call).

    Replaces the generic "tool X ran N times" recap when older exchanges are
    condensed out of the window: files read, files changed, commands with
    exit codes, and failure counts, so a resumed context knows the story
    instead of just the statistics. `brief` carries the trigger diagnosis
    (job/step/error), which must survive compaction. Bounded; never raises.
    """
    try:
        if not events:
            return brief or "No tool calls yet."
        reads: list[str] = []
        changed: list[str] = []
        commands: list[str] = []
        failed = 0
        for ev in events or []:
            if not isinstance(ev, dict):
                continue
            name = str(ev.get("tool", "?"))
            args = ev.get("args", {}) or {}
            ok = bool(ev.get("ok", True))
            if name == "read_file" and ok:
                path = str(args.get("path", ""))[:120]
                if path and path not in reads:
                    reads.append(path)
            elif name in ("write_file", "edit_file") and ok:
                path = str(args.get("path", ""))[:120]
                if path and path not in changed:
                    changed.append(path)
            elif name == "run_command":
                cmd = str(args.get("command", ""))[:100]
                commands.append(f"`{cmd}` -> exit {ev.get('exit_code', '?')}")
            elif name == "execute_code":
                commands.append(
                    f"`execute_code[{ev.get('language') or args.get('language') or 'script'}]` -> exit {ev.get('exit_code', '?')}"
                )
            if not ok:
                failed += 1
        parts = []
        if reads:
            parts.append("Read: " + ", ".join(reads[-8:]))
        if changed:
            parts.append("Changed: " + ", ".join(changed[-8:]))
        if commands:
            parts.append("Ran: " + "; ".join(commands[-4:]))
        if failed:
            parts.append(f"Failed calls: {failed}")
        if not parts:
            return brief or "No completed tool calls yet."
        return _clip_middle(
            (brief + " | " if brief else "") + " | ".join(parts), 700
        )
    except Exception:
        return brief or "Earlier exchanges condensed."


def _window(messages: list[dict], events: list[dict], brief: str = "") -> list[dict]:
    """Token-conscious conversation window with a hard serialized-character budget.

    The provider counts prompt tokens again on every stateless request. We keep
    system/task context, a few recent exchanges, compact historical write args,
    and only bounded tool output. Older exchanges are replaced by a short recap.
    """
    max_chars = max(8000, int(getattr(settings, "LLM_CONTEXT_MAX_CHARS", 8000) or 8000))
    keep = max(1, min(4, int(getattr(settings, "LLM_HISTORY_GROUPS", 2) or 2)))
    head = [dict(m) for m in messages[:2]]
    if len(head) < 2:
        return head

    # Reserve roughly one third for recent evidence. Keep system instructions intact;
    # clip only the task payload if the incoming webhook/context is unusually large.
    system_size = _message_size(head[0])
    task_budget = max(2500, max_chars - system_size - min(5000, max_chars // 3))
    if isinstance(head[1].get("content"), str):
        head[1]["content"] = _clip_middle(head[1]["content"], task_budget)
    head_size = sum(_message_size(m) for m in head)

    rest = messages[2:]
    spans: list[list[dict]] = []
    j = 0
    while j < len(rest):
        m = rest[j]
        if m.get("role") == "assistant" and m.get("tool_calls"):
            ids = {tc.get("id") for tc in m["tool_calls"]}
            names = {
                str(tc.get("id")): str((tc.get("function") or {}).get("name") or "")
                for tc in m["tool_calls"]
            }
            k = j + 1
            while (
                k < len(rest)
                and rest[k].get("role") == "tool"
                and rest[k].get("tool_call_id") in ids
            ):
                k += 1
            spans.append(
                [_compact_history_message(x, call_names=names) for x in rest[j:k]]
            )
            j = k
        else:
            spans.append([_compact_history_message(m)])
            j += 1

    selected: list[list[dict]] = []
    reserve_summary = 900 if spans else 0
    remaining = max(0, max_chars - head_size - reserve_summary)
    for span in reversed(spans):
        if len(selected) >= keep:
            break
        size = sum(_message_size(m) for m in span)
        if size <= remaining:
            selected.append(span)
            remaining -= size
            continue
        if not selected and remaining >= 1200:
            fitted = _fit_history_span(span, remaining)
            if fitted is not None:
                selected.append(fitted)
                remaining -= sum(_message_size(m) for m in fitted)
        break
    selected.reverse()

    dropped = len(spans) - len(selected)
    out = head
    if dropped > 0:
        brief = _state_brief(events, brief)
        out.append({
            "role": "user",
            "content": _clip_middle(
                f"[Earlier exchanges condensed to stay within the context budget. "
                f"Progress so far: {brief} "
                f"Use the latest outputs and current repository state.]",
                800,
            ),
        })
    for span in selected:
        out.extend(span)
    # In the unlikely event of a large single message/metadata edge case, enforce
    # the cap on the final payload while retaining the mandatory system/task head.
    while len(out) > 2 and sum(_message_size(m) for m in out) > max_chars:
        tool_idx = next((i for i in range(2, len(out)) if out[i].get("role") == "tool"), None)
        if tool_idx is None:
            break
        content = str(out[tool_idx].get("content", ""))
        out[tool_idx]["content"] = _clip_middle(content, max(120, len(content) // 2))
    return out

_FP_MAX_FILES = 8000
_FP_MAX_FILE_BYTES = 2_000_000
_FP_EXCLUDE_DIRS = frozenset({".git", "__pycache__", ".fixhub-sync", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".tox", ".cache", ".venv", "venv", "node_modules"})
_FP_EXCLUDE_SUFFIXES = (".pyc", ".pyo", ".tmp", ".temp", ".log", ".swp", ".swo", ".fixhub-tmp")
_FP_EXCLUDE_NAMES = frozenset({".DS_Store"})


def _workspace_fingerprint(workspace: str) -> str | None:
    """Bounded content fingerprint of the host workspace, or None.

    Maps each regular, non-symlink, non-sensitive file (relpath with
    forward slashes) to (size, mtime_ns): metadata only, no content reads,
    so a re-fingerprint is a stat walk, not a full-workspace hash. `.git`
    internals, `__pycache__`, `.fixhub-sync` state, other caches/tool
    dirs, temp/log files, sensitive names, symlinks, and
    non-regular files are excluded -- the same exclusion contract as the
    Firecracker manifest sync, so sync/temp state alone never counts as
    a patch.

    Returns a hash for every valid directory, including an empty one.
    Returns None ONLY when the tree exceeds the entry/file bounds (a
    partial map could change spuriously and invent a patch time).
    Real filesystem errors (missing/unreadable workspace, failed stat)
    raise instead of being silently converted to None, so a broken
    workspace cannot masquerade as "no patch ever happened".
    """
    from app.agent.paths import is_sensitive as _is_sensitive

    root = os.path.abspath(str(workspace or ""))
    if not os.path.isdir(root):
        raise FileNotFoundError(f"workspace is not a directory: {root!r}")
    entries: dict[str, tuple[int, int]] = {}
    for cur, dirs, files in os.walk(root, followlinks=False):
        kept = []
        for d in dirs:
            if d in _FP_EXCLUDE_DIRS or d.endswith(".egg-info"):
                continue
            full_d = os.path.join(cur, d)
            if os.path.islink(full_d):
                continue
            if not _stat.S_ISDIR(os.lstat(full_d).st_mode):
                continue
            kept.append(d)
        dirs[:] = kept
        for name in files:
            full = os.path.join(cur, name)
            rel = os.path.relpath(full, root).replace(os.sep, "/")
            parts = rel.split("/")
            if any(part in _FP_EXCLUDE_DIRS for part in parts):
                continue
            if (
                name in _FP_EXCLUDE_NAMES
                or name.endswith(_FP_EXCLUDE_SUFFIXES)
                or name.endswith("~")
            ):
                continue
            if _is_sensitive(rel):
                continue
            if os.path.islink(full):
                continue
            st = os.lstat(full)  # OSError propagates: no silent None
            if not _stat.S_ISREG(st.st_mode):
                continue
            if st.st_size > _FP_MAX_FILE_BYTES:
                return None
            entries[rel] = (st.st_size, st.st_mtime_ns)
            if len(entries) > _FP_MAX_FILES:
                return None
    payload = json.dumps(entries, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()

def _require(args: dict, *fields: str) -> str | None:
    """Validate required tool args. Returns an ERROR message or None when ok.

    Missing/empty content is rejected (never silently wipe a file), and the
    message tells the model exactly how to retry within its iteration budget.
    """
    if not isinstance(args, dict) or "_raw" in args:
        return "ERROR: arguments were not valid JSON — retry the call with proper JSON arguments"
    for f in fields:
        if (
            f not in args
            or args[f] is None
            or (isinstance(args[f], str) and not args[f].strip())
        ):
            return f'ERROR: {f} is required and must be non-empty — retry the call with "{f}" included'
    return None


def _accepts_kwarg(fn, name: str) -> bool:
    """True when `fn` accepts keyword `name` (or **kwargs).

    Signature inspection, never try/except-and-retry: a TypeError raised
    INSIDE a tool after it already ran a script must never cause the
    script to run a second time.
    """
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    if name in params:
        return True
    return any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())


def _call_accepts_cancel(fn) -> bool:
    """True when `fn` accepts an `is_cancelled` kwarg (or **kwargs)."""
    return _accepts_kwarg(fn, "is_cancelled")


def _execute(
    workspace: str,
    name: str,
    args: dict,
    policy=None,
    is_cancelled=None,
    deadline_mono: float | None = None,
) -> str:
    """Dispatch one tool call, after the (optional) agent permission check.

    `policy` is only passed by the multi-agent runtime; the single-agent path
    calls with three arguments so its behaviour is byte-for-byte unchanged.
    `is_cancelled` (optional callable, keyword-only by position after
    `policy`) is threaded into run_command/execute_code so Stop terminates
    a running script promptly instead of waiting out its full timeout;
    older callers that pass only three positional args keep working.
    Existing test monkeypatches stub `_execute` with a 3-arg lambda, so the
    loop calls it with the extra kwarg only when a cancel callable exists.
    `deadline_mono` (optional monotonic task deadline) bounds an
    `execute_code` script's timeout to the runtime actually left, so one
    batched script cannot consume a budget the loop would otherwise guard
    between calls.
    """
    if policy is not None:
        refusal = policy.check(name, args if isinstance(args, dict) else {})
        if refusal:
            return refusal
    fn = _tools.DISPATCH.get(name)
    if not fn:
        return f"ERROR: unknown tool: {name}"
    try:
        if name in ("git_status", "git_diff"):
            return fn(workspace)
        if name == "list_directory":
            return fn(workspace, args.get("path", "."))
        if name == "read_file":
            if err := _require(args, "path"):
                return err
            return fn(
                workspace,
                args["path"],
                int(args.get("offset", 1)),
                int(args.get("limit", 200)),
            )
        if name == "search_code":
            if err := _require(args, "pattern"):
                return err
            return fn(workspace, args["pattern"], args.get("include", ""))
        if name == "write_file":
            if err := _require(args, "path", "content"):
                return err
            return fn(workspace, args["path"], args["content"])
        if name == "edit_file":
            if err := _require(args, "path", "old", "new"):
                return err
            return fn(workspace, args["path"], args["old"], args["new"])
        if name == "run_command":
            if err := _require(args, "command"):
                return err
            if _call_accepts_cancel(fn):
                return fn(workspace, args["command"], args.get("cwd", ".") or ".", is_cancelled=is_cancelled)
            return fn(workspace, args["command"], args.get("cwd", ".") or ".")
        if name == "execute_code":
            if err := _require(args, "language", "code"):
                return err
            try:
                timeout_val = int(args.get("timeout_seconds"))
            except (TypeError, ValueError):
                timeout_val = None
            _code_kwargs: dict = {}
            if deadline_mono is not None and _accepts_kwarg(fn, "max_timeout_s"):
                try:
                    remaining = float(deadline_mono) - time.monotonic()
                except (TypeError, ValueError):
                    remaining = None
                if remaining is not None:
                    if remaining <= 0:
                        return (
                            "ERROR: agent runtime budget is exhausted; no script "
                            "can run. Stop now and report what you have."
                        )
                    _code_kwargs["max_timeout_s"] = max(1, int(remaining))
            if _call_accepts_cancel(fn):
                _code_kwargs["is_cancelled"] = is_cancelled
            return fn(
                workspace,
                args.get("language"),
                args.get("code"),
                args.get("working_directory", ".") or ".",
                timeout_val,
                **_code_kwargs,
            )
        return f"ERROR: unhandled tool: {name}"
    except (ValueError, OSError) as exc:
        return f"ERROR: {exc}"


_BODY_ARG_KEYS = {"content", "old", "new", "code"}


def _summarise_args(args: dict) -> dict:
    """Operational metadata only.

    File bodies (`content`, `old`, `new`) are never copied into a
    TOOL_CALL event: the activity feed says what the agent did and
    where, never the contents of the file or the edit payload.
    """
    out = {}
    for k, v in (args or {}).items():
        if k in _BODY_ARG_KEYS:
            continue
        s = str(v)
        out[k] = s[:200] + ("..." if len(s) > 200 else "")
    return out


def _parse_command_result(text: str) -> dict:
    """Structured fields from our own stable rendering (tools._format_command_result).

    Returns {} when the text is not a command result (e.g. ERROR lines).
    `execute_code` prepends a label block (language/statements/script_chars/
    output_bytes/cancelled/truncated/timeout_seconds) before the same
    exit_code block; the leading-label case is accepted here so script
    outcomes parse identically.
    """
    marker = text.find("exit_code:")
    if marker < 0 or (marker and not text.startswith("language: ")):
        return {}
    out: dict = {}
    m = re.search(r"^exit_code:\s*(null|\d+)", text, re.MULTILINE)
    out["exit_code"] = None if not m or m.group(1) == "null" else int(m.group(1))
    m = re.search(r"^cwd:\s*(.+)$", text, re.MULTILINE)
    if m:
        out["cwd"] = m.group(1).strip()[:200]
    m = re.search(r"^duration_ms:\s*(\d+)", text, re.MULTILINE)
    if m:
        out["duration_ms"] = int(m.group(1))
    m = re.search(r"^timed_out:\s*(true|false)", text, re.MULTILINE)
    if m:
        out["timed_out"] = m.group(1) == "true"
    m = re.search(r"^cancelled:\s*(true|false)", text, re.MULTILINE)
    if m:
        out["cancelled"] = m.group(1) == "true"
    m = re.search(r"^cancelled_uncertain:\s*(true|false)", text, re.MULTILINE)
    if m:
        out["cancelled_uncertain"] = m.group(1) == "true"
    if out.get("cancelled_uncertain"):
        out.setdefault("cancelled", False)
    m = re.search(r"^truncated:\s*(true|false)", text, re.MULTILINE)
    if m:
        out["truncated"] = m.group(1) == "true"
    m = re.search(r"^language:\s*(bash|python)\s*$", text, re.MULTILINE)
    if m:
        out["language"] = m.group(1)
    # Bounded execution metadata (never the script text). `statements` is an
    # estimate of the batched operation count; `output_bytes` is what the
    # model received.
    m = re.search(r"^statements:\s*(\d+)\s*$", text, re.MULTILINE)
    if m:
        out["statements"] = int(m.group(1))
    m = re.search(r"^script_chars:\s*(\d+)\s*$", text, re.MULTILINE)
    if m:
        out["script_chars"] = int(m.group(1))
    m = re.search(r"^output_bytes:\s*(\d+)\s*$", text, re.MULTILINE)
    if m:
        out["output_bytes"] = int(m.group(1))
    return out


# Bounded command output attached to TOOL_CALL events for the activity panel.
# Only command OUTPUT is persisted - never file bodies, never credentials: the
# sandbox redacts registered secrets, token-shaped values are scrubbed again,
# and the excerpt is capped so an event stays small.
OUTPUT_EXCERPT_CHARS = 600
_FILE_DUMP_COMMANDS = frozenset(
    {
        "cat",
        "bat",
        "head",
        "tail",
        "less",
        "more",
        "type",
        "nl",
        "xxd",
        "hexdump",
        "od",
        "strings",
        "base64",
        "sed",
        "awk",
        "get-content",
        "gc",
    }
)
_SECRET_PATTERN = re.compile(
    r"(gh[pousr]_[A-Za-z0-9]{16,}"
    r"|github_pat_[A-Za-z0-9_]{20,}"
    r"|sk-[A-Za-z0-9_-]{20,}"
    r"|(?i:bearer)\s+[A-Za-z0-9._~+/=-]{16,})"
)


def _command_reads_files(command: str) -> bool:
    """True when any shell segment dumps file contents.

    Such output IS file content, so it must never be persisted in an event.
    """
    for token in re.split(r"[\s;&|()<>]+", command or ""):
        if not token:
            continue
        name = token.replace("\\", "/").rsplit("/", 1)[-1].lower()
        if name in _FILE_DUMP_COMMANDS:
            return True
    return False


def _output_excerpt(
    text: str, *, command: str = "", limit: int = OUTPUT_EXCERPT_CHARS
) -> str:
    """Bounded, redacted stdout/stderr excerpt for the activity panel.

    Returns "" when nothing safe can be persisted: not a command result, no
    output, or a command that dumps file contents.
    """
    if (
        not text.startswith("exit_code:")
        and not text.startswith("language: ")
    ) or _command_reads_files(command):
        return ""
    try:
        body = text.split("--- stdout ---\n", 1)[1]
        stdout, stderr = body.split("\n--- stderr ---\n", 1)
    except (IndexError, ValueError):
        return ""
    from app.sandbox import sandbox as _sandbox

    parts = [part.strip() for part in (stdout, stderr) if part and part.strip()]
    raw = _SECRET_PATTERN.sub("[REDACTED]", _sandbox.redact("\n".join(parts))).strip()
    if not raw:
        return ""
    if len(raw) > limit:
        # The tail holds the assertion/failure lines that explain a result.
        raw = "\u2026" + raw[-max(0, limit - 1) :]
    return raw


def _batch_note(content: object) -> str:
    """Visible assistant progress text beside a tool-call batch, or "".

    Many providers return ``content: null`` here, which yields no note.
    Non-empty text is redacted and bounded by the shared sanitiser; it is
    emitted at most once per model reply, on its first tool call.
    """
    if not isinstance(content, str) or not content.strip():
        return ""
    try:
        from app.agent import observability as _obs

        return _obs.narration_preview(content)
    except Exception:
        return ""


def summarize_event(ev: dict) -> str:
    """One-line operational summary for UI display (no chain-of-thought).

    Examples: "Read apps/api/app/core/config.py", "Ran pytest tests - 2 failed",
    "Changed apps/api/tests/test_x.py".
    """
    name = ev.get("tool", "?")
    args = ev.get("args", {}) or {}
    if name == "read_file":
        return f"Read {args.get('path', '?')}"
    if name == "list_directory":
        return f"Listed {args.get('path', '.')}"
    if name == "search_code":
        return f"Searched for `{str(args.get('pattern', ''))[:80]}`"
    if name == "write_file":
        return f"Wrote {args.get('path', '?')}" + (
            "" if ev.get("ok", True) else " (failed)"
        )
    if name == "edit_file":
        return f"Edited {args.get('path', '?')}" + (
            "" if ev.get("ok", True) else " (failed)"
        )
    if name == "run_command":
        code = ev.get("exit_code", "?")
        cmd = str(args.get("command", ""))[:100]
        if ev.get("timed_out"):
            return f"Ran `{cmd}` — timed out"
        if code is None and not ev.get("ok", True):
            return f"Ran `{cmd}` — blocked/failed"
        return f"Ran `{cmd}` — exit {code}"
    if name == "git_status":
        return "Checked git status"
    if name == "git_diff":
        return "Inspected git diff"
    return name.replace("_", " ")
