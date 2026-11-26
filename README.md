# FixHub

**An autonomous coding agent for GitHub issues and broken CI pipelines.**

FixHub receives a GitHub webhook (an opened issue or a failed workflow run), queues a task, and runs a bounded LLM tool loop inside an isolated workspace. The agent reads the repository, edits files, and runs commands. FixHub — not the model — owns Git: it commits, pushes a deterministic per-task branch, opens or updates exactly one pull request, then watches CI and repairs its own failures within a fixed budget.

[![CI](https://github.com/Fazalsh2909/Fixhub/actions/workflows/ci.yml/badge.svg)](https://github.com/Fazalsh2909/Fixhub/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

- Python 3.12 / FastAPI / SQLAlchemy / Alembic / RQ
- React 18 / TypeScript / Vite / Monaco
- PostgreSQL or SQLite, Redis, optional Firecracker microVM sandbox

## Read this first

This repository is a working system, not a demo. The documentation below is generated from the source code in this tree and states plainly what is implemented, what is only covered by mocks, and what is not verified. Start with [docs/README.md](docs/README.md) for the documentation index and guided learning paths.

## How it fits together

```mermaid
flowchart LR
  GH["GitHub<br/>issues / workflow_run"] -->|"POST /webhooks/github<br/>HMAC + delivery dedupe"| API["FastAPI backend<br/>app/main.py"]
  UI["React IDE<br/>frontend/src"] -->|"session cookie<br/>/api/*"| API
  API --> DB[("SQLAlchemy<br/>Postgres / SQLite")]
  API -->|"enqueue"| RQ["Redis + RQ queue"]
  RQ --> W["Worker<br/>app/tasks/worker.py"]
  W --> SVC["Task orchestration<br/>app/tasks/service.py"]
  SVC --> WS["Per-task workspace<br/>clone + branch"]
  WS --> AG["Agent loop<br/>app/agent/loop.py"]
  AG -->|"8 jailed tools"| SB["Sandbox backend<br/>host subprocess | Firecracker microVM"]
  AG --> LLM["OpenAI-compatible<br/>LLM provider"]
  SVC --> PUB["Publisher<br/>commit / push / PR"]
  PUB --> GHP["GitHub App API"]
  SVC --> CW["CI watcher<br/>60 s tick"]
  CW --> GHP
```

## Quick start

### Docker Compose (all services)

```bash
cp backend/.env.example backend/.env
# edit backend/.env: set an LLM key, GITHUB_APP_ID, GITHUB_WEBHOOK_SECRET,
# and GITHUB_APP_PRIVATE_KEY_PATH=./fixhub-app.pem
docker compose up --build
```

| Service | URL |
| --- | --- |
| Frontend IDE | <http://localhost:8080> |
| Backend health | <http://localhost:8001/health> |
| Queue health | <http://localhost:8001/api/queue/health> |

Compose publishes the backend on host port **8001** and maps it to container port 8000 (`docker-compose.yml`); nginx inside the frontend container proxies to `http://backend:8000`.

### Local development (no Docker)

```bash
cd backend
python -m venv .venv
source .venv/bin/activate          # Windows: .\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
cp .env.example .env
python -m uvicorn app.main:app --port 8001
```

```bash
cd frontend
npm install
npm run dev                        # http://localhost:5173
```

The Vite dev server proxies `/api`, `/webhooks` and `/health` to `http://localhost:8001` (`frontend/vite.config.ts`), so run the backend on **8001** when using `npm run dev`.

Full procedures: [prerequisites](docs/getting-started/prerequisites.md), [local development](docs/getting-started/local-development.md), [Docker](docs/getting-started/docker-setup.md), [environment configuration](docs/getting-started/environment-configuration.md).

## What is verified and what is not

- Backend suite: 674 test functions across 41 modules. Re-run in this tree on 2026-11-26: **661 passed, 28 skipped, 13 errors in 307.56 s**. Every error is a fixture in `test_phase4_pg.py`, which needs PostgreSQL via Docker. Details and per-module coverage: [testing](docs/development/testing.md).
- Deterministic benchmark: the committed baseline (`backend/tests/benchmark/results/baseline.json`) records 17/17, but `scenarios.py` now defines 30 scenarios. A re-run on Windows scored 22/30 (73%), with failures clustered in lifecycle and governor probes. The baseline is **not** a reproduction claim — see [testing](docs/development/testing.md).
- Frontend: 113 Vitest tests across 9 files, plus `tsc --noEmit` and `vite build`.
- Known gaps — no live CI repair round has been observed against real GitHub, multi-worker load is untested, and the Firecracker suite only runs on a KVM host. The complete, honest list is in [known limitations](docs/operations/known-limitations.md).

## Repository layout

```text
backend/app/
  main.py              FastAPI app, repository/task routes, startup guards
  config.py            every setting + startup validators
  api/                 auth, social auth, IDE routes, BYOK keys, rate limits
  db/                  SQLAlchemy models, engine, Alembic runner
  github/              App auth, REST client, webhooks, installer, publisher
  tasks/               orchestration, queue, worker, CI watcher, reconciler
  agent/               loop, tools, paths, prompt, context, skills
  llm/                 provider client, credentials, encryption
  sandbox/             backend dispatch, host sandbox, Firecracker, net, egress
  repo/                workspace lifecycle, change inspection, preflight
frontend/src/          React IDE (App, api client, hooks, components)
infra/                 systemd units, deploy scripts, Firecracker host tooling
backend/alembic/       schema migrations (the schema authority)
docs/                  this documentation
```

## Documentation

- [Documentation index](docs/README.md)
- [System overview](docs/architecture/system-overview.md)
- [API reference](docs/reference/api-reference.md)
- [Environment variables](docs/reference/environment-variables.md)
- [Troubleshooting](docs/operations/troubleshooting.md)

## Contributing, security, license

- Contributions: [CONTRIBUTING.md](CONTRIBUTING.md)
- Security policy: [SECURITY.md](SECURITY.md) — report vulnerabilities privately, never in a public issue.
- License: [MIT](LICENSE).
