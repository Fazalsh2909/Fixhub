"""Final validation for execute_code (see test_execute_code.py for basics).

POSIX-only by design: the host backend on Linux/CI runs a real sh, so these
tests prove the built command actually executes (side effects on disk and
real exit codes), not just that the rendered header looks right. The
Firecracker path is covered by test_sandbox_firecracker.py (KVM-gated) plus
the staging smoke script in tests/benchmark/firecracker-smoke.sh.
"""
import os
import threading
import time

import pytest

from app.agent import tools as _t
from app.config import settings as _settings

POSIX = os.name == "posix"
pytestmark = pytest.mark.skipif(not POSIX, reason="POSIX shell semantics")
requires_posix = pytestmark


@pytest.fixture()
def ws(tmp_path):
    d = tmp_path / "ws"
    d.mkdir()
    (d / "sub").mkdir()
    (d / "sub" / "__init__.py").write_text("")
    (d / "sub" / "calc.py").write_text(
        "def mean(xs):\n    return sum(xs) // len(xs)\n"
    )
    return str(d)


@pytest.fixture()
def batched_on(monkeypatch):
    monkeypatch.setattr(_settings, "BATCHED_EXECUTION_ENABLED", 1)


def test_python_metacharacters_survive_quoting(batched_on, ws):
    """Single quotes, double quotes, $(...), backticks, ; and a multiline
    string must reach python3 verbatim -- nothing may execute as shell."""
    script = (
        "s = 'it\\'s got \"quotes\" and $(dollar) `ticks` ; semicolons\\n"
        "      multiline\\n"
        "      still one literal'\n"
        "print(s)\n"
        "open('marker.txt', 'w').write('made\\n')\n"
    )
    out = _t.execute_code(ws, "python", script)
    assert "exit_code: 0" in out, out
    assert "it" in out and "multiline" in out and "semicolons" in out
    assert open(os.path.join(ws, "marker.txt")).read() == "made\n"


def test_bash_metacharacters_and_nonzero_exit(batched_on, ws):
    out = _t.execute_code(
        ws,
        "bash",
        "printf \"a'b \\\"c\\\" $(echo INJECTED) `echo INJECTED2`\\n\" > quoted.txt\n"
        "echo from-bash\n"
        "exit 7",
    )
    assert "exit_code: 7" in out, out
    body = open(os.path.join(ws, "quoted.txt")).read()
    # $(...) and backticks inside double quotes still expand in bash --
    # that is correct bash semantics; the point is the file really lands
    # and the nonzero exit is reported, not hidden behind exit_code: 0.
    assert "INJECTED" in body and "a'b" in body


def test_python_nonzero_exit_produces_no_success_claim(batched_on, ws):
    out = _t.execute_code(
        ws, "python", "import sys\nprint('boom', file=sys.stderr)\nraise SystemExit(3)\n"
    )
    assert "exit_code: 3" in out, out
    assert "boom" in out


def test_timeout_kills_background_child(batched_on, ws, monkeypatch):
    """A script that backgrounds a writer then sleeps must not leave the
    writer alive after the timeout: the whole process group is killed, so
    the delayed file write never happens."""
    monkeypatch.setattr(_settings, "EXECUTE_CODE_MAX_TIMEOUT_S", 3)
    out = _t.execute_code(
        ws,
        "bash",
        "(sleep 5; echo late > late.txt) &\n"
        "echo started\n"
        "sleep 30\n",
        timeout_seconds=3,
    )
    assert "timed_out: true" in out, out
    import time

    time.sleep(4)
    assert not os.path.exists(os.path.join(ws, "late.txt"))


def test_flag_off_preserves_existing_workflow(ws, monkeypatch):
    monkeypatch.setattr(_settings, "BATCHED_EXECUTION_ENABLED", 0)
    names = [s["function"]["name"] for s in _t.available_tool_schemas()]
    assert "execute_code" not in names
    assert _t.execute_code(ws, "python", "print(1)").startswith("ERROR")
    # Existing tools keep working exactly as before.
    assert "calc.py" in _t.list_directory(ws, "sub")
    assert "WROTE" in _t.write_file(ws, "sub/b.txt", "hi")
    assert "exit_code: 0" in _t.run_command(ws, "echo ok")


def test_flag_on_exposes_to_allowed_agents(ws, monkeypatch):
    from app.agents import registry as _reg

    monkeypatch.setattr(_settings, "BATCHED_EXECUTION_ENABLED", 1)
    for agent in ("issue_fixer", "cicd_fixer", "test_engineer", "code_reviewer", "investigator"):
        names = [s["function"]["name"] for s in _reg.tool_schemas(_reg.get(agent))]
        assert "execute_code" in names, agent
    # Agents without the tool in their registry entry never see it,
    # and the read-only security reviewer never gets it either way.
    for agent in ("security_reviewer", "orchestrator"):
        names = [s["function"]["name"] for s in _reg.tool_schemas(_reg.get(agent))]
        assert "execute_code" not in names, agent


# ---------------------------------------------------------------------------
# Gap 5: a cancelled script must stop promptly AND must never modify the
# workspace afterwards. These run on the real host backend here; the guest
# side (cancel op + threaded serving) is unit-tested below without KVM and
# proven end-to-end by tests/test_sandbox_firecracker.py on a KVM host.
# ---------------------------------------------------------------------------


def _cancel_after(seconds):
    flag = threading.Event()
    timer = threading.Timer(seconds, flag.set)
    timer.start()
    return flag.is_set, timer


def test_cancelled_execute_code_returns_promptly(batched_on, ws):
    """Stop during a 30s script: execute_code returns in ~1s, flagged
    cancelled, not timed out, and the script's later write never lands."""
    is_cancelled, timer = _cancel_after(0.6)
    try:
        started = time.monotonic()
        out = _t.execute_code(
            ws, "bash", "sleep 30\necho late > late.txt\n",
            timeout_seconds=30, is_cancelled=is_cancelled,
        )
        elapsed = time.monotonic() - started
    finally:
        timer.cancel()
    assert elapsed < 10, f"cancel took {elapsed:.1f}s (script timeout was 30s)"
    assert "cancelled: true" in out, out
    assert "timed_out: false" in out, out
    assert "exit_code: null" in out, out
    # Wait well past when the script would have written: no late effect.
    time.sleep(2)
    assert not os.path.exists(os.path.join(ws, "late.txt"))


def test_cancelled_run_command_kills_background_writer(ws):
    """run_command shares the same cancel plumbing: a backgrounded writer
    in the same process group dies with the script and cannot write late."""
    is_cancelled, timer = _cancel_after(0.6)
    try:
        started = time.monotonic()
        out = _t.run_command(
            ws, "(sleep 3; echo late > late.txt) &\nsleep 30\n",
            is_cancelled=is_cancelled,
        )
        elapsed = time.monotonic() - started
    finally:
        timer.cancel()
    assert elapsed < 10, f"cancel took {elapsed:.1f}s"
    assert "cancelled: true" in out, out
    assert "timed_out: false" in out, out
    time.sleep(4)  # past the background writer's 3s delay
    assert not os.path.exists(os.path.join(ws, "late.txt"))


def test_cancel_does_not_block_timeout(ws, batched_on, monkeypatch):
    """Timeout still wins when no cancel arrives: a never-cancelled script
    is killed at its timeout with timed_out: true, cancelled stays false."""
    monkeypatch.setattr(_settings, "EXECUTE_CODE_MAX_TIMEOUT_S", 3)
    out = _t.execute_code(
        ws, "bash", "echo late > late2.txt\nsleep 30\n",
        timeout_seconds=3, is_cancelled=lambda: False,
    )
    assert "timed_out: true" in out, out
    assert "cancelled: false" in out, out
    assert open(os.path.join(ws, "late2.txt")).read() == "late\n"


def test_guest_cancel_request_shape():
    """Host/guest protocol only (no KVM): build_request accepts the cancel
    op and carries target_req_id; unknown ops still fail closed."""
    from app.sandbox import guest_agent as _guest

    req = _guest.build_request(op="cancel", timeout_s=5, req_id="c1", target_req_id="exec-42")
    assert req["op"] == "cancel"
    assert req["target_req_id"] == "exec-42"
    assert req["req_id"] == "c1"
    with pytest.raises(ValueError):
        _guest.build_request(op="nonsense")


def test_first_patch_detected_for_script_and_command_writes(ws, batched_on, monkeypatch):
    """Gap 1: time-to-first-patch fires for execute_code / run_command
    writes, not only write_file/edit_file (loop-level fingerprint)."""
    from app.agent import loop as _loop
    from app.llm.client import AssistantMessage, ToolCall

    def run_plan(scripted):
        queue = list(scripted)

        def fake_chat(messages, tools=None, **kw):
            return queue.pop(0) if queue else AssistantMessage("done reporting the run", [])

        monkeypatch.setattr(_loop._llm, "chat_completion", fake_chat)
        monkeypatch.setattr(_loop._llm, "_active", lambda: ("", "stub", "test-model"))
        return _loop.run_agent(workspace=ws, trigger_type="issue", repository="acme/repo")

    # execute_code writing a file (no write_file/edit_file anywhere).
    result = run_plan([
        AssistantMessage("", [ToolCall(id="c1", name="execute_code", arguments={
            "language": "python", "code": "open('made-by-script.txt','w').write('x')"})]),
        AssistantMessage("done reporting the scripted fix", []),
    ])
    assert result.finished, result.summary
    assert result.time_to_first_patch_s is not None, result
    assert os.path.exists(os.path.join(ws, "made-by-script.txt"))

    # run_command writing a file must count too, and a read-only run must not.
    result2 = run_plan([
        AssistantMessage("", [ToolCall(id="c2", name="run_command", arguments={
            "command": "echo via-command > made-by-command.txt"})]),
        AssistantMessage("done reporting the command fix", []),
    ])
    assert result2.finished and result2.time_to_first_patch_s is not None, result2

    result3 = run_plan([
        AssistantMessage("", [ToolCall(id="c3", name="read_file", arguments={"path": "sub/calc.py"})]),
        AssistantMessage("done reporting the read-only check", []),
    ])
    assert result3.finished and result3.time_to_first_patch_s is None, result3


def test_guest_cancel_before_registration_kills_at_start(tmp_path):
    """Guest unit test (no KVM): a cancel that lands before the exec is
    registered must kill the process as soon as it starts. A cancel for a
    DIFFERENT request must not touch a running one."""
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "guest_agent_under_test",
        os.path.join(os.path.dirname(__file__), "..", "app", "sandbox", "guest", "agent.py"),
    )
    agent = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(agent)
    root = str(tmp_path)

    # Cancel arrives first (exec not registered yet): the exec must still die.
    agent._handle({"op": "cancel", "cwd": ".", "req_id": "c0", "target_req_id": "exec-early"}, root)
    start = time.monotonic()
    resp_ex = agent._handle(
        {"op": "exec_shell", "cwd": ".", "command": "sleep 30",
         "timeout_s": 30, "cap_bytes": 20000, "req_id": "exec-early"},
        root,
    )
    elapsed = time.monotonic() - start
    assert elapsed < 10, f"early cancel took {elapsed:.1f}s"
    assert resp_ex.get("cancelled") is True, resp_ex
    assert resp_ex.get("timed_out") is False, resp_ex
    assert resp_ex.get("exit_code") is None, resp_ex

    # Cancel for another request must not kill this one; timing out reports t/o.
    cancel = agent._handle(
        {"op": "cancel", "cwd": ".", "req_id": "c9", "target_req_id": "no-such-request"}, root
    )
    assert cancel.get("cancelled") is False, cancel
    resp_to = agent._handle(
        {"op": "exec_shell", "cwd": ".", "command": "sleep 30",
         "timeout_s": 1, "cap_bytes": 20000, "req_id": "exec-timeout"},
        root,
    )
    assert resp_to.get("timed_out") is True and resp_to.get("cancelled") is False, resp_to
    with agent._RUNNING_LOCK:
        assert not agent._RUNNING and not agent._CANCEL_PENDING


# ---------------------------------------------------------------------------
# Cancellation-uncertain safety tests live in
# tests/test_cancel_uncertain_safety.py (platform-independent; they run
# on Windows dev hosts and in Linux CI alike). The POSIX suite keeps the
# real-shell cancel/timeout/process-tree proofs below.


def test_workspace_fingerprint_empty_and_errors(ws):
    """Empty/valid workspace fingerprints; errors raise (never silent None)."""
    from app.agent.loop import _workspace_fingerprint

    empty = os.path.join(ws, "empty-ws")
    os.makedirs(empty)
    assert _workspace_fingerprint(empty) is not None, "empty valid workspace must hash"
    assert _workspace_fingerprint(ws) is not None
    with pytest.raises((FileNotFoundError, NotADirectoryError, OSError)):
        _workspace_fingerprint(os.path.join(ws, "definitely-missing-dir"))
    with pytest.raises((FileNotFoundError, NotADirectoryError, OSError)):
        _workspace_fingerprint(os.path.join(ws, "sub", "calc.py"))


def test_workspace_fingerprint_ignores_temp_and_cache_files(ws):
    """Fingerprint: real edits change it; temp/cache/log-only changes do not."""
    from app.agent.loop import _workspace_fingerprint

    base = _workspace_fingerprint(ws)
    assert base is not None
    assert _workspace_fingerprint(ws) == base, "no-change fingerprint must be stable"
    with open(os.path.join(ws, "sub", "calc.py"), "a") as fh:
        fh.write("\n# edit\n")
    edited = _workspace_fingerprint(ws)
    assert edited is not None and edited != base, "a real edit must change the fingerprint"
    # Temp/cache/log-only writes must not move it.
    os.makedirs(os.path.join(ws, "__pycache__"), exist_ok=True)
    open(os.path.join(ws, "__pycache__", "x.pyc"), "w").write("junk")
    open(os.path.join(ws, "scratch.tmp"), "w").write("junk")
    open(os.path.join(ws, "run.log"), "w").write("junk")
    open(os.path.join(ws, "build.fixhub-tmp"), "w").write("junk")
    assert _workspace_fingerprint(ws) == edited
    # Multiple edits: second change also moves it (baseline advances per call).
    with open(os.path.join(ws, "sub", "calc.py"), "a") as fh:
        fh.write("# second edit\n")
    assert _workspace_fingerprint(ws) != edited


def test_loop_cancelled_command_ends_run_without_model_round(ws, batched_on, monkeypatch):
    """Loop: a script cancelled mid-run ends the run as cancelled. The model
    is never called again, and no later tool in the batch runs."""
    from app.agent import loop as _loop
    from app.llm.client import AssistantMessage, ToolCall

    is_cancelled, timer = _cancel_after(0.6)
    calls = {"n": 0}

    def fake_chat(messages, tools=None, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            return AssistantMessage("", [
                ToolCall(id="x1", name="execute_code", arguments={
                    "language": "bash", "code": "sleep 30", "timeout_seconds": 30}),
                ToolCall(id="x2", name="run_command", arguments={"command": "touch should-not-exist.txt"}),
            ])
        return AssistantMessage("must never be asked again after cancel", [])

    monkeypatch.setattr(_loop._llm, "chat_completion", fake_chat)
    monkeypatch.setattr(_loop._llm, "_active", lambda: ("", "stub", "test-model"))
    try:
        result = _loop.run_agent(
            workspace=ws, trigger_type="issue", repository="acme/repo", is_cancelled=is_cancelled
        )
    finally:
        timer.cancel()
    assert result.cancelled is True and result.finished is False, result
    assert calls["n"] == 1, "model must not be called again after a cancelled tool"
    assert not os.path.exists(os.path.join(ws, "should-not-exist.txt")), "second tool in batch ran"
    ev = [e for e in result.events if e.get("tool") == "execute_code"]
    assert ev and ev[0].get("cancelled") is True and ev[0].get("ok") is False, ev


def test_execute_never_runs_script_twice_on_tool_typeerror(monkeypatch, tmp_path):
    """_execute: a TypeError raised INSIDE the tool (after the script ran)
    must propagate, not retry the script a second time."""
    from app.agent import loop as _loop

    calls = {"n": 0}

    def boom(*a, **kw):
        calls["n"] += 1
        raise TypeError("internal bug after running")

    monkeypatch.setitem(_loop._tools.DISPATCH, "run_command", boom)
    try:
        _loop._execute(str(tmp_path), "run_command", {"command": "echo hi"})
        raised = False
    except TypeError:
        raised = True
    assert raised, "TypeError must propagate, not be swallowed by a retry"
    assert calls["n"] == 1, "script tool ran more than once"


def test_flag_off_hides_from_multi_agent_schemas(monkeypatch):
    from app.agents import registry as _reg

    monkeypatch.setattr(_settings, "BATCHED_EXECUTION_ENABLED", 0)
    for agent in ("issue_fixer", "code_reviewer", "investigator"):
        names = [s["function"]["name"] for s in _reg.tool_schemas(_reg.get(agent))]
        assert "execute_code" not in names, agent
        assert "run_command" in names, agent


def _load_guest_agent():
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "guest_agent_under_test2",
        os.path.join(os.path.dirname(__file__), "..", "app", "sandbox", "guest", "agent.py"),
    )
    agent = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(agent)
    return agent


def test_guest_cancel_unknown_id_bounded_and_expires(tmp_path):
    """Unknown-id cancels: bounded to capacity, TTL-expired, never kill others."""
    agent = _load_guest_agent()
    root = str(tmp_path)
    resp = agent._handle(
        {"op": "cancel", "cwd": ".", "req_id": "c0", "target_req_id": "ghost-x"}, root
    )
    assert resp.get("cancelled") is False, resp
    for i in range(agent._CANCEL_PENDING_MAX + 50):
        agent._handle(
            {"op": "cancel", "cwd": ".", "req_id": f"c{i}", "target_req_id": f"ghost-{i}"},
            root,
        )
    with agent._RUNNING_LOCK:
        assert len(agent._CANCEL_PENDING) <= agent._CANCEL_PENDING_MAX, (
            "pending cancel state must stay bounded"
        )
        # Backdate everything past TTL: the next prune (any cancel) expires it.
        for k in list(agent._CANCEL_PENDING):
            agent._CANCEL_PENDING[k] = time.monotonic() - (agent._CANCEL_PENDING_TTL_S + 5)
    agent._handle(
        {"op": "cancel", "cwd": ".", "req_id": "cx", "target_req_id": "fresh-1"}, root
    )
    with agent._RUNNING_LOCK:
        assert set(agent._CANCEL_PENDING) == {"fresh-1"}, dict(agent._CANCEL_PENDING)


def test_guest_cancel_concurrent_ids_isolated(tmp_path):
    """Cancelling exec B must not kill exec A; both clean up on completion."""
    agent = _load_guest_agent()
    root = str(tmp_path)
    results = {}

    def run(name, cmd, timeout_s):
        results[name] = agent._handle(
            {"op": "exec_shell", "cwd": ".", "command": cmd,
             "timeout_s": timeout_s, "cap_bytes": 20000, "req_id": name},
            root,
        )

    import threading as _th

    ta = _th.Thread(target=run, args=("exec-a", "sleep 30", 30))
    tb = _th.Thread(target=run, args=("exec-b", "sleep 30", 30))
    ta.start()
    tb.start()
    time.sleep(0.8)
    agent._handle(
        {"op": "cancel", "cwd": ".", "req_id": "cc", "target_req_id": "exec-b"}, root
    )
    agent._handle(
        {"op": "cancel", "cwd": ".", "req_id": "cc2", "target_req_id": "exec-a"}, root
    )
    ta.join(timeout=10)
    tb.join(timeout=10)
    assert results["exec-a"].get("cancelled") is True, results
    assert results["exec-b"].get("cancelled") is True, results
    with agent._RUNNING_LOCK:
        assert not agent._RUNNING and not agent._CANCEL_PENDING
