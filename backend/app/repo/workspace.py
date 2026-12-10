"""Task workspace: isolated per-task clone. Agent tools operate ONLY here.

Phase 1 supports local path / git URL clones. GitHub App token clones are
added in the GitHub phase; token is embedded in the clone URL and never logged.
"""
from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
import time
import uuid

from app.config import settings


class WorkspaceError(RuntimeError):
    pass


# scheme://user:pass@  — keep the username (context), redact the password.
_URL_CRED_RE = re.compile(
    r"(?P<scheme>[a-zA-Z][\w+.-]*)://(?P<user>[^/@\s:]+):(?P<pass>[^@\s/]+)@"
)
# scheme://bare-user@  (no password) — over-redact the whole userinfo; the
# pattern excludes ':' so an already-redacted `user:***@` is never re-hit.
_URL_BARE_USER_RE = re.compile(
    r"(?P<scheme>[a-zA-Z][\w+.-]*)://(?P<userinfo>[^/@\s:]+)@"
)


def redact_url_credentials(text: str) -> str:
    """Strip credentials from URLs embedded in error text.

    `git clone` echoes the source URL in failure stderr; when the source is
    the installation-token clone URL (`.../x-access-token:<ghs_...>@github`)
    the raw token must never reach `task.error`, which the browser can read.
    """
    if not text:
        return text or ""
    text = _URL_CRED_RE.sub(r"\g<scheme>://\g<user>:***@", text)
    return _URL_BARE_USER_RE.sub(r"\g<scheme>://***@", text)


def _on_rm_error(func, path: str, _exc_info) -> None:
    """Windows-robust removal: git packfiles are often read-only/locked."""
    try:
        os.chmod(path, stat.S_IWRITE)
    except OSError:
        pass
    try:
        func(path)
    except OSError:
        pass


def _rmtree(path: str, *, retries: int = 3) -> bool:
    """Remove a tree, retrying transient Windows locks. Returns True if gone."""
    for attempt in range(retries):
        if not os.path.exists(path):
            return True
        shutil.rmtree(path, onerror=_on_rm_error)
        if not os.path.exists(path):
            return True
        time.sleep(0.5 * (attempt + 1))
    return not os.path.exists(path)


def workspace_path(task_id: int | str) -> str:
    root = os.path.abspath(settings.WORKSPACE_ROOT)
    return os.path.join(root, f"task-{task_id}")


# --- Workspace quarantine (cancellation-uncertain safety) -------------------
# A cancelled/timed-out/transport-uncertain execution may leave an old
# process able to modify its workspace. While termination or VM destruction
# is not confirmed, the workspace is QUARANTINED: a durable marker file
# (sibling of the workspace dir, so removing the dir can never remove the
# marker) blocks create/clone/destroy until the owner destroys the VM /
# confirms termination and releases the marker. Idempotent: repeated
# quarantine/release calls are safe.
_QUARANTINE_SUFFIX = ".quarantined.json"
_TASK_DIR_RE = re.compile(r"task-(\d+)")


def quarantine_path(task_id: int | str) -> str:
    root = os.path.abspath(settings.WORKSPACE_ROOT)
    return os.path.join(root, f"task-{task_id}{_QUARANTINE_SUFFIX}")


def is_quarantined(task_id: int | str) -> bool:
    return os.path.exists(quarantine_path(task_id))


def quarantine_workspace(task_id: int | str, reason: str = "", *, kind: str = "active") -> str:
    """Mark a task workspace unsafe for reuse. Returns the marker path.

    `kind` is "active" for markers written while an execution may still be
    alive, "stale" for markers written by finalizing a task that never
    started (no execution resources). Operators can tell the two apart via
    quarantine_info(); a stale marker releases as soon as cleanup confirms
    no VM lives, an active one needs full destroy confirmation.
    """
    import json as _json

    path = quarantine_path(task_id)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    payload = {
        "task_id": str(task_id),
        "reason": (reason or "cancellation uncertain")[:500],
        "created_at": time.time(),
        "kind": (kind or "active")[:32],
    }
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        _json.dump(payload, fh)
    os.replace(tmp, path)
    return path


def quarantine_info(task_id: int | str) -> dict | None:
    """Full marker payload {task_id, reason, created_at, kind} or None.

    `kind` classifies the marker for operators: "active" (written during a
    live run's recovery/cancel path) vs "stale" (written by a forced stop of
    a task that never started). A stale marker can be released by simply
    re-running cleanup once no VM lives; an active one needs the full
    destroy-confirm sequence. Reads never raise.
    """
    try:
        import json as _json

        with open(quarantine_path(task_id), "r", encoding="utf-8") as fh:
            data = _json.load(fh)
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    return None


def quarantine_reason(task_id: int | str) -> str:
    try:
        import json as _json

        with open(quarantine_path(task_id), "r", encoding="utf-8") as fh:
            return str(_json.load(fh).get("reason", "") or "")
    except Exception:
        return ""


def release_workspace_quarantine(task_id: int | str) -> bool:
    """Release quarantine. ONLY call after termination/destruction confirmed."""
    try:
        os.remove(quarantine_path(task_id))
    except OSError:
        pass
    return not os.path.exists(quarantine_path(task_id))


def task_id_for_workspace_path(workspace: str) -> str | None:
    """Last `task-<id>` component of a workspace path (agent copies nest
    under `task-<id>/run-<r>`, so the LAST match is the owning task)."""
    parts = [p for p in str(workspace or "").replace("\\", "/").split("/") if p]
    for part in reversed(parts):
        m = _TASK_DIR_RE.fullmatch(part)
        if m:
            return m.group(1)
    return None


def quarantine_for_workspace(workspace: str, reason: str = "") -> str | None:
    task_id = task_id_for_workspace_path(workspace)
    if task_id is None:
        return None
    return quarantine_workspace(task_id, reason)


def _ensure_workspace_dir(path: str) -> None:
    """Create `path` with an explicit service-group directory mode.

    Tasks #70/#71 failed at publish time (`git add `grep -i` — Permission
    denied`) because workspace dirs inherited the invoking process's umask.
    `mkdir(mode=...)` is still filtered by umask on Linux, so the leaf is
    chmod'ed explicitly afterwards (best-effort: Windows emulates the bits
    and dev/CI run without EPERM issues; a refusal on POSIX surfaces from
    the preflight instead of here — this helper is bootstrap-only).
    """
    os.makedirs(path, exist_ok=True)
    try:
        os.chmod(path, int(getattr(settings, "WORKSPACE_DIR_MODE", 0o770)))
    except (OSError, AttributeError):
        pass


def create_workspace(task_id: int | str) -> str:
    if is_quarantined(task_id):
        raise WorkspaceError(
            f"workspace for task {task_id} is quarantined "
            f"({quarantine_reason(task_id) or 'cancellation uncertain'}); "
            "refusing reuse until termination/destruction is confirmed"
        )
    path = workspace_path(task_id)
    _ensure_workspace_dir(path)
    return path


def destroy_workspace(task_id: int | str) -> bool:
    """Remove the workspace dir. Refuses (returns False) while quarantined:
    a quarantined workspace is released only by cleanup code that first
    confirmed process termination / VM destruction."""
    if is_quarantined(task_id):
        return False
    path = workspace_path(task_id)
    if os.path.isdir(path):
        try:
            return _rmtree(path)
        except Exception:
            return False
    return True


def clone_repo(source: str, task_id: int | str, branch: str = "") -> str:
    """Clone source (local path or URL) into a fresh task workspace. Returns path."""
    if is_quarantined(task_id):
        raise WorkspaceError(
            f"workspace for task {task_id} is quarantined "
            f"({quarantine_reason(task_id) or 'cancellation uncertain'}); "
            "refusing reuse until termination/destruction is confirmed"
        )
    path = workspace_path(task_id)
    if os.path.isdir(path) or os.path.exists(path):
        if not _rmtree(path):
            raise WorkspaceError(f"workspace path already exists and could not be removed: {path}")
    _ensure_workspace_dir(os.path.abspath(settings.WORKSPACE_ROOT))
    cmd = ["git", "clone", "--quiet", source, path]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    if proc.returncode != 0:
        raise WorkspaceError(
            f"clone failed: {redact_url_credentials(proc.stderr)[-500:]}"
        )
    if branch:
        proc = subprocess.run(
            ["git", "checkout", branch], cwd=path, capture_output=True, text=True, timeout=60
        )
        if proc.returncode != 0:
            raise WorkspaceError(f"checkout {branch} failed: {proc.stderr[-500:]}")
    # git created the leaf under the worker's umask; make the mode explicit
    # so the publisher identity can always traverse into the workspace.
    _ensure_workspace_dir(os.path.abspath(path))
    return path


def checkout_ref(path: str, ref: str) -> bool:
    """Checkout a commit SHA (detached HEAD) or branch in an existing workspace.

    Used for CI tasks so the agent sees the exact failing commit instead of
    the default branch. Returns success; callers fall back on False.
    """
    if not ref or not os.path.isdir(path):
        return False
    proc = subprocess.run(
        ["git", "checkout", ref], cwd=path, capture_output=True, text=True, timeout=60
    )
    return proc.returncode == 0


def fetch_ref(path: str, ref: str) -> bool:
    """Fetch one commit/branch from origin, then leave it checked out.

    A plain clone fetches branches, not every reachable commit. CI runs can
    point at a PR head that the clone's refspec did not bring down, so the
    checkout is retried after an explicit fetch. Returns fetch success.
    """
    if not ref or not os.path.isdir(path):
        return False
    proc = subprocess.run(
        ["git", "fetch", "--quiet", "origin", ref],
        cwd=path,
        capture_output=True,
        text=True,
        timeout=120,
    )
    return proc.returncode == 0


def head_sha(path: str) -> str:
    proc = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=path, capture_output=True, text=True, timeout=30
    )
    if proc.returncode != 0:
        return ""
    return proc.stdout.strip()


def run_id() -> str:
    return uuid.uuid4().hex[:8]
