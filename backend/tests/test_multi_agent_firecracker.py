"""Multi-agent on the Firecracker backend: VM identity, leasing and sync-back.

Real microVMs need Linux + KVM, so this module tests the parts that decide
*which* prison a workspace gets, which lease protects it, and that an agent's
guest edits are transferred before a patch is extracted. The real-VM suite
(tests/test_sandbox_firecracker.py) stays the authority on jailer, netns,
cgroup and vsock behaviour and is skipped without FIXHUB_FIRECRACKER_TEST=1.
"""

from __future__ import annotations

import json
import os
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.agents import context as agent_context
from app.agents import runtime as agent_runtime
from app.config import settings
from app.db.models import AgentAssignment, Task
from app.sandbox import firecracker as fc


def _git(path, *args):
    result = subprocess.run(
        ["git", *args], cwd=str(path), capture_output=True, text=True, timeout=60
    )
    assert result.returncode == 0, (args, result.stderr[-400:])
    return result


def test_each_agent_workspace_gets_its_own_vm_identity(tmp_path):
    task_dir = tmp_path / "task-12"
    run_one = task_dir / "run-101"
    run_two = task_dir / "run-102"
    snapshot = task_dir / "snapshot"

    canonical = fc.vm_id_fields(str(task_dir))
    first = fc.vm_id_fields(str(run_one))
    second = fc.vm_id_fields(str(run_two))
    shared = fc.vm_id_fields(str(snapshot))

    assert canonical == (12, 12)
    assert first == (fc.agent_slot_base() + 101, 12)
    assert second == (fc.agent_slot_base() + 102, 12)
    assert shared == (fc.snapshot_slot_base() + 12, 12)
    # Every workspace the orchestrator creates maps to a distinct prison.
    assert len({canonical[0], first[0], second[0], shared[0]}) == 4


def test_agent_vm_ids_are_outside_the_real_task_range(tmp_path):
    base = fc.agent_slot_base()

    assert base > 1_000_000, "agent slots must not collide with task ids"
    assert fc.snapshot_slot_base() > base + 1
    assert fc.snapshot_slot_base() + 1_000_000 <= fc._MAX_VM_ID
    # Addressable by fixhub-netd (which validates 1..2**31-1).
    for workspace in ("task-7", "task-7/run-1", "task-7/snapshot"):
        vm_id = fc.vm_id_fields(str(tmp_path / workspace))[0]
        assert 0 < vm_id <= fc._MAX_VM_ID


def test_cid_bands_keep_the_three_vm_kinds_apart(tmp_path):
    task_dir = tmp_path / "task-12"
    canonical = fc.vm_id_fields(str(task_dir))[0]
    agent = fc.vm_id_fields(str(task_dir / "run-12"))[0]
    snapshot = fc.vm_id_fields(str(task_dir / "snapshot"))[0]

    cids = {fc._cid_for(canonical), fc._cid_for(agent), fc._cid_for(snapshot)}
    assert len(cids) == 3, "task, agent and snapshot VMs must not share a CID"
    assert all(0 < cid < fc._CID_MAX for cid in cids)
    # Deterministic: the configured CID and the dialled CID are the same value.
    assert fc._cid_for(agent) == fc._cid_for(agent)


@pytest.mark.parametrize(
    "workspace",
    ["", ".", "task-abc", "task-0", "other/run-1", "task-5/not-a-run", "run-9"],
)
def test_an_unknown_workspace_is_refused(workspace, tmp_path):
    assert fc.vm_id_fields(str(tmp_path / workspace)) is None
    assert fc._task_id_from_workspace(str(tmp_path / workspace)) is None


def test_agent_vm_lease_resolves_to_its_parent_task(db, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "FC_CHROOT_BASE", str(tmp_path / "jails"))
    task = Task(
        repository="acme/calc",
        trigger_type="issue",
        issue_number=1,
        issue_title="t",
        issue_body="b",
        status="RUNNING",
        lease_expires_at=datetime.now(timezone.utc) + timedelta(minutes=10),
    )
    db.add(task)
    db.commit()
    db.refresh(task)

    slot = fc.agent_slot_base() + 4242
    fc._write_owner(slot, worker="test", parent_task_id=task.id)

    assert fc.parent_task_id_for(slot) == task.id
    # The lease that protects the agent VM is the task's lease, so the reaper
    # can never reclaim a live agent's microVM as an orphan.
    assert fc._db_lease_live(slot) is True

    task.lease_expires_at = datetime.now(timezone.utc) - timedelta(minutes=1)
    db.commit()
    assert fc._db_lease_live(slot) is False

    # Without an owner record the lease is unknown, which the reaper treats
    # conservatively (it requires a dead pid and a very stale heartbeat).
    assert fc._db_lease_live(fc.agent_slot_base() + 999999) is None


def test_task_cleanup_destroys_snapshot_and_agent_vms(monkeypatch):
    destroyed: list[int] = []
    monkeypatch.setattr(fc, "destroy", lambda vm_id: destroyed.append(int(vm_id)))
    monkeypatch.setattr(fc, "_REG", {fc.agent_slot_base() + 1: object()})
    monkeypatch.setattr(
        fc, "parent_task_id_for", lambda vm_id: 77 if vm_id % 2 == 1 else 78
    )

    destroyed_by_cleanup = fc.destroy_agent_vms(77)

    assert destroyed_by_cleanup == 2
    assert set(destroyed) == {fc.snapshot_slot_base() + 77, fc.agent_slot_base() + 1}


def test_preflight_refuses_a_host_without_kvm(monkeypatch):
    # Simulate the missing device: the real CI host may have /dev/kvm, and on
    # such a host the artifact check would answer first with a different reason.
    real_exists = os.path.exists
    monkeypatch.setattr(
        os.path, "exists", lambda p: False if p == "/dev/kvm" else real_exists(p)
    )

    ready, why = fc.agent_vm_preflight()

    assert ready is False
    assert why, "a refusal must explain itself"
    assert ("KVM" in why) or ("/dev/kvm" in why), why


def test_modifying_agent_syncs_the_guest_tree_before_extracting_the_patch(
    db, tmp_path, monkeypatch
):
    """A microVM keeps the edits; the patch is computed from the host copy."""
    import app.agent.loop as agent_loop
    import app.sandbox.backend as backend_mod

    monkeypatch.setattr(settings, "WORKSPACE_ROOT", str(tmp_path / "workspaces"))
    monkeypatch.setattr(settings, "ARTIFACT_ROOT", str(tmp_path / "artifacts"))

    canonical = tmp_path / "workspaces" / "task-91"
    canonical.mkdir(parents=True)
    _git(canonical, "init", "-q")
    _git(canonical, "config", "user.email", "test@example.com")
    _git(canonical, "config", "user.name", "test")
    (canonical / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    _git(canonical, "add", "-A")
    _git(canonical, "commit", "-q", "-m", "init")

    task = Task(
        repository="acme/calc",
        trigger_type="issue",
        issue_number=1,
        issue_title="add subtracts",
        issue_body="add(2, 3) returns -1",
        status="RUNNING",
    )
    db.add(task)
    db.commit()
    db.refresh(task)
    row = AgentAssignment(
        task_id=task.id,
        agent_type="issue_fixer",
        objective="fix the reported subtraction bug in add()",
        scope_json=json.dumps(
            {"allowed_paths": ["**"], "forbidden_paths": [".git/**"], "forbidden_actions": []}
        ),
        acceptance_json=json.dumps(["the bug is fixed"]),
        status="PENDING",
        dedupe_key="k-1",
    )
    db.add(row)
    db.commit()
    db.refresh(row)

    calls: list[str] = []

    class FakeBackend:
        name = "firecracker"

        def sync_to_host(self, workspace):
            calls.append("sync")
            (Path(workspace) / "guest_only.py").write_text("X = 1\n", encoding="utf-8")
            return {"ok": True, "files": 1}

        def destroy(self, workspace):
            calls.append("destroy")

    monkeypatch.setattr(backend_mod, "active_backend_name", lambda: "firecracker")
    monkeypatch.setattr(backend_mod, "get_backend", lambda name=None: FakeBackend())

    def fake_run_agent(**kwargs):
        # The model "ran" and changed nothing on the host copy: every edit lives
        # in the (simulated) guest, so only the sync can produce the patch.
        return SimpleNamespace(
            finished=True,
            summary="{}",
            tool_calls=0,
            cancelled=False,
            lease_lost=False,
            usage_limited=False,
        )

    monkeypatch.setattr(agent_loop, "run_agent", fake_run_agent)

    outcome = agent_runtime.run_assignment(
        db,
        task=task,
        assignment_row=row,
        knowledge=agent_context.TaskKnowledge(task_id=task.id, repository="acme/calc"),
        canonical=str(canonical),
    )

    assert "sync" in calls and "destroy" in calls
    assert calls.index("sync") < calls.index("destroy"), calls
    assert "guest_only.py" in outcome.patch_files, outcome.patch_files
    assert outcome.status in ("COMPLETED", "PARTIAL"), outcome.error
    assert not Path(outcome.workspace).exists(), "the agent copy was not cleaned up"


def test_a_failed_guest_sync_never_produces_an_empty_patch(
    db, tmp_path, monkeypatch
):
    import app.agent.loop as agent_loop
    import app.sandbox.backend as backend_mod

    monkeypatch.setattr(settings, "WORKSPACE_ROOT", str(tmp_path / "workspaces"))
    monkeypatch.setattr(settings, "ARTIFACT_ROOT", str(tmp_path / "artifacts"))

    canonical = tmp_path / "workspaces" / "task-92"
    canonical.mkdir(parents=True)
    _git(canonical, "init", "-q")
    _git(canonical, "config", "user.email", "test@example.com")
    _git(canonical, "config", "user.name", "test")
    (canonical / "calc.py").write_text("VALUE = 1\n", encoding="utf-8")
    _git(canonical, "add", "-A")
    _git(canonical, "commit", "-q", "-m", "init")

    task = Task(
        repository="acme/calc",
        trigger_type="issue",
        issue_number=2,
        issue_title="t",
        issue_body="b",
        status="RUNNING",
    )
    db.add(task)
    db.commit()
    db.refresh(task)
    row = AgentAssignment(
        task_id=task.id,
        agent_type="issue_fixer",
        objective="fix the reported value bug in calc",
        scope_json=json.dumps(
            {"allowed_paths": ["**"], "forbidden_paths": [], "forbidden_actions": []}
        ),
        acceptance_json=json.dumps(["fixed"]),
        status="PENDING",
        dedupe_key="k-2",
    )
    db.add(row)
    db.commit()
    db.refresh(row)

    class BrokenBackend:
        name = "firecracker"

        def sync_to_host(self, workspace):
            raise RuntimeError("transfer failed")

        def destroy(self, workspace):
            return None

    monkeypatch.setattr(backend_mod, "active_backend_name", lambda: "firecracker")
    monkeypatch.setattr(backend_mod, "get_backend", lambda name=None: BrokenBackend())
    monkeypatch.setattr(
        agent_loop,
        "run_agent",
        lambda **kwargs: SimpleNamespace(
            finished=True,
            summary="{}",
            tool_calls=0,
            cancelled=False,
            lease_lost=False,
            usage_limited=False,
        ),
    )

    outcome = agent_runtime.run_assignment(
        db,
        task=task,
        assignment_row=row,
        knowledge=agent_context.TaskKnowledge(task_id=task.id, repository="acme/calc"),
        canonical=str(canonical),
    )

    assert outcome.patch_files == []
    assert "guest result sync failed" in outcome.error
    assert outcome.status == "FAILED"
