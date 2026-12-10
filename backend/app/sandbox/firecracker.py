"""Phase 5: Firecracker microVM backend via jailer + vsock exec.

Security contract (never relax):
- Provision requires Linux + /dev/kvm + firecracker/jailer binaries + verified
  kernel/rootfs + enforceable net isolation. ANY missing piece raises
  SandboxBlockedError and the task goes BLOCKED — NEVER host fallback.
- Secrets never cross vsock: no API takes tokens/keys/URLs-with-credentials.
  Repo transfer uses guest_agent.make_tokenless_tree() semantics (per-file
  writes with .git/config stripped).
- LLM calls stay on the host (thread-local BYOK). GitHub push/PR stays on the
  host (service._publish_task). The guest holds a tokenless checkout only.
- Each task gets its own jail dir, API socket (0700, per-VM uid), netns/TAP,
  overlay copy, and vsock CID. Shared state across tasks is forbidden.
- destroy() is idempotent and best-effort; provision failure cleans up
  partial resources before raising.

Jail layout (official Firecracker jailer layout — see docs/jailer.md):
  <FC_CHROOT_BASE>/firecracker/task-<id>/root/   <- <chroot_dir>
    firecracker          (binary copy made by the jailer)
    firecracker.pid      (child PID, written by the jailer in ALL modes)
    api.socket           (explicit `--api-sock /api.socket` after `--`)
    vmlinux              (staged by us, hardlink-or-copy)
    overlay.ext4         (per-task writable copy of the immutable base)
The host talks to <chroot_dir>/api.socket. Drive/kernel API paths are
jail-relative (`./vmlinux`, `./overlay.ext4`) because Firecracker runs
chrooted at <chroot_dir>.

Transport: Firecracker REST over the jailed API unix socket (manual HTTP over
AF_UNIX — no new dependencies); guest AF_VSOCK is reached through Firecracker's AF_UNIX bridge
(see guest_agent.VsockClient).

Windows/laptop behavior: every entry raises SandboxBlockedError with a clear
message (no KVM on Windows by design). Real-VM tests gate on this.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shutil
import socket
import stat as _stat
import subprocess
import tempfile as _tempfile
import threading
import time
import uuid

from app.sandbox import guest_agent as _guest
from app.sandbox import images as _images
from app.sandbox import manifest as _manifest
from app.sandbox import net as _net
from app.sandbox import sandbox as _host

# In-memory VM registry: task_id -> _VM. Guarded by _REG_LOCK.
_REG: dict[int, "_VM"] = {}
_REG_LOCK = threading.Lock()

# Fixed vsock port for the guest exec agent (per-VM CID differs, port shared).
_GUEST_AGENT_PORT = 5000
# Base CID for task VMs (CID 2 is host-reserved; 0/1/max are special).
_CID_BASE = 100
_CID_MOD = 50000
_CID_MAX = (1 << 32) - 1

# --- Per-agent VM identity (multi-agent) -----------------------------------
# Multi-agent work gives every modifying agent its own disposable workspace
# copy and every read-only agent one shared snapshot. Each of those gets its
# own microVM: the prison (jail id, netns/TAP, overlay, cgroup, vsock CID,
# owner file) is still derived from a single integer by the code below, only
# the KEY is finer-grained than "the task". The integer is allocated from a
# reserved range so it can never collide with a real task id.
_DEFAULT_AGENT_VM_ID_BASE = 100_000_000
_AGENT_RUN_SPAN = 1_000_000_000  # run ids 1..999_999_999
# fixhub-netd refuses task ids outside 1..2**31-1, and it derives interface
# names and addresses from the id, so every VM key must stay in that range.
_MAX_VM_ID = (1 << 31) - 1
_TASK_DIR_RE = re.compile(r"^task-(\d+)$")
_RUN_DIR_RE = re.compile(r"^run-(\d+)$")
_SNAPSHOT_DIR = "snapshot"

# CID bands: canonical task VMs keep the historical formula
# (`_CID_BASE + id % _CID_MOD`) untouched; agent copies and the shared snapshot
# live in separate, non-overlapping ranges above it, so the three VM kinds can
# never be handed the same CID by construction (the live-CID check in
# provision() still guards collisions within a band).
_CID_AGENT_BASE = 100_000
_CID_SNAPSHOT_BASE = 200_000


def _delegated() -> bool:
    """True when jail/network ops must go through fixhub-netd (see netd_client).

    Same activation rule as the network path: explicit FC_NETD_SOCKET config
    + non-root process. Keeps provision/destroy on the direct path for laptop
    dev, pytest, and manual root runs.
    """
    try:
        from app.sandbox import netd_client as _netd

        return _netd.delegation_active()
    except Exception:
        return False


def _local_host() -> str:
    try:
        import socket as _socket

        return _socket.gethostname()
    except Exception:
        return "unknown-host"


def _owner_stale_s() -> int:
    """Heartbeat age past which an owner is considered stale (seconds).

    Must exceed a healthy worker's longest quiet stretch between guest
    execs; the DB lease check below remains the safety net, so a stale
    heartbeat alone never reaps a live-leased task.
    """
    try:
        return int(_cfg("FC_OWNER_STALE_S", 900) or 900)
    except (TypeError, ValueError):
        return 900


def _pid_start(pid: int) -> str:
    """Owner-process start identity (Linux /proc starttime) against pid reuse."""
    try:
        with open(f"/proc/{int(pid)}/stat", "r", encoding="utf-8") as fh:
            parts = fh.read().rsplit(")", 1)[1].split()
            return parts[19]  # starttime (22nd field)
    except (OSError, IndexError, ValueError):
        return ""


def _pid_alive(pid: int | None, pid_start: str = "") -> bool:
    try:
        pid = int(pid)  # type: ignore[assignment]
    except (TypeError, ValueError, OverflowError):
        return False
    if pid <= 0 or pid >= 2**22:
        # Outside any real PID range (Linux pid_max default 2**22, Windows
        # PIDs are small): treat as dead WITHOUT probing the OS. Probing
        # absurd PIDs is both meaningless and, on some hosts, observable.
        return False
    try:
        os.kill(pid, 0)
    except (OSError, ValueError, OverflowError):
        return False
    if pid_start and os.path.exists(f"/proc/{pid}"):
        try:
            return _pid_start(pid) == pid_start
        except Exception:
            return False
    return True


def _jail_root_dir() -> str:
    base = str(_cfg("FC_CHROOT_BASE", "/srv/firecracker/jails"))
    return os.path.join(base, "firecracker")


def _jailer_pattern_alive(jail_id: str) -> bool | None:
    """True/False when /proc is scannable, else None (cannot prove).

    The jailer is spawned with `--id <jail-id>` and supervises Firecracker,
    so its cmdline is positive evidence a VM for this jail may exist even
    when the firecracker.pid file was never written (crash between jailer
    spawn and pid registration).
    """
    try:
        names = os.listdir("/proc")
    except OSError:
        return None
    want = str(jail_id)
    for name in names:
        if not name.isdigit():
            continue
        try:
            with open(os.path.join("/proc", name, "cmdline"), "rb") as fh:
                raw = fh.read()
        except OSError:
            continue
        parts = [p.decode("utf-8", "replace") for p in raw.split(b"\x00") if p]
        for i, tok in enumerate(parts):
            if tok == "--id" and i + 1 < len(parts) and parts[i + 1] == want:
                return True
    return False


def owner_process_live(owner: dict | None) -> bool | None:
    """Predecessor-owner liveness with pid-reuse identity.

    True: the recorded process (pid + starttime) is alive on THIS host.
    False: no pid recorded, pid absent, or the pid was reused
        (starttime mismatch proves the recorded process gone).
    None: cannot establish safely -- foreign host, or a live pid with no
        recorded starttime (original vs reuse indistinguishable). Callers
        must fail closed on None.
    """
    if not owner:
        return False
    try:
        pid = int(owner.get("pid", 0) or 0)
    except (TypeError, ValueError):
        return None
    host = str(owner.get("host", "") or "")
    if host and host != _local_host():
        return None
    if pid <= 0:
        return False
    # NOTE: pid == os.getpid() is NOT exempted. In recovery, the reclaiming
    # worker is a different process from the recorded predecessor, so a
    # matching own pid+start means the predecessor is genuinely alive
    # (the deterministic race). Self-reclaim inside one worker process
    # never reaches this gate (fresh claims skip it), and provision()'s
    # reuse path checks _REG before consulting owner liveness.
    pid_start = str(owner.get("pid_start", "") or "")
    if pid_start:
        return bool(_pid_alive(pid, pid_start))
    if _pid_alive(pid):
        return None
    return False


def _record_fc_identity(task_id: int, pid: int | None) -> None:
    """Persist firecracker pid + starttime in the owner record (best-effort).

    destroy() confirms destruction against this positive identity, so a
    reused pid is never signalled -- and its mere existence is never
    mistaken for the recorded Firecracker process.
    """
    if not pid:
        return
    try:
        owner = _read_owner(int(task_id))
        if owner is None:
            return
        owner["firecracker_pid"] = int(pid)
        owner["firecracker_pid_start"] = _pid_start(int(pid))
        path = _owner_file_for(int(task_id))
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(owner, fh)
        os.replace(tmp, path)
    except (OSError, TypeError, ValueError):
        pass


def _owner_parent_id(owner: dict | None) -> int | None:
    if not owner:
        return None
    try:
        parent = int(owner.get("parent_task_id") or 0)
    except (TypeError, ValueError):
        return None
    return parent if parent > 0 else None


def _owner_file_for(task_id: int) -> str:
    base = str(_cfg("FC_CHROOT_BASE", "/srv/firecracker/jails"))
    return os.path.join(base, "firecracker", jail_id_for(task_id), "owner.json")


def _write_owner(
    task_id: int, *, worker: str = "", parent_task_id: int | None = None
) -> dict:
    """Claim a VM for this process (durable, cross-process visible)."""
    try:
        import getpass as _getpass

        user = _getpass.getuser()
    except Exception:
        user = ""
    owner = {
        "task_id": int(task_id),
        "host": _local_host(),
        "worker": (worker or f"pid-{os.getpid()}")[:64],
        "pid": os.getpid(),
        "pid_start": _pid_start(os.getpid()),
        "user": user,
        # For an agent/snapshot VM the lease that protects it belongs to the
        # task it was created for; the reaper resolves through this field.
        "parent_task_id": int(parent_task_id or task_id),
        "heartbeat": time.time(),
    }
    try:
        path = _owner_file_for(task_id)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(owner, fh)
        os.replace(tmp, path)
    except OSError:
        pass
    return owner


def _read_owner(task_id: int) -> dict | None:
    try:
        with open(_owner_file_for(task_id), "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict) and int(data.get("task_id", -1)) == int(task_id):
            return data
    except (OSError, ValueError, TypeError):
        pass
    return None


def _touch_owner(task_id: int) -> None:
    """Refresh this VM's heartbeat (owner process only, best-effort)."""
    try:
        owner = _read_owner(task_id)
        if owner is None:
            return
        if owner.get("host") != _local_host() or int(owner.get("pid", -1)) != os.getpid():
            return  # not ours: never rewrite a foreign owner's heartbeat
        owner["heartbeat"] = time.time()
        path = _owner_file_for(task_id)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(owner, fh)
        os.replace(tmp, path)
    except (OSError, ValueError, TypeError):
        pass


def _db_lease_live(task_id: int) -> bool | None:
    """True when the task row is RUNNING with an unexpired lease.

    For an agent/snapshot VM the lease belongs to its parent task, resolved
    through the durable owner record: a per-agent VM whose parent is still
    running must never be reaped as an orphan.

    None when the database (or the parent) cannot answer — callers must then
    require stronger local staleness before reaping. Never raises.
    """
    subject = int(task_id)
    if subject >= agent_slot_base():
        parent = parent_task_id_for(subject)
        if parent is None:
            return None  # cannot prove whose lease protects it: unknown
        subject = parent
    try:
        from app.db.database import SessionLocal, utcnow
        from app.db.models import Task as _Task

        db = SessionLocal()
        try:
            row = db.query(_Task).filter(_Task.id == int(subject)).first()
            if row is None or row.status != "RUNNING":
                return False
            lease = getattr(row, "lease_expires_at", None)
            if lease is None:
                return False
            now = utcnow()
            try:
                # SQLite hands back naive datetimes; compare like with like so a
                # live lease is never misread as expired (the reaper would then
                # treat a running task's VM as an orphan).
                if lease.tzinfo is None and now.tzinfo is not None:
                    now = now.replace(tzinfo=None)
                elif lease.tzinfo is not None and now.tzinfo is None:
                    lease = lease.replace(tzinfo=now.tzinfo)
                return bool(lease > now)
            except TypeError:
                return False
        finally:
            db.close()
    except Exception:
        return None


class _VM:
    def __init__(
        self,
        *,
        task_id: int,
        jail_id: str,
        chroot_dir: str,
        api_socket: str,
        cid: int,
        overlay: str,
        firecracker_pid: int | None = None,
        firecracker_pid_start: str = "",
        jailer_proc: "subprocess.Popen | None" = None,
    ):
        self.task_id = int(task_id)
        self.jail_id = jail_id
        self.chroot_dir = chroot_dir
        # Legacy alias: the jail id dir (parent of the chroot root).
        self.jail_dir = os.path.dirname(chroot_dir)
        self.api_socket = api_socket
        self.cid = int(cid)
        self.overlay = overlay
        self.firecracker_pid = firecracker_pid
        # /proc starttime of the firecracker pid at boot: positive identity
        # destroy() confirms against, so a reused pid is never mistaken for
        # (or signalled as) the recorded process.
        self.firecracker_pid_start = str(firecracker_pid_start or "")
        self.jailer_proc = jailer_proc
        self.ready = False
        self.created_mono = time.monotonic()


def _cfg(name: str, default=""):
    try:
        from app.config import settings as _settings

        return getattr(_settings, name, default)
    except Exception:
        return default


def agent_slot_base() -> int:
    """First VM id reserved for agent copies (configurable, validated)."""
    try:
        base = int(_cfg("FC_AGENT_VM_ID_BASE", _DEFAULT_AGENT_VM_ID_BASE))
    except (TypeError, ValueError):
        return _DEFAULT_AGENT_VM_ID_BASE
    if base < 2 or base + _AGENT_RUN_SPAN > _MAX_VM_ID:
        return _DEFAULT_AGENT_VM_ID_BASE
    return base


def snapshot_slot_base() -> int:
    """First VM id reserved for the shared read-only snapshot."""
    return agent_slot_base() + _AGENT_RUN_SPAN


def vm_id_fields(workspace: str) -> tuple[int, int] | None:
    """(vm_id, parent_task_id) for a workspace this backend can host.

    - `.../task-<id>`             -> (id, id)                  canonical tree
    - `.../task-<id>/run-<r>`     -> (agent_base + r, id)      one agent copy
    - `.../task-<id>/snapshot`    -> (snapshot_base + id, id)  shared snapshot

    Anything else returns None: the backend then refuses, as before, instead of
    silently running on a host path.
    """
    path = os.path.abspath(str(workspace or ""))
    parts = [p for p in path.replace("\\", "/").split("/") if p]
    if not parts:
        return None
    match = _TASK_DIR_RE.match(parts[-1])
    if match:
        task_id = int(match.group(1))
        return (task_id, task_id) if task_id > 0 else None
    if len(parts) < 2:
        return None
    parent_match = _TASK_DIR_RE.match(parts[-2])
    if parent_match is None:
        return None
    parent = int(parent_match.group(1))
    if parent <= 0:
        return None
    run_match = _RUN_DIR_RE.match(parts[-1])
    if run_match:
        run_id = int(run_match.group(1))
        vm_id = agent_slot_base() + run_id
        if run_id <= 0 or vm_id > _MAX_VM_ID:
            return None
        return (vm_id, parent)
    if parts[-1] == _SNAPSHOT_DIR:
        vm_id = snapshot_slot_base() + parent
        if vm_id > _MAX_VM_ID:
            return None
        return (vm_id, parent)
    return None


def parent_task_id_for(vm_id: int) -> int | None:
    """The task whose lease protects a VMs key (owner file is authoritative)."""
    owner = _read_owner(int(vm_id)) or {}
    try:
        parent = int(owner.get("parent_task_id") or 0)
    except (TypeError, ValueError):
        return None
    return parent if parent > 0 else None


def _cid_for(task_id: int) -> int:
    """Deterministic guest CID configured into this VM's vsock device.

    Host clients connect to the VM's jailed Firecracker UDS; Firecracker
    internally routes the requested port to this guest CID. Canonical tasks,
    agent copies and snapshots draw from separate bands so the three kinds can
    never collide.
    """
    key = int(task_id)
    if key >= snapshot_slot_base():
        cid = _CID_SNAPSHOT_BASE + (key % _CID_MOD)
    elif key >= agent_slot_base():
        cid = _CID_AGENT_BASE + (key % _CID_MOD)
    else:
        cid = _CID_BASE + (key % _CID_MOD)
    if cid >= _CID_MAX:
        cid = _CID_BASE + (key % _CID_MOD)
    return int(cid)


def jail_id_for(task_id: int) -> str:
    return f"task-{int(task_id)}"


def exec_name() -> str:
    """Basename of the firecracker binary (jailer copies it under this name)."""
    return os.path.basename(_images.firecracker_binary() or "firecracker") or "firecracker"


def chroot_dir_for(task_id: int) -> str:
    """Official jail root: <base>/firecracker/task-<id>/root."""
    base = str(_cfg("FC_CHROOT_BASE", "/srv/firecracker/jails"))
    return os.path.join(base, "firecracker", jail_id_for(task_id), "root")


def api_socket_for(chroot_dir: str) -> str:
    return os.path.join(chroot_dir, "api.socket")


def pid_file_for(chroot_dir: str) -> str:
    # Official: <exec_file_name>.pid in the jail root, all modes.
    return os.path.join(chroot_dir, f"{exec_name()}.pid")


def _api_put(api_socket: str, path: str, payload: dict, timeout_s: int = 10) -> None:
    """PUT JSON to the Firecracker API unix socket. Raises on any failure."""
    body = json.dumps(payload).encode("utf-8")
    req = (
        f"PUT {path} HTTP/1.1\r\n"
        f"Host: localhost\r\n"
        f"Content-Type: application/json\r\n"
        f"Content-Length: {len(body)}\r\n"
        f"Connection: close\r\n\r\n"
    ).encode("utf-8") + body
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.settimeout(timeout_s)
        sock.connect(api_socket)
        sock.sendall(req)
        resp = b""
        expected_total = None
        while True:
            try:
                chunk = sock.recv(65536)
            except socket.timeout:
                preview = resp[:1000].decode("latin1", errors="replace")
                raise RuntimeError(
                    f"FC API timeout on {path}; received {len(resp)} bytes; "
                    f"partial response={preview!r}"
                )
            if not chunk:
                break

            resp += chunk
            if len(resp) > 1024 * 1024:
                raise RuntimeError(f"FC API response too large on {path}")

            # Firecracker can keep the Unix socket open after sending a
            # complete response. Stop at the HTTP message boundary, rather
            # than waiting for EOF.
            if expected_total is None:
                header_end = resp.find(b"\r\n\r\n")
                if header_end >= 0:
                    header_bytes = resp[:header_end]
                    lines = header_bytes.split(b"\r\n")
                    try:
                        status_parts = lines[0].decode("latin1").split()
                        status_code = int(status_parts[1])
                    except (IndexError, ValueError):
                        raise RuntimeError(
                            f"FC API malformed status on {path}: "
                            f"{header_bytes[:500]!r}"
                        )

                    headers = {}
                    for line in lines[1:]:
                        if b":" not in line:
                            continue
                        name, value = line.split(b":", 1)
                        headers[name.decode("latin1").strip().lower()] = (
                            value.decode("latin1").strip()
                        )

                    body_start = header_end + 4
                    if (
                        100 <= status_code < 200
                        or status_code in (204, 304)
                    ):
                        expected_total = body_start
                    elif "content-length" in headers:
                        try:
                            body_length = int(headers["content-length"])
                            if body_length < 0:
                                raise ValueError("negative Content-Length")
                        except ValueError as exc:
                            raise RuntimeError(
                                f"FC API invalid Content-Length on {path}"
                            ) from exc
                        expected_total = body_start + body_length

            if expected_total is not None and len(resp) >= expected_total:
                break
    finally:
        try:
            sock.close()
        except Exception:
            pass
    try:
        status_line = resp.split(b"\r\n", 1)[0].decode("latin1")
        code = int(status_line.split(" ")[1])
    except Exception:
        raise RuntimeError(f"FC API unreadable response on {path}: {resp[:200]!r}")
    if code not in (200, 201, 204):
        raise RuntimeError(f"FC API {path} -> HTTP {code}: {resp[:500]!r}")


def _api_put_action(api_socket: str, action: str) -> None:
    _api_put(api_socket, "/actions", {"action_type": action})


def _read_fc_pid(chroot_dir: str) -> int | None:
    """Read the jailer-written child PID (official firecracker.pid first)."""
    candidates = [pid_file_for(chroot_dir)]
    # Legacy fallbacks (pre-layout-fix RCs wrote beside the jail dir).
    parent = os.path.dirname(chroot_dir)
    candidates += [
        os.path.join(parent, "firecracker.pid"),
        os.path.join(parent, "jailer.pid"),
    ]
    for p in candidates:
        try:
            with open(p, "r", encoding="utf-8") as fh:
                return int(fh.read().strip().split()[0])
        except (OSError, ValueError, IndexError):
            continue
    return None


def _kill_pid(pid: int | None) -> None:
    if not pid:
        return
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                capture_output=True,
                timeout=15,
            )
        else:
            import signal as _signal

            os.kill(pid, _signal.SIGKILL)
    except Exception:
        pass


def _kill_task_procs(jail_id: str) -> None:
    """Kill leftover jailer/firecracker processes for one jail id. Best-effort."""
    try:
        if os.name != "nt":
            subprocess.run(
                ["pkill", "-f", "--", f"--id {jail_id}( |$)"],
                capture_output=True,
                timeout=10,
            )
    except Exception:
        pass


def cgroup_version() -> str:
    """Detect the host cgroup version ('2', '1', or '' when undetectable)."""
    try:
        if os.path.exists("/sys/fs/cgroup/cgroup.controllers"):
            return "2"
        if os.path.isdir("/sys/fs/cgroup/cpu") or os.path.isdir("/sys/fs/cgroup/memory"):
            return "1"
    except Exception:
        pass
    return ""


def jailer_cgroup_args(*, vcpu: int, mem_mib: int, pids_max: int) -> tuple[str, list[str]]:
    """Build jailer --cgroup-version/--cgroup args. Raises when undetectable.

    v2 (Ubuntu 24.04 default): cpu.max ("<quota> <period>"), memory.max
    (bytes), pids.max. v1: cpu.cfs_quota_us/cpu.cfs_period_us (REAL quota —
    cpu.shares is only a scheduling weight and must never be claimed as a
    hard limit), memory.limit_in_bytes, pids.max. Unknown layout fails
    closed (never boot unbounded).
    """
    version = cgroup_version()
    mem_bytes = int(mem_mib) * 1024 * 1024
    if version == "2":
        quota = int(vcpu) * 100000
        return version, [
            "--cgroup", f"cpu.max={quota} 100000",
            "--cgroup", f"memory.max={mem_bytes}",
            "--cgroup", f"pids.max={int(pids_max)}",
        ]
    if version == "1":
        quota = int(vcpu) * 100000
        return version, [
            "--cgroup", f"cpu.cfs_quota_us={quota}",
            "--cgroup", "cpu.cfs_period_us=100000",
            "--cgroup", f"memory.limit_in_bytes={mem_bytes}",
            "--cgroup", f"pids.max={int(pids_max)}",
        ]
    raise RuntimeError("cgroup layout undetectable (need /sys/fs/cgroup); refusing boot")


def vm_max_runtime_s() -> int:
    try:
        return int(_cfg("FC_VM_MAX_RUNTIME_S", 1500) or 1500)
    except (TypeError, ValueError):
        return 1500


# Explicit jailer parent cgroup (upstream default would be the exec-file
# basename, which varies with operator installs). Deterministic placement
# <cgroup-base>/fixhub/<jail-id>/ is what verification asserts.
_CGROUP_PARENT = "fixhub"


def _cgroup_mounts() -> list[tuple[str, str, str]]:
    """Parse /proc/mounts into [(fstype, mountpoint, options)]."""
    mounts: list[tuple[str, str, str]] = []
    try:
        with open("/proc/mounts", "r", encoding="utf-8") as fh:
            for line in fh:
                parts = line.split()
                if len(parts) >= 4 and parts[2] in ("cgroup", "cgroup2"):
                    mounts.append((parts[2], parts[1], parts[3]))
    except OSError:
        pass
    return mounts


def _expected_cgroup_files(*, version: str, vcpu: int, mem_mib: int,
                           pids_max: int) -> dict[str, str]:
    """Controller file -> exact expected content (pure, unit-testable)."""
    mem_bytes = str(int(mem_mib) * 1024 * 1024)
    if version == "2":
        return {
            "cpu.max": f"{int(vcpu) * 100000} 100000",
            "memory.max": mem_bytes,
            "pids.max": str(int(pids_max)),
        }
    return {
        "cpu.cfs_quota_us": str(int(vcpu) * 100000),
        "cpu.cfs_period_us": "100000",
        "memory.limit_in_bytes": mem_bytes,
        "pids.max": str(int(pids_max)),
    }


def _cgroup_base_dir(*, version: str, controller_file: str,
                     mounts: list[tuple[str, str, str]] | None = None) -> str:
    """Locate the cgroup mount holding a controller file (v1 per-controller
    roots, v2 unified hierarchy). Raises RuntimeError when undiscoverable."""
    if mounts is None:
        mounts = _cgroup_mounts()
    for fstype, mount, opts in mounts:
        if version == "2" and fstype == "cgroup2":
            return mount
        if version == "1" and fstype == "cgroup":
            controller = controller_file.split(".")[0]
            opt_list = opts.split(",")
            if controller in opt_list or "all" in opt_list:
                return mount
    raise RuntimeError(
        f"cgroup mount for {controller_file} (v{version}) not discoverable"
    )


def _verify_cgroup_applied(*, jail_id: str, version: str, vcpu: int,
                           mem_mib: int, pids_max: int) -> None:
    """Assert the jailer actually applied the VM's limits (fail closed).

    Reads back the controller files at <base>/fixhub/<jail-id>/ (the
    deterministic placement from --parent-cgroup). A missing file or a
    value mismatch means the limits are NOT enforced -> refuse boot.
    """
    expected = _expected_cgroup_files(
        version=version, vcpu=vcpu, mem_mib=mem_mib, pids_max=pids_max
    )
    for name, want in expected.items():
        try:
            base = _cgroup_base_dir(version=version, controller_file=name)
        except RuntimeError as exc:
            raise RuntimeError(f"cgroup verification failed: {exc}")
        path = os.path.join(base, _CGROUP_PARENT, jail_id, name)
        try:
            with open(path, "r", encoding="utf-8") as fh:
                got = fh.read().strip()
        except OSError as exc:
            raise RuntimeError(f"cgroup file unreadable {path}: {exc}")
        if got != want:
            raise RuntimeError(
                f"cgroup limit not enforced: {path} is {got!r}, want {want!r}"
            )


def _vm_record_for_key(key: int) -> dict:
    """On-disk evidence for ONE vm key. Reads only this key's jail."""
    key = int(key)
    owner = None
    try:
        owner = _read_owner(key)
    except Exception:
        owner = None
    chroot = chroot_dir_for(key)
    jail_dir = os.path.dirname(chroot)
    try:
        has_jail = bool(os.path.isdir(jail_dir) or os.path.isdir(chroot))
    except OSError:
        has_jail = False
    pid = None
    if has_jail:
        try:
            pid = _read_fc_pid(chroot)
        except Exception:
            pid = None
    if not pid and owner:
        try:
            _ofp = int(owner.get("firecracker_pid", 0) or 0)
            if _ofp > 0 and int(owner.get("task_id", -1)) == key:
                pid = _ofp
        except (TypeError, ValueError):
            pass
    stored_start = ""
    if owner:
        try:
            stored_start = str(owner.get("firecracker_pid_start", "") or "")
        except Exception:
            stored_start = ""
    live = False
    if pid:
        try:
            live = bool(_pid_alive(int(pid), stored_start))
        except Exception:
            live = False
    parent = _owner_parent_id(owner)
    if parent is None and key < agent_slot_base():
        parent = key
    try:
        has_api = bool(os.path.exists(api_socket_for(chroot)))
    except OSError:
        has_api = False
    with _REG_LOCK:
        in_registry = key in _REG
    return {
        "key": key,
        "owner": owner,
        "parent_task_id": parent,
        "pid": int(pid) if pid else None,
        "pid_start": stored_start,
        "live": live,
        "has_jail": has_jail,
        "has_api_socket": has_api,
        "in_registry": in_registry,
        "has_record": bool(owner is not None or has_jail or pid or has_api or in_registry),
    }


def _discover_vm_records(task_id: int) -> list[dict]:
    """All VM records owned by ONE task, disk-first (works post-crash).

    Keys: the canonical task key, the derived snapshot key, agent keys
    found in this process's registry for the task, and agent/snapshot
    keys found by scanning persisted jail dirs whose owner record names
    this task as parent (authoritative -- a directory number alone never
    proves ownership of an agent key). Another task's keys are excluded
    even when their dirs sit in the same jail root.
    """
    tid = int(task_id)
    snapshot_key = snapshot_slot_base() + tid
    keys: set[int] = {tid, snapshot_key}
    with _REG_LOCK:
        reg_keys = list(_REG)
    for key in reg_keys:
        key = int(key)
        if key == tid:
            keys.add(key)
        elif key >= agent_slot_base():
            try:
                if parent_task_id_for(key) == tid:
                    keys.add(key)
            except Exception:
                continue
    base = str(_cfg("FC_CHROOT_BASE", "/srv/firecracker/jails"))
    for parent_dir in (_jail_root_dir(), base):
        try:
            names = os.listdir(parent_dir)
        except OSError:
            continue
        for name in names:
            match = _TASK_DIR_RE.match(name)
            if not match:
                continue
            key = int(match.group(1))
            if key in keys:
                continue
            try:
                owner = _read_owner(key)
            except Exception:
                owner = None
            if owner is not None and _owner_parent_id(owner) == tid:
                keys.add(key)
    records: list[dict] = []
    for key in sorted(keys):
        rec = _vm_record_for_key(key)
        if (
            key >= agent_slot_base()
            and key != snapshot_key
            and rec.get("parent_task_id") != tid
            and not rec.get("in_registry")
        ):
            continue  # not provably this task's: never include, never touch
        records.append(rec)
    return records


def vm_state_for_task(task_id: int) -> dict:
    """Worker-crash recovery probe: what VM state exists for ONE task.

    Disk-first (persisted jail dirs + owner records) plus this process's
    registry, so agent/snapshot orphans are found after the owning worker
    died. Returns the historical keys {"live_local", "live_pid", "owner",
    "any_record"} plus {"vms": per-key records, "vm_keys", "live_pids",
    "owner_live", "owner_uncertain"}. `live_pid` is a firecracker pid
    alive right now (canonical preferred). Evidence only -- callers decide.
    """
    tid = int(task_id)
    try:
        records = _discover_vm_records(tid)
    except Exception:
        records = [_vm_record_for_key(tid)]
    live_local = any(bool(r.get("in_registry")) for r in records)
    live_pids = [int(r["pid"]) for r in records if r.get("live") and r.get("pid")]
    live_pid = None
    for rec in records:
        if rec.get("key") == tid and rec.get("live") and rec.get("pid"):
            live_pid = int(rec["pid"])
            break
    if live_pid is None and live_pids:
        live_pid = live_pids[0]
    owner = None
    for rec in records:
        if rec.get("key") == tid:
            owner = rec.get("owner")
            break
    owner_live = False
    owner_uncertain = False
    for rec in records:
        rec_owner = rec.get("owner")
        if not rec_owner:
            continue
        try:
            verdict = owner_process_live(rec_owner)
        except Exception:
            verdict = None
        if verdict is True:
            owner_live = True
        elif verdict is None:
            owner_uncertain = True
    return {
        "live_local": live_local,
        "live_pid": live_pid,
        "owner": owner,
        "any_record": any(bool(r.get("has_record")) for r in records),
        "vms": records,
        "vm_keys": [int(r["key"]) for r in records if r.get("has_record")],
        "live_pids": live_pids,
        "owner_live": owner_live,
        "owner_uncertain": owner_uncertain,
    }




def provision(task_id: int, workspace: str, *, owner_worker: str = "") -> _VM:
    """Boot (or reuse) the task's microVM and sync the tokenless repo tree.

    Raises SandboxBlockedError on ANY failure (missing host support, isolation
    failure, boot failure, transfer failure). Never falls back to host exec.

    Ownership: the calling (worker) process durably claims the VM via an
    owner file (host + worker + pid + heartbeat) BEFORE spawning the jailer,
    so a foreign process's reaper can distinguish "mine and live" from
    "crashed and reclaimable" without trusting its own memory.
    """
    task_id = int(task_id)
    # Quarantine guard: a workspace whose termination is unconfirmed must
    # never be (re)booted or handed to a guest while an old process may
    # still write to it. The parent task that owns the quarantine blocks
    # agent/snapshot VMs too.
    fields = vm_id_fields(workspace)
    _parent_q = fields[1] if fields else task_id
    try:
        from app.repo.workspace import is_quarantined as _is_q

        if _is_q(_parent_q) or _is_q(task_id):
            raise _host.SandboxBlockedError(
                f"workspace is quarantined (cancellation uncertain); refusing VM boot "
                f"for task {_parent_q} until termination/destruction is confirmed"
            )
    except _host.SandboxBlockedError:
        raise
    except Exception:
        pass
    # The lease that protects this VM belongs to the task it serves, even when
    # the VM itself is a per-agent copy or the shared snapshot.
    parent_task_id = fields[1] if fields else task_id
    # Worker-crash fence: a VM still owned by a DEAD process from THIS host
    # must never be reused blindly by the worker that reclaimed the task.
    # If such a VM exists, destroy it first and confirm; if confirmation
    # fails, quarantine the parent workspace and refuse the boot. If the
    # owner pid is alive, another worker may own it: refuse (never
    # destroy a VM we do not own in this run).
    _state = vm_state_for_task(int(parent_task_id))
    _owner = _state.get("owner") or {}
    _owner_pid = 0
    try:
        _owner_pid = int(_owner.get("pid", 0) or 0)
    except (TypeError, ValueError):
        _owner_pid = 0
    _own_pid = os.getpid()
    if _state["live_pid"] is not None:
        raise _host.SandboxBlockedError(
            f"previous VM for task {parent_task_id} is still running "
            f"(firecracker pid {_state['live_pid']}); refusing to boot or "
            "reuse its workspace until the stale VM is destroyed and "
            "destruction is confirmed"
        )
    if _owner_pid and _owner_pid != _own_pid and _pid_alive(
        _owner_pid, str(_owner.get("pid_start", "") or "")
    ):
        raise _host.SandboxBlockedError(
            f"previous VM for task {parent_task_id} is owned by live pid "
            f"{_owner_pid}; refusing reuse until that owner exits"
        )
    if _state.get("owner_live"):
        raise _host.SandboxBlockedError(
            f"previous VM for task {parent_task_id} is owned by a still-live "
            "predecessor process; refusing reuse until that owner exits"
        )
    if _state.get("owner_uncertain") and _state.get("any_record"):
        raise _host.SandboxBlockedError(
            f"previous VM owner for task {parent_task_id} cannot be proven "
            "dead (host/pid/start identity unprovable); refusing reuse"
        )
    if _state["any_record"] and not _state["live_local"]:
        # Dead-owner leftovers (jail tree / owner record) from a crashed
        # worker: destroy and confirm before any boot reuses the jail.
        # Every persisted key of the parent task (canonical, agent copies,
        # snapshot) must confirm; a partial cleanup still blocks the boot.
        _fence_keys = [int(k) for k in (_state.get("vm_keys") or [task_id])]
        _fence_ok = True
        for _fk in _fence_keys:
            _fence_ok = bool(destroy(int(_fk))) and _fence_ok
        if not _fence_ok:
            try:
                from app.repo.workspace import quarantine_workspace as _q

                _q(int(parent_task_id), "stale VM destruction unconfirmed at boot")
            except Exception:
                pass
            raise _host.SandboxBlockedError(
                f"stale VM for task {parent_task_id} could not be confirmed "
                "destroyed; workspace quarantined, refusing boot"
            )
    reused: "_VM | None" = None
    with _REG_LOCK:
        existing = _REG.get(task_id)
        if existing is not None and existing.ready:
            reused = existing
        else:
            # CID collision guard: two live VMs must never share a CID.
            cid = _cid_for(task_id)
            for other_id, other in _REG.items():
                if other_id != task_id and other.ready and other.cid == cid:
                    raise _host.SandboxBlockedError(
                        f"vsock CID collision: task {task_id} and task {other_id} "
                        f"both map to CID {cid}; refusing boot"
                    )
    if reused is not None:
        _touch_owner(task_id)
        # A reused VM still holds the tree it booted with. Re-sync the host
        # workspace (a repair round re-clones the task branch, and a CI
        # checkout may have moved HEAD) so the guest never serves stale
        # evidence. Transfer failure is fail-closed, like the first sync.
        try:
            sync_repo_to_guest(task_id=task_id, workspace=workspace)
        except Exception as exc:
            raise _host.SandboxBlockedError(f"repo transfer to guest failed: {exc}")
        return reused
    # 1. Host prerequisites (fail closed).
    if os.name == "nt":
        raise _host.SandboxBlockedError(
            "firecracker unavailable: Windows has no KVM "
            "(use the dedicated Linux/KVM host; see docs/FIRECRACKER_HOST.md)"
        )
    try:
        _images.require_artifacts()
    except Exception as exc:
        raise _host.SandboxBlockedError(f"firecracker unavailable: {exc}")
    # 2. Network isolation BEFORE boot (fail closed).
    try:
        netinfo = _net.ensure_isolation(task_id)
    except Exception as exc:
        raise _host.SandboxBlockedError(f"network isolation failed: {exc}")
    # 3. Jail dir + overlay + staged boot files (official layout).
    jail_id = jail_id_for(task_id)
    chroot = chroot_dir_for(task_id)
    api_socket = api_socket_for(chroot)
    overlay = os.path.join(chroot, "overlay.ext4")
    uid = 100000 + (int(task_id) % 50000)
    gid = uid
    jailer_proc: "subprocess.Popen | None" = None
    try:
        # Single resource read for spawn AND verification (never diverge,
        # even if operator config changes mid-provision).
        vcpu, mem_mib, pids_max = _fc_resources()
        if _delegated():
            # Unprivileged API path: the root-owned daemon owns directory
            # creation, chown, and the jailer process itself. This process
            # only stages files into the fixhub-owned jail dirs.
            from app.sandbox import netd_client as _netd

            try:
                _netd.prepare_jail(task_id)
            except _netd.NetdError as exc:
                raise _host.SandboxBlockedError(f"jail prepare failed: {exc}")
            _write_owner(
                task_id, worker=owner_worker, parent_task_id=parent_task_id
            )
            _prepare_overlay(overlay)
            _stage_boot_files(chroot, overlay, uid=uid, gid=gid, chown_files=False)
            try:
                _netd.finalize_jail(task_id)
            except _netd.NetdError as exc:
                raise _host.SandboxBlockedError(f"jail finalize failed: {exc}")
            try:
                _netd.spawn_jailer(
                    task_id, vcpu=vcpu, mem_mib=mem_mib, pids_max=pids_max
                )
            except _netd.NetdError as exc:
                raise _host.SandboxBlockedError(f"jailer spawn failed: {exc}")
            jailer_proc = None
        else:
            os.makedirs(chroot, exist_ok=True)
            os.chmod(chroot, 0o700)
            _write_owner(
                task_id, worker=owner_worker, parent_task_id=parent_task_id
            )
            _prepare_overlay(overlay)
            _stage_boot_files(chroot, overlay, uid=uid, gid=gid)
            jailer_proc = _spawn_jailer(
                task_id=task_id, jail_id=jail_id, chroot_dir=chroot,
                api_socket=api_socket, netns=netinfo["netns"],
                uid=uid, gid=gid,
                vcpu=vcpu, mem_mib=mem_mib, pids_max=pids_max,
            )
        # Limits must be OBSERVED applied, not merely requested: read back
        # the cgroup files the jailer wrote. Any miss/mismatch refuses boot.
        try:
            version, _ = jailer_cgroup_args(
                vcpu=vcpu, mem_mib=mem_mib, pids_max=pids_max
            )
            _verify_cgroup_applied(
                jail_id=jail_id, version=version, vcpu=vcpu,
                mem_mib=mem_mib, pids_max=pids_max,
            )
        except Exception as exc:
            raise _host.SandboxBlockedError(f"cgroup limits unverified: {exc}")
        _configure_and_boot(
            api_socket=api_socket,
            overlay_name=os.path.basename(overlay),
            cid=cid,
            tap=netinfo["tap"],
            task_id=task_id,
        )
        vm = _VM(
            task_id=task_id,
            jail_id=jail_id,
            chroot_dir=chroot,
            api_socket=api_socket,
            cid=cid,
            overlay=overlay,
            firecracker_pid=_read_fc_pid(chroot),
            firecracker_pid_start=_pid_start(_read_fc_pid(chroot) or 0),
            jailer_proc=jailer_proc,
        )
        _record_fc_identity(task_id, vm.firecracker_pid)
        _wait_guest_agent(vm)
        vm.ready = True
        with _REG_LOCK:
            _REG[task_id] = vm
        # 4. Tokenless repo sync (host -> guest). Failure destroys the VM.
        try:
            sync_repo_to_guest(task_id=task_id, workspace=workspace)
        except Exception as exc:
            destroy(task_id)
            raise _host.SandboxBlockedError(f"repo transfer to guest failed: {exc}")
        return vm
    except _host.SandboxBlockedError:
        try:
            if jailer_proc is not None and jailer_proc.poll() is None:
                jailer_proc.kill()
        except Exception:
            pass
        _cleanup_partial(task_id)
        raise
    except Exception as exc:
        try:
            if jailer_proc is not None and jailer_proc.poll() is None:
                jailer_proc.kill()
        except Exception:
            pass
        _cleanup_partial(task_id)
        raise _host.SandboxBlockedError(f"firecracker provision failed: {exc}")


def _prepare_overlay(overlay: str) -> None:
    """Create the disposable writable overlay from the immutable base rootfs.

    FC_OVERLAY_MB is the disk cap: the base image must fit inside it
    (fail-closed otherwise). The overlay is an exact copy, so the VM's
    writable disk can never exceed the cap. Verified by size after copy.
    """
    base = _images.rootfs_image()
    max_mb = int(_cfg("FC_OVERLAY_MB", 5120) or 5120)
    if os.path.exists(overlay):
        return
    try:
        size = os.path.getsize(base)
    except OSError as exc:
        raise RuntimeError(f"base rootfs unreadable: {exc}")
    if size <= 0:
        raise RuntimeError("base rootfs is empty; refusing boot")
    if size > max_mb * 1024 * 1024:
        raise RuntimeError(
            f"base rootfs ({size} bytes) exceeds overlay cap "
            f"FC_OVERLAY_MB={max_mb}; refusing boot"
        )
    shutil.copyfile(base, overlay)
    try:
        if os.path.getsize(overlay) != size:
            raise RuntimeError("overlay copy size mismatch")
    except OSError as exc:
        raise RuntimeError(f"overlay copy unverifiable: {exc}")
    os.chmod(overlay, 0o600)


def _stage_boot_files(chroot: str, overlay: str, *, uid: int, gid: int,
                       chown_files: bool = True) -> None:
    """Hardlink (or copy) the kernel into the jail root (jailer requirement).

    The overlay already lives at <chroot>/overlay.ext4. Both files are
    chowned to the per-VM uid:gid because the unprivileged Firecracker
    process needs read (kernel) and read+write (RW drive) access.
    `chown_files=False` skips the chown for the delegated path (the
    root-owned daemon performs it via finalize-jail); staging itself needs
    no privilege.
    """
    kernel = _images.kernel_image()
    dest = os.path.join(chroot, os.path.basename(kernel) or "vmlinux")
    if not os.path.exists(dest):
        try:
            os.link(kernel, dest)
        except OSError:
            shutil.copyfile(kernel, dest)
    if not chown_files:
        return
    try:
        os.chown(dest, uid, gid)
        os.chown(overlay, uid, gid)
    except OSError as exc:
        raise RuntimeError(f"could not chown staged boot files to {uid}:{gid}: {exc}")


def _fc_resources() -> tuple[int, int, int]:
    """Guest resource envelope (vcpu, mem_mib, pids_max) — single source for
    jailer args AND post-spawn verification (never diverge)."""
    vcpu = int(_cfg("FC_GUEST_VCPU", 2) or 2)
    mem_mib = int(_cfg("FC_GUEST_MEM_MIB", 1024) or 1024)
    try:
        pids_max = int(_cfg("FC_PIDS_MAX", 256) or 256)
    except (TypeError, ValueError):
        pids_max = 256
    return vcpu, mem_mib, pids_max


def _spawn_jailer(
    *, task_id: int, jail_id: str, chroot_dir: str, api_socket: str,
    netns: str, uid: int, gid: int,
    vcpu: int | None = None, mem_mib: int | None = None,
    pids_max: int | None = None,
) -> "subprocess.Popen":
    """Launch the jailer (foreground, PID-tracked) and wait for its socket.

    Foreground (no --daemonize) so the worker owns the jailer PID and can
    kill the whole group on destroy; the jailer still writes firecracker.pid
    in the jail root. Extra Firecracker args after `--`: explicit
    `--api-sock /api.socket` so the host talks to the socket the jail
    actually creates (<chroot>/api.socket).
    """
    jailer = _images.jailer_binary()
    fc = _images.firecracker_binary()
    chroot_base = _images.chroot_base()
    if vcpu is None or mem_mib is None or pids_max is None:
        _vcpu, _mem, _pids = _fc_resources()
        vcpu = _vcpu if vcpu is None else vcpu
        mem_mib = _mem if mem_mib is None else mem_mib
        pids_max = _pids if pids_max is None else pids_max
    cgroup_version, cgroup_args = jailer_cgroup_args(vcpu=vcpu, mem_mib=mem_mib, pids_max=pids_max)
    overlay_bytes = 0
    try:
        overlay_bytes = os.path.getsize(os.path.join(chroot_dir, "overlay.ext4"))
    except OSError:
        pass
    fsize_cap = overlay_bytes + mem_mib * 1024 * 1024 + 64 * 1024 * 1024
    netns_path = f"/var/run/netns/{netns}"
    id_dir = os.path.dirname(chroot_dir)
    log_path = os.path.join(id_dir, "jailer.log")
    cmd = [
        jailer,
        "--id", jail_id,
        "--exec-file", fc,
        "--uid", str(uid),
        "--gid", str(gid),
        "--chroot-base-dir", chroot_base,
        "--cgroup-version", cgroup_version,
        # Explicit parent cgroup (never the exec-file default): the VM's
        # limits land at <cgroup-base>/fixhub/<jail-id>/ deterministically,
        # which is what _verify_cgroup_applied() asserts after spawn.
        "--parent-cgroup", _CGROUP_PARENT,
        *cgroup_args,
        "--resource-limit", "no-file=1024",
        "--resource-limit", f"fsize={fsize_cap}",
        "--netns", netns_path,
        "--new-pid-ns",
        "--",
        "--api-sock", "/api.socket",
    ]
    try:
        log_fh = open(log_path, "ab")
    except OSError as exc:
        raise RuntimeError(f"could not open jailer log {log_path}: {exc}")
    try:
        proc = subprocess.Popen(
            cmd, stdin=subprocess.DEVNULL, stdout=log_fh, stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    except OSError as exc:
        try:
            log_fh.close()
        except Exception:
            pass
        raise RuntimeError(f"jailer exec failed: {exc}")
    finally:
        # Parent copy closed: the child keeps its own dup. Avoids fd leaks
        # across many provisions in a long-lived worker.
        try:
            log_fh.close()
        except Exception:
            pass
    # Wait for the API socket the jail actually created.
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        if os.path.exists(api_socket):
            return proc
        rc = proc.poll()
        if rc is not None and rc != 0:
            try:
                with open(log_path, "rb") as fh:
                    tail = fh.read()[-2000:]
            except OSError:
                tail = b""
            raise RuntimeError(
                f"jailer exited rc={rc}: "
                f"{tail.decode('utf-8', 'replace')[-500:]}"
            )
        # With --new-pid-ns, the launcher and Firecracker have distinct PIDs.
        # A successful launcher exit alone is not proof that Firecracker failed.
        # Keep waiting for the API socket; diagnose the child at the deadline.
        time.sleep(0.2)
    child_pid = _read_fc_pid(chroot_dir)
    child_alive = _pid_alive(child_pid)
    try:
        if proc.poll() is None:
            proc.kill()
    except Exception:
        pass
    try:
        with open(log_path, "rb") as fh:
            tail = fh.read()[-2000:]
    except OSError:
        tail = b""
    raise RuntimeError(
        "Firecracker API socket never appeared after jailer spawn; "
        f"launcher_rc={proc.poll()}; firecracker_pid={child_pid}; "
        f"firecracker_alive={child_alive}; "
        f"log_tail={tail.decode('utf-8', 'replace')[-1000:]}"
    )


def _configure_and_boot(
    *, api_socket: str, overlay_name: str, cid: int, tap: str,
    task_id: int,
) -> None:
    vcpu = int(_cfg("FC_GUEST_VCPU", 2) or 2)
    mem = int(_cfg("FC_GUEST_MEM_MIB", 1024) or 1024)
    kernel_name = os.path.basename(_images.kernel_image()) or "vmlinux"
    # Per-task guest addresses (concurrent VMs must never share a guest IP:
    # identical IPs would make host return routes ambiguous and conntrack
    # tuples collide across tenants).
    addrs = _net.guest_addrs(task_id)
    boot_args = (
        "console=ttyS0 reboot=k panic=1 pci=off ipv6.disable=1 "
        # Bootability contract (pairs with build-rootfs.sh's baked /sbin/init):
        # root= mounts the virtio root drive (virtio-mmio with pci=off still
        # names block devices /dev/vda), init= starts the guest PID1 —
        # debootstrap --variant=minbase ships NO init, so without root=/dev/vda
        # the kernel panics before userspace ("VFS: Unable to mount root fs")
        # and without an init the vsock CONNECT finds no agent listener
        # ("Firecracker vsock bridge closed before CONNECT acknowledgement").
        "root=/dev/vda rw init=/sbin/init "
        f"ip={addrs['vm']}::{addrs['gw']}:"
        f"255.255.255.252::eth0:off"
    )
    _api_put(api_socket, "/boot-source", {
        "kernel_image_path": f"./{kernel_name}",
        "boot_args": boot_args,
    })
    _api_put(api_socket, "/drives/rootfs", {
        "drive_id": "rootfs",
        "path_on_host": f"./{overlay_name}",
        "is_root_device": True,
        "is_read_only": False,
        "rate_limiter": {
            "bandwidth": {"size": 50 * 1024 * 1024, "refill_time": 1000},
            "ops": {"size": 1000, "refill_time": 1000},
        },
    })
    _api_put(api_socket, "/machine-config", {
        "vcpu_count": vcpu,
        "mem_size_mib": mem,
        "smt": False,
    })
    # Firecracker routes this configured guest CID through its UDS bridge.
    # uds_path is absolute inside the jail (Firecracker is chrooted at the
    # jail root, so /v.sock == <chroot>/v.sock on the host).
    _api_put(api_socket, "/vsock", {
        "guest_cid": cid,
        "uds_path": "/v.sock",
    })
    _api_put(api_socket, "/network-interfaces/eth0", {
        "iface_id": "eth0",
        "guest_mac": _mac_for(cid),
        "host_dev_name": tap,
        "rx_rate_limiter": {
            "bandwidth": {"size": 10 * 1024 * 1024, "refill_time": 1000},
            "ops": {"size": 1000, "refill_time": 1000},
        },
        "tx_rate_limiter": {
            "bandwidth": {"size": 10 * 1024 * 1024, "refill_time": 1000},
            "ops": {"size": 1000, "refill_time": 1000},
        },
    })
    _api_put_action(api_socket, "InstanceStart")


def _mac_for(cid: int) -> str:
    b = cid % 256
    c = (cid // 256) % 256
    return f"AA:FC:00:00:{b:02X}:{c:02X}"


def _wait_guest_agent(vm: _VM) -> None:
    timeout = int(_cfg("FC_BOOT_TIMEOUT_S", 30) or 30)
    client = _guest.VsockClient(uds_path=os.path.join(vm.chroot_dir, "v.sock"), port=_GUEST_AGENT_PORT)
    deadline = time.monotonic() + max(5, timeout)
    last_err: Exception | None = None
    while time.monotonic() < deadline:
        try:
            # Firecracker creates v.sock when vsock is configured/started.
            # The jailer runs Firecracker as a per-VM UID, so the host-side
            # guest-agent client needs a narrow root-mediated group permission
            # handoff after this socket exists.
            if _delegated():
                from app.sandbox import netd_client as _netd

                _netd.grant_vsock(vm.task_id)
            resp = client.call(
                _guest.build_request(op="exec", argv=["echo", "ok"], timeout_s=5),
                timeout_s=8,
            )
            if str(resp.get("stdout", "")).strip() == "ok":
                return
        except Exception as exc:
            last_err = exc
        time.sleep(1.0)
    raise RuntimeError(f"guest agent never answered: {last_err}")


def _is_symlink(path: str) -> bool:
    """lstat-based symlink test. Missing/unreadable paths report False."""
    try:
        return os.path.islink(path)
    except OSError:
        return False


def _collect_transfer_files(workspace: str) -> list[tuple[str, str]]:
    """Enumerate regular files for host->guest transfer (pure enumeration).

    Symlinks are NEVER followed: symlinked dirs are pruned from the walk and
    symlinked/non-regular files are skipped, so external file contents can
    never enter the guest under an innocent-looking repo filename.
    Sensitive names (.env, keys, *secret*/*token*) are excluded here too
    (defense in depth; the guest re-validates on write).
    Returns [(repo_relative_posix_path, host_path)].
    """
    from app.agent.paths import is_sensitive as _is_sensitive

    collected: list[tuple[str, str]] = []
    for root, dirs, files in os.walk(workspace, followlinks=False):
        kept: list[str] = []
        for d in dirs:
            if d in ("__pycache__", ".git"):
                continue
            if _is_symlink(os.path.join(root, d)):
                continue
            kept.append(d)
        dirs[:] = kept
        for name in files:
            full = os.path.join(root, name)
            rel = os.path.relpath(full, workspace).replace(os.sep, "/")
            if "__pycache__" in rel:
                continue
            try:
                if _is_symlink(full):
                    continue
                if not _stat.S_ISREG(os.lstat(full).st_mode):
                    continue
            except OSError:
                continue
            if _is_sensitive(rel):
                continue
            collected.append((rel, full))
    return collected


def _read_host_file_nofollow(full: str) -> str:
    """Read a regular file without following symlinks (TOCTOU-resistant).

    O_NOFOLLOW makes the open itself fail if `full` is a symlink, so a link
    swapped in between enumeration and read cannot leak target bytes.
    Raises OSError/UnicodeDecodeError on failure (caller skips the file).
    """
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(full, flags)
    try:
        with os.fdopen(fd, "r", encoding="utf-8", errors="strict") as fh:
            return fh.read()
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        raise


def sync_repo_to_guest(*, task_id: int, workspace: str) -> None:
    """Stream the host workspace into the guest with credentials stripped.

    Per-file `write` ops (bounded, skips __pycache__ + tokenless .git/config).
    Symlinks are never followed (see _collect_transfer_files); sensitive
    names never cross. Raises on first transport failure (caller destroys
    the VM).
    """
    with _REG_LOCK:
        vm = _REG.get(int(task_id))
    if vm is None or not vm.ready:
        raise RuntimeError("no live VM for repo sync")
    if not workspace or not os.path.isdir(workspace):
        raise RuntimeError("host workspace missing for repo sync")
    client = _guest.VsockClient(uds_path=os.path.join(vm.chroot_dir, "v.sock"), port=_GUEST_AGENT_PORT)
    _touch_owner(task_id)
    for rel, full in _collect_transfer_files(workspace):
        try:
            content = _read_host_file_nofollow(full)
        except (OSError, UnicodeDecodeError):
            continue  # vanished, relinked, binary: never ship target bytes
        if len(content) > 200_000:
            continue
        req = _guest.build_request(op="write", cwd=".", timeout_s=30)
        req["path"] = rel
        req["content"] = content
        resp = client.call(req, timeout_s=35)
        if not resp.get("ok", True) and resp.get("exit_code", 1) != 0:
            raise RuntimeError(f"guest write failed for {rel}")
    # NOTE: .git objects/refs are intentionally NOT shipped (host-side git
    # architecture: status/diff run on the trusted host after reconciling
    # guest changes). Only a tokenless .git/config is provided when present
    # and only when it is a real file (never a symlink).
    git_config = os.path.join(workspace, ".git", "config")
    if not _is_symlink(git_config) and os.path.isfile(git_config):
        try:
            cleaned = _guest.strip_token_from_git_config(
                _read_host_file_nofollow(git_config)
            )
            req = _guest.build_request(op="write", cwd=".", timeout_s=15)
            req["path"] = ".git/config"
            req["content"] = cleaned
            client.call(req, timeout_s=20)
        except (OSError, UnicodeDecodeError):
            pass


def _quarantine_and_destroy(vm_key: int, reason: str) -> bool:
    """Fail-closed response to unconfirmed termination.

    Quarantines the owning task workspace (durable marker; blocks reuse)
    and destroys this VM (plus sibling agent VMs of the same task).
    Returns True only when the VM destruction was CONFIRMED (registry
    entry gone AND no live firecracker pid). Idempotent: safe to retry;
    quarantine is released only by `release_quarantine_after_destroy`
    after confirmation.
    """
    vm_key = int(vm_key)
    parent = parent_task_id_for(vm_key) or vm_key
    if vm_key >= agent_slot_base() and parent is None:
        parent = vm_key
    try:
        from app.repo.workspace import quarantine_workspace as _quarantine

        _quarantine(parent, reason)
    except Exception:
        pass
    destroyed = destroy(vm_key)
    if vm_key != parent:
        try:
            destroyed = bool(destroy(parent)) and bool(destroyed)
        except Exception:
            destroyed = False
    try:
        destroy_agent_vms(parent)
    except Exception:
        pass
    return bool(destroyed)


def release_quarantine_after_destroy(task_id: int) -> bool:
    """Release quarantine ONLY when every VM of the task is confirmed gone.

    Disk-first: registry entries, live firecracker pids (checked against
    their recorded start identity), live/unprovable predecessor owners,
    jailer processes still matching this task's jail ids, and leftover
    API sockets all keep the quarantine. A missing/unreadable pid file
    alone never releases it.
    """
    tid = int(task_id)
    try:
        records = _discover_vm_records(tid)
    except Exception:
        return False
    for rec in records:
        if rec.get("in_registry") or rec.get("live"):
            return False
        rec_owner = rec.get("owner")
        if rec_owner:
            try:
                verdict = owner_process_live(rec_owner)
            except Exception:
                verdict = None
            if verdict is not False:
                return False
    for rec in records:
        if not rec.get("has_record"):
            continue
        if rec.get("has_api_socket"):
            return False
        try:
            pattern = _jailer_pattern_alive(jail_id_for(int(rec["key"])))
        except Exception:
            pattern = None
        if pattern is True:
            return False
        if rec.get("pid") is None and pattern is None:
            return False  # no pid evidence and no process scan: unprovable
    try:
        from app.repo.workspace import release_workspace_quarantine as _release

        return bool(_release(tid))
    except Exception:
        return False




def exec_in_guest(
    task_id: int,
    *,
    command: str,
    cwd: str = ".",
    timeout_s: int | None = None,
    is_cancelled=None,
) -> dict:
    """Execute one shell command in the task VM. Raises SandboxBlockedError on failure."""
    from app.config import settings as _settings

    # Quarantine guard: never run a new exec in a workspace whose prior
    # termination is unconfirmed. Uses the workspace of the canonical task
    # when resolvable; vm_id_fields covers agent/snapshot keys too.
    try:
        from app.repo.workspace import is_quarantined as _is_q2

        _fq = vm_id_fields(os.path.join(str(_settings.WORKSPACE_ROOT), f"task-{task_id}"))
        _pq = _fq[1] if _fq else int(task_id)
        if _is_q2(_pq):
            raise _host.SandboxBlockedError(
                "workspace is quarantined (cancellation uncertain); "
                "refusing exec until termination/destruction is confirmed"
            )
    except _host.SandboxBlockedError:
        raise
    except Exception:
        pass
    with _REG_LOCK:
        vm = _REG.get(int(task_id))
    if vm is None or not vm.ready:
        raise _host.SandboxBlockedError("no live microVM for this task")
    # Policy + cwd checks mirror the host backend (defense in depth; the
    # guest re-validates too). Import lazily to avoid cycles.
    try:
        _host._check_allowed(command)
    except _host.SandboxBlockedError:
        raise
    try:
        from app.agent.paths import resolve as _resolve

        ws = os.path.abspath(_settings.WORKSPACE_ROOT)
        _resolve(os.path.join(ws, f"task-{task_id}"), (cwd or ".").strip() or ".")
    except ValueError as exc:
        raise _host.SandboxBlockedError(str(exc))
    timeout = timeout_s or _settings.COMMAND_TIMEOUT_S
    client = _guest.VsockClient(uds_path=os.path.join(vm.chroot_dir, "v.sock"), port=_GUEST_AGENT_PORT)
    _touch_owner(vm.task_id)
    started = time.monotonic()
    # Cooperative cancellation: the blocking exec call owns one vsock
    # connection; a watcher thread polls the caller's cancel check and, on
    # cancel, sends a `cancel` op on a SECOND connection naming this
    # request id. The guest kills only that process group, so the exec
    # call returns promptly (flagged cancelled) instead of running to the
    # full wall timeout. The guest-side timeout and host denylist/cwd
    # checks above are unchanged. A watcher send failure never masks the
    # exec result; the exec call's own transport timeout still bounds it.
    req_id = uuid.uuid4().hex
    stop_watch = threading.Event()
    cancel_hint = {"sent": False}

    def _cancel_watcher() -> None:
        if is_cancelled is None:
            return
        while not stop_watch.wait(0.25):
            try:
                if is_cancelled():
                    break
            except Exception:
                return
        else:
            return
        if stop_watch.is_set() or cancel_hint["sent"]:
            return
        cancel_hint["sent"] = True
        try:
            cclient = _guest.VsockClient(
                uds_path=os.path.join(vm.chroot_dir, "v.sock"), port=_GUEST_AGENT_PORT
            )
            cclient.call(
                _guest.build_request(op="cancel", cwd=cwd or ".", timeout_s=5,
                                     req_id=uuid.uuid4().hex, target_req_id=req_id),
                timeout_s=10,
            )
        except Exception:
            pass

    watcher: threading.Thread | None = None
    if is_cancelled is not None:
        watcher = threading.Thread(target=_cancel_watcher, daemon=True)
        watcher.start()
    try:
        resp = client.call(
            _guest.build_request(
                op="exec_shell", cwd=cwd or ".", command=command,
                timeout_s=timeout,
                cap_bytes=_settings.TOOL_OUTPUT_MAX_BYTES,
                req_id=req_id,
            ),
            timeout_s=timeout + 10,
        )
    except Exception as exc:
        # Transport failure: we cannot know whether the guest process is
        # still running. NEVER report a confirmed cancellation from a
        # watcher hint -- `"sent"` only proves a cancel request was
        # attempted, not that the guest received it or killed the group.
        # If a cancel was requested (watcher fired, or the caller still
        # wants cancellation), the outcome is cancellation UNCERTAIN:
        # `cancelled=False`, `cancelled_uncertain=True`, and the workspace
        # is quarantined + the VM destroyed by the caller-facing path
        # below, so no old guest process can later modify a reused tree.
        stop_watch.set()
        if watcher is not None:
            watcher.join(timeout=10.0)
        cancel_requested = bool(cancel_hint.get("sent"))
        if not cancel_requested and is_cancelled is not None:
            try:
                cancel_requested = bool(is_cancelled())
            except Exception:
                cancel_requested = False
        if cancel_requested:
            _quarantine_and_destroy(task_id, f"guest exec transport failed: {exc}")
            return {
                "exit_code": None,
                "stdout": "",
                "stderr": (
                    "[CANCELLED_UNCERTAIN] guest exec transport failed; "
                    "termination not confirmed, workspace quarantined "
                    "and VM destroyed: " + str(exc)
                ),
                "truncated": True,
                "duration_ms": int((time.monotonic() - started) * 1000),
                "timed_out": False,
                "cancelled": False,
                "cancelled_uncertain": True,
                "cwd": cwd or ".",
            }
        # No cancel was requested, but the guest died mid-exec. The old
        # process may still be running with workspace writes pending, so
        # this is uncertain too: quarantine + destroy, surface honestly.
        _quarantine_and_destroy(task_id, f"guest exec transport failed: {exc}")
        return {
            "exit_code": None,
            "stdout": "",
            "stderr": (
                "[CANCELLED_UNCERTAIN] guest unreachable during exec; "
                "workspace quarantined and VM destroyed: " + str(exc)
            ),
            "truncated": True,
            "duration_ms": int((time.monotonic() - started) * 1000),
            "timed_out": False,
            "cancelled": False,
            "cancelled_uncertain": True,
            "cwd": cwd or ".",
        }
    finally:
        stop_watch.set()
        if watcher is not None:
            watcher.join(timeout=1.0)
    duration_ms = int((time.monotonic() - started) * 1000)
    # Redact host-registered secrets from guest output (defense in depth;
    # the guest should never have seen them in the first place).
    stdout = _host.redact(str(resp.get("stdout", "")))
    stderr = _host.redact(str(resp.get("stderr", "")))
    exit_code = resp.get("exit_code")
    cancelled = bool(resp.get("cancelled", False))
    timed_out = bool(resp.get("timed_out", exit_code is None)) and not cancelled
    if cancelled:
        exit_code = None
        stderr = (stderr + "\n[CANCELLED]") if stderr else "[CANCELLED]"
    elif timed_out and is_cancelled is not None:
        # Guest reports a wall timeout but the caller also requested
        # cancellation: if the cancel arrived after the guest timeout,
        # the guest DID confirm termination (`timed_out` + process gone),
        # so this is a confirmed timed-out kill, not uncertain. Only a
        # missing response is uncertain (handled above).
        pass
    return {
        "exit_code": exit_code,
        "stdout": stdout,
        "stderr": stderr,
        "truncated": bool(resp.get("truncated", False)) or cancelled,
        "duration_ms": resp.get("duration_ms", duration_ms),
        "timed_out": timed_out,
        "cancelled": cancelled,
        "cancelled_uncertain": False,
        "cwd": cwd or ".",
    }


def _safe_host_dest(workspace: str, rel: str) -> str:
    """Resolve a guest-supplied path to a host destination, symlink-aware.

    Rejects (ValueError): empty/absolute/drive/NUL paths, `.`/`..` components,
    and any destination whose existing parents form a symlink chain escaping
    the workspace — including a symlinked final component. Missing parents
    are fine (created by the atomic writer, then re-validated). Lexical
    `resolve()` alone cannot see symlinks, so every existing component is
    lstat-checked here.
    """
    if not isinstance(rel, str) or not rel.strip() or "\x00" in rel:
        raise ValueError("path is required and must be non-empty")
    rel = rel.replace("\\", "/")
    if rel.startswith("/") or rel.startswith("~") or len(rel) > 2 and rel[1] == ":":
        raise ValueError(f"path escapes workspace: {rel[:200]}")
    parts = [p for p in rel.split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        raise ValueError(f"path escapes workspace: {rel[:200]}")
    base = os.path.abspath(workspace)
    cur = base
    for p in parts[:-1]:
        cur = os.path.join(cur, p)
        try:
            st = os.lstat(cur)
        except OSError:
            continue  # missing: will be created, then re-validated
        if _stat.S_ISLNK(st.st_mode):
            raise ValueError(f"symlinked parent in workspace path: {rel[:200]}")
        if not _stat.S_ISDIR(st.st_mode):
            raise ValueError(f"non-directory parent in workspace path: {rel[:200]}")
    dest = os.path.join(cur, parts[-1])
    try:
        if _stat.S_ISLNK(os.lstat(dest).st_mode):
            raise ValueError(f"destination is a symlink: {rel[:200]}")
    except OSError:
        pass  # missing destination: fine
    if os.path.abspath(dest) != base and not os.path.abspath(dest).startswith(
        base + os.sep
    ):
        raise ValueError(f"path escapes workspace: {rel[:200]}")
    return dest


def _atomic_write_bytes(
    dest: str,
    data: bytes,
    *,
    stop_at: str = "",
    mode: int | None = None,
    expected_digest: str = "",
) -> bool:
    """Write BYTES to `dest` atomically with explicit permission discipline.

    Production fix for tasks #70/#71 (the previous `_atomic_write_text`
    created `mkstemp` temp files with mode 0600 and installed them via
    `os.replace` with no chmod, leaving EVERY synced file mode 0600 owned by
    the syncing worker — the approving publisher process (a different service
    identity) then failed `git add` with `open("CONTRIBUTING.md"):
    Permission denied`).

    Contract:
    - Identical containment semantics as before: symlinked parent walks are
      rejected, escapes above `stop_at` are detected post-rename and removed,
      and a concurrent symlink plant is refused instead of followed.
    - An EXISTING regular file keeps its permission bits exactly (executable
      bit included) — a sync must never strip a repo script's executable bit.
    - A NEW file receives an explicit safe host mode (`mode`, defaulting to
      the configured `WORKSPACE_FILE_MODE`); neither the temp file's 0600
      default nor any guest-supplied uid/gid is ever applied.
    - `expected_digest`: when `dest` already contains exactly these bytes
      (sha256 match), the write is SKIPPED entirely (mtime/ownership/mode
      untouched) and the function returns False; a real write returns True.
    - Raises OSError/ValueError — refusals are visible, never swallowed.
    """
    import os as _os

    stop = _os.path.abspath(stop_at) if stop_at else ""
    parent = _os.path.dirname(dest)
    if parent:
        _os.makedirs(parent, exist_ok=True)
        # Re-walk the created parents up to (not above) the workspace root.
        node = parent
        seen: set[str] = set()
        while node and node not in seen:
            seen.add(node)
            if stop and (node == stop or not node.startswith(stop + _os.sep)):
                break
            try:
                if _stat.S_ISLNK(_os.lstat(node).st_mode):
                    raise ValueError(f"symlinked parent appeared: {node[:200]}")
            except OSError:
                pass
            parent_of = _os.path.dirname(node)
            if parent_of == node:
                break
            node = parent_of
    if expected_digest:
        # Digest-equal destination: no rewrite at all (the containing parents
        # above are already containment-validated; reading dest in place is
        # safe and keeps ownership/mode/mtime stable).
        try:
            with open(dest, "rb") as fh:
                if hashlib.sha256(fh.read()).hexdigest() == expected_digest:
                    return False
        except OSError:
            pass  # unreadable/missing: fall through to the normal write path
    final_mode = mode
    try:
        st = _os.lstat(dest)
        if _stat.S_ISREG(st.st_mode):
            # Preserve the existing repository file's permission bits (the
            # rename replaces the inode; without this the new inode carries
            # the temp-file default instead of the repo file's mode).
            final_mode = _stat.S_IMODE(st.st_mode)
    except OSError:
        pass  # missing destination: new-file mode applies
    from app.config import settings as _settings

    safe_default = int(getattr(_settings, "WORKSPACE_FILE_MODE", 0o644))
    fd, tmp = _tempfile.mkstemp(
        dir=parent or ".", prefix=".fixhub-", suffix=".tmp"
    )
    try:
        with _os.fdopen(fd, "wb") as fh:
            fh.write(data)
        _os.chmod(tmp, final_mode if final_mode is not None else safe_default)
        _os.replace(tmp, dest)
        # Post-write containment: a symlink planted in a parent between the
        # pre-write walk and the rename would have redirected `dest` outside
        # the workspace. Detect via realpath and remove + refuse instead of
        # leaving an escaped write in place.
        if stop:
            try:
                real_dest = _os.path.realpath(dest)
                real_stop = _os.path.realpath(stop)
                if real_dest != real_stop and not real_dest.startswith(
                    real_stop + _os.sep
                ):
                    try:
                        _os.unlink(dest)
                    except OSError:
                        pass
                    raise ValueError(
                        f"write escaped workspace (realpath {real_dest[:200]})"
                    )
            except ValueError:
                raise
            except OSError:
                pass
    except Exception:
        try:
            _os.unlink(tmp)
        except OSError:
            pass
        raise
    return True


def _atomic_write_text(
    dest: str, content: str, *, stop_at: str = "", mode: int | None = None
) -> None:
    """Write UTF-8 text to `dest` atomically (thin wrapper over
    `_atomic_write_bytes`). Raises OSError/ValueError on failure."""
    _atomic_write_bytes(
        dest, str(content).encode("utf-8"), stop_at=stop_at, mode=mode
    )


def write_host_result(
    workspace: str,
    rel: str,
    content: str,
    *,
    mode: int | None = None,
    expected_digest: str = "",
) -> str:
    """Store one guest file into the host workspace (symlink-safe).

    Returns the host destination path. Raises ValueError (unsafe path) or
    OSError (I/O failure); callers treat refusal as failure, never as
    fallback. When `expected_digest` is supplied and the destination already
    holds exactly those bytes, nothing is rewritten (skip-unchanged).
    """
    from app.agent.paths import is_sensitive as _is_sensitive

    rel_s = str(rel)
    # Block when EITHER the full name or the pre-colon prefix is sensitive:
    # checking only the prefix would miss "good.txt:.env"-style names only
    # if the full name itself were sensitive, and checking only the full
    # name would miss ADS-style "secret:stream" smuggling of a sensitive
    # prefix. Either signal refuses the write.
    if _is_sensitive(rel_s) or _is_sensitive(rel_s.split(":")[0]):
        raise ValueError("sensitive file is blocked")
    dest = _safe_host_dest(workspace, rel)
    import os as _os

    _atomic_write_bytes(
        dest,
        str(content).encode("utf-8"),
        stop_at=_os.path.abspath(workspace),
        mode=mode,
        expected_digest=expected_digest,
    )
    return dest


def write_host_result_bytes(
    workspace: str, rel: str, data: bytes, *, mode: int | None = None
) -> str:
    """BYTE-EXACT result write for the manifest sync.

    Same path-safety checks as `write_host_result` (sensitive-name guard,
    symlink-aware destination validation, atomic replace with mode
    discipline); no text encoding is involved, so post-write digest
    verification against the manifest is meaningful. Raises ValueError /
    OSError — sync callers must surface failures, never swallow them.
    """
    from app.agent.paths import is_sensitive as _is_sensitive

    rel_s = str(rel)
    if _is_sensitive(rel_s) or _is_sensitive(rel_s.split(":")[0]):
        raise ValueError("sensitive file is blocked")
    dest = _safe_host_dest(workspace, rel)
    import os as _os

    _atomic_write_bytes(
        dest,
        bytes(data),
        stop_at=_os.path.abspath(workspace),
        mode=mode,
    )
    return dest


def path_short(rel: str) -> str:
    """Bounded display name for diagnostics (never whole content)."""
    text = str(rel).replace("\\", "/")
    return text if len(text) <= 120 else text[:117] + "..."


def _sync_limits() -> dict:
    """Configured caps for the reconciliation (decimal ints in config — env
    override foot-gun: values arrive via Settings as plain integers)."""
    from app.config import settings as _settings

    return {
        "manifest_max_files": int(
            getattr(_settings, "FC_SYNC_MANIFEST_MAX_FILES", 8000)
        ),
        "max_files": int(getattr(_settings, "FC_SYNC_MAX_FILES", 2000)),
        "max_bytes": int(getattr(_settings, "FC_SYNC_MAX_BYTES", 10_485_760)),
        "file_max_bytes": int(
            getattr(_settings, "FC_SYNC_FILE_MAX_BYTES", 2_000_000)
        ),
    }


def sync_guest_to_host(*, task_id: int, workspace: str) -> dict:
    """Reconcile the guest working tree onto the trusted host workspace.

    Production fix for tasks #70/#71: the previous best-effort loop listed the
    guest tree, read every file, and silently CONTINUED on any read error,
    guest error response, host write refusal, or budget cut-off — so an agent
    edit (e.g. `.github/workflows/ci.yml`) could vanish between guest and host
    while the run still logged `VM_SYNCED` and a later `git add` operated on a
    workspace missing the change.

    Replacement contract (never relax):
    - One `manifest` round-trip: the guest agent enumerates regular files
      (hidden dirs INCLUDED; `.git`/`__pycache__`/symlinks/sensitive names
      excluded) with per-file size + sha256.
    - Digest-driven transfer: only files whose host bytes differ (or which do
      not exist on the host) are fetched (raw mode = byte-exact base64) and
      written through `write_host_result_bytes`; existing file modes are
      preserved, new files get the configured safe mode.
    - Every transferred file is re-read after the write and digest-verified.
    - Deletions run ONLY against the last FULLY-verified sync snapshot (a
      sibling JSON outside the git tree) and ONLY from an UNTRUNCATED
      manifest — truncation can never masquerade as "guest deleted a file".
    - ANY inconsistency (guest error, transport failure, malformed manifest,
      digest mismatch, post-write mismatch, cap exceeded) raises
      SandboxBlockedError naming the path and stage. There is no catch-and-
      continue and no partial success: callers fail the task and the
      workspace stays as-is for review.

    Returns {ok, files, bytes, added, changed, deleted, truncated: False}
    where `files` counts transferred (added+changed) entries.
    """
    import os as _os

    limits = _sync_limits()
    with _REG_LOCK:
        vm = _REG.get(int(task_id))
    if vm is None or not vm.ready:
        raise _host.SandboxBlockedError("no live microVM for result sync")
    if not workspace or not _os.path.isdir(workspace):
        raise _host.SandboxBlockedError("host workspace missing for result sync")

    client = _guest.VsockClient(
        uds_path=os.path.join(vm.chroot_dir, "v.sock"), port=_GUEST_AGENT_PORT
    )

    # 1. Manifest: authoritative guest listing (path/size/sha256 per file).
    try:
        mreq = {
            **_guest.build_request(op="manifest", cwd=".", timeout_s=60),
            "path": ".",
            "max_entries": limits["manifest_max_files"],
        }
        mresp = client.call(mreq, timeout_s=90)
    except Exception as exc:
        raise _host.SandboxBlockedError(f"sync manifest request failed: {exc}")
    merr = mresp.get("error")
    if merr and "unknown op" in str(merr):
        raise _host.SandboxBlockedError(
            "guest agent does not support the 'manifest' op — the rootfs "
            "baked before this fix is outdated. Rebuild the guest image "
            "(infra/firecracker/build-rootfs.sh) so the updated agent.py is "
            "baked in, then retry the task. Refusing to sync blind."
        )
    try:
        entries, truncated = _manifest.parse_manifest(mresp)
    except _manifest.ManifestInvalid as exc:
        raise _host.SandboxBlockedError(
            f"sync manifest invalid (stage=parse): {exc}"
        )
    if truncated:
        # Explicit truncation: an incomplete listing cannot be reconciled as
        # if it were the whole guest tree (and must not drive deletions).
        raise _host.SandboxBlockedError(
            f"sync manifest truncated at {len(entries)} entries "
            f"(cap={limits['manifest_max_files']}) — guest tree exceeds the "
            "manifest cap (stage=manifest)"
        )

    # 2. Diff host-vs-manifest, transfer only changed/new files.
    files = 0
    added = 0
    changed = 0
    total_bytes = 0
    errors: list[str] = []

    def _fail(path: str, stage: str, detail: str) -> None:
        errors.append(f"{path!r} (stage={stage}): {detail}")

    for entry in entries:
        rel = entry.path
        dest = _os.path.join(_os.path.abspath(workspace), *rel.split("/"))
        try:
            with open(dest, "rb") as fh:
                host_bytes = fh.read()
        except FileNotFoundError:
            host_bytes = None
        except OSError as exc:
            _fail(rel, "read_host", f"host file unreadable: {exc}")
            continue
        if host_bytes is not None and _manifest.sha256_bytes(host_bytes) == entry.sha256:
            continue  # unchanged: do not rewrite, do not re-chmod
        # Size/caps guards BEFORE transferring anything.
        if entry.size > limits["file_max_bytes"]:
            _fail(
                rel,
                "cap",
                f"guest file is {entry.size} bytes > FC_SYNC_FILE_MAX_BYTES="
                f"{limits['file_max_bytes']}",
            )
            continue
        if total_bytes + entry.size > limits["max_bytes"]:
            _fail(
                rel,
                "cap",
                f"transfer would exceed FC_SYNC_MAX_BYTES="
                f"{limits['max_bytes']} at {path_short(rel)}",
            )
            continue
        if files >= limits["max_files"]:
            _fail(
                rel,
                "cap",
                f"transfer would exceed FC_SYNC_MAX_FILES="
                f"{limits['max_files']} files",
            )
            continue
        # 3. Raw byte-exact fetch.
        try:
            rreq = {
                **_guest.build_request(op="read", cwd=".", timeout_s=30),
                "path": rel,
                "mode": "raw",
            }
            rresp = client.call(rreq, timeout_s=45)
        except Exception as exc:
            _fail(rel, "read_guest", f"raw read failed: {exc}")
            continue
        rerr = rresp.get("error")
        if rerr:
            _fail(rel, "read_guest", f"guest refused: {str(rerr)[:200]}")
            continue
        try:
            data = base64.b64decode(str(rresp.get("content_b64", "")))
        except (ValueError, TypeError) as exc:
            _fail(rel, "decode", f"base64 payload invalid: {exc}")
            continue
        # 4. Content verification against the manifest BEFORE touching disk.
        if len(data) != entry.size:
            _fail(
                rel,
                "verify",
                f"size mismatch: manifest says {entry.size}, guest sent {len(data)}",
            )
            continue
        got = _manifest.sha256_bytes(data)
        if got != entry.sha256:
            _fail(
                rel,
                "verify",
                f"digest mismatch: manifest={entry.sha256[:12]} guest={got[:12]}",
            )
            continue
        # 5. Write + post-write re-read verification.
        try:
            write_host_result_bytes(workspace, rel, data)
        except (ValueError, OSError) as exc:
            _fail(rel, "write_host", f"host refused write: {str(exc)[:200]}")
            continue
        try:
            with open(dest, "rb") as fh:
                after = fh.read()
        except OSError as exc:
            _fail(rel, "post_verify", f"post-write read failed: {exc}")
            continue
        after_digest = _manifest.sha256_bytes(after)
        if after_digest != entry.sha256:
            _fail(
                rel,
                "post_verify",
                f"post-write digest mismatch "
                f"(expected {entry.sha256[:12]}, got {after_digest[:12]})",
            )
            continue
        files += 1
        total_bytes += len(data)
        if host_bytes is None:
            added += 1
        else:
            changed += 1

    # 6. Deletions: only full manifests, only vs the last verified snapshot.
    deleted = 0
    state_path = _manifest.sync_state_path(workspace, task_id)
    state = _manifest.load_sync_state(state_path)
    if not truncated and state:
        for rel in _manifest.compute_deletions(entries, state):
            try:
                dest = _safe_host_dest(workspace, rel)
            except ValueError as exc:
                _fail(rel, "delete_validate", f"refused: {str(exc)[:200]}")
                continue
            if not _os.path.lexists(dest):
                deleted += 1  # already gone; manifests agree
                continue
            try:
                _os.unlink(dest)
            except FileNotFoundError:
                deleted += 1
            except OSError as exc:
                _fail(rel, "delete", f"delete failed: {exc}")
                continue
            deleted += 1

    if errors:
        head = "; ".join(errors[:5])
        raise _host.SandboxBlockedError(
            f"workspace sync failed: {len(errors)} error(s) — first: {head}"
            + (f" (+{len(errors) - 5} more)" if len(errors) > 5 else "")
        )

    # 7. Persist the verified snapshot ONLY on full success.
    _manifest.save_sync_state(state_path, entries)
    return {
        "ok": True,
        "files": files,
        "bytes": total_bytes,
        "added": added,
        "changed": changed,
        "deleted": deleted,
        "truncated": False,
    }


def _remove_jail_tree(task_id: int, jail_id: str) -> None:
    """Remove the jail tree (new layout + legacy pre-fix layout). Best-effort."""
    base = str(_cfg("FC_CHROOT_BASE", "/srv/firecracker/jails"))
    for candidate in (
        os.path.join(base, "firecracker", jail_id),
        os.path.join(base, jail_id),  # legacy layout (pre-Gate-0-fix RCs)
    ):
        try:
            if os.path.isdir(candidate):
                shutil.rmtree(candidate, ignore_errors=True)
        except Exception:
            pass


def destroy(task_id: int) -> bool:
    """Halt the VM, kill its processes, remove jail/netns. Never raises.

    Returns True ONLY on positive confirmation that nothing for this key
    still runs. Confirmation requires all of:
    - no registry entry remains;
    - no jailer process handle is still running;
    - every positive identity (registry firecracker pid+start, disk pid
      file, owner-recorded pid+start) is PROVEN dead -- absent is not
      enough when a jail/api/owner record shows a VM may have existed;
    - no jailer cmdline still matches this jail id when /proc is
      scannable, and no api socket remains.

    Idempotent: a key with no record, no registry entry and no pid class
    anywhere confirms True and stays True on repeat calls. A stale/reused
    pid (starttime mismatch) is never signalled and never blocks: the
    recorded process is provably gone. A missing/unreadable pid file with
    other on-disk evidence (jail tree, api socket, owner record, jailer
    pattern alive) is UNCONFIRMED (False): crash-before-registration and
    still-booting VMs both land here, never on "success by absence".
    Jail-dir removal alone is never treated as proof.
    """
    task_id = int(task_id)
    jail_id = jail_id_for(task_id)
    with _REG_LOCK:
        vm = _REG.pop(task_id, None)
    # Positive identities captured BEFORE any cleanup: pid files and the
    # jail tree are about to be removed, and their absence afterwards is
    # not evidence of death.
    identities: list[tuple[int, str]] = []
    seen_pids: set[int] = set()

    def _add(pid, start):
        try:
            pid_i = int(pid) if pid else 0
        except (TypeError, ValueError):
            return
        if pid_i <= 0:
            return
        identities.append((pid_i, str(start or "")))
        seen_pids.add(pid_i)

    owner_before = None
    has_record_before = False
    api_before = False
    if vm is not None:
        _add(vm.firecracker_pid, getattr(vm, "firecracker_pid_start", ""))
        has_record_before = True
    try:
        owner_before = _read_owner(task_id)
    except Exception:
        owner_before = None
    if owner_before:
        has_record_before = True
        _add(owner_before.get("firecracker_pid"), owner_before.get("firecracker_pid_start", ""))
    try:
        chroot = (vm.chroot_dir if vm is not None else chroot_dir_for(task_id))
        disk_pid = _read_fc_pid(chroot)
        if disk_pid:
            _add(disk_pid, "")
            has_record_before = True
        try:
            api_before = bool(os.path.exists(api_socket_for(chroot)))
        except OSError:
            api_before = False
        if api_before:
            has_record_before = True
        if os.path.isdir(os.path.dirname(chroot)):
            has_record_before = True
    except Exception:
        pass
    _jailer_ref = vm.jailer_proc if vm is not None else None
    try:
        if vm is not None:
            try:
                _api_put_action(vm.api_socket, "SendCtrlAltDel")
            except Exception:
                pass
            time.sleep(0.5)
            _kill_pid(vm.firecracker_pid or _read_fc_pid(vm.chroot_dir))
            try:
                proc = vm.jailer_proc
                if proc is not None and proc.poll() is None:
                    proc.kill()
            except Exception:
                pass
            # Extra sweep: any jailer/firecracker process for this jail id.
            _kill_task_procs(vm.jail_id)
        else:
            # Orphan path (worker crashed before registry): kill only the
            # positively identified pids -- a reused pid is never signalled.
            for _pid_i, _start in identities:
                _expected = _start
                if not _expected and owner_before:
                    try:
                        if int(owner_before.get("firecracker_pid", 0) or 0) == _pid_i:
                            _expected = str(owner_before.get("firecracker_pid_start", "") or "")
                    except (TypeError, ValueError):
                        pass
                if _expected and _pid_start(_pid_i) != _expected:
                    continue  # recorded process gone; pid reused by another
                _kill_pid(_pid_i)
            _kill_task_procs(jail_id)
    finally:
        # Delegated path first: the daemon owns the jailer/firecracker
        # processes (root) and removes the tree + network as root.
        try:
            if _delegated():
                from app.sandbox import netd_client as _netd

                _netd.destroy_jail(task_id)
        except Exception:
            pass
        try:
            _remove_jail_tree(task_id, jail_id)
        except Exception:
            pass
        try:
            _net.destroy_isolation(task_id)
        except Exception:
            pass
    # Confirmation (after cleanup attempts): fail closed on anything
    # still alive or unprovable.
    with _REG_LOCK:
        if task_id in _REG:
            return False
    try:
        if _jailer_ref is not None and _jailer_ref.poll() is None:
            return False
    except Exception:
        return False
    for _pid_i, _start in identities:
        try:
            alive = _pid_alive(_pid_i, _start)
        except Exception:
            return False
        if alive:
            return False
    # Positive identity evidence required whenever a record existed: an
    # on-disk VM (jail/api/owner) with NO pid captured anywhere cannot be
    # proven dead from file absence, and a live jailer pattern proves a
    # VM may still be booting/running.
    try:
        pattern_alive = _jailer_pattern_alive(jail_id)
    except Exception:
        pattern_alive = None
    if pattern_alive is True:
        return False
    try:
        api_after = bool(os.path.exists(api_socket_for(chroot_dir_for(task_id))))
    except OSError:
        api_after = False
    if api_after:
        return False
    if has_record_before and not identities:
        # A jail/api/owner record existed but no pid identity was ever
        # captured: absence (of pid file, of jailer pattern) cannot prove
        # a possibly-booting VM dead. The jail tree was just removed, so
        # a retry now sees no record and confirms -- idempotent, but only
        # on the SECOND call, never on jail-removal alone.
        return False
    if vm is not None and not identities:
        # Booted-then-stripped registry entry with no pid anywhere: the
        # jailer process handle above is the only positive evidence, and
        # it must already have exited for us to reach here. Without a
        # handle (delegated path) the pattern scan covers it; when /proc
        # is unscannable there is nothing to confirm against.
        if vm.jailer_proc is None and pattern_alive is None:
            return False
    return True




def destroy_agent_vms(task_id: int) -> int:
    """Destroy the snapshot and agent-copy VMs of one task. Never raises.

    Disk-first discovery (persisted jail dirs + owner records naming this
    task as parent) plus this process's registry, so orphans survive a
    worker restart. Only keys provably owned by this task are targeted --
    never another task's VM. Returns the number CONFIRMED destroyed;
    unconfirmed keys are retried by the next call (idempotent) and keep
    quarantine held by their callers.
    """
    tid = int(task_id)
    try:
        records = _discover_vm_records(tid)
    except Exception:
        records = []
    snapshot_key = snapshot_slot_base() + tid
    targets: set[int] = {snapshot_key}
    for rec in records:
        key = int(rec.get("key", -1))
        if key <= 0 or key == tid:
            continue
        if rec.get("has_record") or rec.get("in_registry"):
            targets.add(key)
        elif key == snapshot_key:
            targets.add(key)
    destroyed = 0
    for key in sorted(targets):
        try:
            result = destroy(key)
            # Real destroy() returns bool. ``is not False`` keeps the count
            # honest (False = unconfirmed) without penalising fakes that
            # return None on success.
            if result is not False:
                destroyed += 1
        except Exception:
            continue
    return destroyed




def _owner_reclaimable(owner: dict | None, *, stale_s: int) -> bool:
    """Decide whether an on-disk VM may be reclaimed by THIS process.

    Never trusts the local `_REG` (another worker's live VM is absent from
    it by design). Reclaim requires ALL of:
    - an owner record exists and names THIS host (foreign hosts are never
      touched; only the per-host manager reaps its own VMs);
    - the owner process is dead (pid liveness + start-identity against
      pid reuse; unknown platform counts as dead only with a very stale
      heartbeat, see below);
    - the heartbeat is older than `stale_s`;
    - the task row is NOT RUNNING with a live lease (a live lease always
      wins; an unreachable database counts as unknown and then requires
      both a dead pid AND a heartbeat older than the VM runtime cap).
    """
    if not owner:
        return False
    try:
        if str(owner.get("host", "")) != _local_host():
            return False
        pid = int(owner.get("pid", 0) or 0)
        heartbeat = float(owner.get("heartbeat", 0) or 0)
    except (TypeError, ValueError):
        return False
    now = time.time()
    heartbeat_age = now - heartbeat if heartbeat > 0 else float("inf")
    if heartbeat_age < 0:
        return False  # clock skew: never reap
    alive = _pid_alive(pid, str(owner.get("pid_start", "") or ""))
    lease = _db_lease_live(int(owner.get("task_id", -1)))
    if lease is True:
        return False  # live lease always protects the VM
    if lease is False:
        return (not alive) and heartbeat_age >= stale_s
    # Database unknown: conservatively require dead pid AND a heartbeat
    # older than the VM runtime cap (not just the stale threshold).
    try:
        cap = vm_max_runtime_s()
    except Exception:
        cap = 1500
    return (not alive) and heartbeat_age >= max(stale_s, cap)


def destroy_orphans(*, max_runtime_s: int | None = None) -> int:
    """Reclaim crashed/overstayed VMs. Returns the number cleaned.

    Multiprocess-safe (unlike a pure in-memory sweep):
    1. Overstays: live `_REG` VMs older than FC_VM_MAX_RUNTIME_S — these
       entries are owned by THIS process by construction, so destroy()
       is safe for them.
    2. Crash orphans: jail dirs on disk whose durable owner record proves
       the owner is dead AND stale (see _owner_reclaimable). A live VM
       owned by another worker/host is never touched merely because it
       is absent from this process's registry.
    Never raises. Call ONLY from the sandbox host's manager/worker process
    (same host as the VMs), never from a foreign host or the generic API
    tier — foreign-host records are skipped by construction.
    """
    cleaned = 0
    try:
        limit = int(max_runtime_s) if max_runtime_s is not None else vm_max_runtime_s()
    except (TypeError, ValueError):
        limit = 1500
    try:
        stale_s = int(max_runtime_s) if max_runtime_s is not None else _owner_stale_s()
    except (TypeError, ValueError):
        stale_s = 900
    now = time.monotonic()
    # Mode 1: reap overstayed live VMs owned by THIS process first.
    overstayed: list[int] = []
    with _REG_LOCK:
        for tid, vm in list(_REG.items()):
            try:
                if now - vm.created_mono > limit:
                    overstayed.append(int(tid))
            except Exception:
                continue
    for tid in overstayed:
        try:
            destroy(tid)
            cleaned += 1
        except Exception:
            continue
    # Mode 2: on-disk jail dirs with a provably dead owner (this host only).
    base = str(_cfg("FC_CHROOT_BASE", "/srv/firecracker/jails") or "")
    seen: set[int] = set()
    for parent in (os.path.join(base, "firecracker"), base):
        try:
            names = os.listdir(parent)
        except OSError:
            continue
        for name in names:
            if not name.startswith("task-"):
                continue
            suffix = name.split("task-", 1)[1]
            if not suffix.isdigit():
                continue
            tid = int(suffix)
            if tid in seen:
                continue
            seen.add(tid)
            with _REG_LOCK:
                if tid in _REG:
                    continue  # live in THIS process: not an orphan
            try:
                if not _owner_reclaimable(_read_owner(tid), stale_s=stale_s):
                    continue
                # Kill anything still running for this jail, then remove it.
                try:
                    _kill_pid(_read_fc_pid(chroot_dir_for(tid)))
                except Exception:
                    pass
                _kill_task_procs(jail_id_for(tid))
                _remove_jail_tree(tid, jail_id_for(tid))
                try:
                    # Delegated path: root-owned procs/tree need the daemon.
                    if _delegated():
                        from app.sandbox import netd_client as _netd

                        _netd.destroy_jail(tid)
                except Exception:
                    pass
                try:
                    _net.destroy_isolation(tid)
                except Exception:
                    pass
                cleaned += 1
            except Exception:
                continue
    return cleaned


def _cleanup_partial(task_id: int) -> None:
    """Remove a half-provisioned jail + its network. Never raises."""
    try:
        _kill_task_procs(jail_id_for(task_id))
    except Exception:
        pass
    try:
        if _delegated():
            from app.sandbox import netd_client as _netd

            _netd.destroy_jail(task_id)
    except Exception:
        pass
    try:
        _remove_jail_tree(task_id, jail_id_for(task_id))
    except Exception:
        pass
    try:
        _net.destroy_isolation(task_id)
    except Exception:
        pass


def _task_id_from_workspace(workspace: str) -> int | None:
    """The VM key for a workspace: canonical task, agent copy or snapshot."""
    fields = vm_id_fields(workspace)
    return fields[0] if fields else None


def agent_vm_preflight() -> tuple[bool, str]:
    """Whether this host can boot one microVM per agent workspace.

    Deliberately strict and fail-closed: the multi-agent Firecracker path is
    only enabled after this returns True on the real host, so an unsupported
    host refuses (BLOCKED) instead of degrading to the host sandbox.
    """
    if os.name == "nt":
        return False, "Windows has no KVM (run on the dedicated Linux/KVM host)"
    if not os.path.exists("/dev/kvm"):
        return False, "/dev/kvm is missing or not accessible"
    try:
        _images.require_artifacts()
    except Exception as exc:
        return False, f"firecracker artifacts unavailable: {exc}"
    if agent_slot_base() + _AGENT_RUN_SPAN > _MAX_VM_ID:
        return False, "FC_AGENT_VM_ID_BASE leaves no room for per-agent VM ids"
    if snapshot_slot_base() > _MAX_VM_ID:
        return False, "the snapshot VM id range is out of bounds"
    try:
        delegated = _delegated()
    except Exception:
        delegated = False
    if not delegated:
        try:
            privileged = bool(hasattr(os, "geteuid") and os.geteuid() == 0)
        except Exception:
            privileged = False
        if not privileged:
            return False, (
                "needs fixhub-netd delegation (FC_NETD_SOCKET) or a root-run "
                "sandbox host to create per-VM jails and networks"
            )
    return True, ""


def _run_host_git(workspace: str, *args: str, cap: int = 8000) -> str:
    """Run host git without a shell (Windows-safe) and truncate in Python."""
    import subprocess as _sp

    try:
        proc = _sp.run(
            ["git", *args], cwd=workspace, capture_output=True, text=True,
            timeout=30,
        )
    except (OSError, _sp.TimeoutExpired) as exc:
        return f"ERROR: {exc}"
    out = (proc.stdout or "") + (proc.stderr or "")
    if len(out) > cap:
        out = out[:cap] + f"\n...[truncated {len(out) - cap} bytes]..."
    return f"exit_code: {proc.returncode}\n{out}"


def guest_status_and_diff(workspace: str, *, what: str) -> str:
    """Host-side git status/diff reflecting the guest's current edits.

    Architecture (P1-4): `.git` objects/refs NEVER enter the guest, so git
    cannot run there. Instead the guest working tree is reconciled into
    the trusted host workspace (symlink-safe, sensitive names blocked;
    `.git` untouched) and host git answers from the authoritative repo.
    Push-capable credentials live only on the host and are never sent to
    the guest. Raises SandboxBlockedError when there is no live VM or the
    listing transport fails (fail closed, never stale output).
    """
    task_id = _task_id_from_workspace(workspace)
    if task_id is None:
        raise _host.SandboxBlockedError(
            "firecracker backend requires a task workspace (task-<id>)"
        )
    synced = sync_guest_to_host(task_id=task_id, workspace=workspace)
    notice = ""
    if synced.get("truncated"):
        # Fail-visible: a capped reconcile must never present a partial
        # tree as the complete guest state.
        notice = (
            "[warning: guest result sync hit transfer caps "
            f"({synced['files']} files, {synced['bytes']} bytes); "
            "status/diff below may be partial]\n"
        )
    if what == "status":
        return notice + _run_host_git(workspace, "status", "--porcelain=v1", "-uall")
    if what == "diff":
        stat = _run_host_git(workspace, "diff", "--stat", cap=4000)
        diff = _run_host_git(workspace, "diff", cap=16000)
        return f"{notice}{stat}\n{diff}"
    raise ValueError(f"unknown git view: {what}")


class FirecrackerBackend:
    """`firecracker` backend: real microVMs, fail-closed, no host fallback."""

    name = "firecracker"

    def _task_id_from_workspace(self, workspace: str) -> int | None:
        return _task_id_from_workspace(workspace)

    def _ensure_vm(self, workspace: str):
        task_id = self._task_id_from_workspace(workspace)
        if task_id is None:
            raise _host.SandboxBlockedError(
                "firecracker backend requires a task workspace (task-<id>)"
            )
        with _REG_LOCK:
            vm = _REG.get(task_id)
        if vm is not None and vm.ready:
            return vm
        return provision(task_id, workspace)

    def run_command(self, workspace: str, command: str, timeout_s=None, cwd=".", is_cancelled=None):
        from app.sandbox.backend import ExecResult as _ExecResult

        if not workspace or not os.path.isdir(workspace):
            raise _host.SandboxBlockedError("sandbox unavailable: workspace does not exist")
        vm = self._ensure_vm(workspace)
        out = exec_in_guest(
            vm.task_id, command=command, cwd=cwd or ".", timeout_s=timeout_s,
            is_cancelled=is_cancelled,
        )
        return _ExecResult(
            exit_code=out["exit_code"],
            stdout=out["stdout"],
            stderr=out["stderr"],
            truncated=out["truncated"],
            duration_ms=out["duration_ms"],
            timed_out=out["timed_out"],
            cancelled=bool(out.get("cancelled", False)),
            cancelled_uncertain=bool(out.get("cancelled_uncertain", False)),
            cwd=out["cwd"],
        )

    def destroy(self, workspace: str) -> None:
        task_id = self._task_id_from_workspace(workspace)
        if task_id is not None:
            destroy(task_id)

    def sync_to_host(self, workspace: str) -> dict:
        """Reconcile this VM's guest tree onto its host workspace copy.

        A multi-agent patch is computed from the HOST copy, so the guest's edits
        must be transferred back before extraction. Fail-closed: a transfer
        problem raises instead of producing an empty patch.
        """
        vm_id = self._task_id_from_workspace(workspace)
        if vm_id is None:
            raise _host.SandboxBlockedError(
                "firecracker backend requires a task, agent or snapshot workspace"
            )
        return sync_guest_to_host(task_id=vm_id, workspace=workspace)

    # --- File ops over vsock (guest is authoritative when this backend is active) ---
    def _guest_call(self, workspace: str, request: dict, timeout_s: int = 30) -> dict:
        vm = self._ensure_vm(workspace)
        client = _guest.VsockClient(uds_path=os.path.join(vm.chroot_dir, "v.sock"), port=_GUEST_AGENT_PORT)
        try:
            return client.call(request, timeout_s=timeout_s)
        except Exception as exc:
            raise _host.SandboxBlockedError(f"guest file op failed: {exc}")

    def read_file(self, workspace: str, path: str) -> str:
        from app.sandbox import sandbox as _s

        req = _guest.build_request(op="read", cwd=".", timeout_s=15)
        req["path"] = path
        resp = self._guest_call(workspace, req, timeout_s=20)
        if resp.get("error"):
            return f"ERROR: {resp['error']}"
        return _s.redact(str(resp.get("content", "")))

    def write_file(self, workspace: str, path: str, content: str) -> str:
        req = _guest.build_request(op="write", cwd=".", timeout_s=30)
        req["path"] = path
        req["content"] = content
        resp = self._guest_call(workspace, req, timeout_s=35)
        if resp.get("error"):
            return f"ERROR: {resp['error']}"
        return f"WROTE {path} ({len(content)} bytes)"

    def list_directory(self, workspace: str, path: str = ".") -> str:
        req = _guest.build_request(op="list", cwd=".", timeout_s=15)
        req["path"] = path
        resp = self._guest_call(workspace, req, timeout_s=20)
        if resp.get("error"):
            return f"ERROR: {resp['error']}"
        entries = resp.get("entries", [])
        if not entries:
            return "(empty directory)"
        return "\n".join(str(e) for e in entries[:500])

    def search_code(self, workspace: str, pattern: str) -> str:
        # Regex search executes INSIDE the guest (rg/grep on guest FS).
        vm = self._ensure_vm(workspace)
        client = _guest.VsockClient(uds_path=os.path.join(vm.chroot_dir, "v.sock"), port=_GUEST_AGENT_PORT)
        # Quote pattern safely: argv path avoids shell injection.
        req = _guest.build_request(
            op="exec", cwd=".", argv=["sh", "-c", "rg --no-heading --line-number --max-count 40 -e \"$0\" . || grep -rn --exclude-dir=.git -m 40 -e \"$0\" .", pattern],
            timeout_s=30,
        )
        try:
            resp = client.call(req, timeout_s=35)
        except Exception as exc:
            raise _host.SandboxBlockedError(f"guest search failed: {exc}")
        from app.sandbox import sandbox as _s

        out = str(resp.get("stdout", "")).strip() or "(no matches)"
        return _s.redact(out)
