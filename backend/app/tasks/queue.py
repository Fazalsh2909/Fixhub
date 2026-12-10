"""RQ/Redis queue for agent runs. Webhook enqueues; worker executes.

Phase 4: Redis is required infrastructure in production. enqueue_*() returns
{"enqueued": False} when Redis is down and callers must fail clearly — never
silently execute inline. Job IDs are deterministic per task so duplicate
delivery collapses to a single queued job instead of N executions.
Never raises.

Autonomy (queue reliability): a job that sits in a live registry past its own
timeout is NOT live. RQ only moves an abandoned `started` job out of the
registry when a scheduler runs, so a SIGKILLed worker used to leave a zombie
job id that every probe read as "already queued" — the task row was reclaimed
to QUEUED but no worker could ever pick it up again. `job_state()` reports that
case, and both the dedupe path and the reconciler act on it.
"""

from __future__ import annotations

import json
import os
import socket
import time
from typing import Any

from app.config import settings

#: RQ job states that still own an execution slot.
_PENDING_JOB_STATES = frozenset({"queued", "started", "deferred", "scheduled"})

#: One short-lived key per live worker process. The value is JSON describing
#: the queue it consumes and what it is doing; the TTL removes the key when the
#: process dies.
HEARTBEAT_PREFIX = "fixhub:worker:ready:"


def queue_key(name: str | None = None) -> str:
    """Redis key of the queue FixHub uses. Same value on the API and worker."""
    try:
        from rq import Queue as _Queue

        prefix = str(getattr(_Queue, "redis_queue_namespace_prefix", "rq:queue:"))
    except Exception:
        prefix = "rq:queue:"
    return f"{prefix}{name or settings.QUEUE_NAME}"


def redis_target() -> str:
    """Redis host/port/db with any credentials removed."""
    return str(settings.REDIS_URL).split("@")[-1]


def queue_target() -> dict:
    """The identity a producer and a consumer must agree on."""
    return {
        "queue": settings.QUEUE_NAME,
        "queue_key": queue_key(),
        "redis": redis_target(),
    }


def db_queued_count() -> int:
    """How many tasks are waiting in QUEUED right now."""
    return int(_db_queued_counts()[0])


def worker_identity() -> str:
    """Stable-ish worker id for claim attribution (host:pid)."""
    try:
        host = socket.gethostname()
    except Exception:
        host = "worker"
    return f"{host}:{os.getpid()}"


def run_task_job(task_id: int, *, source: str = "", base: str = "main") -> dict:
    """RQ job entrypoint. Must stay importable as app.tasks.queue:run_task_job."""
    from app.tasks import service as _svc

    return _svc.run_task_inline(
        task_id, source=source, base=base, worker_id=worker_identity()
    )


def run_repair_job(task_id: int) -> dict:
    """RQ job entrypoint for CI repair rounds (same task/branch/PR)."""
    from app.tasks import service as _svc

    return _svc.run_task_inline(task_id, repair=True, worker_id=worker_identity())


def is_repair_round(task) -> bool:
    """True when a QUEUED row is a CI repair round, not an initial run.

    `ciwatch` records the attempt number before re-queuing, so the row itself
    says which job kind must be used. Initial CI tasks always have attempt 0.
    """
    try:
        return (
            str(getattr(task, "trigger_type", "") or "") == "ci"
            and int(getattr(task, "ci_attempt_count", 0) or 0) > 0
        )
    except (TypeError, ValueError):
        return False


def job_id_for_task(task) -> str:
    """Deterministic RQ job id for the row's CURRENT run kind.

    Repair rounds use `fixhub-repair-<id>-<attempt>` (ciwatch); everything else
    uses `fixhub-task-<id>`. Reconcilers must probe the same id the enqueue
    path will use, otherwise a live repair job looks like a missing job.
    """
    if is_repair_round(task):
        return f"fixhub-repair-{task.id}-{int(task.ci_attempt_count or 0)}"
    return f"fixhub-task-{task.id}"


def _aware(value):
    """UTC-aware copy of a datetime. SQLite returns naive UTC values."""
    from datetime import timezone

    if value is None:
        return None
    if getattr(value, "tzinfo", None) is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def _registry_for(q, status: str):
    return {
        "started": q.started_job_registry,
        "scheduled": q.scheduled_job_registry,
        "deferred": q.deferred_job_registry,
    }[status]


def job_expired(q, job, status: str) -> bool:
    """True when a registry entry is past its own timeout.

    A `started` job whose worker died keeps its registry score until a
    scheduler cleans it. Nothing requeues the task after that, so this is the
    difference between "waiting for a worker" and "nobody will ever run it".
    """
    if status not in {"started", "scheduled", "deferred"}:
        return False
    try:
        expires = _registry_for(q, status).get_expiration_time(job)
    except Exception:
        # Unknown registry support (fake queue, older client): never claim
        # expiry we cannot prove.
        return False
    expires = _aware(expires)
    if expires is None:
        return False
    from app.db.database import utcnow

    try:
        return expires <= utcnow()
    except (TypeError, ValueError):
        return False


def job_state(q, job_id: str) -> dict[str, Any]:
    """Facts about one job id. Never raises.

    `live` is True when the job will still be executed, False when it is gone
    or abandoned, and None when the state could not be read (callers must not
    act on an unknown state — that is how double execution starts).
    """
    try:
        job = q.fetch_job(job_id)
    except Exception:
        return {"job_id": job_id, "found": None, "status": "unknown", "live": None}
    if job is None:
        return {"job_id": job_id, "found": False, "status": "missing", "live": False}
    getter = getattr(job, "get_status", None)
    if getter is None:
        # Legacy/fake job object: preserve the historical duplicate contract.
        return {
            "job_id": job_id,
            "found": True,
            "status": "unknown",
            "live": True,
            "legacy": True,
        }
    try:
        status = str(getter(refresh=True) or "").lower()
    except Exception:
        return {"job_id": job_id, "found": True, "status": "unknown", "live": None}
    expired = job_expired(q, job, status)
    return {
        "job_id": job_id,
        "found": True,
        "status": status,
        "expired": expired,
        "live": (status in _PENDING_JOB_STATES) and not expired,
    }


def _drop_job(q, job_id: str) -> bool:
    """Delete a job id so the canonical id can be enqueued again."""
    try:
        job = q.fetch_job(job_id)
        if job is None:
            return True
        job.delete()
        return True
    except Exception:
        return False


def enqueue_for_task(task_id: int) -> dict[str, Any]:
    """Enqueue the correct job kind for an existing task row. Never raises."""
    from app.db.database import SessionLocal as _SessionLocal
    from app.db.models import Task as _Task

    db = _SessionLocal()
    try:
        task = db.query(_Task).filter(_Task.id == task_id).first()
        if task is None:
            return {"enqueued": False, "error": "task not found"}
        if is_repair_round(task):
            return enqueue_repair(task_id)
        return enqueue_task(task_id)
    finally:
        db.close()


def _concurrency_blocked(db, task) -> str:
    """Phase 4: global / per-user / per-repo running-task caps (0 = unlimited).

    Returns a reason string when the task must NOT be enqueued right now.
    """
    from app.db.models import Task as _Task

    # QUEUED is backlog, not execution: counting it here let a stalled queue
    # block every future enqueue (the exact "nothing ever starts" deadlock).
    live = ["RUNNING", "AWAITING_CI"]
    if settings.MAX_RUNNING_TASKS_GLOBAL > 0:
        n = db.query(_Task).filter(_Task.status.in_(live)).count()
        if n >= settings.MAX_RUNNING_TASKS_GLOBAL:
            return "global concurrency limit reached"
    if task.owner_id is not None and settings.MAX_RUNNING_PER_USER > 0:
        n = (
            db.query(_Task)
            .filter(_Task.owner_id == task.owner_id, _Task.status.in_(live))
            .count()
        )
        if n >= settings.MAX_RUNNING_PER_USER:
            return "per-user concurrency limit reached"
    if settings.MAX_RUNNING_PER_REPO > 0:
        n = (
            db.query(_Task)
            .filter(_Task.repository == task.repository, _Task.status.in_(live))
            .count()
        )
        if n >= settings.MAX_RUNNING_PER_REPO:
            return "per-repository concurrency limit reached"
    return ""


def _usage_blocked(db, task) -> str:
    """Final hardening: daily per-user execution bound (DB-backed, so every
    API replica enforces the same budget). Repair rounds re-run the SAME task
    and never consume daily budget."""
    if task.owner_id is None:
        return ""
    try:
        daily_max = int(settings.MAX_TASKS_PER_USER_PER_DAY or 0)
    except (TypeError, ValueError):
        return ""
    if daily_max <= 0:
        return ""
    from app.db.database import utcnow
    from app.db.models import Task as _Task

    now = utcnow()
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    n = (
        db.query(_Task)
        .filter(_Task.owner_id == task.owner_id, _Task.created_at >= day_start)
        .count()
    )
    if n > daily_max:
        return f"daily task limit reached ({daily_max}/day)"
    return ""


def _enqueue_deduped(q, fn, task_id: int, job_id: str, **kwargs) -> dict[str, Any]:
    """Enqueue with a deterministic job id. A repeat delivery of the same
    task collapses to the already-queued job instead of a second execution.
    The DB claim remains the final arbiter against true races.

    Only a job that will really be executed counts as a duplicate:
    - a FINISHED/FAILED/CANCELED leftover is deleted and the id reused (it
      made an explicit retry silently do nothing);
    - a `started`/`scheduled`/`deferred` entry past its own timeout is an
      abandoned job (dead worker, no scheduler), so it is deleted too;
    - an unreadable state fails clear instead of guessing.
    """
    state = job_state(q, job_id)
    if state.get("legacy"):
        return {"enqueued": True, "job_id": job_id, "duplicate": True}
    if state.get("live") is True:
        return {"enqueued": True, "job_id": job_id, "duplicate": True}
    if state.get("live") is None:
        return {
            "enqueued": False,
            "error": "queue job state unavailable; retry",
            "job_id": job_id,
        }
    if state.get("found") and not _drop_job(q, job_id):
        return {
            "enqueued": False,
            "error": "stale queue job could not be replaced; retry",
            "job_id": job_id,
        }
    try:
        job = q.enqueue(fn, task_id, job_id=job_id, **kwargs)
        return {"enqueued": True, "job_id": job.id}
    except Exception as exc:
        # Lost a concurrent enqueue race: report the winner as duplicate.
        try:
            winner = q.fetch_job(job_id)
        except Exception:
            winner = None
        if winner is not None:
            return {"enqueued": True, "job_id": job_id, "duplicate": True}
        return {"enqueued": False, "error": str(exc)[:300]}


def _cutoff_excluded(task) -> bool:
    """True when the clean-start cutoff forbids automatic dispatch."""
    try:
        from app.tasks import cutoff as _cutoff

        return _cutoff.excludes(task)
    except Exception:
        return False


def _excluded_result() -> dict[str, Any]:
    return {
        "enqueued": False,
        "excluded": True,
        "error": "task is before the clean-start cutoff",
    }


def enqueue_repair(task_id: int) -> dict[str, Any]:
    """Enqueue one CI repair round. Returns {enqueued, job_id?, error?}. Never raises."""
    q = get_queue()
    if q is None:
        return {"enqueued": False, "error": "redis unavailable (worker not running?)"}
    from app.db.database import SessionLocal as _SessionLocal
    from app.db.models import Task as _Task

    db = _SessionLocal()
    try:
        task = db.query(_Task).filter(_Task.id == task_id).first()
        attempt = task.ci_attempt_count if task else 0
        if _cutoff_excluded(task):
            return _excluded_result()
    finally:
        db.close()
    return _enqueue_deduped(
        q,
        run_repair_job,
        task_id,
        f"fixhub-repair-{task_id}-{attempt}",
        job_timeout=settings.JOB_TIMEOUT_S,
        result_ttl=86400,
        failure_ttl=86400,
        on_failure=job_failed,
    )


def job_failed(job, exc=None, *args, **kwargs) -> None:
    """RQ on_failure handler: never leave a task stuck RUNNING. Never raises.

    RQ >= 1.x invokes on_failure(job, connection, exc_type, exc_value,
    traceback) — five positionals. Older callers/tests may pass (job, exc).
    Both conventions are accepted; the real error is extracted defensively.
    """
    try:
        task_id = (job.args or [None])[0]
        if not isinstance(task_id, int):
            return
        err = kwargs.get("value", exc)
        if err is None:
            for candidate in (exc, *args):
                if isinstance(candidate, BaseException):
                    err = candidate
                    break
        if err is None and args:
            err = args[-1]
        from datetime import datetime, timezone

        from app.db.database import SessionLocal
        from app.db.models import Task, TaskEvent

        import json as _json

        db = SessionLocal()
        try:
            task = db.query(Task).filter(Task.id == task_id).first()
            if not task or task.status != "RUNNING":
                return
            if int(getattr(task, "cancel_requested", 0) or 0):
                # A user stop forced this job down. The stop endpoint owns the
                # CANCELLED state and event; a crash record would mislabel a
                # deliberate stop as a failure. Preserves the stop history.
                return
            task.status = "FAILED"
            task.error = f"worker job crashed: {err}"[:1000]
            task.updated_at = datetime.now(timezone.utc)
            # Terminal state must free the active dedupe identity, exactly like
            # every other FAILED transition (see service._release_active_keys).
            try:
                from app.tasks.service import _release_active_keys

                _release_active_keys(task)
            except Exception:
                task.dedupe_key = None
                task.active_issue_key = None
            db.add(
                TaskEvent(
                    task_id=task_id,
                    type="FAILED",
                    data_json=_json.dumps({"reason": "job_crash"})[:4000],
                )
            )
            db.commit()
        finally:
            db.close()
    except Exception:
        pass


def _redis_connection():
    try:
        import redis as _redis
    except ImportError:
        return None
    try:
        conn = _redis.Redis.from_url(settings.REDIS_URL, socket_timeout=5)
        conn.ping()
        return conn
    except Exception:
        return None


# --- Stop support ----------------------------------------------------------
#
# The Stop endpoint acts only on the deterministic job ids of ONE task. It
# never flushes Redis and never touches jobs of other tasks or repositories.

#: Job kinds that can still sit in Redis for one task: initial + repair ids.
def stop_job_ids(task) -> list[str]:
    """Every deterministic job id that can belong to this one task.

    The recorded `queue_job_id` is included because it is the id the worker
    actually claimed with; the deterministic ids cover jobs that are queued,
    deferred, scheduled or waiting for a repair round.
    """
    ids: list[str] = []
    recorded = str(getattr(task, "queue_job_id", "") or "").strip()
    if recorded:
        ids.append(recorded)
    ids.append(f"fixhub-task-{int(task.id)}")
    attempt = int(getattr(task, "ci_attempt_count", 0) or 0)
    ids.append(f"fixhub-repair-{int(task.id)}-{attempt}")
    return list(dict.fromkeys(ids))


def cancel_pending_jobs(q, job_ids) -> dict:
    """Cancel every queued/deferred/scheduled job in `job_ids`. Never raises.

    A started job is reported, not cancelled here: `Job.cancel()` on a started
    job would only mark it while the worker keeps running it. The caller stops
    a started job through the worker stop command instead.
    """
    out = {"checked": 0, "cancelled": 0, "started": [], "missing": 0, "unknown": 0}
    for job_id in dict.fromkeys(job_ids):
        out["checked"] += 1
        state = job_state(q, job_id)
        status = str(state.get("status") or "").lower()
        if status == "started" and state.get("found"):
            if job_id not in out["started"]:
                out["started"].append(job_id)
            continue
        if state.get("live") is None:
            out["unknown"] += 1
            continue
        if not state.get("found") or status in {"finished", "failed", "canceled"}:
            out["missing"] += 1
            continue
        # queued / deferred / scheduled: remove it from every registry so it
        # can never start later.
        try:
            job = q.fetch_job(job_id)
            if job is None:
                out["missing"] += 1
                continue
            cancel = getattr(job, "cancel", None)
            if callable(cancel):
                cancel()
            else:
                job.delete()
            out["cancelled"] += 1
        except Exception:
            # Already canceled (concurrent stop) or a fake queue without the
            # method: try a plain delete, and count it once.
            try:
                if _drop_job(q, job_id):
                    out["cancelled"] += 1
                else:
                    out["unknown"] += 1
            except Exception:
                out["unknown"] += 1
    return out


def request_stop_started_job(q, job_id: str) -> bool:
    """Ask the worker running `job_id` to stop it now. Never raises.

    Uses RQ's own stop-job command (rq.command.send_stop_job_command): the
    worker marks the job as intentionally stopped and kills its work horse,
    so the job ends in the failed registry with "Job stopped by user" instead
    of a crash, and no retry runs. Returns False when the job is not started
    or has no worker.
    """
    try:
        from rq.command import send_stop_job_command

        conn = getattr(q, "connection", None)
        if conn is None:
            return False
        send_stop_job_command(conn, job_id)
        return True
    except Exception:
        return False


def get_queue():
    """Return an RQ Queue or None when Redis is unavailable (dev/test fallback)."""
    try:
        from rq import Queue as _Queue
    except ImportError:
        return None
    conn = _redis_connection()
    if conn is None:
        return None
    try:
        return _Queue(settings.QUEUE_NAME, connection=conn)
    except Exception:
        return None


def enqueue_task(
    task_id: int, *, source: str = "", base: str = "main"
) -> dict[str, Any]:
    """Enqueue one agent run. Returns {enqueued, job_id? , error?}. Never raises.

    Phase 4: concurrency caps are enforced here (fail-clear 429-style), and the
    job id is deterministic per task so repeat delivery collapses.
    Caps are checked before Redis is touched (no queue contact when limited).
    """
    from app.db.database import SessionLocal as _SessionLocal
    from app.db.models import Task as _Task

    db = _SessionLocal()
    try:
        task = db.query(_Task).filter(_Task.id == task_id).first()
        if task is None:
            return {"enqueued": False, "error": "task not found"}
        if _cutoff_excluded(task):
            return _excluded_result()
        blocked = _concurrency_blocked(db, task)
        if blocked:
            return {"enqueued": False, "error": blocked, "limited": True}
        usage_hit = _usage_blocked(db, task)
        if usage_hit:
            return {"enqueued": False, "error": usage_hit, "limited": True}
    finally:
        db.close()
    q = get_queue()
    if q is None:
        return {"enqueued": False, "error": "redis unavailable (worker not running?)"}
    return _enqueue_deduped(
        q,
        run_task_job,
        task_id,
        f"fixhub-task-{task_id}",
        source=source,
        base=base,
        job_timeout=settings.JOB_TIMEOUT_S,
        result_ttl=86400,
        failure_ttl=86400,
        on_failure=job_failed,
    )


def worker_ready_key(identity: str) -> str:
    return f"{HEARTBEAT_PREFIX}{identity}"


def record_worker_heartbeat(identity: str, **facts) -> bool:
    """Publish this worker's real state and queue. The TTL removes it on death.

    A bare timestamp cannot tell "listening on fixhub" from "listening on
    default" or "crashed during bootstrap", so the payload names the queue and
    the state (`starting` | `idle` | `busy`). Old plain-timestamp values are
    still accepted as legacy (that code always used QUEUE_NAME).
    """
    conn = _redis_connection()
    if conn is None:
        return False
    payload = {
        "queue": str(facts.get("queue") or settings.QUEUE_NAME),
        "state": str(facts.get("state") or "idle"),
        "current_job": str(facts.get("current_job") or "")[:200],
        "busy_s": int(facts.get("busy_s") or 0),
        "last_poll_s": facts.get("last_poll_s"),
        "jobs_done": int(facts.get("jobs_done") or 0),
        "uptime_s": int(facts.get("uptime_s") or 0),
        "at": int(time.time()),
    }
    try:
        ttl = max(15, int(getattr(settings, "WORKER_HEARTBEAT_TTL_S", 60) or 60))
        conn.set(worker_ready_key(identity), json.dumps(payload), ex=ttl)
        return True
    except Exception:
        return False


def clear_worker_heartbeat(identity: str) -> None:
    conn = _redis_connection()
    if conn is None:
        return
    try:
        conn.delete(worker_ready_key(identity))
    except Exception:
        pass


def _worker_facts(raw) -> dict:
    """Decode one heartbeat value. Unknown/legacy values are not guesses."""
    base = {
        "queue": "",
        "state": "legacy",
        "current_job": "",
        "busy_s": 0,
        "last_poll_s": None,
        "jobs_done": 0,
        "uptime_s": 0,
    }
    if not raw:
        return base
    try:
        if isinstance(raw, (bytes, bytearray)):
            raw = raw.decode("utf-8", "replace")
        data = json.loads(raw)
    except Exception:
        return base
    if not isinstance(data, dict):
        return base
    for key in base:
        if key in data:
            base[key] = data[key]
    base["state"] = str(base["state"] or "legacy")
    base["queue"] = str(base["queue"] or "")
    return base


def _worker_ready(facts: dict, queue_name: str) -> bool:
    """A worker counts only when it is consuming THIS queue.

    `busy` is ready (it is executing a job from the queue), `busy_s` tells a
    hung job apart. `starting` means the process has not entered the dequeue
    loop yet, so it is not ready.
    """
    if str(facts.get("state")) not in {"idle", "busy", "legacy"}:
        return False
    claimed_queue = str(facts.get("queue") or "")
    return not claimed_queue or claimed_queue == queue_name


def worker_readiness(queue_name: str | None = None) -> dict[str, Any]:
    """Which worker processes are really alive AND consuming this queue.

    Measured from heartbeats only: a registered-but-dead RQ worker (SIGKILL,
    container replaced) must not read as available, and neither must a live
    process that listens on a different queue. `known` is False when Redis
    cannot be read, so callers show "unknown" instead of "none".
    """
    conn = _redis_connection()
    if conn is None:
        return {"known": False, "ready": None, "error": "redis unavailable"}
    try:
        target = queue_name if queue_name is not None else settings.QUEUE_NAME
        details: list[dict] = []
        for key in conn.scan_iter(match=f"{HEARTBEAT_PREFIX}*", count=100):
            identity = str(key).split(HEARTBEAT_PREFIX, 1)[-1]
            try:
                raw = conn.get(key)
            except Exception:
                raw = None
            facts = _worker_facts(raw)
            facts["id"] = identity
            facts["ready"] = _worker_ready(facts, target)
            details.append(facts)
        # Per-state counts describe THIS queue: a worker listening elsewhere
        # is reported only as `other_queue`, never as idle capacity here.
        mine = [
            d for d in details if not d["queue"] or d["queue"] == target
        ]
        return {
            "known": True,
            "ready": sum(1 for d in details if d["ready"]),
            "idle": sum(1 for d in mine if d["state"] == "idle"),
            "busy": sum(1 for d in mine if d["state"] == "busy"),
            "starting": sum(1 for d in mine if d["state"] == "starting"),
            "other_queue": len(details) - len(mine),
            "legacy": sum(1 for d in mine if d["state"] == "legacy"),
            "worker_details": details[:20],
        }
    except Exception as exc:
        return {"known": False, "ready": None, "error": str(exc)[:200]}


def queue_health() -> dict[str, Any]:
    """Health for GET /api/queue/health. Never raises.

    `workers` is the number of RQ-registered workers attached to this queue
    (-1 = introspection failed). `workers_ready` is the number of processes
    publishing a fresh readiness heartbeat: that is the count that decides
    whether a queued job can actually start. `db_queued` is the number of tasks
    waiting in QUEUED; `db_queued_stale` those whose current queue wait is
    longer than the reconciler grace window.
    """
    q = get_queue()
    if q is None:
        return {
            "ok": False,
            "error": "redis unavailable",
            "queue": settings.QUEUE_NAME,
            "queue_key": queue_key(),
            "workers_ready": None,
            "workers_registered": None,
        }
    try:
        workers = -1
        try:
            from rq import Worker

            workers = int(Worker.count(queue=q))
        except Exception:
            workers = -1
        # Defaults to settings.QUEUE_NAME: readiness is about THIS queue.
        readiness = worker_readiness()
        ready = readiness.get("ready") if readiness.get("known") else None
        db_queued, stale = _db_queued_counts()
        from app.tasks import cutoff as _cutoff

        cut = _cutoff.get_cutoff()
        return {
            "ok": True,
            "queue": settings.QUEUE_NAME,
            "queue_key": queue_key(),
            "count": len(q),
            "workers": workers,
            "workers_registered": workers if workers >= 0 else None,
            "workers_ready": ready,
            "workers_idle": readiness.get("idle"),
            "workers_busy": readiness.get("busy"),
            "workers_starting": readiness.get("starting"),
            "workers_other_queue": readiness.get("other_queue"),
            "workers_legacy": readiness.get("legacy"),
            "workers_stale": (
                max(0, workers - int(ready))
                if ready is not None and workers >= 0
                else None
            ),
            "worker_heartbeat": bool(readiness.get("known")),
            "worker_details": readiness.get("worker_details") or [],
            "db_queued": db_queued,
            "db_queued_stale": stale,
            "cutoff_at": cut.isoformat() if cut else "",
            "redis_url": redis_target(),
        }
    except Exception as exc:
        return {"ok": False, "error": str(exc)[:300], "queue": settings.QUEUE_NAME}


def _db_queued_counts(stale_after_s: int = 60) -> tuple[int, int]:
    """(QUEUED tasks, QUEUED whose CURRENT wait exceeds the grace window)."""
    try:
        from datetime import timedelta

        from sqlalchemy import func

        from app.db.database import SessionLocal, utcnow
        from app.db.models import Task

        s = SessionLocal()
        try:
            waiting = func.coalesce(Task.queued_at, Task.created_at)
            total = s.query(Task).filter(Task.status == "QUEUED").count()
            cutoff = utcnow() - timedelta(seconds=stale_after_s)
            stale = (
                s.query(Task)
                .filter(Task.status == "QUEUED", waiting < cutoff)
                .count()
            )
            return int(total), int(stale)
        finally:
            s.close()
    except Exception:
        return 0, 0
