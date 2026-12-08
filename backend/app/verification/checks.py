"""Individual verification checks.

Two kinds of check:

- **Structural** (diff, paths, secrets, generated files, git state): pure
  inspection with no repository command, so they are safe for any toolchain and
  are always mandatory.
- **Execution** (replayed focused tests, configured suites, lint, types build):
  run through the active sandbox backend with a strict command allowlist.

Nothing here trusts a model. `replay` re-executes the commands the specialist
claimed to run and records FixHub's own exit codes.
"""

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass, field

from app.config import settings

PASSED = "PASSED"
FAILED = "FAILED"
SKIPPED = "SKIPPED"
ERROR = "ERROR"

_SECRET_PATTERNS = (
    ("private_key", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |PGP )?PRIVATE KEY-----")),
    ("github_token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b")),
    ("github_pat", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b")),
    ("aws_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("slack_token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b")),
    ("openai_key", re.compile(r"\bsk-[A-Za-z0-9]{24,}\b")),
    ("bearer", re.compile(r"Authorization:\s*Bearer\s+[A-Za-z0-9._-]{16,}", re.I)),
    ("private_key_path", re.compile(r"fixhub-app[^\s'\"]*\.pem", re.I)),
)

_GENERATED_SUFFIXES = (
    ".pyc",
    ".pyo",
    ".class",
    ".o",
    ".obj",
    ".so",
    ".dll",
    ".dylib",
    ".exe",
    ".sqlite",
    ".db",
)
_GENERATED_PATHS = (
    "/node_modules/",
    "/.venv/",
    "/venv/",
    "/__pycache__/",
    "/.pytest_cache/",
    "/.mypy_cache/",
    "/dist/",
    "/build/",
    "/.next/",
)
_LOCKFILES = (
    "package-lock.json",
    "poetry.lock",
    "uv.lock",
    "pnpm-lock.yaml",
    "yarn.lock",
    "Cargo.lock",
    "go.sum",
)

_CONFLICT_MARKER = re.compile(r"^(?:<{7}|={7}|>{7})(?:\s|$)", re.MULTILINE)

# Commands verification may replay. Deliberately narrow: the command must start
# with a known test/lint/build tool and contain no shell composition, so a
# specialist cannot smuggle `rm -rf` or a network call into a "test".
_REPLAY_ALLOWED = re.compile(
    r"^(?:"
    r"pytest|python\s+-m\s+pytest|python3\s+-m\s+pytest|"
    r"ruff|python\s+-m\s+ruff|black|python\s+-m\s+black|"
    r"mypy|python\s+-m\s+mypy|flake8|isort|"
    r"npm|npx|yarn|pnpm|node|"
    r"tsc|npx\s+tsc|"
    r"go|cargo|make|tox|"
    r"uv\s+run\s+pytest|uv\s+run\s+ruff"
    r")\b"
)
_SHELL_META = re.compile(r"(?:&&|\|\||;|`|\$\(|>|<|\n)")
_TEST_COMMAND = re.compile(
    r"\b(?:pytest|vitest|jest|npm\s+(?:run\s+)?test|yarn\s+test|pnpm\s+test|"
    r"go\s+test|cargo\s+test|tox|npm\s+ci|npm\s+install)\b",
    re.IGNORECASE,
)


@dataclass
class CheckResult:
    name: str
    status: str = SKIPPED
    mandatory: bool = True
    detail: str = ""
    evidence: str = ""
    command: str = ""
    duration_ms: int = 0
    exit_code: int | None = None

    @property
    def failed(self) -> bool:
        return self.status == FAILED

    def to_dict(self, *, include_evidence: bool = True) -> dict:
        data = {
            "name": self.name,
            "status": self.status,
            "mandatory": self.mandatory,
            "detail": self.detail[:1000],
            "command": self.command[:400],
            "duration_ms": self.duration_ms,
            "exit_code": self.exit_code,
        }
        if include_evidence:
            data["evidence"] = (self.evidence or "")[:2000]
        return data


@dataclass
class CheckContext:
    """Everything a check needs, established once per verification attempt."""

    canonical: str
    files: list[str] = field(default_factory=list)
    scopes: list = field(default_factory=list)
    base_commit: str = ""
    commands: list = field(default_factory=list)
    trigger_type: str = "issue"


def _git(canonical: str, *args: str, timeout: int = 120):
    return subprocess.run(
        ["git", *args], cwd=canonical, capture_output=True, text=True, timeout=timeout
    )


def head_sha(canonical: str) -> str:
    proc = _git(canonical, "rev-parse", "HEAD", timeout=30)
    return proc.stdout.strip() if proc.returncode == 0 else ""


def changed_files(canonical: str, *, base: str = "HEAD") -> list[str]:
    proc = _git(canonical, "status", "--porcelain=v1", "-uall")
    if proc.returncode != 0:
        return []
    out: list[str] = []
    for line in proc.stdout.splitlines():
        if len(line) < 4:
            continue
        path = line[3:].strip().strip('"')
        if " -> " in path:
            path = path.split(" -> ", 1)[1]
        path = path.replace("\\", "/")
        if path and path not in out:
            out.append(path)
    return out


def check_git_state(ctx: CheckContext) -> CheckResult:
    """HEAD must still be the base commit, and the tree must be conflict-free."""
    if not ctx.canonical:
        return CheckResult("git_state", FAILED, detail="no canonical workspace")
    head = head_sha(ctx.canonical)
    if not head:
        return CheckResult("git_state", FAILED, detail="workspace is not a git repository")
    if ctx.base_commit and not (
        head == ctx.base_commit
        or (len(ctx.base_commit) >= 7 and head.startswith(ctx.base_commit))
    ):
        return CheckResult(
            "git_state",
            FAILED,
            detail=(
                f"HEAD moved: expected {ctx.base_commit[:12]}, found {head[:12]}"
            ),
        )
    for path in ctx.files[:200]:
        try:
            full = f"{ctx.canonical}/{path}"
            with open(full, "r", encoding="utf-8", errors="replace") as fh:
                if _CONFLICT_MARKER.search(fh.read()):
                    return CheckResult(
                        "git_state",
                        FAILED,
                        detail=f"merge conflict markers left in {path}",
                    )
        except OSError:
            continue
    return CheckResult(
        "git_state", PASSED, detail=f"HEAD {head[:12]} matches the planned base"
    )


def check_diff(ctx: CheckContext) -> CheckResult:
    """A change must exist and stay within the reviewable size limit."""
    if not ctx.files:
        return CheckResult("final_diff", FAILED, detail="no changes to verify")
    proc = _git(ctx.canonical, "diff", "--stat", "HEAD", "--")
    stat = (proc.stdout or "").strip()
    limit = int(getattr(settings, "VERIFICATION_DIFF_MAX_BYTES", 400_000))
    diff = _git(ctx.canonical, "diff", "--binary", "HEAD", "--")
    size = len((diff.stdout or "").encode("utf-8"))
    if size > limit:
        return CheckResult(
            "final_diff",
            FAILED,
            detail=f"diff is {size} bytes, above the {limit}-byte review limit",
            evidence=stat[:2000],
        )
    return CheckResult(
        "final_diff",
        PASSED,
        detail=f"{len(ctx.files)} file(s) changed, {size} bytes of diff",
        evidence=stat[:2000],
    )


def check_allowed_paths(ctx: CheckContext) -> CheckResult:
    """Every changed path must be authorised by at least one assignment scope."""
    if not ctx.scopes:
        return CheckResult(
            "allowed_paths",
            FAILED,
            detail="no assignment scope was recorded; refusing to verify",
        )
    violations: list[str] = []
    for path in ctx.files:
        if not any(scope.allows(path) for scope in ctx.scopes):
            violations.append(path)
    if violations:
        return CheckResult(
            "allowed_paths",
            FAILED,
            detail="paths outside every assignment scope: "
            + ", ".join(violations[:10]),
            evidence="\n".join(violations[:50]),
        )
    return CheckResult(
        "allowed_paths",
        PASSED,
        detail=f"all {len(ctx.files)} path(s) are inside an assignment scope",
    )


def check_secrets(ctx: CheckContext) -> CheckResult:
    """Scan added lines only; report locations, never the matched value."""
    hits: list[str] = []
    for path in ctx.files[:200]:
        proc = _git(ctx.canonical, "diff", "HEAD", "--", path)
        if proc.returncode != 0:
            continue
        added = [line for line in (proc.stdout or "").splitlines() if line.startswith("+") and not line.startswith("+++")]
        if not added:
            # A new, still-untracked file has no diff; every line is "added".
            try:
                with open(
                    f"{ctx.canonical}/{path}", "r", encoding="utf-8", errors="replace"
                ) as fh:
                    added = ["+" + line for line in fh.read().splitlines()][:4000]
            except OSError:
                continue
        for number, line in enumerate(added, start=1):
            for name, pattern in _SECRET_PATTERNS:
                if pattern.search(line):
                    hits.append(f"{path}:{number} ({name})")
                    break
    if hits:
        return CheckResult(
            "secrets",
            FAILED,
            detail="credential material detected in the diff: "
            + ", ".join(hits[:6]),
            evidence="\n".join(hits[:30]),
        )
    return CheckResult(
        "secrets", PASSED, detail="no credential patterns in added lines"
    )


def check_generated(ctx: CheckContext) -> CheckResult:
    """Compiled output, virtualenvs and databases must never be committed."""
    bad = [
        path
        for path in ctx.files
        if path.lower().endswith(_GENERATED_SUFFIXES)
        or any(token in f"/{path.lower()}" for token in _GENERATED_PATHS)
    ]
    if bad:
        return CheckResult(
            "generated_files",
            FAILED,
            detail="generated or vendored files would be committed: "
            + ", ".join(bad[:10]),
        )
    locks = [p for p in ctx.files if p.rsplit("/", 1)[-1] in _LOCKFILES]
    return CheckResult(
        "generated_files",
        PASSED,
        detail=("lockfiles changed (reviewed, not blocked): " + ", ".join(locks))
        if locks
        else "no generated files in the diff",
    )


def clean_transient(canonical: str) -> list[str]:
    """Remove caches a verification command created in the workspace.

    Running a test suite writes `.pytest_cache/`, `__pycache__/` and friends.
    They are not source changes, and publishing them would be a bug, so FixHub
    removes exactly these known directories after the checks run.
    """
    import os
    import shutil

    removed: list[str] = []
    names = (
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
        "__pycache__",
        ".tox",
    )
    for dirpath, dirnames, _files in os.walk(canonical):
        if ".git" in dirnames:
            dirnames.remove(".git")
        for name in list(dirnames):
            if name in names:
                target = os.path.join(dirpath, name)
                try:
                    shutil.rmtree(target, ignore_errors=True)
                    removed.append(os.path.relpath(target, canonical))
                except OSError:
                    continue
                dirnames.remove(name)
    return removed


def replay_allowed(command: str) -> bool:
    """True when a command is safe to re-execute during verification."""
    text = str(command or "").strip()
    if not text or _SHELL_META.search(text):
        return False
    return bool(_REPLAY_ALLOWED.match(text))


def _execute(canonical: str, command: str, *, timeout_s: int | None = None):
    """Run one verification command through the active sandbox backend."""
    from app.sandbox.backend import run_command as _run

    timeout = int(
        timeout_s
        or getattr(settings, "VERIFICATION_COMMAND_TIMEOUT_S", 600)
    )
    return _run(canonical, command, timeout_s=timeout, cwd=".")


def check_replay(ctx: CheckContext) -> list[CheckResult]:
    """Re-execute the commands the specialist claimed, and only those we trust.

    A declared test command is mandatory: if it passed in the agent's copy it
    must pass in the integrated workspace, or the patch is not verified.
    """
    from app.agents.contracts import CommandEvidence

    max_replays = int(getattr(settings, "VERIFICATION_MAX_REPLAY_COMMANDS", 4))
    candidates = [
        c
        if isinstance(c, CommandEvidence)
        else CommandEvidence.from_dict(c)
        for c in (ctx.commands or [])
    ]
    reported = [c for c in candidates if c.command.strip()]
    runnable = [c for c in reported if replay_allowed(c.command)][:max_replays]
    if not runnable:
        return [
            CheckResult(
                "focused_tests",
                SKIPPED,
                mandatory=False,
                detail=(
                    "no test command was reported by the specialists "
                    "(nothing to replay)"
                ),
            )
        ]
    results: list[CheckResult] = []
    for item in runnable:
        is_test = bool(_TEST_COMMAND.search(item.command))
        name = "focused_tests" if is_test else "replay_command"
        try:
            res = _execute(ctx.canonical, item.command)
        except Exception as exc:
            results.append(
                CheckResult(
                    name,
                    ERROR,
                    mandatory=is_test,
                    detail=f"could not execute in the sandbox: {exc}"[:400],
                    command=item.command,
                )
            )
            continue
        ok = res.exit_code == 0 and not res.timed_out
        tail = ((res.stdout or "") + (res.stderr or ""))[-1200:]
        results.append(
            CheckResult(
                name,
                PASSED if ok else FAILED,
                mandatory=is_test,
                detail=(
                    "replayed successfully"
                    if ok
                    else f"replay failed with exit code {res.exit_code}"
                ),
                evidence=tail,
                command=item.command,
                duration_ms=int(getattr(res, "duration_ms", 0) or 0),
                exit_code=res.exit_code,
            )
        )
    return results


def check_configured(ctx: CheckContext, name: str, setting: str) -> CheckResult:
    """Run an operator-configured command, or report honestly that it is unset."""
    command = str(getattr(settings, setting, "") or "").strip()
    if not command:
        return CheckResult(
            name,
            SKIPPED,
            mandatory=False,
            detail=f"not configured ({setting} is empty); reported as skipped",
        )
    if not replay_allowed(command):
        return CheckResult(
            name,
            ERROR,
            mandatory=False,
            detail=(
                f"{setting} is not on the verification command allowlist; "
                "refusing to execute it"
            ),
            command=command,
        )
    try:
        res = _execute(ctx.canonical, command)
    except Exception as exc:
        return CheckResult(
            name,
            ERROR,
            mandatory=False,
            detail=f"could not execute: {exc}"[:400],
            command=command,
        )
    ok = res.exit_code == 0 and not res.timed_out
    return CheckResult(
        name,
        PASSED if ok else FAILED,
        mandatory=False,
        detail="passed" if ok else f"failed with exit code {res.exit_code}",
        evidence=((res.stdout or "") + (res.stderr or ""))[-1200:],
        command=command,
        duration_ms=int(getattr(res, "duration_ms", 0) or 0),
        exit_code=res.exit_code,
    )


def check_workflow_gate(ctx: CheckContext) -> CheckResult:
    """A CI fix may not disable the pipeline it was asked to repair."""
    workflows = [
        p for p in ctx.files if p.startswith(".github/workflows/")
    ]
    if not workflows:
        return CheckResult(
            "workflow_integrity",
            PASSED,
            mandatory=ctx.trigger_type == "ci",
            detail="no workflow files changed",
        )
    try:
        from app.tasks import service as _svc

        _edited, weaken = _svc._ci_weakening_signal(ctx.canonical)
    except Exception as exc:
        return CheckResult(
            "workflow_integrity",
            ERROR,
            mandatory=ctx.trigger_type == "ci",
            detail=f"could not inspect the workflow diff: {exc}"[:300],
        )
    if weaken:
        return CheckResult(
            "workflow_integrity",
            FAILED,
            mandatory=True,
            detail=weaken[:400],
        )
    return CheckResult(
        "workflow_integrity",
        PASSED,
        detail="workflow changes do not remove a test invocation or step",
    )


def check_base_commit(ctx: CheckContext) -> CheckResult:
    """The plan's base commit must be the commit the diff is relative to."""
    if not ctx.base_commit:
        return CheckResult(
            "base_commit",
            SKIPPED,
            mandatory=False,
            detail="no base commit recorded for this plan",
        )
    head = head_sha(ctx.canonical)
    if head and not (
        head == ctx.base_commit
        or (len(ctx.base_commit) >= 7 and head.startswith(ctx.base_commit))
    ):
        return CheckResult(
            "base_commit",
            FAILED,
            detail=f"workspace HEAD {head[:12]} is not the planned base {ctx.base_commit[:12]}",
        )
    return CheckResult(
        "base_commit", PASSED, detail=f"diff is relative to {ctx.base_commit[:12]}"
    )
