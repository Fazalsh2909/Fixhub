"""Deterministic Firecracker recovery discovery + destroy confirmation.

Unit fakes only (no KVM claim). These tests prove:
- persisted agent/snapshot orphans are discovered from jail dirs/owner
  records after a worker restart (empty in-memory registry);
- only the reclaimed task's keys are ever targeted;
- destroy() fails closed without positive pid identity, never signals a
  reused pid, is idempotent, and needs real confirmation to release.
"""
import json
import os

import pytest

from app.config import settings as _settings
from app.sandbox import firecracker as fc


@pytest.fixture()
def jail_root(tmp_path, monkeypatch):
    root = tmp_path / "jails"
    (root / "firecracker").mkdir(parents=True)
    monkeypatch.setattr(_settings, "FC_CHROOT_BASE", str(root), raising=False)
    monkeypatch.setattr(fc, "_REG", {})
    monkeypatch.setattr(fc, "_kill_task_procs", lambda jail_id: None)
    monkeypatch.setattr(fc, "_net_destroy_noop", None, raising=False)
    import app.sandbox.net as _net

    monkeypatch.setattr(_net, "destroy_isolation", lambda tid: None)
    monkeypatch.setattr(fc, "_jailer_pattern_alive", lambda jail_id: False)
    return str(root)


def _mkdir_jail(root, key, *, parent=None, pid=None, pid_start="", api=False):
    jail = os.path.join(root, "firecracker", f"task-{key}")
    chroot = os.path.join(jail, "root")
    os.makedirs(chroot, exist_ok=True)
    if pid is not None:
        with open(os.path.join(chroot, f"{fc.exec_name()}.pid"), "w") as fh:
            fh.write(str(pid))
    if api:
        open(os.path.join(chroot, "api.socket"), "w").close()
    if parent is not None:
        owner = {
            "task_id": int(key),
            "host": fc._local_host(),
            "worker": "dead-w",
            "pid": 999999,
            "pid_start": "1",
            "parent_task_id": int(parent),
            "heartbeat": 0,
        }
        if pid is not None:
            owner["firecracker_pid"] = int(pid)
            owner["firecracker_pid_start"] = pid_start
        with open(os.path.join(jail, "owner.json"), "w") as fh:
            json.dump(owner, fh)
    return jail


def test_discover_agent_only_orphan(jail_root):
    """Canonical absent, agent VM present: discovered from disk alone."""
    tid = 71001
    agent_key = fc.agent_slot_base() + 71
    _mkdir_jail(jail_root, agent_key, parent=tid, pid=424242)
    state = fc.vm_state_for_task(tid)
    assert agent_key in state["vm_keys"], state
    assert state["any_record"] is True
    rec = [r for r in state["vms"] if r["key"] == agent_key][0]
    assert rec["parent_task_id"] == tid
    assert rec["pid"] == 424242


def test_discover_snapshot_only_orphan(jail_root):
    """Snapshot-only orphan (canonical + agents absent)."""
    tid = 71002
    snap_key = fc.snapshot_slot_base() + tid
    _mkdir_jail(jail_root, snap_key, parent=tid, pid=424243)
    state = fc.vm_state_for_task(tid)
    assert snap_key in state["vm_keys"]
    assert state["any_record"] is True


def test_discover_excludes_other_tasks(jail_root):
    """Another task's agent dir is never included or targeted."""
    tid, other = 71003, 71004
    other_agent = fc.agent_slot_base() + 72
    _mkdir_jail(jail_root, other_agent, parent=other, pid=31337)
    _mkdir_jail(jail_root, tid, parent=tid, pid=31338)
    state = fc.vm_state_for_task(tid)
    assert other_agent not in state["vm_keys"], state
    assert tid in state["vm_keys"]


def test_destroy_missing_pid_file_unconfirmed(jail_root, monkeypatch):
    """Jail tree exists, pid file missing: destroy must NOT confirm."""
    tid = 71005
    jail = _mkdir_jail(jail_root, tid, parent=tid)  # no pid anywhere
    assert fc.destroy(tid) is False
    # Jail removal alone is not proof; a retry after removal with no
    # record left confirms (idempotent completion).
    assert not os.path.isdir(jail)
    assert fc.destroy(tid) is True


def test_destroy_dead_recorded_pid_confirms(jail_root, monkeypatch):
    """Recorded firecracker pid that is dead: destroy confirms, idempotent."""
    tid = 71006
    _mkdir_jail(jail_root, tid, parent=tid, pid=4194303)  # > pid_max-ish/dead
    monkeypatch.setattr(fc, "_pid_alive", lambda pid, s="": False)
    assert fc.destroy(tid) is True
    assert fc.destroy(tid) is True


def test_destroy_alive_pid_unconfirmed(jail_root, monkeypatch):
    """Firecracker pid still alive after kill attempt: unconfirmed."""
    tid = 71007
    _mkdir_jail(jail_root, tid, parent=tid, pid=424244)
    monkeypatch.setattr(fc, "_pid_alive", lambda pid, s="": True)
    monkeypatch.setattr(fc, "_kill_pid", lambda pid: None)
    assert fc.destroy(tid) is False


def test_destroy_reused_pid_not_signalled(jail_root, monkeypatch):
    """Stale pid + starttime mismatch: never signalled, treated as gone."""
    tid = 71008
    killed = []
    _mkdir_jail(jail_root, tid, parent=tid, pid=424245, pid_start="STALE-START")
    monkeypatch.setattr(fc, "_kill_pid", lambda pid: killed.append(pid))
    monkeypatch.setattr(fc, "_pid_start", lambda pid: "DIFFERENT-START")
    monkeypatch.setattr(fc, "_pid_alive", lambda pid, s="": False)
    assert fc.destroy(tid) is True
    assert 424245 not in killed


def test_destroy_no_record_anywhere_confirms(jail_root):
    """Nothing ever existed for this key: idempotent True."""
    assert fc.destroy(71009) is True
    assert fc.destroy(71009) is True


def test_release_blocked_by_live_jailer_pattern(jail_root, monkeypatch):
    """Jailer pattern alive (still booting): quarantine must not release."""
    tid = 71010
    _mkdir_jail(jail_root, tid, parent=tid, pid=424246)
    monkeypatch.setattr(fc, "_jailer_pattern_alive", lambda jail_id: True)
    assert fc.release_quarantine_after_destroy(tid) is False


def test_partial_cleanup_retry(jail_root, monkeypatch):
    """Repeated recovery after partial cleanup converges, never regresses."""
    tid = 71011
    agent_key = fc.agent_slot_base() + 73
    _mkdir_jail(jail_root, agent_key, parent=tid, pid=424247)
    monkeypatch.setattr(fc, "_pid_alive", lambda pid, s="": False)
    first = fc.destroy_agent_vms(tid)
    assert first >= 1
    # Second pass: snapshot key had no record -> destroy confirms True
    # idempotently, agent key already gone -> still counts clean.
    second = fc.destroy_agent_vms(tid)
    assert second >= 1
    assert fc.vm_state_for_task(tid)["vm_keys"] == []
