"""Run the reviewers and persist what they found.

A reviewer is a normal agent run with a read-only tool set and an assignment of
its own. That is what makes the review auditable — who reviewed what, at which
base commit, with which verdict — and what makes self-review structurally
impossible rather than merely discouraged.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field

from app.agents import registry
from app.agents.contracts import ReviewReport, Scope
from app.agent_reviews import policies as review_policies
from app.agent_reviews import schemas as review_schemas
from app.orchestration import assignments as _assignments


@dataclass
class ReviewOutcome:
    review: ReviewReport = field(default_factory=ReviewReport)
    reviewer_runs: list[int] = field(default_factory=list)
    assignment_ids: list[int] = field(default_factory=list)
    verdicts: list[dict] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "review": self.review.to_dict(),
            "reviewer_runs": list(self.reviewer_runs),
            "assignment_ids": list(self.assignment_ids),
            "verdicts": list(self.verdicts),
        }


def _all_paths_scope() -> Scope:
    return Scope(
        allowed_paths=("**",),
        forbidden_paths=(".git/**",),
        forbidden_actions=("push_to_remote", "create_pull_request", "rotate_secrets"),
    )


def run_reviews(
    db,
    *,
    task,
    orchestration_id: int | None,
    canonical: str,
    knowledge,
    base_commit: str,
    round_no: int,
    profile,
    llm_scope=None,
    provider: str = "",
    model: str = "",
    lease_guard=None,
    is_cancelled=None,
    diff: str = "",
    reviewers: list[str] | None = None,
) -> ReviewOutcome:
    """Execute every required reviewer for one round and merge the verdicts."""
    from app.agents import runtime as _runtime
    from app.db.models import AgentReview
    from app.workspaces import manager as _ws_manager

    # A reviewer must judge the tree as it is NOW (patches already integrated),
    # never the pre-integration snapshot a previous round left behind.
    try:
        _ws_manager.prepare_snapshot(canonical, task_id=int(task.id), rebuild=True)
    except Exception:
        pass

    outcome = ReviewOutcome()
    agents = reviewers or review_policies.reviewer_agents(profile)
    reviews: list[ReviewReport] = []
    for agent_type in agents:
        registry.validate_agent_type(agent_type)
        row = _assignments.create(
            db,
            task_id=int(task.id),
            orchestration_id=orchestration_id,
            agent_type=agent_type,
            objective=review_schemas.review_objective(
                knowledge, reviewer_agent=agent_type
            ),
            scope=_all_paths_scope(),
            acceptance=(
                "The integrated diff is inspected, not the author's summary",
                "The verdict is a structured JSON block with findings",
            ),
            base_commit=base_commit,
            tag=f"review-{int(round_no)}",
        )
        outcome.assignment_ids.append(int(row.id))
        row.status = "RUNNING"
        try:
            db.commit()
        except Exception:
            db.rollback()
        result = _runtime.run_assignment(
            db,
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
        outcome.reviewer_runs.append(int(result.run_id))
        try:
            row.status = result.status
            db.commit()
        except Exception:
            db.rollback()
        parsed = review_schemas.parse_review(result.report.summary)
        if parsed is None:
            parsed = review_schemas.missing_verdict(agent_type)
        parsed.reviewer_agent = agent_type
        reviews.append(parsed)
        try:
            db.add(
                AgentReview(
                    task_id=int(task.id),
                    agent_run_id=None,
                    reviewer_run_id=int(result.run_id) or None,
                    assignment_id=int(row.id),
                    round=int(round_no),
                    decision=parsed.decision[:24],
                    findings_json=json.dumps(
                        [f.to_dict() for f in parsed.findings]
                    )[:12000],
                    notes=(parsed.summary or "")[:2000],
                )
            )
            db.commit()
        except Exception:
            db.rollback()
        outcome.verdicts.append(
            {
                "agent": agent_type,
                "run_id": int(result.run_id),
                "decision": parsed.decision,
                "findings": len(parsed.findings),
            }
        )

    outcome.review = review_policies.merge(reviews)
    try:
        db.add(
            AgentReview(
                task_id=int(task.id),
                agent_run_id=None,
                reviewer_run_id=None,
                assignment_id=None,
                round=int(round_no),
                decision=outcome.review.decision[:24],
                findings_json=json.dumps(
                    [f.to_dict() for f in outcome.review.findings]
                )[:12000],
                notes=("merged: " + (outcome.review.summary or ""))[:2000],
            )
        )
        db.commit()
    except Exception:
        db.rollback()
    return outcome
