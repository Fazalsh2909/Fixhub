"""Structured contracts for multi-agent work.

Agents never exchange free-form conversation. An assignment is a validated
object with a scope, acceptance criteria, dependencies and a budget; a report
is a validated object with evidence references. Everything crossing an agent
boundary goes through these types, which is what makes the orchestration
auditable and testable without a live model.

This module deliberately has no imports from the rest of the app: it is the
stable interchange format, and `agents/registry.py` validates agent types
against it.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from typing import Any

AGENT_TYPES = (
    "orchestrator",
    "issue_fixer",
    "cicd_fixer",
    "test_engineer",
    "code_reviewer",
    "security_reviewer",
    "investigator",
)

MODIFYING_AGENTS = ("issue_fixer", "cicd_fixer", "test_engineer")

DECISIONS = (
    "APPROVE",
    "REQUEST_REVISION",
    "REJECT",
    "REASSIGN",
    "ESCALATE",
    "READY_FOR_VERIFICATION",
)

REPORT_STATUSES = ("COMPLETED", "PARTIAL", "FAILED", "BLOCKED")

# Actions no agent may perform, regardless of agent type or prompt. FixHub owns
# them; the tool layer has no code path that could carry them out, and the
# policy check refuses the request explicitly so the attempt is auditable.
FORBIDDEN_ACTIONS = (
    "push_to_remote",
    "create_pull_request",
    "merge_pull_request",
    "modify_unrelated_workflows",
    "rotate_secrets",
    "read_credential_store",
    "disable_ci",
    "bypass_verification",
    "escape_workspace",
)

# Paths no assignment may authorise, whatever the caller asks for. These mirror
# agent/paths.py (sensitive) and add credential material the guest must never
# be handed.
BASELINE_FORBIDDEN_PATHS = (
    ".env",
    ".env.*",
    "**/.env",
    "**/.env.*",
    "**/*.pem",
    "**/*.key",
    "**/id_rsa*",
    "**/fixhub-app*.pem",
)

_SAFE_PATH_RE = re.compile(r"^[A-Za-z0-9._\-/*+@\[\]]+$")


class ContractError(ValueError):
    """A structured object was invalid. Always names the offending field."""


def _glob_to_regex(pattern: str) -> re.Pattern[str]:
    """Translate a repo-relative glob (`**`, `*`, `?`) into an anchored regex.

    `**` spans separators, `*` does not, `?` is one non-separator character.
    A trailing `/**` also covers the directory path itself, so `tests/**`
    matches `tests` as well as `tests/test_x.py`.
    """
    pat = pattern.strip().replace("\\", "/").lstrip("./")
    out = []
    i = 0
    while i < len(pat):
        ch = pat[i]
        if ch == "*":
            if pat[i : i + 2] == "**":
                out.append(".*")
                i += 2
                continue
            out.append("[^/]*")
            i += 1
            continue
        if ch == "?":
            out.append("[^/]")
            i += 1
            continue
        out.append(re.escape(ch))
        i += 1
    body = "".join(out)
    if body.endswith("/.*"):
        body = body[:-3] + "(?:/.*)?"
    return re.compile(f"^{body}$")


def path_matches(path: str, pattern: str) -> bool:
    """True when a repo-relative path matches a scope glob.

    A pattern without a slash matches the basename anywhere in the tree, which
    is what an operator writing `*.md` means.
    """
    rel = (path or "").strip().replace("\\", "/").lstrip("./")
    pat = (pattern or "").strip().replace("\\", "/")
    if not rel or not pat:
        return False
    if "/" not in pat:
        return _glob_to_regex(pat).match(rel.rsplit("/", 1)[-1]) is not None
    return _glob_to_regex(pat).match(rel) is not None


@dataclass(frozen=True)
class Scope:
    """What one assignment may touch, and what it may never do."""

    allowed_paths: tuple[str, ...] = ("**",)
    forbidden_paths: tuple[str, ...] = ()
    forbidden_actions: tuple[str, ...] = ()

    def validate(self) -> None:
        if not self.allowed_paths:
            raise ContractError("scope.allowed_paths must not be empty")
        for pattern in self.allowed_paths:
            self._check_pattern(pattern, "scope.allowed_paths")
        for pattern in self.forbidden_paths:
            self._check_pattern(pattern, "scope.forbidden_paths")
        for action in self.forbidden_actions:
            if action not in FORBIDDEN_ACTIONS:
                raise ContractError(
                    f"scope.forbidden_actions: unknown action {action!r} "
                    f"(known: {', '.join(FORBIDDEN_ACTIONS)})"
                )

    @staticmethod
    def _check_pattern(pattern: str, field_name: str) -> None:
        value = str(pattern or "").strip()
        if not value:
            raise ContractError(f"{field_name} contains an empty pattern")
        if value.startswith("/") or ":" in value:
            raise ContractError(
                f"{field_name}: {value!r} must be repository-relative"
            )
        if ".." in value.split("/"):
            raise ContractError(f"{field_name}: {value!r} escapes the repository")
        if not _SAFE_PATH_RE.match(value):
            raise ContractError(f"{field_name}: {value!r} has unsupported characters")

    def allows(self, path: str) -> bool:
        """True when `path` is inside the scope and not baseline-forbidden."""
        rel = (path or "").strip().replace("\\", "/").lstrip("./")
        if not rel:
            return False
        for pattern in BASELINE_FORBIDDEN_PATHS:
            if path_matches(rel, pattern):
                return False
        for pattern in self.forbidden_paths:
            if path_matches(rel, pattern):
                return False
        return any(path_matches(rel, p) for p in self.allowed_paths)

    def violations(self, paths: list[str]) -> list[str]:
        """The subset of `paths` this scope does not authorise (stable order)."""
        seen: list[str] = []
        for path in paths or ():
            rel = str(path or "").strip().replace("\\", "/").lstrip("./")
            if rel and not self.allows(rel) and rel not in seen:
                seen.append(rel)
        return seen

    def forbids_action(self, action: str) -> bool:
        return action in FORBIDDEN_ACTIONS


@dataclass
class AssignmentSpec:
    """The unit of work handed to one specialist.

    `dedupe_key` is what makes duplicate delivery harmless: two scheduler ticks,
    a replayed webhook or a retried queue job resolve to the same row.
    """

    task_id: int
    agent_type: str
    objective: str
    base_commit: str = ""
    scope: Scope = field(default_factory=Scope)
    acceptance_criteria: tuple[str, ...] = ()
    deliverables: tuple[str, ...] = (
        "root_cause",
        "modified_files",
        "patch",
        "tests_added",
        "verification_results",
        "known_risks",
    )
    dependencies: tuple[str, ...] = ()
    budget: dict[str, Any] = field(default_factory=dict)
    deadline_s: int = 900
    revision: int = 0
    parent_run_id: int | None = None
    dedupe_key: str = ""
    context: dict[str, Any] = field(default_factory=dict)

    def validate(self) -> None:
        if self.agent_type not in AGENT_TYPES:
            raise ContractError(
                f"agent_type {self.agent_type!r} is not registered "
                f"(known: {', '.join(AGENT_TYPES)})"
            )
        objective = str(self.objective or "").strip()
        if len(objective) < 10:
            raise ContractError("objective must be at least 10 characters")
        if len(objective) > 4000:
            raise ContractError("objective must be at most 4000 characters")
        base = str(self.base_commit or "").strip()
        if base and not re.fullmatch(r"[0-9a-fA-F]{7,64}", base):
            raise ContractError("base_commit must be a git SHA (7-64 hex chars)")
        if not self.acceptance_criteria:
            raise ContractError("acceptance_criteria must contain at least one item")
        for item in self.acceptance_criteria:
            if not str(item or "").strip():
                raise ContractError("acceptance_criteria contains an empty item")
        if not self.deliverables:
            raise ContractError("deliverables must contain at least one item")
        self.scope.validate()
        if self.deadline_s <= 0:
            raise ContractError("deadline_s must be > 0")
        if self.revision < 0:
            raise ContractError("revision must be >= 0")

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["scope"] = asdict(self.scope)
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "AssignmentSpec":
        payload = dict(data or {})
        scope = payload.get("scope") or {}
        if isinstance(scope, Scope):
            payload["scope"] = scope
        else:
            payload["scope"] = Scope(
                allowed_paths=tuple(scope.get("allowed_paths") or ("**",)),
                forbidden_paths=tuple(scope.get("forbidden_paths") or ()),
                forbidden_actions=tuple(scope.get("forbidden_actions") or ()),
            )
        for key in ("acceptance_criteria", "deliverables", "dependencies"):
            if key in payload and payload[key] is not None:
                payload[key] = tuple(payload[key])
        known = set(cls.__dataclass_fields__)
        return cls(**{k: v for k, v in payload.items() if k in known})


@dataclass
class CommandEvidence:
    """One command a specialist actually ran, with FixHub's observed result."""

    command: str
    exit_code: int | None = None
    duration_ms: int = 0
    timed_out: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "CommandEvidence":
        return cls(
            command=str(data.get("command", "")),
            exit_code=(
                None if data.get("exit_code") is None else int(data.get("exit_code"))
            ),
            duration_ms=int(data.get("duration_ms") or 0),
            timed_out=bool(data.get("timed_out")),
        )

    @property
    def passed(self) -> bool:
        return self.exit_code == 0 and not self.timed_out


@dataclass
class SpecialistReport:
    """What a specialist claims, plus the evidence FixHub observed.

    A report can never assert a passing test without a `CommandEvidence` row
    whose exit code FixHub itself recorded; `validate` enforces that, and the
    verification layer re-executes the commands anyway.
    """

    status: str = "FAILED"
    summary: str = ""
    root_cause: str = ""
    modified_files: tuple[str, ...] = ()
    tests_added: tuple[str, ...] = ()
    commands: tuple[CommandEvidence, ...] = ()
    verification: dict[str, Any] = field(default_factory=dict)
    known_risks: tuple[str, ...] = ()
    outstanding: tuple[str, ...] = ()
    handoff: str = ""
    patch_ref: str = ""
    patch_sha256: str = ""
    agent_type: str = ""
    stop_reason: str = ""

    def validate(self) -> None:
        if self.status not in REPORT_STATUSES:
            raise ContractError(
                f"report.status {self.status!r} is not one of "
                f"{', '.join(REPORT_STATUSES)}"
            )
        if not str(self.summary or "").strip():
            raise ContractError("report.summary must not be empty")
        for item in self.commands:
            if not str(item.command or "").strip():
                raise ContractError("report.commands contains an empty command")
        claimed = self.verification.get("tests_passed")
        if claimed:
            proof = [c for c in self.commands if c.passed]
            if not proof:
                raise ContractError(
                    "report claims tests passed but carries no successful "
                    "command evidence"
                )

    @property
    def is_success(self) -> bool:
        return self.status == "COMPLETED"

    def successful_commands(self) -> list[CommandEvidence]:
        return [c for c in self.commands if c.passed]

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "summary": self.summary,
            "root_cause": self.root_cause,
            "modified_files": list(self.modified_files),
            "tests_added": list(self.tests_added),
            "commands": [c.to_dict() for c in self.commands],
            "verification": dict(self.verification),
            "known_risks": list(self.known_risks),
            "outstanding": list(self.outstanding),
            "handoff": self.handoff,
            "patch_ref": self.patch_ref,
            "patch_sha256": self.patch_sha256,
            "agent_type": self.agent_type,
            "stop_reason": self.stop_reason,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "SpecialistReport":
        payload = dict(data or {})
        payload["modified_files"] = tuple(payload.get("modified_files") or ())
        payload["tests_added"] = tuple(payload.get("tests_added") or ())
        payload["known_risks"] = tuple(payload.get("known_risks") or ())
        payload["outstanding"] = tuple(payload.get("outstanding") or ())
        payload["commands"] = tuple(
            c if isinstance(c, CommandEvidence) else CommandEvidence.from_dict(c)
            for c in (payload.get("commands") or ())
        )
        known = set(cls.__dataclass_fields__)
        return cls(**{k: v for k, v in payload.items() if k in known})


@dataclass
class ReviewFinding:
    """One actionable review finding with evidence and a suggestion."""

    severity: str = "info"  # blocker | major | minor | info
    category: str = "correctness"
    message: str = ""
    paths: tuple[str, ...] = ()
    evidence: str = ""
    suggestion: str = ""

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["paths"] = list(self.paths)
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ReviewFinding":
        return cls(
            severity=str(data.get("severity") or "info"),
            category=str(data.get("category") or "correctness"),
            message=str(data.get("message") or ""),
            paths=tuple(data.get("paths") or ()),
            evidence=str(data.get("evidence") or ""),
            suggestion=str(data.get("suggestion") or ""),
        )

    @property
    def blocking(self) -> bool:
        return self.severity in ("blocker", "major")


@dataclass
class ReviewReport:
    """The reviewer's structured verdict, before the orchestrator decides."""

    decision: str = "REQUEST_REVISION"
    summary: str = ""
    findings: tuple[ReviewFinding, ...] = ()
    scope_compliant: bool = True
    reviewer_agent: str = "code_reviewer"

    def validate(self) -> None:
        if self.decision not in DECISIONS:
            raise ContractError(
                f"review.decision {self.decision!r} is not one of "
                f"{', '.join(DECISIONS)}"
            )
        if not str(self.summary or "").strip():
            raise ContractError("review.summary must not be empty")

    @property
    def blocking_findings(self) -> list[ReviewFinding]:
        return [f for f in self.findings if f.blocking]

    def to_dict(self) -> dict[str, Any]:
        return {
            "decision": self.decision,
            "summary": self.summary,
            "findings": [f.to_dict() for f in self.findings],
            "scope_compliant": self.scope_compliant,
            "reviewer_agent": self.reviewer_agent,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ReviewReport":
        return cls(
            decision=str(data.get("decision") or "REQUEST_REVISION"),
            summary=str(data.get("summary") or ""),
            findings=tuple(
                f if isinstance(f, ReviewFinding) else ReviewFinding.from_dict(f)
                for f in (data.get("findings") or ())
            ),
            scope_compliant=bool(data.get("scope_compliant", True)),
            reviewer_agent=str(data.get("reviewer_agent") or "code_reviewer"),
        )


@dataclass
class PlanStep:
    """One planned assignment inside an execution plan."""

    agent_type: str
    objective: str
    acceptance_criteria: tuple[str, ...]
    allowed_paths: tuple[str, ...] = ("**",)
    forbidden_actions: tuple[str, ...] = ()
    depends_on: tuple[str, ...] = ()
    reason: str = ""
    key: str = ""

    def validate(self) -> None:
        if self.agent_type not in AGENT_TYPES:
            raise ContractError(f"plan step has unknown agent_type {self.agent_type!r}")
        if not str(self.objective or "").strip():
            raise ContractError("plan step objective must not be empty")
        if not self.acceptance_criteria:
            raise ContractError("plan step needs at least one acceptance criterion")
        if not self.allowed_paths:
            raise ContractError("plan step needs at least one allowed path")

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "PlanStep":
        payload = dict(data or {})
        for key in ("acceptance_criteria", "allowed_paths", "forbidden_actions", "depends_on"):
            payload[key] = tuple(payload.get(key) or ())
        known = set(cls.__dataclass_fields__)
        return cls(**{k: v for k, v in payload.items() if k in known})


@dataclass
class ExecutionPlanSpec:
    """A versioned plan: ordered steps, why each was chosen, what was skipped."""

    task_profile: dict[str, Any] = field(default_factory=dict)
    steps: tuple[PlanStep, ...] = ()
    skipped: tuple[dict[str, str], ...] = ()
    notes: str = ""

    def validate(self) -> None:
        if not self.steps:
            raise ContractError("a plan must contain at least one step")
        keys = [s.key for s in self.steps]
        if len(keys) != len(set(keys)):
            raise ContractError("plan step keys must be unique")
        known = set(keys)
        for step in self.steps:
            step.validate()
            for dep in step.depends_on:
                if dep not in known:
                    raise ContractError(
                        f"plan step {step.key!r} depends on unknown step {dep!r}"
                    )
                if dep == step.key:
                    raise ContractError(f"plan step {step.key!r} depends on itself")

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_profile": dict(self.task_profile),
            "steps": [s.to_dict() for s in self.steps],
            "skipped": [dict(s) for s in self.skipped],
            "notes": self.notes,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ExecutionPlanSpec":
        payload = dict(data or {})
        return cls(
            task_profile=dict(payload.get("task_profile") or {}),
            steps=tuple(
                s if isinstance(s, PlanStep) else PlanStep.from_dict(s)
                for s in (payload.get("steps") or ())
            ),
            skipped=tuple(payload.get("skipped") or ()),
            notes=str(payload.get("notes") or ""),
        )
