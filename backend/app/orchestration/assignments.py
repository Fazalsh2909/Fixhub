"""Turn a plan into persisted assignments, idempotently.

`dedupe_key` is the mechanism that makes duplicate delivery harmless: two
scheduler ticks, a replayed webhook or a retried queue job resolve to the same
row instead of a second agent run. The key is task-scoped so two tasks never
collide.
"""

from __future__ import annotations

import json

from app.agents.contracts import AssignmentSpec, ExecutionPlanSpec, Scope


def dedupe_key(task_id: int, agent_type: str, revision: int, *, tag: str = "") -> str:
    suffix = f":{tag}" if tag else ""
    return f"task:{int(task_id)}:{agent_type}:r{int(revision)}{suffix}"[:256]


def create(
    db,
    *,
    task_id: int,
    orchestration_id: int | None,
    agent_type: str,
    objective: str,
    scope: Scope,
    acceptance: tuple[str, ...],
    dependencies: tuple[str, ...] = (),
    budget: dict | None = None,
    base_commit: str = "",
    revision: int = 0,
    parent_run_id: int | None = None,
    tag: str = "",
):
    """Create (or return) one assignment row. Never duplicates."""
    from app.db.models import AgentAssignment

    spec = AssignmentSpec(
        task_id=int(task_id),
        agent_type=agent_type,
        objective=objective,
        base_commit=base_commit,
        scope=scope,
        acceptance_criteria=acceptance,
        dependencies=dependencies,
        budget=dict(budget or {}),
        revision=int(revision),
        parent_run_id=parent_run_id,
        dedupe_key=dedupe_key(task_id, agent_type, revision, tag=tag),
    )
    spec.validate()
    key = spec.dedupe_key
    existing = (
        db.query(AgentAssignment)
        .filter(AgentAssignment.dedupe_key == key)
        .first()
    )
    if existing is not None:
        return existing
    row = AgentAssignment(
        task_id=int(task_id),
        orchestration_id=orchestration_id,
        parent_run_id=parent_run_id,
        agent_type=agent_type,
        objective=objective[:4000],
        scope_json=json.dumps(
            {
                "allowed_paths": list(scope.allowed_paths),
                "forbidden_paths": list(scope.forbidden_paths),
                "forbidden_actions": list(scope.forbidden_actions),
            }
        ),
        acceptance_json=json.dumps(list(acceptance)),
        dependencies_json=json.dumps(list(dependencies)),
        budget_json=json.dumps(dict(budget or {})),
        status="PENDING",
        revision=int(revision),
        base_commit=base_commit[:64],
        dedupe_key=key,
    )
    db.add(row)
    try:
        db.commit()
    except Exception:
        db.rollback()
        existing = (
            db.query(AgentAssignment)
            .filter(AgentAssignment.dedupe_key == key)
            .first()
        )
        if existing is not None:
            return existing
        raise
    db.refresh(row)
    return row


def materialise(
    db,
    *,
    task_id: int,
    orchestration_id: int | None,
    plan: ExecutionPlanSpec,
    base_commit: str,
    budget_overrides: dict | None = None,
) -> list:
    """Persist every step of a plan as an assignment, in plan order."""
    from app.agents import registry
    from app.config import settings

    rows = []
    key_to_row = {}
    for step in plan.steps:
        spec = registry.get(step.agent_type)
        # PlanStep carries paths, not the full scope object; rebuild it.
        scope = Scope(
            allowed_paths=tuple(step.allowed_paths or ("**",)),
            forbidden_paths=(".git/**",),
            forbidden_actions=tuple(step.forbidden_actions or ()),
        )
        dependencies = tuple(
            key_to_row[d].dedupe_key for d in step.depends_on if d in key_to_row
        )
        row = create(
            db,
            task_id=task_id,
            orchestration_id=orchestration_id,
            agent_type=step.agent_type,
            objective=step.objective,
            scope=scope,
            acceptance=tuple(step.acceptance_criteria),
            dependencies=dependencies,
            budget=dict(budget_overrides or {}),
            base_commit=base_commit,
            tag=step.key if not spec.modifying else "",
        )
        key_to_row[step.key] = row
        rows.append(row)
    max_assignments = int(settings.MULTI_AGENT_MAX_ASSIGNMENTS)
    if len(rows) > max_assignments:
        rows = rows[:max_assignments]
    return rows


def pending(rows) -> list:
    return [r for r in rows if str(r.status) == "PENDING"]


def by_dedupe(db, key: str):
    from app.db.models import AgentAssignment

    return (
        db.query(AgentAssignment)
        .filter(AgentAssignment.dedupe_key == key)
        .first()
    )


def reset_for_revision(db, row, *, revision: int, error: str = "") -> bool:
    """Re-open an assignment for another attempt (bounded by the caller).

    The `dedupe_key` is deliberately unchanged: it is the stable identity other
    assignments depend on. A revision is a new AgentRun on the same assignment,
    not a second assignment.
    """
    from app.db.database import utcnow

    try:
        row.status = "PENDING"
        row.revision = int(revision)
        row.error = error[:1000]
        row.updated_at = utcnow()
        db.commit()
        return True
    except Exception:
        db.rollback()
        return False
