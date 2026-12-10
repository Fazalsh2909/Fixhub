"""Isolated command execution. Fail-closed: no sandbox -> BLOCKED, never host fallback.

Guarantees:
- every command runs with a fixed cwd INSIDE the task workspace
- wall timeout + output cap
- env scrubbed (no LLM/GitHub secrets inherited by child processes)
- registered secrets redacted from all outputs (never leak to model context)
- destructive-pattern denylist
- path traversal blocked at the resolver (see agent/paths.py)
"""
from __future__ import annotations

import os
import re
import signal
import subprocess
import time
from dataclasses import dataclass

from app.agent.paths import resolve as _resolve_cwd
from app.config import settings

# Conservative denylist: block obviously destructive / exfiltration patterns.
_DENY = [
    r"\brm\s+-rf\s+/(?:\s|$)",
    r"\bmkfs\b",
    r"\bdd\s+",
    r"\bshutdown\b",
    r"\breboot\b",
    r":\(\)\s*\{\s*:\|\:&\s*\}\s*;:",
    r"\bcurl\b.*\|\s*(?:sh|bash)",
    r"\bwget\b.*\|\s*(?:sh|bash)",
    r"\bssh\b",
    r"\bscp\b",
    r">\s*/dev/sd",
]

# Phase 5: scrub the full secret surface from child env (host backend).
# The Firecracker guest never inherits ANY host env (see firecracker.py);
# this list is defense-in-depth for the legacy host path only.
_SCRUB_KEYS = (
    "LLM_API_KEY",
    "LLM_BASE_URL",
    "BYNARA_API_KEY",
    "XKIRO_API_KEY",
    "GITHUB_APP_PRIVATE_KEY",
    "GITHUB_APP_PRIVATE_KEY_PATH",
    "GITHUB_TOKEN",
    "GH_TOKEN",
    "GITHUB_WEBHOOK_SECRET",
    "FIXHUB_CREDENTIAL_ENCRYPTION_KEY",
    "FIXHUB_CREDENTIAL_ENCRYPTION_KEY_PREVIOUS",
    "DATABASE_URL",
    "REDIS_URL",
    "AUTH_COOKIE_NAME",
)


@dataclass
class CommandResult:
    # exit_code is None ONLY on timeout (authoritative success/failure signal).
    exit_code: int | None
    stdout: str
    stderr: str
    truncated: bool = False
    duration_ms: int = 0
    timed_out: bool = False
    cancelled: bool = False
    # Kill/cancel was requested but termination was NOT confirmed (process
    # still alive after kill, or output pipe never closed). Never set
    # `cancelled=True` in that case; the workspace is quarantined instead.
    cancelled_uncertain: bool = False
    cwd: str = "."
    # Backward-compat alias (existing callers/tests use .returncode).
    returncode: int | None = None

    def __post_init__(self) -> None:
        if self.returncode is None:
            self.returncode = self.exit_code if self.exit_code is not None else 124


class SandboxBlockedError(RuntimeError):
    pass


# Secret redaction registry: values registered here (e.g. per-task GitHub
# installation tokens) are scrubbed from every sandbox output so command
# results like `git remote -v` can never leak them into model context.
_REDACTED: list[str] = []


def register_secret(value: str | None) -> None:
    if value and len(value) >= 8 and value not in _REDACTED:
        _REDACTED.append(value)
        del _REDACTED[:-20]


def redact(text: str) -> str:
    for secret in _REDACTED:
        if secret and secret in text:
            text = text.replace(secret, "[REDACTED]")
    return text


def _check_allowed(command: str) -> None:
    for pat in _DENY:
        if re.search(pat, command):
            raise SandboxBlockedError(f"command blocked by sandbox policy: {pat}")


def _scrubbed_env() -> dict:
    env = dict(os.environ)
    for k in _SCRUB_KEYS:
        env.pop(k, None)
    return env


def _is_cancelled_now(is_cancelled) -> bool:
    if is_cancelled is None:
        return False
    try:
        return bool(is_cancelled())
    except Exception:
        return False


def run_command(
    workspace: str,
    command: str,
    timeout_s: int | None = None,
    cwd: str = ".",
    is_cancelled=None,
) -> CommandResult:
    """Run a shell command with a fixed cwd inside the workspace.

    `cwd` is repository-relative and resolved through the shared jail;
    anything outside the workspace root raises SandboxBlockedError.
    Raises SandboxBlockedError on policy hit. Never falls back to host exec.
    """
    if not workspace or not os.path.isdir(workspace):
        raise SandboxBlockedError("sandbox unavailable: workspace does not exist")
    try:
        run_dir = _resolve_cwd(workspace, (cwd or ".").strip() or ".")
    except ValueError as exc:
        raise SandboxBlockedError(str(exc))
    if not os.path.isdir(run_dir):
        raise SandboxBlockedError(f"cwd is not a directory: {cwd}")
    _check_allowed(command)
    timeout = timeout_s or settings.COMMAND_TIMEOUT_S
    started = time.monotonic()
    group_kwargs: dict = (
        {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt"
        else {"start_new_session": True}
    )
    # NOTE: OSError from Popen (e.g. bad cwd race) propagates like before so
    # the tool layer reports ERROR instead of crashing the loop.
    proc = subprocess.Popen(
        command,
        shell=True,
        cwd=run_dir,
        env=_scrubbed_env(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        **group_kwargs,
    )
    cancelled = False
    cancel_uncertain = False
    try:
        if is_cancelled is None:
            out, err = proc.communicate(timeout=timeout)
        else:
            # Poll the cancel check while the script runs. On cancel, kill
            # the whole process group at once (same kill as the timeout
            # path) so a background writer dies with the script and can
            # never write to the workspace later.
            deadline_s = time.monotonic() + float(timeout)
            while True:
                remaining = deadline_s - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(command, timeout)
                try:
                    out, err = proc.communicate(timeout=min(0.25, remaining))
                    break
                except subprocess.TimeoutExpired:
                    if _is_cancelled_now(is_cancelled):
                        killed = _kill_tree(proc.pid)
                        try:
                            out, err = proc.communicate(timeout=10)
                        except Exception:
                            out, err = "", ""
                            cancel_uncertain = True
                        if proc.poll() is None:
                            cancel_uncertain = True
                            _kill_tree(proc.pid)
                            try:
                                out, err = proc.communicate(timeout=5)
                            except Exception:
                                pass
                        if not killed and proc.poll() is None:
                            cancel_uncertain = True
                        if cancel_uncertain or proc.poll() is None:
                            _quarantine_workspace_path(workspace, "host process kill unconfirmed after cancel")
                            cancelled = False
                        else:
                            cancelled = True
                        break
    except subprocess.TimeoutExpired:
        # Kill the whole process TREE: orphaned grandchildren inherit the
        # pipes, and reaping output would otherwise block until THEY exit
        # (Windows pipe-inheritance deadlock — timeouts became unenforceable).
        _kill_tree(proc.pid)
        timeout_uncertain = False
        try:
            out, err = proc.communicate(timeout=10)
        except Exception:
            out, err = "", ""
            timeout_uncertain = True
            _kill_tree(proc.pid)
            try:
                out, err = proc.communicate(timeout=5)
            except Exception:
                pass
        if proc.poll() is None:
            timeout_uncertain = True
        if timeout_uncertain:
            _quarantine_workspace_path(workspace, "host process kill unconfirmed after timeout")
        duration_ms = int((time.monotonic() - started) * 1000)
        return CommandResult(
            exit_code=None,
            stdout=redact(_cap(out or "")),
            stderr=redact(_cap(err or "")) + ("\n[TIMEOUT_UNCERTAIN] termination not confirmed; workspace quarantined" if timeout_uncertain else "\n[TIMEOUT]"),
            truncated=True,
            duration_ms=duration_ms,
            timed_out=True,
            cancelled=False,
            cancelled_uncertain=timeout_uncertain,
            cwd=cwd,
        )

    duration_ms = int((time.monotonic() - started) * 1000)
    cap = settings.TOOL_OUTPUT_MAX_BYTES
    truncated = len(out or "") + len(err or "") > cap
    if cancel_uncertain:
        return CommandResult(
            exit_code=None,
            stdout=redact(_cap(out or "")),
            stderr=redact(_cap(err or "")) + "\n[CANCELLED_UNCERTAIN] termination not confirmed; workspace quarantined",
            truncated=True,
            duration_ms=duration_ms,
            timed_out=False,
            cancelled=False,
            cancelled_uncertain=True,
            cwd=cwd,
        )
    if cancelled:
        return CommandResult(
            exit_code=None,
            stdout=redact(_cap(out or "")),
            stderr=redact(_cap(err or "")) + "\n[CANCELLED]",
            truncated=True,
            duration_ms=duration_ms,
            timed_out=False,
            cancelled=True,
            cwd=cwd,
        )
    return CommandResult(
        exit_code=proc.returncode,
        stdout=redact(_cap(out or "")),
        stderr=redact(_cap(err or "")),
        truncated=truncated,
        duration_ms=duration_ms,
        timed_out=False,
        cwd=cwd,
    )


def _quarantine_workspace_path(workspace: str, reason: str) -> None:
    """Quarantine the owning task workspace (host path). Never raises."""
    try:
        from app.repo.workspace import quarantine_for_workspace

        quarantine_for_workspace(workspace, reason)
    except Exception:
        pass


def _kill_tree(pid: int | None) -> bool:
    """Kill a timed-out/cancelled process TREE. Returns True when the kill
    signal was issued without error (caller still confirms via poll)."""
    if not pid:
        return False
    try:
        if os.name == "nt":
            r = subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)],
                           capture_output=True, timeout=15)
            return getattr(r, "returncode", 1) == 0
        else:
            os.killpg(os.getpgid(pid), signal.SIGKILL)
            return True
    except Exception:
        return False


def _cap(text: str) -> str:
    cap = settings.TOOL_OUTPUT_MAX_BYTES
    if len(text) <= cap:
        return text
    return text[:cap] + f"\n...[truncated {len(text) - cap} bytes]..."


class HostBackend:
    """Phase 5 M0: `host` backend — the pre-Phase-5 subprocess implementation.

    Preserved byte-for-byte for dev/test. Production must NOT select this
    backend (enforced by main._enforce_production_guards).
    """

    name = "host"

    def run_command(
        self,
        workspace: str,
        command: str,
        timeout_s: int | None = None,
        cwd: str = ".",
        is_cancelled=None,
    ):
        return run_command(
            workspace, command, timeout_s=timeout_s, cwd=cwd, is_cancelled=is_cancelled
        )

    def destroy(self, workspace: str) -> None:
        return None
