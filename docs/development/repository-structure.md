# Repository structure

A map of every meaningful path, with what it is for. Generated from the tracked file list, not from memory.

## Top level

```text
.
├── README.md                 entry point
├── CHANGELOG.md              release notes
├── CONTRIBUTING.md           contribution workflow
├── CODE_OF_CONDUCT.md
├── SECURITY.md               vulnerability reporting
├── LICENSE                   MIT
├── docker-compose.yml        redis + postgres + backend + worker + frontend
├── .github/
│   ├── workflows/ci.yml      test, build, and deploy-to-staging job
│   ├── ISSUE_TEMPLATE/
│   └── pull_request_template.md
├── backend/                  FastAPI + worker
├── frontend/                 React SPA
├── infra/                    systemd units, deploy scripts, Firecracker tooling
└── docs/                     this documentation
```

## `backend/`

```text
backend/
├── Dockerfile                python:3.12-slim + git + ripgrep + ruff/mypy/pytest
├── requirements.txt          pinned runtime + test deps
├── alembic.ini
├── alembic/
│   ├── env.py
│   └── versions/0001…0011_*.py     the schema authority
├── .env.example              incomplete convenience file (config.py is authoritative)
├── app/                      see below
└── tests/                    pytest suite + benchmark harness
```

### `backend/app/`

| Path | Contents |
| --- | --- |
| `main.py` | App assembly, startup guards, repository/task/GitHub routes, daemon ticks, `/health`, `/readiness` |
| `config.py` | `Settings`, `validate_timeout_ladder`, `validate_usage_limits`, `active_llm` |
| `api/deps.py` | `get_current_user`, `require_admin`, `require_csrf`, ownership lookups |
| `api/auth.py` | signup / login / logout / me, session issuance |
| `api/auth_social.py` | Google OIDC + GitHub OAuth login, state signing, identity linking |
| `api/ide.py` | Task-scoped files, file read/save, diff, changes, events, terminal, chat, SSE, approve, verification |
| `api/llm_keys.py` | BYOK CRUD, provider test, key rotation |
| `api/ratelimit.py` | Login attempt buckets |
| `db/models.py` | All SQLAlchemy tables |
| `db/database.py` | Engine, `SessionLocal`, `utcnow`, `ensure_columns` |
| `db/migrate.py` | `upgrade_head()` wrapper |
| `github/app_auth.py` | App JWT + installation tokens |
| `github/client.py` | `httpx` REST client (PRs, checks, logs, contents, issues) |
| `github/install.py` | Install/OAuth flow, ownership verification, public config |
| `github/webhook.py` | Signature, dedupe, trigger policy, CI context, task insert |
| `github/publisher.py` | Branch, commit, push, PR create-or-update |
| `tasks/service.py` | The orchestrator: claim, run, publish, approve, cleanup |
| `tasks/queue.py` | Enqueue, job ids, caps, health |
| `tasks/worker.py` | RQ entrypoint |
| `tasks/ciwatch.py` | Post-publish CI observation and repair enqueue |
| `tasks/reconciler.py` | Orphaned `QUEUED` requeue |
| `agent/loop.py` | Bounded tool loop, governors, budgets |
| `agent/tools.py` | 8 tools + JSON schemas |
| `agent/paths.py` | Path jail + sensitive policy |
| `agent/prompt.py` | System prompt |
| `agent/context.py` | `TaskContext` |
| `agent/skills/` | `registry.py`, `loader.py`, `fix_issues.md`, `fix_ci_cd.md` |
| `agent/instructions/CI_REPAIR.md` | CI trigger instructions |
| `llm/client.py` | `chat_completion`, retries, usage collection |
| `llm/credentials.py` | BYOK resolution |
| `llm/crypto.py` | Fernet encrypt/decrypt |
| `llm/providers.py` | Provider catalogue |
| `sandbox/backend.py` | ABC + dispatch |
| `sandbox/sandbox.py` | Host backend (+ denylist, env scrub, redaction) |
| `sandbox/firecracker.py` | Jailer lifecycle, vsock, sync, reaper |
| `sandbox/net.py` | netns/TAP/veth/nft |
| `sandbox/egress.py` | SNI proxy + DNS stub |
| `sandbox/netd_client.py` | Typed client for the root daemon |
| `sandbox/images.py` | Artifact verification |
| `sandbox/manifest.py` | Sync manifest parsing and diffing |
| `sandbox/guest_agent.py` | Host side of the vsock protocol |
| `sandbox/guest/agent.py` | Guest-side exec server (baked into rootfs) |
| `repo/workspace.py` | Clone / checkout / destroy |
| `repo/changes.py` | Change detection, exclusions, diff shaping |
| `repo/workspace_preflight.py` | Permission preflight |

### `backend/tests/`

41 modules. Coverage map: [Testing](testing.md).

```text
tests/
├── conftest.py                 shared fixtures, collection ignores
├── test_*.py                   unit + integration (674 test functions total)
├── fixtures/mini_repo/         a tiny repo used by e2e and gate tests
└── benchmark/
    ├── README.md
    ├── runner.py               17-scenario deterministic harness
    ├── scenarios.py            fixtures + scripted LLM scripts
    └── results/                baseline.json, baseline.md (committed)
```

## `frontend/`

```text
frontend/
├── Dockerfile              node:20 build → nginx:alpine serve
├── nginx.conf              SPA fallback + /api /webhooks /health proxy
├── index.html
├── package.json            dev/build/test scripts
├── vite.config.ts          port 5173, proxy to localhost:8001, dist output
├── vitest.config.ts        jsdom environment
├── tsconfig.json
└── src/
    ├── main.tsx            mount
    ├── App.tsx             auth gate + shell + nav + task panes (865 lines)
    ├── api.ts              typed fetch client
    ├── types.ts            response contracts
    ├── activity.ts         events → activity feed model (628 lines)
    ├── explorer.ts         tree helpers
    ├── github.ts           GitHub status derivation
    ├── styles.css          the whole visual system
    ├── hooks/useTaskEvents.ts  SSE + poll merge
    ├── components/         see frontend architecture
    └── test/setup.ts       Testing Library setup
```

Test files sit beside their subject (`App.test.tsx`, `activity.test.ts`, `components/*.test.tsx`).

## `infra/`

```text
infra/
├── deploy/
│   ├── deploy.sh           748 lines; the server-side deploy entrypoint
│   ├── drain.py            waits for a running RQ job
│   └── plan.py             restart planner (which units changed)
├── firecracker/
│   ├── build-rootfs.sh     builds base.ext4 (+ .sha256)
│   ├── test-build-rootfs.sh exercises the build on a KVM host
│   ├── provision-host.sh   one-time host bootstrap (idempotent)
│   └── fixhub-netd.py      794 lines; the root privilege boundary
└── systemd/
    ├── fixhub-netd.service
    ├── fixhub-egress.service
    ├── fixhub-api.service.d-10-netd.conf
    ├── fixhub-api.service.d-10-security.conf
    └── install_api_security.py   428 lines; idempotent security installer
```

## `docs/`

```text
docs/
├── README.md               index + learning paths
├── getting-started/        prerequisites, local dev, env, docker
├── architecture/           system, backend, frontend, data, lifecycle, agent, queue
├── core-workflows/         issue→PR, CI→repair, verification, retries
├── integrations/           github app/webhooks, social auth, LLM, redis
├── security/               overview, threat model, authz, sandbox, secrets, network
├── infrastructure/         firecracker x3, deployment, systemd
├── development/            structure, conventions, testing, migrations, contributing
├── reference/              API, env vars, models, states, configuration
├── operations/             monitoring, troubleshooting, backup, scaling, limitations
└── examples/
    └── real-ci-repair-trace.md   a preserved real run
```

## Files that do not exist (and were documented as if they did)

If you are following older notes, these are gone or never existed in this tree:

| Referenced elsewhere | Reality |
| --- | --- |
| `backend/app/verify/gates.py` | No such module. Host-side validation gates were removed. |
| `backend/app/memory/store.py` | Removed by migration `0006_drop_memories`. |
| `frontend/src/components/TraceView.tsx` | Replaced by `ActivityFeed.tsx`. |
| `frontend/src/components/DirTree.tsx` | Replaced by `FileTree.tsx` / `RepoExplorer.tsx`. |
| `frontend/src/components/TerminalPanel.tsx` | Terminal commands are a panel inside `TaskExplorer`; no xterm dependency exists. |
| `backend/app/tasks/queue.py::enqueue_repair` | Exists, but repair rounds are normally enqueued through the CI watcher. |

## Next

- [Coding conventions](coding-conventions.md)
- [Testing](testing.md)
- [Backend architecture](../architecture/backend-architecture.md)
