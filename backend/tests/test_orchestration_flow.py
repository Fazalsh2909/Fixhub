"""Multi-agent pipeline: plan -> specialists -> review -> verify -> publish.

The agent runtime is stubbed (no model calls, per the project's test policy),
but everything else is real: the orchestrator, assignments, patch extraction,
integration, both gates, the publication path and the database.
"""
import json
import re
import subprocess
from pathlib import Path
from types import SimpleNamespace

from app.agent import loop as _loop
from app.config import settings
from app.db.models import (
    AgentArtifact,
    AgentAssignment,
    AgentReview,
    AgentRun,
    ExecutionPlan,
    OrchestrationRun,
    Task,
    TaskEvent,
    VerificationRun,
)
from app.tasks import service as _svc

FIXED = "def add(a, b):\n    return a + b\n"
APPROVE = json.dumps(
    {
        "decision": "APPROVE",
        "summary": "the diff fixes the reported bug and stays in scope",
        "findings": [],
        "scope_compliant": True,
    }
)
BLOCK = json.dumps(
    {
        "decision": "REQUEST_REVISION",
        "summary": "the regression test does not assert the reported behaviour",
        "findings": [
            {
                "severity": "major",
                "category": "tests",
                "message": "assertion does not cover add(2, 3)",
            }
        ],
        "scope_compliant": True,
    }
)


def _git(path, *args):
    result = subprocess.run(
        ["git", *args], cwd=str(path), capture_output=True, text=True, timeout=60
    )
    assert result.returncode == 0, (args, result.stderr[-400:])
    return result


def _fixture_repo(tmp_path):
    remote = tmp_path / "calc.git"
    _git(tmp_path, "init", "--bare", str(remote))
    work = tmp_path / "src"
    _git(tmp_path, "clone", str(remote), str(work))
    _git(work, "config", "user.email", "test@example.com")
    _git(work, "config", "user.name", "test")
    (work / "calc.py").write_text(
        "def add(a, b):\n    return a - b  # BUG: should add\n", encoding="utf-8"
    )
    (work / "test_calc.py").write_text(
        "from calc import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n",
        encoding="utf-8",
    )
    (work / ".gitignore").write_text("__pycache__/\n.pytest_cache/\n", encoding="utf-8")
    _git(work, "add", "-A")
    _git(work, "commit", "-m", "init with bug")
    _git(work, "push", "-u", "origin", "HEAD:main")
    subprocess.run(
        ["git", "symbolic-ref", "HEAD", "refs/heads/main"],
        cwd=str(remote),
        capture_output=True,
        timeout=30,
    )
    return str(remote)


def _agent_type(system_prompt):
    match = re.search(r"You are the (\w+) agent", str(system_prompt or ""))
    return match.group(1) if match else ""


def _result(summary, tool_calls=1):
    return SimpleNamespace(
        finished=True,
        summary=summary,
        tool_calls=tool_calls,
        cancelled=False,
        lease_lost=False,
        usage_limited=False,
    )


def _default_fix(workspace, attempt):
    (Path(workspace) / "calc.py").write_text(FIXED, encoding="utf-8")


def _stub_agents(monkeypatch, *, fix=None, review=APPROVE, command="python -m pytest -q test_calc.py"):
    """Replace the model loop with a scripted, deterministic agent runtime."""
    counts = {"issue_fixer": 0}

    def fake_run_agent(**kwargs):
        kind = _agent_type(kwargs.get("system_prompt"))
        workspace = Path(kwargs["workspace"])
        on_tool = kwargs.get("on_tool")
        if kind == "code_reviewer":
            if on_tool:
                on_tool(
                    {
                        "tool": "read_file",
                        "args": {"path": "calc.py"},
                        "ok": True,
                        "step": 1,
                    }
                )
            return _result(review)
        if kind == "investigator":
            return _result(
                json.dumps({"root_cause": "add() subtracts", "handoff": "issue_fixer"})
            )
        if kind == "test_engineer":
            return _result(json.dumps({"root_cause": "test coverage gap"}))
        if kind == "issue_fixer":
            counts["issue_fixer"] += 1
            (fix or _default_fix)(workspace, counts["issue_fixer"])
            if on_tool:
                on_tool(
                    {
                        "tool": "run_command",
                        "args": {"command": command},
                        "ok": True,
                        "exit_code": 0,
                        "step": 2,
                        "duration_ms": 5,
                    }
                )
            return _result(
                json.dumps(
                    {
                        "root_cause": "add() used - instead of +",
                        "tests_added": [],
                        "known_risks": [],
                    }
                ),
                tool_calls=2,
            )
        return _result("{}")

    monkeypatch.setattr(_loop, "run_agent", fake_run_agent)
    return counts


def _task(db, **kw):
    row = Task(
        repository="acme/calc",
        trigger_type="issue",
        issue_number=1,
        issue_title="add() subtracts instead of adding",
        issue_body="add(2, 3) returns -1",
        status="RUNNING",
        **kw,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


def _settings(monkeypatch, tmp_path, mode="multi"):
    monkeypatch.setattr(settings, "WORKSPACE_ROOT", str(tmp_path / "workspaces"))
    monkeypatch.setattr(settings, "ARTIFACT_ROOT", str(tmp_path / "artifacts"))
    monkeypatch.setattr(settings, "EXECUTION_MODE", mode)
    for name in (
        "VERIFICATION_LINT_CMD",
        "VERIFICATION_TYPE_CMD",
        "VERIFICATION_BUILD_CMD",
        "VERIFICATION_BACKEND_TEST_CMD",
        "VERIFICATION_FRONTEND_TEST_CMD",
    ):
        monkeypatch.setattr(settings, name, "")


def test_multi_agent_issue_end_to_end(db, tmp_path, monkeypatch):
    _settings(monkeypatch, tmp_path)
    remote = _fixture_repo(tmp_path)
    task = _task(db)
    _stub_agents(monkeypatch)

    out = _svc.run_task_inline(task.id, source=remote)

    assert out["status"] == "COMPLETED", out
    assert out.get("orchestrated") is True
    db.expire_all()
    row = db.query(Task).filter(Task.id == task.id).one()
    assert row.execution_mode == "multi"
    assert row.commit_sha and len(row.commit_sha) == 40
    assert row.branch == f"fixhub-fixes/issue-1-task-{task.id}"

    orchestration = db.query(OrchestrationRun).filter_by(task_id=task.id).one()
    assert orchestration.status in ("COMPLETED", "CI_MONITORING", "PR_OPENED")
    assert orchestration.plan_version >= 1

    plan = db.query(ExecutionPlan).filter_by(task_id=task.id).one()
    plan_data = json.loads(plan.plan_json)
    assert [step["agent_type"] for step in plan_data["steps"]] == ["issue_fixer"]
    assert any(item["agent"] == "code_reviewer" for item in plan_data["skipped"])

    assignments = db.query(AgentAssignment).filter_by(task_id=task.id).all()
    assert {"issue_fixer", "code_reviewer"} <= {a.agent_type for a in assignments}

    runs = db.query(AgentRun).filter_by(task_id=task.id).all()
    assert runs and all(r.status == "COMPLETED" for r in runs)
    assert any(r.total_tokens is not None or r.model_calls == 0 for r in runs)

    artifacts = db.query(AgentArtifact).all()
    assert any(a.artifact_type == "patch" for a in artifacts)

    reviews = db.query(AgentReview).all()
    assert any(r.decision == "APPROVE" for r in reviews)
    author_run_ids = {r.id for r in runs if r.agent_type == "issue_fixer"}
    assert all(
        r.reviewer_run_id is None or r.reviewer_run_id not in author_run_ids
        for r in reviews
    ), "an agent reviewed its own work"

    verification = db.query(VerificationRun).one()
    assert verification.status == "PASSED"
    assert verification.report_ref

    # Agent events are mirrored into the existing task timeline with an AGENT_
    # prefix, so the current activity feed keeps rendering them.
    types = {e.type for e in db.query(TaskEvent).filter_by(task_id=task.id).all()}
    assert {
        "AGENT_PLAN_CREATED",
        "AGENT_RUN_STARTED",
        "AGENT_RUN_FINISHED",
        "AGENT_ORCHESTRATOR_DECISION",
        "COMMIT_CREATED",
    } <= types

    remote_branch = subprocess.run(
        ["git", "ls-remote", remote, row.branch],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert row.branch in remote_branch.stdout


def test_verification_failure_triggers_a_bounded_repair(db, tmp_path, monkeypatch):
    _settings(monkeypatch, tmp_path)
    remote = _fixture_repo(tmp_path)
    task = _task(db)

    def leaky_fix(workspace, attempt):
        target = Path(workspace) / "calc.py"
        target.write_text(FIXED, encoding="utf-8")
        secret = Path(workspace) / "notes.py"
        if attempt == 1:
            secret.write_text("KEY = '-----BEGIN RSA PRIVATE KEY-----\n'\n", encoding="utf-8")
        else:
            secret.write_text("KEY = 'placeholder'\n", encoding="utf-8")

    counts = _stub_agents(monkeypatch, fix=leaky_fix)
    out = _svc.run_task_inline(task.id, source=remote)

    assert out["status"] == "COMPLETED", out
    assert counts["issue_fixer"] >= 2, "the failure did not trigger a repair"
    db.expire_all()
    verification = (
        db.query(VerificationRun).filter_by(task_id=task.id).order_by(VerificationRun.id).all()
    )
    assert [v.status for v in verification] == ["FAILED", "PASSED"]
    orchestration = db.query(OrchestrationRun).filter_by(task_id=task.id).one()
    assert orchestration.revision_rounds >= 1
    assert db.query(Task).filter(Task.id == task.id).one().commit_sha


def test_persistent_review_block_escalates_without_publishing(db, tmp_path, monkeypatch):
    _settings(monkeypatch, tmp_path)
    remote = _fixture_repo(tmp_path)
    task = _task(db)
    counts = _stub_agents(monkeypatch, review=BLOCK)

    out = _svc.run_task_inline(task.id, source=remote)

    assert out["status"] == "NEEDS_REVIEW", out
    assert out.get("needs_human") is True
    db.expire_all()
    row = db.query(Task).filter(Task.id == task.id).one()
    assert not row.commit_sha
    orchestration = db.query(OrchestrationRun).filter_by(task_id=task.id).one()
    assert orchestration.status == "NEEDS_HUMAN"
    assert orchestration.revision_rounds == settings.MULTI_AGENT_MAX_REVISIONS
    assert db.query(VerificationRun).count() == 0
    assert counts["issue_fixer"] == settings.MULTI_AGENT_MAX_REVISIONS + 1


def test_firecracker_backend_refuses_multi_agent_execution(db, tmp_path, monkeypatch):
    _settings(monkeypatch, tmp_path)
    remote = _fixture_repo(tmp_path)
    task = _task(db)
    import app.sandbox.backend as _backend

    monkeypatch.setattr(_backend, "active_backend_name", lambda: "firecracker")

    out = _svc.run_task_inline(task.id, source=remote)

    assert out["status"] == "BLOCKED", out
    assert "firecracker" in (out.get("error") or "").lower()
    assert db.query(AgentRun).count() == 0
    assert db.query(OrchestrationRun).count() == 0


def test_orchestrator_refuses_firecracker_directly(db, tmp_path, monkeypatch):
    """The multi-agent path must refuse, not silently downgrade isolation."""
    _settings(monkeypatch, tmp_path)
    remote = _fixture_repo(tmp_path)
    task = _task(db)
    import app.sandbox.backend as _backend

    from app.orchestration import service as _orch

    monkeypatch.setattr(_backend, "active_backend_name", lambda: "firecracker")
    outcome = _orch.run_multi_agent(db, task=task, path=remote, ctx=None)

    assert outcome.status == "BLOCKED"
    assert "host sandbox backend" in outcome.error
    assert db.query(AgentRun).count() == 0


def test_out_of_scope_write_never_reaches_the_tree(db, tmp_path, monkeypatch):
    _settings(monkeypatch, tmp_path)
    remote = _fixture_repo(tmp_path)
    task = _task(db)

    def escapes_scope(workspace, attempt):
        (Path(workspace) / "calc.py").write_text(FIXED, encoding="utf-8")
        (Path(workspace) / ".env").write_text("TOKEN=abc\n", encoding="utf-8")

    _stub_agents(monkeypatch, fix=escapes_scope)
    out = _svc.run_task_inline(task.id, source=remote)

    assert out["status"] == "NEEDS_REVIEW", out
    db.expire_all()
    row = db.query(Task).filter(Task.id == task.id).one()
    assert not row.commit_sha
    canonical = Path(row.workspace)
    assert not (canonical / ".env").exists(), "an out-of-scope write was integrated"
    orchestration = db.query(OrchestrationRun).filter_by(task_id=task.id).one()
    assert orchestration.status == "NEEDS_HUMAN"
    assert "scope" in (orchestration.error or "").lower()


def test_single_agent_mode_still_runs_the_old_path(db, tmp_path, monkeypatch):
    """The feature flag must keep the untouched single-agent flow working."""
    _settings(monkeypatch, tmp_path, mode="single")
    remote = _fixture_repo(tmp_path)
    task = _task(db)

    # A scripted tool loop, exactly like the existing single-agent tests.
    from app.llm.client import AssistantMessage, ToolCall

    script = [
        AssistantMessage("", [ToolCall("1", "edit_file", {
            "path": "calc.py", "old": "return a - b  # BUG: should add",
            "new": "return a + b"})]),
        AssistantMessage("Fixed add().", []),
    ]
    state = {"i": 0}

    def fake_chat(messages, tools=None, **kw):
        message = script[min(state["i"], len(script) - 1)]
        state["i"] += 1
        return message

    monkeypatch.setattr(_loop._llm, "chat_completion", fake_chat)

    out = _svc.run_task_inline(task.id, source=remote)

    assert out["status"] == "COMPLETED", out
    assert not out.get("orchestrated")
    db.expire_all()
    assert db.query(Task).filter(Task.id == task.id).one().execution_mode == "single"
    assert db.query(OrchestrationRun).count() == 0
    assert db.query(AgentAssignment).count() == 0
