# Known limitations

What this implementation does not do, what it does weakly, and what has not been verified. Read this before making claims about the system.

## Not implemented (despite what older notes said)

| Absent | Consequence |
| --- | --- |
| `backend/app/verify/gates.py` — no host-side verification gate engine | Verification is policy inside the agent loop plus a derived checklist in `GET /api/tasks/{id}/verification`. There is no independent gate that can block a publish on test results. |
| `backend/app/memory/store.py` and the `memories` table (dropped in `0006`) | No cross-task learning, no per-repository memory. Skills are static instruction documents. |
| Metrics/APM export | No Prometheus endpoint, no OpenTelemetry. Monitoring is logs, SQL and health endpoints. |
| A terminal emulator (`xterm`) | The terminal is a request/response command runner, not an interactive shell. No PTY, no stdin streaming. |
| Frontend router | Navigation is component state, not URLs. A page refresh returns to the default view. |
| Dark mode | One visual system only. |
| Chat that reaches the model | `POST /api/tasks/{id}/chat` records a `CHAT_MSG` event. It does not steer the running agent; the loop reads only its own conversation. |

## Security limitations

| Limitation | Impact |
| --- | --- |
| `SANDBOX_BACKEND=host` (the development default) runs commands as the API user | **No isolation.** Forbidden in `staging`/`prod` by the startup guard, but it is the default you get in `dev`. Treat any host-backend run as executing untrusted model output on your machine. |
| No exploit test suite for the sandbox | Containment claims rest on design and configuration (jailer, netns, egress allowlist), not on adversarial testing. |
| Firecracker egress filtering is allowlist-by-hostname (SNI) | A permitted host reachable over a different SNI, or a direct-IP connection, is not blocked by name. See [Network isolation](../security/network-isolation.md). |
| `check_run` CI triggering is opt-in and Actions-only by default | Non-Actions checks produce no task. Enabling `check_run` without `CI_ACTIONS_CHECKS_ONLY` widens the trigger surface. |
| Shared installation tokens | A worker mints an installation token scoped to the task's repository, but GitHub installation tokens are repository- or installation-scoped by GitHub's model. A compromised worker process can mint tokens for any repository in that installation. |
| No per-user API keys for FixHub itself | The only credential is the session cookie. Scripted use must reuse a browser session. |
| No audit-log export | `task_events` is the audit trail, accessible through the API only, per task. |
| Login rate limiting is DB-backed per bucket | Distributed brute force across many emails is not globally rate-limited. |
| Admin bootstrap is `ADMIN_EMAILS` at startup | Promotion only; demotion is manual in the database. |
| Credential encryption is symmetric (Fernet) | Anyone with the key and a DB dump reads every stored token. Key custody is the control. |

## Operational limitations

| Limitation | Detail |
| --- | --- |
| Single host assumption | Firecracker and netd run on the same host as the API/worker. There is no scheduler, no node registry, no multi-host placement. |
| No high availability | One API process group, one worker, one Redis, one PostgreSQL. Any of them down stops the corresponding work. |
| Deploy is a restart, not a rolling update | `deploy.sh` drains a job then restarts units. Expect a short window with no worker. |
| No automatic database downgrade | A failed deploy after a migration leaves the new schema in place. |
| Workspace retention on `NEEDS_REVIEW` | Reviewed-but-not-finished tasks keep disks; only cleanup or approval frees them. |
| `task_events` never pruned | Unbounded growth. |
| Background ticks live in the API process | If the API is not running, requeue/CI-watch/stale-sweep do not happen even if workers are healthy. |
| Redis outage leaves tasks `QUEUED` | No inline fallback by design; the reconciler retries later. |
| CI watcher depends on the API being up | `AWAITING_CI` tasks progress only while the tick thread runs. |
| Branch names are deterministic | Collisions are prevented by construction, but a manually recreated branch with the same name can be adopted. |

## Behavioural limits of the agent

| Limit | Value (default) |
| --- | --- |
| Loop iterations | `LLM_MAX_ITERATIONS=100` |
| Per-run wall clock | `LLM_MAX_RUNTIME_S=3600` |
| Cumulative per task | `AGENT_BUDGET_S=7200` |
| CI repair rounds | `MAX_CI_REPAIRS=3` (`ciwatch.py`) |
| Requests per CI task | `LLM_CI_MAX_REQUESTS_PER_TASK=30` |
| Reads per path | `LLM_MAX_READS_PER_PATH=4` |
| Identical reads/commands before suppression | 3 |
| Identical failed edits before suppression | 5 |
| Stall window | 8 steps without new evidence |
| Tool output kept | `TOOL_OUTPUT_MAX_BYTES=20000` |
| Generic tool result in context | `LLM_TOOL_RESULT_MAX_CHARS=3000` |

The agent does one thing per task: turn a described problem into reviewed, verifiable changes. It is not a general coding assistant, does not run long builds (a command is capped at `COMMAND_TIMEOUT_S=180`), and cannot install a toolchain that the image does not contain.

## Frontend limits

| Limit | Detail |
| --- | --- |
| No pagination in the UI | Repositories capped at 200, tasks at 200, directory listings at 1000 entries, file reads at 2000 lines / 200 KB |
| Diffs are text | Rendered hunks, no side-by-side merge editor |
| No inline code editing in the diff | Save happens in the file editor |
| SSE ends after ~60 s | Relies on `EventSource` auto-reconnect |
| No optimistic updates | The UI re-fetches after a mutation |
| Accessibility | Keyboard navigation and focus handling are partial; no formal audit has been performed |

## Unverified

These were **not** executed in the environment where this documentation was written, so they are documented from code rather than from observation:

| Unverified | Why |
| --- | --- |
| PostgreSQL-backed cases | `tests/test_phase4_pg.py` errored at fixture setup in the verification environment (no Docker/PostgreSQL). The other 661 cases passed; see [Testing](../development/testing.md) for the exact run. |
| Firecracker integration tests | Need `/dev/kvm`, the jailer, kernel and rootfs on a Linux host. |
| Live GitHub crash-recovery test | Needs a disposable repository and a PAT; not exercised here. |
| Behaviour of the egress proxy against real packet filtering | Rule shape is asserted in tests; enforcement is only proven on a KVM host. |
| Frontend rendering in a real browser | Components are covered by jsdom tests; no manual visual pass was performed for this documentation. |
| Benchmark reproducibility | The committed baseline (17/17 on 17 scenarios) does not reproduce: `scenarios.py` now defines 30, and a Windows run scored 22/30 with 11 unexpected failures. See [Testing](../development/testing.md). |

## Contradictions in older documentation

Recorded so nobody re-introduces them:

| Old claim | Actual |
| --- | --- |
| Tasks are created `RUNNING` | Created `QUEUED`; a worker claims to `RUNNING` |
| `LLM_MAX_ITERATIONS=40`, `LLM_MAX_RUNTIME_S=900`, `JOB_TIMEOUT_S=1200`, `TASK_LEASE_S=3600`, `AGENT_BUDGET_S=2100`, `FC_VM_MAX_RUNTIME_S=1500` | `100`, `3600`, `9000`, `10800`, `7200`, `7500` |
| Vite proxies to `localhost:8000` | `localhost:8001` |
| `TraceView.tsx`, `DirTree.tsx`, `TerminalPanel.tsx`, xterm | None exist; `ActivityFeed.tsx`, `FileTree.tsx`, `RepoExplorer.tsx`, a command panel |
| `GET /api/github/installations` lists all App installations | Lists only the caller's verified connections |
| "No default route in the task netns" | A transport-only default route exists so the VM can reach the egress proxy |
| Redis failure falls back to inline execution | Removed; a Redis failure leaves the task `QUEUED` and retries later |
| `AUTO_RUN_ON_WEBHOOK` gates execution | Ignored; created tasks always enqueue |
| Benchmark: 17 scenarios, 17/17, average 2.7 s | Baseline file is stale: 30 scenarios exist now; a Windows re-run scored 22/30 at 1.7 s average |

## What would need work before calling this production-ready for a wider audience

Stated as gaps, not as a plan:

1. **Adversarial testing of the sandbox.** The containment design is sound on paper; it has no exploit evidence.
2. **A verification gate independent of the agent.** Today the agent runs its own checks and the platform checks for evidence, not for a policy.
3. **Multi-host execution.** One host means one blast radius and one capacity unit.
4. **Metrics.** Every alert in [Monitoring](monitoring-and-logging.md) must be built from SQL or logs.
5. **Frontend accessibility audit.**
6. **API tokens** for programmatic use.
7. **Retention policy** for `task_events`.

## Next

- [Security overview](../security/security-overview.md)
- [Threat model](../security/threat-model.md)
- [Testing](../development/testing.md)
