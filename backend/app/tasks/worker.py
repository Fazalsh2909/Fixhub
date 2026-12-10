"""RQ worker entrypoint: python -m app.tasks.worker.

This is the proven RQ consumption path (baseline `82e06c4`), with the queue
identity and readiness facts added around it:

    conn = Redis.from_url(settings.REDIS_URL); conn.ping()
    with Connection(conn):
        q = Queue(settings.QUEUE_NAME)
        worker = SimpleWorker([q]) if dev else Worker([q])
        worker.work()

Nothing overrides RQ's dequeue or execution methods. The worker class is the
stock `rq.Worker` (or `rq.SimpleWorker` in development), so RQ 1.16.2 runs its
own `dequeue_job_and_maintain_ttl` -> `execute_job` -> `perform_job` loop and
the job calls `run_task_job` -> `service.run_task_inline`.

Around that loop, three things are deliberately non-invasive:

- `verify_queue()` logs one identity line (queue name, Redis key, Redis
  target, backlog) so a deployment can be checked from the journal alone;
- a readiness heartbeat thread publishes what RQ itself reports
  (`worker.get_state()` and `worker.get_current_job_id()`). It reads the
  worker, never calls into it, so it cannot delay or replace a dequeue. RQ
  sets state `idle` at the start of a real dequeue and `busy` while a job
  runs, so "ready" still means "this process is fetching jobs";
- one recovery pass runs BEFORE `worker.work()`, synchronously: orphaned
  QUEUED rows are re-enqueued without waiting for the API reconciler tick.
  No thread is created for recovery, and nothing runs during RQ's fork.

A clean exit is reserved for a real shutdown request. RQ's loop breaks and
returns normally after an unhandled exception, so returning 0 there leaves
systemd with a dead queue behind an "active" unit; the process exits 1 and
supervision restarts it.

Shutdown: RQ stops after the current job on SIGTERM; hung jobs die at
JOB_TIMEOUT_S via on_failure -> FAILED. A SIGKILLed worker's RUNNING task
holds a lease (TASK_LEASE_S); the recovery sweep re-queues it on expiry, and
the next claim reuses the same task branch (never a second branch/PR).

`--check` prints the queue identity and backlog without consuming anything.
"""

from __future__ import annotations

import logging

logging.basicConfig(level="INFO")
log = logging.getLogger("fixhub.worker")


def _now() -> float:
    import time

    return time.time()


class WorkerReadiness:
    """What this process is doing, read from RQ's own worker state.

    RQ publishes `state` (`idle` while it waits for a job, `busy` while it
    runs one) and `current_job`. Reading them keeps the heartbeat honest
    without intercepting RQ's loop: the reported state is the state RQ set.
    Before the loop starts, RQ reports `started`, which is not readiness.
    """

    def __init__(self, queue_name: str):
        self.queue_name = queue_name
        self.worker = None
        self.started_at = _now()

    def attach(self, worker) -> None:
        self.worker = worker

    def snapshot(self) -> dict:
        state = "starting"
        job_id = ""
        jobs_done = 0
        if self.worker is not None:
            try:
                state = _map_state(self.worker.get_state())
            except Exception:
                state = "starting"
            try:
                job_id = str(self.worker.get_current_job_id() or "")
            except Exception:
                job_id = ""
            try:
                jobs_done = int(getattr(self.worker, "successful_job_count", 0) or 0)
            except (TypeError, ValueError):
                jobs_done = 0
        return {
            "queue": self.queue_name,
            "state": state,
            "current_job": job_id,
            "last_poll_s": None,
            "jobs_done": jobs_done,
            "uptime_s": int(_now() - self.started_at),
        }


def _map_state(rq_state) -> str:
    """RQ's state -> the readiness vocabulary. Unknown is never `ready`.

    `WorkerStatus` is a str enum, so `str(...)` is either `idle`/`busy`/... or
    `WorkerStatus.IDLE` depending on the client version; both are handled.
    """
    text = str(rq_state or "").split(".")[-1].strip().lower()
    if text == "busy":
        return "busy"
    if text == "idle":
        return "idle"
    return "starting"


def build_queue(conn=None):
    """The one queue this worker consumes.

    Built from the same `settings.QUEUE_NAME` the API enqueues with, so the
    producer and the consumer cannot disagree unless their environment does.
    """
    from rq import Queue

    from app.config import settings

    if conn is None:
        return Queue(settings.QUEUE_NAME)
    return Queue(settings.QUEUE_NAME, connection=conn)


def _start_heartbeat(identity: str, readiness: WorkerReadiness):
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
            _queue.record_worker_heartbeat(identity, **readiness.snapshot())

    _queue.record_worker_heartbeat(identity, **readiness.snapshot())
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
    from rq import Connection, Queue, SimpleWorker, Worker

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
    with Connection(conn):
        queue = Queue(settings.QUEUE_NAME)
        worker: Worker = SimpleWorker([queue]) if settings.ENV == "dev" else Worker([queue])
        readiness = WorkerReadiness(queue.name)
        readiness.attach(worker)
        heartbeat = _start_heartbeat(identity, readiness)
        log.info(
            "fixhub worker %s listening on queue=%s key=%s redis=%s class=%s",
            identity,
            queue.name,
            queue.key,
            _queue.redis_target(),
            type(worker).__name__,
        )
        try:
            worker.work()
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
