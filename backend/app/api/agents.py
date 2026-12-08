"""Read and control APIs for multi-agent execution.

Every route is scoped to the authenticated owner of the task (unknown ids and
other users' tasks both 404, so existence never leaks), and every mutation also
requires the same-origin CSRF check as the rest of the API.

Nothing here exposes prompt text, file bodies or credentials: the views carry
statuses, budgets, token counts, findings, paths and artifact references.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from app.api.deps import get_current_user, require_csrf
from app.db.models import AgentAssignment, AgentArtifact, AgentReview, AgentRun, Task, User

router = APIRouter()


def _db():
    from app.db.database import SessionLocal

    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def _owned_task(db: Session, task_id: int, user: User) -> Task:
    row = (
        db.query(Task)
        .filter(Task.id == int(task_id), Task.owner_id == user.id)
        .first()
    )
    if row is None:
        raise HTTPException(status_code=404, detail="task not found")
    return row


def _owned_assignment(db: Session, task_id: int, assignment_id: int, user: User):
    _owned_task(db, task_id, user)
    row = (
        db.query(AgentAssignment)
        .filter(
            AgentAssignment.id == int(assignment_id),
            AgentAssignment.task_id == int(task_id),
        )
        .first()
    )
    if row is None:
        raise HTTPException(status_code=404, detail="assignment not found")
    return row


@router.get("/api/tasks/{task_id}/agents")
def task_agents(
    task_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(_db),
):
    """Orchestration status, plan, assignments, runs, reviews and verification."""
    from app.orchestration import service as _orch

    _owned_task(db, task_id, user)
    return _orch.orchestration_view(db, task_id)


@router.get("/api/tasks/{task_id}/agents/plan")
def task_plan(
    task_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(_db),
):
    from app.orchestration import service as _orch

    _owned_task(db, task_id, user)
    view = _orch.orchestration_view(db, task_id)
    return {
        "task_id": task_id,
        "version": view.get("plan_version", 0),
        "plan": view.get("plan", {}),
    }


@router.get("/api/tasks/{task_id}/agents/verification")
def task_verification(
    task_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(_db),
):
    from app.orchestration import service as _orch

    _owned_task(db, task_id, user)
    view = _orch.orchestration_view(db, task_id)
    return {
        "task_id": task_id,
        "verification": view.get("verification", {}),
        "report": view.get("verification_report", ""),
    }


@router.get("/api/tasks/{task_id}/agents/events")
def task_agent_events(
    task_id: int,
    after: int = Query(default=0, ge=0),
    limit: int = Query(default=200, ge=1, le=500),
    user: User = Depends(get_current_user),
    db: Session = Depends(_db),
):
    from app.agents import events as _events

    _owned_task(db, task_id, user)
    return {"events": _events.read_events(db, task_id=task_id, after=after, limit=limit)}


@router.get("/api/tasks/{task_id}/agents/reviews")
def task_reviews(
    task_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(_db),
):
    _owned_task(db, task_id, user)
    rows = (
        db.query(AgentReview)
        .filter(AgentReview.task_id == int(task_id))
        .order_by(AgentReview.id.asc())
        .all()
    )
    return {
        "reviews": [
            {
                "id": row.id,
                "round": row.round,
                "decision": row.decision,
                "assignment_id": row.assignment_id,
                "reviewer_run_id": row.reviewer_run_id,
                "notes": (row.notes or "")[:1000],
                "findings": _json_list(row.findings_json),
            }
            for row in rows
        ]
    }


@router.get("/api/agents/runs/{run_id}")
def agent_run_detail(
    run_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(_db),
):
    row = db.query(AgentRun).filter(AgentRun.id == int(run_id)).first()
    if row is None:
        raise HTTPException(status_code=404, detail="run not found")
    _owned_task(db, row.task_id, user)
    artifacts = (
        db.query(AgentArtifact)
        .filter(AgentArtifact.agent_run_id == int(run_id))
        .order_by(AgentArtifact.id.asc())
        .all()
    )
    return {
        "run": {
            "id": row.id,
            "task_id": row.task_id,
            "assignment_id": row.assignment_id,
            "agent_type": row.agent_type,
            "role": row.role,
            "status": row.status,
            "provider": row.provider,
            "model": row.model,
            "attempt": row.attempt,
            "latency_ms": row.latency_ms,
            "model_calls": row.model_calls,
            "tool_calls": row.tool_calls,
            "commands_run": row.commands_run,
            "input_tokens": row.input_tokens,
            "output_tokens": row.output_tokens,
            "total_tokens": row.total_tokens,
            "stop_reason": row.stop_reason,
            "summary": (row.summary or "")[:4000],
            "error": (row.error or "")[:1000],
            "patch_sha256": row.patch_sha256,
        },
        "artifacts": [
            {
                "id": artifact.id,
                "type": artifact.artifact_type,
                "ref": artifact.storage_ref,
                "checksum": artifact.checksum,
                "size": artifact.size_bytes,
            }
            for artifact in artifacts
        ],
    }


@router.post("/api/tasks/{task_id}/agents/assignments/{assignment_id}/cancel")
def cancel_assignment(
    task_id: int,
    assignment_id: int,
    user: User = Depends(get_current_user),
    _csrf=Depends(require_csrf),
    db: Session = Depends(_db),
):
    """Cancel one assignment; a running agent observes the task's cancel flag."""
    from app.agents import events as _events

    row = _owned_assignment(db, task_id, assignment_id, user)
    task = _owned_task(db, task_id, user)
    if str(row.status) in ("COMPLETED", "FAILED", "BLOCKED", "CANCELLED"):
        return {"cancelled": False, "status": row.status, "reason": "already terminal"}
    row.status = "CANCELLED"
    row.error = "cancelled by user"
    if str(task.status) in ("RUNNING", "QUEUED"):
        task.cancel_requested = 1
    db.commit()
    _events.emit(
        db,
        task_id=int(task_id),
        type_="ASSIGNMENT_CANCELLED",
        data={"assignment_id": int(assignment_id), "agent_type": row.agent_type},
        assignment_id=int(assignment_id),
    )
    return {"cancelled": True, "status": row.status}


@router.post("/api/tasks/{task_id}/agents/assignments/{assignment_id}/retry")
def retry_assignment(
    task_id: int,
    assignment_id: int,
    user: User = Depends(get_current_user),
    _csrf=Depends(require_csrf),
    db: Session = Depends(_db),
):
    """Re-open a terminal assignment and requeue the task's next run."""
    from app.agents import events as _events
    from app.tasks import queue as _queue

    row = _owned_assignment(db, task_id, assignment_id, user)
    task = _owned_task(db, task_id, user)
    if str(row.status) not in ("FAILED", "BLOCKED", "CANCELLED", "PARTIAL"):
        return {"retried": False, "reason": f"status {row.status} is not retryable"}
    if str(task.status) not in ("FAILED", "BLOCKED", "NEEDS_REVIEW"):
        return {
            "retried": False,
            "reason": f"task status {task.status} is not retryable",
        }
    row.status = "PENDING"
    row.revision = int(row.revision or 0) + 1
    row.error = ""
    task.status = "QUEUED"
    task.cancel_requested = 0
    db.commit()
    out = _queue.enqueue_task(int(task_id))
    _events.emit(
        db,
        task_id=int(task_id),
        type_="ASSIGNMENT_RETRY_REQUESTED",
        data={
            "assignment_id": int(assignment_id),
            "revision": int(row.revision),
            "enqueued": bool(out.get("enqueued")),
        },
        assignment_id=int(assignment_id),
    )
    if not out.get("enqueued"):
        return {
            "retried": False,
            "reason": str(out.get("error") or "queue unavailable"),
            "assignment_status": row.status,
            "task_status": task.status,
        }
    return {"retried": True, "job_id": out.get("job_id"), "revision": int(row.revision)}


@router.post("/api/tasks/{task_id}/agents/escalate")
def escalate_task(
    task_id: int,
    user: User = Depends(get_current_user),
    _csrf=Depends(require_csrf),
    db: Session = Depends(_db),
):
    """Hand a task to a human without publishing anything."""
    from app.agents import events as _events

    task = _owned_task(db, task_id, user)
    if str(task.status) in ("COMPLETED", "CANCELLED"):
        return {"escalated": False, "reason": f"task is {task.status}"}
    task.status = "NEEDS_REVIEW"
    task.error = (task.error or "escalated for human review")[:1000]
    task.cancel_requested = 1
    db.commit()
    # The inner machine is moved directly: an operator can escalate from any
    # live stage, and no declared publication edge exists from mid-run states.
    try:
        from app.orchestration import state_machine as _sm

        run = _sm.get_or_create(db, int(task_id))
        _sm.transition(
            db,
            run,
            "NEEDS_HUMAN",
            expect=set(_sm.STATES) - _sm.TERMINAL_STATES,
            error="escalated by user",
        )
    except Exception:
        pass
    _events.emit(
        db,
        task_id=int(task_id),
        type_="ESCALATED_BY_USER",
        data={"by_user": int(user.id)},
    )
    return {"escalated": True, "status": task.status}


def _json_list(text: str) -> list:
    import json

    try:
        value = json.loads(text or "[]")
    except ValueError:
        return []
    return value if isinstance(value, list) else []
