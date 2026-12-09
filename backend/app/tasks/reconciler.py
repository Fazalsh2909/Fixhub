"""Re-enqueue QUEUED tasks orphaned by Redis/worker/API restarts.

Tasks are created and enqueued in one request. If that enqueue failed (Redis
down, process killed between commit and enqueue, webhook timed out) or a worker
lost its lease after claiming, the row is left QUEUED with no runnable job.
This sweep finds those rows and retries them.

Safe by construction:
- the RQ job id is deterministic per task (`fixhub-task-<id>`), so concurrent
  sweeps collapse to one job;
- `claim_task` CAS-guards QUEUED -> RUNNING, so a live run is never restarted;
- terminal jobs (failed/finished/cancelled) are deleted before re-enqueueing,
  otherwise RQ's deterministic-id dedupe would refuse the retry forever;
- an abandoned registry entry (a `started` job whose worker died and whose own
  timeout passed) is deleted too: it is not live, and nothing else would ever
  requeue the row;
- only connected repositories are retried — unconnected repos are cleaned up
  via POST /api/tasks/cancel-unconnected, never run.

Autonomy: retries use bounded exponential backoff, and a task that stays
queued past `QUEUE_STUCK_AFTER_S` records an explicit `QUEUE_STUCK` reason.
A task is never left queued without an explanation and a scheduled retry.
"""

from __future__ import annotations

GRACE_S = 60
BATCH = 50

#: Minimum gap between repeated QUEUE_STUCK reports for one task.
STUCK_REPORT_EVERY_S = 3600


def _connected_repo_names(db) -> set[str]:
    from app.db.models import Repository

    rows = (
        db.query(Repository.github_full_name)
        .filter(Repository.installation_id != "")
        .all()
    )
    return {name for (name,) in rows if name}


def _report_stuck(db, task, *, now, reason: str) -> bool:
    """Record one explicit "automatic recovery cannot make progress" fact.

    Reported once per hour per task, never a silent queue. The row stays
    QUEUED, so a worker appearing later still starts it automatically.
    """
    import json

    from app.config import settings
    from app.db.models import TaskEvent
    from app.tasks import lifecycle as _lifecycle

    try:
        threshold = max(0, int(getattr(settings, "QUEUE_STUCK_AFTER_S", 900) or 900))
    except (TypeError, ValueError):
        threshold = 900
    waited = _lifecycle.wait_s(task, now) or 0
    if waited < threshold:
        return False
    last = getattr(task, "queue_stuck_at", None)
    if last is not None:
        from app.tasks.queue import _aware

        try:
            if (now - _aware(last)).total_seconds() < STUCK_REPORT_EVERY_S:
                return False
        except (TypeError, ValueError):
            pass
    task.queue_stuck_at = now
    db.add(
        TaskEvent(
            task_id=task.id,
            type="QUEUE_STUCK",
            data_json=json.dumps(
                {
                    "wait_s": int(waited),
                    "attempts": int(getattr(task, "queue_attempts", 0) or 0),
                    "reason": str(reason)[:300],
                }
            )[:4000],
        )
    )
    return True


def requeue_orphaned(*, grace_s: int = GRACE_S, limit: int = BATCH) -> dict:
    """Retry orphaned QUEUED tasks. Returns a summary; never raises."""
    import json
    from datetime import timedelta

    from sqlalchemy import func, or_

    from app.db.database import SessionLocal, utcnow
    from app.db.models import Task, TaskEvent
    from app.tasks import cutoff as _cutoff
    from app.tasks import lifecycle as _lifecycle
    from app.tasks import queue as _queue

    q = _queue.get_queue()
    if q is None:
        return {"ok": False, "error": "redis unavailable", "requeued": 0}

    db = SessionLocal()
    try:
        now = utcnow()
        cutoff = now - timedelta(seconds=max(int(grace_s), 0))
        # Eligibility is filtered in SQL, not after LIMIT: a backlog of
        # cancelled/unconnected rows must never consume the whole batch and
        # starve runnable tasks forever (the queue-starvation bug). The wait
        # clock is `queued_at`, so a task re-queued a second ago is not retried
        # as if it had been waiting since creation.
        connected = _connected_repo_names(db)
        if not connected:
            return {"ok": True, "checked": 0, "requeued": 0, "skipped": 0}
        waiting_since = func.coalesce(Task.queued_at, Task.created_at)
        # Clean-start cutoff: a task created before the cutoff whose queue clock
        # also predates it stays visible and untouched, and is never
        # re-dispatched. A re-queue after the cutoff (manual run, lease
        # recovery, repair round) resets `queued_at`, so it is not excluded.
        policy_cut = _cutoff.get_cutoff()
        excluded = 0
        allowed = None
        if policy_cut is not None:
            allowed = or_(Task.created_at >= policy_cut, waiting_since >= policy_cut)
            excluded = (
                db.query(Task)
                .filter(
                    Task.status == "QUEUED",
                    Task.repository.in_(sorted(connected)),
                    ~allowed,
                )
                .count()
            )
        query = db.query(Task).filter(
            Task.status == "QUEUED",
            waiting_since < cutoff,
            Task.repository.in_(sorted(connected)),
            Task.cancel_requested == 0,
        )
        if allowed is not None:
            query = query.filter(allowed)
        rows = query.order_by(Task.id.asc()).limit(max(int(limit), 1)).all()
        if not rows:
            return {
                "ok": True,
                "checked": 0,
                "requeued": 0,
                "skipped": 0,
                "excluded_by_cutoff": excluded,
            }
        readiness = _queue.worker_readiness()
        ready = readiness.get("ready")
        no_worker = readiness.get("known") and ready == 0
        requeued: list[int] = []
        skipped = 0
        waiting = 0
        failed = 0
        replaced = 0
        backed_off = 0
        stuck = 0
        for task in rows:
            # Repair rounds use a different deterministic job id; probing the
            # initial-run id made a live repair look missing and re-enqueued a
            # duplicate initial run.
            job_id = _queue.job_id_for_task(task)
            state = _queue.job_state(q, job_id)
            if state.get("live") is True:
                # A runnable job exists; the worker owns it. Report a queue that
                # nobody consumes instead of retrying over a live job.
                skipped += 1
                if _report_stuck(
                    db,
                    task,
                    now=now,
                    reason=(
                        "a job is queued in Redis but no worker has claimed it"
                        + (" (no worker is reporting ready)" if no_worker else "")
                    ),
                ):
                    stuck += 1
                db.commit()
                continue
            if state.get("live") is None:
                # Redis hiccup: never risk double execution.
                skipped += 1
                continue
            if not _lifecycle.retry_due(task, now):
                backed_off += 1
                continue
            previous = str(state.get("status") or "")
            if state.get("found") and not _queue._drop_job(q, job_id):
                skipped += 1
                continue
            if previous in {"started", "deferred", "scheduled"}:
                # Abandoned execution slot (dead worker / expired schedule).
                replaced += 1
            try:
                out = _queue.enqueue_for_task(task.id)
            except Exception as exc:  # defensive: enqueue_for_task never raises
                out = {"enqueued": False, "error": str(exc)[:200]}
            if out.get("enqueued"):
                task.queue_job_id = str(out.get("job_id") or job_id)[:128]
                _lifecycle.mark_attempt(task, ok=True, at=now)
                db.add(
                    TaskEvent(
                        task_id=task.id,
                        type="QUEUE_RETRIED",
                        data_json=json.dumps(
                            {
                                "job": task.queue_job_id,
                                "reason": "queued_reconciler",
                                "repair": _queue.is_repair_round(task),
                                "replaced_job_state": previous,
                            }
                        )[:4000],
                    )
                )
                requeued.append(task.id)
            elif out.get("limited"):
                # Capacity is backlog, not failure: the next tick retries.
                waiting += 1
                task.error = ""
                if _report_stuck(
                    db,
                    task,
                    now=now,
                    reason=(
                        "waiting for execution capacity: "
                        f"{str(out.get('error') or 'limits reached')[:200]}"
                    ),
                ):
                    stuck += 1
            else:
                failed += 1
                err = str(out.get("error") or "queue unavailable")[:300]
                _lifecycle.mark_attempt(task, ok=False, at=now)
                task.error = f"not started: {err}"[:1000]
                if _report_stuck(
                    db,
                    task,
                    now=now,
                    reason=(
                        f"automatic recovery cannot enqueue the job: {err}"
                        + (" (no worker is reporting ready)" if no_worker else "")
                    ),
                ):
                    stuck += 1
            db.commit()
        return {
            "ok": True,
            "checked": len(rows),
            "requeued": len(requeued),
            "skipped": skipped,
            "waiting": waiting,
            "backed_off": backed_off,
            "failed": failed,
            "replaced_abandoned_jobs": replaced,
            "stuck_reported": stuck,
            "excluded_by_cutoff": excluded,
            "workers_ready": ready,
            "task_ids": requeued,
        }
    except Exception as exc:
        try:
            db.rollback()
        except Exception:
            pass
        return {"ok": False, "error": str(exc)[:300], "requeued": 0}
    finally:
        db.close()


def recover_on_worker_start(*, limit: int = BATCH) -> dict:
    """Worker boot recovery: claim-ready work is retried without waiting.

    The API reconciler owns the periodic tick, but a worker that just started
    is exactly when orphaned rows can run, so it does one immediate pass. Safe
    to overlap with the API tick (deterministic ids + DB claim CAS). Never
    raises.
    """
    try:
        return requeue_orphaned(grace_s=0, limit=limit)
    except Exception as exc:
        return {"ok": False, "error": str(exc)[:300], "requeued": 0}
