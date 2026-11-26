# Database models

Every table in `backend/app/db/models.py`, with columns, types and purpose. Column types are the SQLAlchemy declarations; PostgreSQL may widen some (e.g. `Integer` autokey → `SERIAL`/identity).

## `repositories`

A repository FixHub may act on.

| Column | Type | Default | Notes |
| --- | --- | --- | --- |
| `id` | Integer PK | autoincrement | |
| `github_full_name` | String(255) | — | **unique**; `owner/repo` |
| `installation_id` | String(64) | `""` | Empty = not connected |
| `default_branch` | String(128) | `main` | |
| `github_user_id` | BigInteger | NULL | Verified GitHub identity; `NULL` = legacy/unverified |
| `verified_at` | DateTime(tz) | NULL | Last verification time |
| `owner_id` | Integer FK → `users.id` | NULL | `NULL` = legacy, intentionally unreachable |
| `created_at` | DateTime(tz) | now | |

## `tasks`

One agent run.

| Column | Type | Default | Notes |
| --- | --- | --- | --- |
| `id` | Integer PK | autoincrement | |
| `repository` | String(255) | — | Denormalised `owner/repo` |
| `repository_id` | Integer FK → `repositories.id` | NULL | |
| `trigger_type` | String(16) | `issue` | `issue` \| `ci` |
| `issue_number` | Integer | NULL | |
| `issue_title` | Text | `""` | Truncated at 500 on write |
| `issue_body` | Text | `""` | Truncated at 8000 |
| `issue_url` | String(512) | `""` | |
| `ci_run_id` | String(128) | `""` | |
| `ci_sha` | String(128) | `""` | |
| `ci_workflow` | String(255) | `""` | |
| `ci_job` | String(255) | `""` | |
| `ci_url` | String(512) | `""` | |
| `ci_excerpt` | Text | `""` | One-line summary |
| `ci_head_branch` | String(255) | `""` | |
| `ci_base_branch` | String(255) | `""` | |
| `ci_pr_number` | Integer | NULL | |
| `ci_is_fork` | Integer | `0` | Boolean as int |
| `ci_unobservable_ticks` | Integer | `0` | Counts watcher ticks that could not observe CI |
| `dedupe_key` | String(512) | NULL | **unique**; `ci:<repo>:<sha>`; released on terminal |
| `active_issue_key` | String(512) | NULL | **unique**; `issue:<repo>:<n>`; released on terminal |
| `status` | String(16) | `QUEUED` | indexed |
| `workspace` | String(512) | `""` | Absolute path of the clone |
| `branch` | String(255) | `""` | Deterministic per task |
| `commit_sha` | String(128) | `""` | Published commit |
| `pr_number` | Integer | NULL | |
| `pr_url` | String(512) | `""` | |
| `error` | Text | `""` | Truncated at 1000 |
| `ci_attempt_count` | Integer | `0` | Repair rounds used (max 3) |
| `last_ci_failure` | Text | `""` | Preserved tail |
| `cancel_requested` | Integer | `0` | Polled by the loop |
| `owner_id` | Integer FK → `users.id` | NULL | Scoping key |
| `run_origin` | String(16) | — | `user` \| trusted automation |
| `run_actor_id` | Integer | NULL | User id for browser-initiated runs |
| `claimed_by` | String(64) | `""` | Worker identity |
| `claimed_at` | DateTime(tz) | NULL | |
| `lease_expires_at` | DateTime(tz) | NULL | Recovery threshold |
| `queue_job_id` | String(128) | `""` | RQ job id |
| `created_at` | DateTime(tz) | now | |
| `updated_at` | DateTime(tz) | now, on update | |

## `task_events`

Append-only operational trace.

| Column | Type | Default | Notes |
| --- | --- | --- | --- |
| `id` | Integer PK | autoincrement | Monotonic; used as the SSE/poll cursor |
| `task_id` | Integer FK → `tasks.id` | — | indexed |
| `type` | String(32) | — | indexed; see [Task states](task-states.md) |
| `data_json` | Text | `{}` | Truncated at 4000 characters at write time |
| `created_at` | DateTime(tz) | now | |

## `pull_requests`

| Column | Type | Default |
| --- | --- | --- |
| `id` | Integer PK | autoincrement |
| `task_id` | Integer FK → `tasks.id` | — (indexed) |
| `pr_number` | Integer | `0` |
| `pr_url` | String(512) | `""` |
| `branch` | String(255) | `""` |
| `commit_sha` | String(128) | `""` |
| `created_at` | DateTime(tz) | now |

## `webhook_deliveries`

Durable inbox.

| Column | Type | Default | Notes |
| --- | --- | --- | --- |
| `id` | Integer PK | autoincrement | |
| `delivery_id` | String(128) | — | **unique**, indexed |
| `state` | String(16) | `processed` | indexed; `received` \| `processed` \| `failed` |
| `event_type` | String(64) | `""` | |
| `payload` | Text | NULL | Stored for replay |
| `error` | Text | `""` | |
| `received_at` | DateTime(tz) | NULL | |
| `processed_at` | DateTime(tz) | NULL | |
| `created_at` | DateTime(tz) | now | |

## `users`

| Column | Type | Default | Notes |
| --- | --- | --- | --- |
| `id` | Integer PK | autoincrement | |
| `email` | String(255) | — | **unique**, indexed, normalised lowercase |
| `password_hash` | String(255) | `""` | Argon2id; empty for social-only accounts |
| `display_name` | String(128) | `""` | |
| `avatar_url` | String(512) | `""` | |
| `is_active` | Integer | `1` | |
| `is_admin` | Integer | `0` | |
| `created_at` | DateTime(tz) | now | |
| `updated_at` | DateTime(tz) | now, on update | |

## `user_sessions`

| Column | Type | Default | Notes |
| --- | --- | --- | --- |
| `id` | Integer PK | autoincrement | |
| `user_id` | Integer FK → `users.id` | — | indexed |
| `token_hash` | String(128) | — | **unique**, indexed; SHA-256 of the raw token |
| `expires_at` | DateTime(tz) | — | |
| `revoked` | Integer | `0` | |
| `created_at` | DateTime(tz) | now | |

## `login_attempts`

| Column | Type | Default | Notes |
| --- | --- | --- | --- |
| `id` | Integer PK | autoincrement | |
| `bucket` | String(128) | — | **unique**, indexed; email or hashed IP |
| `attempts` | Integer | `0` | |
| `first_seen` | DateTime(tz) | now | |
| `last_seen` | DateTime(tz) | now | |
| `locked_until` | DateTime(tz) | NULL | |

## `auth_identities`

| Column | Type | Default | Notes |
| --- | --- | --- | --- |
| `id` | Integer PK | autoincrement | |
| `user_id` | Integer FK → `users.id` | — | not nullable |
| `provider` | String(64) | — | `google` \| `github` |
| `provider_subject` | String(255) | — | Immutable provider id |
| `provider_email` | String(255) | `""` | Verified email only |
| `provider_display_name` | String(128) | `""` | |
| `provider_avatar_url` | String(512) | `""` | |
| `created_at` | DateTime(tz) | now | |
| `updated_at` | DateTime(tz) | now, on update | |

**unique** `(provider, provider_subject)`.

## `github_connections`

Verified installation binding per user.

| Column | Type | Default | Notes |
| --- | --- | --- | --- |
| `id` | Integer PK | autoincrement | |
| `user_id` | Integer FK → `users.id` | — | indexed |
| `installation_id` | String(64) | — | indexed |
| `github_account` | String(255) | `""` | |
| `github_account_type` | String(32) | `""` | |
| `github_user_id` | BigInteger | NULL | `NULL` = legacy |
| `verified_at` | DateTime(tz) | NULL | |
| `created_at` | DateTime(tz) | now | |

## `github_authorizations`

Encrypted GitHub user token per FixHub user.

| Column | Type | Default | Notes |
| --- | --- | --- | --- |
| `id` | Integer PK | autoincrement | |
| `user_id` | Integer FK → `users.id` | — | indexed |
| `github_user_id` | BigInteger | NULL | |
| `github_login` | String(255) | `""` | |
| `encrypted_user_token` | Text | `""` | Fernet |
| `encrypted_refresh_token` | Text | `""` | Fernet |
| `token_expires_at` | DateTime(tz) | NULL | |
| `refresh_token_expires_at` | DateTime(tz) | NULL | |
| `last_verified_at` | DateTime(tz) | NULL | |
| `created_at` | DateTime(tz) | now | |
| `updated_at` | DateTime(tz) | now, on update | |

## `llm_credentials`

| Column | Type | Default | Notes |
| --- | --- | --- | --- |
| `id` | Integer PK | autoincrement | |
| `user_id` | Integer FK → `users.id` | — | indexed |
| `provider` | String(32) | `""` | **unique with `user_id`** |
| `base_url` | String(512) | provider default | |
| `encrypted_secret` | Text | `""` | Fernet |
| `key_hint` | String(16) | `""` | Short suffix for display |
| `model` | String(128) | `""` | |
| `status` | String(16) | `configured` | |
| `created_at` | DateTime(tz) | now | |
| `updated_at` | DateTime(tz) | now, on update | |
| `last_tested_at` | DateTime(tz) | NULL | |

## `llm_usage`

Per-run accounting.

| Column | Type | Default |
| --- | --- | --- |
| `id` | Integer PK | autoincrement |
| `user_id` | Integer FK → `users.id` | NULL |
| `task_id` | Integer FK → `tasks.id` | NULL |
| `provider` | String(32) | `""` |
| `model` | String(128) | `""` |
| `started_at` | DateTime(tz) | now |
| `completed_at` | DateTime(tz) | NULL |
| `latency_ms` | Integer | `0` |
| `request_count` | Integer | `0` |
| `tool_calls` | Integer | `0` |
| `input_tokens` | Integer | NULL |
| `output_tokens` | Integer | NULL |
| `total_tokens` | Integer | NULL |
| `success` | Integer | `0` |
| `error_category` | String(64) | `""` |

Token columns are nullable because many providers omit usage. `NULL` means "not reported", never zero.

## Removed tables

| Table | Removed by | Note |
| --- | --- | --- |
| `memories` | `0006_drop_memories` | The per-repository memory store. Any document describing `app/memory/store.py` is stale. |

## Indexes worth knowing

| Index | Purpose |
| --- | --- |
| `tasks(dedupe_key)` unique | One CI task per commit |
| `tasks(active_issue_key)` unique | One active task per issue |
| `tasks(status)` | Watcher and recovery scans |
| `task_events(task_id, id)` | SSE/poll cursor |
| `webhook_deliveries(delivery_id)` unique | Replay safety |
| `user_sessions(token_hash)` unique | Session lookup |
| `llm_credentials(user_id, provider)` unique | One credential per provider per user |
| `auth_identities(provider, provider_subject)` unique | One identity per provider account |

## Next

- [Database and persistence](../architecture/database-and-persistence.md)
- [Migrations](../development/migrations.md)
- [Task states](task-states.md)
