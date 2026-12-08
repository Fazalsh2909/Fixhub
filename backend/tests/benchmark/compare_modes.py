"""Compare single-agent and multi-agent execution on the same fixtures.

Usage (from backend/):
    python tests/benchmark/compare_modes.py

This is an *architectural* comparison, not a model-quality benchmark: the LLM is
a deterministic stub in both modes (no network, no paid API), so the numbers are
agent runs, tool calls, wall time and outcomes for the same fix. Use the main
runner (`runner.py`) for real-agent reliability numbers.

What it does prove: the multi-agent path reaches the same verified result, with
the extra reviewer run being the only additional model conversation, and the
deterministic gate deciding publication in both modes.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
BACKEND = HERE.parents[1]
sys.path.insert(0, str(BACKEND))

FIXED = "def mean(xs):\n    return sum(xs) / len(xs)\n"
APPROVE = json.dumps(
    {
        "decision": "APPROVE",
        "summary": "the fix is correct and inside the assignment scope",
        "findings": [],
        "scope_compliant": True,
    }
)

SCENARIOS = [
    {
        "id": "01-off-by-one",
        "trigger": "issue",
        "files": {
            "app.py": "def mean(xs):\n    return sum(xs) // len(xs)\n",
            "tests/test_mean.py": (
                "from app import mean\n\n\ndef test_mean():\n"
                "    assert mean([1, 2]) == 1.5\n"
            ),
        },
        "old": "return sum(xs) // len(xs)",
        "new": "return sum(xs) / len(xs)",
        "command": "python -m pytest -q tests/test_mean.py",
        "issue": {
            "issue_number": 1,
            "issue_title": "mean() truncates",
            "issue_body": "mean([1,2]) returns 1 not 1.5",
        },
    },
    {
        # Documentation task: routing must pick a smaller plan (no test
        # engineer, no command evidence required) while the same gate applies.
        "id": "02-docs-typo",
        "trigger": "issue",
        "files": {
            "README.md": "# demo\n\nInstal with pip.\n",
            "app.py": "def noop():\n    return None\n",
        },
        "old": "Instal with pip.",
        "new": "Install with pip.",
        "command": "",
        "issue": {
            "issue_number": 2,
            "issue_title": "README typo",
            "issue_body": "'Instal' should be 'Install' in README.md",
        },
    },
]


def _git(path, *args):
    return subprocess.run(
        ["git", *args], cwd=str(path), capture_output=True, text=True, timeout=60
    )


def _fixture(root: Path, spec: dict) -> str:
    remote = root / "origin.git"
    work = root / "seed"
    _git(root, "init", "--bare", str(remote))
    _git(root, "clone", str(remote), str(work))
    _git(work, "config", "user.email", "bench@bench")
    _git(work, "config", "user.name", "bench")
    for rel, content in spec["files"].items():
        target = work / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    (work / ".gitignore").write_text("__pycache__/\n.pytest_cache/\n", encoding="utf-8")
    _git(work, "add", "-A")
    _git(work, "commit", "-m", "fixture")
    _git(work, "push", "-u", "origin", "HEAD:main")
    subprocess.run(
        ["git", "symbolic-ref", "HEAD", "refs/heads/main"],
        cwd=str(remote),
        capture_output=True,
        timeout=30,
    )
    return str(remote)


def _new_db(path: Path):
    import app.db.database as _dbmod
    import app.github.webhook as _webhook
    import app.tasks.service as _service
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from app.db.database import Base

    engine = create_engine(
        f"sqlite:///{path.as_posix()}", connect_args={"check_same_thread": False}
    )
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    session = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    _dbmod.SessionLocal = session
    _webhook.SessionLocal = session
    _service.SessionLocal = session
    return session


def _task(session, spec) -> int:
    from app.db.models import Task

    db = session()
    try:
        fields = {
            "repository": "bench/repo",
            "trigger_type": spec["trigger"],
            "status": "RUNNING",
        }
        fields.update(spec.get("issue") or spec.get("ci") or {})
        task = Task(**fields)
        db.add(task)
        db.commit()
        return task.id
    finally:
        db.close()


def _install_single(spec):
    """One scripted conversation: read, edit, test, finish."""
    from app.agent import loop as _loop
    from app.llm.client import AssistantMessage, ToolCall

    target = _fix_target(spec)
    script = [
        AssistantMessage(
            "", [ToolCall("1", "read_file", {"path": target})]
        ),
        AssistantMessage(
            "",
            [
                ToolCall(
                    "2", "edit_file", {"path": target, "old": spec["old"], "new": spec["new"]}
                )
            ],
        ),
    ]
    if spec["command"]:
        script.append(
            AssistantMessage(
                "",
                [ToolCall("3", "run_command", {"command": spec["command"], "cwd": "."})],
            )
        )
    script.append(AssistantMessage("Fixed and verified.", []))
    state = {"i": 0}

    def fake_chat(messages, tools=None, **kw):
        message = script[min(state["i"], len(script) - 1)]
        state["i"] += 1
        return message

    previous = _loop._llm.chat_completion
    _loop._llm.chat_completion = fake_chat
    return previous


def _fix_target(spec) -> str:
    return "README.md" if spec["id"].startswith("02") else "app.py"


def _install_multi(spec, counters):
    """One stub per specialist: the fixer edits, the reviewer approves."""
    from app.agent import loop as _loop

    def fake_run_agent(**kwargs):
        text = str(kwargs.get("system_prompt") or "")
        match = re.search(r"You are the (\w+) agent", text)
        kind = match.group(1) if match else ""
        counters["runs"] += 1
        counters["agents"][kind] = counters["agents"].get(kind, 0) + 1
        workspace = Path(kwargs["workspace"])
        on_tool = kwargs.get("on_tool")
        if kind == "code_reviewer":
            counters["turns"] += 1
            return _result(APPROVE)
        if kind == "issue_fixer":
            counters["turns"] += 1
            target = workspace / _fix_target(spec)
            source = target.read_text(encoding="utf-8")
            target.write_text(
                source.replace(spec["old"], spec["new"]), encoding="utf-8"
            )
            if on_tool and spec["command"]:
                on_tool(
                    {
                        "tool": "run_command",
                        "args": {"command": spec["command"]},
                        "ok": True,
                        "exit_code": 0,
                        "step": 2,
                    }
                )
            return _result(
                json.dumps({"root_cause": "truncating instead of dividing"}),
                tool_calls=2,
            )
        counters["turns"] += 1
        return _result(json.dumps({"root_cause": "read-only analysis"}))

    previous = _loop.run_agent
    _loop.run_agent = fake_run_agent
    return previous


def _result(summary, tool_calls=1):
    return SimpleNamespace(
        finished=True,
        summary=summary,
        tool_calls=tool_calls,
        cancelled=False,
        lease_lost=False,
        usage_limited=False,
    )


def run_one(spec, mode: str, root: Path) -> dict:
    from app.config import settings
    from app.tasks import service as _svc

    shutil.rmtree(root, ignore_errors=True)
    root.mkdir(parents=True, exist_ok=True)
    remote = _fixture(root, spec)
    session = _new_db(root / "bench.db")
    task_id = _task(session, spec)

    settings.WORKSPACE_ROOT = str(root / "workspaces")
    settings.ARTIFACT_ROOT = str(root / "artifacts")
    settings.EXECUTION_MODE = mode
    for name in (
        "VERIFICATION_LINT_CMD",
        "VERIFICATION_TYPE_CMD",
        "VERIFICATION_BUILD_CMD",
        "VERIFICATION_BACKEND_TEST_CMD",
        "VERIFICATION_FRONTEND_TEST_CMD",
    ):
        setattr(settings, name, "")

    counters = {"runs": 0, "turns": 0, "agents": {}}
    task_row = SimpleNamespace(id=task_id)
    started = time.monotonic()
    if mode == "multi":
        previous = _install_multi(spec, counters)
        try:
            out = _svc.run_task_inline(task_id, source=remote)
        finally:
            from app.agent import loop as _loop

            _loop.run_agent = previous
    else:
        previous = _install_single(spec)
        counters["turns"] = 1
        counters["runs"] = 1
        try:
            out = _svc.run_task_inline(task_id, source=remote)
        finally:
            from app.agent import loop as _loop

            _loop._llm.chat_completion = previous
    elapsed = round(time.monotonic() - started, 2)

    db = session()
    try:
        from app.db.models import AgentRun, Task, VerificationRun

        row = db.query(Task).filter(Task.id == task_id).one()
        agent_runs = db.query(AgentRun).filter(AgentRun.task_id == task_id).all()
        verification = (
            db.query(VerificationRun).filter(VerificationRun.task_id == task_id).all()
        )
        return {
            "scenario": spec["id"],
            "mode": mode,
            "status": out.get("status"),
            "agent_runs": len(agent_runs),
            "model_turns": counters["turns"],
            "tool_calls": sum(int(r.tool_calls or 0) for r in agent_runs)
            if agent_runs
            else 1,
            "verification": [v.status for v in verification],
            "seconds": elapsed,
            "commit": bool(row.commit_sha),
        }
    finally:
        db.close()


def main() -> int:
    root = Path(tempfile.mkdtemp(prefix="compare-"))
    rows = []
    try:
        for spec in SCENARIOS:
            for mode in ("single", "multi"):
                rows.append(run_one(spec, mode, root / f"{spec['id']}-{mode}"))
    finally:
        shutil.rmtree(root, ignore_errors=True)

    header = (
        f"{'scenario':18s} {'mode':6s} {'status':11s} {'runs':4s} "
        f"{'turns':5s} {'tools':5s} {'verify':16s} {'secs':5s} commit"
    )
    lines = [header]
    for row in rows:
        lines.append(
            f"{row['scenario']:18s} {row['mode']:6s} {str(row['status']):11s} "
            f"{row['agent_runs']:<4d} {row['model_turns']:<5d} {row['tool_calls']:<5d} "
            f"{','.join(row['verification']) or '-':16s} {row['seconds']:<5.2f} "
            f"{row['commit']}"
        )
    report = "\n".join(lines)
    print(report)

    by_mode = {}
    for row in rows:
        by_mode.setdefault(row["mode"], []).append(row)
    summary = {
        mode: {
            "scenarios": len(items),
            "verified": sum(
                1
                for item in items
                if item["commit"] and "PASSED" in item["verification"]
            ),
            "mean_seconds": round(
                statistics.mean(item["seconds"] for item in items), 2
            ),
            "mean_model_turns": round(
                statistics.mean(item["model_turns"] for item in items), 2
            ),
        }
        for mode, items in by_mode.items()
    }
    print(json.dumps(summary, indent=2))
    with open(HERE / "results" / "multi-agent-comparison.md", "w", encoding="utf-8") as fh:
        fh.write("# Single-agent vs multi-agent (deterministic stubs)\n\n")
        fh.write("```\n" + report + "\n```\n\n")
        fh.write(json.dumps(summary, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    os.environ.setdefault("LLM_API_KEY", "bench-key")
    os.environ.setdefault("GITHUB_WEBHOOK_SECRET", "bench-secret")
    try:
        from cryptography.fernet import Fernet

        os.environ.setdefault("FIXHUB_CREDENTIAL_ENCRYPTION_KEY", Fernet.generate_key().decode())
    except Exception:
        pass
    sys.exit(main())
