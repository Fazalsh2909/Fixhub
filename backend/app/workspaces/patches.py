"""Patch extraction from an agent workspace.

An agent copy has no `.git`. The patch is computed with the CANONICAL
repository's object store and a temporary index file, so:

- the canonical index and HEAD are never touched,
- the diff is relative to the canonical HEAD (a known base commit),
- new, modified and deleted files are all represented.

`git add -A` here only writes the temporary index, which is deleted afterwards.
"""

from __future__ import annotations

import os
import re
import subprocess
import tempfile
from dataclasses import dataclass, field

from app.config import settings

# The baseline commit is an internal, unreferenced object. Its identity is
# supplied explicitly so patch extraction never depends on a developer's global
# or repository git config (CI runners have neither).
_BASELINE_IDENTITY = (
    "-c",
    "user.name=FixHub Agents",
    "-c",
    "user.email=agents@fixhub.invalid",
)

_MAX_PATCH_BYTES = 400_000
_HUNK_RE = re.compile(r"^diff --git a/(.+?) b/(.+)$", re.MULTILINE)


class PatchError(RuntimeError):
    """The patch could not be produced. Never silently treated as empty."""


@dataclass
class PatchResult:
    text: str = ""
    files: list[str] = field(default_factory=list)
    deleted: list[str] = field(default_factory=list)
    base_commit: str = ""
    error: str = ""

    @property
    def ok(self) -> bool:
        return not self.error

    @property
    def is_empty(self) -> bool:
        return not self.files

    def to_dict(self) -> dict:
        return {
            "files": list(self.files),
            "deleted": list(self.deleted),
            "base_commit": self.base_commit,
            "error": self.error,
            "bytes": len(self.text.encode("utf-8")),
        }


def _git(canonical: str, work_tree: str, args: list[str], index_file: str, stdin: str = ""):
    env = os.environ.copy()
    env["GIT_INDEX_FILE"] = index_file
    # Keep the repository's own config (user identity, autocrlf) out of it.
    env.setdefault("GIT_TERMINAL_PROMPT", "0")
    cmd = [
        "git",
        f"--git-dir={os.path.join(canonical, '.git')}",
        f"--work-tree={work_tree}",
        *args,
    ]
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=180,
        env=env,
        input=stdin,
    )


def base_commit(canonical: str) -> str:
    proc = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=canonical,
        capture_output=True,
        text=True,
        timeout=30,
    )
    return proc.stdout.strip() if proc.returncode == 0 else ""


def workspace_baseline(canonical: str) -> str:
    """A dangling commit representing the CURRENT working tree of `canonical`.

    Patches must be relative to the tree the canonical workspace is in right
    now, not to HEAD: after a first agent's patch is integrated, HEAD has not
    moved, so diffing a second agent against HEAD would re-emit the first
    agent's changes and fail to apply.

    HEAD, the real index and the working tree are untouched: the tree object is
    written through a temporary index and the commit is unreferenced (git may
    prune it later, which is harmless — it is used within seconds).
    """
    git_dir = os.path.join(canonical, ".git")
    if not os.path.isdir(git_dir):
        return ""
    fd, index_file = tempfile.mkstemp(prefix="fixhub-base-")
    os.close(fd)
    try:
        os.unlink(index_file)
        add = _git(canonical, canonical, ["add", "-A", "--", "."], index_file)
        if add.returncode != 0:
            return ""
        tree = _git(canonical, canonical, ["write-tree"], index_file)
        if tree.returncode != 0 or not tree.stdout.strip():
            return ""
        head = _git(canonical, canonical, ["rev-parse", "HEAD"], index_file)
        parent = (head.stdout or "").strip()
        args = [*_BASELINE_IDENTITY, "commit-tree", tree.stdout.strip()]
        if parent:
            args += ["-p", parent]
        args += ["-m", "fixhub agent baseline"]
        commit = _git(canonical, canonical, args, index_file)
        if commit.returncode != 0:
            return ""
        return (commit.stdout or "").strip()
    finally:
        try:
            if os.path.exists(index_file):
                os.unlink(index_file)
        except OSError:
            pass


def extract(
    canonical: str, agent_workspace: str, *, base: str | None = None
) -> PatchResult:
    """Produce a unified diff of everything the agent changed.

    Returns a PatchResult with an `error` instead of raising for the common
    failures (missing repo, git unavailable); callers must treat a non-empty
    `error` as "no verified patch".
    """
    head = base_commit(canonical)
    if not head:
        return PatchResult(error="canonical workspace is not a git repository")
    if not os.path.isdir(agent_workspace):
        return PatchResult(error="agent workspace is missing", base_commit=head)
    # Diff against the canonical tree as it is NOW (see workspace_baseline).
    # Falling back to HEAD here would silently re-emit another agent's already
    # integrated change as a brand-new file, which then fails to apply, so a
    # baseline that cannot be computed is an error, not a downgrade.
    base_ref = base or workspace_baseline(canonical)
    if not base_ref:
        return PatchResult(
            error="could not compute the workspace baseline for patch extraction",
            base_commit=head,
        )
    fd, index_file = tempfile.mkstemp(prefix="fixhub-index-")
    os.close(fd)
    try:
        os.unlink(index_file)  # git wants to create it itself
        add = _git(canonical, agent_workspace, ["add", "-A", "--", "."], index_file)
        if add.returncode != 0:
            return PatchResult(
                error=f"git add failed: {(add.stderr or add.stdout)[-400:]}".strip(),
                base_commit=head,
            )
        names = _git(
            canonical,
            agent_workspace,
            ["diff", "--cached", "--name-status", base_ref, "--"],
            index_file,
        )
        diff = _git(
            canonical,
            agent_workspace,
            ["diff", "--cached", "--binary", base_ref, "--"],
            index_file,
        )
        if diff.returncode != 0:
            return PatchResult(
                error=f"git diff failed: {(diff.stderr or diff.stdout)[-400:]}".strip(),
                base_commit=base,
            )
        files: list[str] = []
        deleted: list[str] = []
        for line in (names.stdout or "").splitlines():
            parts = line.split("\t")
            if len(parts) < 2:
                continue
            status, path = parts[0], parts[-1]
            path = path.strip()
            if not path or path.startswith(".git/"):
                continue
            if status.startswith("D"):
                deleted.append(path)
            files.append(path)
        text = diff.stdout or ""
        if len(text.encode("utf-8")) > _MAX_PATCH_BYTES:  # noqa: PLR2004
            return PatchResult(
                error=(
                    "patch exceeds the per-assignment limit "
                    f"({_MAX_PATCH_BYTES} bytes); split the assignment"
                ),
                base_commit=base,
            )
        return PatchResult(
            text=text, files=files, deleted=deleted, base_commit=base
        )
    finally:
        try:
            if os.path.exists(index_file):
                os.unlink(index_file)
        except OSError:
            pass


def files_in_patch(patch_text: str) -> list[str]:
    """Every path mentioned by a diff header (both sides of a rename)."""
    seen: list[str] = []
    for match in _HUNK_RE.finditer(patch_text or ""):
        for path in match.groups():
            value = path.strip().replace("\\", "/")
            if value and value not in seen:
                seen.append(value)
    return seen


def validate_patch_text(patch_text: str) -> list[str]:
    """Structural validation before anything is applied. Returns problems."""
    problems: list[str] = []
    text = patch_text or ""
    if not text.strip():
        return ["patch is empty"]
    if len(text.encode("utf-8")) > _MAX_PATCH_BYTES:
        problems.append("patch is larger than the per-assignment limit")
    if "\x00" in text:
        problems.append("patch contains NUL bytes")
    for path in files_in_patch(text):
        if path.startswith("/") or ".." in path.split("/"):
            problems.append(f"patch references a path outside the repository: {path}")
        if path == ".git" or path.startswith(".git/"):
            problems.append("patch attempts to modify git metadata")
    if problems:
        return problems
    limit = int(getattr(settings, "VERIFICATION_DIFF_MAX_BYTES", 400_000))
    if len(text.encode("utf-8")) > limit:
        problems.append("patch exceeds VERIFICATION_DIFF_MAX_BYTES")
    return problems
