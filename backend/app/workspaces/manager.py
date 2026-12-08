"""Agent workspaces: copies that can be thrown away.

Design constraints that shaped this module:

- Agent directories must live OUTSIDE the canonical workspace (`task-<id>`),
  otherwise an agent's edits would show up as untracked files in the very `git
  add -A` that publishes the task.
- A copy excludes `.git` (history is shared with the canonical repo, read-only)
  and heavy ignored directories. `ensure_tracked_files` then restores any
  tracked file the ignore list removed, so a reported deletion is always a real
  agent deletion and never a copy artifact.
- Copies are disposable: a crashed agent leaves at most a directory that the
  lease cleanup removes.

The canonical workspace is never opened for writing here.
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess

from app.config import settings

# Directories that are ignored by every real repository and expensive to copy.
# `.git` is excluded on purpose: patches are computed against the canonical
# repository with a temporary index (see workspaces/patches.py).
_COPY_IGNORE = shutil.ignore_patterns(
    ".git",
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    ".pytest_cache",
    ".ruff_cache",
    ".mypy_cache",
    ".next",
    "dist",
    "build",
    "coverage",
    ".coverage",
    "graphify-out",
    ".archify",
    "*.pyc",
)


def _on_rm_error(func, path: str, _exc_info) -> None:
    try:
        os.chmod(path, stat.S_IWRITE)
    except OSError:
        pass
    try:
        func(path)
    except OSError:
        pass


def root() -> str:
    return os.path.abspath(settings.WORKSPACE_ROOT)


def task_root(task_id: int) -> str:
    return os.path.join(root(), ".agents", f"task-{int(task_id)}")


def agent_dir(task_id: int, run_id: int | str) -> str:
    return os.path.join(task_root(task_id), f"run-{run_id}")


def snapshot_dir(task_id: int) -> str:
    return os.path.join(task_root(task_id), "snapshot")


def _tracked_files(canonical: str) -> list[str]:
    proc = subprocess.run(
        ["git", "ls-files", "-z"],
        cwd=canonical,
        capture_output=True,
        text=True,
        timeout=60,
    )
    if proc.returncode != 0:
        return []
    return [p for p in proc.stdout.split("\0") if p]


def ensure_tracked_files(canonical: str, target: str) -> list[str]:
    """Restore tracked files missing from a copy. Returns the restored paths.

    Copying with an ignore list can drop a tracked path (a repository that
    commits `dist/` or `build/`). Restoring them means the patch computed later
    reports only what the agent actually changed.
    """
    restored: list[str] = []
    for rel in _tracked_files(canonical):
        src = os.path.join(canonical, rel)
        dst = os.path.join(target, rel)
        if os.path.exists(dst) or not os.path.isfile(src):
            continue
        os.makedirs(os.path.dirname(dst) or target, exist_ok=True)
        try:
            shutil.copy2(src, dst)
            restored.append(rel)
        except OSError:
            continue
    return restored


def prepare(canonical: str, *, task_id: int, run_id: int | str) -> str:
    """Create a fresh, complete working copy of `canonical` for one run."""
    if not os.path.isdir(canonical):
        raise ValueError(f"canonical workspace does not exist: {canonical}")
    target = agent_dir(task_id, run_id)
    if os.path.exists(target):
        shutil.rmtree(target, onerror=_on_rm_error)
    os.makedirs(os.path.dirname(target), exist_ok=True)
    shutil.copytree(canonical, target, ignore=_COPY_IGNORE, symlinks=True)
    ensure_tracked_files(canonical, target)
    return target


def prepare_snapshot(canonical: str, *, task_id: int, rebuild: bool = False) -> str:
    """One immutable-within-a-run copy shared by all read-only agents.

    Read-only agents cannot write through the tool layer, so sharing this copy
    is safe by construction; anything a shell command mutates is still
    discarded with the snapshot.
    """
    target = snapshot_dir(task_id)
    if os.path.isdir(target) and not rebuild:
        return target
    if os.path.isdir(target):
        shutil.rmtree(target, onerror=_on_rm_error)
    if not os.path.isdir(canonical):
        raise ValueError(f"canonical workspace does not exist: {canonical}")
    os.makedirs(os.path.dirname(target), exist_ok=True)
    shutil.copytree(canonical, target, ignore=_COPY_IGNORE, symlinks=True)
    ensure_tracked_files(canonical, target)
    return target


def cleanup(path: str) -> None:
    """Best-effort removal of one agent directory. Never raises."""
    if not path or not os.path.isdir(path):
        return
    base = os.path.abspath(os.path.join(root(), ".agents"))
    target = os.path.abspath(path)
    if os.path.commonpath([base, target]) != base:
        return  # never delete outside the agent area
    try:
        shutil.rmtree(target, onerror=_on_rm_error)
    except Exception:
        pass


def cleanup_task(task_id: int) -> None:
    """Remove every agent directory and snapshot for a task. Never raises."""
    cleanup(task_root(task_id))
