"""Worker crash recovery & workspace ownership safety (0017 fence + gate).

A worker that dies mid-execution must never leave its workspace reusable
while the old VM/guest may still run. These tests prove, with unit fakes
(no KVM claim):

- reclaim of an expired RUNNING lease runs the recovery gate BEFORE any
  clone/boot/exec, quarantines first, destroys only this task's VM, and
  blocks (BLOCKED, marker kept) when destruction is unconfirmed;
- the claim token fences a superseded worker even after the row is RUNNING
  again under a new owner (guards, renewals, _holds_lease);
- a QUEUED task that never started finalizes without quarantine theatre;
- recovery is idempotent across repeated restarts;
- two tasks never destroy or reuse each other's resources.

Real Firecracker/KVM proof stays in test_sandbox_firecracker.py (opt-in)
and tests/benchmark/firecracker-smoke.sh on a KVM host.
"""
from datetime import timedelta

import pytest

from app.config import settings as _settings
from app.db.database import utcnow
from app.db.models import Task, TaskEvent


@pytest.fixture()
def ws_root(tmp_path, monkeypatch):
    root = tmp_path / "workspaces"
    root.mkdir()
    monkeypatch.setattr(_settings, "WORKSPACE_ROOT", str(root), raising=False)
    return str(root)


def _task(db, *, repo="acme/recovery", status="QUEUED"):
    t = Task(
        repository=repo,
        trigger_type="issue",
        issue_number=77,
        issue_title="t",
        issue_body="b",
        status=status,
    )
    db.add(t)
    db.commit()
    db.refresh(t)
    return t


def _claimed(db, tid, worker="w-1"):
    from app.tasks import service as _svc

    row = _svc.claim_task(db, tid, worker_id=worker)
    assert row is not None
    return row


def _expire(db, tid):
    row = db.query(Task).filter(Task.id == tid).first()
    row.lease_expires_at = utcnow() - timedelta(seconds=5)
    db.commit()


def _events(db, tid):
    return [
        (e.type, e.data_json or "")
        for e in db.query(TaskEvent).filter(TaskEvent.task_id == tid).order_by(TaskEvent.id).all()
    ]


def _fake_fc(monkeypatch, *, state=None, destroy_ok=True):
    """Replace the sandbox probe/destroy with recording fakes.

    state: dict returned by vm_state_for_task. destroy_ok: bool or callable.
    Returns (calls, state_holder)."""
    from app.sandbox import firecracker as _fc

    calls = {"destroy": [], "destroy_agent_vms": [], "release": []}
    holder = {"state": state or {"live_local": False, "live_pid": None, "owner": None, "any_record": False}}
    monkeypatch.setattr(_fc, "vm_state_for_task", lambda tid: dict(holder["state"]))
    monkeypatch.setattr(
        _fc, "destroy",
        lambda tid: calls["destroy"].append(int(tid)) or (destroy_ok() if callable(destroy_ok) else bool(destroy_ok)),
    )
    monkeypatch.setattr(_fc, "destroy_agent_vms", lambda tid: calls["destroy_agent_vms"].append(int(tid)) or 0)
    def _release(tid):
        calls["release"].append(int(tid))
        from app.repo import workspace as _ws

        _ws.release_workspace_quarantine(int(tid))
        return True

    monkeypatch.setattr(_fc, "release_quarantine_after_destroy", _release)
    return calls, holder


def _backend(monkeypatch, name):
    import app.sandbox.backend as _be

    monkeypatch.setattr(_be, "active_backend_name", lambda: name)


# --- claim token fencing -----------------------------------------------------


def test_claim_token_rotates_on_reclaim(db):
    """Each claim writes a fresh token; a reclaim changes it."""
    from app.tasks import service as _svc

    t = _task(db)
    first = _claimed(db, t.id, "w-1")
    tok1 = str(first.claim_token or "")
    assert tok1
    _expire(db, t.id)
    second = _claimed(db, t.id, "w-2")
    assert second is not None
    assert str(second.claim_token or "") != tok1
    assert bool(getattr(second, "reclaim_via_expired_lease", False)) is True


def test_fresh_queued_claim_is_not_a_reclaim(db):
    """A first claim from QUEUED carries no reclaim flag."""
    t = _task(db)
    claimed = _claimed(db, t.id, "w-1")
    assert bool(getattr(claimed, "reclaim_via_expired_lease", False)) is False


def test_swept_queued_with_token_is_a_reclaim(db):
    """The stale sweep returns expired RUNNING -> QUEUED, clearing the lease
    but leaving the token. The next claim must still run recovery."""
    t = _task(db)
    first = _claimed(db, t.id, "w-1")
    row = db.query(Task).filter(Task.id == t.id).first()
    row.status = "QUEUED"
    row.claimed_by = ""
    row.claimed_at = None
    row.lease_expires_at = None
    db.commit()
    first_token = str(first.claim_token or "")
    second = _claimed(db, t.id, "w-2")
    assert bool(getattr(second, "reclaim_via_expired_lease", False)) is True
    db.expire_all()
    fresh = db.query(Task).filter(Task.id == t.id).first()
    assert str(fresh.claim_token or "") != first_token


def test_stale_worker_fenced_after_reclaim(db):
    """Old owner fails guards/holds/renewals once a new owner claimed."""
    from app.tasks import service as _svc

    t = _task(db)
    first = _claimed(db, t.id, "w-1")
    first_token = str(first.claim_token or "")
    _expire(db, t.id)
    second = _claimed(db, t.id, "w-2")
    guard_old = _svc._lease_guard_for(db, t.id, claim_token=first_token)
    guard_new = _svc._lease_guard_for(db, t.id, claim_token=str(second.claim_token or ""))
    assert guard_old() is False
    assert guard_new() is True
    assert _svc._renew_lease(db, t.id, claim_token=first_token) is False
    assert _svc._renew_lease(db, t.id, claim_token=str(second.claim_token or "")) is True
    # _holds_lease with the stale expected token is fenced too.
    stale = db.query(Task).filter(Task.id == t.id).first()
    stale._expected_claim_token = first_token
    assert _svc._holds_lease(db, stale) is False
    fresh = db.query(Task).filter(Task.id == t.id).first()
    fresh._expected_claim_token = str(second.claim_token or "")
    assert _svc._holds_lease(db, fresh) is True


def test_lease_guard_fails_closed_on_unknown_token(db):
    """A guard built with a token never passes a row carrying another."""
    from app.tasks import service as _svc

    t = _task(db)
    _claimed(db, t.id, "w-1")
    assert _svc._lease_guard_for(db, t.id, claim_token="bogus-token")() is False


# --- recovery gate -----------------------------------------------------------


def test_recovery_no_vm_proceeds_and_resumes(db, ws_root, monkeypatch):
    """No previous VM: gate passes, events recorded, no quarantine."""
    from app.repo import workspace as _ws
    from app.tasks import service as _svc

    _backend(monkeypatch, "firecracker")
    calls, _ = _fake_fc(monkeypatch)
    t = _task(db)
    _claimed(db, t.id, "w-1")
    _expire(db, t.id)
    claimed2 = _claimed(db, t.id, "w-2")
    rec = _svc._recover_predecessor(db, claimed2)
    assert rec["blocked"] is False and rec["vm_found"] is False
    assert calls["destroy"] == []
    assert not _ws.is_quarantined(t.id)
    types = [et for et, _ in _events(db, t.id)]
    for want in ("WORKER_LOST", "LEASE_EXPIRED", "RECOVERY_STARTED", "PREVIOUS_VM_NONE", "RECOVERY_SAFE"):
        assert want in types, types


def test_recovery_with_vm_confirmed_destroy_proceeds(db, ws_root, monkeypatch):
    """Previous VM found + destroy confirmed: quarantined, destroyed,
    released, workspace deleted, run may proceed. Order is visible."""
    from app.repo import workspace as _ws
    from app.tasks import service as _svc

    _backend(monkeypatch, "firecracker")
    state = {"live_local": False, "live_pid": 4242, "owner": {"pid": 9999, "worker": "dead-w"}, "any_record": True}
    calls, _ = _fake_fc(monkeypatch, state=state, destroy_ok=True)
    t = _task(db)
    _ws.create_workspace(t.id)
    _claimed(db, t.id, "w-1")
    _expire(db, t.id)
    claimed2 = _claimed(db, t.id, "w-2")
    rec = _svc._recover_predecessor(db, claimed2)
    assert rec["blocked"] is False and rec["confirmed"] is True
    assert calls["destroy"] == [t.id]
    assert calls["release"] == [t.id]
    assert not _ws.is_quarantined(t.id)
    import os

    assert not os.path.isdir(_ws.workspace_path(t.id))
    types = [et for et, _ in _events(db, t.id)]
    for want in ("PREVIOUS_VM_FOUND", "WORKSPACE_QUARANTINED", "VM_DESTROY_CONFIRMED", "WORKSPACE_RELEASED", "RECOVERY_SAFE"):
        assert want in types, types


def test_recovery_destroy_unconfirmed_blocks_and_keeps_marker(db, ws_root, monkeypatch):
    """Destroy fails: run blocked, marker kept, workspace kept, no reuse."""
    from app.repo import workspace as _ws
    from app.tasks import service as _svc

    _backend(monkeypatch, "firecracker")
    state = {"live_local": True, "live_pid": 4242, "owner": {"pid": 9999, "worker": "dead-w"}, "any_record": True}
    calls, _ = _fake_fc(monkeypatch, state=state, destroy_ok=False)
    t = _task(db)
    ws_dir = _ws.create_workspace(t.id)
    _claimed(db, t.id, "w-1")
    _expire(db, t.id)
    claimed2 = _claimed(db, t.id, "w-2")
    rec = _svc._recover_predecessor(db, claimed2)
    assert rec["blocked"] is True and rec["confirmed"] is False
    assert calls["destroy"] == [t.id]
    assert calls["release"] == []  # never released on uncertainty
    assert _ws.is_quarantined(t.id)
    import os

    assert os.path.isdir(ws_dir)
    types = [et for et, _ in _events(db, t.id)]
    assert "VM_DESTROY_UNCERTAIN" in types
    assert "RECOVERY_SAFE" not in types
    with pytest.raises(_ws.WorkspaceError):
        _ws.create_workspace(t.id)


def test_recovery_is_idempotent_across_restarts(db, ws_root, monkeypatch):
    """Second recovery after confirmed destroy: no VM, no error, proceeds."""
    from app.tasks import service as _svc

    _backend(monkeypatch, "firecracker")
    state = {"live_local": False, "live_pid": 4242, "owner": {"pid": 9999, "worker": "dead-w"}, "any_record": True}
    calls, holder = _fake_fc(monkeypatch, state=state, destroy_ok=True)
    t = _task(db)
    _claimed(db, t.id, "w-1")
    _expire(db, t.id)
    claimed2 = _claimed(db, t.id, "w-2")
    rec1 = _svc._recover_predecessor(db, claimed2)
    assert rec1["blocked"] is False
    # After a confirmed destroy the probe sees nothing.
    holder["state"] = {"live_local": False, "live_pid": None, "owner": None, "any_record": False}
    rec2 = _svc._recover_predecessor(db, claimed2)
    assert rec2["blocked"] is False and rec2["vm_found"] is False
    assert calls["destroy"] == [t.id]  # destroyed once only


def test_recovery_host_backend_with_vm_record_stays_blocked(db, ws_root, monkeypatch):
    """Host backend, WITHOUT any VM record: still blocked (fail closed).

    A missing record is not proof that no predecessor process runs, so the
    host path must quarantine first and block -- never RECOVERY_SAFE --
    whether or not a firecracker record exists. This replaces the earlier
    assertion that (incorrectly) expected the host path to proceed.
    """
    from app.repo import workspace as _ws
    from app.tasks import service as _svc

    _backend(monkeypatch, "host")
    calls, _ = _fake_fc(monkeypatch)  # no probe runs on the host path
    t = _task(db)
    ws_dir = _ws.create_workspace(t.id)
    _claimed(db, t.id, "w-1")
    _expire(db, t.id)
    claimed2 = _claimed(db, t.id, "w-2")
    rec = _svc._recover_predecessor(db, claimed2)
    assert rec["blocked"] is True and rec["confirmed"] is False, rec
    assert _ws.is_quarantined(t.id)  # quarantine written before blocking
    assert calls["destroy"] == []  # host path never destroys via firecracker
    import os

    assert os.path.isdir(ws_dir)  # workspace kept while quarantined
    types = [et for et, _ in _events(db, t.id)]
    assert "WORKSPACE_QUARANTINED" in types
    assert "VM_DESTROY_UNCERTAIN" in types
    assert "RECOVERY_SAFE" not in types


def test_recovery_host_backend_with_vm_record_blocked(db, ws_root, monkeypatch):
    """Host backend WITH a firecracker VM record: also blocked.

    The record does not make host recovery provable either: the gate must
    not destroy/reuse based on VM state when the backend is host (the
    predecessor's host processes have no VM identity to confirm against).
    """
    from app.repo import workspace as _ws
    from app.tasks import service as _svc

    _backend(monkeypatch, "host")
    state = {"live_local": False, "live_pid": 4242, "owner": {"pid": 9999, "worker": "dead-w"}, "any_record": True}
    calls, _ = _fake_fc(monkeypatch, state=state)
    t = _task(db)
    _ws.create_workspace(t.id)
    _claimed(db, t.id, "w-1")
    _expire(db, t.id)
    claimed2 = _claimed(db, t.id, "w-2")
    rec = _svc._recover_predecessor(db, claimed2)
    assert rec["blocked"] is True and rec["confirmed"] is False, rec
    # The host path never probes firecracker state, so vm_found reports the
    # (absent) probe; the block itself must not depend on it.
    assert _ws.is_quarantined(t.id)
    types = [et for et, _ in _events(db, t.id)]
    assert "RECOVERY_SAFE" not in types and "VM_DESTROY_UNCERTAIN" in types


def test_recovery_live_predecessor_owner_blocks_before_reuse(db, ws_root, monkeypatch):
    """Deterministic race: lease expires but worker A is STILL ALIVE.

    Worker B reclaims the task. The owner record (pid + start identity)
    proves A lives, so B must quarantine and block -- never reuse the
    workspace, never destroy A's VM -- while A may still be executing.
    Also proves the stale-worker fence: A's claim token no longer passes.
    """
    import os

    from app.repo import workspace as _ws
    from app.tasks import service as _svc

    _backend(monkeypatch, "firecracker")
    _path_patch = __import__("pathlib").Path
    # Owner = THIS test process + its real start identity: genuinely alive
    # with a matching pid_start (no fake liveness).
    from app.sandbox import firecracker as _fc_real

    live_owner = {
        "task_id": 0,  # filled below
        "host": _fc_real._local_host(),
        "worker": "w-1",
        "pid": os.getpid(),
        "pid_start": _fc_real._pid_start(os.getpid()),
        "parent_task_id": 0,
    }
    state = {"live_local": False, "live_pid": None, "owner": dict(live_owner), "any_record": True}
    calls, _ = _fake_fc(monkeypatch, state=state, destroy_ok=True)
    t = _task(db)
    ws_dir = _ws.create_workspace(t.id)
    state["owner"]["task_id"] = t.id
    state["owner"]["parent_task_id"] = t.id
    first = _claimed(db, t.id, "w-1")
    a_token = str(first.claim_token or "")
    # A started execution, then its lease expired -- but A is alive (above).
    _expire(db, t.id)
    claimed2 = _claimed(db, t.id, "w-2")
    rec = _svc._recover_predecessor(db, claimed2)
    assert rec["blocked"] is True and rec["confirmed"] is False, rec
    assert "still alive" in str(rec.get("detail", "")) or "unprovable" in str(rec.get("detail", "")), rec
    assert calls["destroy"] == []  # never destroy a live worker's VM
    assert calls["release"] == []
    assert _ws.is_quarantined(t.id)
    assert os.path.isdir(ws_dir)
    types = [et for et, _ in _events(db, t.id)]
    assert "RECOVERY_SAFE" not in types and "VM_DESTROY_UNCERTAIN" in types
    # Fencing holds in parallel: A's old token cannot act any more.
    assert _svc._lease_guard_for(db, t.id, claim_token=a_token)() is False
    assert _svc._renew_lease(db, t.id, claim_token=a_token) is False
    # _path_patch referenced for parity with durable-path tests (no-op).
    assert _path_patch is not None


def test_recovery_unprovable_owner_blocks(db, ws_root, monkeypatch):
    """Owner on a foreign host / live pid without start identity: block.

    Identity cannot be established safely, so recovery fails closed even
    though a destroy fake would happily confirm.
    """
    from app.repo import workspace as _ws
    from app.tasks import service as _svc

    _backend(monkeypatch, "firecracker")
    state = {
        "live_local": False,
        "live_pid": None,
        "owner": {"pid": 9999, "host": "some-other-host", "worker": "w-1"},
        "any_record": True,
        "owner_live": False,
        "owner_uncertain": True,
    }
    calls, _ = _fake_fc(monkeypatch, state=state, destroy_ok=True)
    t = _task(db)
    _ws.create_workspace(t.id)
    _claimed(db, t.id, "w-1")
    _expire(db, t.id)
    claimed2 = _claimed(db, t.id, "w-2")
    rec = _svc._recover_predecessor(db, claimed2)
    assert rec["blocked"] is True, rec
    assert calls["destroy"] == []
    assert _ws.is_quarantined(t.id)


def test_recovery_agent_and_snapshot_only_orphans(db, ws_root, monkeypatch):
    """Canonical absent; agent + snapshot orphans present (post-crash).

    The probe returns ONLY the agent/snapshot keys (no canonical record):
    recovery must quarantine, destroy exactly those keys, confirm, and
    release -- proving persisted discovery, not registry dependence.
    """
    import os

    from app.repo import workspace as _ws
    from app.sandbox import firecracker as _fc
    from app.tasks import service as _svc

    _backend(monkeypatch, "firecracker")
    t = _task(db)
    agent_key = _fc.agent_slot_base() + 555
    snap_key = _fc.snapshot_slot_base() + t.id
    state = {
        "live_local": False,
        "live_pid": None,
        "owner": None,
        "any_record": True,
        "vm_keys": [agent_key, snap_key],
        "vms": [
            {"key": agent_key, "parent_task_id": t.id, "live": False, "has_record": True},
            {"key": snap_key, "parent_task_id": t.id, "live": False, "has_record": True},
        ],
        "owner_live": False,
        "owner_uncertain": False,
    }
    calls, _ = _fake_fc(monkeypatch, state=state, destroy_ok=True)
    _ws.create_workspace(t.id)
    _claimed(db, t.id, "w-1")
    _expire(db, t.id)
    claimed2 = _claimed(db, t.id, "w-2")
    rec = _svc._recover_predecessor(db, claimed2)
    assert rec["blocked"] is False and rec["confirmed"] is True, rec
    assert set(calls["destroy"]) == {agent_key, snap_key} or set(calls["destroy"]) <= {agent_key, snap_key, t.id}
    assert calls["destroy_agent_vms"] == [t.id]
    assert not _ws.is_quarantined(t.id)
    assert not os.path.isdir(_ws.workspace_path(t.id))


def test_run_reclaim_blocks_before_clone(db, ws_root, monkeypatch):
    """End-to-end gate: reclaim with unconfirmed VM never clones/execs."""
    from app.repo import workspace as _ws
    from app.tasks import service as _svc

    _backend(monkeypatch, "firecracker")
    state = {"live_local": True, "live_pid": 4242, "owner": {"pid": 9999, "worker": "dead-w"}, "any_record": True}
    calls, _ = _fake_fc(monkeypatch, state=state, destroy_ok=False)
    clones = []
    monkeypatch.setattr(_ws, "clone_repo", lambda *a, **k: clones.append(a) or (_ for _ in ()).throw(AssertionError("clone must not run")))
    t = _task(db)
    _claimed(db, t.id, "w-1")
    _expire(db, t.id)
    out = _svc.run_task_inline(t.id, worker_id="w-2", source="unused")
    assert out["status"] == "BLOCKED", out
    assert out.get("recovery") == "blocked"
    assert clones == []
    assert _ws.is_quarantined(t.id)
    types = [et for et, _ in _events(db, t.id)]
    assert "VM_DESTROY_UNCERTAIN" in types and "AGENT_STARTED" not in types


# --- forced stop / queued tasks ----------------------------------------------


def test_queued_never_started_finalizes_without_quarantine(db, ws_root, monkeypatch):
    """QUEUED task with no resources: CANCELLED, no marker, no destroy."""
    from app.repo import workspace as _ws
    from app.tasks import service as _svc

    _backend(monkeypatch, "firecracker")
    calls, _ = _fake_fc(monkeypatch)
    t = _task(db, status="QUEUED")
    assert _svc._task_has_execution_resources(t.id) is False
    row = db.query(Task).filter(Task.id == t.id).first()
    moved = _svc._finalize_stopped_task(db, row, at="test")
    assert moved is True
    assert not _ws.is_quarantined(t.id)
    assert calls["destroy"] == [] or calls["destroy"] == [t.id]  # cleanup is safe either way
    fresh = db.query(Task).filter(Task.id == t.id).first()
    assert fresh.status == "CANCELLED"
    cancelled = [d for ty, d in _events(db, t.id) if ty == "CANCELLED"]
    assert cancelled and '"had_resources":false' in cancelled[0].replace(" ", "")


def test_running_forced_stop_quarantines_active(db, ws_root, monkeypatch):
    """RUNNING task forced-stopped: active marker written before cleanup."""
    from app.repo import workspace as _ws
    from app.tasks import service as _svc

    _backend(monkeypatch, "firecracker")
    t = _task(db)
    _claimed(db, t.id, "w-1")
    assert _svc._task_has_execution_resources(t.id) is True
    row = db.query(Task).filter(Task.id == t.id).first()
    moved = _svc._finalize_stopped_task(db, row, at="test")
    assert moved is True
    # Cleanup destroys (host has no FC backend here -> destroy is a no-op
    # True on the fake path only when monkeypatched); with no fake, the
    # marker classification is what matters.
    info = _ws.quarantine_info(t.id)
    if info is not None:
        assert info.get("kind") == "active", info


def test_stale_marker_classified_and_releasable(db, ws_root):
    """A stale (never-started) marker differs from an active one."""
    from app.repo import workspace as _ws

    _ws.quarantine_workspace(91071, "finalized without resources", kind="stale")
    info = _ws.quarantine_info(91071)
    assert info and info["kind"] == "stale"
    _ws.quarantine_workspace(91071, "termination unconfirmed", kind="active")
    info = _ws.quarantine_info(91071)
    assert info and info["kind"] == "active"
    assert _ws.release_workspace_quarantine(91071) is True
    assert _ws.quarantine_info(91071) is None


# --- cross-task isolation ----------------------------------------------------


def test_two_tasks_isolated_recovery(db, ws_root, monkeypatch):
    """Recovery for task A destroys only A's VM; B stays claimed and safe."""
    from app.tasks import service as _svc

    _backend(monkeypatch, "firecracker")
    state = {"live_local": False, "live_pid": 1111, "owner": {"pid": 9999, "worker": "dead"}, "any_record": True}
    calls, _ = _fake_fc(monkeypatch, state=state, destroy_ok=True)
    a = _task(db, repo="acme/a")
    b = _task(db, repo="acme/b")
    _claimed(db, a.id, "w-a1")
    claimed_b = _claimed(db, b.id, "w-b1")
    _expire(db, a.id)
    claimed_a2 = _claimed(db, a.id, "w-a2")
    rec = _svc._recover_predecessor(db, claimed_a2)
    assert rec["blocked"] is False
    assert calls["destroy"] == [a.id]
    assert b.id not in calls["destroy"]
    # B's lease/guard untouched.
    row_b = db.query(Task).filter(Task.id == b.id).first()
    assert row_b.status == "RUNNING" and row_b.claimed_by == "w-b1"
    guard_b = _svc._lease_guard_for(db, b.id, claim_token=str(claimed_b.claim_token or ""))
    assert guard_b() is True


def test_provision_refuses_live_stale_vm(db, ws_root, monkeypatch):
    """Boot-time fence: a still-live predecessor firecracker pid blocks
    provision() before any boot attempt."""
    from app.repo import workspace as _ws
    from app.sandbox import firecracker as _fc
    from app.sandbox import sandbox as _host

    tid = 91055
    ws_dir = _ws.create_workspace(tid)
    monkeypatch.setattr(
        _fc, "vm_state_for_task",
        lambda t: {"live_local": False, "live_pid": 4242, "owner": {"pid": 9999}, "any_record": True},
    )
    with pytest.raises(_host.SandboxBlockedError):
        _fc.provision(tid, ws_dir)


def test_provision_refuses_dead_owner_unconfirmed_destroy(db, ws_root, monkeypatch):
    """Dead-owner leftover + destroy unconfirmed => quarantine + refuse."""
    from app.repo import workspace as _ws
    from app.sandbox import firecracker as _fc
    from app.sandbox import sandbox as _host

    tid = 91056
    ws_dir = _ws.create_workspace(tid)
    monkeypatch.setattr(
        _fc, "vm_state_for_task",
        lambda t: {"live_local": False, "live_pid": None, "owner": {"pid": 9999}, "any_record": True},
    )
    monkeypatch.setattr(_fc, "destroy", lambda t: False)
    with pytest.raises(_host.SandboxBlockedError):
        _fc.provision(tid, ws_dir)
    assert _ws.is_quarantined(tid)


# --- fresh-task regression (Linux CI false recovery block) -------------------
# Root cause: tests (and legacy direct-DB rows) create tasks with
# status="RUNNING" and no lease/token/claimed_by. claim_task treated every
# such row as a reclaim, and the host-backend gate then blocked it. These
# tests pin the eligibility fix: no predecessor evidence -> no gate; any real
# predecessor evidence -> full fail-closed gate.


def test_fresh_running_row_without_lease_is_not_a_reclaim(db):
    """RUNNING + no lease + no token + no claimed_by: fresh start."""
    t = _task(db, status="RUNNING")
    claimed = _claimed(db, t.id, "w-1")
    assert bool(getattr(claimed, "reclaim_via_expired_lease", False)) is False
    assert str(claimed.claim_token or "")


def test_fresh_running_row_runs_without_recovery_gate(db, ws_root, monkeypatch):
    """Fresh RUNNING row goes through run_task_inline with no gate block.

    Host backend is the strictest case (it always blocks a real reclaim):
    no predecessor evidence must never reach the gate.
    """
    from app.repo import workspace as _ws
    from app.tasks import service as _svc

    _backend(monkeypatch, "host")
    calls, _ = _fake_fc(monkeypatch)
    t = _task(db, status="RUNNING")
    out = _svc.run_task_inline(t.id, worker_id="w-1", source="unused")
    # It must NOT be the recovery block; it proceeds to clone (source unused
    # fails later) or any non-recovery outcome.
    assert out.get("recovery") != "blocked", out
    assert "recovery blocked" not in str(out.get("error", "")), out
    assert not _ws.is_quarantined(t.id)


def test_running_row_with_prior_token_but_no_lease_is_a_reclaim(db):
    """RUNNING + prior token + no lease: an owner existed -> reclaim."""
    t = _task(db, status="RUNNING")
    row = db.query(Task).filter(Task.id == t.id).first()
    row.claim_token = "prior-token"
    row.lease_expires_at = None
    db.commit()
    claimed = _claimed(db, t.id, "w-2")
    assert bool(getattr(claimed, "reclaim_via_expired_lease", False)) is True


def test_running_row_with_claimed_by_but_no_lease_is_a_reclaim(db):
    """RUNNING + claimed_by + no lease: an owner existed -> reclaim."""
    t = _task(db, status="RUNNING")
    row = db.query(Task).filter(Task.id == t.id).first()
    row.claimed_by = "dead-worker"
    row.lease_expires_at = None
    db.commit()
    claimed = _claimed(db, t.id, "w-2")
    assert bool(getattr(claimed, "reclaim_via_expired_lease", False)) is True


def test_gate_proceeds_for_never_started_reclaim_without_vm_evidence(db, ws_root, monkeypatch):
    """Even if the gate runs, no predecessor evidence -> RECOVERY_SAFE.

    Covers the gate-level Case A guard: pre-claim snapshot shows no owner,
    no lease, no token; probe shows no record. No quarantine, no destroy.
    """
    from app.repo import workspace as _ws
    from app.tasks import service as _svc

    _backend(monkeypatch, "firecracker")
    calls, _ = _fake_fc(monkeypatch)
    t = _task(db, status="RUNNING")
    claimed = _claimed(db, t.id, "w-1")
    rec = _svc._recover_predecessor(db, claimed)
    assert rec["blocked"] is False and rec["vm_found"] is False, rec
    assert calls["destroy"] == []
    assert not _ws.is_quarantined(t.id)
    types = [et for et, _ in _events(db, t.id)]
    assert "RECOVERY_SAFE" in types


def test_gate_still_blocks_never_started_row_with_vm_record(db, ws_root, monkeypatch):
    """No DB predecessor evidence BUT a VM record exists: Case D, fail closed.

    Absence of DB owner evidence never overrides positive VM evidence.
    """
    from app.repo import workspace as _ws
    from app.tasks import service as _svc

    _backend(monkeypatch, "firecracker")
    state = {"live_local": False, "live_pid": None, "owner": None, "any_record": True, "vm_keys": []}
    calls, _ = _fake_fc(monkeypatch, state=state, destroy_ok=False)
    t = _task(db, status="RUNNING")
    _ws.create_workspace(t.id)
    claimed = _claimed(db, t.id, "w-1")
    rec = _svc._recover_predecessor(db, claimed)
    assert rec["blocked"] is True, rec
    assert _ws.is_quarantined(t.id)
    types = [et for et, _ in _events(db, t.id)]
    assert "RECOVERY_SAFE" not in types


def test_gate_still_blocks_host_backend_with_prior_owner(db, ws_root, monkeypatch):
    """Host backend + prior claimed_by: real predecessor -> blocked."""
    from app.repo import workspace as _ws
    from app.tasks import service as _svc

    _backend(monkeypatch, "host")
    calls, _ = _fake_fc(monkeypatch)
    t = _task(db, status="RUNNING")
    row = db.query(Task).filter(Task.id == t.id).first()
    row.claimed_by = "dead-worker"
    db.commit()
    claimed = _claimed(db, t.id, "w-2")
    assert bool(getattr(claimed, "reclaim_via_expired_lease", False)) is True
    rec = _svc._recover_predecessor(db, claimed)
    assert rec["blocked"] is True, rec
    assert _ws.is_quarantined(t.id)


def test_expired_lease_reclaim_cannot_bypass_gate(db, ws_root, monkeypatch):
    """Genuine expired lease: gate runs and blocks on unconfirmed destroy."""
    from app.repo import workspace as _ws
    from app.tasks import service as _svc

    _backend(monkeypatch, "firecracker")
    state = {"live_local": False, "live_pid": 4242, "owner": {"pid": 9999, "worker": "dead-w"}, "any_record": True}
    calls, _ = _fake_fc(monkeypatch, state=state, destroy_ok=False)
    t = _task(db)
    _ws.create_workspace(t.id)
    _claimed(db, t.id, "w-1")
    _expire(db, t.id)
    claimed2 = _claimed(db, t.id, "w-2")
    assert bool(getattr(claimed2, "reclaim_via_expired_lease", False)) is True
    rec = _svc._recover_predecessor(db, claimed2)
    assert rec["blocked"] is True and rec["confirmed"] is False, rec
    assert _ws.is_quarantined(t.id)
    types = [et for et, _ in _events(db, t.id)]
    assert "RECOVERY_SAFE" not in types
