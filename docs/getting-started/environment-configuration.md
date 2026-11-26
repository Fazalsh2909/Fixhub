# Environment configuration

FixHub loads all configuration from environment variables through Pydantic Settings (`backend/app/config.py`). `.env` in the backend working directory is read automatically; real environment variables always win over the file.

```python
model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")
```

`extra="ignore"` means an unknown variable is silently ignored — a typo in a variable name does **not** raise, it just leaves the default in place. Verify the effective value instead of assuming it was read (see [Verifying](#verifying-what-was-loaded)).

## Source of truth

`backend/app/config.py` is authoritative. `backend/.env.example` is a convenience file and is **incomplete** — it omits, among others, `FC_NETD_SOCKET`, `FC_SYNC_*`, `AUTH_COOKIE_NAME`, `AUTH_SESSION_DAYS`, `AUTH_COOKIE_SAMESITE`, `AUTH_PASSWORD_MIN_LEN`, `LLM_MAX_TOKENS`, `LLM_READ_RESULT_MAX_CHARS`, `LLM_STALL_WINDOW`, `LLM_REPEAT_SUPPRESS_*`, `LLM_MAX_READS_PER_PATH`, `CI_UNOBSERVABLE_MAX_TICKS`, `CI_WEAKENING_GATE`, `WEBHOOK_DELIVERY_*`, `WORKSPACE_DIR_MODE`, `WORKSPACE_FILE_MODE`, `FC_EGRESS_PROXY_ADDR`, `FC_EGRESS_PROXY_PORT`, `FC_NETD_*`. If a setting is not in the example file, it still exists and still has a default.

The complete list with defaults is in [Environment variables](../reference/environment-variables.md).

## Validation and fail-closed startup

Three validators run at boot (`backend/app/main.py::_create_tables`).

### 1. Environment name

```python
_VALID_ENVS = {"dev", "staging", "prod"}
```

Any other value raises `RuntimeError: refusing startup: unknown ENV=...`. This exists because an earlier version compared against the literal `"prod"`, so `ENV=production` silently skipped every production guard.

### 2. Production guards (`staging` and `prod` only)

Refuses startup unless:

| Condition | Error text |
| --- | --- |
| `DATABASE_URL` starts with `postgres` | `refusing production startup on SQLite` |
| `AUTH_COOKIE_SECURE` is truthy | `refusing production startup with insecure auth cookie` |
| `FIXHUB_CREDENTIAL_ENCRYPTION_KEY` is non-empty | `refusing production startup without FIXHUB_CREDENTIAL_ENCRYPTION_KEY` |
| `validate_usage_limits()` passes | `refusing production startup: unsafe usage-limit configuration …` |
| `validate_timeout_ladder()` passes | `refusing production startup: unsafe timeout/lease configuration …` |
| `SANDBOX_BACKEND == "firecracker"` | `refusing production startup on SANDBOX_BACKEND='host'` |
| `images.verify_artifacts()` reports `ok` | `refusing production startup: firecracker prerequisites missing: …` |

### 3. Timeout ladder (`dev` too)

`validate_timeout_ladder()` must pass in every environment. In `dev` an invalid ladder raises unless `DEV_SLOW_MODEL=1` is set explicitly. The rules and defaults are in [Configuration reference](../reference/configuration-reference.md).

### 4. Workspace preflight

`workspace_preflight.preflight_workspace_root()` checks that the process identity can traverse, create and write inside `WORKSPACE_ROOT` (including `.git/index` and loose objects). Failures stop `staging`/`prod` startup and log a warning in `dev`. This exists because a deployed run reached `git add` and failed with `Permission denied` halfway through staging a task's fix.

## Validation on the worker

`backend/app/tasks/worker.py` runs Alembic `upgrade_head()` in every environment and only calls `create_all`/`ensure_columns` when `ENV != "prod"`. It does not re-run the production guards; those are an API-tier responsibility. A production worker pointed at a SQLite URL will therefore start, but the API in front of it will not. Treat the two processes as one deployment unit.

## Secrets policy

- Never commit `backend/.env`, `*.pem`, `*.key`, `*.db`. All are in `.gitignore`; `.dockerignore` excludes them from images.
- `GITHUB_APP_PRIVATE_KEY` (inline PEM) exists, but `GITHUB_APP_PRIVATE_KEY_PATH` is the supported form and Compose mounts the file read-only.
- `FIXHUB_CREDENTIAL_ENCRYPTION_KEY` is a Fernet key. Generate one with:

  ```bash
  python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
  ```

  Rotation is covered in [Secrets and token handling](../security/secrets-and-token-handling.md).
- Never put a real secret into an `.env.example`, an issue, a log line or a document.

## Verifying what was loaded

```bash
cd backend
python -c "from app.config import settings; print(settings.model_dump(include={'ENV','DATABASE_URL','SANDBOX_BACKEND','LLM_PROVIDER','WORKSPACE_ROOT','JOB_TIMEOUT_S'}))"
```

On a running deployment, confirm a single setting reached the live process:

```bash
sudo tr '\0' '\n' < /proc/$(systemctl show -p MainPID --value fixhub-api)/environ | grep -E 'ENV=|AUTH_COOKIE_SECURE='
```

The `AUTH_COOKIE_SECURE=1` check is mandatory after installing the security drop-in — see [systemd services](../infrastructure/systemd-services.md).

## Development relaxations

| Setting | Effect |
| --- | --- |
| `ENV=dev` | Creates tables via `create_all`, permits SQLite, permits `SANDBOX_BACKEND=host`, logs (does not fail) an unusable workspace root |
| `DEV_SLOW_MODEL=1` | Non-production only: allows an incoherent (slower) timeout ladder for free-tier models. Production ignores the flag. |

Never copy development values into `staging`/`prod`: the guards exist because that happened.

## Next

- [Environment variables reference](../reference/environment-variables.md)
- [Configuration reference](../reference/configuration-reference.md)
- [Docker setup](docker-setup.md)
