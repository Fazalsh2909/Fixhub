"""RQ worker entrypoint: python -m app.tasks.worker.

Listens on QUEUE_NAME and runs run_task_job. One worker handles one job at a
time; scale with `docker compose up --scale worker=N` (the DB claim guard keeps
multi-worker execution safe).

Readiness is measured, not assumed:
- this process publishes a heartbeat with the queue it consumes, its state
  (`starting` | `idle` | `busy`), the job it is executing and its last dequeue
  poll. `queue.worker_readiness()` reads those facts, so "a worker is ready"
  means "a process is fetching jobs from this queue", never "a process with a
  matching name exists";
- the heartbeat starts as `starting` and only becomes `idle` on a real
  dequeue, so a worker that crashes during bootstrap is not reported ready;
- `--check` prints the queue identity and backlog without consuming anything.

Dispatch:
- `with_scheduler=True` lets RQ move abandoned started jobs to the failed
  registry, so a dead worker's job never blocks the deterministic job id;
- one recovery pass at boot re-enqueues orphaned QUEUED rows immediately. It
  runs synchronously BEFORE listening: recovery must not depend on a thread
  that could be holding a lock when RQ forks a job child;
- a clean exit code is reserved for a real shutdown request. RQ's loop breaks
  and returns normally after an unhandled exception; returning 0 there leaves
  systemd with a dead queue and an "active" unit, so the process exits 1 and
  supervision restarts it.

Shutdown: RQ stops after the current job on SIGTERM; hung jobs die at
JOB_TIMEOUT_S via on_failure -> FAILED. A SIGKILLed worker's RUNNING task holds
a lease (TASK_LEASE_S); the recovery sweep re-queues it on expiry, and the next
claim reuses the same task branch (never a second branch/PR).
"""

from __future__ import annotations

import logging

logging.basicConfig(level="INFO")
log = logging.getLogger("fixhub.worker")


class WorkerState:
    """What this process is doing, published in its readiness heartbeat."""

    def __init__(self, queue_name: str):
        import threading

        self.queue_name = queue_name
        self._lock = threading.Lock()
        self.started_at = _now()
        self.state = "starting"
        self.last_poll_at: float | None = None
        self.current_job = ""
        self.busy_since: float | None = None
        self.jobs_done = 0

    def poll(self) -> None:
        """About to ask RQ for the next job: this process is consuming."""
        with self._lock:
            self.state = "idle"
            self.current_job = ""
            self.busy_since = None
            self.last_poll_at = _now()

    def busy(self, job_id: str) -> None:
        with self._lock:
            self.state = "busy"
            self.current_job = str(job_id or "")
            self.busy_since = _now()
            self.last_poll_at = _now()

    def done(self) -> None:
        with self._lock:
            self.jobs_done += 1
        self.poll()

    def snapshot(self) -> dict:
        with self._lock:
            now = _now()
            return {
                "queue": self.queue_name,
                "state": self.state,
                "current_job": self.current_job,
                "busy_s": int(now - self.busy_since) if self.busy_since else 0,
                "last_poll_s": (
                    int(now - self.last_poll_at) if self.last_poll_at else None
                ),
                "jobs_done": self.jobs_done,
                "uptime_s": int(now - self.started_at),
            }


def _now() -> float:
    import time

    return time.time()


def _observed(base):
    """Wrap an RQ worker class so its real activity is observable.

    RQ's own registration only proves bootstrap ran. These two hooks prove the
    dequeue loop is running and which job it is executing.
    """

    class _ObservedWorker(base):  # type: ignore[misc, valid-type]
        def dequeue_job_and_maintain_ttl(self, *args, **kwargs):
            state = getattr(self, "_fixhub_state", None)
            if state is not None:
                state.poll()
            return super().dequeue_job_and_maintain_ttl(*args, **kwargs)

        def execute_job(self, *args, **kwargs):
            state = getattr(self, "_fixhub_state", None)
            job = args[0] if args else kwargs.get("job")
            if state is not None:
                state.busy(str(getattr(job, "id", "") or ""))
            try:
                return super().execute_job(*args, **kwargs)
            finally:
                if state is not None:
                    state.done()

    _ObservedWorker.__name__ = f"Observed{base.__name__}"
    _ObservedWorker.__qualname__ = _ObservedWorker.__name__
    return _ObservedWorker


def build_queue(conn):
    """The one queue this worker consumes.

    Built from the same `settings.QUEUE_NAME` the API enqueues with, so the
    producer and the consumer cannot disagree unless their environment does.
    """
    from rq import Queue

    from app.config import settings

    return Queue(settings.QUEUE_NAME, connection=conn)


def _start_heartbeat(identity: str, state: WorkerState):
    """Publish readiness every few seconds until the returned event is set."""
    import threading

    from app.config import settings
    from app.tasks import queue as _queue

    stop = threading.Event()
    try:
        ttl = max(15, int(getattr(settings, "WORKER_HEARTBEAT_TTL_S", 60) or 60))
    except (TypeError, ValueError):
        ttl = 60
    interval = max(5, ttl // 3)

    def _beat() -> None:
        while not stop.wait(interval):
            _queue.record_worker_heartbeat(identity, **state.snapshot())

    _queue.record_worker_heartbeat(identity, **state.snapshot())
    threading.Thread(target=_beat, daemon=True, name="worker-heartbeat").start()
    return stop


def verify_queue(conn, q) -> dict:
    """Prove this process listens where FixHub enqueues. Returns the facts.

    Logs one identity line that names the queue, its Redis key and the Redis
    target, so a deployment can be checked from the journal alone. Raises one
    explicit error when tasks are waiting in the database but no job for them
    exists in this queue namespace (the classic QUEUE_NAME / REDIS_URL
    mismatch).
    """
    from app.config import settings
    from app.tasks import queue as _queue

    facts: dict = {
        "queue": getattr(q, "name", settings.QUEUE_NAME),
        "queue_key": getattr(q, "key", ""),
        "redis": _queue.redis_target(),
        "backlog": None,
        "db_queued": None,
        "job_keys": None,
    }
    try:
        facts["backlog"] = len(q)
    except Exception:
        pass
    try:
        facts["db_queued"] = _queue.db_queued_count()
    except Exception:
        pass
    try:
        facts["job_keys"] = any(
            True for _ in conn.scan_iter(match="rq:job:fixhub-*", count=200)
        )
    except Exception:
        pass
    log.info(
        "fixhub queue identity queue=%s key=%s redis=%s backlog=%s db_queued=%s job_keys=%s",
        facts["queue"],
        facts["queue_key"],
        facts["redis"],
        facts["backlog"],
        facts["db_queued"],
        facts["job_keys"],
    )
    if facts["queue"] != settings.QUEUE_NAME:
        log.error(
            "queue mismatch: this worker consumes %r but the API enqueues to %r",
            facts["queue"],
            settings.QUEUE_NAME,
        )
    elif (
        facts["db_queued"]
        and not facts["backlog"]
        and facts["job_keys"] is False
    ):
        log.error(
            "queue mismatch: %s task(s) are QUEUED but no job exists in %s; "
            "check QUEUE_NAME and REDIS_URL on the API and worker tiers",
            facts["db_queued"],
            facts["queue_key"],
        )
    return facts


def _boot_recovery() -> dict:
    """One reconciliation pass so orphaned work starts without a wait."""
    try:
        from app.tasks import reconciler as _reconciler

        out = _reconciler.recover_on_worker_start()
        if out.get("requeued") or out.get("failed") or out.get("stuck_reported"):
            log.info(
                "worker boot recovery requeued=%s waiting=%s failed=%s stuck=%s "
                "excluded_by_cutoff=%s",
                out.get("requeued"),
                out.get("waiting"),
                out.get("failed"),
                out.get("stuck_reported"),
                out.get("excluded_by_cutoff"),
            )
        elif not out.get("ok", True):
            log.warning("worker boot recovery unavailable: %s", out.get("error"))
        return out
    except Exception as exc:
        log.warning("worker boot recovery failed (non-fatal): %s", exc)
        return {"ok": False, "error": str(exc)[:300]}


def main(argv: list[str] | None = None) -> int:
    import sys

    from redis import Redis

    from app.config import settings
    from app.tasks import queue as _queue

    args = list(sys.argv[1:] if argv is None else argv)
    check_only = "--check" in args

    conn = Redis.from_url(settings.REDIS_URL)
    try:
        conn.ping()
    except Exception as exc:
        log.error("worker cannot reach Redis (%s): %s", _queue.redis_target(), exc)
        return 2
    q = build_queue(conn)
    facts = verify_queue(conn, q)
    if check_only:
        import json

        facts["ok"] = not (
            facts.get("db_queued")
            and not facts.get("backlog")
            and facts.get("job_keys") is False
        )
        print(json.dumps(facts, indent=2, default=str))
        return 0 if facts["ok"] else 1

    # Gate 0: Alembic is authoritative; in prod a failed migration raises
    # MigrationFailed and stops the worker (no create_all continuation).
    # Production never calls create_all/ensure_columns (Alembic only).
    from app.db import migrate as _migrate
    from app.db.database import Base, engine, ensure_columns

    _migrate.upgrade_head()
    if settings.ENV.strip().lower() != "prod":
        Base.metadata.create_all(bind=engine)
        ensure_columns()
    # Gate 0 (P0-2): reap crashed-worker microVMs from the sandbox host's
    # worker process (same host as the jail dirs). The API tier never reaps:
    # only this host's manager may destroy this host's VMs, and only with a
    # provably dead owner (host + pid + stale heartbeat + no live DB lease).
    try:
        from app.sandbox import firecracker as _fc

        cleaned = _fc.destroy_orphans()
        if cleaned:
            log.info("reclaimed %d orphan microVM(s) at worker startup", cleaned)
    except Exception as exc:
        log.warning("orphan microVM sweep failed (non-fatal): %s", exc)

    # Recovery before listening: deterministic, and no thread can be holding a
    # lock (logging, DB) at the moment RQ forks a job child.
    _boot_recovery()

    identity = _queue.worker_identity()
    state = WorkerState(q.name)
    heartbeat = _start_heartbeat(identity, state)
    from rq import SimpleWorker, Worker

    worker_cls = _observed(SimpleWorker if settings.ENV == "dev" else Worker)
    worker = worker_cls([q], connection=conn)
    worker._fixhub_state = state
    log.info(
        "fixhub worker %s listening on queue=%s key=%s redis=%s",
        identity,
        q.name,
        q.key,
        _queue.redis_target(),
    )
    try:
        # Scheduler: requeues expired started jobs instead of leaving a dead
        # worker's job id in the started registry forever. Only one worker in a
        # fleet wins the scheduler lock. A separate `rq scheduler` unit is NOT
        # needed and must not replace this worker's own loop.
        worker.work(with_scheduler=True)
    finally:
        heartbeat.set()
        _queue.clear_worker_heartbeat(identity)
    if getattr(worker, "_stop_requested", False):
        log.info("fixhub worker %s stopped on request", identity)
        return 0
    log.error(
        "fixhub worker %s stopped without a shutdown request; exiting non-zero "
        "so the supervisor restarts it",
        identity,
    )
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
