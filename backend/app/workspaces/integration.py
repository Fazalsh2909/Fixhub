"""Apply an approved patch to the canonical workspace.

Order matters and is not negotiable:

1. structural validation (`patches.validate_patch_text`),
2. scope validation (every path inside the assignment's allowed paths),
3. `git apply --check` (no filesystem change),
4. `git apply` only after the check passes.

A failure at any step leaves the canonical tree untouched, so a conflicting or
out-of-scope agent can never half-write the tree FixHub publishes from.
"""

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass, field

from app.workspaces import patches as _patches

_CONFLICT_RE = re.compile(r"error: patch failed: (?P<path>[^:]+):\d+", re.IGNORECASE)


@dataclass
class IntegrationResult:
    ok: bool = False
    files: list[str] = field(default_factory=list)
    conflicts: list[str] = field(default_factory=list)
    error: str = ""
    reason: str = ""
    already_applied: bool = False

    def to_dict(self) -> dict:
        return {
            "ok": self.ok,
            "files": list(self.files),
            "conflicts": list(self.conflicts),
            "error": self.error,
            "reason": self.reason,
            "already_applied": self.already_applied,
        }


def scope_violations(patch_text: str, scope) -> list[str]:
    """Paths in the patch that the assignment's scope does not authorise."""
    return scope.violations(_patches.files_in_patch(patch_text))


def _git_apply(canonical: str, patch_text: str, *, check: bool, reverse: bool = False):
    args = ["git", "apply", "--whitespace=nowarn"]
    if check:
        args.append("--check")
    if reverse:
        args.append("--reverse")
    args.append("-")
    return subprocess.run(
        args,
        cwd=canonical,
        capture_output=True,
        text=True,
        timeout=180,
        input=patch_text,
        env={**__import__("os").environ, "GIT_TERMINAL_PROMPT": "0"},
    )


def apply_patch(canonical: str, patch_text: str, *, scope=None) -> IntegrationResult:
    """Validate and apply one patch. Never raises for a normal rejection."""
    problems = _patches.validate_patch_text(patch_text)
    if problems:
        return IntegrationResult(error="; ".join(problems[:3]), reason="invalid_patch")
    if scope is not None:
        violations = scope_violations(patch_text, scope)
        if violations:
            return IntegrationResult(
                error="out_of_scope: " + ", ".join(violations[:5]),
                files=violations,
                reason="scope_violation",
            )
    check = _git_apply(canonical, patch_text, check=True)
    if check.returncode != 0:
        detail = (check.stderr or check.stdout or "").strip()
        # Idempotency: a patch that reverses cleanly is already in the tree.
        # That is what makes a resumed task, or a re-dispatched assignment,
        # safe instead of a permanent "conflict".
        reverse = _git_apply(canonical, patch_text, check=True, reverse=True)
        if reverse.returncode == 0:
            return IntegrationResult(
                ok=True,
                files=_patches.files_in_patch(patch_text),
                reason="already_applied",
                already_applied=True,
            )
        conflicts = [m.group("path") for m in _CONFLICT_RE.finditer(detail)]
        reason = "conflict" if conflicts or "patch failed" in detail else "patch_rejected"
        return IntegrationResult(
            error=detail[-600:] or "git apply --check failed",
            conflicts=conflicts,
            reason=reason,
        )
    applied = _git_apply(canonical, patch_text, check=False)
    if applied.returncode != 0:
        detail = (applied.stderr or applied.stdout or "").strip()
        return IntegrationResult(
            error=detail[-600:] or "git apply failed",
            reason="apply_failed",
        )
    return IntegrationResult(
        ok=True, files=_patches.files_in_patch(patch_text), reason="applied"
    )


def workspace_diff(canonical: str, *, paths: list[str] | None = None) -> str:
    """Bounded diff of the canonical workspace (for review context)."""
    args = ["git", "diff", "--binary", "HEAD", "--"]
    if paths:
        args.extend(paths)
    proc = subprocess.run(
        args, cwd=canonical, capture_output=True, text=True, timeout=120
    )
    text = proc.stdout or ""
    limit = 60_000
    if len(text) > limit:
        text = text[:limit] + "\n...[diff truncated]...\n"
    return text


def changed_files(canonical: str) -> list[str]:
    """Repo-relative files with staged, unstaged or untracked changes."""
    proc = subprocess.run(
        ["git", "status", "--porcelain=v1", "-uall"],
        cwd=canonical,
        capture_output=True,
        text=True,
        timeout=60,
    )
    if proc.returncode != 0:
        return []
    out: list[str] = []
    for line in proc.stdout.splitlines():
        if len(line) < 4:
            continue
        path = line[3:].strip()
        if " -> " in path:
            path = path.split(" -> ", 1)[1]
        path = path.strip().strip('"').replace("\\", "/")
        if path and path not in out:
            out.append(path)
    return out
