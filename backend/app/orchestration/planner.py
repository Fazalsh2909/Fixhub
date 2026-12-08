"""Classification and plan construction.

Classification is deterministic on purpose: it reads the trigger evidence
(the issue text, the CI signal, the failing workflow) and produces a profile
that can be re-derived and tested. Routing then follows `router.ROUTES`, with
the reason for every selected and skipped agent recorded in the plan.

`MULTI_AGENT_PLANNER=llm` lets the orchestrator propose a different plan from
the same profile. That proposal is validated against the registry and the
contracts, clamped to the assignment cap, and rejected outright if it omits a
reviewer — a model can shape the plan, never bypass the rules.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field, replace

from app.agents.contracts import ContractError, ExecutionPlanSpec, PlanStep
from app.agents.registry import exists as agent_exists
from app.orchestration import router

_SECURITY_TERMS = (
    "auth",
    "authorization",
    "authenticate",
    "session",
    "cookie",
    "csrf",
    "secret",
    "credential",
    "api key",
    "token",
    "encrypt",
    "oauth",
    "password",
    "permission",
    "privilege",
    "sandbox",
    "firecracker",
    "webhook signature",
    "path traversal",
    "injection",
    "xss",
    "ssrf",
)
_DOC_TERMS = ("readme", "documentation", "docs/", "typo", "docstring", "changelog")
_CI_TERMS = (
    ".github/workflows",
    "workflow",
    "yaml",
    "dockerfile",
    "docker build",
    "no such file or directory",
    "missing script",
    "npm err!",
    "setup-node",
    "setup-python",
    "actions/checkout",
    "cache",
    "matrix",
    "permission denied",
    "could not find a version",
    "no matching distribution",
    "command not found",
)
_APP_TERMS = (
    "assert",
    "assertionerror",
    "traceback (most recent call last)",
    "failed tests/",
    "failed tests\\",
    "expect(",
    "pytest",
    "typeerror",
    "valueerror",
    "attributeerror",
    "keyerror",
    "indexerror",
)
_FEATURE_TERMS = (
    "add support",
    "implement",
    "feature",
    "allow users",
    "new endpoint",
    "should be able to",
    "introduce",
)

_PATH_HINT = re.compile(r"(?<![\w/])((?:[\w.-]+/)+[\w.-]+\.[A-Za-z0-9]+)")


@dataclass
class TaskProfile:
    kind: str = "application_bug"
    trigger: str = "issue"
    complexity: str = "low"  # low | medium | high
    security_sensitive: bool = False
    documentation_only: bool = False
    file_hints: tuple[str, ...] = ()
    repair_round: int = 0
    signals: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict:
        return {
            "kind": self.kind,
            "trigger": self.trigger,
            "complexity": self.complexity,
            "security_sensitive": self.security_sensitive,
            "documentation_only": self.documentation_only,
            "file_hints": list(self.file_hints),
            "repair_round": self.repair_round,
            "signals": list(self.signals),
        }

    @classmethod
    def from_dict(cls, data: dict | None) -> "TaskProfile":
        payload = dict(data or {})
        payload["file_hints"] = tuple(payload.get("file_hints") or ())
        payload["signals"] = tuple(payload.get("signals") or ())
        known = set(cls.__dataclass_fields__)
        return cls(**{k: v for k, v in payload.items() if k in known})


def _evidence_text(task, knowledge) -> str:
    """Everything an operator would read first, in one lower-cased string."""
    parts = [
        str(getattr(task, "issue_title", "") or ""),
        str(getattr(task, "issue_body", "") or ""),
        str(getattr(task, "ci_workflow", "") or ""),
        str(getattr(task, "ci_job", "") or ""),
        str(getattr(task, "ci_excerpt", "") or ""),
        str(getattr(knowledge, "failure_signal", "") or ""),
        str(getattr(knowledge, "failure_logs", "") or ""),
    ]
    return "\n".join(p for p in parts if p).lower()


def _hits(text: str, terms) -> list[str]:
    return [term for term in terms if term in text]


def classify(task, knowledge, *, diff: str = "") -> TaskProfile:
    """Derive a profile from the trigger evidence. Never guesses silently."""
    text = _evidence_text(task, knowledge)
    trigger = str(getattr(task, "trigger_type", "issue") or "issue")
    hints = []
    for raw in _PATH_HINT.findall(f"{text}\n{diff}"):
        path = raw.strip().lstrip("./")
        if path and path not in hints and len(hints) < 20:
            hints.append(path)

    security_hits = _hits(text, _SECURITY_TERMS)
    doc_hits = _hits(text, _DOC_TERMS)
    ci_hits = _hits(text, _CI_TERMS)
    app_hits = _hits(text, _APP_TERMS)
    feature_hits = _hits(text, _FEATURE_TERMS)

    changed = [p for p in getattr(knowledge, "changed_files", ()) or ()]
    docs_only = bool(changed) and all(
        p.lower().endswith((".md", ".mdx", ".rst", ".txt")) for p in changed
    )

    if trigger == "ci":
        # A failing test is a product defect even when the job that ran it is
        # called "build": classify by what failed, never by the job name.
        if app_hits:
            kind = "application_test_failure"
        elif ci_hits:
            kind = "workflow_config"
        else:
            kind = "application_test_failure"
    elif doc_hits and not feature_hits and len(hints) <= 2:
        kind = "documentation"
    elif docs_only and not feature_hits:
        kind = "documentation"
    elif feature_hits or len(hints) >= 3:
        kind = "complex_feature"
    elif len(hints) >= 2 or len(str(getattr(task, "issue_body", "") or "")) > 1500:
        kind = "complex_application_bug"
    else:
        kind = "application_bug"

    if security_hits and kind != "documentation":
        kind = "security_sensitive"

    complexity = "low"
    if kind in ("complex_application_bug", "complex_feature", "security_sensitive"):
        complexity = "high" if len(hints) >= 4 or len(ci_hits) >= 3 else "medium"
    elif len(hints) >= 2:
        complexity = "medium"

    signals = []
    for label, hits in (
        ("security", security_hits),
        ("documentation", doc_hits),
        ("pipeline", ci_hits),
        ("application", app_hits),
        ("feature", feature_hits),
    ):
        if hits:
            signals.append(f"{label}:{hits[0]}")
    return TaskProfile(
        kind=kind,
        trigger=trigger,
        complexity=complexity,
        security_sensitive=kind == "security_sensitive",
        documentation_only=kind == "documentation",
        file_hints=tuple(hints),
        repair_round=int(getattr(task, "ci_attempt_count", 0) or 0),
        signals=tuple(signals),
    )


_TESTS = (
    "tests/**",
    "**/tests/**",
    "test/**",
    "**/test/**",
    "**/test_*.py",
    "**/*_test.py",
    "**/conftest.py",
    "**/*.test.ts",
    "**/*.test.tsx",
    "**/*.spec.ts",
    "**/*.spec.tsx",
    "**/*.test.js",
    "**/*.spec.js",
)
_DOCS = ("**/*.md", "**/*.mdx", "docs/**", "README*", "**/*.rst")
_PIPELINE = (
    ".github/**",
    "Dockerfile",
    "**/Dockerfile",
    "docker-compose*.yml",
    "compose*.yml",
    "**/*.yml",
    "**/*.yaml",
    "requirements*.txt",
    "pyproject.toml",
    "setup.cfg",
    "tox.ini",
    "Makefile",
    "package.json",
    "package-lock.json",
    "pnpm-lock.yaml",
    "yarn.lock",
    "go.mod",
    "go.sum",
    "Cargo.toml",
    "Cargo.lock",
    "**/*.sh",
)

_ACCEPTANCE = {
    "investigator": (
        "The likely root cause is stated with the evidence that supports it",
        "No file is modified by this assignment",
    ),
    "issue_fixer": (
        "The reported behaviour is corrected at its root cause",
        "Every changed path stays inside the assignment scope",
        "A command proves the fix (regression test or reproduction)",
    ),
    "test_engineer": (
        "A regression test fails on the previous behaviour and passes now",
        "No existing assertion is weakened, removed or skipped",
    ),
    "cicd_fixer": (
        "The pipeline configuration that caused the failure is corrected",
        "No workflow is deleted, skipped or granted broader permissions",
        "A command proves the corrected configuration",
    ),
    "code_reviewer": (
        "The integrated diff is reviewed against the task objective",
        "Each finding names severity, path and a concrete correction",
    ),
    "security_reviewer": (
        "Every touched trust boundary is inspected",
        "Each finding names the attack path and the correction",
    ),
}


def acceptance_for(agent_type: str) -> tuple[str, ...]:
    """The acceptance criteria a reassigned assignment inherits."""
    return tuple(_ACCEPTANCE.get(agent_type, ("Work is complete",)))


def scope_for(agent_type: str, profile: TaskProfile) -> dict:
    """The paths and actions one agent type may touch for this task."""
    baseline_actions = ["push_to_remote", "create_pull_request", "rotate_secrets"]
    if profile.documentation_only:
        allowed = list(_DOCS)
    elif agent_type == "cicd_fixer":
        allowed = list(_PIPELINE)
    elif agent_type == "test_engineer":
        allowed = list(_TESTS)
    elif agent_type == "issue_fixer":
        allowed = ["**"]
    else:
        allowed = ["**"]
    forbidden_paths = [".git/**", ".env", "**/*.pem", "**/*.key"]
    if agent_type != "cicd_fixer":
        forbidden_paths.extend([".github/workflows/**", "infra/**"])
        baseline_actions.append("modify_unrelated_workflows")
    return {
        "allowed_paths": allowed,
        "forbidden_paths": forbidden_paths,
        "forbidden_actions": baseline_actions,
    }


def _objective(task, knowledge, agent_type: str, profile: TaskProfile) -> str:
    issue = (
        f"issue #{getattr(task, 'issue_number', '')}: "
        f"{getattr(task, 'issue_title', '') or '(no title)'}"
        if profile.trigger == "issue"
        else (
            f"CI failure in job '{getattr(task, 'ci_job', '') or 'unknown'}' "
            f"(workflow {getattr(task, 'ci_workflow', '') or 'unknown'})"
        )
    )
    cause = (knowledge.root_causes[0] if knowledge.root_causes else "") or (
        knowledge.failure_signal or "not yet established"
    )
    return {
        "investigator": (
            f"Investigate {issue} read-only. Locate the files responsible and "
            f"report evidence-backed causes. Known signal: {cause}"
        ),
        "issue_fixer": (
            f"Fix {issue} in application code: identify the root cause, change "
            "the smallest set of files, and prove it with a focused command. "
            f"Current evidence: {cause}"
        ),
        "cicd_fixer": (
            f"Repair the pipeline failure for {issue}: diagnose whether the "
            "failure is configuration or a product defect, fix configuration "
            f"only, and prove it. Evidence: {cause}"
        ),
        "test_engineer": (
            f"Add or repair regression coverage for {issue}. The test must fail "
            f"on the previous behaviour and pass now. Evidence: {cause}"
        ),
        "code_reviewer": (
            f"Review the integrated diff for {issue} against the acceptance "
            "criteria. Inspect the actual patch and the commands FixHub "
            "observed; return structured findings."
        ),
        "security_reviewer": (
            f"Security-review the integrated diff for {issue}: authentication, "
            "authorization, secrets, filesystem and sandbox boundaries."
        ),
    }.get(agent_type, f"Work on {issue}")


# Reviewers are not scheduled as plan steps: they run in the Gate 1 review
# phase, each as its own read-only assignment, so an author is never its own
# reviewer and integration happens before the review starts.
_GATE_STEPS = ("code_reviewer", "security_reviewer")


def _without_gate_steps(steps) -> list[PlanStep]:
    kept = [step for step in steps if step.agent_type not in _GATE_STEPS]
    keys = {step.key for step in kept}
    return [
        replace(
            step, depends_on=tuple(d for d in step.depends_on if d in keys)
        )
        for step in kept
    ]


def _skipped_for(profile: TaskProfile) -> list[dict]:
    entries = list(router.skipped(profile.kind))
    entries.append(
        {
            "agent": "code_reviewer",
            "reason": (
                "runs in the Gate 1 review phase with its own read-only "
                "assignment, after patches are integrated"
            ),
        }
    )
    if profile.security_sensitive:
        entries.append(
            {
                "agent": "security_reviewer",
                "reason": (
                    "runs in the Gate 1 review phase because the change is "
                    "security-sensitive"
                ),
            }
        )
    return entries


def _steps_for(profile: TaskProfile, task, knowledge) -> list[PlanStep]:
    agents, _reason = router.select(profile.kind)
    root_keys: list[str] = []
    last_modifying: str | None = None
    steps: list[PlanStep] = []
    for agent_type in agents:
        if agent_type in _GATE_STEPS:
            continue
        spec_modifying = agent_type in ("issue_fixer", "cicd_fixer", "test_engineer")
        key = f"{agent_type}-1"
        deps: tuple[str, ...] = ()
        if agent_type in ("code_reviewer", "security_reviewer"):
            deps = tuple(s.key for s in steps)
        elif spec_modifying:
            deps = tuple(root_keys)
            if last_modifying:
                deps = tuple(dict.fromkeys((*deps, last_modifying)))
            root_keys = []
        scope = scope_for(agent_type, profile)
        steps.append(
            PlanStep(
                agent_type=agent_type,
                objective=_objective(task, knowledge, agent_type, profile),
                acceptance_criteria=_ACCEPTANCE.get(agent_type, ("Work is complete",)),
                allowed_paths=tuple(scope["allowed_paths"]),
                forbidden_actions=tuple(scope["forbidden_actions"]),
                depends_on=deps,
                reason=(
                    "selected by routing for kind "
                    f"'{profile.kind}' ({profile.complexity} complexity)"
                ),
                key=key,
            )
        )
        if spec_modifying:
            last_modifying = key
        elif agent_type in ("investigator",):
            root_keys.append(key)
    return steps


def build_plan(
    task,
    knowledge,
    *,
    profile: TaskProfile | None = None,
    planner: str = "policy",
    llm_scope_probe=None,
) -> ExecutionPlanSpec:
    """Produce the plan for this task. Deterministic unless asked otherwise."""
    profile = profile or classify(task, knowledge)
    if planner == "llm":
        proposed = propose_with_llm(task, knowledge, profile, llm_scope_probe)
        if proposed is not None:
            plan = ExecutionPlanSpec(
                task_profile=proposed.task_profile,
                steps=tuple(_without_gate_steps(proposed.steps)),
                skipped=tuple(_skipped_for(profile)),
                notes=proposed.notes,
            )
            plan.validate()
            return plan
    steps = _without_gate_steps(_steps_for(profile, task, knowledge))
    plan = ExecutionPlanSpec(
        task_profile=profile.to_dict(),
        steps=tuple(steps),
        skipped=tuple(_skipped_for(profile)),
        notes=(
            f"kind={profile.kind}; complexity={profile.complexity}; "
            f"security_sensitive={profile.security_sensitive}; "
            f"planner={'llm' if planner == 'llm' else 'policy'}"
        ),
    )
    plan.validate()
    return plan


_PROMPT = (
    "You are the FixHub orchestrator. Propose an execution plan as JSON only:\n"
    '{"steps":[{"agent":"issue_fixer","objective":"...","acceptance":["..."],'
    '"paths":["..."],"depends_on":[]}],"notes":"..."}\n'
    "Allowed agents: " + ", ".join(
        a for a in ("investigator", "issue_fixer", "cicd_fixer", "test_engineer",
                    "code_reviewer", "security_reviewer")
    ) + ". One step must be code_reviewer and must depend on every other step. "
    "You may not add agents, invent paths or skip review."
)


def propose_with_llm(task, knowledge, profile: TaskProfile, probe=None) -> ExecutionPlanSpec | None:
    """Ask the orchestrator model for a plan; validate or fall back.

    Returns None on any invalid proposal so the caller uses the deterministic
    plan. The model is never trusted to widen scope: only registered agents are
    accepted and the reviewer is required.
    """
    try:
        from app.llm import client as _llm

        prompt = (
            f"{_PROMPT}\n\nTask kind: {profile.kind}\n"
            f"Repository: {getattr(task, 'repository', '')}\n"
            f"Trigger: {profile.trigger}\n"
            f"Evidence: {(knowledge.failure_signal or '')[:800]}\n"
            f"Issue: {(getattr(task, 'issue_title', '') or '')[:300]}\n"
            f"Plan hints: {json.dumps(profile.to_dict())[:1500]}"
        )
        assistant = _llm.chat_completion(
            [
                {"role": "system", "content": _PROMPT},
                {"role": "user", "content": prompt},
            ]
        )
        raw = (getattr(assistant, "content", "") or "").strip()
        match = re.search(r"\{.*\}", raw, re.DOTALL)
        if not match:
            return None
        data = json.loads(match.group(0))
        steps: list[PlanStep] = []
        for index, item in enumerate(data.get("steps") or []):
            agent = str(item.get("agent") or "").strip().lower()
            if not agent_exists(agent) or agent == "orchestrator":
                return None
            steps.append(
                PlanStep(
                    agent_type=agent,
                    objective=str(item.get("objective") or "").strip(),
                    acceptance_criteria=tuple(item.get("acceptance") or ()),
                    allowed_paths=tuple(item.get("paths") or ("**",)),
                    forbidden_actions=("push_to_remote", "create_pull_request"),
                    depends_on=tuple(item.get("depends_on") or ()),
                    reason="proposed by the orchestrator model",
                    key=f"{agent}-{index + 1}",
                )
            )
        if not any(step.agent_type == "code_reviewer" for step in steps):
            return None
        from app.config import settings

        if len(steps) > int(settings.MULTI_AGENT_MAX_ASSIGNMENTS):
            return None
        plan = ExecutionPlanSpec(
            task_profile=profile.to_dict(),
            steps=tuple(steps),
            skipped=tuple(router.skipped(profile.kind)),
            notes=f"llm plan for kind={profile.kind}",
        )
        plan.validate()
        return plan
    except (ContractError, ValueError, KeyError, TypeError, Exception):
        return None
