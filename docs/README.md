# FixHub documentation

This documentation describes the implementation in this repository, derived from the source code rather than from earlier prose. Where behaviour could not be established from code or from a reproducible run, it is marked **unverified** instead of guessed.

Start here, then follow the path that matches your role.

## Learning paths

| You are | Read in this order |
| --- | --- |
| A new developer | [Prerequisites](getting-started/prerequisites.md) → [Local development](getting-started/local-development.md) → [System overview](architecture/system-overview.md) → [Repository structure](development/repository-structure.md) → [Testing](development/testing.md) |
| A backend engineer | [System overview](architecture/system-overview.md) → [Backend architecture](architecture/backend-architecture.md) → [Task lifecycle](architecture/task-lifecycle.md) → [Agent architecture](architecture/agent-architecture.md) → [Queue and worker](architecture/queue-and-worker-architecture.md) |
| A frontend engineer | [Frontend architecture](architecture/frontend-architecture.md) → [API reference](reference/api-reference.md) → [Local development](getting-started/local-development.md) |
| A DevOps engineer | [Docker setup](getting-started/docker-setup.md) → [Production deployment](infrastructure/production-deployment.md) → [systemd services](infrastructure/systemd-services.md) → [Monitoring and logging](operations/monitoring-and-logging.md) → [Scaling and capacity](operations/scaling-and-capacity.md) |
| A security engineer | [Security overview](security/security-overview.md) → [Threat model](security/threat-model.md) → [Authentication and authorization](security/authentication-and-authorization.md) → [Sandbox security](security/sandbox-security.md) → [Network isolation](security/network-isolation.md) → [Secrets and token handling](security/secrets-and-token-handling.md) |
| Reviewing the engineering decisions | [System overview](architecture/system-overview.md) → [Task lifecycle](architecture/task-lifecycle.md) → [Verification and publishing](core-workflows/verification-and-publishing.md) → [Retries and recovery](core-workflows/retries-and-recovery.md) → [Known limitations](operations/known-limitations.md) → [Testing](development/testing.md) |

## All documents

### Getting started

- [Prerequisites](getting-started/prerequisites.md) — host, toolchain and external service requirements
- [Local development](getting-started/local-development.md) — run backend, worker and frontend from source
- [Environment configuration](getting-started/environment-configuration.md) — how settings load, validate and fail closed
- [Docker setup](getting-started/docker-setup.md) — Compose topology, volumes and ports

### Architecture

- [System overview](architecture/system-overview.md) — services, trust boundaries, request flow
- [Backend architecture](architecture/backend-architecture.md) — module map, routers, startup guards
- [Frontend architecture](architecture/frontend-architecture.md) — app shell, components, event pipeline
- [Database and persistence](architecture/database-and-persistence.md) — tables, indexes, migration policy
- [Task lifecycle](architecture/task-lifecycle.md) — every state and transition
- [Agent architecture](architecture/agent-architecture.md) — loop, tools, budgets, progress reporting
- [Queue and worker architecture](architecture/queue-and-worker-architecture.md) — RQ, claims, leases, reconcilers

### Core workflows

- [GitHub issue to pull request](core-workflows/github-issue-to-pull-request.md) — end-to-end trace with file references
- [CI failure to repair](core-workflows/ci-failure-to-repair.md) — failing run to green checks
- [Verification and publishing](core-workflows/verification-and-publishing.md) — approval, branch rules, PR ownership
- [Retries and recovery](core-workflows/retries-and-recovery.md) — leases, fencing, reconcilers, crash handling

### Integrations

- [GitHub App](integrations/github-app.md) — permissions, installation, ownership verification
- [GitHub webhooks](integrations/github-webhooks.md) — signature, dedupe, trigger policy
- [Social authentication](integrations/social-authentication.md) — Google OIDC and GitHub login
- [LLM providers](integrations/llm-providers.md) — provider switch, BYOK, retries
- [Redis](integrations/redis.md) — queue topology and failure behaviour

### Security

- [Security overview](security/security-overview.md) — controls that exist today
- [Threat model](security/threat-model.md) — assets, adversaries, mitigations
- [Authentication and authorization](security/authentication-and-authorization.md) — sessions, CSRF, ownership
- [Sandbox security](security/sandbox-security.md) — what the guest can and cannot reach
- [Secrets and token handling](security/secrets-and-token-handling.md) — encryption, redaction, rotation
- [Network isolation](security/network-isolation.md) — egress policy and enforcement points

### Infrastructure

- [Firecracker architecture](infrastructure/firecracker-architecture.md) — VM lifecycle and jail layout
- [Firecracker host setup](infrastructure/firecracker-host-setup.md) — host prerequisites and verification
- [Firecracker networking](infrastructure/firecracker-networking.md) — netns, TAP, veth, nft, proxy
- [Production deployment](infrastructure/production-deployment.md) — deploy pipeline and runbook
- [systemd services](infrastructure/systemd-services.md) — units, drop-ins, security configuration

### Development

- [Repository structure](development/repository-structure.md) — file-by-file map
- [Coding conventions](development/coding-conventions.md) — patterns the codebase enforces
- [Testing](development/testing.md) — suites, counts, how to run, what is mocked
- [Migrations](development/migrations.md) — Alembic workflow and policy
- [Contributing](development/contributing.md) — workflow, review expectations

### Reference

- [API reference](reference/api-reference.md) — every route with auth, body, response, errors
- [Environment variables](reference/environment-variables.md) — every setting with defaults
- [Database models](reference/database-models.md) — tables, columns, indexes
- [Task states](reference/task-states.md) — statuses, transitions and event vocabulary
- [Configuration reference](reference/configuration-reference.md) — validators, timeouts, limits

### Operations

- [Monitoring and logging](operations/monitoring-and-logging.md) — health, readiness, logs, signals
- [Troubleshooting](operations/troubleshooting.md) — symptom → cause → fix
- [Backup and recovery](operations/backup-and-recovery.md) — data, workspaces, disaster paths
- [Scaling and capacity](operations/scaling-and-capacity.md) — concurrency, workers, resource math
- [Batched execution](operations/batched-execution.md) — the off-by-default `execute_code` tool, its bounds and how to enable it
- [Known limitations](operations/known-limitations.md) — gaps, unverified behaviour, residual risk

## Archived material

Historical phase reports (`FINAL_ENGINEERING_REPORT.md`, `FINAL_HARDENING_REPORT.md`) and the live-run trace have been folded into the documents above. The trace is preserved verbatim at [examples/real-ci-repair-trace.md](examples/real-ci-repair-trace.md).
