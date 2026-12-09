"""Queue lifecycle facts recorded on the task row.

FixHub must never need a click to start a task. These helpers describe the
row's own queue history so every stage is visible and recoverable:

- `queued_at`          when the row entered QUEUED (reset on every re-queue)
- `queue_attempt_at`   when FixHub last tried to put a job in Redis
- `queue_attempts`     failed attempts since the last accepted enqueue
- `queue_stuck_at`     when automatic recovery last reported that it cannot
                       make progress (reported, never hidden)

Every value is written by the real enqueue path; nothing here is estimated.
"""

from __future__ import annotations

from datetime import datetime, timezone


def _aware(value: datetime | None) -> datetime | None:
    """UTC-aware copy. SQLite returns naive UTC values."""
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def _now() -> datetime:
    from app.db.database import utcnow

    return utcnow()


def mark_entered_queue(task, at: datetime | None = None) -> None:
    """The row is now waiting for a worker: start its queue clock."""
    if task is None:
        return
    stamp = at or _now()
    task.queued_at = stamp
    task.queue_attempt_at = stamp
    task.queue_stuck_at = None


def mark_attempt(task, *, ok: bool, at: datetime | None = None) -> None:
    """Record one enqueue attempt. A success clears the failure history."""
    if task is None:
        return
    stamp = at or _now()
    task.queue_attempt_at = stamp
    if ok:
        task.queue_attempts = 0
        task.queue_stuck_at = None
        task.error = ""
    else:
        task.queue_attempts = int(getattr(task, "queue_attempts", 0) or 0) + 1


def reset_attempts(task, at: datetime | None = None) -> None:
    """A user-driven run gives the task a fresh automatic-recovery budget."""
    if task is None:
        return
    task.queue_attempts = 0
    task.queue_attempt_at = at or _now()


def retry_delay_s(attempts: int) -> int:
    """Bounded exponential backoff between automatic re-enqueue attempts.

    Reconciliation must not hammer Redis every tick, so each failed attempt
    doubles the wait up to `QUEUE_RETRY_MAX_DELAY_S`. Never returns 0.
    """
    from app.config import settings

    base = 60
    try:
        cap = max(base, int(getattr(settings, "QUEUE_RETRY_MAX_DELAY_S", 600) or 600))
    except (TypeError, ValueError):
        cap = 600
    try:
        # The first retry waits one base interval, then each failure doubles it.
        n = max(0, min(int(attempts or 0) - 1, 8))
    except (TypeError, ValueError):
        n = 0
    return min(base * (2**n), cap)


def wait_s(task, at: datetime | None = None) -> int | None:
    """Seconds this task waited for a worker, or None when it never queued.

    While the row is QUEUED the clock runs to now; after it was claimed the
    value is frozen at claim time. This is the queue wait, not the task age.
    """
    if task is None:
        return None
    entered = _aware(getattr(task, "queued_at", None))
    if entered is None:
        return None
    status = str(getattr(task, "status", "") or "").upper()
    end = _aware(getattr(task, "claimed_at", None))
    if end is None:
        if status != "QUEUED":
            return None
        end = _aware(at) or _now()
    try:
        return max(0, int((end - entered).total_seconds()))
    except (TypeError, ValueError):
        return None


def retry_due(task, at: datetime | None = None) -> bool:
    """True when the backoff window for the next attempt has passed."""
    last = _aware(getattr(task, "queue_attempt_at", None))
    attempts = int(getattr(task, "queue_attempts", 0) or 0)
    if last is None or attempts <= 0:
        return True
    now = _aware(at) or _now()
    try:
        return (now - last).total_seconds() >= retry_delay_s(attempts)
    except (TypeError, ValueError):
        return True


def stuck(task) -> bool:
    return getattr(task, "queue_stuck_at", None) is not None
