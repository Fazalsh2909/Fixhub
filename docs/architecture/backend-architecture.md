# Backend architecture

The backend is a FastAPI application with one router-per-concern and a service layer that is deliberately importable from both the API process and the worker.

## Module map

```text
backend/app/
├── main.py            app assembly, startup guards, repository/task routes, daemon ticks
├── config.py          Settings + validate_timeout_ladder + validate_usage_limits
├── api/
│   ├── deps.py        get_current_user, require_admin, require_csrf, ownership lookups
│   ├── auth.py        signup / login / logout / me
│   ├── auth_social.py Google OIDC + GitHub OAuth login
│   ├── ide.py         task-scoped file, diff, terminal, chat, SSE, approve
│   ├── llm_keys.py    BYOK credential CRUD, provider test, master-key rotation
│   └── ratelimit.py   login attempt buckets
├── db/
│   ├── models.py      SQLAlchemy tables
│   ├── database.py    engine, session, utcnow, ensure_columns
│   └── migrate.py     Alembic upgrade_head wrapper
├── github/
│   ├── app_auth.py    App JWT + installation tokens
│   ├── client.py      minimal httpx REST client
│   ├── install.py     install/OAuth flow, ownership verification
│   ├── webhook.py     HMAC verify, trigger policy, dedupe, task creation
│   └── publisher.py   branch, commit, push, PR create-or-update
├── tasks/
│   ├── service.py     the orchestrator (run_task_inline, claim, publish, approve)
│   ├── queue.py       enqueue, job ids, concurrency caps, health
│   ├── worker.py      RQ entrypoint
│   ├── ciwatch.py     post-publish CI observation
│   └── reconciler.py  re-enqueue orphaned QUEUED tasks
├── agent/
│   ├── loop.py        bounded tool loop with governor
│   ├── tools.py       8 tool implementations + schemas
│   ├── paths.py       path jail + sensitive-file policy
│   ├── prompt.py      system prompt
│   ├── context.py     TaskContext assembly
│   └── skills/        trigger → instruction document
├── llm/
│   ├── client.py      chat_completion with retries + usage collection
│   ├── credentials.py BYOK resolution and encryption use
│   ├── crypto.py      Fernet encrypt/decrypt with key versioning
│   └── providers.py   provider catalogue
├── sandbox/
│   ├── backend.py     ABC + dispatch (host | firecracker)
│   ├── sandbox.py     host backend, denylist, env scrub, tree kill, redaction
│   ├── firecracker.py jailer lifecycle, vsock, repo sync, orphan reaper
│   ├── net.py         netns / TAP / veth / nft isolation
│   ├── egress.py      SNI proxy + DNS stub
│   ├── netd_client.py typed client for the root daemon
│   ├── images.py      artifact verification
│   ├── manifest.py    guest→host sync manifest
│   ├── guest_agent.py host side of the vsock protocol
│   └── guest/agent.py guest-side exec server (baked into the rootfs)
└── repo/
    ├── workspace.py   clone / checkout / destroy
    ├── changes.py     change detection, diff shaping, exclusions
    └── workspace_preflight.py  permission preflight
```

Line counts (verified): `tasks/service.py` 2314, `sandbox/firecracker.py` 2070, `agent/loop.py` 1191, `github/webhook.py` 1177, `sandbox/net.py` 1035, `github/install.py` 901, `api/auth_social.py` 766, `github/client.py` 695, `agent/tools.py` 504, `api/ide.py` 465.

## Router assembly

`backend/app/main.py` mounts six routers and declares the rest inline.

```python
app.include_router(auth_router)          # /api/auth/*
app.include_router(auth_social_router)   # prefix="/api/auth" -> /api/auth/google/*, /github/*
app.include_router(llm_keys_router)      # /api/llm/*
app.include_router(github_router)        # webhook.py -> POST /webhooks/github
app.include_router(github_install_router)# /api/github/install/*
app.include_router(ide_router)           # /api/tasks/{id}/*
```

Inline `@app.*` routes cover health/readiness, repositories, GitHub data reads, tasks, queue health and the manual CI-watch trigger. The complete list with request/response shapes is in [API reference](../reference/api-reference.md).

## Startup sequence

`@app.on_event("startup")` runs `_create_tables()`:

```mermaid
flowchart TD
  A["_env_name() validate dev|staging|prod"] --> B["_enforce_production_guards<br/>(staging/prod only)"]
  B --> C["_validate_startup_timeouts"]
  C --> D["validate_usage_limits"]
  D --> E["migrate.upgrade_head()<br/>Alembic is schema authority"]
  E --> F{"ENV == dev?"}
  F -->|"yes"| G["create_all + ensure_columns"]
  F -->|"no"| H["skip"]
  G --> I["workspace_preflight"]
  H --> I
  I --> J["_promote_admins"]
  J --> K["_sweep_stale_running_tasks"]
  K --> L["start ci-watcher thread<br/>60 s"]
  L --> M["start recovery sweep thread<br/>300 s"]
  M --> N["start queued reconciler thread<br/>60 s"]
```

A failed migration raises `MigrationFailed` and stops startup in every environment; there is no `create_all` rescue path in `staging`/`prod`.

## Background threads

Three daemon threads start with the API. All of them are single-instance conveniences, not distributed schedulers: each tick is written to be idempotent and multi-replica safe, but only one API instance is assumed in the default deployment.

| Thread | Interval | Work | Source |
| --- | --- | --- | --- |
| `ci-watcher` | 60 s | `ciwatch.check_awaiting_ci()` | `main.py::_start_ci_watcher` |
| `recovery-sweep` | 300 s | expired-lease re-queue, legacy stale sweep, webhook replay | `main.py::_sweep_stale_running_tasks` |
| `queued-reconciler` | 60 s | `reconciler.requeue_orphaned()` | `main.py::_start_queued_reconciler` |

`@app.on_event("shutdown")` sets an event the ticks check, so a graceful stop does not schedule new passes. Ticks never raise: each is wrapped in `try/except` and logs.

The API tier deliberately does **not** reap microVMs. `destroy_orphans()` runs only in the worker process (`tasks/worker.py`), because only the host that owns a jail can safely decide a VM is dead.

## Layer rules the code follows

1. **Routers validate and delegate.** Route bodies do CSRF checks, ownership lookups and payload validation, then call into `tasks/service.py`, `github/*` or `repo/*`. Business rules that matter for correctness live below the router.
2. **The service layer is importable from the worker.** `service.run_task_inline` must not import the FastAPI app; it takes `task_id` and loads everything else from the database.
3. **The sandbox is a dispatch point.** `sandbox/backend.py` is an ABC with `get_backend(name)` / `run_command(...)`. `tools.py` checks `active_backend_name()` and routes to the microVM methods when the backend is `firecracker`. Unknown backend names fail closed.
4. **Redaction is central.** All tool output passes through `sandbox.redact()` before it reaches the model or an event row.
5. **No secrets in logs.** `repo/workspace.py::redact_url_credentials` strips userinfo from clone URLs before any logging.

## Error handling conventions

| Situation | Behaviour |
| --- | --- |
| Unauthenticated | `401` from `get_current_user` |
| Cross-origin mutation | `403` from `require_csrf` |
| Missing or foreign resource | `404` from `require_owned_task` / `require_owned_repository_by_name` (never a leak of existence) |
| Non-admin on an operational route | `403` from `require_admin` |
| GitHub API failure | `502` with a truncated message |
| Expired workspace | `410` from `ide._workspace_or_410` |
| Sensitive file access | `403` |
| LLM blocked / misconfigured | Task → `BLOCKED`, never a fake success |
| Unexpected crash with real changes | Task → `NEEDS_REVIEW`, workspace preserved |

## Next

- [Frontend architecture](frontend-architecture.md)
- [Task lifecycle](task-lifecycle.md)
- [Queue and worker architecture](queue-and-worker-architecture.md)
- [API reference](../reference/api-reference.md)
