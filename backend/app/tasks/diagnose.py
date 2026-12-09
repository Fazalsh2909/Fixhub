"""Read-only evidence for one task's automatic execution path.

Answers, without writing anything: was the task created and enqueued, does its
RQ job exist, is that job live or abandoned, did a worker claim it, did the
reconciler retry it, and which webhook delivery produced it.

Safe by design: IDs, states, timestamps and recorded reasons only. No tokens,
no webhook secrets, no Redis URL, no prompts, no reasoning, no file contents.

Run it on a hosted instance (read-only):
    docker compose exec api python -m app.tasks.diagnose 82

The same data is served to the task owner at
GET /api/tasks/{task_id}/queue-diagnostics (ownership enforced).
"""

from __future__ import annotations


def _verdict(
    task, job: dict, health: dict, *, excluded: bool = False, cutoff: str = ""
) -> str:
    """Plain explanation of the row's own recorded state. Never guesses."""
    status = str(getattr(task, "status", "") or "").upper()
    if status == "RUNNING":
        return "a worker claimed this task; the run is in progress"
    if status == "QUEUED":
        if excluded:
            return (
                "excluded: created before the clean-start cutoff "
                f"({cutoff or 'unset'}); it stays visible and will not run automatically"
            )
        if not health.get("ok"):
            return "stuck: Redis is unreachable, so no job can be queued or consumed"
        if job.get("live") is True:
            ready = health.get("workers_ready")
            registered = health.get("workers_registered")
            other = health.get("workers_other_queue")
            busy = health.get("workers_busy")
            idle = health.get("workers_idle")
            if ready == 0:
                if registered == 0 and other:
                    return (
                        "stuck: a worker process is alive but listens on another "
                        "queue; check QUEUE_NAME and REDIS_URL on both tiers "
                        f"(the API uses {health.get('queue')})"
                    )
                if registered == 0:
                    return (
                        "stuck: the job is queued but no worker is registered for "
                        f"queue {health.get('queue')}"
                    )
                if health.get("workers_starting"):
                    return (
                        "stuck: a worker started but has not entered the job loop "
                        "yet; check its log for a bootstrap error"
                    )
                return "stuck: the job is queued but no worker is reporting ready"
            if ready is None:
                return "waiting: the job is queued; worker readiness is unknown"
            if busy and not idle:
                return (
                    "waiting: the ready worker is executing another job; this task "
                    "starts when that run finishes"
                )
            return "waiting: the job is queued and a ready worker exists"
        if job.get("expired"):
            return (
                "stuck: a worker abandoned this job and its timeout passed; "
                "the reconciler deletes it and re-enqueues"
            )
        return "recoverable: no live job exists; the reconciler re-enqueues it"
    return f"terminal: {status or 'unknown'}"


def collect(task_id: int) -> dict:
    """Read-only diagnosis for one task. Never raises."""
    from app.db.database import SessionLocal
    from app.db.models import Task, TaskEvent

    db = SessionLocal()
    try:
        task = db.query(Task).filter(Task.id == task_id).first()
        if task is None:
            return {"ok": False, "task_id": task_id, "error": "task not found"}
        from app.tasks import cutoff as _cutoff
        from app.tasks import lifecycle as _lifecycle
        from app.tasks import queue as _queue

        cut = _cutoff.get_cutoff(db=db)
        cutoff_text = cut.isoformat() if cut else ""
        excluded = _cutoff.excludes(task, cut)
        job_id = _queue.job_id_for_task(task)
        q = _queue.get_queue()
        if q is None:
            job: dict = {
                "job_id": job_id,
                "found": None,
                "status": "unknown",
                "live": None,
                "error": "redis unavailable",
            }
            health: dict = {"ok": False, "error": "redis unavailable"}
        else:
            job = dict(_queue.job_state(q, job_id))
            try:
                job["queue_position"] = q.get_job_position(job_id)
            except Exception:
                job["queue_position"] = None
            health = _queue.queue_health()
        deliveries: list[dict] = []
        try:
            from app.db.models import WebhookDelivery

            rows = (
                db.query(WebhookDelivery)
                .filter(WebhookDelivery.task_id == task_id)
                .order_by(WebhookDelivery.id.desc())
                .limit(5)
                .all()
            )
            deliveries = [
                {
                    "delivery_id": r.delivery_id,
                    "event": r.event_type,
                    "action": getattr(r, "event_action", ""),
                    "state": r.state,
                    "outcome": getattr(r, "outcome", ""),
                    "reason": getattr(r, "reason", ""),
                    "enqueued": int(getattr(r, "enqueued", 0) or 0),
                    "queue_error": getattr(r, "queue_error", ""),
                    "received_at": str(r.received_at or ""),
                    "processed_at": str(r.processed_at or ""),
                }
                for r in rows
            ]
        except Exception:
            deliveries = []
        events = [
            {"type": e.type, "at": str(e.created_at), "data": (e.data_json or "")[:500]}
            for e in (
                db.query(TaskEvent)
                .filter(TaskEvent.task_id == task_id)
                .order_by(TaskEvent.id.desc())
                .limit(30)
                .all()
            )
        ]
        return {
            "ok": True,
            "task": {
                "id": task.id,
                "status": task.status,
                "trigger_type": task.trigger_type,
                "repository": task.repository,
                "owner_id": task.owner_id,
                "run_origin": task.run_origin,
                "ci_run_id": task.ci_run_id,
                "ci_sha": task.ci_sha,
                "ci_attempt_count": int(task.ci_attempt_count or 0),
                "queue_job_id": task.queue_job_id,
                "queued_at": str(task.queued_at or ""),
                "queue_wait_s": _lifecycle.wait_s(task),
                "queue_attempt_at": str(task.queue_attempt_at or ""),
                "queue_attempts": int(task.queue_attempts or 0),
                "queue_stuck": _lifecycle.stuck(task),
                "claimed_at": str(task.claimed_at or ""),
                "lease_expires_at": str(task.lease_expires_at or ""),
                "cancel_requested": int(task.cancel_requested or 0),
                "error": task.error or "",
                "created_at": str(task.created_at or ""),
                "updated_at": str(task.updated_at or ""),
            },
            "job": job,
            "queue": {
                key: health.get(key)
                for key in (
                    "ok",
                    "count",
                    "workers",
                    "workers_registered",
                    "workers_ready",
                    "workers_stale",
                    "worker_heartbeat",
                    "db_queued",
                    "db_queued_stale",
                    "queue_key",
                    "error",
                )
            },
            # Worker facts: a process is "ready" only when its heartbeat says
            # it consumes THIS queue and is idle or executing a job.
            "worker": {
                "queue": health.get("queue"),
                "queue_key": health.get("queue_key"),
                "registered": health.get("workers_registered"),
                "ready": health.get("workers_ready"),
                "idle": health.get("workers_idle"),
                "busy": health.get("workers_busy"),
                "starting": health.get("workers_starting"),
                "other_queue": health.get("workers_other_queue"),
                "details": health.get("worker_details") or [],
            },
            "cutoff": {"cutoff_at": cutoff_text, "excluded": excluded},
            "webhook": deliveries,
            "events": events,
            "verdict": _verdict(
                task, job, health, excluded=excluded, cutoff=cutoff_text
            ),
        }
    except Exception as exc:
        return {"ok": False, "task_id": task_id, "error": str(exc)[:300]}
    finally:
        db.close()


def queue_report() -> dict:
    """Queue-level facts: backlog, workers, dispatch failures, stale jobs, cutoff.

    Read-only. Answers "is a worker really consuming this queue?" without
    trusting a process list or a bare RQ registration key.
    """
    from datetime import datetime, timezone

    from sqlalchemy import func

    from app.db.database import SessionLocal, utcnow
    from app.db.models import Task
    from app.tasks import cutoff as _cutoff
    from app.tasks import queue as _queue

    health = _queue.queue_health()
    out: dict = {
        "ok": bool(health.get("ok")),
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "expected": _queue.queue_target(),
        "queue": {
            key: health.get(key)
            for key in (
                "ok",
                "queue",
                "queue_key",
                "count",
                "workers",
                "workers_registered",
                "workers_ready",
                "workers_idle",
                "workers_busy",
                "workers_starting",
                "workers_other_queue",
                "workers_legacy",
                "db_queued",
                "db_queued_stale",
                "cutoff_at",
                "error",
            )
        },
        "workers": health.get("worker_details") or [],
        "stale_jobs": [],
        "dispatch_failures": [],
    }
    q = _queue.get_queue()
    if q is not None:
        try:
            for job_id in list(q.started_job_registry.get_job_ids(0, 20)):
                state = _queue.job_state(q, job_id)
                if state.get("expired"):
                    out["stale_jobs"].append(
                        {"job_id": job_id, "status": state.get("status")}
                    )
        except Exception:
            pass
    db = SessionLocal()
    try:
        try:
            _fill_db_report(db, out, Task, func, _cutoff, utcnow)
        except Exception as exc:
            # A diagnostic must report a broken database, never crash on it.
            out["db_error"] = str(exc)[:300]
    finally:
        db.close()
    out["verdict"] = _queue_verdict(out)
    return out


def _fill_db_report(db, out: dict, Task, func, _cutoff, utcnow) -> None:
    """Database half of the queue report (separate so it can fail clearly)."""
    cut = _cutoff.get_cutoff(db=db)
    waiting_since = func.coalesce(Task.queued_at, Task.created_at)
    out["dispatch"] = {
        "queued": db.query(Task).filter(Task.status == "QUEUED").count(),
        "running": db.query(Task).filter(Task.status == "RUNNING").count(),
        "unclaimed": db.query(Task)
        .filter(Task.status == "QUEUED", Task.claimed_at.is_(None))
        .count(),
        "queue_stuck": db.query(Task)
        .filter(Task.status == "QUEUED", Task.queue_stuck_at.isnot(None))
        .count(),
    }
    out["dispatch_failures"] = [
        {
            "task_id": t.id,
            "error": (t.error or "")[:200],
            "created_at": str(t.created_at),
        }
        for t in (
            db.query(Task)
            .filter(Task.status == "QUEUED", Task.error.like("not started:%"))
            .order_by(Task.id.desc())
            .limit(20)
            .all()
        )
    ]
    oldest = (
        db.query(Task)
        .filter(Task.status == "QUEUED")
        .order_by(waiting_since.asc())
        .first()
    )
    out["dispatch"]["oldest_wait_s"] = (
        max(
            0,
            int((utcnow() - (oldest.queued_at or oldest.created_at)).total_seconds()),
        )
        if oldest is not None
        else None
    )
    excluded = 0
    if cut is not None:
        excluded = (
            db.query(Task)
            .filter(
                Task.status == "QUEUED",
                ~(Task.created_at >= cut),
                ~(waiting_since >= cut),
            )
            .count()
        )
    out["cutoff"] = {
        "cutoff_at": cut.isoformat() if cut else "",
        "excluded_queued": excluded,
    }


def _queue_verdict(report: dict) -> str:
    queue = report.get("queue") or {}
    if not queue.get("ok"):
        return "stuck: Redis is unreachable"
    ready = queue.get("workers_ready")
    registered = queue.get("workers_registered")
    if ready == 0:
        if not registered and queue.get("workers_other_queue"):
            return (
                "stuck: a worker process is alive but listens on another queue; "
                "check QUEUE_NAME and REDIS_URL on both tiers"
            )
        if not registered:
            return "stuck: no worker is registered for this queue"
        if queue.get("workers_starting"):
            return "stuck: a worker is registered but has not entered the job loop"
        return "stuck: workers are registered but none reports ready"
    if queue.get("workers_busy") and not queue.get("workers_idle"):
        return "busy: the ready worker is executing a job; new tasks wait for it"
    return "healthy: a worker is consuming this queue"


def main(argv: list[str] | None = None) -> int:
    import json
    import sys

    args = list(sys.argv[1:] if argv is None else argv)
    if "--queue" in args:
        print(json.dumps(queue_report(), indent=2, default=str))
        return 0
    if len(args) != 1 or not args[0].isdigit():
        print(
            "usage: python -m app.tasks.diagnose <task_id>\n"
            "       python -m app.tasks.diagnose --queue"
        )
        return 2
    print(json.dumps(collect(int(args[0])), indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
