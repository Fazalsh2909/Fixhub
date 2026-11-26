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

An App installation is account-wide. Without an explicit connect (`repositories.installation_id` set and verified), the event is ignored with `repository_not_connected` and no row is created. Repositories are never auto-created by a webhook.

## Response shapes

| Situation | Body |
| --- | --- |
| Task created | `{ok: true, task_id, queued}` |
| Duplicate delivery | `{ok: true, ignored: "duplicate_delivery"}` (or the existing task) |
| Duplicate active task | `{ok: true, task_id, queued, duplicate: "active_task"}` |
| Policy-ignored event | `{ok: true, ignored: "<reason>"}` |
| Unconnected repository | `{ok: true, ignored: "repository_not_connected"}` |
| Bad signature | error status with a JSON detail |
| Internal error | recorded on the delivery row; the endpoint does not leak a traceback |

## Durable inbox and replay

| Setting | Default | Meaning |
| --- | --- | --- |
| `WEBHOOK_DELIVERY_RETENTION_HOURS` | 168 | How long processed deliveries are kept |
| `WEBHOOK_DELIVERY_STALE_S` | 300 | A `received` row older than this is replayed |

`reprocess_pending_deliveries()` is called from the recovery sweep every 300 s. It re-applies rows stuck in `received` — the signature of a crash between the durable commit and its effects. Handlers are idempotent, so replay cannot duplicate a task.

Expired rows are pruned by `_prune_deliveries`.

## Local development

GitHub cannot reach `localhost`. Use a tunnel and set the App's webhook URL to `https://<public-host>/webhooks/github`, with the same secret as `GITHUB_WEBHOOK_SECRET`.

Redeliver a missed event: GitHub App settings → **Advanced** → **Recent Deliveries** → **Redeliver**. Or create the task from the UI (**Issues** → **Fix**), which calls `POST /api/tasks/from-issue` and needs no webhook.

There is no dead-letter queue and no scheduled catch-up poll of missed runs. If the host was down and you do not redeliver, that failure is simply not worked on.

## Testing

`backend/tests/test_webhook.py` (25 test functions) covers signature verification, delivery dedupe, trigger policy, CI context assembly, dedupe keys and unconnected-repository behaviour. These are unit tests against a test database with mocked GitHub calls — they do not exercise a live webhook.

## Next

- [GitHub App](github-app.md)
- [CI failure to repair](../core-workflows/ci-failure-to-repair.md)
- [API reference](../reference/api-reference.md)
