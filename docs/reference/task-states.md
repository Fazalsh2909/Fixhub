# Task states

Reference for `tasks.status` and `task_events.type`. For the narrative version see [Task lifecycle](../architecture/task-lifecycle.md).

## Statuses

| Status | Terminal | Slot | Meaning | Typical cause |
| --- | --- | --- | --- | --- |
| `QUEUED` | no | no | Created, not yet claimed | Webhook, Fix button, retry |
| `RUNNING` | no | yes | Claimed and executing | `claim_task` won |
| `AWAITING_CI` | no | yes | PR published, watching checks | `_publish_task` |
| `NEEDS_REVIEW` | no | no | Work preserved for a human | `AUTO_PUBLISH=0`, sync incomplete, CI-weakening block, crash with changes |
| `COMPLETED` | yes | no | Success or verified no-change | Green CI, or `no_changes: True` |
| `FAILED` | yes | no | Attempt failed | Crash, publish error, usage limit, repair budget exhausted |
| `BLOCKED` | yes | no | Capability missing | No LLM key, no clone source, sandbox unavailable, GitHub authorization required |
| `CANCELLED` | yes | no | Stopped by request | User cancel, bulk cleanup |

"Slot" means counted against `MAX_RUNNING_*`.

## Transition matrix

| From | Allowed to |
| --- | --- |
| `QUEUED` | `RUNNING`, `CANCELLED`, `FAILED` |
| `RUNNING` | `COMPLETED`, `BLOCKED`, `NEEDS_REVIEW`, `CANCELLED`, `AWAITING_CI`, `QUEUED`, `FAILED` |
| `AWAITING_CI` | `COMPLETED`, `RUNNING`, `FAILED`, `QUEUED` |
| `NEEDS_REVIEW` | `COMPLETED`, `FAILED`, `CANCELLED`, `RUNNING` |
| `FAILED` | `RUNNING`, `QUEUED` |
| `BLOCKED` | `RUNNING`, `QUEUED` |
| `CANCELLED` | — |
| `COMPLETED` | — |

All transitions go through `cas_status(db, task_id, expect, new, **fields)`.

## Event types

Events are written by `service._event`, `ide._event`, `webhook.py`, `ciwatch.py` and the queue. `data_json` is a JSON object encoded as a string, truncated at 4000 characters.

### Lifecycle

| Type | Payload keys | When |
| --- | --- | --- |
| `TASK_CREATED` | `trigger`, `issue` | Task row inserted |
| `QUEUED` | `reason` | Re-queued by recovery (`lease_expired`) |
| `QUEUE_WAITING` | cap reason | Concurrency cap hit |
| `QUEUE_FAILED` | `error` | Enqueue failed |
| `AGENT_STARTED` | — | Loop begins |
| `AGENT_FINISHED` | `summary`, `result` | Loop returns |
| `SKILL_SELECTED` | `skill`/`name`/`path` | Skill resolved |
| `SKILL_LOAD_FALLBACK` | `error` | Instruction doc missing |
| `SUPERSEDED` | reason | A green FixHub PR already covers the same files |
| `NEEDS_REVIEW` | `reason`, `branch` | Work preserved |
| `COMPLETED` | — | Success |
| `FAILED` | `reason` | Failure |
| `BLOCKED` | `reason` | Capability missing |
| `CANCELLED` | `at`/`reason` | Cancelled |
| `CANCEL_REQUESTED` | — | Flag set (not yet observed) |
| `CHAT_MSG` | `message` | Review note |

### Agent tool activity

| Type | Payload keys |
| --- | --- |
| `TOOL_CALL` | `tool`, `args`, `ok`, `blocked`, `stalled`, `step`, `summary`, `exit_code`, `cwd`, `duration_ms`, `timed_out`, `output` |
| `FILE_CHANGED` | `tool`, `args.path`, `ok` |
| `COMMAND_RUN` | `tool`, `command`, `exit` / `exit_code`, `args` |

`FILE_CHANGED` and `COMMAND_RUN` share a payload with their `TOOL_CALL` so the UI can merge them into one row.

### Sandbox

| Type | Meaning |
| --- | --- |
| `VM_PROVISIONED` | MicroVM booted |
| `VM_SYNCED` | Guest→host sync completed |
| `SANDBOX_UNAVAILABLE` | Provision failed |
| `WORKSPACE_SYNC_INCOMPLETE` | Declared edits missing from host (`missing` list) |
| `SYNC_ANOMALY` | Host workspace contained unexpected changes |

### CI

| Type | Meaning |
| --- | --- |
| `CI_CONTEXT_LOADED` | Context assembled at creation |
| `CI_CONTEXT_ENRICHED` | Additional run details fetched |
| `CI_EVIDENCE` | Log tail obtained (`has_logs`, `has_workflow`, `signal`) |
| `CI_CHECKOUT` | Failing SHA checked out |
| `CI_REPAIR_WORKSPACE` | Repair workspace prepared |
| `CI_WORKFLOW_EDITED` | A workflow file changed |
| `CI_WEAKENING_WARNING` | Diff weakens CI, gate is `warn` |
| `CI_WEAKENING_GATE` | Diff weakens CI, gate is `block` |
| `CI_PASSED` | Checks green |
| `CI_FAILED` | Checks red |
| `CI_REPAIR_STARTED` | Repair round enqueued |
| `CI_ALREADY_GREEN` | Already green at publish |
| `CI_UNOBSERVABLE` | Too many ticks without a conclusion |

### Publishing

| Type | Meaning |
| --- | --- |
| `COMMIT_CREATED` | Commit made (`sha`) |
| `PR_CREATED` | PR opened/reused (`pr`, `url`) |
| `AWAITING_CI` | Status set (`pr`, `sha`) |

### Lease and limits

| Type | Meaning |
| --- | --- |
| `LEASE_RENEWED` | Heartbeat (hidden in the UI) |
| `LEASE_LOST` | Fencing failure |
| `USAGE_LIMIT_HIT` | Request/token/daily cap |
| `GITHUB_AUTHORIZATION_REQUIRED` | Actor must re-authorize |
| `CONTEXT_MISMATCH` | Task context does not match the workspace |

## UI mapping

`frontend/src/activity.ts::formatLifecycleActivity` maps each type to a title, tone and kind. Notable mappings:

| Type | UI treatment |
| --- | --- |
| `LEASE_RENEWED` | Dropped (`null`) — not user-visible |
| `PR_CREATED` | Kind `pull-request`, tone `ok`, with URL |
| `NEEDS_REVIEW` | Kind `review`, tone `warning` |
| `FAILED` | Tone `failed` with the error text |
| `BLOCKED` | Tone `warning` |
| `CI_WEAKENING_*` | Tone `warning` |
| `WORKSPACE_SYNC_INCOMPLETE` | Tone `failed`, lists up to 4 missing paths |

An unknown type falls back to a humanised label, so a new event type never breaks the feed.

## `currentActivity()` summary

| Status | Label |
| --- | --- |
| `QUEUED` | "Waiting for a worker" |
| `RUNNING` | The last activity's title (or "Starting the agent") |
| `AWAITING_CI` | "Waiting for CI" |
| `NEEDS_REVIEW` | "Waiting for your review" |
| `COMPLETED` | "Task completed" |
| `FAILED` | "Task failed" + error |
| `BLOCKED` | "Task blocked" + error |
| `CANCELLED` | "Task cancelled" |

## Next

- [Task lifecycle](../architecture/task-lifecycle.md)
- [API reference](api-reference.md)
- [Troubleshooting](../operations/troubleshooting.md)
