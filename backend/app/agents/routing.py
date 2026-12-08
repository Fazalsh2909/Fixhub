"""Finding → specialist routing.

A failed check or a review finding is only actionable if it reaches the agent
that owns that class of problem. This module is the single, deterministic place
that decides who that is, using the **whole** finding context and not just its
category label:

- category (a hint, never trusted alone: reviewers and models write it),
- title and description/message,
- evidence,
- affected paths,
- suggested remediation,
- for verification failures, the check name and its output.

Two roles are distinguished on purpose:

`owner`
    the specialist accountable for the class of finding. For a security finding
    that is `security_reviewer`, even though a reviewer never edits code.

`actor`
    the *modifying* specialist that must act on the finding. For a security
    finding that is `issue_fixer`; the reviewer then has to attest the fix.

That split is what allows "a security finding goes to the security reviewer"
without ever letting a read-only agent be scheduled to write code.

Determinism: every signal adds a fixed weight to a registered agent, the
highest score wins, and ties are broken by a fixed priority order. The same
context always yields the same decision, and the decision carries the signals
and scores that produced it so it can be audited.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from app.agents import registry


class RouteError(ValueError):
    """Routing could not produce a registered, usable specialist."""


# Categories are a hint from a reviewer/check. They are weighted, not obeyed.
_CATEGORY_OWNER = {
    "test": "test_engineer",
    "tests": "test_engineer",
    "testing": "test_engineer",
    "coverage": "test_engineer",
    "flaky": "test_engineer",
    "spec": "test_engineer",
    "pipeline": "cicd_fixer",
    "pipelines": "cicd_fixer",
    "ci": "cicd_fixer",
    "workflow": "cicd_fixer",
    "workflows": "cicd_fixer",
    "infra": "cicd_fixer",
    "security": "security_reviewer",
    "auth": "security_reviewer",
    "authentication": "security_reviewer",
    "authorization": "security_reviewer",
    "secrets": "security_reviewer",
    "sandbox": "security_reviewer",
    "correctness": "issue_fixer",
    "logic": "issue_fixer",
    "regression": "issue_fixer",
    "scope": "issue_fixer",
    "error-handling": "issue_fixer",
    "error_handling": "issue_fixer",
    "docs": "issue_fixer",
    "documentation": "issue_fixer",
    "style": "issue_fixer",
    "maintainability": "issue_fixer",
    "performance": "issue_fixer",
    "review": "issue_fixer",
}

# Capability vocabulary per specialist. A term only counts once per field, so a
# model cannot stuff one word to hijack routing.
_SIGNALS: dict[str, tuple[str, ...]] = {
    "cicd_fixer": (
        "workflow",
        "workflows",
        ".github",
        "github actions",
        "pipeline",
        "dockerfile",
        "docker build",
        "docker-compose",
        "setup-node",
        "setup-python",
        "matrix",
        "runner",
        "npm ci",
        "lockfile",
        "tox.ini",
        "makefile",
        "yaml",
        "yml",
        "cache",
        "job",
    ),
    "test_engineer": (
        "test",
        "tests",
        "pytest",
        "jest",
        "vitest",
        "assert",
        "assertion",
        "assertionerror",
        "coverage",
        "flaky",
        "conftest",
        "spec",
        "fixture",
    ),
    "security_reviewer": (
        "security",
        "auth",
        "authorization",
        "authentication",
        "credential",
        "credentials",
        "secret",
        "secrets",
        "token",
        "permission",
        "permissions",
        "privilege",
        "injection",
        "xss",
        "ssrf",
        "traversal",
        "csrf",
        "session",
        "cookie",
        "sandbox",
        "hmac",
        "signature",
        "tls",
        "redact",
        "leak",
    ),
    "issue_fixer": (
        "bug",
        "logic",
        "incorrect",
        "wrong",
        "crash",
        "exception",
        "traceback",
        "typeerror",
        "valueerror",
        "attributeerror",
        "keyerror",
        "null",
        "off-by-one",
        "race",
        "regression",
        "fix",
        "broken",
        "fails",
    ),
}

# Fixed order used only to break an exact score tie. More specific owners first,
# the general application owner last.
_PRIORITY = ("security_reviewer", "cicd_fixer", "test_engineer", "issue_fixer")

_TEST_PATH_RE = re.compile(
    r"(^|/)(tests?|spec|__tests__)/|(^|/)test_[^/]*\.[a-z]+$|_test\.(py|go)$|"
    r"\.(test|spec)\.(js|jsx|ts|tsx)$|(^|/)conftest\.py$",
    re.IGNORECASE,
)
_CI_PATH_RE = re.compile(
    r"^\.github/|/\.github/|(^|/)Dockerfile$|docker-compose|\.gitlab-ci\.ya?ml$|"
    r"(^|/)Makefile$|(^|/)tox\.ini$|(^|/)\.circleci/",
    re.IGNORECASE,
)
_SECURITY_PATH_RE = re.compile(
    r"(^|/)(auth|security|crypto|sandbox|secrets?)[^/]*\.(py|ts|tsx|js)$|"
    r"(^|/)(middleware|permissions|deps)\.(py|ts)$",
    re.IGNORECASE,
)

_WEIGHTS = {
    "category": 4,
    "path_tests": 6,
    "path_ci": 6,
    "path_security": 2,
    "title": 3,
    "detail": 2,
    "evidence": 2,
    "suggestion": 1,
}


@dataclass(frozen=True)
class FindingContext:
    """Everything known about one finding, normalised for routing."""

    category: str = ""
    title: str = ""
    detail: str = ""
    evidence: str = ""
    paths: tuple[str, ...] = ()
    suggestion: str = ""

    @classmethod
    def from_review_finding(cls, finding) -> "FindingContext":
        """Adapt a `ReviewFinding` (or any object with the same fields)."""
        return cls(
            category=str(getattr(finding, "category", "") or ""),
            title=str(getattr(finding, "title", "") or ""),
            detail=str(getattr(finding, "message", "") or ""),
            evidence=str(getattr(finding, "evidence", "") or ""),
            paths=tuple(str(p) for p in (getattr(finding, "paths", ()) or ())),
            suggestion=str(getattr(finding, "suggestion", "") or ""),
        )

    @classmethod
    def from_check(cls, check: dict) -> "FindingContext":
        """Adapt a failed verification check."""
        payload = dict(check or {})
        paths = payload.get("files") or payload.get("paths") or ()
        if isinstance(paths, str):
            paths = (paths,)
        return cls(
            category=str(payload.get("name") or ""),
            title=str(payload.get("name") or ""),
            detail=str(payload.get("detail") or ""),
            evidence=str(payload.get("evidence") or ""),
            paths=tuple(str(p) for p in paths if str(p)),
            suggestion=str(payload.get("suggestion") or ""),
        )

    @classmethod
    def from_text(
        cls,
        title: str,
        detail: str = "",
        *,
        category: str = "",
        evidence: str = "",
        paths: tuple[str, ...] = (),
        suggestion: str = "",
    ) -> "FindingContext":
        return cls(
            category=category,
            title=title,
            detail=detail,
            evidence=evidence,
            paths=tuple(paths or ()),
            suggestion=suggestion,
        )


@dataclass(frozen=True)
class RouteDecision:
    """Who owns a finding, who must act on it, and why."""

    owner: str
    actor: str
    reason: str
    signals: tuple[str, ...] = ()
    scores: tuple[tuple[str, int], ...] = ()
    requires_attestation: bool = False

    @property
    def owner_is_modifying(self) -> bool:
        return bool(registry.get(self.owner).modifying)

    def to_dict(self) -> dict:
        return {
            "owner": self.owner,
            "actor": self.actor,
            "reason": self.reason,
            "signals": list(self.signals),
            "scores": {k: v for k, v in self.scores},
            "requires_attestation": self.requires_attestation,
        }


def _norm(value: str) -> str:
    return " ".join(str(value or "").lower().split())


def _term_hit(text: str, term: str) -> bool:
    """Word-boundary match for plain words, substring for dotted/multi-word ones."""
    if not text or not term:
        return False
    if re.fullmatch(r"[a-z0-9]+", term):
        return re.search(
            rf"(?<![a-z0-9_]){re.escape(term)}(?![a-z0-9_])", text
        ) is not None
    return term in text


def _category_owner(category: str) -> str:
    key = _norm(category).replace(" ", "-")
    return _CATEGORY_OWNER.get(key, "")


def _actor_for(owner: str) -> str:
    """The modifying specialist that must act when `owner` cannot edit code."""
    spec = registry.get(owner)
    if spec.modifying:
        return spec.agent_type
    # A read-only owner (reviewer/investigator) always needs an implementer.
    return "issue_fixer"


def _decision(owner: str, *, reason: str, signals, scores, context) -> RouteDecision:
    actor = _actor_for(owner)
    return RouteDecision(
        owner=owner,
        actor=actor,
        reason=reason,
        signals=tuple(signals[:12]),
        scores=tuple(sorted(scores.items())),
        requires_attestation=(owner == "security_reviewer"),
    )


def route(context: FindingContext) -> RouteDecision:
    """Classify a finding to its owner. Never returns an unregistered agent."""
    scores = {agent: 0 for agent in _PRIORITY}
    signals: list[str] = []

    owner = _category_owner(context.category)
    if owner:
        scores[owner] += _WEIGHTS["category"]
        signals.append(f"category:{_norm(context.category)}->{owner}")

    for path in context.paths:
        value = str(path or "").strip().replace("\\", "/")
        if not value:
            continue
        if _TEST_PATH_RE.search(value):
            scores["test_engineer"] += _WEIGHTS["path_tests"]
            signals.append(f"path:{value}->test_engineer")
        elif _CI_PATH_RE.search(value):
            scores["cicd_fixer"] += _WEIGHTS["path_ci"]
            signals.append(f"path:{value}->cicd_fixer")
        elif _SECURITY_PATH_RE.search(value):
            scores["security_reviewer"] += _WEIGHTS["path_security"]
            signals.append(f"path:{value}->security_reviewer")

    for field, weight in (
        ("title", _WEIGHTS["title"]),
        ("detail", _WEIGHTS["detail"]),
        ("evidence", _WEIGHTS["evidence"]),
        ("suggestion", _WEIGHTS["suggestion"]),
    ):
        text = _norm(getattr(context, field, ""))
        if not text:
            continue
        for agent, terms in _SIGNALS.items():
            for term in terms:
                if _term_hit(text, term):
                    scores[agent] += weight
                    signals.append(f"{field}:{term}->{agent}")
                    break  # one hit per agent per field

    best = max(scores.values())
    if best <= 0:
        return _decision(
            "issue_fixer",
            reason="no routing signal in the finding; the application owner "
            "is the default accountable specialist",
            signals=signals,
            scores=scores,
            context=context,
        )
    winners = [agent for agent in _PRIORITY if scores.get(agent) == best]
    owner = winners[0]
    reason = (
        f"{_norm(context.category) or 'uncategorised'} finding routed to {owner} "
        f"on score {best}"
        + (f" (tie broken by priority: {', '.join(winners)})" if len(winners) > 1 else "")
    )
    return _decision(
        owner, reason=reason, signals=signals, scores=scores, context=context
    )


def for_agent(agent_type: str, *, reason: str = "") -> RouteDecision:
    """An explicit decision for a known agent (patch conflicts, explicit asks).

    The agent type comes from FixHub's own bookkeeping (an assignment that
    produced the conflicting patch), so it is used as given — but it must be
    registered and modifying, because a revision always produces a patch.
    """
    spec = registry.get(agent_type)  # raises UnknownAgent
    if not spec.modifying:
        raise RouteError(
            f"{spec.agent_type} is read-only and cannot be assigned a revision"
        )
    return RouteDecision(
        owner=spec.agent_type,
        actor=spec.agent_type,
        reason=reason or f"explicit revision for {spec.agent_type}",
        signals=(f"explicit:{spec.agent_type}",),
        scores=((spec.agent_type, 0),),
        requires_attestation=False,
    )


def responsible_actor(context: FindingContext) -> str:
    """Convenience: the modifying agent that must act on a finding."""
    return route(context).actor
