# Environment variables

Every setting in `backend/app/config.py`, with its default and the service that consumes it. `.env` in the backend working directory is loaded automatically; real environment variables win.

`backend/.env.example` is **incomplete**. Anything not listed there still exists with the default shown here.

## Application

| Variable | Default | Consumer | Notes |
| --- | --- | --- | --- |
| `APP_NAME` | `FixHub` | FastAPI title | Cosmetic |
| `ENV` | `dev` | API, worker | Must be `dev`, `staging` or `prod`. Any other value refuses startup |
| `LOG_LEVEL` | `info` | Logging | |

## Database

| Variable | Default | Notes |
| --- | --- | --- |
| `DATABASE_URL` | `sqlite:///./fixhub.db` | `postgresql+psycopg://…` required in `staging`/`prod` |
| `DB_POOL_SIZE` | `10` | PostgreSQL pool |
| `DB_MAX_OVERFLOW` | `10` | Extra connections; total = (size+overflow) × processes |
| `DB_POOL_TIMEOUT` | `30` | Seconds to wait for a connection |
| `DB_POOL_RECYCLE` | `1800` | Recycle after N seconds |
| `POSTGRES_STATEMENT_TIMEOUT_MS` | `30000` | Per-statement guard; `0` disables. Security: bounds a runaway query |

## Concurrency and leases

| Variable | Default | Notes |
| --- | --- | --- |
| `MAX_RUNNING_TASKS_GLOBAL` | `100` | `0` = unlimited, **forbidden in prod** |
| `MAX_RUNNING_PER_USER` | `100` | Same |
| `MAX_RUNNING_PER_REPO` | `100` | Same |
| `TASK_LEASE_S` | `10800` | Must exceed `JOB_TIMEOUT_S` and the sum in the ladder |
| `LEASE_RENEW_EVERY_S` | `120` | Heartbeat interval; must be ≪ lease |
| `TOOL_CLEANUP_GRACE_S` | `30` | `0 ≤ grace < renew` |
| `AGENT_BUDGET_S` | `7200` | Cumulative per task |
| `JOB_TIMEOUT_S` | `9000` | RQ kill; must be `< TASK_LEASE_S` |
| `DEV_SLOW_MODEL` | `0` | Non-prod only: allow an incoherent ladder. Production ignores it |

## LLM provider

| Variable | Default | Notes |
| --- | --- | --- |
| `LLM_PROVIDER` | `bynara` | `bynara` \| `xkiro`; unknown falls back to `bynara` |
| `BYNARA_BASE_URL` | `https://router.bynara.id/v1` | |
| `BYNARA_API_KEY` | empty | **Secret** |
| `BYNARA_MODEL` | `nemotron-3.5-lightning-free` | |
| `XKIRO_BASE_URL` | `https://api.xkiro.com/v1` | |
| `XKIRO_API_KEY` | empty | **Secret** |
| `XKIRO_MODEL` | `qwen/qwen3-coder-plus:free` | |
| `LLM_BASE_URL` | `https://router.bynara.id/v1` | Legacy trio |
| `LLM_API_KEY` | empty | **Secret**; when set it **wins** over `LLM_PROVIDER` |
| `LLM_MODEL` | `nemotron-3.5-lightning-free` | Legacy trio |
| `LLM_CI_MODEL` | empty | Optional stronger model for CI tasks |

## Agent budgets and governors

| Variable | Default | Notes |
| --- | --- | --- |
| `LLM_TIMEOUT_S` | `120` | One provider request |
| `LLM_RETRY_ATTEMPTS` | `4` | Transient error retries |
| `LLM_RETRY_BASE_S` | `20.0` | Doubling backoff base |
| `LLM_MAX_ITERATIONS` | `100` | Loop turns |
| `LLM_CI_MAX_ITERATIONS` | `100` | CI loop turns |
| `LLM_MAX_RUNTIME_S` | `3600` | Per-run wall clock |
| `LLM_HISTORY_GROUPS` | `4` | Exchange groups resent |
| `LLM_CONTEXT_MAX_CHARS` | `32768` | Serialized conversation cap |
| `LLM_TOOL_RESULT_MAX_CHARS` | `3000` | Generic tool output cap |
| `LLM_READ_RESULT_MAX_CHARS` | `10000` | `read_file` / `git_diff` cap |
| `LLM_MAX_TOKENS` | `4096` | Completion cap |
| `LLM_CI_MAX_REQUESTS_PER_TASK` | `30` | CI task-wide provider calls |
| `LLM_MAX_OUTPUT_BYTES` | `200000` | Summary cap |
| `LLM_REPEAT_SUPPRESS_READS` | `3` | Identical reads before suppression |
| `LLM_REPEAT_SUPPRESS_COMMANDS` | `3` | Identical commands |
| `LLM_REPEAT_SUPPRESS_FAILED_EDITS` | `5` | Identical failing edits |
| `LLM_STALL_WINDOW` | `8` | Steps without new evidence ⇒ stall |
| `LLM_MAX_READS_PER_PATH` | `4` | Distinct reads of one path |
| `TOOL_OUTPUT_MAX_BYTES` | `20000` | Tool/sandbox output cap |
| `COMMAND_TIMEOUT_S` | `180` | One command |
| `BATCHED_EXECUTION_ENABLED` | `0` | `1` exposes `execute_code` to the model (see [Batched execution](../operations/batched-execution.md)) |
| `EXECUTE_CODE_MAX_TIMEOUT_S` | `180` | Per-script timeout ceiling |
| `EXECUTE_CODE_MAX_BYTES` | `50000` | Model-facing script output cap |
| `EXECUTE_CODE_MAX_SCRIPT_CHARS` | `20000` | Script input size cap |

## Usage limits

| Variable | Default | Notes |
| --- | --- | --- |
| `MAX_LLM_REQUESTS_PER_TASK` | `1000` | Must be ≥ `LLM_MAX_ITERATIONS` |
| `MAX_TASKS_PER_USER_PER_DAY` | `10000` | Must be > 0 |
| `MAX_INPUT_TOKENS_PER_TASK` | `0` | `0` = off (providers may omit usage) |
| `MAX_INPUT_TOKENS_PER_CI_TASK` | `300000` | `0` = inherit above |
| `MAX_OUTPUT_TOKENS_PER_TASK` | `0` | `0` = off |

## Webhook inbox

| Variable | Default | Notes |
| --- | --- | --- |
| `WEBHOOK_DELIVERY_RETENTION_HOURS` | `168` | Audit + replay window |
| `WEBHOOK_DELIVERY_STALE_S` | `300` | Stuck `received` rows are replayed after this |

## Social login

| Variable | Default | Notes |
| --- | --- | --- |
| `GOOGLE_OAUTH_CLIENT_ID` | empty | |
| `GOOGLE_OAUTH_CLIENT_SECRET` | empty | **Secret** |
| `GOOGLE_OAUTH_REDIRECT_URI` | empty | Must match the provider registration |
| `GITHUB_LOGIN_CLIENT_ID` | empty | Login only — not the App client id |
| `GITHUB_LOGIN_CLIENT_SECRET` | empty | **Secret** |
| `GITHUB_LOGIN_REDIRECT_URI` | empty | |
| `GOOGLE_OAUTH_ISSUER` | `https://accounts.google.com` | Both documented spellings accepted |

## GitHub App

| Variable | Default | Notes |
| --- | --- | --- |
| `GITHUB_APP_ID` | empty | Numeric App id, **not** an installation id |
| `GITHUB_APP_PRIVATE_KEY` | empty | Inline PEM. **Secret**; prefer the path variable |
| `GITHUB_APP_PRIVATE_KEY_PATH` | empty | Path to the PEM. **Secret file** |
| `GITHUB_WEBHOOK_SECRET` | empty | **Secret**; must match GitHub |
| `GITHUB_API_URL` | `https://api.github.com` | Override for GHES |
| `GITHUB_APP_CLIENT_ID` | empty | App user-authorization |
| `GITHUB_APP_CLIENT_SECRET` | empty | **Secret** |
| `GITHUB_APP_REDIRECT_URI` | empty | Empty = App's first registered callback |
| `GITHUB_APP_SLUG` | empty | Public; drives the install button |
| `GITHUB_APP_INSTALL_URL` | empty | Public; overrides the slug |

## Trigger policy

| Variable | Default | Notes |
| --- | --- | --- |
| `AUTO_RUN_ON_WEBHOOK` | `1` | **Deprecated and ignored**: created tasks always enqueue |
| `CI_TRIGGER_EVENTS` | `workflow_run` | Add `check_run` only if needed |
| `CI_ACTIONS_CHECKS_ONLY` | `1` | With `check_run`, accept only Actions checks |
| `CI_WORKFLOW_ALLOWLIST` | empty | Names or paths; empty = all |
| `CI_BRANCH_POLICY` | `all` | `all` \| `default_only` \| `allowlist` |
| `CI_BRANCH_ALLOWLIST` | empty | Used by the `allowlist` policy |
| `CI_IGNORE_BRANCH_PREFIXES` | `fixhub-fixes/` | Prevents self-triggering |
| `CI_FAILURE_CONCLUSIONS` | `failure,timed_out,startup_failure` | What counts as broken |
| `CI_UNOBSERVABLE_MAX_TICKS` | `30` | ≈30 minutes before `FAILED` |
| `CI_WEAKENING_GATE` | `block` | `block` \| `warn` \| `off` |
| `AUTO_PUBLISH` | `1` | `0` stops at `NEEDS_REVIEW` |

## Queue

| Variable | Default | Notes |
| --- | --- | --- |
| `REDIS_URL` | `redis://localhost:6379/0` | |
| `QUEUE_NAME` | `fixhub` | RQ queue |

## Authentication

| Variable | Default | Notes |
| --- | --- | --- |
| `AUTH_COOKIE_NAME` | `fixhub_session` | |
| `AUTH_SESSION_DAYS` | `7` | |
| `AUTH_COOKIE_SECURE` | `0` | **Must be `1` in `staging`/`prod`** |
| `AUTH_COOKIE_SAMESITE` | `lax` | |
| `AUTH_PASSWORD_MIN_LEN` | `10` | |
| `LOGIN_MAX_ATTEMPTS` | `5` | |
| `LOGIN_WINDOW_S` | `900` | |
| `LOGIN_LOCKOUT_S` | `900` | |
| `ADMIN_EMAILS` | empty | Comma-separated; promoted at startup, never demoted |

## Credential encryption

| Variable | Default | Notes |
| --- | --- | --- |
| `FIXHUB_CREDENTIAL_ENCRYPTION_KEY` | empty | **Secret**; required in `staging`/`prod` |
| `FIXHUB_CREDENTIAL_ENCRYPTION_KEY_PREVIOUS` | empty | **Secret**; decryption only during rotation |

## Workspaces

| Variable | Default | Notes |
| --- | --- | --- |
| `WORKSPACE_ROOT` | `./workspaces` | Docker: `/tmp/fixhub-workspaces` |
| `WORKSPACE_KEEP` | `0` | `1` keeps workspaces after terminal states |
| `WORKSPACE_DIR_MODE` | `0o770` (decimal `504`) | **Decimal int** in env; never octal literals |
| `WORKSPACE_FILE_MODE` | `0o644` (decimal `420`) | Same |

## Sandbox selection

| Variable | Default | Notes |
| --- | --- | --- |
| `SANDBOX_BACKEND` | `host` | `host` (dev only) \| `firecracker` (required in prod) |
| `FC_REQUIRE_KVM` | `0` | `1` makes KVM tests fail instead of skip |

## Firecracker

| Variable | Default | Notes |
| --- | --- | --- |
| `FC_BINARY` | `/usr/local/bin/firecracker` | |
| `JAILER_BINARY` | `/usr/local/bin/jailer` | |
| `FC_KERNEL_IMAGE` | `/srv/firecracker/kernel/vmlinux` | |
| `FC_ROOTFS_IMAGE` | `/srv/firecracker/rootfs/base.ext4` | |
| `FC_CHROOT_BASE` | `/srv/firecracker/jails` | Root-owned, non-world-writable |
| `FC_GUEST_VCPU` | `2` | |
| `FC_GUEST_MEM_MIB` | `1024` | |
| `FC_OVERLAY_MB` | `5120` | Writable-disk cap; base must fit |
| `FC_PIDS_MAX` | `256` | Guest process cap |
| `FC_VM_MAX_RUNTIME_S` | `7500` | Must stay below `JOB_TIMEOUT_S` |
| `FC_OWNER_STALE_S` | `900` | Heartbeat staleness |
| `FC_BOOT_TIMEOUT_S` | `30` | |
| `FC_VSOCK_TIMEOUT_S` | `10` | |
| `FC_NETD_SOCKET` | `/run/fixhub-netd.sock` | Set in deployed API/worker; empty = direct |
| `FC_NETD_DIRECT` | unset | `1` forces direct execution (root debugging) |
| `FC_EGRESS_PROXY_ADDR` | `10.200.0.1` | |
| `FC_EGRESS_PROXY_PORT` | `8443` | |
| `FC_DNS_STUB_ADDR` | `10.200.0.1` | |
| `FC_EGRESS_ALLOWLIST` | `github.com,api.github.com,codeload.github.com,objects.githubusercontent.com,pypi.org,files.pythonhosted.org,registry.npmjs.org` | Host suffixes |

## Sync caps

| Variable | Default | Notes |
| --- | --- | --- |
| `FC_SYNC_MANIFEST_MAX_FILES` | `8000` | Manifest entries |
| `FC_SYNC_MAX_FILES` | `2000` | Files transferred per sync |
| `FC_SYNC_MAX_BYTES` | `10485760` | Total bytes per sync |
| `FC_SYNC_FILE_MAX_BYTES` | `2000000` | Per-file cap |

Exceeding any cap fails the sync (fail closed), never truncates.

## Required by role

| Role | Required |
| --- | --- |
| API in `dev` | `ENV` |
| API in `staging`/`prod` | `ENV`, Postgres `DATABASE_URL`, `AUTH_COOKIE_SECURE=1`, `FIXHUB_CREDENTIAL_ENCRYPTION_KEY`, `SANDBOX_BACKEND=firecracker`, valid Firecracker artifacts, usable `WORKSPACE_ROOT` |
| Worker | `DATABASE_URL`, `REDIS_URL` |
| Live GitHub runs | `GITHUB_APP_ID`, key (inline or path), `GITHUB_WEBHOOK_SECRET` |
| In-app Connect flow | `GITHUB_APP_CLIENT_ID`, `GITHUB_APP_CLIENT_SECRET` |
| Any agent run | an LLM key (global or the user's BYOK) |
| Social login | the corresponding `*_CLIENT_ID` / `*_SECRET` pair |

## Next

- [Configuration reference](configuration-reference.md)
- [Environment configuration](../getting-started/environment-configuration.md)
- [Secrets and token handling](../security/secrets-and-token-handling.md)
