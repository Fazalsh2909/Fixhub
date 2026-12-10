"""Cancellation-uncertain safety gate (platform-independent).

A transport failure, guest death, or unconfirmed kill must NEVER read as a
clean cancel. The workspace is quarantined, the task ends
FAILED/CANCEL_UNCERTAIN, cleanup keeps the quarantine until VM destruction
is confirmed, and reuse before that confirmation is refused. These use
doubles for the transport layer only -- no KVM claim is made (the real
guest path is proven by tests/test_sandbox_firecracker.py on a KVM host
and by tests/benchmark/firecracker-smoke.sh on staging).

Unlike test_execute_code_validation.py these tests are NOT POSIX-gated:
the quarantine/destroy logic is platform-neutral, so they run on Windows
dev hosts and in Linux CI alike.
"""
import os

import pytest

from app.config import settings as _settings


@pytest.fixture()
def ws(tmp_path):
    d = tmp_path / "ws"
    d.mkdir()
    (d / "sub").mkdir()
    (d / "sub" / "__init__.py").write_text("")
    (d / "sub" / "calc.py").write_text("def mean(xs):\n    return sum(xs) // len(xs)\n")
    return str(d)


@pytest.fixture()
def batched_on(monkeypatch):
    monkeypatch.setattr(_settings, "BATCHED_EXECUTION_ENABLED", 1)


# Final safety gate: cancellation-uncertain. A transport failure (or a kill
# that cannot be confirmed) must NEVER read as a clean cancel. The workspace
# is quarantined, the task ends FAILED/CANCEL_UNCERTAIN, cleanup keeps the
# quarantine until VM destruction is confirmed, and no reuse is possible
# before that confirmation. These doubles fake the transport layer only;
# no KVM claim is made (the real guest path is proven on a KVM host).
# ---------------------------------------------------------------------------


@pytest.fixture()
def task_workspace(tmp_path, monkeypatch):
    """A real task-<id> workspace under a temp WORKSPACE_ROOT."""
    root = tmp_path / "workspaces"
    root.mkdir()
    monkeypatch.setattr(_settings, "WORKSPACE_ROOT", str(root), raising=False)
    tid = 91055
    ws_dir = root / f"task-{tid}"
    ws_dir.mkdir()
    (ws_dir / "app.py").write_text("x = 1\n")
    return tid, str(root), str(ws_dir)


def test_transport_failure_is_uncertain_not_cancelled(task_workspace, monkeypatch):
    """Guest unreachable after a cancel request: cancelled=False,
    cancelled_uncertain=True, workspace quarantined, VM destroy attempted."""
    tid, root, ws_dir = task_workspace
    from app.sandbox import firecracker as _fc
    from app.sandbox import sandbox as _host

    destroyed: list[int] = []
    monkeypatch.setattr(_fc, "destroy", lambda t: destroyed.append(int(t)) or True)
    monkeypatch.setattr(_fc, "destroy_agent_vms", lambda t: 0)

    vm = _fc._VM(task_id=tid, jail_id=_fc.jail_id_for(tid), chroot_dir=os.path.join(root, "fc"),
                 api_socket=os.path.join(root, "api.sock"), cid=123, overlay="")
    vm.ready = True
    with _fc._REG_LOCK:
        _fc._REG[tid] = vm

    class _BoomClient:
        def __init__(self, *a, **kw):
            pass

        def call(self, req, timeout_s=None):
            if req.get("op") == "cancel":
                return {"ok": True, "cancelled": True}
            raise ConnectionError("vsock unreachable")

    monkeypatch.setattr(_fc._guest, "VsockClient", _BoomClient)
    monkeypatch.setattr(_fc, "_touch_owner", lambda *a, **kw: None)
    try:
        out = _fc.exec_in_guest(tid, command="sleep 60", cwd=".", timeout_s=2,
                                is_cancelled=lambda: True)
    finally:
        with _fc._REG_LOCK:
            _fc._REG.pop(tid, None)
    assert out["cancelled"] is False, out
    assert out["cancelled_uncertain"] is True, out
    assert out["exit_code"] is None, out
    assert "CANCELLED_UNCERTAIN" in out["stderr"], out
    assert destroyed and destroyed[0] == tid, destroyed
    from app.repo import workspace as _ws
    assert _ws.is_quarantined(tid)
    assert "transport" in _ws.quarantine_reason(tid)


def test_guest_unreachable_without_cancel_is_uncertain(task_workspace, monkeypatch):
    """Mid-exec guest death with NO cancel requested is still uncertain:
    the old process may still run and write. Never a clean result."""
    tid, root, ws_dir = task_workspace
    from app.sandbox import firecracker as _fc

    monkeypatch.setattr(_fc, "destroy", lambda t: True)
    monkeypatch.setattr(_fc, "destroy_agent_vms", lambda t: 0)
    vm = _fc._VM(task_id=tid, jail_id=_fc.jail_id_for(tid), chroot_dir=os.path.join(root, "fc"),
                 api_socket=os.path.join(root, "api.sock"), cid=124, overlay="")
    vm.ready = True
    with _fc._REG_LOCK:
        _fc._REG[tid] = vm

    class _Dead:
        def __init__(self, *a, **kw):
            pass

        def call(self, req, timeout_s=None):
            raise ConnectionError("guest gone")

    monkeypatch.setattr(_fc._guest, "VsockClient", _Dead)
    monkeypatch.setattr(_fc, "_touch_owner", lambda *a, **kw: None)
    try:
        out = _fc.exec_in_guest(tid, command="echo hi", cwd=".", timeout_s=2)
    finally:
        with _fc._REG_LOCK:
            _fc._REG.pop(tid, None)
    assert out["cancelled"] is False and out["cancelled_uncertain"] is True, out
    from app.repo import workspace as _ws
    assert _ws.is_quarantined(tid)


def test_quarantine_blocks_reuse_until_released(task_workspace):
    """No reuse before confirmation: create/clone/destroy all refuse while
    quarantined; release makes create work again (idempotent)."""
    tid, root, ws_dir = task_workspace
    from app.repo import workspace as _ws

    _ws.quarantine_workspace(tid, "termination unconfirmed")
    # Idempotent: a second quarantine keeps one marker, reason updated.
    _ws.quarantine_workspace(tid, "termination unconfirmed")
    assert _ws.is_quarantined(tid)
    with pytest.raises(_ws.WorkspaceError):
        _ws.create_workspace(tid)
    with pytest.raises(_ws.WorkspaceError):
        _ws.clone_repo(root, tid)
    assert _ws.destroy_workspace(tid) is False
    assert os.path.isdir(ws_dir), "quarantined dir must survive destroy attempts"
    # Release (destruction confirmed by the caller) unblocks all three.
    assert _ws.release_workspace_quarantine(tid) is True
    assert _ws.release_workspace_quarantine(tid) is True  # idempotent
    assert not _ws.is_quarantined(tid)
    assert _ws.create_workspace(tid) == ws_dir


def test_provision_refuses_quarantined_workspace(task_workspace, monkeypatch):
    """Even with a ready registry entry present, provision() must refuse a
    quarantined workspace: a live VM never re-boots an unsafe tree."""
    tid, root, ws_dir = task_workspace
    from app.repo import workspace as _ws
    from app.sandbox import firecracker as _fc
    from app.sandbox import sandbox as _host

    _ws.quarantine_workspace(tid, "termination unconfirmed")
    with pytest.raises(_host.SandboxBlockedError):
        _fc.provision(tid, ws_dir)


def test_cleanup_keeps_quarantine_when_vm_still_live(task_workspace, monkeypatch):
    """_cleanup order: destroy attempted, quarantine NOT released while a VM
    is live, directory kept. Second run (VM now dead) releases and deletes."""
    tid, root, ws_dir = task_workspace
    from app.repo import workspace as _ws
    from app.sandbox import firecracker as _fc
    from app.tasks import service as _svc

    _ws.quarantine_workspace(tid, "termination unconfirmed")
    # A "live" VM: registry entry present, so release must refuse.
    vm = _fc._VM(task_id=tid, jail_id=_fc.jail_id_for(tid), chroot_dir=os.path.join(root, "fc"),
                 api_socket=os.path.join(root, "api.sock"), cid=125, overlay="")
    vm.ready = True
    with _fc._REG_LOCK:
        _fc._REG[tid] = vm
    monkeypatch.setattr(_fc, "destroy", lambda t: False)  # unconfirmed
    monkeypatch.setattr(_fc, "destroy_agent_vms", lambda t: 0)
    try:
        _svc._cleanup(tid)
        assert _ws.is_quarantined(tid), "quarantine released while VM live"
        assert os.path.isdir(ws_dir), "quarantined workspace deleted early"
        # Now the VM is really gone: cleanup releases + deletes, idempotently.
        with _fc._REG_LOCK:
            _fc._REG.pop(tid, None)
        monkeypatch.setattr(_fc, "destroy", lambda t: True)
        _svc._cleanup(tid)
        assert not _ws.is_quarantined(tid)
        assert not os.path.isdir(ws_dir)
        _svc._cleanup(tid)  # retry-safe
    finally:
        with _fc._REG_LOCK:
            _fc._REG.pop(tid, None)


def test_exec_in_guest_refuses_quarantined_workspace(task_workspace, monkeypatch):
    """exec_in_guest refuses before touching vsock when quarantined."""
    tid, root, ws_dir = task_workspace
    from app.repo import workspace as _ws
    from app.sandbox import firecracker as _fc
    from app.sandbox import sandbox as _host

    _ws.quarantine_workspace(tid, "termination unconfirmed")
    vm = _fc._VM(task_id=tid, jail_id=_fc.jail_id_for(tid), chroot_dir=os.path.join(root, "fc"),
                 api_socket=os.path.join(root, "api.sock"), cid=126, overlay="")
    vm.ready = True
    with _fc._REG_LOCK:
        _fc._REG[tid] = vm
    try:
        with pytest.raises(_host.SandboxBlockedError):
            _fc.exec_in_guest(tid, command="echo hi", cwd=".", timeout_s=2)
    finally:
        with _fc._REG_LOCK:
            _fc._REG.pop(tid, None)


def test_loop_uncertain_command_stops_run_as_uncertain(ws, batched_on, monkeypatch):
    """Loop: cancelled_uncertain ends the run immediately as
    cancelled_uncertain (never cancelled=True); the model is not re-asked
    and no later tool in the batch runs."""
    from app.agent import loop as _loop
    from app.llm.client import AssistantMessage, ToolCall

    calls = {"n": 0}

    def fake_dispatch(workspace, command, cwd=".", timeout_s=None, is_cancelled=None):
        from app.sandbox.backend import ExecResult
        return ExecResult(exit_code=None, stdout="", stderr="[CANCELLED_UNCERTAIN] boom",
                          truncated=True, timed_out=False, cancelled=False,
                          cancelled_uncertain=True, cwd=cwd)

    # Stub the backend dispatch the tools layer uses.
    import app.sandbox.backend as _be
    monkeypatch.setattr(_be, "run_command", fake_dispatch)

    def fake_chat(messages, tools=None, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            return AssistantMessage("", [
                ToolCall(id="u1", name="execute_code", arguments={
                    "language": "bash", "code": "sleep 30"}),
                ToolCall(id="u2", name="run_command", arguments={"command": "touch should-not-exist2.txt"}),
            ])
        return AssistantMessage("must never be asked again", [])

    monkeypatch.setattr(_loop._llm, "chat_completion", fake_chat)
    monkeypatch.setattr(_loop._llm, "_active", lambda: ("", "stub", "test-model"))
    result = _loop.run_agent(workspace=ws, trigger_type="issue", repository="acme/repo")
    assert result.cancelled_uncertain is True, result
    assert result.cancelled is False, result
    assert result.finished is False, result
    assert calls["n"] == 1, "model must not be called again after uncertain cancel"
    assert not os.path.exists(os.path.join(ws, "should-not-exist2.txt"))
    ev = [e for e in result.events if e.get("tool") == "execute_code"]
    assert ev and ev[0].get("cancelled_uncertain") is True and ev[0].get("cancelled") is False, ev
    assert ev[0].get("ok") is False, ev


def test_confirmed_cancel_is_not_uncertain(task_workspace, monkeypatch):
    """Guest confirms the kill (cancelled=True in the response): reported as
    a clean cancel, no quarantine, no destroy."""
    tid, root, ws_dir = task_workspace
    from app.sandbox import firecracker as _fc
    from app.repo import workspace as _ws

    destroyed: list[int] = []
    monkeypatch.setattr(_fc, "destroy", lambda t: destroyed.append(int(t)) or True)
    vm = _fc._VM(task_id=tid, jail_id=_fc.jail_id_for(tid), chroot_dir=os.path.join(root, "fc"),
                 api_socket=os.path.join(root, "api.sock"), cid=127, overlay="")
    vm.ready = True
    with _fc._REG_LOCK:
        _fc._REG[tid] = vm

    class _OkClient:
        def __init__(self, *a, **kw):
            pass

        def call(self, req, timeout_s=None):
            if req.get("op") == "cancel":
                return {"ok": True, "cancelled": True}
            return {"exit_code": None, "stdout": "", "stderr": "", "truncated": False,
                    "timed_out": False, "cancelled": True, "duration_ms": 5}

    monkeypatch.setattr(_fc._guest, "VsockClient", _OkClient)
    monkeypatch.setattr(_fc, "_touch_owner", lambda *a, **kw: None)
    try:
        out = _fc.exec_in_guest(tid, command="sleep 60", cwd=".", timeout_s=2,
                                is_cancelled=lambda: True)
    finally:
        with _fc._REG_LOCK:
            _fc._REG.pop(tid, None)
    assert out["cancelled"] is True and out["cancelled_uncertain"] is False, out
    assert not _ws.is_quarantined(tid)
    assert destroyed == [], destroyed
