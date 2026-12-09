# GitHub webhooks

Single endpoint: `POST /webhooks/github` (`backend/app/github/webhook.py`). It is mounted on the FastAPI app directly, not behind the `/api` prefix, and nginx proxies `/webhooks/` to the backend.

## Required headers

| Header | Use |
| --- | --- |
| `X-Hub-Signature-256` | `sha256=<hex>` HMAC of the raw body with `GITHUB_WEBHOOK_SECRET` |
| `X-GitHub-Event` | `issues` \| `workflow_run` \| `check_run` |
| `X-GitHub-Delivery` | Unique delivery id; required for dedupe |

Verification uses the raw request bytes, not the parsed JSON, so any re-serialization would break it. A missing or wrong signature is rejected before a delivery row exists.

## Processing order

```mermaid
flowchart TD
  A["POST /webhooks/github"] --> B["verify_signature<br/>HMAC sha256"]
  B -->|"bad"| X["401/400"]
  B -->|"ok"| C["INSERT webhook_deliveries<br/>state=received (unique delivery_id)"]
  C -->|"already exists"| Y["return duplicate/ignored"]
  C --> D["dispatch by event"]
  D --> E1["issues"]
  D --> E2["workflow_run"]
  D --> E3["check_run"]
  E1 --> F["trigger policy + dedupe + insert task"]
  E2 --> F
  E3 --> F
  F --> G["_start_task → enqueue"]
  G --> H["state=processed, processed_at"]
```

Inserting the delivery row *before* running effects is what makes replay safe: a redelivered payload hits the unique constraint instead of executing twice.

## Trigger rules

### `issues`

| Condition | Result |
| --- | --- |
| action `opened` or `reopened` | task created (if the repository is connected) |
| any other action | ignored |
| `fixhub-fix` label | read, not required |

### `workflow_run`

| Condition | Result |
| --- | --- |
| event action `completed` and conclusion in `CI_FAILURE_CONCLUSIONS` | task created |
| conclusion `success`/`neutral`/`skipped`/`cancelled` | ignored |
| not in `CI_TRIGGER_EVENTS` | ignored |
| workflow not in `CI_WORKFLOW_ALLOWLIST` (when set) | ignored |
| branch fails `CI_BRANCH_POLICY` | ignored |
| branch starts with a prefix in `CI_IGNORE_BRANCH_PREFIXES` | ignored (FixHub's own branches) |

### `check_run`

Opt-in through `CI_TRIGGER_EVENTS=workflow_run,check_run`. It fires once per job, duplicating `workflow_run`, so it is off by default. With `CI_ACTIONS_CHECKS_ONLY=1` only GitHub Actions checks are accepted.

## Deduplication layers

| Layer | Key | Scope |
| --- | --- | --- |
| Delivery | `webhook_deliveries.delivery_id` | One execution per delivery id |
| CI task | `tasks.dedupe_key = ci:<repo>:<head_sha>` | One task per failing commit |
| Issue task | `tasks.active_issue_key = issue:<repo>:<number>` | One *active* task per issue |
| Active CI reuse | repo + sha + job | Reuses an in-flight task instead of inserting |

`dedupe_key` and `active_issue_key` are nullable and cleared on every terminal transition, so the same issue can be worked again after a task completes or fails.

Because the CI key is repo + SHA only, two different workflows failing on the same commit collapse into one task.

## Repository gate

A task is created only for a **connected** repository:

```
backend/app/github/webhook.py::_connected_repo
```

An App installation is account-wide. Without an explicit connect (`repositories.installation_id` set and verified), the delivery is rejected with `repository_not_connected` (HTTP 422, delivery row `rejected`) and no task is created. Repositories are never auto-created by a webhook.

Task ownership comes from the repository row's `owner_id`. When that is empty,
the owner is resolved from a *unique* verified GitHub identity for the
installation. If several FixHub accounts share one installation and no identity
match is unique, the delivery is rejected (`unconnected_installation`) instead
of assigning the task to an arbitrary account.

## Response shapes

Every response carries `outcome`, so the body (and GitHub's Recent Deliveries
page) never says "success" for an event that produced no work.

| Situation | HTTP | `outcome` | Body |
| --- | --- | --- | --- |
| Task created and enqueued | 200 | `task_created` | `{ok: true, task_id, queued: true}` |
| Task created, queue down or capped | 200 | `task_created` / `enqueue_failed` | `ok` is `false` for `enqueue_failed`; `error` names the queue failure. The row exists and the queued reconciler retries it |
| Duplicate delivery id | 200 | `duplicate_delivery` | the stored task id (if any) plus `delivery` metadata |
| Duplicate active task | 200 | `duplicate_task` | `{task_id, duplicate: "dedupe_key"}` |
| Policy-ignored event | 200 | `ignored` | `{ignored: "<reason>", reason}` |
| Unconnected repository / installation mismatch | 422 | `rejected` | `{ignored: "repository_not_connected", error}` |
| Missing delivery id / malformed payload | 400 | `rejected` | `{reason: "missing_delivery_id"}` |
| Bad signature | 401 | `rejected` | `{reason: "bad_signature"}` |
| `GITHUB_WEBHOOK_SECRET` not set | 503 | `misconfigured` | `{reason: "webhook_secret_missing"}` |
| Handler exception | 500 | `failed` | the delivery stays `received`; GitHub retries and the sweep replays it |

An `ignored` event is a policy decision; `rejected` means authorization or
configuration refused it; `failed` means processing raised. They are different
states in the inbox too.

## Durable inbox and replay

| Setting | Default | Meaning |
| --- | --- | --- |
| `WEBHOOK_DELIVERY_RETENTION_HOURS` | 168 | How long terminal deliveries are kept |
| `WEBHOOK_DELIVERY_STALE_S` | 300 | A `received` row older than this is replayed |

Each row also records, for that delivery: `event_action`, `repository`,
`run_id`, `commit_sha`, `branch`, `conclusion`, `outcome`, `reason`, `task_id`,
`deduplicated`, `enqueued` and `queue_error`. That is enough to tell "never
delivered" from "delivered and ignored by policy" from "task created but the
worker never started" without reading application logs.

`reprocess_pending_deliveries()` is called from the recovery sweep every 300 s. It re-applies rows stuck in `received` — the signature of a crash between the durable commit and its effects. Handlers are idempotent, so replay cannot duplicate a task.

Expired rows are pruned by `_prune_deliveries`.

## Diagnosing a missing task

Use `GET /api/admin/diagnostics` (admin only). It reports database and Redis
connectivity, RQ worker count and queue depth, the trigger policy in force,
the 20 newest deliveries with their `outcome` and `reason`, the newest rejected
or failed deliveries, and tasks whose enqueue failed. It never returns the
webhook secret, GitHub tokens or private keys.

| Symptom in diagnostics | Stage that stopped | Check |
| --- | --- | --- |
| `webhook.recent` is empty and `subscription_warning` is set | GitHub never reached the endpoint | App webhook URL (`https://<host>/webhooks/github`) and the **Workflow run** event subscription |
| `secret_configured: false`, or the endpoint answers 503 | Configuration | Set `GITHUB_WEBHOOK_SECRET` to the App's webhook secret and restart |
| Recent rows `rejected`, `reason: repository_not_connected` | Repository gate | Connect the repository in FixHub |
| Recent rows `ignored`, `reason: workflow_run.success` or `fixhub_branch` | Trigger policy | Expected; check `CI_TRIGGER_EVENTS`, `CI_BRANCH_POLICY`, `CI_IGNORE_BRANCH_PREFIXES` |
| Recent rows `duplicate_task` | Dedupe | Expected: one task per connected revision while it is active |
| `outcome: enqueue_failed`, `tasks.enqueue_failures` filled | Queue | Redis reachability, `workers: 0`, worker logs |
| Task exists, `workers: 0` | Worker | Start the worker service (it listens on `QUEUE_NAME`) |

## Local development

GitHub cannot reach `localhost`. Use a tunnel and set the App's webhook URL to `https://<public-host>/webhooks/github`, with the same secret as `GITHUB_WEBHOOK_SECRET`.

Redeliver a missed event: GitHub App settings → **Advanced** → **Recent Deliveries** → **Redeliver**. Or create the task from the UI (**Issues** → **Fix**), which calls `POST /api/tasks/from-issue` and needs no webhook.

There is no dead-letter queue and no scheduled catch-up poll of missed runs. If the host was down and you do not redeliver, that failure is simply not worked on.

## Testing

`backend/tests/test_webhook.py` covers signature verification, delivery dedupe, trigger policy, CI context assembly, dedupe keys and unconnected-repository behaviour. `backend/tests/test_webhook_pipeline.py` follows one failed `workflow_run.completed` from delivery to `/api/tasks`: one task per revision, success/non-completed ignored, unconnected and mismatched installations rejected, duplicate deliveries, FixHub branch failures left to the watcher, queue failure plus reconciler recovery, ownership across two accounts sharing one installation, and admin diagnostics. All external services are mocked; no GitHub, Redis or live LLM is used.

## Next

- [GitHub App](github-app.md)
- [CI failure to repair](../core-workflows/ci-failure-to-repair.md)
- [API reference](../reference/api-reference.md)
