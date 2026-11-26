# GitHub issue to pull request

The complete path from an opened issue to a pull request, with the code that performs each step.

## Precondition

The repository must be **connected**: a `repositories` row with a non-empty `installation_id` whose GitHub identity is verified for the acting user (`backend/app/github/install.py::installation_verified_for_user`). A GitHub App installation is account-wide and is not consent for FixHub to work on a specific repository; unconnected repositories are ignored and never auto-created by a webhook.

## 1. Trigger

Two entry points create an issue task.

**Webhook** — `POST /webhooks/github` with `X-GitHub-Event: issues`, action `opened` or `reopened`:

```
backend/app/github/webhook.py::_handle_issue
```

Other actions on the same event are ignored. A `fixhub-fix` label is read but is not required.

**UI** — `POST /api/tasks/from-issue` with `{repository, issue_number}`:

```
backend/app/main.py::create_task_from_issue
```

This path requires an authenticated owner, an owned connected repository, CSRF, and a live GitHub fetch of the issue, so a stale UI cannot invent an issue.

## 2. Signature verification

```
backend/app/github/webhook.py::verify_signature
```

`X-Hub-Signature-256` must equal `sha256=` + HMAC-SHA256 of the raw request body keyed with `GITHUB_WEBHOOK_SECRET`. Missing or mismatched signatures are rejected before any handler runs. `X-GitHub-Delivery` is required; `X-GitHub-Event` selects the handler.

## 3. Durable dedupe

```
backend/app/github/webhook.py::_process_delivery
```

The delivery is inserted into `webhook_deliveries` with `state = "received"` before effects run, relying on the unique `delivery_id`. A replayed delivery therefore cannot execute twice. After the handler succeeds, `state` becomes `processed` with `processed_at`.

A crash between commit and effects leaves a row in `received`. `reprocess_pending_deliveries()` (called from the recovery sweep) re-applies deliveries stuck in `received` longer than `WEBHOOK_DELIVERY_STALE_S` (300 s). Handlers are idempotent, so replay cannot duplicate a task. Rows are pruned after `WEBHOOK_DELIVERY_RETENTION_HOURS` (168 h).

## 4. Task creation

```
backend/app/github/webhook.py::_insert_task, _active_issue_task
```

- `active_issue_key = "issue:<owner/repo>:<number>"` prevents a second active task for the same issue. The unique index enforces it; a concurrent insert loses and returns the existing task with `duplicate: "active_task"`.
- `dedupe_key` stays `NULL` for issue tasks; it is reserved for CI commits.
- Trigger policy for issue tasks is only the action filter — there is no workflow/branch allowlist to satisfy.
- The row is created with **`status="QUEUED"`**, `run_origin` and `run_actor_id` set when the trigger was a browser session.

```mermaid
sequenceDiagram
  participant GH as GitHub
  participant WH as webhook.py
  participant DB as Database
  participant Q as Queue
  participant W as Worker

  GH->>WH: POST /webhooks/github
  WH->>WH: verify_signature
  WH->>DB: INSERT webhook_deliveries (received)
  WH->>DB: SELECT active issue task
  alt active task exists
    WH-->>GH: {ok, task_id, queued, duplicate: active_task}
  else
    WH->>DB: INSERT task (QUEUED)
    WH->>DB: INSERT TASK_CREATED
    WH->>Q: _start_task → enqueue_for_task
    Q-->>WH: {enqueued}
    WH-->>GH: {ok, task_id, queued}
  end
```

## 5. Queue insertion

```
backend/app/github/webhook.py::_start_task → tasks/queue.py::enqueue_for_task
```

On success the response carries `queued: true` and a `job_id`. On failure the task keeps `QUEUED`, a `QUEUE_FAILED` event and `task.error` are written, and the 60-second reconciler retries. `AUTO_RUN_ON_WEBHOOK` is deprecated and ignored: every created task is enqueued.

## 6. Claim

```
backend/app/tasks/service.py::claim_task
```

`QUEUED → RUNNING` via CAS, with `claimed_by`, `claimed_at` and `lease_expires_at`. The claim also enforces `MAX_RUNNING_TASKS_GLOBAL`, `MAX_RUNNING_PER_USER` and `MAX_RUNNING_PER_REPO`; a cap hit leaves the row `QUEUED` and records `QUEUE_WAITING`.

## 7. Workspace creation and checkout

```
backend/app/repo/workspace.py::clone_repo, checkout_ref
backend/app/github/publisher.py::ensure_branch
```

- `WORKSPACE_ROOT/task-{id}` is removed if present, then cloned.
- The task branch is deterministic: `fixhub-fixes/issue-<n>-task-<id>` (`branch_for_issue`).
- `ensure_branch` handles local-exists (checkout + fast-forward pull), remote-only (track checkout), and create-from-base.
- Workspace modes come from `WORKSPACE_DIR_MODE` (0770) and `WORKSPACE_FILE_MODE` (0644), so the publishing step — same service identity — can read and stage everything.

The installation token used for the clone is embedded in the URL and immediately registered for redaction.

## 8. Sandbox initialization

```
backend/app/sandbox/backend.py::get_backend
backend/app/sandbox/firecracker.py::provision   (firecracker)
backend/app/sandbox/sandbox.py::HostBackend     (host)
```

For `firecracker`: verify artifacts → establish network isolation → create the jail → copy the overlay → stage boot files → spawn the jailer → wait for the guest agent → sync a tokenless tree over vsock. Failure at any step raises `SandboxBlockedError` and the task becomes `BLOCKED`; there is no host fallback in a deployed environment.

## 9. Agent reasoning and tool execution

```
backend/app/agent/loop.py::run_agent
backend/app/agent/tools.py
```

Skill resolution: `issue` → `fix-issues` → `agent/skills/fix_issues.md`. The loop runs with the budgets and governors described in [Agent architecture](../architecture/agent-architecture.md). Every tool call is persisted as `TOOL_CALL` (plus `FILE_CHANGED` / `COMMAND_RUN`), so the UI can follow along live.

For Firecracker, edits land in the guest. Before any host-side Git operation, `sync_guest_to_host` reconciles them.

## 10. Verification

There is **no host-side validation-gate engine** in this tree (`app/verify/gates.py` does not exist). Verification consists of:

1. **Declared-edit verification** — `_verify_declared_edits` requires every successful `write_file`/`edit_file` path to appear in host `git status`. A miss emits `WORKSPACE_SYNC_INCOMPLETE` and moves the task to `NEEDS_REVIEW` with the workspace preserved.
2. **Meaningful-change check** — `has_meaningful_changes` / `changed_files` decide whether there is anything to publish, excluding `__pycache__` and sensitive paths.
3. **The agent's own commands** — running the repository's tests/linters is the model's choice, not an enforced gate. It is one of its tools, not a fixed pipeline stage.
4. **Real CI after publishing** — the authoritative check, observed by the CI watcher.

Do not describe a pre-push gate run as a FixHub guarantee; the guarantee is the CI watcher's result.

## 11. Commit and push

```
backend/app/github/publisher.py::publish
```

- Commit author is `fixhub <fixhub@fixhub.local>`.
- `__pycache__` entries are unstaged before commit.
- Branch collision guard: a *different* active task owning the same branch fails the run loudly (`branch_collision`) instead of last-writer-wins.
- Lease fence immediately before the push and again between push and PR creation.

## 12. Pull request creation

```
backend/app/github/publisher.py::publish, _find_open_pr
```

`_find_open_pr` looks for an existing open PR from the task branch and reuses it; a 422 from `create_pull_request` triggers a relist and reuse. One task therefore produces exactly one PR, across the initial run, approval and every repair round.

Events: `COMMIT_CREATED` then `PR_CREATED`, then `AWAITING_CI`.

## 13. CI observation

```
backend/app/tasks/ciwatch.py::check_awaiting_ci
```

Every 60 seconds (and manually via `POST /api/cron/ci-watch`):

| Check result | Outcome |
| --- | --- |
| `success` | `COMPLETED` |
| failure and `ci_attempt_count < 3` | repair round: `RUNNING` again on the **same** task/branch/PR |
| failure and attempts exhausted | `FAILED` with the preserved failure tail |
| checks pending | `pending`, retried next tick |
| unobservable (no token/SHA, API error, conclusion `unknown`) | counted; `FAILED` after `CI_UNOBSERVABLE_MAX_TICKS` (30) |

## 14. Terminal state and UI update

The worker writes the terminal status plus a `COMPLETED`/`FAILED`/`BLOCKED`/`CANCELLED` event. The workspace is removed unless `WORKSPACE_KEEP=1` or the status is `NEEDS_REVIEW`.

The UI's `useTaskEvents` hook receives the events over SSE (with a 3-second poll fallback) and renders the final state; `currentActivity()` produces the human-readable summary line.

## Failure paths in this workflow

| Failure | Result |
| --- | --- |
| Signature invalid | `401`/`400`, no row created |
| Repository not connected | ignored (`repository_not_connected`), no task |
| Duplicate active issue task | existing task returned with `duplicate: "active_task"` |
| Enqueue fails | `QUEUE_FAILED`, stays `QUEUED`, reconciler retries |
| Claim loses the CAS | worker returns, no execution |
| No clone source / no install token | `BLOCKED` |
| LLM key missing or rejected | `BLOCKED` |
| Sandbox unavailable | `BLOCKED` |
| Agent crash with real changes | `NEEDS_REVIEW`, workspace kept |
| Agent crash without changes | `FAILED` |
| Publish failure | `FAILED` with the real error |
| Publish succeeds, CI red | repair rounds, then `FAILED` |
| User cancels | `CANCELLED` at the next checkpoint |

## Worked example

A real observed run is preserved in [examples/real-ci-repair-trace.md](../examples/real-ci-repair-trace.md): a CI-triggered task that checked out the failing SHA, made a one-line fix, validated it, pushed one branch, opened one PR, and completed when checks went green.

## Next

- [CI failure to repair](ci-failure-to-repair.md)
- [Verification and publishing](verification-and-publishing.md)
- [Task lifecycle](../architecture/task-lifecycle.md)
