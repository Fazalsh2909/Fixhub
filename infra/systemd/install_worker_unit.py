#!/usr/bin/env python3
"""Install the ONE FixHub worker unit that matches the real host layout.

A service file in the repository does not install itself. This installer
renders the tracked `infra/systemd/fixhub-worker.service` for this host,
writes it to `/etc/systemd/system/fixhub-worker.service`, reloads systemd and
(when not told otherwise) restarts the worker and proves the RUNNING process
is `python -m app.tasks.worker`.

Why a rendered unit, not a second definition: the host runs the worker from
the canonical checkout with its own virtualenv and its own `.env`.

    repository   /home/ubuntu/Fixhub
    backend      /home/ubuntu/Fixhub/backend
    python       /home/ubuntu/.venvs/fixhub312/bin/python
    environment  /home/ubuntu/Fixhub/backend/.env
    unit         /etc/systemd/system/fixhub-worker.service

The installer fails closed on the configurations that have kept the queue
dead:

- an `ExecStart` that is not exactly `python -m app.tasks.worker` (a chained
  `rq scheduler; python -m app.tasks.worker` never starts the worker);
- more than one `ExecStart` (two consumers or two process shapes);
- a missing interpreter, backend directory or environment file;
- a live worker process whose command line is something else.

It never edits the database, migrations, Redis, the API unit or Firecracker
configuration.

Run as root on the host:

    sudo python3 infra/systemd/install_worker_unit.py

Options (every default is the real deployment):

    --repo /home/ubuntu/Fixhub
    --python /home/ubuntu/.venvs/fixhub312/bin/python
    --unit fixhub-worker
    --systemd-dir /etc/systemd/system
    --no-restart        install + daemon-reload only (deploy.sh uses this)
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from pathlib import Path

DEFAULT_REPO = "/home/ubuntu/Fixhub"
DEFAULT_PYTHON = "/home/ubuntu/.venvs/fixhub312/bin/python"
DEFAULT_UNIT = "fixhub-worker"
DEFAULT_SYSTEMD_DIR = Path("/etc/systemd/system")
SOURCE_NAME = "fixhub-worker.service"
SOURCE = Path(__file__).with_name(SOURCE_NAME)
UNIT_ARGS = ("-m", "app.tasks.worker")
ENV_FILE = "backend/.env"
BACKEND_DIR = "backend"


class InstallerError(RuntimeError):
    """A deployment step failed; the caller must not claim success."""


def run(cmd: list[str]) -> subprocess.CompletedProcess:
    """Run one system command without raising; callers inspect returncode."""
    return subprocess.run(cmd, capture_output=True, text=True, check=False)


def render_unit(
    source: Path = SOURCE,
    *,
    repo: str = DEFAULT_REPO,
    python: str = DEFAULT_PYTHON,
) -> str:
    """Render the tracked unit for this host. Pure: no filesystem writes.

    The tracked file carries the deployment paths; this rewrites them so a
    different checkout or virtualenv produces a coherent unit instead of a
    hand-edited copy.
    """
    source = Path(source)
    if not source.is_file():
        raise InstallerError(f"tracked worker unit not found: {source}")
    text = source.read_text(encoding="utf-8").replace("\r\n", "\n")
    backend = f"{repo.rstrip('/')}/{BACKEND_DIR}"
    out: list[str] = []
    for line in text.splitlines():
        if line.startswith("WorkingDirectory="):
            line = f"WorkingDirectory={backend}"
        elif line.startswith("EnvironmentFile="):
            line = f"EnvironmentFile={backend}/.env"
        elif line.startswith("ExecStart="):
            line = f"ExecStart={python} {' '.join(UNIT_ARGS)}"
        elif line.startswith("Documentation=file://"):
            line = (
                "Documentation=file://"
                f"{repo.rstrip('/')}/docs/architecture/queue-and-worker-architecture.md"
            )
        out.append(line)
    return "\n".join(out) + "\n"


def unit_problems(text: str, *, repo: str = DEFAULT_REPO, python: str = DEFAULT_PYTHON) -> list[str]:
    """Every reason this rendered unit must not be installed. Pure."""
    backend = f"{repo.rstrip('/')}/{BACKEND_DIR}"
    problems: list[str] = []
    lines = [line.strip() for line in text.splitlines()]
    starts = [line for line in lines if line.startswith("ExecStart=")]
    if len(starts) != 1:
        problems.append(
            f"expected exactly one ExecStart, found {len(starts)}: {starts}"
        )
    else:
        expected = f"ExecStart={python} {' '.join(UNIT_ARGS)}"
        if starts[0] != expected:
            problems.append(
                f"ExecStart must be {expected!r} (one worker entrypoint), got {starts[0]!r}"
            )
    if f"WorkingDirectory={backend}" not in lines:
        problems.append(f"WorkingDirectory must be {backend}")
    if f"EnvironmentFile={backend}/.env" not in lines:
        problems.append(f"EnvironmentFile must be {backend}/.env")
    if "Restart=always" not in lines:
        problems.append("Restart=always is required so a dead loop restarts")
    if "User=fixhub" not in lines:
        problems.append("User=fixhub is required (unprivileged API/worker tier)")
    return problems


def check_paths(repo: str, python: str) -> None:
    """Fail closed before writing a unit that cannot start."""
    backend = Path(repo).expanduser() / BACKEND_DIR
    env_file = backend / ".env"
    if not Path(python).expanduser().is_file():
        raise InstallerError(f"interpreter not found: {python}")
    if not backend.is_dir():
        raise InstallerError(f"backend directory not found: {backend}")
    if not env_file.is_file():
        raise InstallerError(
            f"environment file not found: {env_file} — the worker must load the "
            "same production environment as the API"
        )


def install(
    *,
    repo: str = DEFAULT_REPO,
    python: str = DEFAULT_PYTHON,
    unit: str = DEFAULT_UNIT,
    systemd_dir: Path = DEFAULT_SYSTEMD_DIR,
    source: Path = SOURCE,
) -> Path:
    """Render, validate and write the unit. Does not reload or restart."""
    text = render_unit(source, repo=repo, python=python)
    problems = unit_problems(text, repo=repo, python=python)
    if problems:
        raise InstallerError("refusing to install a broken worker unit: " + "; ".join(problems))
    target_dir = Path(systemd_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    dest = target_dir / f"{unit}.service"
    dest.write_text(text, encoding="utf-8")
    os.chmod(dest, 0o644)
    return dest


def main_pid(unit: str = DEFAULT_UNIT, *, runner=run) -> int:
    out = runner(
        ["systemctl", "show", "-p", "MainPID", "--value", f"{unit}.service"]
    )
    try:
        return int((out.stdout or "").strip() or "0")
    except ValueError:
        return 0


def read_cmdline(pid: int, *, proc_root: Path = Path("/proc")) -> list[str] | None:
    try:
        raw = (Path(proc_root) / str(pid) / "cmdline").read_bytes()
    except OSError:
        return None
    return [part.decode("utf-8", "replace") for part in raw.split(b"\0") if part]


def cmdline_problems(argv: list[str], *, python: str = DEFAULT_PYTHON) -> list[str]:
    """Check one live process command line. Pure."""
    problems: list[str] = []
    if not argv:
        return ["process command line is empty"]
    exe = Path(argv[0]).name
    if not exe.startswith("python"):
        problems.append(f"process is not Python (argv[0]={argv[0]!r})")
    joined = " ".join(argv[1:])
    for token in UNIT_ARGS:
        if token not in argv[1:]:
            problems.append(f"process does not run {joined or '(nothing)'}; expected {' '.join(UNIT_ARGS)}")
            break
    if "rq" in {Path(part).name for part in argv[1:2]}:
        problems.append("process is a bare `rq` CLI, not `python -m app.tasks.worker`")
    if any("scheduler" in part for part in argv):
        problems.append("process runs a scheduler command; the unit must run only the worker")
    return problems


def verify(
    unit: str = DEFAULT_UNIT,
    *,
    python: str = DEFAULT_PYTHON,
    runner=run,
    proc_root: Path = Path("/proc"),
    attempts: int = 30,
    interval: float = 0.5,
    sleeper=time.sleep,
) -> tuple[bool, str]:
    """Prove the RUNNING worker is the intended entrypoint."""
    attempts = max(1, attempts)
    last = f"{unit}.service is not running (MainPID=0)"
    for attempt in range(attempts):
        active = (runner(["systemctl", "is-active", f"{unit}.service"]).stdout or "").strip()
        pid = main_pid(unit, runner=runner)
        if active != "active" or pid <= 0:
            last = f"{unit}.service is {active or 'unknown'} (MainPID={pid})"
        else:
            argv = read_cmdline(pid, proc_root=proc_root)
            if argv is None:
                last = f"{unit}.service (pid {pid}) command line is not readable yet"
            else:
                problems = cmdline_problems(argv, python=python)
                if problems:
                    return False, f"{unit}.service (pid {pid}): " + "; ".join(problems)
                return True, f"{unit}.service is running {' '.join(argv)}"
        if attempt + 1 < attempts:
            sleeper(interval)
    return False, last + ". Check `systemctl status` and `journalctl -u " + unit + " -n 100`."


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Install the single FixHub worker systemd unit for this host, "
            "reload systemd, restart and verify the running entrypoint."
        )
    )
    parser.add_argument("--repo", default=DEFAULT_REPO)
    parser.add_argument("--python", default=DEFAULT_PYTHON)
    parser.add_argument("--unit", default=DEFAULT_UNIT)
    parser.add_argument("--systemd-dir", default=str(DEFAULT_SYSTEMD_DIR))
    parser.add_argument(
        "--no-restart",
        action="store_true",
        help="install + daemon-reload only; the caller restarts the worker",
    )
    args = parser.parse_args(argv)

    if os.name == "posix" and os.geteuid() != 0:
        print(
            "[install-worker] ERROR: must run as root (writes a systemd unit)",
            file=sys.stderr,
        )
        return 1

    try:
        check_paths(args.repo, args.python)
        dest = install(
            repo=args.repo,
            python=args.python,
            unit=args.unit,
            systemd_dir=Path(args.systemd_dir),
        )
        print(f"[install-worker] installed {dest}")
        reloaded = run(["systemctl", "daemon-reload"])
        if reloaded.returncode != 0:
            raise InstallerError(
                "systemctl daemon-reload failed: "
                + (reloaded.stderr or "").strip()[:300]
            )
        if args.no_restart:
            print(
                f"[install-worker] daemon-reload done; restart skipped. "
                f"Run: systemctl restart {args.unit}"
            )
            return 0
        if run(["systemctl", "restart", f"{args.unit}.service"]).returncode != 0:
            raise InstallerError(f"systemctl restart {args.unit}.service failed")
        ok, detail = verify(args.unit, python=args.python)
        if not ok:
            raise InstallerError(detail)
        print(f"[install-worker] OK: {detail}")
        return 0
    except (InstallerError, OSError) as exc:
        print(f"[install-worker] ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
