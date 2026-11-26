# Database and persistence

One relational database holds all durable state. SQLite is the development default; PostgreSQL is required in `staging` and `prod` because the startup guard refuses SQLite there.

## Engine and session

`backend/app/db/database.py` builds the engine from `DATABASE_URL`:

| Setting | Default | Meaning |
| --- | --- | --- |
| `DATABASE_URL` | `sqlite:///./fixhub.db` | SQLAlchemy URL |
| `DB_POOL_SIZE` | 10 | Pool size (PostgreSQL) |
| `DB_MAX_OVERFLOW` | 10 | Extra connections |
| `DB_POOL_TIMEOUT` | 30 | Checkout timeout (seconds) |
| `DB_POOL_RECYCLE` | 1800 | Recycle connections after this many seconds |
| `POSTGRES_STATEMENT_TIMEOUT_MS` | 30000 | App-level statement guard; `0` disables |

Total connection budget ≈ `(DB_POOL_SIZE + DB_MAX_OVERFLOW) × (API instances + workers)`. Size PostgreSQL `max_connections` above that; see [Scaling and capacity](../operations/scaling-and-capacity.md).

`SessionLocal` is the session factory used by both the API and the worker. Request handlers get a session through a `_db()` generator dependency that always closes it.

## Schema authority: Alembic

Alembic owns the schema in every environment.

- `backend/app/db/migrate.py::upgrade_head()` is called on API startup and on worker startup.
- In `staging`/`prod`, a failed migration raises and stops the process. There is **no** `create_all` fallback and no partially applied schema.
- In `dev`, `Base.metadata.create_all(bind=engine)` and `ensure_columns()` run after the migration so a fresh SQLite file is immediately usable.

Migration list (each file's revises chain is linear):

| Revision | Purpose |
| --- | --- |
| `0001_baseline` | Core tables (pre-auth schema) |
| `0002_phase2_auth` | Users, sessions, connections, owner columns |
| `0003_phase3_byok` | `llm_credentials` (+ unique user/provider) and `llm_usage` |
| `0004_phase4_claims` | `QUEUED` birth state, lease columns, connection uniqueness, indexes |
| `0005_phase45_hardening` | `login_attempts`, `users.is_admin` |
| `0006_drop_memories` | Removes the per-repository memory store |
| `0007_task_dedupe` | One task per external CI event (`dedupe_key` unique) |
| `0008_reliability` | Webhook inbox, CI source context, issue dedupe (`active_issue_key`) |
| `0009_github_install_ownership` | Verified GitHub identity + connection ownership |
| `0010_task_run_provenance` | `run_origin` / `run_actor_id` |
| `0011_social_auth_identities` | `auth_identities` + unique constraint |

Workflow and policy: [Migrations](../development/migrations.md).

## Tables

Eleven tables exist. Full column detail: [Database models](../reference/database-models.md).

| Table | Rows represent | Key columns |
| --- | --- | --- |
| `repositories` | A repository FixHub may act on | `github_full_name` (unique), `installation_id`, `owner_id`, `github_user_id`, `verified_at` |
| `tasks` | One agent run | `status`, `trigger_type`, `dedupe_key`, `active_issue_key`, `branch`, `commit_sha`, `pr_number`, `ci_*`, lease columns, `run_origin` |
| `task_events` | Operational trace of a task | `task_id`, `type`, `data_json`, `created_at` |
| `pull_requests` | PR record per task | `task_id`, `pr_number`, `pr_url`, `branch`, `commit_sha` |
| `webhook_deliveries` | Durable webhook inbox | `delivery_id` (unique), `state`, `event_type`, `payload`, `received_at`, `processed_at` |
| `users` | FixHub account | `email` (unique), `password_hash`, `is_admin`, `is_active` |
| `user_sessions` | Opaque session | `token_hash` (unique), `expires_at`, `revoked` |
| `login_attempts` | Rate-limit bucket | `bucket` (unique), `attempts`, `locked_until` |
| `auth_identities` | Social identity link | `provider`, `provider_subject`, `provider_email` |
| `github_connections` | Verified installation binding | `user_id`, `installation_id`, `github_user_id`, `verified_at` |
| `github_authorizations` | Encrypted GitHub user token | `encrypted_user_token`, `encrypted_refresh_token`, expiry columns |
| `llm_credentials` | BYOK credential | `provider`, `encrypted_secret`, `key_hint`, `model`, `status` |
| `llm_usage` | Per-request accounting | `task_id`, `user_id`, `provider`, `model`, `request_count`, token columns, `success` |

## Unique constraints and indexes that carry meaning

```sql
-- one task per external CI event
UNIQUE (dedupe_key)
-- one active task per issue (released on terminal transition)
UNIQUE (active_issue_key)
-- one repository row globally
UNIQUE (github_full_name)
-- one session token hash
UNIQUE (token_hash)
-- one webhook delivery
UNIQUE (delivery_id)
-- one credential per user+provider
UNIQUE (user_id, provider)
-- one social identity per provider subject
UNIQUE (provider, provider_subject)
```

`dedupe_key` and `active_issue_key` are nullable. A terminal transition clears them (`_release_active_keys` in `tasks/service.py`), which is what allows a later trigger for the same issue to create a new task. A cancelled or failed task that kept its key would permanently block that issue — this is the reason the release is explicit and covered by tests.

## Denormalised fields on `tasks`

Some fields duplicate values that also exist elsewhere. They are intentional:

| Field | Why it is stored |
| --- | --- |
| `repository` | The task must remain readable after a repository row is disconnected |
| `issue_title` / `issue_body` / `issue_url` | The agent needs the original signal even if the issue is edited |
| `ci_*` | The failing run's identity, branch, workflow, excerpt and evidence state |
| `last_ci_failure` | Preserved failure tail for the final `FAILED` message |
| `ci_attempt_count` | Bounds repair rounds to 3 |
| `ci_unobservable_ticks` | Bounds "CI never reported" to `CI_UNOBSERVABLE_MAX_TICKS` |

## Event log policy

`task_events` is an append-only operational log. What it deliberately does **not** contain:

- Model chain-of-thought or prompts. Only tool calls, arguments (minus file bodies), exit codes, durations and lifecycle transitions are recorded.
- Secrets. Output is passed through `sandbox.redact()` before being stored.
- File contents from `write_file` / `edit_file` bodies: `activity.ts` filters `content`/`old`/`new`, and the backend truncates payloads to 4000 characters.

`data_json` is TEXT and always truncated at write time (`_event(..., limit=4000)`), so a single pathological payload cannot bloat the row.

## Workspace persistence (outside the database)

Task workspaces live under `WORKSPACE_ROOT/task-{id}`. They are filesystem state, not database state:

- Created by `repo/workspace.py::clone_repo` (removes any existing tree first).
- Removed by `destroy_workspace` unless `WORKSPACE_KEEP=1`, and preserved for `NEEDS_REVIEW`.
- Tracked in the `tasks.workspace` column so the IDE can find them after a restart.
- Sync snapshots live at `WORKSPACE_ROOT/.fixhub-sync/task-{id}.json`, deliberately a sibling of the git tree so `git status` never sees them.

The database is the source of truth for *state*; the filesystem is the source of truth for *content*. A workspace that disappears is recoverable (`410` in the IDE, re-run the task), while task history remains intact.

## Legacy ownerless rows

Rows created before authentication may have `owner_id = NULL`. They are retained for referential and audit integrity and are **never** returned by any API: every ownership query filters on the authenticated user id, which never matches `NULL`.

Do not reassign them automatically. Manual reassignment is an operator decision that requires out-of-band ownership proof. Enforced by `backend/tests/test_phase45.py::test_legacy_null_rows_invisible` and `test_legacy_null_never_adopted_by_webhook`.

## Database backups

See [Backup and recovery](../operations/backup-and-recovery.md). Short version: PostgreSQL plus the workspace volume are the two things worth backing up; `task_events` is the audit trail and should be included with the database.

## Next

- [Database models](../reference/database-models.md)
- [Migrations](../development/migrations.md)
- [Task lifecycle](task-lifecycle.md)
