"""The orchestrator: plan → delegate → review → verify → hand off.

This module never publishes. It stops at READY_FOR_PR and returns an outcome;
`tasks/service.py` applies the same `AUTO_PUBLISH` gate and the same human
approval path that the single-agent flow uses, so there is exactly one
publication path and one set of security checks.

A run always ends explicitly: READY_FOR_PR, NEEDS_HUMAN, FAILED, BLOCKED or
CANCELLED, with the reason persisted on the orchestration row.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field

from app.agent_reviews import policies as review_policies
from app.agent_reviews import service as review_service
from app.agents import context as agent_context
from app.agents import events as agent_events
from app.agents import registry as agent_registry
from app.agents import routing as _routing
from app.agents import runtime as agent_runtime
from app.agents.contracts import CommandEvidence, ExecutionPlanSpec, Scope
from app.config import settings
from app.orchestration import assignments as _assignments
from app.orchestration import planner as _planner
from app.orchestration import policies as _policies
from app.orchestration import scheduler as _scheduler
from app.orchestration import state_machine as _state
from app.verification import runner as _verification
from app.workspaces import integration as _integration

READY = "READY_FOR_PR"
NEEDS_HUMAN = "NEEDS_HUMAN"
FAILED = "FAILED"
BLOCKED = "BLOCKED"
CANCELLED = "CANCELLED"


@dataclass
class OrchestrationOutcome:
    status: str = FAILED
    summary: str = ""
    error: str = ""
    changed_files: list[str] = field(default_factory=list)
    verification: dict = field(default_factory=dict)
    plan_version: int = 0
    revision_rounds: int = 0
    details: dict = field(default_factory=dict)

    def to_task_result(self) -> dict:
        """Shape expected by `tasks/service.py`."""
        base: dict = {
            "status": self.status,
            "summary": self.summary,
            "orchestrated": True,
            "changed_files": list(self.changed_files),
            "plan_version": self.plan_version,
            "revision_rounds": self.revision_rounds,
            "verification": {
                "passed": bool(self.verification.get("passed")),
                "failures": list(self.verification.get("failures") or []),
            },
        }
        if self.error:
            base["error"] = self.error
        return base

    def to_dict(self) -> dict:
        return {
            "status": self.status,
            "summary": self.summary,
            "error": self.error,
            "changed_files": list(self.changed_files),
            "verification": self.verification,
            "plan_version": self.plan_version,
            "revision_rounds": self.revision_rounds,
            "details": self.details,
        }


def build_knowledge(db, task, path: str, ctx) -> agent_context.TaskKnowledge:
    """Compact knowledge shared by every agent, derived from the real task."""
    knowledge = agent_context.TaskKnowledge(
        task_id=int(task.id),
        repository=str(task.repository or ""),
        trigger_type=str(task.trigger_type or "issue"),
        default_branch=str(getattr(ctx, "default_branch", "") or "main"),
        base_commit=str(getattr(ctx, "base_commit", "") or ""),
        issue_number=task.issue_number,
        issue_title=str(task.issue_title or ""),
        issue_body=str(task.issue_body or ""),
        ci_job=str(task.ci_job or ""),
        ci_workflow=str(task.ci_workflow or ""),
        ci_sha=str(task.ci_sha or ""),
        ci_url=str(task.ci_url or ""),
        repair_attempt=int(task.ci_attempt_count or 0),
    )
    ci = getattr(ctx, "ci", None)
    if ci is not None:
        from app.agent import context as _single_ctx

        logs = str(getattr(ci, "failure_logs", "") or "")
        knowledge.failure_signal = _single_ctx.failure_signal(logs)[:400]
        knowledge.failure_logs = _single_ctx.clip_logs(logs, 4000)
    if not knowledge.failure_logs and task.ci_excerpt:
        knowledge.failure_logs = str(task.ci_excerpt or "")[:4000]
    if path:
        try:
            knowledge.changed_files = tuple(_integration.changed_files(path)[:60])
        except Exception:
            knowledge.changed_files = ()
    return knowledge


def _persist_plan(db, *, task_id: int, orchestration_id: int | None, plan, run) -> int:
    """Store the plan as a new version and return that version."""
    from app.db.models import ExecutionPlan

    latest = (
        db.query(ExecutionPlan)
        .filter(ExecutionPlan.task_id == int(task_id))
        .order_by(ExecutionPlan.version.desc())
        .first()
    )
    version = int(latest.version) + 1 if latest else 1
    db.add(
        ExecutionPlan(
            task_id=int(task_id),
            orchestration_id=orchestration_id,
            version=version,
            plan_json=json.dumps(plan.to_dict())[:60000],
            status="ACTIVE",
        )
    )
    try:
        db.commit()
    except Exception:
        db.rollback()
    try:
        run.plan_version = version
        db.commit()
    except Exception:
        db.rollback()
    return version


def _latest_plan(db, task_id: int):
    from app.db.models import ExecutionPlan

    try:
        return (
            db.query(ExecutionPlan)
            .filter(ExecutionPlan.task_id == int(task_id))
            .order_by(ExecutionPlan.version.desc())
            .first()
        )
    except Exception:
        return None


def _scopes_for(rows) -> list[Scope]:
    """Scopes that authorise changes: modifying assignments only.

    A reviewer's scope is deliberately broad (it must be able to read the whole
    diff); including it here would let any path pass the allowed-path check and
    silently disable that gate.
    """
    scopes: list[Scope] = []
    for row in rows:
        try:
            if not agent_runtime.registry.get(row.agent_type).modifying:
                continue
        except Exception:
            continue
        scope = agent_runtime.registry_contract(row).scope
        if scope not in scopes:
            scopes.append(scope)
    return scopes


def _commands_from(outcomes: dict) -> list[CommandEvidence]:
    out: list[CommandEvidence] = []
    seen: set[str] = set()
    for payload in (outcomes or {}).values():
        report = (payload or {}).get("report") or {}
        for item in report.get("commands") or ():
            try:
                evidence = CommandEvidence.from_dict(item)
            except Exception:
                continue
            key = evidence.command
            if key in seen:
                continue
            seen.add(key)
            out.append(evidence)
    return out


def _patch_for(db, assignment_id: int) -> tuple[str, str, str]:
    """(artifact_ref text, checksum, agent_type) for an assignment's latest patch."""
    from app.agents import artifacts
    from app.db.models import AgentArtifact, AgentRun

    run = (
        db.query(AgentRun)
        .filter(AgentRun.assignment_id == int(assignment_id))
        .order_by(AgentRun.id.desc())
        .first()
    )
    if run is None or not run.patch_sha256:
        return "", "", str(getattr(run, "agent_type", "") or "")
    artifact = (
        db.query(AgentArtifact)
        .filter(
            AgentArtifact.agent_run_id == int(run.id),
            AgentArtifact.artifact_type == "patch",
        )
        .order_by(AgentArtifact.id.desc())
        .first()
    )
    if artifact is None:
        return "", "", str(run.agent_type or "")
    try:
        text = artifacts.read_text(
            artifact.storage_ref, expected_checksum=artifact.checksum
        )
    except Exception:
        return "", "", str(run.agent_type or "")
    return text, artifact.checksum, str(run.agent_type or "")


def _integrate(db, *, rows, canonical: str, applied: set[int]) -> dict:
    """Apply each not-yet-integrated modifying patch, in plan order."""
    applied_now: list[dict] = []
    for row in rows:
        try:
            if not agent_registry.get(row.agent_type).modifying:
                continue
        except Exception:
            continue
        if int(row.id) in applied:
            continue
        text, checksum, agent_type = _patch_for(db, int(row.id))
        if not text:
            # Nothing to integrate (yet). It is deliberately NOT marked applied:
            # a reassigned agent has not run when the round starts, and its
            # first patch must still be integrated when it appears.
            continue
        scope = agent_runtime.registry_contract(row).scope
        result = _integration.apply_patch(canonical, text, scope=scope)
        if not result.ok:
            return {
                "status": "conflict",
                "assignment_id": int(row.id),
                "agent_type": agent_type or row.agent_type,
                "reason": result.reason,
                "error": result.error,
                "applied": applied_now,
            }
        applied.add(int(row.id))
        applied_now.append(
            {
                "assignment_id": int(row.id),
                "agent_type": agent_type or row.agent_type,
                "files": result.files,
                "checksum": checksum,
            }
        )
    return {
        "status": "ok",
        "applied": applied_now,
        "files": _integration.changed_files(canonical),
    }


@dataclass
class _RevisionRoute:
    """Where one revision was routed, or why it could not be."""

    ok: bool = False
    assignment: object | None = None
    decision: object | None = None
    mode: str = ""
    reason: str = ""

    @property
    def attestation(self) -> bool:
        return bool(getattr(self.decision, "requires_attestation", False))


def _review_route(review) -> "_routing.RouteDecision":
    """Route the review's first actionable finding, using its full context."""
    findings = list(getattr(review, "findings", ()) or ())
    chosen = next((f for f in findings if getattr(f, "blocking", False)), None)
    if chosen is None and findings:
        chosen = findings[0]
    if chosen is not None:
        return _routing.route(_routing.FindingContext.from_review_finding(chosen))
    return _routing.route(
        _routing.FindingContext.from_text(
            "review requested a revision without a finding",
            str(getattr(review, "summary", "") or ""),
            category="review",
        )
    )


def _verification_route(verification) -> "_routing.RouteDecision":
    """Route a failed verification from its first concrete failure."""
    failures = list(getattr(verification, "failures", ()) or ())
    if failures:
        return _routing.route(_routing.FindingContext.from_check(failures[0]))
    return _routing.route(
        _routing.FindingContext.from_text(
            "mandatory verification failed",
            str(getattr(verification, "status", "") or ""),
            category="correctness",
        )
    )


def _reassign(
    db,
    *,
    task,
    orchestration_id: int,
    actor: str,
    decision,
    feedback: list[str],
    revision: int,
    base_commit: str,
    profile,
):
    """Create the one bounded reassignment the policy allows for this round."""
    from app.agents.contracts import Scope

    scope_spec = _planner.scope_for(actor, profile)
    scope = Scope(
        allowed_paths=tuple(scope_spec.get("allowed_paths") or ("**",)),
        forbidden_paths=tuple(
            dict.fromkeys(
                (".git/**", *(scope_spec.get("forbidden_paths") or ()))
            )
        ),
        forbidden_actions=tuple(scope_spec.get("forbidden_actions") or ()),
    )
    detail = feedback[0][:1200] if feedback else ""
    objective = (
        f"Reassigned revision {int(revision)}: {decision.owner} owns this "
        f"finding ({decision.reason}). Change only what the finding requires. "
        f"{detail}"
    )[:4000]
    return _assignments.create(
        db,
        task_id=int(task.id),
        orchestration_id=orchestration_id,
        agent_type=actor,
        objective=objective,
        scope=scope,
        acceptance=_planner.acceptance_for(actor),
        base_commit=base_commit,
        revision=int(revision),
        tag=f"reassign-r{int(revision)}",
    )


def _route_revision(
    db,
    *,
    task,
    rows,
    profile,
    decision,
    feedback: list[str],
    revision: int,
    base_commit: str,
    orchestration_id: int,
) -> _RevisionRoute:
    """Send a revision to the specialist that owns the finding, or refuse.

    There is no fallback to "the last modifying assignment": re-opening an
    unrelated specialist would attribute the fix to an agent that does not own
    the problem. When the owner's implementer is not part of the plan the
    revision is either a bounded, explicitly recorded reassignment or an
    escalation that asks for replanning.
    """
    actor = str(getattr(decision, "actor", "") or "")
    try:
        agent_registry.get(actor)
    except Exception:
        return _RevisionRoute(
            decision=decision,
            reason=(
                f"revision_routing_failed: {actor or 'no actor'} is not a "
                "registered agent; the plan must be rebuilt"
            ),
        )
    if not agent_registry.get(actor).modifying:
        return _RevisionRoute(
            decision=decision,
            reason=(
                f"revision_routing_failed: {actor} cannot modify code, so the "
                "finding cannot be revised by it; replanning is required"
            ),
        )
    target = next((r for r in rows if str(r.agent_type) == actor), None)
    mode = "assigned"
    if target is None:
        if not _policies.reassign_allowed():
            return _RevisionRoute(
                decision=decision,
                reason=(
                    f"revision_required_specialist_unavailable: "
                    f"{decision.owner} owns this finding, {actor} is not part of "
                    "the plan, and bounded reassignment is disabled "
                    "(MULTI_AGENT_REASSIGN=0); replanning is required"
                ),
            )
        if len(rows) >= _policies.max_assignments():
            return _RevisionRoute(
                decision=decision,
                reason=(
                    f"revision_required_specialist_unavailable: "
                    f"{decision.owner} owns this finding and {actor} is not part "
                    f"of the plan; the assignment cap "
                    f"({_policies.max_assignments()}) leaves no room for a "
                    "bounded reassignment, so replanning is required"
                ),
            )
        target = _reassign(
            db,
            task=task,
            orchestration_id=orchestration_id,
            actor=actor,
            decision=decision,
            feedback=feedback,
            revision=revision,
            base_commit=base_commit,
            profile=profile,
        )
        rows.append(target)
        mode = "reassigned"
    if not _assignments.reset_for_revision(
        db, target, revision=int(revision), error="; ".join(feedback[:3])
    ):
        return _RevisionRoute(
            decision=decision,
            reason=(
                f"revision_routing_failed: {actor} could not be re-opened for "
                "another attempt; replanning is required"
            ),
        )
    return _RevisionRoute(
        ok=True,
        assignment=target,
        decision=decision,
        mode=mode + ("+attestation" if decision.requires_attestation else ""),
    )


def _emit_revision_route(
    db, *, task_id: int, route: _RevisionRoute, feedback: list[str]
) -> None:
    """Record why the revision went where it went (auditable, not inferred)."""
    decision = route.decision
    agent_events.emit(
        db,
        task_id=int(task_id),
        type_="REVISION_ROUTED",
        data={
            "owner": str(getattr(decision, "owner", "")),
            "actor": str(getattr(decision, "actor", "")),
            "mode": route.mode,
            "assignment_id": int(getattr(route.assignment, "id", 0) or 0),
            "requires_attestation": bool(getattr(decision, "requires_attestation", False)),
            "reason": str(getattr(decision, "reason", ""))[:400],
            "signals": list(getattr(decision, "signals", ()) or ())[:12],
            "scores": {
                str(k): int(v)
                for k, v in (getattr(decision, "scores", ()) or ())
            },
            "feedback": list(feedback[:3]),
        },
    )


def _reviewer_set(profile, required) -> list[str]:
    """Reviewers for the next round, including any demanded attestation."""
    agents = list(review_policies.reviewer_agents(profile))
    for agent in ("security_reviewer", "code_reviewer"):
        if agent in (required or ()) and agent not in agents:
            agents.insert(0, agent)
    return agents


def _escalate(db, run, *, reason: str) -> OrchestrationOutcome:
    _state.transition(
        db,
        run,
        NEEDS_HUMAN,
        expect=set(_state.STATES) - _state.TERMINAL_STATES,
        error=reason,
    )
    agent_events.emit(
        db,
        task_id=int(run.task_id),
        type_="ESCALATED",
        data={"reason": reason[:600]},
    )
    return OrchestrationOutcome(
        status=NEEDS_HUMAN,
        summary=reason[:1000],
        error=reason[:1000],
        revision_rounds=int(run.revision_rounds or 0),
    )


def _cancelled(is_cancelled) -> bool:
    try:
        return bool(is_cancelled and is_cancelled())
    except Exception:
        return False


def _outcome_for_run(run) -> OrchestrationOutcome:
    if run.status == "COMPLETED":
        return OrchestrationOutcome(status="COMPLETED", summary="already completed")
    return OrchestrationOutcome(
        status=FAILED, error=str(run.error or "orchestration already finished")
    )


def run_multi_agent(
    db,
    *,
    task,
    path: str,
    ctx,
    llm_scope=None,
    lease_guard=None,
    is_cancelled=None,
    provider: str = "",
    model: str = "",
    auto_publish: bool | None = None,
    repair: bool = False,
) -> OrchestrationOutcome:
    """Run the whole multi-agent pipeline for one claimed task."""
    from app.sandbox.backend import active_backend_name

    # Firecracker: every agent workspace gets its OWN microVM (see
    # sandbox/firecracker.vm_id_fields). That path is implemented but not yet
    # verified on real KVM hardware, so it is gated off by default and requires
    # an explicit flag plus a host preflight. Never silently downgrade to the
    # host backend: refuse instead.
    if active_backend_name() == "firecracker":
        if not bool(int(getattr(settings, "MULTI_AGENT_FIRECRACKER", 0) or 0)):
            return OrchestrationOutcome(
                status=BLOCKED,
                error=(
                    "multi-agent execution on the firecracker backend is gated "
                    "off (MULTI_AGENT_FIRECRACKER=0): it needs one microVM per "
                    "agent workspace and is not yet verified on a real KVM "
                    "host. Use SANDBOX_BACKEND=host, run single-agent mode, or "
                    "enable the flag on a host that passed the real-VM suite "
                    "(docs/operations/multi-agent.md)."
                ),
            )
        from app.sandbox import firecracker as _firecracker

        ready, why = _firecracker.agent_vm_preflight()
        if not ready:
            return OrchestrationOutcome(
                status=BLOCKED,
                error=f"multi-agent firecracker preflight failed: {why}",
            )

    try:
        task.execution_mode = "multi"
        db.commit()
    except Exception:
        db.rollback()

    run = _state.get_or_create(db, int(task.id))
    if run.status in _state.TERMINAL_STATES:
        return _outcome_for_run(run)
    resumed = run.status not in ("RECEIVED", "NEEDS_HUMAN", "ORCHESTRATING")
    if repair:
        try:
            run.repair_rounds = int(run.repair_rounds or 0) + 1
            db.commit()
        except Exception:
            db.rollback()

    if resumed:
        # A previous worker died (or a human requeued the task): keep the
        # persisted plan, assignments, patches and verification attempts, and
        # re-dispatch only what is still unfinished.
        previous = str(run.status)
        if not _state.resume(db, run):
            return _escalate(
                db, run, reason=f"orchestration could not resume from {previous}"
            )
        agent_events.emit(
            db,
            task_id=int(task.id),
            type_="ORCHESTRATION_RESUMED",
            data={
                "from": previous,
                "revision_rounds": int(run.revision_rounds or 0),
            },
        )
    elif not _state.transition(
        db, run, "ORCHESTRATING", expect={"RECEIVED", "NEEDS_HUMAN"}
    ):
        return _escalate(
            db, run, reason=f"orchestration could not start from {run.status}"
        )

    knowledge = build_knowledge(db, task, path, ctx)
    profile = _planner.classify(task, knowledge)
    persisted = _latest_plan(db, int(task.id))
    version = int(getattr(persisted, "version", 0) or 0)
    plan = None
    if resumed and persisted is not None:
        try:
            plan = ExecutionPlanSpec.from_dict(json.loads(persisted.plan_json or "{}"))
            plan.validate()
        except Exception:
            plan = None
    if plan is None:
        plan = _planner.build_plan(
            task,
            knowledge,
            profile=profile,
            planner=str(settings.MULTI_AGENT_PLANNER or "policy").lower(),
        )
        version = _persist_plan(
            db, task_id=int(task.id), orchestration_id=int(run.id), plan=plan, run=run
        )
        agent_events.emit(
            db,
            task_id=int(task.id),
            type_="PLAN_CREATED",
            data={
                "version": version,
                "kind": profile.kind,
                "complexity": profile.complexity,
                "security_sensitive": profile.security_sensitive,
                "steps": [
                    {
                        "agent": s.agent_type,
                        "key": s.key,
                        "depends_on": list(s.depends_on),
                    }
                    for s in plan.steps
                ],
                "skipped": list(plan.skipped),
            },
        )
    knowledge.plan_summary = plan.notes
    _state.transition(db, run, "PLANNED", expect={"ORCHESTRATING"})

    rows = _assignments.materialise(
        db,
        task_id=int(task.id),
        orchestration_id=int(run.id),
        plan=plan,
        base_commit=knowledge.base_commit,
    )[: _policies.max_assignments()]
    _state.transition(db, run, "AGENTS_RUNNING", expect={"PLANNED"})

    max_revisions = _policies.max_revisions()
    attempt = int(run.revision_rounds or 0)
    applied: set[int] = set()
    last_review = None
    last_outcomes: dict = {}
    # Reviewers demanded by routing (a security finding requires the security
    # reviewer to attest the fix, even on a task that did not plan for one).
    required_reviewers: set[str] = set()

    while True:
        if _cancelled(is_cancelled):
            _state.transition(
                db, run, "FAILED", expect={"AGENTS_RUNNING"}, error="cancelled by user"
            )
            return OrchestrationOutcome(status=CANCELLED, summary="cancelled by user")

        plan_result = _scheduler.run_plan(
            db,
            task=task,
            rows=rows,
            canonical=path,
            knowledge=knowledge,
            llm_scope=llm_scope,
            provider=provider,
            model=model,
            lease_guard=lease_guard,
            is_cancelled=is_cancelled,
            diff=_integration.workspace_diff(path),
        )
        # Commands proved in an earlier round stay evidence: a revision round
        # must not erase what a completed assignment already executed.
        last_outcomes.update(plan_result.outcomes)
        for assignment_id, payload in plan_result.outcomes.items():
            status = plan_result.statuses.get(assignment_id, "")
            if status in ("FAILED", "BLOCKED"):
                knowledge.add_fact(
                    f"{payload.get('agent_type', 'agent')} ended {status}: "
                    f"{str(payload.get('error') or '')[:200]}"
                )
        if not plan_result.successful():
            reason = (
                "assignments could not run: "
                + "; ".join(b["reason"] for b in plan_result.blocked[:3])
                if plan_result.blocked
                else "no assignment produced a usable result"
            )
            return _escalate(db, run, reason=reason)

        if run.status == "AGENTS_RUNNING":
            _state.transition(db, run, "AGENT_REVIEW", expect={"AGENTS_RUNNING"})

        integration = _integrate(db, rows=rows, canonical=path, applied=applied)
        if integration["status"] == "conflict":
            feedback = [
                f"patch could not be applied for {integration['agent_type']}: "
                f"{str(integration['error'])[:300]}"
            ]
            knowledge.review_findings = tuple(
                list(knowledge.review_findings) + feedback
            )[-10:]
            if attempt >= max_revisions:
                return _escalate(
                    db,
                    run,
                    reason="patch integration conflicted after the revision budget: "
                    + feedback[0][:500],
                )
            attempt += 1
            _state.transition(
                db,
                run,
                "REVISION_REQUIRED",
                expect={"AGENT_REVIEW"},
                revision_rounds=attempt,
            )
            route = _route_revision(
                db,
                task=task,
                rows=rows,
                profile=profile,
                decision=_routing.for_agent(
                    str(integration["agent_type"]),
                    reason="the patch it produced could not be applied",
                ),
                feedback=feedback,
                revision=attempt,
                base_commit=knowledge.base_commit,
                orchestration_id=int(run.id),
            )
            if not route.ok:
                return _escalate(db, run, reason=route.reason)
            # Re-integrate this assignment's NEW patch next round.
            applied.discard(int(route.assignment.id))
            _emit_revision_route(
                db, task_id=int(task.id), route=route, feedback=feedback
            )
            _state.transition(db, run, "AGENTS_RUNNING", expect={"REVISION_REQUIRED"})
            continue

        knowledge.changed_files = tuple(integration.get("files") or ())[:60]
        review_outcome = review_service.run_reviews(
            db,
            task=task,
            orchestration_id=int(run.id),
            canonical=path,
            knowledge=knowledge,
            base_commit=knowledge.base_commit,
            round_no=attempt + 1,
            profile=profile,
            reviewers=_reviewer_set(profile, required_reviewers),
            llm_scope=llm_scope,
            provider=provider,
            model=model,
            lease_guard=lease_guard,
            is_cancelled=is_cancelled,
            diff=_integration.workspace_diff(path),
        )
        last_review = review_outcome.review
        commands = _commands_from(plan_result.outcomes)
        decision, reason = _policies.decide(
            last_review,
            modified_files=knowledge.changed_files,
            revision_rounds=attempt,
            commands_run=len(commands),
            tests_passed=any(c.passed for c in commands),
            scope_compliant=last_review.scope_compliant,
        )
        agent_events.emit(
            db,
            task_id=int(task.id),
            type_="ORCHESTRATOR_DECISION",
            data={
                "decision": decision,
                "reason": reason[:600],
                "round": attempt + 1,
                "reviewer_decision": last_review.decision,
                "findings": len(last_review.findings),
            },
        )
        if decision == "APPROVE":
            _state.transition(
                db, run, "APPROVED_FOR_VERIFICATION", expect={"AGENT_REVIEW"}
            )
            changed = _integration.changed_files(path)
            if not changed:
                # Nothing was produced: hand back honestly so the existing
                # no-change outcome (issue COMPLETED / CI NEEDS_REVIEW) applies.
                # Verifying an empty diff would only manufacture a failure.
                _state.transition(
                    db, run, "READY_FOR_PR", expect={"APPROVED_FOR_VERIFICATION"}
                )
                return OrchestrationOutcome(
                    status=READY,
                    summary=(
                        last_review.summary if last_review else "no changes produced"
                    ),
                    changed_files=[],
                    plan_version=version,
                    revision_rounds=attempt,
                )

            _state.transition(
                db, run, "VERIFYING", expect={"APPROVED_FOR_VERIFICATION"}
            )
            verification = _verification.run(
                db,
                task=task,
                orchestration_id=int(run.id),
                canonical=path,
                scopes=_scopes_for(rows),
                base_commit=knowledge.base_commit,
                commands=_commands_from(last_outcomes),
                attempt=attempt + 1,
                trigger_type=str(task.trigger_type or "issue"),
            )
            if verification.passed:
                _state.transition(db, run, "READY_FOR_PR", expect={"VERIFYING"})
                return OrchestrationOutcome(
                    status=READY,
                    summary=(
                        last_review.summary
                        if last_review is not None and last_review.summary
                        else f"{profile.kind} handled by {len(rows)} assignment(s)"
                    )[:2000],
                    changed_files=changed,
                    verification=verification.to_dict(),
                    plan_version=version,
                    revision_rounds=attempt,
                    details={
                        "profile": profile.to_dict(),
                        "assignments": [
                            {
                                "id": int(r.id),
                                "agent": r.agent_type,
                                "status": r.status,
                            }
                            for r in rows
                        ],
                        "verification_report": verification.report_ref,
                        "reviewer_runs": list(review_outcome.reviewer_runs),
                    },
                )

            # A failed mandatory check can never reach READY_FOR_PR. It becomes a
            # bounded, targeted repair rather than an immediate dead end.
            failures = list(verification.summary.get("failures") or [])
            _state.transition(
                db,
                run,
                "VERIFICATION_FAILED",
                expect={"VERIFYING"},
                error="; ".join(failures)[:500],
            )
            agent_events.emit(
                db,
                task_id=int(task.id),
                type_="VERIFICATION_BLOCKED_PUBLICATION",
                data={"failures": failures, "report": verification.report_ref},
            )
            if attempt >= max_revisions:
                return _escalate(
                    db,
                    run,
                    reason=(
                        "mandatory verification failed, so nothing may be "
                        "published: " + "; ".join(failures)
                    )[:800],
                )
            attempt += 1
            feedback = verification.feedback() or [
                "verification failed; see the report artifact"
            ]
            knowledge.review_findings = tuple(
                list(knowledge.review_findings) + feedback
            )[-10:]
            route = _route_revision(
                db,
                task=task,
                rows=rows,
                profile=profile,
                decision=_verification_route(verification),
                feedback=feedback,
                revision=attempt,
                base_commit=knowledge.base_commit,
                orchestration_id=int(run.id),
            )
            if not route.ok:
                return _escalate(db, run, reason=route.reason)
            if route.attestation:
                required_reviewers.add("security_reviewer")
            applied.discard(int(route.assignment.id))
            _emit_revision_route(
                db, task_id=int(task.id), route=route, feedback=feedback
            )
            _state.transition(
                db,
                run,
                "REVISION_REQUIRED",
                expect={"VERIFICATION_FAILED"},
                revision_rounds=attempt,
            )
            _state.transition(db, run, "AGENTS_RUNNING", expect={"REVISION_REQUIRED"})
            continue
        if decision in ("ESCALATE", "REJECT"):
            return _escalate(db, run, reason=f"{decision}: {reason}"[:800])
        if attempt >= max_revisions:
            return _escalate(
                db,
                run,
                reason="revision budget exhausted without approval: " + reason[:500],
            )
        attempt += 1
        feedback = review_policies.consolidate(last_review.findings) or [reason]
        knowledge.review_findings = tuple(
            list(knowledge.review_findings) + feedback
        )[-10:]
        _state.transition(
            db,
            run,
            "REVISION_REQUIRED",
            expect={"AGENT_REVIEW"},
            revision_rounds=attempt,
        )
        route = _route_revision(
            db,
            task=task,
            rows=rows,
            profile=profile,
            decision=_review_route(last_review),
            feedback=feedback,
            revision=attempt,
            base_commit=knowledge.base_commit,
            orchestration_id=int(run.id),
        )
        if not route.ok:
            return _escalate(db, run, reason=route.reason)
        if route.attestation:
            required_reviewers.add("security_reviewer")
        applied.discard(int(route.assignment.id))
        _emit_revision_route(db, task_id=int(task.id), route=route, feedback=feedback)
        _state.transition(db, run, "AGENTS_RUNNING", expect={"REVISION_REQUIRED"})

    # Unreachable: every path through the orchestration loop returns explicitly.
    raise AssertionError("orchestration loop exited without a decision")


def mark_published(db, task_id: int, *, stage: str) -> None:
    """Advance the orchestration row when the task's publication stage changes.

    Publication is owned by `tasks/service.py`; this only keeps the inner state
    machine in step with it. Best effort: a failure here never changes the
    task's real outcome.
    """
    chains = {
        "awaiting_ci": ("PR_CREATING", "PR_OPENED", "CI_MONITORING"),
        "needs_review": ("PR_CREATING", "PR_OPENED"),
        "completed": ("PR_CREATING", "PR_OPENED", "COMPLETED"),
        "failed": ("FAILED",),
    }
    chain = chains.get(stage, ())
    try:
        run = _state.get_or_create(db, int(task_id))
    except Exception:
        return
    for step in chain:
        try:
            if not _state.transition(
                db, run, step, expect=set(_state.STATES) - _state.TERMINAL_STATES
            ):
                return
        except _state.TransitionError:
            return
        except Exception:
            db.rollback()
            return


def orchestration_view(db, task_id: int) -> dict:
    """Everything the API needs about a task's orchestration (read-only)."""
    from app.db.models import (
        AgentAssignment,
        AgentReview,
        AgentRun,
        ExecutionPlan,
        OrchestrationRun,
        VerificationRun,
    )

    run = (
        db.query(OrchestrationRun)
        .filter(OrchestrationRun.task_id == int(task_id))
        .first()
    )
    if run is None:
        return {"task_id": int(task_id), "enabled": False, "status": ""}
    plan = (
        db.query(ExecutionPlan)
        .filter(ExecutionPlan.task_id == int(task_id))
        .order_by(ExecutionPlan.version.desc())
        .first()
    )
    assignments = (
        db.query(AgentAssignment)
        .filter(AgentAssignment.task_id == int(task_id))
        .order_by(AgentAssignment.id.asc())
        .all()
    )
    runs = (
        db.query(AgentRun)
        .filter(AgentRun.task_id == int(task_id))
        .order_by(AgentRun.id.asc())
        .all()
    )
    reviews = (
        db.query(AgentReview)
        .filter(AgentReview.task_id == int(task_id))
        .order_by(AgentReview.id.asc())
        .all()
    )
    verification = (
        db.query(VerificationRun)
        .filter(VerificationRun.task_id == int(task_id))
        .order_by(VerificationRun.id.desc())
        .first()
    )
    return {
        "task_id": int(task_id),
        "enabled": True,
        "run": _state.snapshot(run),
        "plan": _load_json(plan.plan_json) if plan else {},
        "plan_version": int(plan.version) if plan else 0,
        "assignments": [_assignment_view(row) for row in assignments],
        "runs": [_run_view(row) for row in runs],
        "reviews": [_review_view(row) for row in reviews],
        "verification": _load_json(verification.summary_json) if verification else {},
        "verification_report": verification.report_ref if verification else "",
        "totals": _totals(runs),
    }


def _load_json(text: str) -> dict:
    try:
        value = json.loads(text or "{}")
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _assignment_view(row) -> dict:
    return {
        "id": row.id,
        "agent_type": row.agent_type,
        "status": row.status,
        "objective": (row.objective or "")[:1000],
        "scope": _load_json(row.scope_json),
        "acceptance_criteria": _load_json_array(row.acceptance_json),
        "dependencies": _load_json_array(row.dependencies_json),
        "budget": _load_json(row.budget_json),
        "revision": int(row.revision or 0),
        "base_commit": row.base_commit,
        "error": (row.error or "")[:500],
        "deadline_at": _iso(row.deadline_at),
    }


def _run_view(row) -> dict:
    return {
        "id": row.id,
        "assignment_id": row.assignment_id,
        "agent_type": row.agent_type,
        "role": row.role,
        "status": row.status,
        "provider": row.provider,
        "model": row.model,
        "attempt": int(row.attempt or 0),
        "started_at": _iso(row.started_at),
        "finished_at": _iso(row.finished_at),
        "latency_ms": int(row.latency_ms or 0),
        "model_calls": int(row.model_calls or 0),
        "tool_calls": int(row.tool_calls or 0),
        "commands_run": int(row.commands_run or 0),
        "input_tokens": row.input_tokens,
        "output_tokens": row.output_tokens,
        "total_tokens": row.total_tokens,
        "stop_reason": row.stop_reason,
        "summary": (row.summary or "")[:2000],
        "error": (row.error or "")[:500],
        "patch_sha256": row.patch_sha256,
    }


def _review_view(row) -> dict:
    return {
        "id": row.id,
        "round": int(row.round or 0),
        "assignment_id": row.assignment_id,
        "reviewer_run_id": row.reviewer_run_id,
        "decision": row.decision,
        "notes": (row.notes or "")[:1000],
        "findings": _load_json_array(row.findings_json),
        "created_at": _iso(row.created_at),
    }


def _totals(runs) -> dict:
    return {
        "runs": len(runs),
        "model_calls": sum(int(r.model_calls or 0) for r in runs),
        "tool_calls": sum(int(r.tool_calls or 0) for r in runs),
        "input_tokens": sum(int(r.input_tokens or 0) for r in runs),
        "output_tokens": sum(int(r.output_tokens or 0) for r in runs),
        "latency_ms": sum(int(r.latency_ms or 0) for r in runs),
    }


def _load_json_array(text: str) -> list:
    try:
        value = json.loads(text or "[]")
    except ValueError:
        return []
    return value if isinstance(value, list) else []


def _iso(value) -> str:
    from datetime import datetime, timezone

    if isinstance(value, datetime):
        return value.replace(tzinfo=value.tzinfo or timezone.utc).isoformat()
    return ""
