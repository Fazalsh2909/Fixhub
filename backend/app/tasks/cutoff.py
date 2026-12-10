"""Clean-start cutoff: which tasks may still be dispatched automatically.

A production queue can hold a large backlog of old jobs. FixHub must start
fresh for new work without deleting history:

- the cutoff is one persisted timestamp (the `dispatch_cutoff` row, Alembic
  0015). It survives API, worker and Redis restarts because it lives in the
  database, not in a process or in Redis;
- a task created BEFORE the cutoff whose queue clock also predates it is not
  dispatched automatically: the enqueue path refuses it, the reconciler skips
  it, and a worker that dequeues one of its old jobs records
  `QUEUE_SKIPPED_CUTOFF` and returns without claiming it. The row, its events
  and its RQ job are never deleted, so the task stays visible as QUEUED;
- a user-driven run restarts the queue clock (`queued_at`), which IS an
  explicit post-cutoff dispatch request, so Run and Retry keep working on a
  historical task;
- a run that already started before the cutoff is never cut in the middle:
  lease recovery resets `queued_at` as well.

The value is read through a short in-process cache so the queue loop does not
query the database for every job. A missing or unreadable cutoff means "no
cutoff": queue availability must never depend on a policy read.

CLI (safe, idempotent):
    python -m app.tasks.cutoff --show
    python -m app.tasks.cutoff --set --reason "clean start" --by asif
    python -m app.tasks.cutoff --set --at 2026-12-09T00:00:00+00:00
"""

from __future__ import annotations

import time
from datetime import datetime, timezone

#: How long a process may keep using the cutoff it read.
CACHE_S = 15

#: `(monotonic read time, value, database target)`. Process-local on purpose,
#: but keyed by database: a value read for one database must never answer for
#: another (tests and tooling reuse a process across databases).
_cache: dict = {"read_at": 0.0, "value": None, "target": ""}


def _aware(value):
    """UTC-aware copy. SQLite returns naive UTC values."""
    if value is None:
        return None
    if getattr(value, "tzinfo", None) is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def _target() -> str:
    """Identity of the database the cached value came from."""
    try:
        from app.config import settings

        return str(getattr(settings, "DATABASE_URL", "") or "")
    except Exception:
        return ""


def get_cutoff(*, force: bool = False, db=None):
    """The active cutoff as an aware datetime, or None when unset. Never raises."""
    now = time.monotonic()
    target = _target()
    fresh = (now - float(_cache.get("read_at") or 0.0)) < CACHE_S
    if not force and fresh and str(_cache.get("target") or "") == target:
        return _cache.get("value")
    value = _read(db)
    _cache["read_at"] = time.monotonic()
    _cache["value"] = value
    _cache["target"] = target
    return value


def _read(db=None):
    own = db is None
    try:
        if own:
            from app.db.database import SessionLocal

            db = SessionLocal()
        from app.db.models import DispatchCutoff

        row = db.query(DispatchCutoff).order_by(DispatchCutoff.id.asc()).first()
        return _aware(row.cutoff_at) if row is not None else None
    except Exception:
        # Unknown cutoff must never stop the queue: treat it as unset.
        return None
    finally:
        if own and db is not None:
            try:
                db.close()
            except Exception:
                pass


def set_cutoff(*, at: datetime | str | None = None, reason: str = "", set_by: str = "") -> dict:
    """Persist a new cutoff. Returns the audit facts. Never raises silently."""
    from app.db.database import SessionLocal, utcnow

    if at is None:
        stamp = utcnow()
    elif isinstance(at, str):
        text = at.strip().replace("Z", "+00:00")
        stamp = datetime.fromisoformat(text)
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
    else:
        stamp = _aware(at) or at
    db = SessionLocal()
    try:
        from app.db.models import DispatchCutoff

        row = db.query(DispatchCutoff).order_by(DispatchCutoff.id.asc()).first()
        previous = _aware(row.cutoff_at) if row is not None else None
        if row is None:
            row = DispatchCutoff(
                cutoff_at=stamp,
                previous_cutoff_at=None,
                reason=str(reason or "")[:255],
                set_by=str(set_by or "")[:255],
                created_at=utcnow(),
                updated_at=utcnow(),
            )
            db.add(row)
        else:
            row.previous_cutoff_at = previous
            row.cutoff_at = stamp
            row.reason = str(reason or "")[:255]
            row.set_by = str(set_by or "")[:255]
            row.updated_at = utcnow()
        db.commit()
        db.refresh(row)
        _cache["read_at"] = time.monotonic()
        _cache["value"] = _aware(row.cutoff_at)
        _cache["target"] = _target()
        return {
            "ok": True,
            "cutoff_at": _aware(row.cutoff_at).isoformat() if row.cutoff_at else "",
            "previous_cutoff_at": previous.isoformat() if previous else "",
            "reason": row.reason or "",
            "set_by": row.set_by or "",
        }
    finally:
        db.close()


def excludes(task, cutoff=None) -> bool:
    """True when this task must NOT be dispatched automatically.

    Both facts matter: the task was created before the cutoff AND its current
    queue clock also predates it. A re-queue after the cutoff (a manual run, a
    lease re-queue, a repair round) is an explicit dispatch request and is
    therefore allowed.
    """
    if task is None:
        return False
    cut = cutoff if cutoff is not None else get_cutoff()
    if cut is None:
        return False
    created = _aware(getattr(task, "created_at", None))
    if created is None or created >= cut:
        return False
    queued = _aware(getattr(task, "queued_at", None)) or created
    return queued < cut


def record_skip(db, task) -> bool:
    """Record, once per task, that the cutoff refused automatic dispatch.

    The task keeps its status and its data. This is the audit trail that makes
    "why did this old task not run?" answerable. Never raises.
    """
    import json

    try:
        from app.db.models import TaskEvent

        existing = (
            db.query(TaskEvent.id)
            .filter(
                TaskEvent.task_id == task.id,
                TaskEvent.type == "QUEUE_SKIPPED_CUTOFF",
            )
            .first()
        )
        if existing:
            return False
        cut = get_cutoff()
        db.add(
            TaskEvent(
                task_id=task.id,
                type="QUEUE_SKIPPED_CUTOFF",
                data_json=json.dumps(
                    {
                        "cutoff_at": cut.isoformat() if cut else "",
                        "reason": "created before the clean-start cutoff",
                    }
                )[:4000],
            )
        )
        db.commit()
        return True
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass
        return False


def main(argv: list[str] | None = None) -> int:
    """CLI: show or set the cutoff. Read-only unless --set is given."""
    import json
    import sys

    args = list(sys.argv[1:] if argv is None else argv)
    if "--help" in args or "-h" in args:
        print(__doc__)
        return 0
    if "--show" in args or not args:
        value = get_cutoff(force=True)
        print(
            json.dumps(
                {
                    "cutoff_at": value.isoformat() if value else "",
                    "set": value is not None,
                },
                indent=2,
            )
        )
        return 0
    if "--set" in args:
        at = None
        reason = ""
        who = ""
        if "--at" in args:
            index = args.index("--at")
            if index + 1 < len(args):
                at = args[index + 1]
        if "--reason" in args:
            index = args.index("--reason")
            if index + 1 < len(args):
                reason = args[index + 1]
        if "--by" in args:
            index = args.index("--by")
            if index + 1 < len(args):
                who = args[index + 1]
        print(json.dumps(set_cutoff(at=at, reason=reason, set_by=who), indent=2))
        return 0
    print("usage: python -m app.tasks.cutoff [--show | --set [--at ISO] [--reason TEXT] [--by NAME]]")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
