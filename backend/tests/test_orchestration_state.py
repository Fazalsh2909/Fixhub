"""Orchestration lifecycle: declared edges, transactional CAS, idempotency."""
import pytest

from app.db.models import Task
from app.orchestration import state_machine as sm


def _task(db, **kw):
    row = Task(repository="acme/app", trigger_type="issue", status="RUNNING", **kw)
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


def test_get_or_create_is_idempotent(db):
    task = _task(db)
    first = sm.get_or_create(db, task.id)
    second = sm.get_or_create(db, task.id)
    assert first.id == second.id
    assert first.status == "RECEIVED"


def test_illegal_transitions_are_rejected():
    with pytest.raises(sm.TransitionError):
        sm.validate_transition("RECEIVED", "COMPLETED")
    with pytest.raises(sm.TransitionError):
        sm.validate_transition("COMPLETED", "AGENTS_RUNNING")


def test_legal_transition_is_allowed():
    sm.validate_transition("RECEIVED", "ORCHESTRATING")
    sm.validate_transition("AGENTS_RUNNING", "AGENT_REVIEW")
    sm.validate_transition("VERIFICATION_FAILED", "REVISION_REQUIRED")


def test_transition_is_compare_and_set(db):
    task = _task(db)
    run = sm.get_or_create(db, task.id)
    assert sm.transition(db, run, "ORCHESTRATING", expect={"RECEIVED"}) is True
    # A stale caller that still expects RECEIVED must lose.
    assert sm.transition(db, run, "PLANNED", expect={"RECEIVED"}) is False
    db.refresh(run)
    assert run.status == "ORCHESTRATING"


def test_same_status_transition_is_idempotent(db):
    task = _task(db)
    run = sm.get_or_create(db, task.id)
    assert sm.transition(db, run, "ORCHESTRATING", expect={"RECEIVED"}) is True
    assert sm.transition(db, run, "ORCHESTRATING", expect={"RECEIVED"}) is True


def test_terminal_transition_records_finish_time(db):
    task = _task(db)
    run = sm.get_or_create(db, task.id)
    sm.transition(db, run, "ORCHESTRATING", expect={"RECEIVED"})
    sm.transition(db, run, "FAILED", expect={"ORCHESTRATING"}, error="boom")
    db.refresh(run)
    assert run.status == "FAILED"
    assert run.error == "boom"
    assert run.finished_at is not None


def test_task_status_mapping_never_invents_a_running_state():
    assert sm.task_status_for("NEEDS_HUMAN") == "NEEDS_REVIEW"
    assert sm.task_status_for("FAILED") == "FAILED"
    assert sm.task_status_for("READY_FOR_PR") == "RUNNING"
    assert sm.task_status_for("PR_OPENED") == "AWAITING_CI"


def test_snapshot_is_serialisable(db):
    task = _task(db)
    run = sm.get_or_create(db, task.id)
    snap = sm.snapshot(run)
    assert snap["task_id"] == task.id
    assert snap["status"] == "RECEIVED"
    assert isinstance(snap["started_at"], str)
