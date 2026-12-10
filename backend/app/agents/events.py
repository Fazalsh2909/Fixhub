"""Agent-scoped audit events, mirrored into the existing task timeline.

`agent_events` is the multi-agent record (who did what, with which budget);
`task_events` stays the user-visible stream the frontend already renders. The
mirror is deliberate: the existing activity feed and SSE endpoint keep working
without knowing about agents, and the agent view can filter by run.

Every payload is bounded and contains no prompt text, file bodies, tokens or
credentials — the same rule the single-agent path follows.
"""

from __future__ import annotations

import json

# Generous enough for bounded tool previews (command output, search hits);
# the loop already redacts and caps every field before an event is built.
_MAX_PAYLOAD = 8000


def emit(
    db,
    *,
    task_id: int,
    type_: str,
    data: dict | None = None,
    agent_run_id: int | None = None,
    assignment_id: int | None = None,
    mirror_task_event: bool = True,
    commit: bool = True,
) -> None:
    """Persist one agent event (and optionally a matching task event).

    Never raises: an event that cannot be written must not abort a run that is
    otherwise healthy. Callers that need the row (tests) can read it back by
    type and task id.
    """
    from app.db.models import AgentEvent, TaskEvent

    payload = json.dumps(data or {})[:_MAX_PAYLOAD]
    try:
        db.add(
            AgentEvent(
                task_id=task_id,
                agent_run_id=agent_run_id,
                assignment_id=assignment_id,
                type=type_[:48],
                data_json=payload,
            )
        )
        if mirror_task_event:
            db.add(
                TaskEvent(
                    task_id=task_id,
                    type=f"AGENT_{type_}"[:32],
                    data_json=payload,
                )
            )
        if commit:
            db.commit()
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass


def read_events(
    db, *, task_id: int, after: int = 0, limit: int = 200
) -> list[dict]:
    """Agent events for one task in id order (the API/timeline view)."""
    from app.db.models import AgentEvent

    rows = (
        db.query(AgentEvent)
        .filter(AgentEvent.task_id == task_id, AgentEvent.id > int(after))
        .order_by(AgentEvent.id.asc())
        .limit(max(1, min(int(limit), 500)))
        .all()
    )
    out = []
    for row in rows:
        try:
            data = json.loads(row.data_json or "{}")
        except ValueError:
            data = {"raw": str(row.data_json or "")[:_MAX_PAYLOAD]}
        out.append(
            {
                "id": row.id,
                "seq": row.id,
                "task_id": row.task_id,
                "agent_run_id": row.agent_run_id,
                "assignment_id": row.assignment_id,
                "type": row.type,
                "data": data,
                "at": row.created_at.isoformat() if row.created_at else "",
            }
        )
    return out
