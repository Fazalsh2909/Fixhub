# Configuration reference

The rules the configuration must satisfy, and the numbers that ship. All enforced by validators in `backend/app/config.py` at startup — a violation refuses to boot rather than running in an unsafe shape.

## Timeout ladder

Defaults in this tree:

| Knob | Default | Meaning |
| --- | --- | --- |
| `LLM_TIMEOUT_S` | 120 | One provider request |
| `COMMAND_TIMEOUT_S` | 180 | One tool/process call |
| `LLM_MAX_RUNTIME_S` | 3600 | One agent-loop invocation |
| `AGENT_BUDGET_S` | 7200 | Cumulative per task (initial + follow-up rounds) |
| `JOB_TIMEOUT_S` | 9000 | RQ kill |
| `TASK_LEASE_S` | 10800 | Claim lifetime / recovery threshold |
| `LEASE_RENEW_EVERY_S` | 120 | Heartbeat |
| `TOOL_CLEANUP_GRACE_S` | 30 | Grace after a long tool |
| `FC_VM_MAX_RUNTIME_S` | 7500 | MicroVM reaper cap |

### Rules (`validate_timeout_ladder`)

Every one of these is checked; the error names the offending pair.

```text
LLM_TIMEOUT_S > 0
COMMAND_TIMEOUT_S > 0
LLM_MAX_RUNTIME_S, AGENT_BUDGET_S, JOB_TIMEOUT_S, TASK_LEASE_S, LEASE_RENEW_EVERY_S > 0

LLM_TIMEOUT_S   <  COMMAND_TIMEOUT_S
COMMAND_TIMEOUT_S  <= LLM_MAX_RUNTIME_S
LLM_MAX_RUNTIME_S  <= AGENT_BUDGET_S
AGENT_BUDGET_S     <  JOB_TIMEOUT_S
JOB_TIMEOUT_S      <  TASK_LEASE_S

LEASE_RENEW_EVERY_S << TASK_LEASE_S          (i.e. renew < lease/4 or renew < lease)
0 <= TOOL_CLEANUP_GRACE_S < LEASE_RENEW_EVERY_S

TASK_LEASE_S > LLM_TIMEOUT_S + COMMAND_TIMEOUT_S
             + LEASE_RENEW_EVERY_S + TOOL_CLEANUP_GRACE_S

TASK_LEASE_S <= 2 * JOB_TIMEOUT_S + 3600
```

With the defaults: `120 < 180 ≤ 3600 ≤ 7200 < 9000 < 10800`, `120 ≪ 10800`, `0 ≤ 30 < 120`, `10800 > 120+180+120+30 = 450`, `10800 ≤ 2*9000+3600 = 21600`.

### Why the last two rules

- The lease must outlive one slow provider call plus one slow tool plus a heartbeat plus cleanup. Otherwise a live worker is reaped mid-run.
- The lease must not be arbitrarily huge. A lease of days would make recovery effectively manual.

### Environments

| Environment | Violation behaviour |
| --- | --- |
| `staging`/`prod` | Refuses startup |
| `dev` | Refuses startup unless `DEV_SLOW_MODEL=1` |

`DEV_SLOW_MODEL=1` documents an intentional relaxation for slow free-tier models. It does **not** skip validation; it only permits an incoherent ladder in non-production.

A previously documented ladder (`LLM_MAX_RUNTIME_S=900`, `AGENT_BUDGET_S=2100`, `JOB_TIMEOUT_S=2400`, `TASK_LEASE_S=3600`, `FC_VM_MAX_RUNTIME_S=1500`) is stale. The values above are from `config.py`.

## Usage limits (`validate_usage_limits`)

| Setting | Default | Rule |
| --- | --- | --- |
| `MAX_LLM_REQUESTS_PER_TASK` | 1000 | must be > 0 and ≥ `LLM_MAX_ITERATIONS` |
| `MAX_TASKS_PER_USER_PER_DAY` | 10000 | must be > 0 |
| `MAX_INPUT_TOKENS_PER_TASK` | 0 | ≥ 0; 0 = off |
| `MAX_INPUT_TOKENS_PER_CI_TASK` | 300000 | ≥ 0; 0 = inherit |
| `MAX_OUTPUT_TOKENS_PER_TASK` | 0 | ≥ 0; 0 = off |
| `LLM_CI_MAX_REQUESTS_PER_TASK` | 30 | ≥ 0 |
| `MAX_RUNNING_PER_USER` | 100 | in `prod`: must be > 0 |
| `MAX_RUNNING_TASKS_GLOBAL` | 100 | in `prod`: must be > 0 |

The `MAX_LLM_REQUESTS_PER_TASK ≥ LLM_MAX_ITERATIONS` rule exists because a lower request cap fires before the iteration cap on every long run — the loop would appear to "stop early" with no obvious cause.

Production forbids `0` (unlimited) concurrency. Token caps of `0` are allowed because many providers omit usage information; fabricating counts is never an option.

## Production guards

`_enforce_production_guards`, applied to `staging` **and** `prod`:

| Check | Failure message |
| --- | --- |
| `DATABASE_URL` starts with `postgres` | `refusing <label> startup on SQLite` / `on unsupported database` |
| `AUTH_COOKIE_SECURE` truthy | `refusing <label> startup with insecure auth cookie` |
| `FIXHUB_CREDENTIAL_ENCRYPTION_KEY` non-empty | `refusing <label> startup without FIXHUB_CREDENTIAL_ENCRYPTION_KEY` |
| `validate_usage_limits` | `refusing <label> startup: unsafe usage-limit configuration: …` |
| `validate_timeout_ladder` | `refusing <label> startup: unsafe timeout/lease configuration: …` |
| `SANDBOX_BACKEND == "firecracker"` | `refusing <label> startup on SANDBOX_BACKEND='host'` |
| `images.verify_artifacts()["ok"]` | `refusing <label> startup: firecracker prerequisites missing: …` |

`ENV` itself is validated first (`dev|staging|prod`), so a typo cannot skip all of the above.

Workspace usability is checked after migration: `workspace_preflight.preflight_workspace_root()`. A failure stops `staging`/`prod` and logs a warning in `dev`.

## Feature switches

| Setting | Values | Effect |
| --- | --- | --- |
| `SANDBOX_BACKEND` | `host`, `firecracker` | Execution substrate. Unknown values fail closed |
| `AUTO_PUBLISH` | `1`, `0` | Publish immediately vs stop at `NEEDS_REVIEW` |
| `CI_TRIGGER_EVENTS` | `workflow_run[,check_run]` | Which events create CI tasks |
| `CI_BRANCH_POLICY` | `all`, `default_only`, `allowlist` | Branch filter |
| `CI_WEAKENING_GATE` | `off`, `warn`, `block` | Pre-publish CI-weakening policy |
| `WORKSPACE_KEEP` | `0`, `1` | Keep workspaces after terminal states |
| `FC_REQUIRE_KVM` | `0`, `1` | Make KVM tests fail instead of skip |
| `FC_NETD_SOCKET` | path or empty | Delegation to the root daemon |
| `DEV_SLOW_MODEL` | `0`, `1` | Non-prod ladder relaxation |
| `AUTO_RUN_ON_WEBHOOK` | `0`, `1` | **Ignored** (deprecated) |

## Integer encoding gotchas

`WORKSPACE_DIR_MODE` and `WORKSPACE_FILE_MODE` are declared as `int` with octal-looking defaults (`0o770`, `0o644`). Overriding them from an environment variable requires **decimal**:

```dotenv
WORKSPACE_DIR_MODE=504    # 0o770
WORKSPACE_FILE_MODE=420   # 0o644
```

Writing `0o770` in `.env` fails to parse. The config comment calls this out because it has bitten before.

## Pydantic behaviour worth knowing

```python
SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")
```

- `extra="ignore"`: an unknown variable is silently ignored. A typo does not raise. Verify the effective value.
- Real environment variables override `.env`.
- Errors are pydantic `ValidationError`s (e.g. `WORKSPACE_DIR_MODE=abc`), raised at import of `app.config`.
- Empty string for an `int` field fails; unset uses the default.

## Where each value is consumed

| Area | Consumed by |
| --- | --- |
| Database | `db/database.py` |
| Queue | `tasks/queue.py`, `tasks/worker.py` |
| Leases and timeouts | `tasks/service.py`, `agent/loop.py`, `tasks/queue.py` |
| LLM | `llm/client.py`, `config.active_llm` |
| GitHub App | `github/app_auth.py`, `github/install.py`, `github/client.py` |
| Trigger policy | `github/webhook.py` |
| Sandbox | `sandbox/backend.py`, `sandbox/firecracker.py`, `sandbox/net.py`, `sandbox/egress.py` |
| Auth | `api/auth.py`, `api/auth_social.py`, `api/deps.py`, `api/ratelimit.py` |
| Credentials | `llm/crypto.py`, `llm/credentials.py` |
| Workspaces | `repo/workspace.py`, `repo/workspace_preflight.py` |
| CI watcher | `tasks/ciwatch.py` |

## Next

- [Environment variables](environment-variables.md)
- [Environment configuration](../getting-started/environment-configuration.md)
- [Operations: scaling](../operations/scaling-and-capacity.md)
