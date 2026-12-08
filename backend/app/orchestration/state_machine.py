"""The orchestration lifecycle: explicit, persisted, transactional.

This is a *second* machine, not a replacement. `Task.status` remains the outer,
user-visible state (QUEUED/RUNNING/AWAITING_CI/NEEDS_REVIEW/...), unchanged for
every existing consumer. `OrchestrationRun.status` describes where the
orchestrator is inside a claimed RUNNING task, and each orchestration state maps
to exactly one outer status.

Two rules make it safe under concurrency:

- every transition is a compare-and-set on the current status, so two workers
  can never both move the same run;
- every edge is declared. Anything else raises instead of silently rewriting
  history.
"""

from __future__ import annotations

from datetime import datetime, timezone

STATES = (
    "RECEIVED",
    "ORCHESTRATING",
    "PLANNED",
    "AGENTS_RUNNING",
    "AGENT_REVIEW",
    "REVISION_REQUIRED",
    "APPROVED_FOR_VERIFICATION",
    "VERIFYING",
    "VERIFICATION_FAILED",
    "READY_FOR_PR",
    "PR_CREATING",
    "PR_OPENED",
    "CI_MONITORING",
    "COMPLETED",
    "FAILED",
    "NEEDS_HUMAN",
)

TERMINAL_STATES = frozenset({"COMPLETED", "FAILED"})

TRANSITIONS: dict[str, frozenset[str]] = {
    "RECEIVED": frozenset({"ORCHESTRATING", "FAILED", "NEEDS_HUMAN"}),
    "ORCHESTRATING": frozenset({"PLANNED", "FAILED", "NEEDS_HUMAN"}),
    "PLANNED": frozenset({"AGENTS_RUNNING", "FAILED", "NEEDS_HUMAN"}),
    "AGENTS_RUNNING": frozenset(
        {"AGENT_REVIEW", "REVISION_REQUIRED", "FAILED", "NEEDS_HUMAN"}
    ),
    "AGENT_REVIEW": frozenset(
        {
            "APPROVED_FOR_VERIFICATION",
            "REVISION_REQUIRED",
            "AGENTS_RUNNING",
            "FAILED",
            "NEEDS_HUMAN",
        }
    ),
    "REVISION_REQUIRED": frozenset({"AGENTS_RUNNING", "FAILED", "NEEDS_HUMAN"}),
    # READY_FOR_PR directly: an approved plan that produced no diff has nothing
    # to verify, and verifying an empty tree would manufacture a failure.
    "APPROVED_FOR_VERIFICATION": frozenset(
        {"VERIFYING", "READY_FOR_PR", "FAILED", "NEEDS_HUMAN"}
    ),
    "VERIFYING": frozenset(
        {"READY_FOR_PR", "VERIFICATION_FAILED", "FAILED", "NEEDS_HUMAN"}
    ),
    "VERIFICATION_FAILED": frozenset(
        {"REVISION_REQUIRED", "AGENTS_RUNNING", "FAILED", "NEEDS_HUMAN"}
    ),
    "READY_FOR_PR": frozenset({"PR_CREATING", "FAILED", "NEEDS_HUMAN"}),
    "PR_CREATING": frozenset({"PR_OPENED", "FAILED"}),
    "PR_OPENED": frozenset({"CI_MONITORING", "COMPLETED", "NEEDS_HUMAN"}),
    "CI_MONITORING": frozenset(
        {"COMPLETED", "AGENTS_RUNNING", "FAILED", "NEEDS_HUMAN"}
    ),
    "COMPLETED": frozenset(),
    "FAILED": frozenset(),
    # A human can requeue an escalated task explicitly; nothing automatic does.
    "NEEDS_HUMAN": frozenset({"ORCHESTRATING", "FAILED"}),
}

# Orchestration state -> the outer Task status it implies. None means "leave the
# task RUNNING" (the worker still holds the lease and is legitimately working).
TASK_STATUS: dict[str, str | None] = {
    "RECEIVED": "RUNNING",
    "ORCHESTRATING": "RUNNING",
    "PLANNED": "RUNNING",
    "AGENTS_RUNNING": "RUNNING",
    "AGENT_REVIEW": "RUNNING",
    "REVISION_REQUIRED": "RUNNING",
    "APPROVED_FOR_VERIFICATION": "RUNNING",
    "VERIFYING": "RUNNING",
    "VERIFICATION_FAILED": "RUNNING",
    "READY_FOR_PR": "RUNNING",
    "PR_CREATING": "RUNNING",
    "PR_OPENED": "AWAITING_CI",
    "CI_MONITORING": "AWAITING_CI",
    "COMPLETED": "COMPLETED",
    "FAILED": "FAILED",
    "NEEDS_HUMAN": "NEEDS_REVIEW",
}


class TransitionError(RuntimeError):
    """An illegal or losing state transition."""


def can_transition(current: str, new: str) -> bool:
    return new in TRANSITIONS.get(current, frozenset())


def validate_transition(current: str, new: str) -> None:
    if current == new:
        return
    if new not in STATES:
        raise TransitionError(f"unknown orchestration state {new!r}")
    if not can_transition(current, new):
        raise TransitionError(
            f"illegal orchestration transition {current} -> {new} "
            f"(allowed: {', '.join(sorted(TRANSITIONS.get(current, ()))) or 'none'})"
        )


def task_status_for(status: str) -> str | None:
    return TASK_STATUS.get(status)


def get_or_create(db, task_id: int, *, mode: str = "multi"):
    """Return the task's orchestration run, creating it once (idempotent)."""
    from app.db.models import OrchestrationRun

    row = (
        db.query(OrchestrationRun)
        .filter(OrchestrationRun.task_id == int(task_id))
        .first()
    )
    if row is not None:
        return row
    row = OrchestrationRun(task_id=int(task_id), mode=mode, status="RECEIVED")
    db.add(row)
    try:
        db.commit()
    except Exception:
        # Lost a create race: the unique task_id index arbitrates.
        db.rollback()
        row = (
            db.query(OrchestrationRun)
            .filter(OrchestrationRun.task_id == int(task_id))
            .first()
        )
        if row is None:
            raise
        return row
    db.refresh(row)
    return row


def transition(db, run, new: str, *, expect: set[str] | None = None, **fields) -> bool:
    """CAS one orchestration transition. Returns True iff this call moved it.

    Idempotent by design: calling with the status the run already has returns
    True without writing, so a retried step is not an error. A stale caller
    (its `expect` no longer holds) returns False and must not continue.
    """
    from app.db.database import utcnow
    from app.db.models import OrchestrationRun

    current = str(getattr(run, "status", "") or "")
    if current == new:
        return True
    if expect is not None and current not in expect:
        return False
    validate_transition(current, new)
    now = utcnow()
    values = {"status": new, "updated_at": now}
    values.update({k: v for k, v in fields.items() if k in _COLUMNS})
    if new in TERMINAL_STATES or new == "NEEDS_HUMAN":
        values.setdefault("finished_at", now)
    query = db.query(OrchestrationRun).filter(
        OrchestrationRun.id == int(run.id), OrchestrationRun.status == current
    )
    rows = query.update(values, synchronize_session=False)
    db.commit()
    if rows != 1:
        db.rollback()
        return False
    db.refresh(run)
    return True


_COLUMNS = frozenset(
    {
        "plan_version",
        "revision_rounds",
        "repair_rounds",
        "error",
        "finished_at",
        "started_at",
    }
)


def transition_force(db, run, new: str) -> bool:
    """Explicit recovery transition, still a compare-and-set.

    Used ONLY to return a run a dead worker left stranded (e.g. VERIFYING) to
    AGENTS_RUNNING, where the persisted plan, assignments and artifacts can be
    re-dispatched. It never moves a terminal run and never invents a status.
    """
    from app.db.database import utcnow
    from app.db.models import OrchestrationRun

    current = str(getattr(run, "status", "") or "")
    if current == new:
        return True
    if new not in STATES or current in TERMINAL_STATES:
        return False
    rows = (
        db.query(OrchestrationRun)
        .filter(OrchestrationRun.id == int(run.id), OrchestrationRun.status == current)
        .update(
            {"status": new, "updated_at": utcnow()}, synchronize_session=False
        )
    )
    db.commit()
    if rows != 1:
        db.rollback()
        return False
    db.refresh(run)
    return True


def resume(db, run) -> bool:
    """Return a crashed run to AGENTS_RUNNING without inventing progress.

    Declared edges are tried first; a run stranded mid-stage (no edge back) is
    reset explicitly and the caller records that in the event log.
    """
    if run.status == "AGENTS_RUNNING":
        return True
    if run.status in TERMINAL_STATES:
        return False
    current = str(run.status)
    if can_transition(current, "AGENTS_RUNNING"):
        return transition(db, run, "AGENTS_RUNNING", expect={current})
    return transition_force(db, run, "AGENTS_RUNNING")


def finish(db, run, status: str, *, error: str = "") -> bool:
    """Best-effort terminal transition that never masks the caller's outcome."""
    if status not in STATES:
        return False
    try:
        return transition(
            db,
            run,
            status,
            expect=set(STATES) - TERMINAL_STATES,
            error=(error or "")[:1000],
        )
    except TransitionError:
        return False


def snapshot(run) -> dict:
    """Serialisable view for the API and the event log."""
    if run is None:
        return {}
    return {
        "id": run.id,
        "task_id": run.task_id,
        "mode": run.mode,
        "status": run.status,
        "plan_version": run.plan_version,
        "revision_rounds": run.revision_rounds,
        "repair_rounds": run.repair_rounds,
        "error": run.error or "",
        "started_at": _iso(run.started_at),
        "finished_at": _iso(run.finished_at),
        "task_status": TASK_STATUS.get(run.status),
    }


def _iso(value) -> str:
    if isinstance(value, datetime):
        return value.replace(tzinfo=value.tzinfo or timezone.utc).isoformat()
    return ""
