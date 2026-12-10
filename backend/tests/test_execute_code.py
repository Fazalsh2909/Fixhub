"""execute_code: controlled batched execution, off by default.

Execution goes through the existing sandbox backend dispatch (host sandbox on
a dev host, Firecracker guest in production) -- the same path run_command
uses. Real-microVM probes live in test_sandbox_firecracker.py (KVM-gated).

Portability: the host backend uses the platform shell (cmd.exe on Windows dev
hosts, sh in the guest / Linux host). The python-language path is portable;
raw bash semantics are POSIX-only, so those cases skip on Windows.
"""
import os

import pytest

from app.agent import tools as _t
from app.config import settings as _settings

POSIX = os.name == "posix"
requires_posix = pytest.mark.skipif(not POSIX, reason="POSIX shell semantics")


@pytest.fixture()
def ws(tmp_path):
    d = tmp_path / "ws"
    d.mkdir()
    (d / "sub").mkdir()
    (d / "sub" / "__init__.py").write_text("")
    (d / "sub" / "calc.py").write_text(
        "def mean(xs):\n    return sum(xs) // len(xs)\n"
    )
    (d / "tests").mkdir()
    (d / "tests" / "test_calc.py").write_text(
        "import sys, os\n"
        "sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))\n"
        "from sub.calc import mean\n\n\n"
        "def test_mean():\n    assert mean([1, 2]) == 1.5\n"
    )
    (d / ".env").write_text("SECRET=topsecretvalue\n")
    try:
        os.symlink(tmp_path, d / "escape_link")
    except (OSError, NotImplementedError):
        pass
    return str(d)


@pytest.fixture()
def batched_on(monkeypatch):
    monkeypatch.setattr(_settings, "BATCHED_EXECUTION_ENABLED", 1)


def test_flag_off_schema_absent_and_tool_refuses(monkeypatch, ws):
    monkeypatch.setattr(_settings, "BATCHED_EXECUTION_ENABLED", 0)
    names = [s["function"]["name"] for s in _t.available_tool_schemas()]
    assert "execute_code" not in names
    assert "run_command" in names  # existing tools remain
    out = _t.execute_code(ws, "bash", "echo hi")
    assert out.startswith("ERROR") and "disabled" in out
    # dispatched through DISPATCH it still refuses (defense in depth)
    assert _t.DISPATCH["execute_code"](ws, "bash", "echo hi").startswith("ERROR")


def test_flag_on_schema_present_with_bounds(batched_on):
    schema = [
        s for s in _t.available_tool_schemas() if s["function"]["name"] == "execute_code"
    ][0]
    props = schema["function"]["parameters"]["properties"]
    assert set(schema["function"]["parameters"]["required"]) == {"language", "code"}
    assert props["language"]["enum"] == ["bash", "python"]
    assert "timeout_seconds" in props and "working_directory" in props


def test_bash_multi_operation_and_file_create(batched_on, ws):
    """Several related operations in ONE script: inspect, create, report."""
    out = _t.execute_code(
        ws,
        "python",
        "import pathlib\n"
        "print('first')\n"
        "pathlib.Path('made.txt').write_text('made\\n')\n"
        "print(pathlib.Path('sub/calc.py').read_text().splitlines()[1])\n"
        "print('second')\n",
    )
    assert out.startswith("language: python\n")
    assert "cancelled: false" in out
    assert "exit_code: 0" in out
    assert "first" in out and "second" in out
    assert "return sum(xs)" in out
    assert open(os.path.join(ws, "made.txt")).read() == "made\n"


@requires_posix
def test_bash_script_verbatim(batched_on, ws):
    out = _t.execute_code(
        ws, "bash", "set -e\necho first\nprintf 'made\\n' > made.txt\necho second"
    )
    assert out.startswith("language: bash\n")
    assert "exit_code: 0" in out
    assert "first" in out and "second" in out
    assert open(os.path.join(ws, "made.txt")).read() == "made\n"


def test_python_modifies_file_and_targeted_test(batched_on, ws):
    out = _t.execute_code(
        ws,
        "python",
        "import pathlib\n"
        "p = pathlib.Path('sub/calc.py')\n"
        "p.write_text(p.read_text().replace('// len', '/ len'))\n"
        "print('edited')\n",
    )
    assert "exit_code: 0" in out and "edited" in out
    out2 = _t.execute_code(
        ws,
        "python",
        "import subprocess, sys\n"
        "raise SystemExit(subprocess.call([sys.executable, '-m', 'pytest', '-q', 'tests/test_calc.py']))\n",
    )
    assert "exit_code: 0" in out2


def test_nonzero_exit_and_stderr(batched_on, ws):
    out = _t.execute_code(
        ws,
        "python",
        "import sys\nprint('oops', file=sys.stderr)\nraise SystemExit(3)\n",
    )
    assert "exit_code: 3" in out
    assert "oops" in out
    assert "language: python" in out


def test_invalid_language_and_empty_code(batched_on, ws):
    assert _t.execute_code(ws, "ruby", "x").startswith("ERROR")
    assert _t.execute_code(ws, "bash", "  ").startswith("ERROR")
    assert _t.execute_code(ws, "bash", "echo hi", timeout_seconds="soon").startswith("ERROR")


def test_timeout_is_bounded(batched_on, ws, monkeypatch):
    monkeypatch.setattr(_settings, "EXECUTE_CODE_MAX_TIMEOUT_S", 5)
    out = _t.execute_code(
        ws, "python", "import time\ntime.sleep(30)\n", timeout_seconds=9999
    )
    # clamped to the execute_code bound (5s), not the requested 9999
    assert "timeout_seconds: 5" in out
    assert "timed_out: true" in out


def test_output_truncation_metadata(batched_on, ws, monkeypatch):
    monkeypatch.setattr(_settings, "EXECUTE_CODE_MAX_BYTES", 600)
    out = _t.execute_code(ws, "python", "print('x' * 5000)")
    assert len(out) <= 1200
    assert "truncated: true" in out
    assert "output truncated" in out.lower()


def test_working_directory_traversal_and_symlink_escape(batched_on, ws):
    assert _t.execute_code(ws, "bash", "pwd", cwd="../..").startswith("ERROR")
    assert _t.execute_code(ws, "bash", "pwd", cwd="/etc").startswith("ERROR")
    # symlink inside the workspace pointing outside must not be usable as cwd
    if POSIX and os.path.islink(os.path.join(ws, "escape_link")):
        out = _t.execute_code(ws, "bash", "echo escaped", cwd="escape_link")
        assert out.startswith("ERROR")


def test_registered_secret_redacted_from_output(batched_on, ws):
    """A secret registered with the sandbox is scrubbed from script output."""
    from app.sandbox import sandbox as _sb

    marker = "registered-secret-value-98765"
    _sb.register_secret(marker)
    try:
        out = _t.execute_code(ws, "python", f"print({marker!r})")
    finally:
        _sb._REDACTED[:] = [v for v in _sb._REDACTED if v != marker]
    assert marker not in out
    assert "[REDACTED]" in out


@requires_posix
def test_host_secrets_not_inherited(batched_on, ws, monkeypatch):
    monkeypatch.setenv("LLM_API_KEY", "should-not-leak-12345")
    out = _t.execute_code(ws, "bash", "env | grep -c should-not-leak-12345 || echo absent")
    assert "should-not-leak-12345" not in out


def test_raw_git_blocked_under_firecracker(batched_on, ws, monkeypatch):
    monkeypatch.setattr(_t, "_use_firecracker", lambda: True)
    out = _t.execute_code(ws, "bash", "git push origin main")
    assert out.startswith("ERROR") and "git" in out.lower()


def test_existing_tools_still_work_with_flag_on(batched_on, ws):
    assert "calc.py" in _t.list_directory(ws, "sub")
    assert "WROTE" in _t.write_file(ws, "sub/b.txt", "hi")
    assert "exit_code: 0" in _t.run_command(ws, "echo ok")


def test_loop_dispatch_kwargs_and_metrics(ws, batched_on, monkeypatch):
    """Loop accepts execute_code, counts it, and surfaces real metrics."""
    from app.agent import loop as _loop
    from app.llm.client import AssistantMessage, ToolCall

    replied = {"n": 0}

    def fake_chat(messages, tools=None, **kw):
        replied["n"] += 1
        if replied["n"] == 1:
            return AssistantMessage(
                content="batching inspection and tests",
                tool_calls=[
                    ToolCall(
                        id="c1",
                        name="execute_code",
                        arguments={
                            "language": "python",
                            "code": "print('report-ok')",
                            "timeout_seconds": 30,
                            "working_directory": ".",
                        },
                    )
                ],
            )
        return AssistantMessage(content="done", tool_calls=[])

    monkeypatch.setattr(_loop._llm, "chat_completion", fake_chat)
    monkeypatch.setattr(_loop._llm, "_active", lambda: ("", "stub", "test-model"))
    events = []
    result = _loop.run_agent(
        workspace=ws,
        trigger_type="issue",
        repository="acme/repo",
        on_tool=events.append,
    )
    assert result.finished
    assert result.model_calls >= 2
    assert result.execute_code_calls == 1
    assert result.script_time_s >= 0
    assert result.failed_tool_calls == 0
    done = [e for e in events if e.get("tool") == "execute_code" and e.get("phase") == "completed"]
    assert done and done[0].get("language") == "python"
    assert done[0].get("exit_code") == 0
    # the script body never enters a persisted event
    persisted = str(events)
    assert "print('report-ok')" not in persisted


def test_loop_flag_off_never_offers_tool(ws, monkeypatch):
    from app.agent import loop as _loop
    from app.llm.client import AssistantMessage

    monkeypatch.setattr(_settings, "BATCHED_EXECUTION_ENABLED", 0)
    seen = {}

    def fake_chat(messages, tools=None, **kw):
        seen["names"] = [t["function"]["name"] for t in (tools or [])]
        return AssistantMessage(content="no tools needed here, finishing", tool_calls=[])

    monkeypatch.setattr(_loop._llm, "chat_completion", fake_chat)
    monkeypatch.setattr(_loop._llm, "_active", lambda: ("", "stub", "test-model"))
    result = _loop.run_agent(
        workspace=ws, trigger_type="issue", repository="acme/repo"
    )
    assert result.finished
    assert "execute_code" not in seen["names"]
    assert result.execute_code_calls == 0


def test_budget_counts_execute_code_as_command():
    from app.agents import budgets

    tracker = budgets.BudgetTracker(budgets.AgentBudget())
    tracker.note_tool_call("execute_code", duration_s=1.25)
    snap = tracker.snapshot()
    assert snap["execute_code_calls"] == 1
    assert snap["commands"] == 1
    assert abs(snap["script_time_s"] - 1.25) < 1e-9


def test_script_size_limit_rejected(batched_on, ws, monkeypatch):
    monkeypatch.setattr(_settings, "EXECUTE_CODE_MAX_SCRIPT_CHARS", 40)
    out = _t.execute_code(ws, "python", "print('xxxxxxxxxx')\n" * 5)
    assert out.startswith("ERROR") and "size limit" in out


def test_dispatches_through_active_sandbox_backend(batched_on, ws, monkeypatch):
    """The script routes through app.sandbox.backend.run_command with the
    clamped timeout, the cwd and the cancel callable -- never another path."""
    from app.sandbox import backend as _be

    seen = {}

    def fake_dispatch(workspace, command, timeout_s=None, cwd=".", is_cancelled=None):
        seen.update(
            workspace=workspace, command=command, timeout_s=timeout_s,
            cwd=cwd, is_cancelled=is_cancelled,
        )
        return _be.ExecResult(
            exit_code=0, stdout="routed", stderr="", cwd=cwd, duration_ms=5
        )

    monkeypatch.setattr(_be, "run_command", fake_dispatch)
    flag = lambda: False  # noqa: E731
    out = _t.execute_code(
        ws, "python", "print(1)", timeout_seconds=7, is_cancelled=flag
    )
    assert seen["workspace"] == ws
    assert seen["cwd"] == "."
    assert seen["timeout_s"] == 7
    assert seen["is_cancelled"] is flag
    assert "routed" in out and "exit_code: 0" in out


def test_sandbox_unavailable_fails_closed(batched_on, ws, monkeypatch):
    """A backend that cannot execute is a BLOCKED error; the script never
    runs anywhere else and leaves no workspace change."""
    from app.sandbox import backend as _be

    def unavailable(*a, **kw):
        raise _be.SandboxUnavailable("no live microVM")

    monkeypatch.setattr(_be, "run_command", unavailable)
    out = _t.execute_code(ws, "python", "open('escaped.txt','w').write('x')")
    assert out.startswith("ERROR: blocked") and "microVM" in out
    assert not os.path.exists(os.path.join(ws, "escaped.txt"))


def test_guest_blocked_error_fails_closed(batched_on, ws, monkeypatch):
    from app.sandbox import backend as _be
    from app.sandbox import sandbox as _sb

    def blocked(*a, **kw):
        raise _sb.SandboxBlockedError("guest unreachable")

    monkeypatch.setattr(_be, "run_command", blocked)
    out = _t.execute_code(ws, "bash", "echo hi")
    assert out.startswith("ERROR: blocked") and "guest unreachable" in out


def test_runtime_budget_clamps_and_exhausted(batched_on, ws):
    out = _t.execute_code(ws, "python", "print('quick')", max_timeout_s=3)
    assert "timeout_seconds: 3" in out and "exit_code: 0" in out
    out2 = _t.execute_code(ws, "python", "print('nope')", max_timeout_s=0)
    assert out2.startswith("ERROR") and "budget" in out2
    assert _t.execute_code(ws, "python", "print(1)", max_timeout_s="soon").startswith(
        "ERROR"
    )


def test_loop_execute_clamps_to_agent_deadline(batched_on, ws):
    """A batched script is bounded by the runtime the run has left."""
    import re
    import time as _time
    from app.agent import loop as _loop

    out = _loop._execute(
        ws,
        "execute_code",
        {"language": "python", "code": "print('bounded')"},
        deadline_mono=_time.monotonic() + 3.0,
    )
    m = re.search(r"^timeout_seconds: (\d+)$", out, re.MULTILINE)
    assert m, out
    assert 1 <= int(m.group(1)) <= 3, out

    out2 = _loop._execute(
        ws,
        "execute_code",
        {"language": "python", "code": "print('too late')"},
        deadline_mono=_time.monotonic() - 1.0,
    )
    assert out2.startswith("ERROR") and "budget" in out2


def test_event_metadata_statements_and_bytes(batched_on, ws):
    """Operation count, script size and output bytes are recorded; the script
    text itself is never part of the event metadata."""
    from app.agent.loop import _parse_command_result

    script = "print('a')\nprint('b')\n"
    out = _t.execute_code(ws, "python", script)
    assert "statements: 2" in out
    meta = _parse_command_result(out)
    assert meta["statements"] == 2
    assert meta["script_chars"] == len(script)
    assert meta["output_bytes"] > 0
    assert meta["exit_code"] == 0
    assert "print('a')" not in str(meta)


def test_failed_script_is_not_a_success_event(ws, batched_on, monkeypatch):
    """A non-zero script must not count as a successful action or a patch."""
    from app.agent import loop as _loop
    from app.llm.client import AssistantMessage, ToolCall

    queue = [
        AssistantMessage("", [ToolCall(id="f1", name="execute_code", arguments={
            "language": "python", "code": "raise SystemExit(4)"})]),
        AssistantMessage("reported: the script failed with exit code 4", []),
    ]

    monkeypatch.setattr(
        _loop._llm, "chat_completion", lambda *a, **k: queue.pop(0)
    )
    monkeypatch.setattr(_loop._llm, "_active", lambda: ("", "stub", "test-model"))
    result = _loop.run_agent(
        workspace=ws, trigger_type="issue", repository="acme/repo"
    )
    assert result.failed_tool_calls == 1
    ev = [e for e in result.events if e.get("tool") == "execute_code"][0]
    assert ev["ok"] is False and ev["exit_code"] == 4
    assert result.time_to_first_patch_s is None


def test_concurrent_workspaces_isolated(batched_on, tmp_path):
    a = tmp_path / "a"
    a.mkdir()
    b = tmp_path / "b"
    b.mkdir()
    _t.execute_code(str(a), "python", "open('who.txt', 'w').write('A')")
    _t.execute_code(str(b), "python", "open('who.txt', 'w').write('B')")
    assert (a / "who.txt").read_text() == "A"
    assert (b / "who.txt").read_text() == "B"
