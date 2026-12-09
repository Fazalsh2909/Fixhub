"""RQ worker entrypoint: python -m app.tasks.worker.

Listens on QUEUE_NAME and runs run_task_job. One worker handles one job at a
time; scale with `docker compose up --scale worker=N` (Phase 4: the DB claim
guard keeps multi-worker execution safe).

Shutdown: RQ stops after the current job on SIGTERM; hung jobs die at
JOB_TIMEOUT_S via on_failure -> FAILED. A SIGKILLed worker's RUNNING task
holds a lease (TASK_LEASE_S); the recovery sweep re-queues it on expiry, and
the next claim reuses the same task branch (never a second branch/PR).

Autonomy:
- a readiness heartbeat key (TTL WORKER_HEARTBEAT_TTL_S) makes "a worker is
  available" measurable instead of inferred from a stale registry entry;
- `with_scheduler=True` lets RQ move abandoned started jobs to the failed
  registry, so a dead worker's job never blocks the deterministic job id;
- one recovery pass at boot re-enqueues orphaned QUEUED rows immediately.
"""

from __future__ import annotations

import logging

logging.basicConfig(level="INFO")
log = logging.getLogger("fixhub.worker")


def _start_heartbeat(identity: str):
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
            _queue.record_worker_heartbeat(identity)

    _queue.record_worker_heartbeat(identity)
    threading.Thread(target=_beat, daemon=True, name="worker-heartbeat").start()
    return stop


def _boot_recovery() -> None:
    """One reconciliation pass so orphaned work starts without a wait."""
    try:
        from app.tasks import reconciler as _reconciler

        out = _reconciler.recover_on_worker_start()
        if out.get("requeued") or out.get("failed") or out.get("stuck_reported"):
            log.info(
                "worker boot recovery requeued=%s waiting=%s failed=%s stuck=%s",
                out.get("requeued"),
                out.get("waiting"),
                out.get("failed"),
                out.get("stuck_reported"),
            )
        elif not out.get("ok", True):
            log.warning("worker boot recovery unavailable: %s", out.get("error"))
    except Exception as exc:
        log.warning("worker boot recovery failed (non-fatal): %s", exc)


def main() -> None:
    from redis import Redis
    from rq import Connection, Queue, SimpleWorker, Worker

    from app.config import settings
    from app.tasks import queue as _queue

    conn = Redis.from_url(settings.REDIS_URL)
    conn.ping()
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
    identity = _queue.worker_identity()
    heartbeat = _start_heartbeat(identity)
    try:
        with Connection(conn):
            q = Queue(settings.QUEUE_NAME)
            log.info(
                "fixhub worker %s listening on queue=%s redis=%s",
                identity,
                q.name,
                settings.REDIS_URL.split("@")[-1],
            )
            import threading

            threading.Thread(
                target=_boot_recovery, daemon=True, name="worker-boot-recovery"
            ).start()
            worker: Worker = SimpleWorker([q]) if settings.ENV == "dev" else Worker([q])
            # Scheduler: requeues expired started jobs instead of leaving a dead
            # worker's job id in the started registry forever. Only one worker
            # in a fleet wins the scheduler lock.
            worker.work(with_scheduler=True)
    finally:
        heartbeat.set()
        _queue.clear_worker_heartbeat(identity)


if __name__ == "__main__":
    main()
