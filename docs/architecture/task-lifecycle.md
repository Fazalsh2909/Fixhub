# Task lifecycle

A task is one unit of work: one repository, one branch, one pull request, one attempt. This page enumerates every status, every allowed transition, and what causes each one.

## Statuses

| Status | Meaning | Occupies a concurrency slot | Has a lease |
| --- | --- | --- | --- |
| `QUEUED` | Created, waiting for a worker | No | No |
| `RUNNING` | Claimed by a worker and executing | Yes | Yes |
| `AWAITING_CI` | PR published; waiting for GitHub checks | Yes | No |
| `NEEDS_REVIEW` | Work preserved, waiting for a human to approve publishing | No | No |
| `COMPLETED` | Terminal success (or a verified no-change outcome) | No | No |
| `FAILED` | Terminal failure with a recorded error | No | No |
| `BLOCKED` | Terminal stop caused by missing capability (key, clone source, sandbox) | No | No |
| `CANCELLED` | Terminal stop requested by a user or a cleanup action | No | No |

Only `RUNNING` and `AWAITING_CI` count against `MAX_RUNNING_*` caps. `QUEUED` is backlog and must never block new work — a cap-limited creation is recorded as `QUEUE_WAITING` and retried by the reconciler, not treated as a failure.

## Allowed transitions (`tasks/service.py`)

```python
ALLOWED = {
  "QUEUED":       {"RUNNING", "CANCELLED", "FAILED"},
  "RUNNING":      {"COMPLETED", "BLOCKED", "NEEDS_REVIEW", "CANCELLED",
                   "AWAITING_CI", "QUEUED", "FAILED"},
  "AWAITING_CI":  {"COMPLETED", "RUNNING", "FAILED", "QUEUED"},
  "NEEDS_REVIEW": {"COMPLETED", "FAILED", "CANCELLED", "RUNNING"},
  "FAILED":       {"RUNNING", "QUEUED"},
  "BLOCKED":      {"RUNNING", "QUEUED"},
  "CANCELLED":    set(),
  "COMPLETED":    set(),
}
```

Transitions are applied through `cas_status(db, task_id, expect, new, **fields)`, a compare-and-swap `UPDATE … WHERE status IN (expect)`. Two consequences:

- A double-clicked retry is serialized: exactly one request re-queues the row.
- A worker that lost its claim cannot overwrite a status that moved on.

## State machine

```mermaid
stateDiagram-v2
  [*] --> QUEUED: webhook or Fix button
  QUEUED --> RUNNING: claim_task (lease)
  QUEUED --> CANCELLED: cancel before claim
  QUEUED --> FAILED: enqueue never succeeded and retries exhausted

  RUNNING --> COMPLETED: no changes, or verified success
  RUNNING --> AWAITING_CI: published (auto or after approval)
  RUNNING --> NEEDS_REVIEW: review gate, gate failure, crash with work
  RUNNING --> BLOCKED: missing key / clone source / sandbox
  RUNNING --> CANCELLED: cancel flag observed
  RUNNING --> FAILED: crash, usage limit, publish failure
  RUNNING --> QUEUED: lease expired (recovery)

  AWAITING_CI --> COMPLETED: checks green
  AWAITING_CI --> RUNNING: repair round enqueued (≤3)
  AWAITING_CI --> FAILED: repair budget exhausted / CI unobservable
  AWAITING_CI --> QUEUED: re-queued by recovery

  NEEDS_REVIEW --> AWAITING_CI: approve → publish
  NEEDS_REVIEW --> RUNNING: explicit re-run
  NEEDS_REVIEW --> CANCELLED: cancel
  NEEDS_REVIEW --> FAILED: publish failure during approve

  FAILED --> QUEUED: POST /api/tasks/{id}/run
  BLOCKED --> QUEUED: POST /api/tasks/{id}/run
  COMPLETED --> [*]
  CANCELLED --> [*]
```

Note: the diagram shows `NEEDS_REVIEW → AWAITING_CI` because `approve_task` publishes and the publish path sets `AWAITING_CI`. The literal `ALLOWED` map permits `NEEDS_REVIEW → COMPLETED` (used for a no-change outcome) and `→ FAILED` (publish error).

## Detailed path for one run

```mermaid
sequenceDiagram
  participant API
  participant DB
  participant Q as Redis/RQ
  participant W as Worker
  participant S as service.run_task_inline
  participant GH as GitHub
  participant SB as Sandbox

  API->>DB: INSERT task (status=QUEUED, dedupe keys)
  API->>Q: enqueue_for_task(task_id)
  W->>Q: dequeue
  W->>S: run_task_job(task_id)
  S->>DB: claim_task → RUNNING + lease + claimed_by
  S->>DB: capacity + usage limit checks
  S->>GH: resolve installation token (user provenance revalidated)
  S->>S: clone_repo → WORKSPACE_ROOT/task-{id}
  S->>S: ensure_branch (deterministic per task)
  S->>SB: provision/create + sync tokenless tree
  S->>DB: AGENT_STARTED
  S->>S: run_agent loop (tools over sandbox)
  S->>SB: sync guest→host, verify declared edits
  alt AUTO_PUBLISH = 0
    S->>DB: NEEDS_REVIEW (workspace preserved)
  else AUTO_PUBLISH = 1
    S->>GH: commit, push, create/update PR
    S->>DB: AWAITING_CI
    S->>SB: destroy
  end
```

## What decides each outcome

| Outcome | Deciding code | Notes |
| --- | --- | --- |
| `COMPLETED` with `no_changes: True` | `_no_changes_outcome` | Agent finished but produced no diff. Never claims a fix it did not make. |
| `COMPLETED` after approve + green CI | `approve_task` → `_publish_task` → `ciwatch` | |
| `AWAITING_CI` | `_publish_task` | Also emits `PR_CREATED` then `AWAITING_CI` |
| `NEEDS_REVIEW` | `_preserve_partial_work`, `_workspace_sync_incomplete`, gate/publish refusal, `AUTO_PUBLISH=0` | Workspace is preserved, never wiped |
| `BLOCKED` | `_deny_github_authorization`, `sandbox` failure, missing clone source | Capability problem, not a code problem |
| `FAILED` | crash, usage limit, publish error, repair budget exhausted, unobservable CI | Error text carries the real cause |
| `CANCELLED` | `cancel_requested` observed at a checkpoint | See below |
| `QUEUED` (again) | lease expiry sweep | `lease_expired` event, `claimed_by` cleared |

## Cancellation

`cancel_requested` is a column, not a signal. The worker observes it at defined checkpoints:

- immediately after claim, before any work (`CANCELLED` at `claim`)
- every agent-loop iteration
- before every tool call

A `QUEUED` task is cancelled outright with a CAS, so no worker ever picks it up. A terminal task returns `{"already_terminal": true}` and changes nothing. There is no force-kill: a run inside a long tool call finishes that call before stopping.

## Idempotency and duplicate suppression

Three separate mechanisms, each with a distinct job:

1. **Webhook delivery dedupe** — `webhook_deliveries.delivery_id` unique. A redelivered event is recognised before any handler runs.
2. **Task identity dedupe** — `tasks.dedupe_key` (`ci:<repo>:<head_sha>`) and `tasks.active_issue_key` (`issue:<repo>:<number>`), both unique with `NULL` released on terminal transition.
3. **Job dedupe** — `queue.job_id_for_task` produces deterministic RQ job ids so a reconciler cannot enqueue the same task twice.

Together these mean a duplicated webhook, a duplicated reconciler tick and a duplicated user click all converge on the same task row.

## Superseded runs

Before spending an agent run, and again before publishing, the service checks whether a *green* FixHub pull request already touches the same files (`_green_upstream_fix`). If so the task completes as `SUPERSEDED` — a recorded reason, not a silent skip.

This exists because two concurrent runs on one repository would otherwise rewrite the same fix.

## Next

- [Agent architecture](agent-architecture.md)
- [Queue and worker architecture](queue-and-worker-architecture.md)
- [Task states reference](../reference/task-states.md)
- [Retries and recovery](../core-workflows/retries-and-recovery.md)
