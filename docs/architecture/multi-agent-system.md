# Hierarchical multi-agent execution

This page describes the supervised multi-agent layer that sits on top of the
existing single-agent execution path. It starts with the audit it was built
from, so every claim can be checked against the code.

Execution mode is selected per task and persisted before a worker claims it
(`tasks.execution_mode`):

- `EXECUTION_MODE=single` (default) — the original single-agent loop, byte for
  byte the behaviour documented in [agent architecture](agent-architecture.md).
- `EXECUTION_MODE=multi` — the orchestrator described here. Legacy and
  in-flight tasks keep whatever mode they were created with, so a deployment
  rollback never switches a running task mid-run.

## 1. Existing execution architecture (audited)

| Concern | Module | Key symbols |
| --- | --- | --- |
| Webhook → task | `backend/app/github/webhook.py` | `verify_signature`, `build_ci_context`, `_start_task` |
| Task row | `backend/app/db/models.py` | `Task`, `TaskEvent`, `PullRequest` |
| Queue | `backend/app/tasks/queue.py` | `enqueue_task`, `enqueue_repair`, `job_id_for_task`, `_enqueue_deduped`, `job_failed` |
| Worker | `backend/app/tasks/worker.py` | `main()` — `SimpleWorker` (dev) / `Worker` (else) |
| Orchestration | `backend/app/tasks/service.py` | `run_task_inline`, `claim_task`, `cas_status`, `_publish_task`, `approve_task` |
| Agent loop | `backend/app/agent/loop.py` | `run_agent`, `_execute`, `LoopResult`, `_Governor` |
| Tools | `backend/app/agent/tools.py` | `TOOL_SCHEMAS`, `DISPATCH` (8 tools) |
| Task context | `backend/app/agent/context.py` | `TaskContext`, `CIContext`, `build_task_message` |
| Instruction docs | `backend/app/agent/skills/registry.py` | `resolve_skill`, `skill_prompt` |
| LLM access | `backend/app/llm/client.py` | `chat_completion`, `start_usage_collection`, `use_runtime_credential` |
| Sandbox | `backend/app/sandbox/backend.py` | `SandboxBackend`, `run_command`, `get_backend` |
| Workspace | `backend/app/repo/workspace.py` | `clone_repo`, `checkout_ref`, `head_sha`, `destroy_workspace` |
| Publishing | `backend/app/github/publisher.py` | `publish`, `publish_to_existing_branch`, `changed_files`, `branch_for_issue` |
| CI repair | `backend/app/tasks/ciwatch.py` | `check_awaiting_ci`, `_check_one`, `MAX_CI_REPAIRS = 3` |

### 1.1 Task state machine (unchanged by this work)

`Task.status` in `backend/app/db/models.py`, transitions in
`service._VALID_TRANSITIONS`:

```
QUEUED  -> RUNNING | CANCELLED | FAILED
RUNNING -> COMPLETED | FAILED | BLOCKED | NEEDS_REVIEW | CANCELLED | AWAITING_CI | QUEUED
AWAITING_CI -> COMPLETED | RUNNING (repair) | FAILED | QUEUED
NEEDS_REVIEW -> COMPLETED | FAILED | CANCELLED | RUNNING
FAILED/BLOCKED -> RUNNING | QUEUED
COMPLETED/CANCELLED -> (terminal)
```

Every transition is a compare-and-set (`cas_status`), and terminal transitions
release `dedupe_key` / `active_issue_key` (`_release_active_keys`).

### 1.2 Worker lifecycle

1. `enqueue_task` caps concurrency and daily usage, then enqueues a deterministic
   job id (`fixhub-task-<id>` / `fixhub-repair-<id>-<attempt>`).
2. `run_task_job` → `service.run_task_inline`, which calls `claim_task`
   (QUEUED → RUNNING plus `claimed_by`, `claimed_at`, `lease_expires_at`).
3. The worker clones the repo, optionally pins the CI SHA, provisions the
   sandbox, resolves the owner's LLM credential, then runs `loop.run_agent`
   with a lease guard, a request guard, `on_tool` live persistence and a
   task-wide `AGENT_BUDGET_S` deadline.
4. Results sync from the guest, declared edits are verified against host git,
   then the publish path runs (AUTO_PUBLISH gate → `_publish_task`).
5. `ciwatch` observes the published commit; on failure it CAS-es
   AWAITING_CI → QUEUED and enqueues a repair round on the same task/branch/PR,
   bounded to `MAX_CI_REPAIRS = 3`.

### 1.3 Security boundaries (preserved)

- Webhook HMAC verification and delivery dedupe (`webhook_deliveries`).
- API and worker run unprivileged; privileged networking goes through the
  root `fixhub-netd` Unix socket (`sandbox/netd_client.py`).
- Installation tokens are minted worker-side, embedded only in clone URLs and
  registered for redaction; they never enter a prompt, event or tool result.
- The model has no tool that reaches GitHub for writes; FixHub owns branch,
  commit, push and PR (`publisher.py`).
- Workspaces are per-task; leases fence stale workers (`_holds_lease`,
  `_lease_guard_for`); `require_owned_task` / `_task_or_404` scope browser
  access; `require_csrf` guards state-changing requests.
- Repository and agent text is untrusted input: it is clipped, secrets are
  redacted, and tool paths are jailed (`agent/paths.py`).

## 2. What the multi-agent layer reuses

| New concern | Reused instead of rebuilt |
| --- | --- |
| Specialist execution | `agent/loop.py::run_agent` (governors, compaction, lease checks, tool events) |
| Tools | `agent/tools.py::DISPATCH` behind a new server-side `ToolPolicy` |
| Sandbox | `sandbox/backend.py::run_command` — host or Firecracker, unchanged |
| Workspace | `repo/workspace.py` + a copy-on-write agent directory |
| Git/PR | `github/publisher.py`, `service._publish_task` |
| Queue | RQ + Redis; one extra routing queue name, same worker process |
| LLM | `llm/client.py` and the owner's BYOK credential scope |
| Usage limits | `service._usage_limit_reason` still binds across every agent |
| Events | `task_events` (UI continuity) plus the new `agent_events` |

Nothing in the single-agent path is rewritten. `run_task_inline` gains one
branch that delegates to `orchestration.service`, and the post-agent publish
block is extracted into `_finalize_success` so both paths share it.

## 3. New components

```
backend/app/
├── agents/
│   ├── contracts.py      assignment, report, review and plan validation
│   ├── registry.py       agent type → role, prompt, tools, budget, risk
│   ├── context.py        per-agent context builders (compact knowledge)
│   ├── budgets.py        per-assignment budget tracking and enforcement
│   ├── policy.py         server-side tool + path permissions
│   └── runtime.py        one specialist execution → structured report
├── agent_reviews/
│   ├── schemas.py        review findings and decisions
│   ├── policies.py       decision floors (never self-approve, never bypass)
│   └── service.py        independent review of the integrated diff
├── orchestration/
│   ├── state_machine.py  persisted lifecycle + CAS transitions
│   ├── policies.py       routing defaults, revision caps, decision clamping
│   ├── planner.py        classification + plan construction (deterministic)
│   ├── router.py         task type → agent selection with recorded reasons
│   ├── scheduler.py      dependency-aware, bounded parallel dispatch
│   └── service.py        the orchestrator: plan, delegate, review, verify
├── verification/
│   ├── checks.py         diff, paths, secrets, generated files, replay, lint…
│   ├── runner.py         executes checks in the canonical workspace
│   ├── classifier.py     maps check failures to a responsible specialist
│   └── reports.py        persisted, human-readable verification report
└── workspaces/
    ├── manager.py        agent workspace copies and cleanup
    ├── patches.py        patch extraction and validation
    └── integration.py    conflict-aware application to the canonical tree
```

## 4. Agent roster

| Agent | Modifying | Tools | Default budget | Purpose |
| --- | --- | --- | --- | --- |
| `orchestrator` | no | none (service role) | n/a | classify, plan, delegate, review, escalate |
| `issue_fixer` | yes | read, search, write, edit, command, git_status, git_diff | 60 calls / 90 tools / 900 s | application bugs and features |
| `cicd_fixer` | yes | same, plus a workflow-aware scope | 60 / 90 / 900 s | pipeline, workflow, dependency and Docker failures |
| `test_engineer` | yes | read, search, write, edit, command | 40 / 60 / 600 s | regression coverage, flaky/environment tests |
| `code_reviewer` | no | read, search, git_diff, command | 30 / 40 / 600 s | independent correctness and scope review |
| `security_reviewer` | no | read, search, git_diff | 25 / 35 / 600 s | auth, secrets, sandbox and permission review |
| `investigator` | no | read, search, command, git_status, git_diff | 30 / 45 / 600 s | read-only root-cause evidence |

The registry (`agents/registry.py`) is data, not logic: adding a specialist
means adding an entry, a prompt document and a context builder.

## 5. Lifecycle

`orchestration_runs.status` is a separate, persisted machine that lives inside
a worker's `RUNNING` claim. `Task.status` remains the outer, user-visible
machine, so the frontend, `ciwatch`, `approve_task` and the API keep working:

| Orchestration status | `Task.status` |
| --- | --- |
| RECEIVED, ORCHESTRATING, PLANNED, AGENTS_RUNNING, AGENT_REVIEW, REVISION_REQUIRED, APPROVED_FOR_VERIFICATION, VERIFYING, VERIFICATION_FAILED, READY_FOR_PR, PR_CREATING | RUNNING |
| PR_OPENED | AWAITING_CI (or NEEDS_REVIEW when `AUTO_PUBLISH=0`) |
| CI_MONITORING | AWAITING_CI |
| COMPLETED | COMPLETED |
| FAILED | FAILED |
| NEEDS_HUMAN | NEEDS_REVIEW (a human decides; nothing unreviewed is published) |

Transitions are CAS operations (`state_machine.transition`), idempotent, and
illegal edges raise instead of silently rewriting state.

## 6. Gates

1. **Orchestrator approval** (`agent_reviews/service.py`): a `code_reviewer`
   run inspects the integrated diff, the assignment scope, the specialist
   report and the replayed test evidence, and returns structured findings.
   `orchestration/policies.decide` converts findings plus evidence into a
   decision. A specialist can never review its own run, and an approval with
   no review finding and no verification evidence is downgraded.
2. **Deterministic verification** (`verification/runner.py`): FixHub — not an
   agent — validates the final diff, allowed paths, secrets, generated files,
   git state, base commit consistency, and re-executes the focused test
   commands the specialist actually ran, plus any configured lint/type/build
   commands. A failed mandatory check cannot reach READY_FOR_PR.

## 7. Databases changes

One additive migration (`0012_multi_agent`): `orchestration_runs`,
`execution_plans`, `agent_assignments`, `agent_runs`, `agent_artifacts`,
`agent_reviews`, `verification_runs`, `agent_events`, plus
`tasks.execution_mode`. No existing column changes shape, no rows are
rewritten, and the downgrade drops only the new objects.

Artifacts (patches, verification reports) are written under `ARTIFACT_ROOT`
with a SHA-256 recorded in the row; the database never stores large logs.

## 8. API and frontend

Read APIs under `/api/tasks/{id}/agents`, `/agents/plan`,
`/agents/verification`, `/agents/events`, `/agents/reviews` and
`/api/agents/runs/{run_id}`; mutation APIs for cancel, retry and escalate.
All of them use the existing session authentication, ownership scoping and
`require_csrf`. The dashboard consumes them in a later phase; this phase
ships the endpoints and returns the same shapes the UI will render.

## 9. Migration strategy

- Ship dark: `EXECUTION_MODE` defaults to `single`.
- New code paths are additive; `_finalize_success` is the same publish logic
  both paths call.
- Rollback is a configuration change for *new* tasks; existing tasks keep
  their persisted `execution_mode`, and orchestration rows are inert under
  `single`.
---

# As built

Everything below describes what is in the repository now, not an aspiration.

## 10. Module map

| Path | Responsibility |
| --- | --- |
| `backend/app/agents/contracts.py` | `AssignmentSpec`, `Scope`, `SpecialistReport`, `ReviewReport`, `ExecutionPlanSpec` — validated, serialisable contracts |
| `backend/app/agents/registry.py` | agent → role, prompt document, tool set, context sections, default budget, modifying flag |
| `backend/app/agents/budgets.py` | per-assignment budget, clamped by deployment caps; `BudgetTracker` |
| `backend/app/agents/policy.py` | server-side tool policy: read-only agents cannot write, writes must be in scope, git/GitHub/sudo/docker commands blocked |
| `backend/app/agents/context.py` | `TaskKnowledge` (compact shared facts) and per-agent context builders |
| `backend/app/agents/artifacts.py` | patch/report storage under `ARTIFACT_ROOT`, SHA-256 verified on read |
| `backend/app/agents/events.py` | `agent_events` audit trail, mirrored into `task_events` |
| `backend/app/agents/runtime.py` | one assignment → isolated workspace → `loop.run_agent` → patch artifact + evidence-backed report |
| `backend/app/agents/prompts/*.md` | the seven prompt documents |
| `backend/app/orchestration/state_machine.py` | 16-state inner machine, declared edges, CAS transitions, recovery resume |
| `backend/app/orchestration/planner.py` | deterministic classification and plan construction (optional LLM proposal, validated) |
| `backend/app/orchestration/router.py` | task-kind → default agent selection, with reasons |
| `backend/app/orchestration/policies.py` | decision policy (never upgrades a verdict), revision budget, mandatory-failure detection |
| `backend/app/orchestration/assignments.py` | plan → persisted assignments, `dedupe_key` idempotency, revision reset |
| `backend/app/orchestration/scheduler.py` | dependency-aware dispatch, read-only concurrency, write serialisation |
| `backend/app/orchestration/service.py` | the orchestrator: plan → dispatch → integrate → review → verify → hand off |
| `backend/app/agent_reviews/{schemas,policies,service}.py` | reviewer verdict parsing, merge/self-review guard, reviewer execution |
| `backend/app/verification/{checks,runner,classifier,reports}.py` | Gate 2 checks, verdict, responsible-agent classification, report artifact |
| `backend/app/workspaces/{manager,patches,integration}.py` | copy isolation, patch extraction against the live tree, validated integration |
| `backend/app/api/agents.py` | read + control API |
| `backend/app/tasks/service.py` | mode resolution, `_publish_outcome`, `_run_multi_agent_outcome`, agent-workspace cleanup |

## 11. Agent roster

| Agent | Modifies | Tools | Default budget (model/tool calls) | Notes |
| --- | --- | --- | --- | --- |
| `orchestrator` | no | none (policy) | n/a | Decisions are a pure function of evidence; the optional LLM planner proposes, never decides |
| `issue_fixer` | yes | read/list/search/write/edit/run/git_diff | 60 / 90 | Application bugs and features |
| `cicd_fixer` | yes | + run | 60 / 90 | Pipeline only; workflow scope, refuses test-removal |
| `test_engineer` | yes | + write/edit in test paths | 60 / 90 | Cannot weaken assertions |
| `investigator` | no | read-only | 40 / 60 | Evidence and hand-off only |
| `code_reviewer` | no | read + run | 40 / 60 | Runs as the Gate 1 approval, own assignment |
| `security_reviewer` | no | read + run | 40 / 60 | Added for security-sensitive tasks |

Deployment caps (`AGENT_MAX_MODEL_CALLS`, `AGENT_MAX_TOOL_CALLS`,
`AGENT_MAX_RUNTIME_S`, `AGENT_MAX_TOKENS`, `AGENT_MAX_COMMANDS`) bound every
agent; assignment-level overrides can only tighten them.

## 12. Lifecycle

`RECEIVED → ORCHESTRATING → PLANNED → AGENTS_RUNNING → AGENT_REVIEW →
APPROVED_FOR_VERIFICATION → VERIFYING → READY_FOR_PR → PR_CREATING →
PR_OPENED → CI_MONITORING → COMPLETED`, with `REVISION_REQUIRED`,
`VERIFICATION_FAILED`, `NEEDS_HUMAN`, `FAILED` as the alternative branches.

- Every edge is declared in `TRANSITIONS`; anything else raises.
- Every transition is a compare-and-set on the current status, so two workers
  cannot both move a run, and a stale worker's write is rejected.
- Repeating a transition is idempotent (same status → `True`, no write).
- A crashed run is resumed, not re-planned: `state_machine.resume()` returns it
  to `AGENTS_RUNNING` and the persisted plan, assignments, patch artifacts and
  verification attempts are reused (`ORCHESTRATION_RESUMED`).
- Reviewers are not plan steps. They run in the review phase as their own
  read-only assignments, which is what makes self-review structurally
  impossible rather than merely discouraged.

The outer `Task.status` machine is untouched. Each inner state maps to exactly
one outer status (`state_machine.TASK_STATUS`), and `NEEDS_HUMAN` maps to
`NEEDS_REVIEW`, so the existing frontend, SSE feed and approval flow keep
working.

## 13. The two gates

**Gate 1 — orchestrator approval.** After every assignment has run and its patch
has been integrated, `agent_reviews.run_reviews` executes the required reviewers
(`code_reviewer`, plus `security_reviewer` when the task is security-sensitive).
Each reviewer is a real agent run with a read-only tool set, the integrated diff
and the recorded command evidence. `orchestration.policies.decide` then maps the
review to `APPROVE / REQUEST_REVISION / REJECT / REASSIGN / ESCALATE` and:

- refuses to approve a finding the reviewer marked blocker/major;
- refuses to approve a code change with no successful command evidence;
- demotes a revision decision to `ESCALATE` once `MULTI_AGENT_MAX_REVISIONS` is
  spent;
- consolidates the findings into one feedback message per round (no
  one-call-per-nitpick loop) and routes it to the specialist that owns it.

### 13.1 Revision routing and reassignment

`agents/routing.py` decides who owns a finding. It scores the **whole** finding
against the registry's capabilities — category, title, description/message,
evidence, affected paths, suggested remediation, and (for a failed check) the
check name plus its output — with fixed weights:

| Signal | Weight |
| --- | --- |
| test path (`tests/`, `test_*.py`, `*.test.ts`, `conftest.py`) | 6 → `test_engineer` |
| pipeline path (`.github/`, `Dockerfile`, `docker-compose*`, `tox.ini`, ...) | 6 → `cicd_fixer` |
| security-ish path (`auth*`, `security*`, `sandbox*`, `middleware`) | 2 → `security_reviewer` |
| explicit category (`tests`, `pipeline`, `security`, `correctness`, ...) | 4 |
| title / description / evidence / suggestion keyword match | 3 / 2 / 2 / 1 |

A keyword term counts once per field, so stuffing a word cannot hijack routing.
Scores are deterministic; a tie is broken by a fixed priority order
(`security_reviewer`, `cicd_fixer`, `test_engineer`, `issue_fixer`). A finding
with no signal at all falls back to `issue_fixer` **with a recorded reason**
("no routing signal"), not silently.

A decision has two roles:

- **owner** — the specialist accountable for the class of finding. A security
  finding's owner is `security_reviewer`.
- **actor** — the *modifying* specialist that must act. A reviewer cannot edit
  code, so a security finding's actor is `issue_fixer`, and the security
  reviewer's attestation is added to the next review round
  (`requires_attestation`).

Routing drives three outcomes, all recorded as an `AGENT_REVISION_ROUTED`
event with the owner, actor, mode, signals and scores:

| Situation | Behaviour |
| --- | --- |
| actor already assigned | that assignment is re-opened (`assigned`) |
| actor not in the plan, `MULTI_AGENT_REASSIGN=1`, under the assignment cap | one bounded reassignment is created with the policy scope and acceptance criteria (`reassigned`) |
| actor not in the plan, reassignment disabled or capped out | `NEEDS_HUMAN` with `revision_required_specialist_unavailable: ... replanning is required` |

There is no "last modifying assignment" fallback: re-opening an unrelated
specialist would attribute a fix to an agent that does not own the problem.
Reassignment is bounded by the same revision budget and the
`MULTI_AGENT_MAX_ASSIGNMENTS` cap, so it cannot loop.

**Gate 2 — deterministic verification.** `verification.runner` runs, over the
integrated canonical workspace:

1. `git_state` (HEAD still the planned base, no conflict markers)
2. `base_commit`
3. `final_diff` (change exists, within `VERIFICATION_DIFF_MAX_BYTES`)
4. `allowed_paths` (union of the *modifying* assignments' scopes; fails closed)
5. `secrets` (added lines only; locations reported, never the value)
6. `generated_files`
7. `workflow_integrity` (a CI fix may not delete a test invocation or step)
8. `focused_tests` / `replay_command` — the specialist's own commands are
   re-executed, and FixHub records its own exit code
9. configured `backend_tests`, `frontend_tests`, `lint`, `types`, `build`

A mandatory check that fails or errors blocks publication. A check that cannot
run is `SKIPPED` with its reason and is never counted as a pass. A failed
mandatory check becomes a bounded, targeted repair round routed to the
responsible agent (test failure → `test_engineer`, pipeline → `cicd_fixer`,
scope/secret/diff → `issue_fixer`) before escalating.

Publication is unchanged: `tasks/service._publish_outcome` is the single path
both modes call, so the green-upstream guard, the `AUTO_PUBLISH=0` human gate and
`_publish_task` (one branch, one commit, one PR) apply identically.

## 14. Isolation, patching and concurrency

- A modifying agent gets a full copy of the canonical workspace **outside** it
  (`<WORKSPACE_ROOT>/.agents/task-<id>/run-<run_id>`), with `.git` excluded and
  ignored directories skipped; tracked files that the ignore list would drop are
  restored, so a reported deletion is always a real one.
- Read-only agents share one snapshot, refreshed at the start of each review
  round so reviewers judge the tree after integration.
- Patch extraction never touches the canonical index or HEAD: it stages the
  agent copy through a temporary `GIT_INDEX_FILE` (`--work-tree`), and diffs
  against a dangling `commit-tree` baseline that represents the canonical tree
  **as it is now**. That is what lets a second agent's patch, or a revision
  patch, apply cleanly on top of an already-integrated first patch.
- Integration validates structure (no traversal/absolute paths), validates scope,
  runs `git apply --check`, and only then applies. A patch that reverses cleanly
  is treated as already applied, which makes resume and re-dispatch idempotent;
  anything else is a conflict and never half-writes the tree.
- The scheduler runs read-only assignments concurrently up to
  `MULTI_AGENT_PARALLELISM`; modifying assignments run one at a time
  (`MULTI_AGENT_PARALLEL_WRITES=0`) so the canonical tree is never edited by two
  agents at once. Each worker thread opens its own session.
- `dedupe_key` makes assignment creation idempotent, so a replayed webhook, a
  retried queue job or a second scheduler tick collapse onto the existing rows.
- **Under `SANDBOX_BACKEND=firecracker` every workspace gets its own microVM.**
  `sandbox/firecracker.vm_id_fields()` maps `task-<id>` → `<id>`,
  `task-<id>/run-<r>` → a reserved agent id, and `task-<id>/snapshot` → a
  reserved snapshot id, so the jail dir, netns/TAP, overlay, cgroup, vsock CID
  and owner file are still derived from one integer (the code paths that matter
  for isolation are unchanged) while no two agents share a prison. The CID space
  is split into task/agent/snapshot bands so the three kinds can never collide.
  The owner record carries `parent_task_id`, so the orphan reaper resolves an
  agent VM's lease through the task that owns it. A modifying agent's guest tree
  is reconciled onto its host copy before the patch is extracted, and the VM is
  destroyed with the copy. This path is **not yet verified on real KVM
  hardware** and is gated off by default (`MULTI_AGENT_FIRECRACKER=0`); see
  section 18.

## 15. API

All routes use the existing session auth. Ownership is enforced by scoping the
query to `Task.owner_id`: another user's task is indistinguishable from a missing
one (404). Mutations require the same-origin CSRF check.

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/api/tasks/{id}/agents` | run snapshot, plan, assignments, runs, reviews, verification, totals |
| GET | `/api/tasks/{id}/agents/plan` | plan version + steps + skipped reasons |
| GET | `/api/tasks/{id}/agents/verification` | verification summary + report ref |
| GET | `/api/tasks/{id}/agents/events?after=&limit=` | agent event stream for the timeline |
| GET | `/api/tasks/{id}/agents/reviews` | reviewer verdicts with findings |
| GET | `/api/agents/runs/{run_id}` | one run: budget, tools, tokens, latency, stop reason, artifacts |
| POST | `/api/tasks/{id}/agents/assignments/{aid}/cancel` | cancel one assignment (also sets the task's cancel flag) |
| POST | `/api/tasks/{id}/agents/assignments/{aid}/retry` | re-open a terminal assignment and requeue |
| POST | `/api/tasks/{id}/agents/escalate` | hand the task to a human, stop the run |

No endpoint returns prompt text, file bodies or credentials; artifact references
are relative paths under `ARTIFACT_ROOT`.

## 16. Security analysis

Preserved, unchanged:

- Webhook HMAC verification, unprivileged API/worker, Firecracker boundary,
  `fixhub-netd` privileged socket, workspace leases/fencing/authorization.
- FixHub remains the only component that commits, pushes, opens or updates a PR.
  No agent receives a GitHub token: agents run in the worker, with the existing
  tool layer, and `git push` / `gh` / `curl` are refused by the tool policy on
  top of being absent from the agent tool set.
- `fixhub` remains the only publisher; the multi-agent path cannot reach
  `_publish_task` without passing Gate 1 and Gate 2.

New controls:

- **Server-side permissions.** `ToolPolicy` is enforced inside
  `agent/loop._execute`, not requested from the model. Read-only agents have no
  write tools at all, and a write outside the assignment scope is refused even
  if the model attempts it.
- **No self-approval.** Reviewer runs are separate `AgentRun` rows with a
  reviewer assignment; `agent_reviews.policies` refuses a verdict whose reviewer
  is the author, and the tests assert it.
- **No verification bypass.** The state machine has no edge from
  `AGENT_REVIEW`/`AGENTS_RUNNING` to `READY_FOR_PR`; only `VERIFYING` can produce
  it, and only when every mandatory check passed. `AUTO_PUBLISH` is applied after
  verification, never before.
- **Allowed paths cannot be widened by a reviewer.** Gate 2 builds its scope
  union from modifying assignments only.
- **Untrusted content.** Issue text, CI logs and repository content enter prompts
  as labelled evidence; findings are parsed defensively. A malformed reviewer
  verdict becomes `REQUEST_REVISION`, never an approval.
- **Integration as a boundary.** An agent's output is a patch that must pass
  structure, scope and `git apply --check` before touching the canonical tree, so
  a malicious agent cannot write arbitrary paths or half-apply a change.

Residual risks are listed in section 18.

## 17. Testing

New multi-agent tests: **130 test functions in 12 files** (140 collected cases with
parametrisation), all passing.

| File | Tests | Covers |
| --- | --- | --- |
| `tests/test_agent_contracts.py` | 17 | assignment/scope/report/review/plan validation, unsupported test claims |
| `tests/test_agent_registry.py` | 14 | roster, prompts, tool sets, budget clamping, tool policy |
| `tests/test_orchestration_state.py` | 8 | declared edges, CAS losers, idempotency, task mapping |
| `tests/test_orchestration_planner.py` | 11 | classification (docs/app/CI/security), routing, deps, skipped reasons |
| `tests/test_workspaces_patches.py` | 11 | copy isolation, patch extraction vs live tree, baseline without any git identity (the CI failure), scope rejection, idempotent/conflicting integration |
| `tests/test_verification_checks.py` | 19 | every Gate 2 check, replay allowlist, skip-is-not-pass |
| `tests/test_orchestration_flow.py` | 12 | end-to-end multi-agent run, verification-failure repair, reassignment to the owning specialist, escalation when reassignment is disabled, security attestation, persistent-block escalation, Firecracker refusal and preflight, scope escape, single-mode parity |
| `tests/test_agent_api.py` | 5 | owner scoping, 404 isolation, cancel/retry/escalate |
| `tests/test_multi_agent_reliability.py` | 10 | dedupe, resume, cancellation, stale worker, budget, plan reuse |
| `tests/test_migrations_multi_agent.py` | 2 | 0012 upgrade/downgrade round-trip |
| `tests/test_agent_routing.py` | 12 | owner/actor split, CI and test routing, security attestation, misleading and missing categories, determinism, tie-break, registered-and-modifying invariant, classifier delegation |
| `tests/test_multi_agent_firecracker.py` | 9 | per-workspace VM identity, CID bands, lease resolution through the parent task, cleanup of agent/snapshot VMs, preflight refusal, guest sync before patch extraction, failed sync never yielding an empty patch |

Full backend suite (SQLite, no Docker, no network):

```
803 passed, 28 skipped, 13 errors in 421s
```

- **0 failures.** The 13 errors are `tests/test_phase4_pg.py`, which requires a
  live PostgreSQL and Redis; neither is available in this environment and the
  project's existing policy is that those tests are environment-gated
  (`PostgreSQL test dependency unavailable: docker info failed`). They are
  unrelated to this change and must be reported as not run, not as passing.
- The 28 skips are the suite's existing environment-gated tests (Node, live
  GitHub, the real-microVM suite), unchanged in count.
- Frontend: `npm test` → **113 passed (9 files)**; `npm run build`
  (`tsc --noEmit && vite build`) → **clean**. No frontend code changed in this
  release, so those runs are regression checks on the merged tree.
- The real-VM suite (`tests/test_sandbox_firecracker.py`) skips without
  `FIXHUB_FIRECRACKER_TEST=1`; it did not run here (no KVM host), so no
  Firecracker behaviour is claimed as verified.

## 18. Known limitations

1. **Firecracker is implemented but unverified, and gated off.** The mechanism
   exists (per-workspace VM identity, CID bands, lease resolution through the
   parent task, guest→host sync before patch extraction, per-run VM teardown),
   but it has never run on a real KVM host from this repository, because the
   development environment has no `/dev/kvm`, no jailer, no guest images and no
   `fixhub-netd`. With the default `MULTI_AGENT_FIRECRACKER=0` a multi-agent run
   under `SANDBOX_BACKEND=firecracker` is refused as `BLOCKED` with that reason;
   with the flag on it must still pass `agent_vm_preflight()` (Linux, `/dev/kvm`,
   boot artifacts, netd delegation or root) or it is refused with the specific
   missing piece. Remaining unverified assumptions, in order of risk:
   (a) the root-owned `fixhub-netd` daemon accepts the reserved agent/snapshot
   ids and derives per-id netns/TAP names for them;
   (b) per-VM resource cost (vcpu/mem per jail) is acceptable at
   `MULTI_AGENT_PARALLELISM`; modifying agents are serial by default, so the
   realistic ceiling is one agent VM plus the canonical VM;
   (c) guest→host reconcile cost per agent run on a large repository.
   Until the real-VM suite (`FIXHUB_FIRECRACKER_TEST=1`) passes with multi-agent
   enabled, **do not describe or deploy this as Firecracker-ready**; production
   stays on the host backend for multi-agent, or on single-agent under
   Firecracker.
2. **No frontend dashboard yet.** The API returns everything the dashboard
   needs (plan, assignments, runs, reviews, verification, events, totals), but
   the task-detail UI has not been extended in this release. Cost is not shown
   because no reliable per-token price is configured: tokens and call counts are.
3. **No per-repository rollout flag.** `EXECUTION_MODE` is deployment-wide and
   resolved per task at first claim.
4. **One queue.** Specialist execution runs inside the claiming worker (bounded
   concurrency via `MULTI_AGENT_PARALLELISM`), not on separate RQ queues. This
   keeps the task lease in one process and made crash recovery simpler; a
   dedicated specialist lane is a later optimisation.
5. **Write parallelism is off by default.** Independent modifying agents can be
   enabled with `MULTI_AGENT_PARALLEL_WRITES=1`, but same-file independence is
   not provable in general, so serial integration is the default.
6. **Benchmark is architectural.** `compare_modes.py` uses deterministic stubs
   (per the project's no-live-model test policy), so it measures agent runs, tool
   calls, wall time and outcomes, not model quality.
7. **SQLite migrations.** The historical alembic chain (0001–0011) cannot be
   replayed on SQLite because 0010 alters a constraint; production is PostgreSQL.
   The new revision itself is tested on SQLite.
8. **`MULTI_AGENT_MAX_WORKSPACES`** is enforced indirectly (one copy per active
   assignment, copies removed when the assignment ends); it is not a hard gate on
   concurrent directories.

## 19. Benchmark: single vs multi (deterministic stubs)

`python tests/benchmark/compare_modes.py`, recorded in
`backend/tests/benchmark/results/multi-agent-comparison.md`:

```
scenario           mode   status      runs turns tools verify           secs  commit
01-off-by-one      single COMPLETED   0    1     1     -                1.53  True
01-off-by-one      multi  COMPLETED   2    2     3     PASSED           2.45  True
02-docs-typo       single COMPLETED   0    1     1     -                1.02  True
02-docs-typo       multi  COMPLETED   2    2     3     PASSED           1.94  True
```

Reading this honestly:

- Both modes reached the same verified result on the same fixtures.
- Multi-agent cost **two** model conversations (implementer + reviewer) where
  single-agent used one, and **+73% wall time** on these tiny fixtures. There is
  no speed-up to claim at this size: the extra work buys an independent review
  and a recorded deterministic verification the single-agent path does not
  produce.
- The overhead scales with the number of selected agents, which is why routing is
  dynamic: a documentation task selects one implementer, and the five-agent
  routes are reserved for complex or security-sensitive work.
- Real-agent reliability numbers must come from `runner.py` with a live
  provider; they were not run here (no live model calls in this environment).

## 20. Rollout and rollback

See [`docs/operations/multi-agent.md`](../operations/multi-agent.md): enabling
the flag, the migration, the safe rollout order, operational endpoints, and the
rollback (a configuration change; existing tasks keep their persisted mode).
