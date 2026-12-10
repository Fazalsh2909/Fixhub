#!/usr/bin/env bash
# Staging smoke test for execute_code through the REAL Firecracker guest.
#
# CI runners have no KVM (tests/test_sandbox_firecracker.py needs
# FIXHUB_FIRECRACKER_TEST=1 on a Linux/KVM host), so execute_code's guest
# path (printf | python3 - inside the VM, via exec_shell) is proven here
# on any KVM host -- staging or a developer machine with /dev/kvm.
#
# Prerequisites: Linux host, /dev/kvm, firecracker + jailer binaries and
# verified kernel/rootfs images (see app/sandbox/images.py), requested task
# id free (default 99001), BATCHED_EXECUTION_ENABLED=1.
#
# Run from backend/:
#   BATCHED_EXECUTION_ENABLED=1 bash tests/benchmark/firecracker-smoke.sh
#
# Cases (each bounded, deterministic assertions):
#   1. Normal batched Python execution.
#   2. Normal batched Bash execution.
#   3. Non-zero exit code reported as non-zero.
#   4. Execution timeout kills the script (timed_out, exit null).
#   5. Cancellation during a blocking command returns promptly.
#   6. The command's process tree is terminated (background writer dead).
#   7. A delayed background process cannot modify the workspace after cancel.
#   8. Guest transport failure -> cancelled_uncertain (never clean cancel).
#   9. Workspace quarantine/destruction after uncertain termination.
#  10. A subsequent task cannot reuse (provision/exec) an unsafe workspace.
#
# Exit code 0 means every case passed. Any failure is loud (FAIL + exit 1).
set -u

cd "$(dirname "$0")/../.." || exit 1
if [ ! -r /dev/kvm ]; then
  echo "FAIL: /dev/kvm is not available on this host; this smoke test needs a real KVM-capable Linux host" >&2
  exit 1
fi
export BATCHED_EXECUTION_ENABLED="${BATCHED_EXECUTION_ENABLED:-1}"
TASK_ID="${FIXHUB_SMOKE_TASK_ID:-99001}"

python3 - <<PY
import os, shutil, sys, tempfile, threading, time

task_id = int(os.environ.get("FIXHUB_SMOKE_TASK_ID", "99001"))
ws_root = tempfile.mkdtemp(prefix=f"task-{task_id}-smoke-")
ws = os.path.join(ws_root, f"task-{task_id}")
os.makedirs(ws)
open(os.path.join(ws, "app.py"), "w").write("print('guest')\\n")

from app.agent import tools as _t
from app.config import settings as _settings
from app.sandbox import firecracker as _fc
from app.repo import workspace as _ws

_settings.BATCHED_EXECUTION_ENABLED = 1
_settings.SANDBOX_BACKEND = "firecracker"
_settings.WORKSPACE_ROOT = ws_root

fails = []

def check(name, ok, detail=""):
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else f": {detail[:400]}"))
    if not ok:
        fails.append(name + f": {detail[:200]}")

def _raises(mod_ws, tid):
    try:
        mod_ws.create_workspace(tid)
        return False
    except Exception:
        return True

try:
    _fc.provision(task_id, ws)

    # 1. Normal batched Python execution.
    out = _t.execute_code(ws, "python", "print('fc-ok')\\nopen('fc_made.txt','w').write('made\\\\n')\\n")
    check("1 python", "exit_code: 0" in out and "fc-ok" in out, out)
    made = os.path.join(ws, "fc_made.txt")
    # Guest writes reach the host workspace at the tools sync points.
    try:
        _fc.sync_guest_to_host(task_id=task_id, workspace=ws)
    except Exception:
        pass
    check("1 python write landed", os.path.exists(made) and open(made).read() == "made\\n", "fc_made.txt")

    # 2. Normal batched Bash execution.
    out = _t.execute_code(ws, "bash", "echo from-guest-bash")
    check("2 bash", "exit_code: 0" in out and "from-guest-bash" in out, out)

    # 3. Non-zero exit code is reported as non-zero.
    out = _t.execute_code(ws, "bash", "echo oops; exit 4")
    check("3 nonzero exit", "exit_code: 4" in out, out)

    # 4. Execution timeout kills the script.
    out = _t.execute_code(ws, "bash", "sleep 30", timeout_seconds=2)
    check("4 timeout", "timed_out: true" in out and "cancelled: false" in out, out)

    # 5+6+7. Cancellation during a blocking command; the whole process tree
    # dies (delayed background writer must never land).
    cancel_flag = threading.Event()
    timer = threading.Timer(1.0, cancel_flag.set)
    script = "(sleep 4; echo late > late.txt) & sleep 30"
    timer.start()
    try:
        t0 = time.monotonic()
        out = _t.execute_code(ws, "bash", script, timeout_seconds=30, is_cancelled=cancel_flag.is_set)
        elapsed = time.monotonic() - t0
    finally:
        timer.cancel()
    check("5 cancel prompt", elapsed < 15 and "cancelled: true" in out, f"{elapsed:.1f}s {out[:200]}")
    time.sleep(5)  # past the background writer's delay
    try:
        _fc.sync_guest_to_host(task_id=task_id, workspace=ws)
    except Exception:
        pass
    check("6+7 tree killed, no late write", not os.path.exists(os.path.join(ws, "late.txt")), "late.txt exists")

    # 8+9+10. Transport failure: run a blocking command, then kill the VM
    # underneath it (destroy) so the exec call's transport dies. The result
    # must be cancellation-UNCERTAIN (never a clean cancel), the workspace
    # quarantined, and reuse refused until destruction is confirmed.
    vm_key_before = task_id
    result_box = {}
    def _run_blocking():
        result_box["out"] = _t.execute_code(ws, "bash", "sleep 30", timeout_seconds=30)
    th = threading.Thread(target=_run_blocking, daemon=True)
    th.start()
    time.sleep(3)  # let the guest start the sleep
    _fc.destroy(vm_key_before)  # transport now dies mid-exec
    th.join(timeout=45)
    out8 = result_box.get("out", "")
    check("8 transport failure is uncertain", "cancelled_uncertain: true" in out8 and "cancelled: false" in out8, out8[:300])
    check("9 workspace quarantined", _ws.is_quarantined(task_id), "no marker")
    check("10 reuse refused (create)", _raises(_ws, task_id), "create_workspace allowed")
    try:
        _fc.provision(task_id, ws)
        check("10 reuse refused (provision)", False, "provision allowed on quarantined workspace")
    except Exception as exc:
        check("10 reuse refused (provision)", "quarantin" in str(exc), str(exc)[:200])
finally:
    try:
        _fc.destroy(task_id)
    except Exception:
        pass
    # Release only after confirmed destruction (the smoke VM is dead here).
    try:
        if _ws.is_quarantined(task_id):
            _fc.release_quarantine_after_destroy(task_id)
    except Exception:
        pass
    shutil.rmtree(ws_root, ignore_errors=True)

if fails:
    for f in fails:
        print("FAIL:", f)
    sys.exit(1)
print("SMOKE OK: all 10 Firecracker guest cases passed")
PY
