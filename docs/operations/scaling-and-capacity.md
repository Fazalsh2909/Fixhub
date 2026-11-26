# Scaling and capacity

Where the bottlenecks are, which knob moves them, and what has actually been measured (very little — the honest answer is stated per item).

## Concurrency is bounded on purpose

A task consumes a **concurrency slot** only in `RUNNING` and `AWAITING_CI`. `NEEDS_REVIEW` holds no slot, so a queue of human reviews does not block new work.

| Knob | Default | Scopes |
| --- | --- | --- |
| `MAX_RUNNING_TASKS_GLOBAL` | 100 | All tasks |
| `MAX_RUNNING_PER_USER` | 100 | One owner |
| `MAX_RUNNING_PER_REPO` | 100 | One repository |

`0` means unlimited and is **forbidden** in `staging`/`prod` — an unbounded queue is how a single user saturates a host.

Note the defaults: they are effectively "unbounded enough". Set them to what your host can actually sustain.

## Where the work happens

| Stage | Dominant resource | Scales by |
| --- | --- | --- |
| Agent reasoning | LLM provider latency and quota | more workers, more provider capacity |
| MicroVM | vCPU and RAM on one host | more hosts, smaller `FC_GUEST_VCPU`/`FC_GUEST_MEM_MIB` |
| Repository clone | network and disk | shallow clones already; more disk |
| Sync (guest↔host) | CPU and disk | fewer/larger edits, higher `FC_SYNC_*` caps |
| API | connections and Python CPU | more uvicorn workers (behind one nginx) |
| PostgreSQL | connections and IOPS | pool sizing, indexes |
| Redis | negligible at this scale | — |

A single task is serial: one agent turn at a time. Throughput comes from running more tasks in parallel, not from making one task faster.

## Worker sizing

```bash
# one worker, default concurrency
rq worker fixhub

# several jobs per worker process (each job forks an agent run)
rq worker fixhub --burst            # drain then exit; useful in CI
```

Practical rule: **one concurrent job per MicroVM you can host**. Each job may hold a VM with `FC_GUEST_VCPU` (2) and `FC_GUEST_MEM_MIB` (1024) for the duration of the run.

For a 16 vCPU / 32 GiB host: 4–6 concurrent MicroVMs plus API/worker overhead is a reasonable starting point, not a measured optimum.

Every additional worker process also needs its own DB connections: `(DB_POOL_SIZE + DB_MAX_OVERFLOW)` per process. Four workers with the defaults is 80 connections before the API. Budget `max_connections` accordingly.

## Database

| Knob | Default | Notes |
| --- | --- | --- |
| `DB_POOL_SIZE` | 10 | Per process |
| `DB_MAX_OVERFLOW` | 10 | Burst |
| `DB_POOL_TIMEOUT` | 30 | Seconds |
| `DB_POOL_RECYCLE` | 1800 | Avoids stale connections behind a proxy |
| `POSTGRES_STATEMENT_TIMEOUT_MS` | 30000 | Caps a runaway query |

The hot tables are `tasks` (status scans), `task_events` (append + cursor reads) and `webhook_deliveries` (dedupe lookups). All the query patterns used are indexed; see [Database models](../reference/database-models.md).

`task_events` grows without bound. At ~50 events per task it is small for a long time, but it is the first table to consider partitioning if you run tens of thousands of tasks.

## Disk

| Consumer | Growth |
| --- | --- |
| Workspaces | `WORKSPACE_KEEP=1` grows without bound; default removes them at terminal states |
| Firecracker overlays | `FC_OVERLAY_MB` per VM, freed on teardown |
| PostgreSQL | Only `task_events` is unbounded |
| Journald | Host-configured |

With the defaults, workspaces are removed on `COMPLETED`/`FAILED`/`CANCELLED`. `NEEDS_REVIEW` keeps them **until approved or cleaned up** — that is the main disk risk in normal operation. Use `POST /api/tasks/{id}/cleanup` or the bulk cleanup route if review queues grow.

## Firecracker density

Per VM with defaults: 2 vCPU, 1024 MiB, 256 pids, 5 GiB overlay. Limits are enforced in `netd_client` bounds (vcpu 1–16, mem 128–16384 MiB, pids 16–4096).

Memory is the practical ceiling: each VM's memory is reserved, not swapped. Do not overcommit.

Network: each task gets a `/30` from `10.201.0.0/16` and a `/31` veth from `10.202.0.0/16`. Both ranges allow thousands of concurrent tasks; the pool is not the limit.

## LLM capacity

Two ceilings exist in configuration:

| Cap | Default | Effect |
| --- | --- | --- |
| `MAX_LLM_REQUESTS_PER_TASK` | 1000 | Hard stop per task |
| `LLM_CI_MAX_REQUESTS_PER_TASK` | 30 | CI repair tasks |
| `MAX_TASKS_PER_USER_PER_DAY` | 10000 | Per-user daily |
| Rate limits | provider-side | 429s, retried with backoff |

Provider rate limits, not FixHub's caps, are the real constraint on a free or low tier. When the provider throttles, tasks take longer and the lease must still cover the run — that is why the ladder is validated.

## API instances

The API is stateless apart from the session cookie and three background threads. Running more than one instance means **each instance starts its own reconciler, CI watcher and stale sweeper**. Those operations are idempotent and claim-guarded, so duplicates are safe but wasteful; if you scale the API horizontally, expect redundant ticks and rely on the CAS guards.

Scaling the API is rarely the answer. Agent work happens in the worker.

## What has been measured

| Claim | Evidence |
| --- | --- |
| 30 benchmark scenarios, 1.7 s average (2.7 s in the older committed baseline) | Scripted model, harness only; see [Testing](../development/testing.md) |
| 113 frontend tests pass | Local Vitest run |
| A live scenario took ~20 minutes | Recorded observation with a real provider |

**Not measured:** concurrent task throughput, VMs per host, per-task memory, API requests/second, database write rate under load. There is no load test in this repository. Any capacity number you need should be produced by a test on your own hardware.

## Scaling checklist

- [ ] Set `MAX_RUNNING_*` to a number your host can sustain.
- [ ] Size `DB_POOL_SIZE`/`DB_MAX_OVERFLOW` against PostgreSQL `max_connections`.
- [ ] Ensure each concurrent job has a MicroVM's worth of CPU and RAM.
- [ ] Keep `WORKSPACE_KEEP=0`; clean up `NEEDS_REVIEW` workspaces.
- [ ] Watch `db_queued_stale` and `workers`.
- [ ] Verify the lease still exceeds the slowest run (`TASK_LEASE_S`, `JOB_TIMEOUT_S`) before raising `LLM_MAX_RUNTIME_S`.
- [ ] Do not raise sync caps to "make it work" — a sync that exceeds its caps fails closed for a reason.

## Next

- [Queue and worker architecture](../architecture/queue-and-worker-architecture.md)
- [Known limitations](known-limitations.md)
- [Monitoring and logging](monitoring-and-logging.md)
