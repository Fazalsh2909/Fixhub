"""Smallest useful tool set: 9 tools, all jailed to the task workspace.

- paths are repo-relative; absolute paths and `..` escapes are rejected
- sensitive files (.env, keys, secrets) are never returned
- outputs are bounded (TOOL_OUTPUT_MAX_BYTES); large results truncate with notice
- `execute_code` (feature-flagged, off by default) runs one bounded bash or
  python script through the SAME sandbox command path as `run_command`:
  same jailed cwd, same scrubbed env, same denylist, same timeout, same
  output caps, same process-group kill. It can batch search + read + edit +
  test steps into one model round trip, but it cannot escape the workspace,
  read sensitive files, or touch git/GitHub. FixHub still owns commit,
  branch, push and PR creation.
"""
from __future__ import annotations

import os
import subprocess

from app.agent.paths import is_sensitive as _is_sensitive
from app.agent.paths import resolve as _resolve
from app.config import settings
from app.sandbox import sandbox as _sandbox


def _cap(text: str) -> str:
    """Bound output length AND redact registered secrets (no leakage to model)."""
    text = _sandbox.redact(text)
    cap = settings.TOOL_OUTPUT_MAX_BYTES
    if len(text) <= cap:
        return text
    return text[:cap] + f"\n...[truncated {len(text) - cap} bytes]..."


def _use_firecracker() -> bool:
    try:
        from app.sandbox.backend import active_backend_name as _active

        return _active() == "firecracker"
    except Exception:
        return False


def _fc_backend():
    from app.sandbox.backend import get_backend as _get

    return _get("firecracker")


def list_directory(workspace: str, path: str = ".") -> str:
    if _is_sensitive(path):
        return "ERROR: access to sensitive path is blocked"
    try:
        _resolve(workspace, path)
    except ValueError as exc:
        return f"ERROR: {exc}"
    if _use_firecracker():
        try:
            return _fc_backend().list_directory(workspace, path)
        except Exception as exc:
            return f"ERROR: blocked: {exc}"
    full = _resolve(workspace, path)
    if not os.path.isdir(full):
        return f"ERROR: not a directory: {path}"
    try:
        entries = sorted(os.listdir(full))
    except OSError as exc:
        return f"ERROR: {exc}"
    lines = []
    for e in entries[:500]:
        p = os.path.join(full, e)
        lines.append(f"{e}/" if os.path.isdir(p) else e)
    note = "" if len(entries) <= 500 else f"\n...[{len(entries) - 500} more entries truncated]"
    return "\n".join(lines) + note if lines else "(empty directory)"


def read_file(workspace: str, path: str, offset: int = 1, limit: int = 200) -> str:
    if _is_sensitive(path):
        return "ERROR: access to sensitive file is blocked"
    try:
        _resolve(workspace, path)
    except ValueError as exc:
        return f"ERROR: {exc}"
    if _use_firecracker():
        try:
            full_text = _fc_backend().read_file(workspace, path)
        except Exception as exc:
            return f"ERROR: blocked: {exc}"
        if full_text.startswith("ERROR"):
            return full_text
        lines = full_text.splitlines(keepends=True)
        total = len(lines)
        start = max(1, offset)
        chunk = lines[start - 1 : start - 1 + limit]
        body = "".join(chunk)
        header = f"--- {path} lines {start}-{start + len(chunk) - 1} of {total} ---\n"
        return _cap(header + body)
    full = _resolve(workspace, path)
    if not os.path.isfile(full):
        return f"ERROR: file not found: {path}"
    try:
        with open(full, "r", encoding="utf-8", errors="replace") as fh:
            lines = fh.readlines()
    except OSError as exc:
        return f"ERROR: {exc}"
    total = len(lines)
    start = max(1, offset)
    chunk = lines[start - 1 : start - 1 + limit]
    body = "".join(chunk)
    header = f"--- {path} lines {start}-{start + len(chunk) - 1} of {total} ---\n"
    return _cap(header + body)


def search_code(workspace: str, pattern: str, include: str = "") -> str:
    """Regex search via `rg` (fallback: grep). Returns path:line snippets, bounded."""
    if _use_firecracker():
        # Guest-side search (host never touches guest FS directly).
        if _is_sensitive(pattern):
            return "ERROR: access to sensitive file is blocked"
        try:
            out = _fc_backend().search_code(workspace, pattern)
        except Exception as exc:
            return f"ERROR: blocked: {exc}"
        lines = []
        for ln in out.splitlines()[:120]:
            if _is_sensitive(ln.split(":")[0]):
                continue
            lines.append(ln)
        return _cap("\n".join(lines) or "(no matches)")
    root = os.path.abspath(workspace)
    rg = shutil_which("rg")
    try:
        if rg:
            cmd = [rg, "--no-heading", "--line-number", "--max-count", "40", pattern, root]
            if include:
                cmd += ["-g", include]
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
            out = proc.stdout
        else:
            cmd = ["grep", "-rn", "--exclude-dir=.git", "-m", "40", pattern, root]
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
            out = proc.stdout
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"ERROR: search failed: {exc}"
    if not out.strip():
        return "(no matches)"
    # relativise + drop sensitive hits
    lines = []
    for ln in out.splitlines()[:120]:
        rel = ln.replace(root + os.sep, "", 1) if ln.startswith(root) else ln
        if _is_sensitive(rel.split(":")[0]):
            continue
        lines.append(rel)
    return _cap("\n".join(lines) or "(no matches)")


def shutil_which(name: str) -> str | None:
    import shutil as _sh

    return _sh.which(name)


def write_file(workspace: str, path: str, content: str) -> str:
    if _is_sensitive(path):
        return "ERROR: writing to sensitive file is blocked"
    try:
        _resolve(workspace, path)
    except ValueError as exc:
        return f"ERROR: {exc}"
    if _use_firecracker():
        try:
            return _fc_backend().write_file(workspace, path, content)
        except Exception as exc:
            return f"ERROR: blocked: {exc}"
    full = _resolve(workspace, path)
    try:
        os.makedirs(os.path.dirname(full) or full, exist_ok=True)
        with open(full, "w", encoding="utf-8") as fh:
            fh.write(content)
    except OSError as exc:
        return f"ERROR: {exc}"
    return f"WROTE {path} ({len(content)} bytes)"


def _leading_spaces(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _shift_indent(text: str, delta: int) -> str:
    """Shift every non-blank line by ``delta`` spaces (preserve relative indent)."""
    if delta == 0:
        return text
    out: list[str] = []
    for line in text.split("\n"):
        if not line.strip():
            out.append(line)
        elif delta > 0:
            out.append(" " * delta + line)
        else:
            remove = min(len(line) - len(line.lstrip(" ")), -delta)
            out.append(line[remove:])
    return "\n".join(out)


def _edit_not_found_error(body: str, old_lines: list[str]) -> str:
    """Point at the closest lines so the model can copy exact indentation."""
    import difflib

    target = old_lines[0].strip()
    lines = body.split("\n")
    best_i, best_ratio = 0, 0.0
    for i, line in enumerate(lines):
        probe = line.strip()
        if not probe:
            continue
        ratio = difflib.SequenceMatcher(None, target, probe).ratio()
        if ratio > best_ratio:
            best_i, best_ratio = i, ratio
    if best_ratio < 0.4:
        return "ERROR: oldString not found"
    lo = max(0, best_i - 2)
    hi = min(len(lines), best_i + 3)
    snippet = "\n".join(f"{i + 1}: {lines[i]}" for i in range(lo, hi))
    return (
        "ERROR: oldString not found. Closest lines in the file (copy the exact "
        f"text, including indentation):\n{snippet}"
    )


def _apply_edit(body: str, old: str, new: str) -> tuple[str | None, str]:
    """Apply an exact edit, falling back to whitespace-insensitive line matching.

    LLMs routinely lose YAML indentation when copying a block from a prompt
    (the observed production failure: a correct edit rejected with
    ``oldString not found`` because every line had one space instead of six).
    The fallback matches a UNIQUE contiguous run of lines ignoring leading and
    trailing whitespace, then re-indents the replacement to the file's block.
    It never guesses when the match is ambiguous.
    """
    if not old:
        return None, "ERROR: oldString must not be empty"
    if old == new:
        return None, (
            "ERROR: no-op edit: oldString and newString are identical, so the "
            "file would not change. Supply the actual replacement text."
        )
    if old in body:
        if body.count(old) > 1:
            return None, (
                "ERROR: oldString matches multiple locations; provide more context"
            )
        result = body.replace(old, new, 1)
        if result == body:
            return None, (
                "ERROR: no-op edit: the replacement leaves the file unchanged. "
                "Supply the actual replacement text."
            )
        return result, ""

    crlf = "\r\n" in body
    body_norm = body.replace("\r\n", "\n")
    old_norm = old.replace("\r\n", "\n")
    new_norm = new.replace("\r\n", "\n")

    old_lines = old_norm.split("\n")
    while old_lines and not old_lines[0].strip():
        old_lines.pop(0)
    while old_lines and not old_lines[-1].strip():
        old_lines.pop()
    if not old_lines:
        return None, "ERROR: oldString not found"

    old_stripped = [line.strip() for line in old_lines]
    body_lines = body_norm.split("\n")
    n = len(old_stripped)
    matches = [
        i
        for i in range(len(body_lines) - n + 1)
        if all(body_lines[i + j].strip() == old_stripped[j] for j in range(n))
    ]
    if not matches:
        return None, _edit_not_found_error(body_norm, old_lines)
    if len(matches) > 1:
        return None, (
            "ERROR: oldString matches multiple locations; provide more context"
        )

    start = matches[0]
    first_file_line = body_lines[start]
    file_indent = first_file_line[
        : len(first_file_line) - len(first_file_line.lstrip())
    ]
    if "\t" in file_indent:
        # Tabs are semantic; do not guess a replacement indentation.
        return None, _edit_not_found_error(body_norm, old_lines)
    if new_norm.strip():
        new_lines = new_norm.split("\n")
        if len(new_lines) == n:
            # Same shape: keep each replacement line at the indentation of the
            # file line it replaces, preserving the model's relative indent.
            # This repairs fully flattened blocks (all lines one space deep),
            # where a single delta shift cannot recover nested YAML.
            replacement = []
            for old_line, file_line, new_line in zip(
                old_lines, body_lines[start : start + n], new_lines
            ):
                if not new_line.strip():
                    replacement.append(new_line)
                    continue
                rel = _leading_spaces(new_line) - _leading_spaces(old_line)
                indent = max(0, _leading_spaces(file_line) + rel)
                replacement.append(" " * indent + new_line.lstrip(" "))
        else:
            delta = len(file_indent) - _leading_spaces(old_lines[0])
            replacement = _shift_indent(new_norm, delta).split("\n")
        body_lines[start : start + n] = replacement
    else:
        del body_lines[start : start + n]
    result = "\n".join(body_lines)
    if result == body_norm:
        # Whitespace-tolerant matching found the block, but the replacement
        # reproduces the file byte-for-byte. That is not a change; reporting
        # success would let the loop claim progress without touching the bug.
        return None, (
            "ERROR: no-op edit: the replacement leaves the file unchanged. "
            "Supply the actual replacement text."
        )
    if crlf:
        result = result.replace("\n", "\r\n")
    return result, ""


def edit_file(workspace: str, path: str, old: str, new: str) -> str:
    if _is_sensitive(path):
        return "ERROR: editing sensitive file is blocked"
    try:
        _resolve(workspace, path)
    except ValueError as exc:
        return f"ERROR: {exc}"
    if _use_firecracker():
        # Exact-string edit via guest read + guest write (single round trip each).
        try:
            fc = _fc_backend()
            body = fc.read_file(workspace, path)
        except Exception as exc:
            return f"ERROR: blocked: {exc}"
        if body.startswith("ERROR"):
            return body
        new_body, err = _apply_edit(body, old, new)
        if new_body is None:
            return err
        try:
            return fc.write_file(workspace, path, new_body)
        except Exception as exc:
            return f"ERROR: blocked: {exc}"
    full = _resolve(workspace, path)
    if not os.path.isfile(full):
        return f"ERROR: file not found: {path}"
    try:
        with open(full, "r", encoding="utf-8", errors="replace") as fh:
            body = fh.read()
    except OSError as exc:
        return f"ERROR: {exc}"
    new_body, err = _apply_edit(body, old, new)
    if new_body is None:
        return err
    with open(full, "w", encoding="utf-8") as fh:
        fh.write(new_body)
    return f"EDITED {path}"


def _format_command_result(res) -> str:
    """Stable machine-readable rendering. Contract (parsed by agent/loop.py):

    exit_code: <int|null>   (null ONLY on timeout; authoritative success signal)
    cwd: <repo-relative dir the command ran in>
    duration_ms: <int>
    timed_out: <true|false>
    --- stdout --- / --- stderr --- sections, bounded.
    """
    code = "null" if res.exit_code is None else str(res.exit_code)
    timed = "true" if res.timed_out else "false"
    cancelled = "true" if getattr(res, "cancelled", False) else "false"
    uncertain = "true" if getattr(res, "cancelled_uncertain", False) else "false"
    tail = "\n[output truncated]" if res.truncated else ""
    return (
        f"exit_code: {code}\n"
        f"cwd: {res.cwd}\n"
        f"duration_ms: {res.duration_ms}\n"
        f"timed_out: {timed}\n"
        f"cancelled: {cancelled}\n"
        f"cancelled_uncertain: {uncertain}\n"
        f"--- stdout ---\n{res.stdout}\n--- stderr ---\n{res.stderr}{tail}"
    )


def _is_raw_git(command: str) -> bool:
    """True when the shell command invokes git directly.

    The firecracker guest workspace has no .git (host-side git architecture),
    so every raw git command fails there with exit 128/129. Detects git as the
    first meaningful token of any `&&` chain segment, skipping leading
    environment assignments (FOO=1 git status).
    """
    s = (command or "").strip()
    if not s:
        return False
    for segment in s.split("&&"):
        token = segment.strip()
        while token and "=" in token.split(" ", 1)[0]:
            token = token.split(" ", 1)[1].strip() if " " in token else ""
        if token == "git" or token.startswith("git "):
            return True
    return False


def run_command(workspace: str, command: str, cwd: str = ".", is_cancelled=None) -> str:
    """Run a shell command with a fixed repository-relative working directory.

    No `cd` needed and never `pwd`: pass e.g. cwd="apps/api". Absolute and
    escaping cwds are rejected; the command runs nowhere else.
    Dispatches to the active sandbox backend (host | firecracker); any backend
    failure is reported as blocked (never host fallback).
    """
    if _use_firecracker() and _is_raw_git(command):
        # The guest has no .git, so this would fail with exit 128/129 and the
        # model would burn turns rediscovering that (production task #66).
        return (
            "ERROR: git is unavailable inside the sandbox: the workspace has "
            "no .git (git objects stay on the FixHub host), so raw git "
            "commands always fail here. FixHub owns Git anyway: use the "
            "git_status and git_diff tools instead — git_diff shows the real "
            "diff of your edits."
        )
    try:
        from app.sandbox.backend import run_command as _dispatch

        res = _dispatch(workspace, command, cwd=cwd, is_cancelled=is_cancelled)
    except _sandbox.SandboxBlockedError as exc:
        return f"ERROR: blocked: {exc}"
    except Exception as exc:
        return f"ERROR: blocked: {exc}"
    return _format_command_result(res)


def _batched_enabled() -> bool:
    try:
        return int(getattr(settings, "BATCHED_EXECUTION_ENABLED", 0) or 0) == 1
    except Exception:
        return False


def _execute_code_limits() -> tuple[int, int, int]:
    """(max_timeout_s, max_output_bytes, max_script_chars); safe fallbacks."""
    def _pos(name: str, fallback: int) -> int:
        try:
            value = int(getattr(settings, name, fallback) or fallback)
        except Exception:
            return fallback
        return value if value > 0 else fallback

    return (
        _pos("EXECUTE_CODE_MAX_TIMEOUT_S", 180),
        _pos("EXECUTE_CODE_MAX_BYTES", 50_000),
        _pos("EXECUTE_CODE_MAX_SCRIPT_CHARS", 20_000),
    )


def _bash_single_quote(value: str) -> str:
    """JSON-safe POSIX single-quoting for a literal string.

    Wraps the value in single quotes and escapes embedded single quotes with
    the standard '\'' sequence, so the script text can never break out of
    the heredoc driver and the host Python string stays a plain literal.
    """
    return "'" + value.replace("'", "'\\''") + "'"


def _count_statements(script: str) -> int:
    """Approximate statement count for observability only.

    One non-blank, non-comment line counts as one statement. Multi-line
    constructs can under- or over-count, so this is an ESTIMATE recorded in
    the tool event; it never decides success, scoring or publishing.
    """
    count = 0
    for line in str(script or "").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        count += 1
    return count


def _build_execute_code_command(language: str, code: str) -> str:
    """Build the shell command for one `execute_code` script.

    bash: the model script runs verbatim as the shell command and inherits
    `set -euo pipefail` discipline from the prompt. The sandbox denylist
    `_check_allowed` still scans the built text host-side (and guest-side
    via `exec_in_guest`).

    python: the model code is piped VERBATIM to `python3 -` on stdin, so no
    temp file is written into the workspace and the interpreter executes the
    script text itself (`python3 -` reads the program from stdin; wrapping
    it in quotes would make it a no-op string literal). Single-quoting
    protects embedded quotes from the shell. Everything still runs inside
    the jailed cwd with the scrubbed sandbox env.

    The interpreter name is backend-dependent: the Firecracker guest (POSIX
    sh) has `python3`; the Windows host backend runs cmd.exe, where `python3`
    is the Microsoft Store stub and `printf` does not exist. On the host
    backend the script is passed via `python -c` with a JSON-decoded exec, so
    the same tool works on both. (Production execution is Firecracker; the
    host path is dev/test only.)
    """
    import json as _json

    if language == "bash":
        return code
    if _use_firecracker() or os.name != "nt":
        # POSIX sh (Firecracker guest or Linux host): printf the RAW script
        # (single-quoted so quotes survive) straight to python3 on stdin.
        # Piping a quoted JSON string instead would run as a no-op string
        # literal expression: exit 0, no output, no side effects.
        return "printf '%s' " + _bash_single_quote(code) + " | python3 -"
    payload = _json.dumps(code)
    # Windows host backend (dev/test): cmd.exe has no printf and mangles
    # embedded double quotes in argv, so pass the script on stdin via a
    # tiny driver instead: `python -c "driver"` reads the JSON payload
    # from stdin. The payload itself never appears in argv.
    import sys as _sys

    interp = _sys.executable or "python"
    driver = "import json,sys;exec(json.loads(sys.stdin.read()))"
    return f'echo {payload} | "{interp}" -c "{driver}"'


def execute_code(
    workspace: str,
    language: str,
    code: str,
    cwd: str = ".",
    timeout_seconds: int | None = None,
    is_cancelled=None,
    max_timeout_s: int | None = None,
) -> str:
    """Run one bounded bash or python script inside the task workspace.

    Same execution boundary as `run_command` (dispatches to the active
    sandbox backend, same cwd jail, same scrubbed env, same denylist).
    Off by default: `BATCHED_EXECUTION_ENABLED=0` refuses here too, so even a
    caller that bypasses the schema filter cannot run a script. Output is
    head/tail bounded to `EXECUTE_CODE_MAX_BYTES` so a noisy script cannot
    flood model context; the sandbox already caps each stream.

    `max_timeout_s` (keyword-only in practice) is the runtime the CALLER still
    has left (the agent deadline). The agent loop passes it so a script can
    never outlive the task's runtime budget; the tighter of it,
    `EXECUTE_CODE_MAX_TIMEOUT_S` and `COMMAND_TIMEOUT_S` wins.
    """
    if not _batched_enabled():
        return (
            "ERROR: execute_code is disabled (BATCHED_EXECUTION_ENABLED=0). "
            "Use the individual tools (run_command, search_code, read_file, "
            "edit_file) instead."
        )
    lang = str(language or "").strip().lower()
    if lang not in ("bash", "python"):
        return f"ERROR: language must be 'bash' or 'python' (got {language!r})"
    script = "" if code is None else str(code)
    if not script.strip():
        return "ERROR: code is required and must be non-empty"
    max_timeout, max_bytes, max_script_chars = _execute_code_limits()
    if len(script) > max_script_chars:
        return (
            f"ERROR: code exceeds the execute_code size limit "
            f"({len(script)} > {max_script_chars} chars). Split it into "
            "smaller scripts."
        )
    try:
        _resolve(workspace, (cwd or ".").strip() or ".")
    except ValueError as exc:
        return f"ERROR: {exc}"
    cmd_timeout = int(getattr(settings, "COMMAND_TIMEOUT_S", 180) or 180)
    requested = None
    if timeout_seconds is not None:
        try:
            requested = int(timeout_seconds)
        except (TypeError, ValueError):
            return "ERROR: timeout_seconds must be an integer number of seconds"
    timeout = min(max_timeout, cmd_timeout)
    if requested is not None:
        timeout = min(timeout, max(1, requested))
    if max_timeout_s is not None:
        try:
            runtime_left = int(max_timeout_s)
        except (TypeError, ValueError):
            return "ERROR: max_timeout_s must be an integer number of seconds"
        if runtime_left <= 0:
            # The run is out of time. Report it instead of starting a script
            # that would be killed at once (and could report a false timeout).
            return (
                "ERROR: agent runtime budget is exhausted; no script can run. "
                "Stop now and report what you have."
            )
        timeout = min(timeout, max(1, runtime_left))
    command = _build_execute_code_command(lang, script)
    if _use_firecracker() and _is_raw_git(command):
        return (
            "ERROR: git is unavailable inside the sandbox: the workspace "
            "has no .git. FixHub owns Git; use the git_status and git_diff "
            "tools instead."
        )
    try:
        from app.sandbox.backend import run_command as _dispatch

        res = _dispatch(workspace, command, cwd=cwd, timeout_s=timeout, is_cancelled=is_cancelled)
    except _sandbox.SandboxBlockedError as exc:
        return f"ERROR: blocked: {exc}"
    except Exception as exc:
        return f"ERROR: blocked: {exc}"
    rendered = _format_command_result(res)
    # Operational metadata only: sizes and an estimated statement count.
    # Never script text, never file bodies, never the environment.
    output_bytes = len(rendered.encode("utf-8", "replace"))
    label = (
        f"language: {lang}\n"
        f"statements: {_count_statements(script)}\n"
        f"script_chars: {len(script)}\n"
        f"output_bytes: {output_bytes}\n"
        f"cancelled: {'true' if getattr(res, 'cancelled', False) else 'false'}\n"
        f"cancelled_uncertain: {'true' if getattr(res, 'cancelled_uncertain', False) else 'false'}\n"
        f"truncated: {'true' if res.truncated else 'false'}\n"
        f"timeout_seconds: {timeout}\n"
    )
    # Bounded for the model: keep head + tail, note the omission. The sandbox
    # already capped output; this is the tighter batch cap.
    if len(rendered) > max_bytes:
        keep = max(200, max_bytes - 120)
        head = int(keep * 0.6)
        tail = keep - head
        rendered = (
            rendered[:head]
            + f"\n[...execute_code output truncated to {max_bytes} bytes...]\n"
            + (rendered[-tail:] if tail else "")
        )
        label = label.replace("truncated: false", "truncated: true")
        label = label.replace(
            f"output_bytes: {output_bytes}",
            f"output_bytes: {len(rendered.encode('utf-8', 'replace'))}",
        )
    return label + rendered


def _git_direct(workspace: str, *args: str, cap: int = 8000) -> str:
    """Run git without shell pipes (Windows-safe) and truncate in Python."""
    import subprocess as _sp

    try:
        proc = _sp.run(
            ["git", *args], cwd=workspace, capture_output=True, text=True, timeout=30,
            env={k: v for k, v in __import__("os").environ.items()},
        )
    except (OSError, _sp.TimeoutExpired) as exc:
        return f"ERROR: {exc}"
    out = (proc.stdout or "") + (proc.stderr or "")
    if len(out) > cap:
        out = out[:cap] + f"\n...[truncated {len(out) - cap} bytes]..."
    return f"exit_code: {proc.returncode}\n{out}"


def git_status(workspace: str) -> str:
    if _use_firecracker():
        # P1-4 host-side architecture: .git objects/refs never enter the
        # guest, so git cannot run there. Reconcile guest edits into the
        # trusted host workspace, then answer with host git.
        try:
            from app.sandbox import firecracker as _fc

            return _fc.guest_status_and_diff(workspace, what="status")
        except Exception as exc:
            return f"ERROR: blocked: {exc}"
    return _git_direct(workspace, "status", "--porcelain=v1", "-uall")


def git_diff(workspace: str) -> str:
    if _use_firecracker():
        try:
            from app.sandbox import firecracker as _fc

            return _fc.guest_status_and_diff(workspace, what="diff")
        except Exception as exc:
            return f"ERROR: blocked: {exc}"
    # bounded diff: stat + capped unified diff
    stat = _git_direct(workspace, "diff", "--stat", cap=4000)
    diff = _git_direct(workspace, "diff", cap=16000)
    return f"{stat}\n{diff}"


# OpenAI function-calling schemas for the loop.
# Every path/cwd is repository-relative. Absolute paths, /tmp paths, runner
# paths, and workspace-root prefixes are rejected by the tool layer.
_REL = " Repository-relative path, e.g. \"apps/api/app/main.py\". Never absolute, never /tmp or runner paths, never prepend the workspace root."

TOOL_SCHEMAS: list[dict] = [
    {"type": "function", "function": {"name": "list_directory", "description": "List files in a directory." + _REL, "parameters": {"type": "object", "properties": {"path": {"type": "string", "default": "."}}, "required": []}}},
    {"type": "function", "function": {"name": "read_file", "description": "Read a chunk of a file." + _REL, "parameters": {"type": "object", "properties": {"path": {"type": "string"}, "offset": {"type": "integer", "default": 1}, "limit": {"type": "integer", "default": 200}}, "required": ["path"]}}},
    {"type": "function", "function": {"name": "search_code", "description": "Regex-search code under the repository root.", "parameters": {"type": "object", "properties": {"pattern": {"type": "string"}, "include": {"type": "string", "default": ""}}, "required": ["pattern"]}}},
    {"type": "function", "function": {"name": "write_file", "description": "Create/overwrite a file." + _REL, "parameters": {"type": "object", "properties": {"path": {"type": "string"}, "content": {"type": "string"}}, "required": ["path", "content"]}}},
    {"type": "function", "function": {"name": "edit_file", "description": "Exact-string edit of a file." + _REL, "parameters": {"type": "object", "properties": {"path": {"type": "string"}, "old": {"type": "string"}, "new": {"type": "string"}}, "required": ["path", "old", "new"]}}},
    {"type": "function", "function": {"name": "run_command", "description": "Run a shell command with a fixed repository-relative working directory (no cd needed, never pwd).     Returns structured exit_code/stdout/stderr/cwd/duration_ms/timed_out/cancelled/cancelled_uncertain; exit_code is authoritative.", "parameters": {"type": "object", "properties": {"command": {"type": "string"}, "cwd": {"type": "string", "default": "."}}, "required": ["command"]}}},
    {"type": "function", "function": {"name": "execute_code", "description": "Run ONE bounded bash or python script inside the sandbox workspace (same jail, env scrubbing, denylist, timeout and output caps as run_command). Use it to batch related steps that do not need a model decision between them: targeted rg search, bounded file inspection, a scoped edit, then a focused test, reporting a concise summary. Returns language/exit_code/stdout/stderr/duration_ms/timed_out/cancelled/cancelled_uncertain/truncated/timeout_seconds; output is head/tail capped. Never git/gh/ssh/curl-to-shell, never outside the workspace, never secrets. FixHub still owns commit, push and PR creation. Keep scripts small and targeted; use the individual tools when a separate result or decision is genuinely needed.", "parameters": {"type": "object", "properties": {"language": {"type": "string", "enum": ["bash", "python"]}, "code": {"type": "string"}, "timeout_seconds": {"type": "integer", "default": 60}, "working_directory": {"type": "string", "default": "."}}, "required": ["language", "code"]}}},
    {"type": "function", "function": {"name": "git_status", "description": "git status porcelain of the repository.", "parameters": {"type": "object", "properties": {}, "required": []}}},
    {"type": "function", "function": {"name": "git_diff", "description": "Bounded git diff of the repository.", "parameters": {"type": "object", "properties": {}, "required": []}}},
]


def available_tool_schemas(allowed_tools=None) -> list[dict]:
    """Schemas the model may see for one run.

    `execute_code` is included only when `BATCHED_EXECUTION_ENABLED=1`.
    Every other schema is always present. `allowed_tools` (multi-agent)
    narrows further; it can never widen past the flag.
    """
    schemas = TOOL_SCHEMAS
    if not _batched_enabled():
        schemas = [
            s for s in schemas if s["function"]["name"] != "execute_code"
        ]
    if allowed_tools is None:
        return list(schemas)
    allowed = {str(n) for n in allowed_tools}
    return [s for s in schemas if s["function"]["name"] in allowed]


DISPATCH = {
    "list_directory": list_directory,
    "read_file": read_file,
    "search_code": search_code,
    "write_file": write_file,
    "edit_file": edit_file,
    "run_command": run_command,
    "execute_code": execute_code,
    "git_status": git_status,
    "git_diff": git_diff,
}
