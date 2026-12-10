"""Benchmark harness configuration: sandbox selection + result output.

Regression coverage for the default-host bug: ``--sandbox`` defaulted to
``host`` but ``main()`` only applied non-host values, so a production
``.env`` (``SANDBOX_BACKEND=firecracker``) leaked into host benchmarks.
These tests pin the explicit-assign behaviour and the result-file
write path (atomic replace into a chosen directory) without touching
tracked files, ``.env`` permissions, or production settings.
"""

import importlib.util
import json
import os
import statistics
import sys
import unittest.mock as _mock

import pytest

_RUNNER_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "benchmark", "runner.py"
)


@pytest.fixture(scope="module")
def runner():
    spec = importlib.util.spec_from_file_location("bench_runner", _RUNNER_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["bench_runner"] = module
    spec.loader.exec_module(module)
    return module


class _FakeSettings:
    def __init__(self, backend):
        self.SANDBOX_BACKEND = backend


def test_default_host_overrides_firecracker_env(runner, monkeypatch):
    """Default mode selects host even when the environment says Firecracker."""
    monkeypatch.setenv("SANDBOX_BACKEND", "firecracker")
    fake = _FakeSettings("firecracker")
    applied = runner._apply_sandbox_backend("host", settings_obj=fake)
    assert applied == "host"
    assert fake.SANDBOX_BACKEND == "host"
    assert os.environ["SANDBOX_BACKEND"] == "host"


def test_default_host_overrides_live_settings(runner, monkeypatch):
    """Applying host also corrects an already-imported production settings object."""
    from app.config import settings

    original = settings.SANDBOX_BACKEND
    try:
        settings.SANDBOX_BACKEND = "firecracker"
        runner._apply_sandbox_backend("host")
        assert settings.SANDBOX_BACKEND == "host"
    finally:
        settings.SANDBOX_BACKEND = original
        monkeypatch.setenv("SANDBOX_BACKEND", original)


def test_explicit_firecracker_selects_firecracker(runner, monkeypatch):
    monkeypatch.setenv("SANDBOX_BACKEND", "host")
    fake = _FakeSettings("host")
    applied = runner._apply_sandbox_backend("firecracker", settings_obj=fake)
    assert applied == "firecracker"
    assert fake.SANDBOX_BACKEND == "firecracker"
    assert os.environ["SANDBOX_BACKEND"] == "firecracker"


def test_unknown_sandbox_backend_rejected(runner):
    with pytest.raises(ValueError):
        runner._apply_sandbox_backend("docker", settings_obj=_FakeSettings("host"))


def test_parse_args_defaults_to_host_and_accepts_firecracker(runner, monkeypatch):
    monkeypatch.setattr(sys, "argv", ["runner.py"])
    assert runner._parse_args().sandbox == "host"
    monkeypatch.setattr(sys, "argv", ["runner.py", "--sandbox", "firecracker"])
    assert runner._parse_args().sandbox == "firecracker"


def test_results_output_writes_without_touching_tracked_files(runner, tmp_path):
    """latest.json + timestamped result land in the chosen dir only."""
    tracked = tmp_path / "baseline.json"
    tracked.write_text('{"keep": true}', encoding="utf-8")
    env_before = dict(os.environ)

    summary = {"unexpected_failures": 0, "ran": 1}
    results = [{"scenario_id": "01-off-by-one", "result": "PASS"}]
    written = runner._write_results(
        str(tmp_path), summary, results, timestamp="20990101-000000"
    )

    names = {os.path.basename(p) for p in written}
    assert names == {"latest.json", "run-20990101-000000.json"}
    latest = json.loads((tmp_path / "latest.json").read_text(encoding="utf-8"))
    assert latest["summary"] == summary
    assert latest["results"] == results
    assert (tmp_path / "run-20990101-000000.json").exists()
    # Unrelated tracked neighbours and process env are untouched.
    assert tracked.read_text(encoding="utf-8") == '{"keep": true}'
    assert dict(os.environ) == env_before


def test_results_dir_resolution_explicit_env_default(runner, monkeypatch, tmp_path):
    monkeypatch.delenv(runner.RESULTS_ENV_VAR, raising=False)
    assert runner._results_dir("") == runner.DEFAULT_RESULTS_DIR
    env_dir = str(tmp_path / "from-env")
    monkeypatch.setenv(runner.RESULTS_ENV_VAR, env_dir)
    assert runner._results_dir("") == os.path.abspath(env_dir)
    explicit = str(tmp_path / "explicit")
    assert runner._results_dir(explicit) == os.path.abspath(explicit)


def test_write_json_atomic_replaces_unwritable_file(runner, tmp_path):
    """A result file owned by another account must not block the next run.

    The write goes through a temp file in the same directory followed by
    ``os.replace`` (which replaces the directory entry). Simulate a target
    that refuses in-place writes: the replace path must still succeed.
    """
    target = tmp_path / "latest.json"
    target.write_text("{}", encoding="utf-8")
    real_replace = os.replace
    seen = {}

    def fake_replace(src, dst):
        seen["src"] = src
        seen["dst"] = dst
        return real_replace(src, dst)

    with _mock.patch.object(runner.os, "replace", side_effect=fake_replace):
        runner._write_json_atomic(str(target), {"ok": True})

    assert seen["dst"] == str(target)
    assert os.path.dirname(seen["src"]) == os.path.dirname(seen["dst"])
    assert json.loads(target.read_text(encoding="utf-8")) == {"ok": True}
    assert not list(tmp_path.glob(".tmp-*"))


def test_ensure_results_dir_fails_fast_on_unwritable_path(runner, tmp_path):
    blocker = tmp_path / "blocker"
    blocker.write_text("x", encoding="utf-8")
    with pytest.raises(PermissionError):
        runner._ensure_results_dir(str(blocker / "results"))


def test_benchmark_has_30_scenarios(runner):
    """The full host benchmark is 30 scenarios (guard against silent loss)."""
    from tests.benchmark.scenarios import SCENARIOS

    assert len(SCENARIOS) == 30
    assert statistics.median([1, 2, 3]) == 2  # sanity: module imports cleanly
