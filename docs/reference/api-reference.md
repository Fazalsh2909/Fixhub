# API reference

Every HTTP route registered by the backend, with authentication, CSRF, parameters, response shape and error conditions. Derived from `backend/app/main.py`, `backend/app/api/*.py`, `backend/app/github/install.py` and `backend/app/github/webhook.py`.

## Conventions

| Aspect | Rule |
| --- | --- |
| Base URL | `http://localhost:8001` (Docker host port) or `:8000` inside the container / deployed behind nginx |
| Content type | `application/json` unless stated |
| Authentication | Opaque session cookie `fixhub_session`. "Auth" below means `Depends(get_current_user)` |
| CSRF | "CSRF" means `require_csrf`: a state-changing request with an `Origin` header must match `Host` |
| Ownership | Resources are scoped to the session user; foreign or missing ids return `404` |
| Time | Timestamps are strings of aware UTC datetimes |

Common error bodies:

```json
{"detail": "task not found"}
{"detail": "cross-origin request rejected"}
{"error": "github api failed: <message>"}
```

## Health

### `GET /health`

Liveness only. No dependency checks.

```json
{"status": "ok", "env": "dev"}
```

### `GET /readiness`

Dependency readiness. Open (probes cannot authenticate), booleans only.

```json
{"ready": true, "postgres": true, "redis": true, "sandbox_backend": "firecracker", "sandbox_ready": true}
```

`200` when `ready` is true, otherwise `503` with the same body.

## Authentication

### `POST /api/auth/signup`

No auth, no CSRF (no session yet).

```json
{"email": "a@b.com", "password": "at-least-10-chars", "display_name": "optional"}
```

Returns `{id, email, display_name, avatar_url, is_admin}` and sets the session cookie.

| Error | Condition |
| --- | --- |
| `400` | invalid email, or password shorter than `AUTH_PASSWORD_MIN_LEN` |
| `409` | email already registered |

### `POST /api/auth/login`

```json
{"email": "a@b.com", "password": "…"}
```

Returns the same safe user and sets the cookie. `401 invalid email or password` for unknown account, wrong password, inactive account, or a locked rate-limit bucket — deliberately identical in all four cases.

### `POST /api/auth/logout`

Auth. Revokes the session row and clears the cookie. Returns `{"ok": true}`.

### `GET /api/auth/me`

Auth. Returns the safe user, or `401`.

### `GET /api/auth/providers`

No auth. `{"google": {"enabled": bool}, "github": {"enabled": bool}}` based on whether the client id/secret pair is configured.

### `GET /api/auth/google/start?next=/path`

No auth. `302` to Google's authorize endpoint. Sets a short-lived signed `HttpOnly` state cookie.

### `GET /api/auth/google/callback?code&state`

No auth. Verifies state, exchanges the code with PKCE, verifies the ID token, links or creates the user, sets the session cookie, returns `303 /?auth=google`. Failures return `303 /?auth_error=<code>`.

### `GET /api/auth/github/start?next=/path`

As above for GitHub.

### `GET /api/auth/github/callback?code&state`

Verifies state, exchanges the code, reads `GET /user` and `GET /user/emails` (primary verified email only), links or creates the user, `303 /?auth=github`.

## LLM credentials (BYOK)

### `GET /api/llm/providers`

Auth. Catalogue:

```json
[{"name": "bynara", "label": "…", "default_base_url": "https://…", "default_model": "…",
  "needs_base_url": false, "api_format": "openai"}]
```

### `GET /api/llm/credentials`

Auth. The caller's credentials — never the secret:

```json
[{"provider": "bynara", "configured": true, "model": "…", "base_url": "…",
  "key_hint": "…abcd", "status": "configured", "last_tested_at": null, "updated_at": "…"}]
```

### `POST /api/llm/credentials`

Auth + CSRF. Body `{provider, api_key, model?, base_url?}`. Upserts (unique per user+provider) with the secret encrypted. Returns the credential summary.

### `POST /api/llm/credentials/test`

Auth + CSRF. Body `{provider}`. Performs a live provider call and returns a status result; updates `last_tested_at` and `status`.

### `DELETE /api/llm/credentials/{provider}`

Auth. Removes the credential. Returns `{"ok": true}` or `404`.

### `POST /api/llm/credentials/rotate`

Auth + **admin** + CSRF. Re-encrypts every credential under the current master key, verifying each row first, in one transaction. Returns `{rotated, already_current, total, by}`.

## GitHub App installation

### `GET /api/github/install/start?next=/path`

Auth. `302` to the GitHub App user-authorization flow. Registers a signed state cookie.

### `GET /api/github/install/callback?code&state`

Auth. Verifies state, exchanges the code, stores the encrypted user token in `github_authorizations`, `303` back into the app.

### `GET /api/github/config`

Auth. Public-safe App configuration:

```json
{"install_url": "https://github.com/apps/<slug>/installations/new", "oauth_enabled": true,
 "start_url": "/api/github/install/start"}
```

Never contains the client secret, private key or any token.

## Webhook

### `POST /webhooks/github`

No session. Requires `X-Hub-Signature-256`, `X-GitHub-Event`, `X-GitHub-Delivery`.

Responses (every one carries `outcome`; see the full table in
[GitHub webhooks](../integrations/github-webhooks.md)):

```json
{"ok": true, "outcome": "task_created", "task_id": 12, "queued": true}
{"ok": true, "outcome": "duplicate_task", "task_id": 12, "duplicate": "active_task"}
{"ok": true, "outcome": "duplicate_delivery", "delivery": {"task_id": 12}}
{"ok": true, "outcome": "ignored", "ignored": "workflow_run.success"}
{"ok": false, "outcome": "enqueue_failed", "task_id": 13, "error": "redis unavailable"}
```

| Status | Meaning |
| --- | --- |
| `200` | Accepted (task, duplicate, or policy ignore) |
| `400` | Missing delivery id or malformed payload |
| `401` | Bad signature |
| `422` | Rejected: repository not connected, installation mismatch, no unambiguous owner |
| `500` | Handler raised; the delivery stays `received` for retry |
| `503` | `GITHUB_WEBHOOK_SECRET` is not configured |

### `GET /api/admin/diagnostics`

Admin. Pipeline state without credentials: database, Redis, RQ workers, queue
depth, webhook trigger policy, the 20 newest deliveries with `outcome` and
`reason`, the newest rejected/failed deliveries, and tasks whose enqueue failed.
Never returns the webhook secret, tokens or keys.

## Repositories

### `GET /api/repositories`

Auth. Up to 200 rows owned by the caller:

```json
[{"id": 1, "github_full_name": "owner/repo", "default_branch": "main", "connected": true}]
```

### `POST /api/repositories/connect`

Auth + CSRF.

```json
{"github_full_name": "owner/repo", "installation_id": "123456"}
```

Returns `{"id", "github_full_name", "connected": true}`.

| Error | Condition |
| --- | --- |
| `400` | missing/invalid `github_full_name`, missing `installation_id`, or no GitHub authorization on the account |
| `404` | installation not in the user's verified set, or the repo is not in that installation |
| `502` | GitHub API failure |

### `GET /api/github/installations`

Auth. Only connections verified for the caller:

```json
[{"id": "123456", "account": "owner", "type": "User"}]
```

Never the App-wide installation listing.

### `GET /api/github/repos`

Auth. Installations grouped with repositories:

```json
[{"installation_id": "123456", "account": "owner", "type": "User",
  "repos": [{"github_full_name": "owner/repo", "private": true,
             "default_branch": "main", "connected": false, "installation_id": "123456"}]}]
```

`400` when the user has no GitHub authorization (includes `start_url`); `502` when `GET /user/installations` fails. A per-installation repo-listing failure degrades to `[]`.

## GitHub data (read-only)

### `GET /api/github/issues?repo=owner/repo`

Auth. Uses an installation token; pull requests are excluded by the client. Returns an array of `{number, title, url, body, labels}`.

| Error | Condition |
| --- | --- |
| `404` | repo not owned by the caller |
| `400` | repo not connected, or needs GitHub re-verification |
| `502` | GitHub API failure |

### `GET /api/github/contents?repo=&path=.&ref=`

Auth. Directory listing at a ref: array of entries. `400` on invalid path, `502` on GitHub failure.

### `GET /api/github/file?repo=&path=&ref=`

Auth. `{content, truncated, binary, size}`. `400` invalid path, `502` GitHub failure.

## Tasks

### `GET /api/tasks`

Auth. Up to 200 summaries, newest first:

```json
[{"id": 1, "repository": "owner/repo", "trigger_type": "ci", "issue_number": null,
  "issue_title": "", "status": "AWAITING_CI", "branch": "fixhub-fixes/ci-abc1234-task-1",
  "commit_sha": "…", "pr_number": 11, "pr_url": "…", "error": "",
  "created_at": "…", "updated_at": "…"}]
```

### `GET /api/tasks/{task_id}`

Auth + ownership. The summary plus the full event list:

```json
{ "id": 1, "…": "…",
  "events": [{"type": "TOOL_CALL", "data": "{…json string…}", "at": "…"}] }
```

`404` when missing or foreign. Note `data` is a **JSON string**, not an object.

### `POST /api/tasks/from-issue`

Auth + CSRF.

```json
{"repository": "owner/repo", "issue_number": 42}
```

Creates a `QUEUED` task from the live issue and enqueues it:

```json
{"task_id": 12, "queued": true}
{"task_id": 12, "queued": false, "error": "queue unavailable"}
{"task_id": 12, "queued": true, "duplicate": "active_task"}
```

| Error | Condition |
| --- | --- |
| `400` | bad payload, repo unconnected, or needs GitHub re-verification |
| `502` | GitHub API failure fetching the issue |

### `POST /api/tasks/{task_id}/run`

Auth + ownership + CSRF. Query `?sync=false|true`.

| Body | Status |
| --- | --- |
| `{"task_id", "queued": true, "job_id"}` | enqueued |
| `{"task_id", "result": {…}, "sync": true}` | inline execution |
| `{"task_id", "queued": false, "error"}` | Redis unavailable |
| `429` | concurrency limit reached |
| `409` | task state changed / cannot be re-queued / another active task covers it |
| `400` | `github_authorization_required` (includes `start_url`) |

### `POST /api/tasks/{task_id}/cancel`

Auth + ownership + CSRF. Sets `cancel_requested`; a `QUEUED` task is cancelled outright.

```json
{"task_id": 12, "status": "RUNNING", "cancel_requested": true}
{"task_id": 12, "status": "COMPLETED", "already_terminal": true}
```

### `POST /api/tasks/{task_id}/cleanup`

Auth + **admin** + CSRF + ownership. Removes the workspace. `{"task_id", "removed": bool}`.

### `POST /api/tasks/cancel-unconnected`

Auth + **admin** + CSRF. Cancels `QUEUED` tasks whose repository is no longer connected. `{"cancelled": n, "task_ids": [...]}`.

### `POST /api/cron/ci-watch`

Auth + **admin** + CSRF. One CI-watcher pass. Returns `{checked, completed, repair_enqueued, failed, pending}`.

### `GET /api/queue/health`

Auth + **admin**.

```json
{"ok": true, "queue": "fixhub", "count": 0, "workers": 1, "db_queued": 0, "db_queued_stale": 0}
```

### `GET /api/queue/status`

Auth (any signed-in user). The same worker/queue booleans and counts without the
Redis host, so the dashboard can report "worker offline" truthfully instead of
showing an admin-only 403 as an outage:

```json
{"ok": true, "workers": 1, "workers_ready": 1, "workers_registered": 1,
 "workers_stale": 0, "worker_heartbeat": true,
 "workers_busy": 0, "workers_other_queue": 0,
 "queue_key": "rq:queue:fixhub", "cutoff_at": "2026-12-09T10:00:00+00:00",
 "count": 0, "db_queued": 0, "db_queued_stale": 0}
```

`workers_ready` is the number of worker processes publishing a fresh readiness
heartbeat (`WORKER_HEARTBEAT_TTL_S`, default 60s) **for this queue**. The
heartbeat carries the queue name and the process state (`starting` | `idle` |
`busy`), so a live process that listens on another queue counts only in
`workers_other_queue`, and a process that has not entered the RQ job loop yet
counts as `starting`, not ready. A worker that is still in the RQ registry but
stopped beating reads as not ready. `null` means the count could not be read —
it must never be shown as `0`.

`cutoff_at` is the persisted clean-start cutoff (empty when unset).

`ok: false` with an error string when Redis is unreachable.

### `GET /api/tasks/{id}/queue-diagnostics`

Auth (task owner). Read-only explanation of one task's automatic execution
path: the task's queue lifecycle (`queued_at`, `queue_wait_s`, `queue_attempts`,
`queue_stuck`), its deterministic RQ job state, the worker readiness count, the
webhook delivery that created it, and its recent queue events.

```json
{"ok": true,
 "task": {"id": 82, "status": "QUEUED", "queue_job_id": "fixhub-task-82",
          "queue_wait_s": 940, "queue_attempts": 0, "queue_stuck": false},
 "job": {"job_id": "fixhub-task-82", "found": true, "status": "queued",
         "live": true, "expired": false, "queue_position": 1},
 "queue": {"ok": true, "workers_ready": 0, "count": 1,
           "queue_key": "rq:queue:fixhub"},
 "worker": {"queue": "fixhub", "registered": 0, "ready": 0,
            "idle": 0, "busy": 0, "starting": 0, "other_queue": 1,
            "details": [{"id": "host:41", "queue": "default", "state": "idle"}]},
 "cutoff": {"cutoff_at": "", "excluded": false},
 "webhook": [{"delivery_id": "…", "enqueued": 1, "queue_error": ""}],
 "verdict": "stuck: a worker process is alive but listens on another queue; check QUEUE_NAME and REDIS_URL on both tiers (the API uses fixhub)"}
```

IDs, states, timestamps and recorded reasons only: no tokens, secrets, prompts,
reasoning or file contents. `404` for a task the caller does not own.

`cutoff.excluded: true` means the task was created before the clean-start cutoff
and will not run automatically. See
[clean-start cutoff](../operations/clean-start-cutoff.md).

For a hosted instance the same data is available without the API:

```bash
python -m app.tasks.diagnose 82       # one task, read-only
python -m app.tasks.diagnose --queue  # backlog, workers, stale jobs, cutoff
```

## IDE (task-workspace scoped)

All of these resolve paths through the shared jail (`agent/paths.py`), block sensitive files, and return `410` when the workspace is gone.

### `GET /api/tasks/{id}/files?path=.`

`{path, entries: [{name, is_dir, size}]}`. `.git` and excluded paths are omitted; max 1000 entries.

### `GET /api/tasks/{id}/file?path=&offset=1&limit=500`

`limit` 1–2000, content capped at 200 KB.

```json
{"path": "src/app.py", "content": "…", "offset": 1, "limit": 500,
 "total_lines": 620, "truncated": true}
```

`400` missing path, `403` sensitive file, `404` not a file.

### `PUT /api/tasks/{id}/file`

Auth + CSRF. `{path, content}`. Max 500 KB. Emits `FILE_CHANGED` with `tool: "ide_save"`.

```json
{"ok": true, "path": "src/app.py", "bytes": 1234}
```

`413` over 500 KB, `403` sensitive, `400` non-string content.

### `GET /api/tasks/{id}/diff`

```json
{"branch": "…", "status": "NEEDS_REVIEW", "files": ["src/app.py"],
 "stat": "…", "diff": "…"}
```

Diff capped at 60 000 chars, stat at 4 000.

### `GET /api/tasks/{id}/changes`

Structured change metadata (`repo/changes.py::git_changes`):

```json
{"branch": "…", "status": "RUNNING", "source": "workspace",
 "changes": [{"path": "src/app.py", "status": "modified", "previous_path": null}],
 "counts": {"modified": 1, "added": 0, "deleted": 0, "renamed": 0, "total": 1}}
```

`500` when git cannot read the workspace state.

### `GET /api/tasks/{id}/diff/file?path=`

One file's unified diff:

```json
{"path": "src/app.py", "status": "modified", "previous_path": null, "diff": "…",
 "binary": false, "truncated": false, "branch": "…", "source": "workspace"}
```

`400` missing/invalid path, `403` sensitive, `404` no changes for that path.

### `GET /api/tasks/{id}/events?after=0&limit=200`

```json
{"events": [{"id": 91, "type": "TOOL_CALL", "data": "{…}", "at": "…"}]}
```

`limit` 1–500. `data` is a JSON string.

### `GET /api/tasks/{id}/chat/stream?after=0`

`text/event-stream`. Emits `data: {"id","type","data","at"}` frames, `: ping` keepalives when idle, and a terminal `event: done` frame after roughly 60 seconds. The client is expected to reconnect (the frontend uses `EventSource`, which does so automatically).

### `POST /api/tasks/{id}/terminal`

Auth + CSRF. `{command}`. Runs through the active sandbox backend — same denylist, env scrub and output caps as agent tools.

```json
{"exit": 0, "stdout": "…", "stderr": "", "truncated": false,
 "duration_ms": 42, "timed_out": false, "cwd": "."}
```

`400` empty command, `403` blocked by policy or sandbox failure.

### `POST /api/tasks/{id}/chat`

Auth + CSRF. `{message}` (max 2000 chars stored). Appends a `CHAT_MSG` event. `{"ok": true}`.

### `POST /api/tasks/{id}/approve`

Auth + ownership + CSRF. Optional `{title?, body?}`.

Returns the publish result (`{status, pr?, branch?}`), `400` with `github_authorization_required` + `start_url`, or `500` when publishing failed.

### `GET /api/tasks/{id}/verification`

Derived view for the Review panel:

```json
{"status": "NEEDS_REVIEW", "branch": "…", "pr_url": "", "commit_sha": "", "error": "",
 "files_changed": ["src/app.py"],
 "commands_run": [{"command": "pytest -q", "at": "…"}],
 "checks": [{"name": "agent finished", "passed": true},
            {"name": "files changed", "passed": true},
            {"name": "verification command run", "passed": true},
            {"name": "published", "passed": false}]}
```

`checks` are derived from event presence, not from a gate engine.

## Published-PR views

### `GET /api/tasks/{id}/published-diff`

For an expired workspace whose task already has a PR.

```json
{"branch": "…", "status": "published", "files": ["src/app.py"], "stat": "",
 "diff": "…", "truncated": false, "changes": [], "counts": {},
 "source": "published", "pr_number": 11, "pr_url": "…"}
```

`404` no PR yet, `400` repo not connected / needs re-verification, `502` GitHub failure.

### `GET /api/tasks/{id}/published-diff/file?path=`

One file's patch from the PR. `400` missing path, `403` sensitive path, `404` file not in the PR, `502` GitHub failure.

## Status codes at a glance

| Code | Meaning in this API |
| --- | --- |
| `200` | ok |
| `303` | OAuth redirect back into the app |
| `400` | invalid payload or a capability the caller is missing |
| `401` | not authenticated, bad signature, or failed login |
| `403` | cross-origin mutation, admin required, or blocked path/command |
| `404` | missing, foreign, or unverified resource |
| `409` | state conflict (task state, duplicate) |
| `410` | workspace expired |
| `413` | file too large |
| `429` | concurrency or usage limit |
| `500` | internal failure (git state, approve failure) |
| `502` | GitHub API failure |
| `503` | dependency not ready |

## Next

- [Environment variables](environment-variables.md)
- [Database models](database-models.md)
- [Task states](task-states.md)
