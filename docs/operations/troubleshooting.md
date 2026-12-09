# Troubleshooting

Organised by symptom. Every section names the code path that produces the behaviour, so you can confirm the diagnosis instead of guessing.

## Startup

### The API exits immediately with `refusing <prod|staging> startup: …`

A production guard in `main.py::_enforce_production_guards`. The message names the failing check:

| Message fragment | Fix |
| --- | --- |
| `on SQLite` / `on unsupported database` | Set `DATABASE_URL=postgresql+psycopg://…` |
| `with insecure auth cookie` | `AUTH_COOKIE_SECURE=1` (behind TLS) |
| `without FIXHUB_CREDENTIAL_ENCRYPTION_KEY` | Set the Fernet key |
| `unsafe usage-limit configuration` | Fix the named limit (`> 0`, ≥ iterations) |
| `unsafe timeout/lease configuration` | Fix the ladder; see [Configuration reference](../reference/configuration-reference.md) |
| `on SANDBOX_BACKEND='host'` | `SANDBOX_BACKEND=firecracker` |
| `firecracker prerequisites missing` | Run `images.verify_artifacts()` diagnostics |

Common root cause: a value written as `0o770` in `.env`. Integer fields take decimal.

### `error: ENV must be one of dev|staging|prod`

`ENV` is validated before any guard. `ENV=production` or `ENV=stg` refuses startup rather than silently skipping guards. Use exactly `dev`, `staging`, `prod`.

### `ValueError: <field> …` at import

A pydantic parse error (e.g. `WORKSPACE_DIR_MODE=abc`, or an int field set to an empty string). Unset the variable or give it a valid value.

### Migration fails on startup

`upgrade_head()` raised. In `staging`/`prod` the process aborts. Read the Alembic traceback in the API log; it normally names a missing column or an incompatible type change. Verify with:

```bash
cd /home/ubuntu/Fixhub
sudo -u ubuntu <venv>/bin/alembic -c backend/alembic.ini current
sudo -u ubuntu <venv>/bin/alembic -c backend/alembic.ini heads
```

If `current` is not `heads`, run the upgrade manually and read the error from there.

### `workspace root is not usable`

`workspace_preflight.preflight_workspace_root()` failed: the directory cannot be created or written. Check ownership and mode (`0o770` for directories) and free space.

## Frontend

### The UI loads but every request fails

The frontend talks to `/api` on its own origin. Behind nginx, `nginx.conf` proxies `/api`, `/webhooks` and `/health` to the backend. Behind Vite, the proxy in `vite.config.ts` targets `http://localhost:8001`.

If you run uvicorn on `8000` and the Vite proxy targets `8001`, everything 502s. Run the API on 8001 or change the proxy locally.

### Login succeeds but the next request is `401`

- Cookie not sent: cross-origin without `SameSite`/`Secure` matching, or the frontend is on a different origin than the API.
- Cookie sent but rejected: the session row was revoked, or the token hash does not match (`user_sessions.token_hash`).
- Production with `AUTH_COOKIE_SECURE=1` over plain HTTP: browsers drop the cookie. Serve over TLS.

### `403 cross-origin request rejected` on a mutation

`require_csrf` compares `Origin` with `Host`. Causes: a proxy that rewrites `Host`, a frontend on a different port than the API, or a curl request with a mismatched `Origin` header. From curl, omit `Origin` entirely.

### The activity feed is empty

- `EventSource` reconnects automatically; a stream that ended with `event: done` after ~60 s reconnects.
- Safari historically had issues with same-origin SSE through some proxies; disable proxy buffering for `/api/tasks/*/chat/stream`.
- The feed deduplicates by event id; a task with no events genuinely has nothing to show.

## Tasks

### A task stays `QUEUED` forever

Do not guess. Read the recorded facts:

```bash
cd backend
python -m app.tasks.diagnose 82      # this task
python -m app.tasks.diagnose --queue # the queue and its workers
```

| `verdict` | Cause | Fix |
| --- | --- | --- |
| `excluded: created before the clean-start cutoff` | Policy, not a fault | Nothing; or Run it on demand |
| `...listens on another queue; check QUEUE_NAME and REDIS_URL` | The worker consumes a different queue or Redis DB | Set `QUEUE_NAME` and `REDIS_URL` the same on API and worker, restart the worker |
| `...no worker is registered for queue fixhub` | No worker is attached | Start `fixhub-worker` |
| `...a worker started but has not entered the job loop` | Bootstrap failed after registration | `journalctl -u fixhub-worker -n 200` |
| `...the ready worker is executing another job` | Capacity: one worker, one job | Wait, or scale `worker` |
| `...no worker is reporting ready` | Heartbeat stopped (crash, SIGKILL) | Restart the worker; readiness returns on the next beat |
| `recoverable: no live job exists` | Lost job | The reconciler re-enqueues within 60s |
| `stuck: Redis is unreachable` | Redis down | Restore Redis |

A worker that exists is not a worker that consumes. The unit must run
`python -m app.tasks.worker` as its only `ExecStart`. A command chain such as
`rq scheduler; python -m app.tasks.worker` never starts the worker.

`reconciler.requeue_orphaned` re-enqueues `QUEUED` tasks with no live job, with
bounded backoff, so a worker start plus one tick recovers lost jobs.

### `429` on Run / `QUEUE_WAITING` event

A concurrency cap: `MAX_RUNNING_TASKS_GLOBAL`, `MAX_RUNNING_PER_USER` or `MAX_RUNNING_PER_REPO`. Stuck `RUNNING` tasks hold slots. The sweeper releases those past `lease_expires_at`; if it cannot, clear them deliberately:

```sql
-- inspect first
select id, status, claimed_by, lease_expires_at from tasks
 where status in ('RUNNING','AWAITING_CI') and lease_expires_at < now() - interval '1 hour';
```

Then cancel the ones that are genuinely dead through the API rather than editing rows.

### Task is `BLOCKED` immediately

`BLOCKED` means a capability is missing, not that the attempt failed:

| `error` text | Cause |
| --- | --- |
| `no LLM key configured` | Neither a global nor a BYOK key resolves |
| `github authorization required` | The actor has no verified GitHub App authorization |
| `sandbox unavailable` | Backend cannot provision (missing KVM, image, netd) |
| `repository is not connected` | `installation_id` empty on the repository |

### Task is `NEEDS_REVIEW` with changes

Expected in three cases: `AUTO_PUBLISH=0`, sync incomplete (`WORKSPACE_SYNC_INCOMPLETE`), and CI-weakening detected with `CI_WEAKENING_GATE=block`. Review the diff, then Approve & Commit. Approval re-verifies the acting user's GitHub access before publishing.

### `WORKSPACE_SYNC_INCOMPLETE`

The agent declared changes that were not in the guest sync set. The event lists the missing paths (up to 4). Cause is normally an edit to an ignored or excluded path. It is a safety signal: the host workspace does not match what the agent believes.

### `CONTEXT_MISMATCH`

The task context on disk does not match the task row (different issue or SHA). It protects against reusing a workspace for a different task. Cleanup the workspace and re-run.

## Agent

### `LLM provider error: 401/403`

Bad or revoked key. Test it from Settings → LLM. A key that worked before may have been rotated at the provider.

### Agent loops without progress, then stops

Governors: repeated identical reads (`LLM_REPEAT_SUPPRESS_READS`), repeated commands, repeated failing edits, stall window (`LLM_STALL_WINDOW`), per-path read cap. The `TOOL_CALL` events carry `blocked`/`stalled`. This is bounded behaviour, not a hang.

### `verification produced no evidence`

The agent claimed success without a command that demonstrated it. Verification requires a passed command, a clean tree, or equivalent evidence. Do not weaken this check to make a task pass.

### Tool calls are blocked

- Path outside the workspace → `agent/paths.py`.
- Sensitive path → same module's `is_sensitive`.
- Denylisted command (destructive git, credential access) → host sandbox denylist.
- Timeout → `COMMAND_TIMEOUT_S`.
- Truncation → `TOOL_OUTPUT_MAX_BYTES` (not a block).

## Firecracker

Inspect in this order:

```bash
ls -l /dev/kvm                                  # KVM present and accessible
ls -l /srv/firecracker/rootfs/base.ext4{,.sha256}
sudo systemctl status fixhub-netd
sudo journalctl -u fixhub-netd -n 80 --no-pager
ip netns list | grep -c fixhub
```

| Symptom | Likely cause |
| --- | --- |
| `sandbox unavailable` | Missing binary/image, or artifact digest mismatch |
| Provision timeout at boot | Kernel/rootfs mismatch; check the VM console via the jail dir |
| `netd` connection refused | Daemon not running, or `FC_NETD_SOCKET` wrong |
| `peer rejected` in netd log | API/worker not running as a member of group `fixhub` |
| Leftover netns/TAP | A crashed run; the reaper destroys them on a later tick |
| Guest cannot reach GitHub | Egress allowlist missing a host; check the egress log |

Artifact verification must pass: a `base.ext4` whose digest does not match `base.ext4.sha256` is rejected in `staging`/`prod`.

## GitHub

### Webhook returns `401` / signature failure

- Secret mismatch between GitHub and `GITHUB_WEBHOOK_SECRET`.
- A proxy modifying the body (signature covers raw bytes).
- Wrong header (`X-Hub-Signature-256`, sha256 prefix).

### Webhook returns `ignored: repository_not_connected`

The repository exists but has no `installation_id`, or belongs to another user. Connect it first.

### Webhook deduplicated unexpectedly

`{"duplicate": "active_task"}` means an active task already covers that issue or commit. That is the intended behaviour; it prevents duplicate branches and PRs. Terminal states release the key.

### `GET /api/github/repos` returns `400` with `start_url`

The user has no verified App authorization. Complete `/api/github/install/start`. This is distinct from social login.

### PR creation fails, branch already exists

The publisher reuses an existing branch when the metadata matches, and relists an existing PR on GitHub's 422. A 422 that persists usually means the branch moved to a different base; check the task's `branch` and the repository.

## Database

### `sqlite3.OperationalError: database is locked`

Concurrent writers on SQLite. It is a development-only backend. Use PostgreSQL for anything with more than one worker.

### `psycopg` pool timeout

All connections checked out. Raise `DB_POOL_SIZE`/`DB_MAX_OVERFLOW` within the server's `max_connections`, or reduce worker/api process count. Total connections = (size + overflow) × processes.

### Statement timeout

`POSTGRES_STATEMENT_TIMEOUT_MS` (default 30 s) aborted a query. Look for a missing index on a scan over `tasks` or `task_events`.

## Deployment

`deploy.sh` fails and names a stage. Read the log line above the failure; the script prints the command it ran.

| Stage | Meaning |
| --- | --- |
| preflight | Bad arguments, dirty tree, or missing tooling |
| sync | Code/dependency sync failed |
| migrate | Alembic failed; services stay on old code |
| drain | A job never finished before the timeout |
| restart | A unit failed to start |
| verify | Post-restart health check failed |

A failed deploy does not downgrade the database. If a non-backward-compatible migration already ran, recovery is manual and the log says so.

## Next

- [Monitoring and logging](monitoring-and-logging.md)
- [Known limitations](known-limitations.md)
- [Getting started](../getting-started/local-development.md)
