# Multi-agent execution: rollout, rollback and operations

The multi-agent pipeline is shipped **dark**. `EXECUTION_MODE` defaults to
`single`, and every new code path is additive, so an existing deployment behaves
exactly as before until the flag is turned on.

Design and architecture: [`docs/architecture/multi-agent-system.md`](../architecture/multi-agent-system.md).

## 1. What changes in the deployment

Nothing in the process topology. The API and the RQ worker are the same
processes, on the same queues, with the same privileges. A multi-agent task:

1. is claimed by the existing worker (`claim_task`, lease + fencing unchanged);
2. runs the orchestrator inside that job, in the same sandbox backend;
3. creates isolated per-agent workspace copies under
   `<WORKSPACE_ROOT>/.agents/task-<id>/`, outside the canonical workspace;
4. publishes through the same `_publish_outcome` → `_publish_task` path as the
   single-agent flow (one branch, one commit, one PR).

`SANDBOX_BACKEND=firecracker` is refused with `BLOCKED` for multi-agent tasks in
this release: the per-task microVM is provisioned from the canonical workspace
and cannot host isolated agent copies. Run multi-agent with `SANDBOX_BACKEND=host`
until the guest-per-assignment path exists.

## 2. Enabling

Set on the API **and** the worker, then restart both:

```bash
EXECUTION_MODE=multi            # single (default) | multi
MULTI_AGENT_PLANNER=policy      # policy (default) | llm
AUTO_PUBLISH=1                  # 0 keeps the human NEEDS_REVIEW gate
```

The worker validates the configuration at startup and refuses to boot on a
typo (`unsupported EXECUTION_MODE=...`), so a misconfiguration is loud rather
than silently single-agent.

Optional tuning (defaults shown):

```bash
MULTI_AGENT_MAX_ASSIGNMENTS=6   # assignments per task (hard cap)
MULTI_AGENT_MAX_REVISIONS=2     # reviewer/verification repair rounds
MULTI_AGENT_PARALLELISM=2       # concurrent agents
MULTI_AGENT_PARALLEL_WRITES=0   # 1 allows concurrent *modifying* agents
MULTI_AGENT_REASSIGN=1          # 0 = escalate when the owning specialist is missing
MULTI_AGENT_FIRECRACKER=0       # 1 = allow multi-agent on the firecracker backend
FC_AGENT_VM_ID_BASE=100000000   # first VM id reserved for per-agent microVMs
AGENT_MAX_MODEL_CALLS=60
AGENT_MAX_TOOL_CALLS=90
AGENT_MAX_RUNTIME_S=900
AGENT_MAX_TOKENS=400000
AGENT_MAX_COMMANDS=40
ARTIFACT_ROOT=./artifacts       # patches + verification reports
ARTIFACT_MAX_BYTES=2000000
```

Gate 2 runs the checks that apply to the repository. Configure the ones that
exist; anything left empty is reported as **SKIPPED**, never as a pass:

```bash
VERIFICATION_BACKEND_TEST_CMD="python -m pytest -q"
VERIFICATION_FRONTEND_TEST_CMD="npm test -- --run"
VERIFICATION_LINT_CMD="ruff check ."
VERIFICATION_TYPE_CMD="mypy app"
VERIFICATION_BUILD_CMD="npm run build"
VERIFICATION_MAX_REPLAY_COMMANDS=4
VERIFICATION_COMMAND_TIMEOUT_S=600
VERIFICATION_DIFF_MAX_BYTES=400000
```

Commands must match the verification allowlist (`pytest`, `npm`, `npx`, `ruff`,
`mypy`, `tsc`, `go`, `cargo`, `make`, `tox`, ...). Anything else is refused with
`ERROR` and does not run.

### Sandbox compatibility

| `SANDBOX_BACKEND` | `EXECUTION_MODE` | Status |
| --- | --- | --- |
| `host` | `single` | supported (unchanged default) |
| `host` | `multi` | supported |
| `firecracker` | `single` | supported (unchanged) |
| `firecracker` | `multi` | **implemented, not verified on real hardware, gated off** |

`SANDBOX_BACKEND=firecracker` + `EXECUTION_MODE=multi` is refused as `BLOCKED`
by default, with the reason naming `MULTI_AGENT_FIRECRACKER`. Setting
`MULTI_AGENT_FIRECRACKER=1` does not force anything through: the run must also
pass `sandbox.firecracker.agent_vm_preflight()` (Linux, `/dev/kvm`, boot
artifacts present, `fixhub-netd` delegation or root), otherwise it is refused
with the specific missing piece. Multi-agent never downgrades to the host
sandbox to get past a Firecracker problem.

Enable it only on a host that has passed the real-VM suite:

```bash
FIXHUB_FIRECRACKER_TEST=1 pytest tests/test_sandbox_firecracker.py -q
cd backend && MULTI_AGENT_FIRECRACKER=1 pytest tests/test_multi_agent_firecracker.py -q
```

The mechanism is documented in `docs/architecture/multi-agent-system.md`
(sections 14 and 18): each agent workspace maps to its own reserved VM id, the
three VM kinds use separate vsock CID bands, the owner record carries the parent
task id so the reaper honours the task's lease, and a modifying agent's guest
tree is reconciled onto the host copy before the patch is extracted. The
unverified items are listed there; do not treat this path as production-ready
until they are checked on real hardware.

## 3. Database

One additive migration:

```bash
cd backend
alembic upgrade head          # includes 0012_multi_agent
```

It creates `orchestration_runs`, `execution_plans`, `agent_assignments`,
`agent_runs`, `agent_artifacts`, `agent_reviews`, `verification_runs`,
`agent_events` and adds `tasks.execution_mode` (`NOT NULL DEFAULT 'single'`).
No existing row is rewritten and no existing column changes shape, so tasks
created before the upgrade keep working and read as `single`.

PostgreSQL is required for the full historical chain (migration 0010 uses
`ALTER TABLE ... ADD CONSTRAINT`, which SQLite cannot execute). SQLite remains
supported for development databases created from the ORM metadata and for the
test suite.

## 4. Safe rollout sequence

1. Deploy the code with `EXECUTION_MODE=single` (the flag default). Ship the
   migration in the same release.
2. Verify the single-agent path is healthy (normal task, one PR).
3. Set `EXECUTION_MODE=multi` on the worker, restart, and watch the first few
   tasks in `/api/tasks/{id}/agents` and the task timeline.
4. Leave `AUTO_PUBLISH=0` for the first multi-agent tasks if you want a human to
   see the diff before anything is pushed: the task stops at `NEEDS_REVIEW` with
   the workspace intact, exactly like the single-agent review gate.

There is no per-repository switch in this release: the flag is deployment-wide
and is resolved **once per task, at first claim**, then persisted on the task.
`MULTI_AGENT_PLANNER=llm` spends one extra provider call per task to propose a
plan; the proposal is validated against the registry, clamped to
`MULTI_AGENT_MAX_ASSIGNMENTS` and rejected if it omits review.

## 5. Rollback

Rollback is a configuration change, not a data migration:

```bash
EXECUTION_MODE=single   # on API + worker, then restart
```

- New tasks run the original single-agent path.
- Tasks already running keep the mode persisted on the row and finish in that
  mode; nothing switches architecture mid-task. A task whose worker died before
  claiming stays `execution_mode=''` and adopts whatever the deployment says at
  its first claim.
- Orchestration rows are inert under `single`: no code path reads them unless
  the task's mode is `multi`.

Optional schema rollback (drops the eight new tables and `execution_mode`; the
`tasks` rows themselves survive):

```bash
cd backend && alembic downgrade -1
```

Only run it after every multi-agent task has finished.

### Re-queueing a task stuck mid-orchestration

The worker restarts the inner machine from the persisted plan on the next
attempt (`ORCHESTRATION_RESUMED` event, no re-planning). If you want a human to
take over instead, use the API:

```bash
POST /api/tasks/{id}/agents/escalate    # -> NEEDS_REVIEW, agents stop
POST /api/tasks/{id}/agents/assignments/{assignment_id}/retry
```

## 6. Operating it

Where to look, in order:

| Question | Where |
| --- | --- |
| What is the orchestrator doing? | `GET /api/tasks/{id}/agents` → `run.status` |
| What was planned, and why? | `GET /api/tasks/{id}/agents/plan` (steps + `skipped` reasons) |
| What did each agent do? | `GET /api/agents/runs/{run_id}` (budget, tools, tokens, stop reason) |
| What did the reviewers say? | `GET /api/tasks/{id}/agents/reviews` |
| Did Gate 2 pass? | `GET /api/tasks/{id}/agents/verification` (+ report artifact) |
| Timeline for a human | `GET /api/tasks/{id}/agents/events` |
| Why did a revision go to that agent? | the `AGENT_REVISION_ROUTED` event: `owner`, `actor`, `mode`, `signals`, `scores`, `feedback` |

Common terminal states:

- `NEEDS_HUMAN` + task `NEEDS_REVIEW`: review blocked, verification failed, or
  an assignment could not run. Nothing was pushed. Read
  `orchestration_runs.error`; it names the failing check or assignment.
- `BLOCKED` + task `BLOCKED`: configuration refusal, notably Firecracker
  (multi-agent on Firecracker is gated off; see "Sandbox compatibility").
- `NEEDS_HUMAN` with `revision_required_specialist_unavailable` in
  `orchestration_runs.error`: a finding was owned by a specialist that is not in
  the plan and bounded reassignment is disabled (`MULTI_AGENT_REASSIGN=0`) or
  the assignment cap is reached. The message names the specialist; re-plan the
  task rather than expecting an unrelated agent to have fixed it.
- `FAILED`: an agent or the orchestrator crashed outside the recoverable paths.

Housekeeping:

- Agent workspace copies live under `<WORKSPACE_ROOT>/.agents/` and are removed
  when the task finishes (`cleanup_task`). A crashed worker can leave one behind;
  deleting `<WORKSPACE_ROOT>/.agents/task-<id>` is always safe.
- Patches and verification reports live under `ARTIFACT_ROOT/task-<id>/`. The
  database stores only the relative reference, a SHA-256 and the size, so a
  report can be retained or purged without touching rows.
- Verification removes the caches a test run creates (`.pytest_cache`,
  `__pycache__`, `.ruff_cache`, `.mypy_cache`, `.tox`) from the workspace before
  publication, so they can never be committed.

Signals worth alerting on (all derivable from the tables above): agent runs
ending `BLOCKED`/`FAILED`, verification `FAILED` rate, revisions per task
(`orchestration_runs.revision_rounds` approaching `MULTI_AGENT_MAX_REVISIONS`),
escalation rate (`NEEDS_HUMAN`), and patch-integration conflicts
(`ESCALATED` events whose reason contains "patch could not be applied").

## 7. Benchmarking before/after

```bash
cd backend
python tests/benchmark/runner.py            # existing single-agent suite
python tests/benchmark/compare_modes.py     # single vs multi on identical fixtures
```

`compare_modes.py` uses deterministic stubs (no network, no paid API) and
writes `tests/benchmark/results/multi-agent-comparison.md`. It measures
architecture overhead on the same fixes, not model quality: use `runner.py`
with a real provider for reliability numbers.

## 8. Running the multi-agent tests

```bash
cd backend

# Routing and reassignment (no database, no model)
./.venv/Scripts/python.exe -m pytest tests/test_agent_routing.py -q

# Orchestration end to end (stubbed model, real orchestrator/gates/publication)
./.venv/Scripts/python.exe -m pytest tests/test_orchestration_flow.py -q

# Patch extraction and integration
./.venv/Scripts/python.exe -m pytest tests/test_workspaces_patches.py -q

# Per-agent Firecracker identity, lease resolution and guest sync
./.venv/Scripts/python.exe -m pytest tests/test_multi_agent_firecracker.py -q

# Real microVMs: Linux + KVM + jailer + images only (skips elsewhere)
FIXHUB_FIRECRACKER_TEST=1 ./.venv/Scripts/python.exe -m pytest tests/test_sandbox_firecracker.py -q

# Whole portable suite (PostgreSQL/Redis tests error without Docker services)
./.venv/Scripts/python.exe -m pytest tests/ -q --ignore=tests/test_sandbox_firecracker.py
```

The PostgreSQL/Redis module (`tests/test_phase4_pg.py`) reports errors when
those services are absent; that is environment gating, not a regression, and
must be reported as such rather than counted as passing.
