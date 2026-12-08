"""Dependency-aware dispatch of assignments.

Rules that make parallel execution safe:

- an assignment only starts when every dependency has finished successfully;
- modifying assignments run one at a time by default (`MULTI_AGENT_PARALLEL_WRITES=0`),
  each in its own workspace copy, so the canonical tree is never edited by two
  agents at once;
- read-only assignments may run concurrently up to `MULTI_AGENT_PARALLELISM`,
  sharing one snapshot that nothing integrates;
- each worker thread opens its own database session, because a SQLAlchemy
  session is not thread-safe and the runtime writes its own run row;
- a failed dependency blocks its dependants with a recorded reason rather than
  leaving them pending forever.
"""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

from app.agents import registry
from app.config import settings


@dataclass
class PlanRunResult:
    outcomes: dict[int, dict] = field(default_factory=dict)
    statuses: dict[int, str] = field(default_factory=dict)
    blocked: list[dict] = field(default_factory=list)

    def all_finished(self) -> bool:
        return all(s in ("COMPLETED", "PARTIAL") for s in self.statuses.values())

    def successful(self) -> dict[int, dict]:
        return {
            aid: data
            for aid, data in self.outcomes.items()
            if self.statuses.get(aid) in ("COMPLETED", "PARTIAL")
        }


def _status_for(outcome_dict: dict) -> str:
    status = str((outcome_dict or {}).get("status") or "FAILED")
    return {
        "COMPLETED": "COMPLETED",
        "PARTIAL": "PARTIAL",
        "BLOCKED": "BLOCKED",
        "FAILED": "FAILED",
    }.get(status, "FAILED")


def _dependencies(row) -> list[str]:
    try:
        return [str(d) for d in json.loads(row.dependencies_json or "[]")]
    except ValueError:
        return []


def _run_one(
    *,
    assignment_id: int,
    task_id: int,
    canonical: str,
    knowledge,
    llm_scope,
    provider: str,
    model: str,
    lease_guard,
    is_cancelled,
    diff: str,
) -> dict:
    """Execute one assignment in its own session (thread-safe)."""
    from app.agents import runtime as _runtime
    from app.db.database import SessionLocal
    from app.db.models import AgentAssignment, Task

    session = SessionLocal()
    try:
        row = session.query(AgentAssignment).filter(AgentAssignment.id == assignment_id).first()
        task = session.query(Task).filter(Task.id == task_id).first()
        if row is None or task is None:
            return {"status": "FAILED", "error": "assignment or task disappeared"}
        row.status = "RUNNING"
        try:
            session.commit()
        except Exception:
            session.rollback()
        if llm_scope is not None:
            with llm_scope:
                outcome = _runtime.run_assignment(
                    session,
                    task=task,
                    assignment_row=row,
                    knowledge=knowledge,
                    canonical=canonical,
                    llm_scope=llm_scope,
                    provider=provider,
                    model=model,
                    lease_guard=lease_guard,
                    is_cancelled=is_cancelled,
                    diff=diff,
                )
        else:
            outcome = _runtime.run_assignment(
                session,
                task=task,
                assignment_row=row,
                knowledge=knowledge,
                canonical=canonical,
                llm_scope=None,
                provider=provider,
                model=model,
                lease_guard=lease_guard,
                is_cancelled=is_cancelled,
                diff=diff,
            )
        payload = outcome.to_dict()
        try:
            row.status = _status_for(payload)
            row.error = (outcome.error or "")[:1000]
            session.commit()
        except Exception:
            session.rollback()
        return payload
    except Exception as exc:
        try:
            session.rollback()
        except Exception:
            pass
        return {
            "status": "FAILED",
            "error": f"{type(exc).__name__}: {exc}"[:500],
        }
    finally:
        session.close()


def run_plan(
    db,
    *,
    task,
    rows: list,
    canonical: str,
    knowledge,
    llm_scope=None,
    provider: str = "",
    model: str = "",
    lease_guard=None,
    is_cancelled=None,
    diff: str = "",
) -> PlanRunResult:
    """Run every assignment in dependency order. Never raises out."""
    result = PlanRunResult()
    by_key = {str(r.dedupe_key): r for r in rows}
    by_id = {int(r.id): r for r in rows}
    for row in rows:
        if str(row.status) in ("COMPLETED", "PARTIAL", "FAILED", "BLOCKED"):
            result.statuses[int(row.id)] = str(row.status)
            result.outcomes[int(row.id)] = {
                "status": str(row.status),
                "agent_type": row.agent_type,
                "report": {"status": str(row.status)},
            }

    pending = [r for r in rows if int(r.id) not in result.statuses]
    parallelism = max(1, int(settings.MULTI_AGENT_PARALLELISM))
    allow_parallel_writes = bool(int(settings.MULTI_AGENT_PARALLEL_WRITES or 0))

    def _deps_ready(row) -> tuple[bool, str]:
        for dep_key in _dependencies(row):
            dep = by_key.get(dep_key)
            if dep is None:
                continue  # a removed step can never block the run
            state = result.statuses.get(int(dep.id))
            if state is None:
                return False, ""
            if state not in ("COMPLETED", "PARTIAL"):
                return False, f"dependency {dep.agent_type} ended {state}"
        return True, ""

    while pending:
        runnable: list = []
        for row in list(pending):
            ready, why = _deps_ready(row)
            if ready:
                runnable.append(row)
                continue
            if why:
                row.status = "BLOCKED"
                row.error = why[:500]
                try:
                    db.commit()
                except Exception:
                    db.rollback()
                result.statuses[int(row.id)] = "BLOCKED"
                result.blocked.append(
                    {
                        "assignment_id": int(row.id),
                        "agent_type": row.agent_type,
                        "reason": why,
                    }
                )
                pending.remove(row)
        if not runnable:
            if pending:
                for row in pending:
                    row.status = "BLOCKED"
                    row.error = "dependency cycle or unresolvable dependency"
                    result.statuses[int(row.id)] = "BLOCKED"
                    result.blocked.append(
                        {
                            "assignment_id": int(row.id),
                            "agent_type": row.agent_type,
                            "reason": "unresolvable dependency",
                        }
                    )
                try:
                    db.commit()
                except Exception:
                    db.rollback()
                pending = []
            break

        readonly = [r for r in runnable if not registry.get(r.agent_type).modifying]
        writable = [r for r in runnable if registry.get(r.agent_type).modifying]

        if writable and not allow_parallel_writes:
            batch: list = readonly + ([writable[0]] if writable else [])
        else:
            batch = runnable
        if len(batch) > parallelism:
            batch = batch[:parallelism]

        def _invoke(row):
            return int(row.id), _run_one(
                assignment_id=int(row.id),
                task_id=int(task.id),
                canonical=canonical,
                knowledge=knowledge,
                llm_scope=llm_scope,
                provider=provider,
                model=model,
                lease_guard=lease_guard,
                is_cancelled=is_cancelled,
                diff=diff,
            )

        if len(batch) > 1:
            with ThreadPoolExecutor(max_workers=len(batch)) as pool:
                for assignment_id, payload in pool.map(_invoke, batch):
                    result.outcomes[assignment_id] = payload
                    result.statuses[assignment_id] = _status_for(payload)
        else:
            for row in batch:
                assignment_id, payload = _invoke(row)
                result.outcomes[assignment_id] = payload
                result.statuses[assignment_id] = _status_for(payload)

        done_ids = {int(r.id) for r in batch}
        pending = [r for r in pending if int(r.id) not in done_ids]
        try:
            db.expire_all()
        except Exception:
            pass
    _ = by_id
    return result
