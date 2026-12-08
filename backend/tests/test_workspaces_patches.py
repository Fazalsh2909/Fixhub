"""Workspaces: isolated copies, patches relative to the live tree, safe integration."""
import subprocess
from pathlib import Path

import pytest

from app.agents.contracts import Scope
from app.config import settings
from app.workspaces import integration, manager, patches


def _git(path, *args):
    result = subprocess.run(
        ["git", *args], cwd=str(path), capture_output=True, text=True, timeout=60
    )
    assert result.returncode == 0, (args, result.stderr[-400:])
    return result


@pytest.fixture()
def repo(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "WORKSPACE_ROOT", str(tmp_path / "ws"))
    monkeypatch.setattr(settings, "ARTIFACT_ROOT", str(tmp_path / "artifacts"))
    work = tmp_path / "src"
    work.mkdir()
    _git(work, "init")
    _git(work, "config", "user.email", "test@example.com")
    _git(work, "config", "user.name", "test")
    (work / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    (work / "tests").mkdir()
    (work / "tests" / "test_calc.py").write_text(
        "from calc import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n",
        encoding="utf-8",
    )
    _git(work, "add", "-A")
    _git(work, "commit", "-m", "init with bug")
    return str(work)


def test_agent_copy_is_complete_and_outside_the_canonical_workspace(repo):
    workspace = manager.prepare(repo, task_id=7, run_id=1)
    assert Path(workspace).is_dir()
    assert not Path(workspace).resolve().is_relative_to(Path(repo).resolve())
    assert (Path(workspace) / "calc.py").is_file()
    assert (Path(workspace) / "tests" / "test_calc.py").is_file()
    assert not (Path(workspace) / ".git").exists()


def test_patch_captures_modification_and_new_file(repo):
    workspace = manager.prepare(repo, task_id=8, run_id=1)
    (Path(workspace) / "calc.py").write_text(
        "def add(a, b):\n    return a + b\n", encoding="utf-8"
    )
    (Path(workspace) / "extra.py").write_text("X = 1\n", encoding="utf-8")

    result = patches.extract(repo, workspace)
    assert result.ok, result.error
    assert "calc.py" in result.files
    assert "extra.py" in result.files
    assert "+    return a + b" in result.text
    assert patches.validate_patch_text(result.text) == []


def test_patch_ignores_work_already_integrated(repo):
    """A second agent's patch must be relative to the CURRENT tree, not HEAD."""
    first = manager.prepare(repo, task_id=9, run_id=1)
    (Path(first) / "one.py").write_text("ONE = 1\n", encoding="utf-8")
    patch_one = patches.extract(repo, first)
    assert integration.apply_patch(repo, patch_one.text, scope=Scope()).ok

    second = manager.prepare(repo, task_id=9, run_id=2)
    (Path(second) / "two.py").write_text("TWO = 2\n", encoding="utf-8")
    patch_two = patches.extract(repo, second)
    assert patch_two.ok, patch_two.error
    assert patch_two.files == ["two.py"], patch_two.files
    applied = integration.apply_patch(repo, patch_two.text, scope=Scope())
    assert applied.ok, applied.error
    assert (Path(repo) / "one.py").is_file()
    assert (Path(repo) / "two.py").is_file()


def test_out_of_scope_patch_is_rejected_without_touching_the_tree(repo):
    workspace = manager.prepare(repo, task_id=10, run_id=1)
    (Path(workspace) / "calc.py").write_text(
        "def add(a, b):\n    return 0\n", encoding="utf-8"
    )
    patch = patches.extract(repo, workspace)
    assert patch.ok
    result = integration.apply_patch(
        repo, patch.text, scope=Scope(allowed_paths=("docs/**",))
    )
    assert result.ok is False
    assert result.reason == "scope_violation"
    assert "return a - b" in (Path(repo) / "calc.py").read_text(encoding="utf-8")


def test_replaying_an_integrated_patch_is_idempotent(repo):
    """A resumed task re-dispatches work; it must not "conflict" with itself."""
    workspace = manager.prepare(repo, task_id=11, run_id=1)
    (Path(workspace) / "new.py").write_text("N = 1\n", encoding="utf-8")
    patch = patches.extract(repo, workspace)
    assert integration.apply_patch(repo, patch.text, scope=Scope()).ok
    again = integration.apply_patch(repo, patch.text, scope=Scope())
    assert again.ok is True
    assert again.already_applied is True
    assert (Path(repo) / "new.py").read_text(encoding="utf-8") == "N = 1\n"


def test_a_patch_that_no_longer_fits_is_a_conflict(repo):
    workspace = manager.prepare(repo, task_id=14, run_id=1)
    (Path(workspace) / "calc.py").write_text(
        "def add(a, b):\n    return a + b\n", encoding="utf-8"
    )
    patch = patches.extract(repo, workspace)
    # The tree moves underneath the patch: it can neither apply nor reverse.
    (Path(repo) / "calc.py").write_text(
        "def add(a, b):\n    return b + a + 0\n", encoding="utf-8"
    )
    result = integration.apply_patch(repo, patch.text, scope=Scope())
    assert result.ok is False
    assert result.reason in ("conflict", "patch_rejected", "apply_failed")


def test_patch_with_path_traversal_is_refused():
    text = "diff --git a/../evil.sh b/../evil.sh\n+rm -rf /\n"
    problems = patches.validate_patch_text(text)
    assert problems
    result = integration.apply_patch(".", text)
    assert result.ok is False


def test_deleted_file_is_represented(repo):
    workspace = manager.prepare(repo, task_id=12, run_id=1)
    (Path(workspace) / "calc.py").unlink()
    patch = patches.extract(repo, workspace)
    assert patch.ok, patch.error
    assert "calc.py" in patch.deleted
    assert integration.apply_patch(repo, patch.text, scope=Scope()).ok
    assert not (Path(repo) / "calc.py").exists()


def test_patch_baseline_needs_no_git_identity(repo, tmp_path, monkeypatch):
    """CI runners have no global git config; the baseline must not need one.

    A workspace cloned from a remote has no repository-local `user.email`
    either, so relying on it makes the second patch of a task silently degrade
    to a diff against HEAD and fail to apply.
    """
    _git(repo, "config", "--unset", "user.email")
    _git(repo, "config", "--unset", "user.name")
    empty = tmp_path / "empty-gitconfig"
    empty.write_text("", encoding="utf-8")
    for name in (
        "GIT_AUTHOR_NAME",
        "GIT_AUTHOR_EMAIL",
        "GIT_COMMITTER_NAME",
        "GIT_COMMITTER_EMAIL",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(empty))
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", str(empty))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))

    baseline = patches.workspace_baseline(repo)
    assert len(baseline) == 40, "baseline commit could not be created"

    first = manager.prepare(repo, task_id=14, run_id=1)
    (Path(first) / "one.py").write_text("ONE = 1\n", encoding="utf-8")
    patch_one = patches.extract(repo, first)
    assert patch_one.ok, patch_one.error
    assert integration.apply_patch(repo, patch_one.text, scope=Scope()).ok

    second = manager.prepare(repo, task_id=14, run_id=2)
    (Path(second) / "two.py").write_text("TWO = 2\n", encoding="utf-8")
    patch_two = patches.extract(repo, second)
    assert patch_two.ok, patch_two.error
    # The first agent's file is already integrated: not re-emitted.
    assert patch_two.files == ["two.py"], patch_two.files
    assert integration.apply_patch(repo, patch_two.text, scope=Scope()).ok


def test_extract_refuses_a_missing_baseline(repo, monkeypatch):
    """A baseline failure must surface, never quietly become a HEAD diff."""
    monkeypatch.setattr(patches, "workspace_baseline", lambda _canonical: "")
    workspace = manager.prepare(repo, task_id=15, run_id=1)
    (Path(workspace) / "one.py").write_text("ONE = 1\n", encoding="utf-8")
    result = patches.extract(repo, workspace)
    assert result.ok is False
    assert "baseline" in result.error
    assert result.text == ""


def test_cleanup_only_removes_agent_directories(repo):
    workspace = manager.prepare(repo, task_id=13, run_id=1)
    manager.cleanup(workspace)
    assert not Path(workspace).exists()
    assert Path(repo).is_dir()
    # Never deletes the canonical tree, even if asked to.
    manager.cleanup(repo)
    assert Path(repo).is_dir()
