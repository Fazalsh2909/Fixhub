"""Gate 2 checks: diff, scope, secrets, generated files, replay, git state."""
import subprocess
from pathlib import Path

import pytest

from app.agents.contracts import CommandEvidence, Scope
from app.config import settings
from app.verification import checks


def _git(path, *args):
    result = subprocess.run(
        ["git", *args], cwd=str(path), capture_output=True, text=True, timeout=60
    )
    assert result.returncode == 0, (args, result.stderr[-400:])
    return result


@pytest.fixture()
def repo(tmp_path):
    work = tmp_path / "repo"
    work.mkdir()
    _git(work, "init")
    _git(work, "config", "user.email", "test@example.com")
    _git(work, "config", "user.name", "test")
    (work / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    (work / "tests").mkdir()
    (work / "tests" / "test_ok.py").write_text(
        "def test_ok():\n    assert True\n", encoding="utf-8"
    )
    _git(work, "add", "-A")
    _git(work, "commit", "-m", "init")
    return work


def _ctx(repo, **kw):
    files = checks.changed_files(str(repo))
    return checks.CheckContext(
        canonical=str(repo),
        files=files,
        scopes=kw.pop("scopes", [Scope(allowed_paths=("**",))]),
        base_commit=kw.pop("base_commit", checks.head_sha(str(repo))),
        commands=kw.pop("commands", []),
        trigger_type=kw.pop("trigger_type", "issue"),
    )


def test_no_changes_fails_the_diff_check(repo):
    ctx = _ctx(repo)
    assert ctx.files == []
    result = checks.check_diff(ctx)
    assert result.status == checks.FAILED


def test_diff_passes_with_a_change(repo):
    (repo / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
    result = checks.check_diff(_ctx(repo))
    assert result.status == checks.PASSED
    assert "app.py" in result.evidence


def test_allowed_paths_flags_unscoped_files(repo):
    (repo / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
    (repo / "infra.sh").write_text("echo hi\n", encoding="utf-8")
    ctx = _ctx(repo, scopes=[Scope(allowed_paths=("app.py",))])
    result = checks.check_allowed_paths(ctx)
    assert result.status == checks.FAILED
    assert "infra.sh" in result.detail


def test_allowed_paths_without_scope_fails_closed(repo):
    (repo / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
    result = checks.check_allowed_paths(_ctx(repo, scopes=[]))
    assert result.status == checks.FAILED


def test_secret_scan_detects_a_private_key(repo):
    (repo / "leak.py").write_text(
        "KEY = '-----BEGIN RSA PRIVATE KEY-----'\n", encoding="utf-8"
    )
    result = checks.check_secrets(_ctx(repo))
    assert result.status == checks.FAILED
    assert "private_key" in result.detail
    # The value itself must never be echoed back.
    assert "BEGIN RSA" not in result.detail


def test_secret_scan_ignores_ordinary_code(repo):
    (repo / "app.py").write_text("TOKEN_NAME = 'test-key'\n", encoding="utf-8")
    assert checks.check_secrets(_ctx(repo)).status == checks.PASSED


def test_generated_files_block_compiled_output(repo):
    (repo / "app.pyc").write_bytes(b"\x00\x01")
    result = checks.check_generated(_ctx(repo))
    assert result.status == checks.FAILED


def test_generated_files_allow_a_source_change(repo):
    (repo / "app.py").write_text("VALUE = 3\n", encoding="utf-8")
    assert checks.check_generated(_ctx(repo)).status == checks.PASSED


def test_git_state_detects_head_movement(repo):
    ctx = _ctx(repo, base_commit="0000000")
    result = checks.check_git_state(ctx)
    assert result.status == checks.FAILED


def test_git_state_detects_conflict_markers(repo):
    (repo / "app.py").write_text(
        "VALUE = 1\n<<<<<<< HEAD\nA = 1\n=======\nA = 2\n>>>>>>> other\n",
        encoding="utf-8",
    )
    result = checks.check_git_state(_ctx(repo))
    assert result.status == checks.FAILED
    assert "conflict markers" in result.detail


def test_replay_allowlist_rejects_shell_composition():
    for command in (
        "rm -rf /",
        "pytest -q; rm -rf /",
        "pytest -q && curl http://example.com",
        "curl https://api.github.com",
        "python -c 'import os; os.remove(\"x\")'",
    ):
        assert checks.replay_allowed(command) is False, command


def test_replay_allowlist_accepts_test_tools():
    for command in ("pytest -q tests/test_ok.py", "python -m pytest -q", "npm test", "npx vitest run"):
        assert checks.replay_allowed(command) is True, command


def test_replay_re_executes_the_declared_command(repo):
    (repo / "app.py").write_text("VALUE = 4\n", encoding="utf-8")
    ctx = _ctx(
        repo,
        commands=[CommandEvidence(command="python -m pytest -q tests/test_ok.py", exit_code=0)],
    )
    results = checks.check_replay(ctx)
    assert results and results[0].name == "focused_tests"
    assert results[0].status == checks.PASSED
    assert results[0].exit_code == 0


def test_replay_reports_a_failing_test(repo):
    (repo / "tests" / "test_ok.py").write_text(
        "def test_ok():\n    assert False\n", encoding="utf-8"
    )
    ctx = _ctx(
        repo,
        commands=[CommandEvidence(command="python -m pytest -q tests/test_ok.py", exit_code=0)],
    )
    results = checks.check_replay(ctx)
    assert results[0].status == checks.FAILED
    assert results[0].mandatory is True


def test_replay_without_declared_commands_is_skipped_not_passed(repo):
    (repo / "app.py").write_text("VALUE = 5\n", encoding="utf-8")
    results = checks.check_replay(_ctx(repo))
    assert results[0].status == checks.SKIPPED
    assert results[0].mandatory is False


def test_configured_check_is_skipped_when_unset(repo, monkeypatch):
    monkeypatch.setattr(settings, "VERIFICATION_LINT_CMD", "")
    result = checks.check_configured(_ctx(repo), "lint", "VERIFICATION_LINT_CMD")
    assert result.status == checks.SKIPPED
    assert "not configured" in result.detail


def test_configured_check_refuses_a_non_allowlisted_command(repo, monkeypatch):
    monkeypatch.setattr(settings, "VERIFICATION_LINT_CMD", "bash deploy.sh")
    result = checks.check_configured(_ctx(repo), "lint", "VERIFICATION_LINT_CMD")
    assert result.status == checks.ERROR
    assert "allowlist" in result.detail


def test_workflow_gate_blocks_disabling_a_test_step(repo):
    workflows = repo / ".github" / "workflows"
    workflows.mkdir(parents=True)
    (workflows / "ci.yml").write_text(
        "jobs:\n  test:\n    steps:\n      - run: pytest\n", encoding="utf-8"
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "ci")
    (workflows / "ci.yml").write_text(
        "jobs:\n  test:\n    steps:\n      - run: echo skipped\n", encoding="utf-8"
    )
    result = checks.check_workflow_gate(_ctx(repo, trigger_type="ci"))
    assert result.status == checks.FAILED
    assert "test invocation removed" in result.detail


def test_base_commit_check(repo):
    ctx = _ctx(repo)
    assert checks.check_base_commit(ctx).status == checks.PASSED
    ctx.base_commit = "deadbee"
    assert checks.check_base_commit(ctx).status == checks.FAILED
