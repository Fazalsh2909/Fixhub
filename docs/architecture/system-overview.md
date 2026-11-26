# System overview

FixHub turns a GitHub signal into a reviewed pull request. This page describes the services, what each owns, and where the trust boundaries sit. Everything here is traced to source files.

## Services

| Service | Process | Responsibility | Key files |
| --- | --- | --- | --- |
| API | `uvicorn app.main:app` | HTTP surface, authentication, repository/task CRUD, IDE file access, webhook endpoint, background ticks (CI watcher, lease sweep, queued reconciler, webhook replay) | `backend/app/main.py`, `backend/app/api/*`, `backend/app/github/webhook.py` |
| Worker | `python -m app.tasks.worker` | Consumes RQ jobs, claims tasks, orchestrates the agent, publishes, destroys sandboxes | `backend/app/tasks/worker.py`, `backend/app/tasks/service.py` |
| Queue | Redis + RQ | Durable job queue, worker registry, result storage | `backend/app/tasks/queue.py` |
| Database | PostgreSQL (prod) / SQLite (dev) | Tasks, events, repositories, users, sessions, credentials, usage, webhook inbox | `backend/app/db/models.py` |
| Frontend | Vite/React SPA | Sign-in, repository connection, task list, activity feed, file explorer, editor, diff, review | `frontend/src/**` |
| Sandbox host services | `fixhub-netd`, `fixhub-egress` (root systemd) | Privileged networking/jail operations on behalf of the unprivileged API, and the egress proxy + DNS stub | `infra/firecracker/fixhub-netd.py`, `backend/app/sandbox/egress.py` |
| MicroVM | Firecracker guest | Executes untrusted repository code, holds a tokenless checkout | `backend/app/sandbox/firecracker.py`, `backend/app/sandbox/guest/agent.py` |

## Component diagram

```mermaid
flowchart TB
  subgraph ext["External"]
    GH["GitHub<br/>App API + webhooks"]
    LLM["LLM provider<br/>OpenAI-compatible"]
    USER["Developer browser"]
  end

  subgraph host["FixHub host"]
    subgraph api_tier["Unprivileged: User=fixhub, NoNewPrivileges"]
      API["FastAPI<br/>app/main.py"]
      WRK["RQ worker<br/>app/tasks/service.py"]
      TICKS["Daemon ticks<br/>ci-watch / lease sweep / reconciler"]
    end
    REDIS[("Redis")]
    PG[("PostgreSQL")]
    WS[("WORKSPACE_ROOT<br/>task-{id}")]
    subgraph priv["Root systemd services"]
      NETD["fixhub-netd<br/>typed ops over /run/fixhub-netd.sock"]
      EGR["fixhub-egress<br/>SNI proxy :8443 + DNS stub :53"]
    end
    FE["nginx + React SPA"]
  end

  subgraph sbx["Per-task microVM"]
    GUEST["Guest agent<br/>tokenless checkout"]
  end

  USER -->|"HTTPS"| FE
  FE -->|"session cookie /api/*"| API
  GH -->|"HMAC webhook"| API
  API --> PG
  API --> REDIS
  API -->|"enqueue"| REDIS
  REDIS --> WRK
  API --> TICKS
  TICKS --> PG
  WRK --> PG
  WRK --> WS
  WRK -->|"vsock exec"| GUEST
  WRK -->|"typed ops"| NETD
  NETD -->|"netns / nft / jailer"| sbx
  GUEST -->|"TCP 443 via nft redirect"| EGR
  EGR -->|"allowlisted SNI"| GH
  WRK -->|"LLM calls stay on host"| LLM
  WRK -->|"push / PR as GitHub App"| GH
```

## Trust boundaries

Four boundaries matter.

### 1. Browser → API

The browser holds nothing but an opaque session cookie (`fixhub_session`, `HttpOnly`, `SameSite=Lax`, `Secure` in deployed environments). No token is stored in `localStorage`, and no API key ever reaches the client (`frontend/src/api.ts` uses `credentials: "include"` only). State-changing requests are additionally checked with a same-origin `Origin` comparison (`require_csrf` in `backend/app/api/deps.py`).

### 2. API → privileged host operations

The API and worker run as an unprivileged user with `NoNewPrivileges=true`. They cannot create network namespaces, TAP devices, nftables rules, or spawn the jailer. Every such operation is a typed request to `fixhub-netd` over a Unix socket with `SO_PEERCRED` peer authentication. The wire format carries only `{op, task_id}` plus three bounded resource scalars; interface names, addresses, routes, chains and argv are derived server-side from `task_id`.

This matters because `NoNewPrivileges=true` blocks *all* privilege gain on `exec`: setuid helpers, `sudo`, and file capabilities are dead ends from that process. A separately started root service is the only delegation that does not weaken the API's hardening.

### 3. Host → microVM

The guest receives a tokenless repository checkout. `.git` objects and refs stay on the host. The guest never receives FixHub session secrets, database credentials, LLM API keys, the GitHub App private key, other users' credentials, host filesystem access, the Firecracker API socket, or installation tokens. Guest→host communication is a vsock protocol whose calls take no token parameter.

Egress from the guest is default-deny at the host: all TCP 443 is DNATed to the host SNI proxy, DNS goes only to the host stub, metadata/RFC1918/loopback/IPv6 are dropped, and there is no shared bridge or shared L2 between tasks.

### 4. Worker → GitHub

The worker mints installation tokens (`backend/app/github/app_auth.py`) and uses them for clone and publish. Tokens are embedded only in clone URLs and are registered for redaction from all tool output (`sandbox.register_secret` / `redact`). The model's tool layer has no code path that reaches the GitHub API for write operations: the agent can read files, write files and run commands inside the workspace, and that is all.

## How state reaches the UI

```mermaid
sequenceDiagram
  participant UI as React UI
  participant API as FastAPI
  participant DB as Database
  participant SSE as SSE endpoint

  UI->>API: GET /api/tasks/{id}/events?after=0
  API->>DB: select task_events ordered by id
  API-->>UI: {events: [...]}
  UI->>SSE: GET /api/tasks/{id}/chat/stream?after=0
  loop every event
    SSE-->>UI: data: {id, type, data, at}
  end
  loop every 3 s
    UI->>API: GET /api/tasks/{id}/events?after=<last id>
    API-->>UI: new events only
  end
```

`frontend/src/hooks/useTaskEvents.ts` merges by event `id`, so an event delivered by both the stream and the polling fallback (or twice by a reconnecting stream) appears exactly once. Switching tasks resets the list and closes the stream.

The server never pushes from the worker to the browser. The worker writes `task_events` rows; the SSE endpoint polls the table and streams new rows to connected clients. This keeps the worker free of connection state and makes a dropped connection recoverable.

## Request paths, summarised

```mermaid
flowchart LR
  A["issues.opened<br/>workflow_run.failure"] --> B["webhook verify<br/>HMAC + delivery id"]
  B --> C["task row<br/>status=QUEUED"]
  C --> D["enqueue_for_task"]
  D --> E["claim_task<br/>QUEUED→RUNNING + lease"]
  E --> F["clone workspace<br/>deterministic branch"]
  F --> G["provision sandbox"]
  G --> H["agent loop<br/>tools on vsock"]
  H --> I["sync guest→host<br/>verify declared edits"]
  I --> J{"AUTO_PUBLISH"}
  J -->|"0"| K["NEEDS_REVIEW"]
  J -->|"1"| L["commit + push + PR"]
  K -->|"approve"| L
  L --> M["AWAITING_CI"]
  M -->|"green"| N["COMPLETED"]
  M -->|"red, ≤3 repairs"| E
  M -->|"red, >3 repairs"| O["FAILED"]
```

Detailed traces: [GitHub issue to pull request](../core-workflows/github-issue-to-pull-request.md) and [CI failure to repair](../core-workflows/ci-failure-to-repair.md).

## Deliberate design constraints

These are visible in the code, not aspirations.

1. **FixHub owns Git.** The model cannot branch, commit, push or open a PR. One task maps to one workspace, one deterministic branch and one PR (`backend/app/github/publisher.py`).
2. **No local "validation gate" engine.** An earlier design ran pinned `ruff`/`pytest` gates on the host before pushing. That module (`app/verify/gates.py`) no longer exists in this tree; verification is the agent running the repository's own commands plus the CI watcher's real result. Any document claiming host-side gates is describing a removed component.
3. **No memory store.** The per-repository memory store was dropped in migration `0006_drop_memories`; `app/memory/` does not exist.
4. **One attempt per task.** There are no hidden retries inside an attempt. Retrying is an explicit user action (`POST /api/tasks/{id}/run`) or a CI repair round (bounded to 3).
5. **Everything fails closed.** Missing KVM, unreachable Redis, failed migration, unusable workspace root, failed sync: each stops the run with a recorded error instead of falling back to a weaker mode.

## Next

- [Backend architecture](backend-architecture.md)
- [Frontend architecture](frontend-architecture.md)
- [Task lifecycle](task-lifecycle.md)
- [Threat model](../security/threat-model.md)
