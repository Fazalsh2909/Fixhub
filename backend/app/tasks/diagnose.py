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


def _verdict(task, job: dict, health: dict) -> str:
    """Plain explanation of the row's own recorded state. Never guesses."""
    status = str(getattr(task, "status", "") or "").upper()
    if status == "RUNNING":
        return "a worker claimed this task; the run is in progress"
    if status == "QUEUED":
        if not health.get("ok"):
            return "stuck: Redis is unreachable, so no job can be queued or consumed"
        if job.get("live") is True:
            ready = health.get("workers_ready")
            if ready == 0:
                return "stuck: the job is queued but no worker is reporting ready"
            if ready is None:
                return "waiting: the job is queued; worker readiness is unknown"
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
        from app.tasks import lifecycle as _lifecycle
        from app.tasks import queue as _queue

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
                    "error",
                )
            },
            "webhook": deliveries,
            "events": events,
            "verdict": _verdict(task, job, health),
        }
    except Exception as exc:
        return {"ok": False, "task_id": task_id, "error": str(exc)[:300]}
    finally:
        db.close()


def main(argv: list[str] | None = None) -> int:
    import json
    import sys

    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 1 or not args[0].isdigit():
        print("usage: python -m app.tasks.diagnose <task_id>")
        return 2
    print(json.dumps(collect(int(args[0])), indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
