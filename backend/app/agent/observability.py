"""Shared event observability helpers for the live activity feed.

One sanitiser for every tool event shape, used by the single-agent loop
(`app/agent/loop.py`) and the multi-agent runtime (`app/agents/runtime.py`)
so secrets are scrubbed identically on both paths before anything is
persisted to `task_events`/`agent_events` or broadcast over SSE.

The sandbox redacts registered secret values; this module adds the shape
based patterns (token prefixes, bearer tokens, key=value secrets, URLs with
embedded passwords, private-key blocks) so an unregistered secret in tool
output or narration still cannot be stored or shown. Truncation is a size
bound, never the security control.
"""

from __future__ import annotations

import re

MAX_OUTPUT_CHARS = 4000
MAX_NARRATION_CHARS = 600
MAX_ARG_CHARS = 200

_SECRET_PATTERNS = (
    re.compile(
        r"gh[pousr]_[A-Za-z0-9]{16,}"
        r"|github_pat_[A-Za-z0-9_]{20,}"
        r"|sk-[A-Za-z0-9_-]{20,}"
        r"|xox[baprs]-[A-Za-z0-9-]{10,}"
        r"|AKIA[0-9A-Z]{16}"
        r"|eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"
    ),
    re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{12,}"),
    re.compile(
        r"(?i)\b(password|passwd|pwd|secret|api[_-]?key|access[_-]?token|"
        r"auth[_-]?token|private[_-]?key|client[_-]?secret)\b\s*[:=]\s*['\"]?[^\s'\";,]{4,}"
    ),
    re.compile(r"(?i)\b(https?|postgres(?:ql)?|mysql|mongodb(?:\+srv)?)://([^/\s:@]+):([^/\s@]+)@"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.DOTALL),
)


def redact_text(text: str) -> str:
    """Scrub registered secrets and token-shaped values; never raises."""
    value = "" if text is None else str(text)
    try:
        from app.sandbox import sandbox as _sandbox

        value = _sandbox.redact(value)
    except Exception:
        pass
    for pattern in _SECRET_PATTERNS[:3]:
        value = pattern.sub("[REDACTED]", value)
    value = _SECRET_PATTERNS[3].sub(r"\1[REDACTED]:[REDACTED]@", value)
    value = _SECRET_PATTERNS[4].sub("[REDACTED]", value)
    return value


def bounded_preview(text: str, *, limit: int = MAX_OUTPUT_CHARS) -> tuple[str, bool]:
    """Redact, then keep head+tail so failures at the end stay visible.

    Returns (preview, truncated). Empty output stays empty.
    """
    raw = redact_text(str(text or "")).strip()
    if not raw:
        return "", False
    limit = max(50, int(limit))
    if len(raw) <= limit:
        return raw, False
    marker = f"\n[... {len(raw) - limit} more characters omitted ...]\n"
    budget = limit - len(marker)
    if budget <= 0:
        return raw[:limit], True
    head = int(budget * 0.6)
    tail = budget - head
    return raw[:head] + marker + (raw[-tail:] if tail else ""), True


def output_preview(
    result: str,
    *,
    name: str,
    args_sanitised: dict | None = None,
    limit: int = MAX_OUTPUT_CHARS,
) -> tuple[str, bool]:
    """A safe output preview for one tool result.

    File bodies never enter an event: `read_file` gets the header line only,
    `git_diff` gets the `--stat` block only, and a failed/suppressed call
    gets a one-line `ERROR:` excerpt. Everything else (search hits, listings,
    command stdout/stderr, git status, write confirmations) is redacted and
    head/tail capped.
    """
    text = str(result or "")
    if name == "read_file":
        first = text.splitlines()[0] if text.splitlines() else ""
        return redact_text(first)[:MAX_ARG_CHARS], False
    if name == "git_diff" and not text.startswith("ERROR"):
        stat = text.split("\n@@", 1)[0]
        return bounded_preview(stat, limit=min(limit, 1500))
    if text.startswith("ERROR"):
        line = text.splitlines()[0] if text.splitlines() else text
        return bounded_preview(line, limit=300)
    return bounded_preview(text, limit=limit)


def stdout_stderr_preview(
    result: str, *, limit: int = MAX_OUTPUT_CHARS
) -> tuple[str, str, bool]:
    """Split a `run_command` result body into bounded stdout/stderr previews."""
    text = str(result or "")
    if "--- stdout ---" not in text:
        return "", "", False
    try:
        body = text.split("--- stdout ---\n", 1)[1]
        stdout, _, stderr = body.partition("\n--- stderr ---\n")
    except Exception:
        return "", "", False

    def _one(value: str) -> tuple[str, bool]:
        return bounded_preview(value, limit=max(50, limit // 2))

    out, out_trunc = _one(stdout)
    err, err_trunc = _one(stderr)
    return out, err, out_trunc or err_trunc


def narration_preview(text: str, *, limit: int = MAX_NARRATION_CHARS) -> str:
    """Agent-written progress text: redacted, single-line, bounded.

    Narration is what the agent chose to say next to its tool calls. It is
    progress text, never hidden reasoning: the loop only emits it when the
    provider returned visible `content` beside the tool calls.
    """
    value = redact_text(" ".join(str(text or "").split()))
    if len(value) <= limit:
        return value
    return value[: limit - 1].rstrip() + "…"


def sanitise_args(args: dict | None) -> dict:
    """Operational tool arguments only: no file bodies, redacted, bounded."""
    out: dict = {}
    for key, value in (args or {}).items():
        if key in {"content", "old", "new", "code"}:
            continue
        if value is None or isinstance(value, (dict, list)):
            continue
        text = redact_text(str(value))
        out[str(key)] = text[:MAX_ARG_CHARS] + ("..." if len(text) > MAX_ARG_CHARS else "")
    return out
