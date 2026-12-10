"""The worker systemd unit matches the real host, with one entrypoint.

`infra/systemd/fixhub-worker.service` is rendered for the deployment by
`infra/systemd/install_worker_unit.py`. These tests pin the facts that decide
whether the worker starts at all: the real virtualenv, the canonical backend
directory, the same `.env` as the API, and exactly one `ExecStart` that runs
`python -m app.tasks.worker`.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

INFRA = Path(__file__).resolve().parents[2] / "infra" / "systemd"
sys.path.insert(0, str(INFRA))

import install_worker_unit as _installer  # noqa: E402

SOURCE = INFRA / "fixhub-worker.service"


def test_tracked_unit_carries_the_real_deployment_paths():
    text = SOURCE.read_text(encoding="utf-8")
    lines = [line.strip() for line in text.splitlines()]

    assert "WorkingDirectory=/home/ubuntu/Fixhub/backend" in lines
    assert "EnvironmentFile=/home/ubuntu/Fixhub/backend/.env" in lines
    assert (
        "ExecStart=/home/ubuntu/.venvs/fixhub312/bin/python -m app.tasks.worker"
        in lines
    )
    assert "Restart=always" in lines
    assert "User=fixhub" in lines
    # The netd/egress service tree must not run the worker (comments may
    # explain why; no directive may point there).
    directives = [line for line in lines if line and not line.startswith("#")]
    assert not any("/opt/fixhub" in line for line in directives)


def test_unit_has_exactly_one_execstart_and_no_chained_command():
    text = SOURCE.read_text(encoding="utf-8")
    starts = [line for line in text.splitlines() if line.startswith("ExecStart=")]

    assert len(starts) == 1
    assert "scheduler" not in starts[0]
    assert ";" not in starts[0]
    assert "&&" not in starts[0]


def test_installer_renders_the_same_paths_for_the_default_host():
    text = _installer.render_unit(SOURCE)

    assert text == SOURCE.read_text(encoding="utf-8").replace("\r\n", "\n")
    assert _installer.unit_problems(text) == []


def test_installer_refuses_a_chained_or_duplicate_entrypoint():
    text = _installer.render_unit(SOURCE)
    chained = text.replace(
        "ExecStart=/home/ubuntu/.venvs/fixhub312/bin/python -m app.tasks.worker",
        "ExecStart=/bin/bash -c 'rq scheduler; "
        "/home/ubuntu/.venvs/fixhub312/bin/python -m app.tasks.worker'",
    )
    assert _installer.unit_problems(chained)

    doubled = text + (
        "ExecStart=/home/ubuntu/.venvs/fixhub312/bin/python -m app.tasks.worker\n"
    )
    problems = _installer.unit_problems(doubled)
    assert any("exactly one ExecStart" in problem for problem in problems)


def test_installer_rejects_a_foreign_virtualenv():
    text = _installer.render_unit(
        SOURCE, python="/opt/fixhub/backend/.venv/bin/python"
    )

    problems = _installer.unit_problems(
        text, python="/home/ubuntu/.venvs/fixhub312/bin/python"
    )
    assert any("ExecStart must be" in problem for problem in problems)


def test_live_process_check_rejects_a_bare_rq_or_scheduler():
    python = "/home/ubuntu/.venvs/fixhub312/bin/python"

    assert _installer.cmdline_problems(
        [python, "-m", "app.tasks.worker"], python=python
    ) == []
    assert _installer.cmdline_problems(
        [python, "-m", "rq", "worker", "fixhub"], python=python
    )
    assert _installer.cmdline_problems(
        [python, "-m", "app.tasks.worker", "scheduler"], python=python
    )


def test_installer_writes_the_unit_into_the_systemd_dir(tmp_path):
    dest = _installer.install(systemd_dir=tmp_path)

    assert dest == tmp_path / "fixhub-worker.service"
    assert "ExecStart=/home/ubuntu/.venvs/fixhub312/bin/python" in dest.read_text(
        encoding="utf-8"
    )
