# FixHub

**An autonomous GitHub coding agent that turns issues and failing CI runs into reviewed pull requests.**

FixHub takes a software maintenance task from signal to proposed change: it receives a GitHub event, creates an isolated workspace, investigates the repository with an LLM-powered tool loop, edits and tests the code, then uses its own GitHub integration to publish a pull request. After publishing, it watches CI and can make bounded repair attempts on the same task and PR.

**The important architectural decision: the model does not own GitHub write access. FixHub does.** The agent proposes file changes through a restricted tool interface; the application controls the workspace lifecycle, Git operations, branch naming, pull-request creation, task state, and CI follow-up.

> FixHub is an active, self-hosted engineering project. It is deployed in production. This README distinguishes the recorded end-to-end proof, automated test results, benchmark results, and capabilities that still have explicit limitations.

[![CI](https://github.com/Fazalsh2909/Fixhub/actions/workflows/ci.yml/badge.svg)](https://github.com/Fazalsh2909/Fixhub/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Python](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![React](https://img.shields.io/badge/React-18-61DAFB?logo=react&logoColor=black)](https://react.dev/)

---

## Demo

<!--
Add the final public video URL below when the recording is uploaded.
For a GitHub-hosted video, use:
https://github.com/user-attachments/assets/<video-id>
-->

**End-to-end product walkthrough:** video link will be added here.

The recording should show the complete workflow—not just a chat response:

1. A GitHub issue or failing workflow triggers a FixHub task.
2. FixHub checks out the relevant repository revision.
3. The agent inspects files, edits the implementation, and runs relevant commands.
4. FixHub publishes a task-specific branch and pull request.
5. GitHub Actions runs against the proposed change.
6. FixHub observes the result and records the task outcome (and, when needed, performs a bounded repair round).

## Why FixHub?

Most coding-agent demos stop when a model produces a patch. Real engineering work does not.

A useful coding system must also deal with repository access, untrusted code execution, task ownership, process failures, duplicate events, GitHub permissions, pull-request lifecycle, CI feedback, and the possibility that an agent gets stuck.

FixHub is built around those operational concerns:

- **Issue-to-PR workflow:** turn eligible GitHub issues into implementation tasks.
- **CI-failure-to-PR workflow:** use failing workflow context and logs to investigate a broken build and propose a repair.
- **Application-owned Git operations:** the model cannot directly commit, push, or create pull requests.
- **Bounded agent execution:** iteration, time, request, command, output, and repeated-action limits prevent an unbounded tool loop.
- **Isolated execution:** optional Firecracker microVMs run repository commands separately from the API/worker host process.
- **CI feedback loop:** observe checks after publishing and allow up to three configured repair rounds.
- **Task observability:** persisted task events, activity feed, file explorer, editor, and diff view make the work inspectable.
- **Self-hostable architecture:** Docker Compose for development and a systemd-based production deployment path.

## Product workflow

### 1. GitHub event → task

A GitHub App webhook is verified using its HMAC signature. Eligible issue and workflow events are deduplicated and converted into persisted tasks. Repository ownership and installation checks prevent an event from silently granting access to an unconnected repository.

### 2. Task claim → workspace

The API queues work through Redis and RQ. A worker claims the task using database-backed task ownership and leases, then prepares a repository workspace at the appropriate revision. CI-triggered work pins the checkout to the failing commit when it is available.

### 3. Agent loop → code changes

The worker builds a bounded task context and invokes an OpenAI-compatible LLM provider. The model interacts with the repository through a small set of tools:

| Tool | Purpose |
| --- | --- |
| `list_directory` | Inspect repository structure |
| `read_file` | Read a bounded file range |
| `search_code` | Search repository content |
| `write_file` | Create or replace a file |
| `edit_file` | Apply a targeted text edit |
| `run_command` | Run a bounded command in the workspace |
| `git_status` | Inspect changed files |
| `git_diff` | Inspect the proposed patch |

Tool output is bounded and registered secrets are redacted. Path and sensitive-file checks apply to file-oriented tools. The command tool is intentionally powerful inside the execution environment; isolation is therefore a separate security boundary, not something inferred from prompt instructions.

### 4. FixHub verifies the workspace and publishes

The application reconciles guest changes back to the host when Firecracker is enabled, checks the resulting workspace state, and owns the GitHub write path. It creates or reuses a deterministic task branch, commits and pushes the change, and opens or updates the task's pull request. The model does not receive the GitHub App private key or installation token.

### 5. CI watch → bounded repair

After publishing, the task enters CI observation. Successful checks complete the task. A failed check can trigger a bounded repair attempt on the same task branch and pull request. The default maximum is three repair rounds; the system does not claim that every failure is automatically repairable.

## Architecture

```mermaid
flowchart TD
    GH[GitHub App webhooks] --> API[FastAPI API]
    UI[React IDE] --> API
    API --> DB[(PostgreSQL / SQLite)]
    API --> Q[Redis + RQ]
    Q --> W[Worker / task orchestration]
    W --> WS[Per-task repository workspace]
    WS --> AG[Bounded agent loop]
    AG <--> LLM[OpenAI-compatible LLM]
    AG --> TOOLS[Restricted repository tools]
    TOOLS --> SB[Sandbox backend]
    SB --> FC[Firecracker microVM - optional]
    W --> PUB[FixHub-owned Git publisher]
    PUB --> GHAPI[GitHub App API]
    W --> CI[CI watcher and repair scheduler]
    CI --> GHAPI
    API --> EVENTS[(Persisted task events)]
    EVENTS --> UI
```

### Main components

| Component | Responsibility |
| --- | --- |
| **FastAPI API** | Authentication, GitHub webhooks, repository/task APIs, IDE endpoints, startup validation |
| **RQ worker** | Claims tasks, coordinates execution, publishes changes, performs cleanup |
| **Task service** | Task lifecycle, workspace preparation, agent orchestration, publishing and recovery |
| **Agent loop** | LLM requests, tool dispatch, budgets, loop governors and task progress |
| **Sandbox layer** | Common execution interface with host and Firecracker backends |
| **`fixhub-netd`** | Narrow privileged host-operation service for Firecracker networking and jail operations |
| **GitHub integration** | App authentication, installation verification, cloning, branch and pull-request operations |
| **CI watcher** | Observes checks and schedules bounded repair rounds |
| **React IDE** | Task activity, repository browsing, file editing and diff inspection |

### Technology

| Area | Stack |
| --- | --- |
| Backend | Python 3.12, FastAPI, SQLAlchemy 2, Alembic |
| Job processing | Redis, RQ |
| Persistence | PostgreSQL in production; SQLite supported for development/tests |
| Frontend | React 18, TypeScript, Vite, Monaco |
| Agent | OpenAI-compatible chat-completions provider interface and tool calling |
| Isolation | Firecracker microVM, KVM, jailer, network namespaces, nftables and dedicated egress services |
| Deployment | Docker Compose for development; systemd and nginx deployment path |

## Engineering highlights

### The model is not the authority

The LLM can request file operations and commands through the tool interface. It does not receive the GitHub App private key, session secrets, database credentials, or installation token. Git commit, push, and pull-request operations are performed by application code.

This separation makes the control plane responsible for permissions and publishing rather than trusting model-generated shell commands to perform privileged GitHub actions.

### Bounded agent execution

The loop has explicit controls for:

- Maximum iterations and wall-clock runtime.
- Per-command and provider-request timeouts.
- Task-wide request/token budgets.
- Tool-output size and conversation-history bounds.
- Repeated read/command suppression and failed-edit suppression.
- Per-path read budgets and stall detection.
- Cancellation and task-lease checks.

A stalled or budget-exhausted run is not silently reported as a successful completion.

### Isolation and privileged operations

The Firecracker backend is designed to run repository commands in a per-task microVM. The guest receives a working-tree snapshot rather than FixHub's Git credentials or application secrets. Guest changes are transferred back through a manifest-based synchronization path with file-size/count limits and digest verification.

The API and worker are intended to remain unprivileged. Operations that require host privileges are delegated to a separately managed root service through a typed Unix-socket protocol with peer authentication. This narrows the privileged interface; it does not eliminate the need for host hardening or adversarial security testing.

### Reliability and recovery

- Webhook signature verification and delivery deduplication.
- Task claims, leases and fencing checks around execution and publication.
- Redis/RQ queueing with reconciliation paths for queued work.
- Deterministic task branch naming and existing-PR lookup.
- Bounded CI repair rounds and explicit terminal states.
- Fail-closed startup checks for production configuration and sandbox selection.

### Inspectable execution

Task events are persisted and surfaced in the UI. The system records operational events and tool activity; it does not store model chain-of-thought. Developers can inspect what the agent read, changed, ran, and submitted.

## Benchmarks and verification

FixHub includes multiple kinds of evidence. They measure different things and should not be conflated.

### Recorded real GitHub end-to-end repair

The repository includes a preserved operational trace from a real GitHub Actions failure in [nexus-mcp-intelligence](https://github.com/Fazalsh2909/nexus-mcp-intelligence).

| Stage | Recorded result |
| --- | --- |
| Trigger | Failed GitHub Actions backend job |
| Diagnosis | Agent located a pagination bug in `apps/api/app/core/pagination.py` |
| Change | Replaced floor-based page calculation with ceiling division |
| Validation | Targeted pytest and repository checks passed |
| Pull request | [PR #11](https://github.com/Fazalsh2909/nexus-mcp-intelligence/pull/11) |
| CI result | GitHub Actions checks passed |
| Final task state | `COMPLETED` |
| Repair rounds | 0 — the first proposed fix passed |
| Agent activity | 12 tool calls; 31 recorded task events |
| Wall-clock duration | Approximately 20 minutes, dominated by provider latency |

This is a concrete end-to-end proof that the deployed workflow has completed a real CI-triggered repair and produced a PR that passed CI. It is one recorded run, not a statistical claim about universal repair success. See the full [event trace](docs/examples/real-ci-repair-trace.md).

### Deterministic benchmark

The benchmark in `backend/tests/benchmark/` runs scripted model responses through the real task context, agent loop, tools, sandbox, workspace, and lifecycle. It is useful for regression testing orchestration and tool behaviour. It does **not** measure live model reasoning quality.

| Run | Scenario set | Result | Interpretation |
| --- | ---: | ---: | --- |
| Committed historical baseline | 17 | 17/17; 11/11 bug-fix, 3/3 safe-failure, 3/3 reliability probes | Older Linux baseline; not comparable to the expanded suite |
| Windows developer run (2026-11-26) | 30 | 22/30 (73%); 8/11 bug-fix, 3/3 safe-failure, 8/16 reliability probes | Expanded suite; 11 unexpected failures, concentrated in lifecycle/platform-sensitive and governor probes |

**Do not read 17/17 as the current 30-scenario score.** The baseline predates the expanded scenario set and does not reproduce as a like-for-like run. The Windows result is the more recent documented run, but it used the host sandbox backend and is not a production Firecracker benchmark.

### Automated test coverage

The documentation records the following test inventory and runs:

| Suite | Recorded evidence |
| --- | --- |
| Backend | 674 test functions / 702 parametrized cases across 41 modules |
| Backend run (2026-11-26) | 661 passed, 28 skipped, 13 PostgreSQL fixture errors because PostgreSQL/Docker was unavailable in that environment; no test assertion failures reported |
| Frontend | 113 Vitest tests across 9 files passed |
| Frontend build | TypeScript check and Vite production build |
| CI workflow | Backend suite excluding the opt-in Firecracker integration module, sandbox-backend tests, and frontend build |

Run the suites yourself using the commands in [Testing](docs/development/testing.md). The CI workflow currently runs the frontend build, not the Vitest suite.

### What the evidence does not establish

- The deterministic benchmark is not a live-model benchmark.
- The recorded live trace is one successful real GitHub repair, not a broad success-rate estimate.
- Multi-worker production load and high availability are not established by the current test evidence.
- Firecracker integration tests require a Linux KVM host and are not part of the standard public CI run.
- The repository does not include a sandbox exploit suite; kernel-escape resistance is not claimed.
- The documented Windows benchmark used the host backend, not Firecracker.

For full detail, see [testing](docs/development/testing.md), [known limitations](docs/operations/known-limitations.md), and the [threat model](docs/security/threat-model.md).

## Security model

FixHub handles untrusted repository contents and model-generated commands, so its trust boundaries are explicit.

- **Browser → API:** opaque session cookies, server-side authorization, and same-origin checks for state-changing requests.
- **API/worker → privileged host operations:** unprivileged service processes delegate a narrow set of operations to the root-owned networking daemon.
- **Host → guest:** Firecracker isolates repository command execution; credentials and application secrets are kept outside the guest.
- **Worker → GitHub:** application-owned GitHub App operations handle clone/publish permissions; tokens are redacted from tool output.

Security is a work in progress, not a blanket guarantee. In particular, Firecracker uses a shared host kernel, the egress policy has documented limitations, and no exploit test suite currently proves resistance to a guest escape. Review [SECURITY.md](SECURITY.md) before deploying or reporting a vulnerability.

## Getting started

### Requirements

- Git
- Docker Engine and Docker Compose plugin (recommended)
- A GitHub App with the permissions described in the [GitHub App setup guide](docs/integrations/github-app.md)
- An LLM provider API key compatible with the configured provider interface
- For native Firecracker execution: a supported Linux host with KVM, Firecracker/jailer, kernel and root filesystem image

### Run with Docker Compose

```bash
git clone https://github.com/Fazalsh2909/Fixhub.git
cd Fixhub

cp backend/.env.example backend/.env
# Configure the GitHub App, webhook secret, LLM provider and required settings.
# Keep private keys and secrets out of Git.
docker compose up --build
```

The Compose setup exposes the frontend at [http://localhost:8080](http://localhost:8080) and the backend health endpoint at [http://localhost:8001/health](http://localhost:8001/health).

The exact environment variables, GitHub App permissions, callback/webhook configuration and production settings are documented in:

- [Prerequisites](docs/getting-started/prerequisites.md)
- [Docker setup](docs/getting-started/docker-setup.md)
- [Environment configuration](docs/getting-started/environment-configuration.md)
- [GitHub App integration](docs/integrations/github-app.md)
- [Production deployment](docs/infrastructure/production-deployment.md)

### Local development

For backend and frontend development without Compose, follow [Local development](docs/getting-started/local-development.md). It covers the API, worker, Redis, frontend and environment setup. Use the Windows PowerShell commands in that guide when developing on Windows.

## Repository structure

```text
Fixhub/
├── backend/
│   ├── app/
│   │   ├── api/          # HTTP API, auth, IDE and account endpoints
│   │   ├── agent/        # Prompt, context, loop, tools and skills
│   │   ├── db/           # SQLAlchemy models and persistence
│   │   ├── github/       # GitHub App, webhooks, clone and publisher
│   │   ├── llm/          # Provider client, credentials and redaction
│   │   ├── repo/         # Workspace and repository operations
│   │   ├── sandbox/      # Host and Firecracker execution backends
│   │   └── tasks/        # Queue, worker, lifecycle, CI watcher
│   ├── alembic/          # Database migrations
│   └── tests/            # Backend tests and deterministic benchmark
├── frontend/
│   └── src/              # React application and IDE components
├── infra/                # Firecracker host services and deployment units
├── docs/                 # Architecture, security, operations and guides
├── docker-compose.yml
├── CONTRIBUTING.md
├── SECURITY.md
└── LICENSE
```

## Documentation

The documentation is maintained alongside the implementation and includes source-oriented architecture and operational detail.

- [Documentation index](docs/README.md)
- [System overview](docs/architecture/system-overview.md)
- [Task lifecycle](docs/architecture/task-lifecycle.md)
- [Agent architecture and tool contracts](docs/architecture/agent-architecture.md)
- [Issue-to-PR workflow](docs/core-workflows/github-issue-to-pull-request.md)
- [CI failure-to-repair workflow](docs/core-workflows/ci-failure-to-repair.md)
- [Security overview](docs/security/security-overview.md)
- [Threat model](docs/security/threat-model.md)
- [Testing and benchmarks](docs/development/testing.md)
- [Known limitations](docs/operations/known-limitations.md)
- [Troubleshooting](docs/operations/troubleshooting.md)

## Contributing

Contributions are welcome. Before opening a pull request:

1. Read [CONTRIBUTING.md](CONTRIBUTING.md).
2. Run the relevant backend tests and frontend checks.
3. Add or update tests for behavioural changes.
4. Update documentation when changing public behaviour, configuration, security boundaries, or operational procedures.
5. Never include credentials, tokens, private keys, production data, or unredacted logs.

Please keep changes focused and explain the behaviour being changed, the tests run, and any known limitations.

## Security

**Do not report vulnerabilities in public issues.** Follow the private reporting instructions in [SECURITY.md](SECURITY.md).

## License

FixHub is released under the [MIT License](LICENSE).
