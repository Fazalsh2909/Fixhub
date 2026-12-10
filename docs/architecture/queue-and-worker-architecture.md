# Queue and worker architecture

Redis + RQ provides durable job storage. The database provides the actual claim: a worker may only execute a task it won a compare-and-swap on. This split is what makes multiple workers safe.

## Components

| File | Role |
| --- | --- |
| `backend/app/tasks/queue.py` | Enqueue, job ids, concurrency/usage gating, health |
| `backend/app/tasks/worker.py` | RQ entrypoint |
| `backend/app/tasks/reconciler.py` | Re-enqueues orphaned `QUEUED` tasks |
| `backend/app/tasks/service.py` | `claim_task`, `run_task_inline` |

## Enqueue path

```mermaid
flowchart TD
  A["enqueue_for_task(task_id)"] --> B{"_concurrency_blocked?"}
  B -->|"yes"| C["QUEUE_WAITING event<br/>return limited"]
  B -->|"no"| D{"_usage_blocked?"}
  D -->|"yes"| E["USAGE_LIMIT_HIT<br/>return limited"]
  D -->|"no"| F["_enqueue_deduped<br/>job_id_for_task"]
  F --> G{"Redis reachable?"}
  G -->|"yes"| H["{enqueued: true, job_id}"]
  G -->|"no"| I["{enqueued: false, error}"]
```

Every entry point returns a dict and **never raises**. Callers record the failure instead of losing it:

| Key | Meaning |
| --- | --- |
| `enqueued: True` + `job_id` | Job is on the queue |
| `enqueued: False` + `error` | Redis or RQ unavailable |
| `limited: True` + `error` | Concurrency or usage cap reached |

A failed enqueue at task-creation time writes a `QUEUE_FAILED` event and sets `task.error`, so the row is visibly stuck rather than silently `QUEUED`. The 60-second reconciler retries when infrastructure returns.

## Job identity

`job_id_for_task(task_id)` derives a deterministic id from the task. Determinism matters for the reconciler: enqueueing the same task twice cannot create two jobs, so a retry loop cannot amplify work. Terminal jobs are deleted before re-enqueue so RQ's own dedupe does not block a legitimate retry.

Two entrypoints exist:

| Function | Used for |
| --- | --- |
| `run_task_job(task_id)` | Initial run and repair rounds on the same task |
| `run_repair_job(task_id)` | Explicit repair enqueue (CI failure round) |

Both must stay importable by dotted path because RQ stores the path, not the function.

## Worker lifecycle

```python
conn = Redis.from_url(settings.REDIS_URL); conn.ping()
q = Queue(settings.QUEUE_NAME, connection=conn)
verify_queue(conn, q)         # logs queue name, key and Redis target
_migrate.upgrade_head()
if settings.ENV.strip().lower() != "prod":
    Base.metadata.create_all(bind=engine); ensure_columns()
fc.destroy_orphans()          # Firecracker hosts only, non-fatal
_boot_recovery()              # synchronous: orphaned QUEUED rows are enqueued
with Connection(conn):
    q = Queue(settings.QUEUE_NAME)
    worker = SimpleWorker([q]) if settings.ENV == "dev" else Worker([q])
    worker.work()             # RQ's own dequeue/execute loop, unmodified
```

Choices worth knowing:

- **One queue name, resolved once.** The API enqueues with `Queue(settings.QUEUE_NAME)` and the worker consumes with `worker.build_queue()`. Both use the same setting, and `queue.queue_target()` (name, key, Redis target) is what the diagnostic compares against.
- **Alembic runs before the worker listens.** A worker never serves against an unmigrated schema.
- **`SimpleWorker` in dev.** It runs jobs in-process, which makes the worker usable on Windows (no `fork`). Production uses the forking `Worker`.
- **Recovery runs before the loop, not in a thread.** RQ forks a child per job; a thread that holds the logging or DB lock at that moment can deadlock the child. One synchronous pass at boot removes that hazard and enqueues orphaned work before the worker blocks on an empty queue.
- **A non-requested stop exits 1.** RQ's loop logs an unhandled exception, breaks and returns normally. Exiting 0 there leaves the queue dead behind an active unit, so the process exits 1 and the supervisor restarts it (`Restart=always`).
- **Orphan reaping lives here, not in the API.** Only the host that owns a jail directory can decide a microVM is dead. `destroy_orphans()` reconciles a durable owner file (host, worker, pid, heartbeat) with the DB lease and destroys only provably dead owners. A failure is logged and non-fatal, because a broken reaper must not stop the queue.
- **No RQ method is overridden.** The worker class is `rq.Worker` (or `rq.SimpleWorker` in dev). `dequeue_job_and_maintain_ttl`, `execute_job` and `perform_job` are RQ's own, so consumption behaves exactly as the library defines it on the pinned version (`rq==1.16.2`). A previous revision wrapped those methods; it was removed because the wrapper is the only thing that can change how RQ consumes.
- **Readiness reads RQ, it does not instrument it.** The heartbeat thread publishes `worker.get_state()` (`idle`/`busy`) and `worker.get_current_job_id()`. RQ sets `idle` at the start of a real dequeue, so a process that registered but never polled is not reported ready. The thread never calls into the loop.
- **The unit runs only `python -m app.tasks.worker`, once.** The tracked unit is `infra/systemd/fixhub-worker.service`; `infra/systemd/install_worker_unit.py` renders it for the real host (`/home/ubuntu/Fixhub/backend`, `/home/ubuntu/.venvs/fixhub312/bin/python`, `backend/.env`), installs it and verifies the running command line. A scheduler command must not be chained into `ExecStart`: it would never be followed by the worker.

## Claim, lease and fencing

`claim_task` is the only path from `QUEUED` to `RUNNING`.

```mermaid
sequenceDiagram
  participant W as Worker
  participant DB as Database
  participant Q as RQ

  W->>DB: UPDATE tasks SET status=RUNNING, claimed_by, claimed_at, lease_expires_at<br/>WHERE id=? AND status='QUEUED' (CAS)
  alt won
    DB-->>W: 1 row
    W->>W: capacity + usage check
    W->>W: execute
  else lost
    DB-->>W: 0 rows
    W->>Q: return, leave task untouched
  end
```

Lease parameters:

| Setting | Default | Meaning |
| --- | --- | --- |
| `TASK_LEASE_S` | 10800 | Claim lifetime; recovery threshold |
| `LEASE_RENEW_EVERY_S` | 120 | Heartbeat interval |
| `TOOL_CLEANUP_GRACE_S` | 30 | Grace after a long tool before renewing |
| `JOB_TIMEOUT_S` | 9000 | RQ kill (must be below the lease) |

The ladder is validated at startup: `JOB_TIMEOUT_S < TASK_LEASE_S` and `TASK_LEASE_S > LLM_TIMEOUT_S + COMMAND_TIMEOUT_S + LEASE_RENEW_EVERY_S + TOOL_CLEANUP_GRACE_S`. A lease shorter than one slow provider call plus one slow tool would reap a live worker mid-run.

Renewal is an atomic `UPDATE … WHERE status='RUNNING' AND lease_expires_at >= now`. Zero rows means the task was reaped or completed: the worker treats that as `LEASE_LOST`, stops making provider calls and fails the task without side effects. Fences are placed before every LLM request, after every long tool, and three times in the publish path (entry, before push, between push and PR creation).

## Reconciler

`reconciler.requeue_orphaned()` runs every 60 seconds from the API process (and once at startup).

For each `QUEUED` task whose repository is connected:

1. Skip if the repository is unknown or unconnected.
2. Delete any terminal RQ job with the deterministic id.
3. Re-enqueue.
4. Report `{ok, requeued, skipped, failed}`.

It is idempotent by construction: deterministic job ids prevent duplicates, and the claim CAS prevents double execution even if two enqueues slip through.

## Failure handling

| Failure | Handling |
| --- | --- |
| Redis unreachable at enqueue | `enqueued: false`, caller records `QUEUE_FAILED` |
| Redis unreachable mid-run | The job already holds its claim; the run continues, and post-run operations are DB-local |
| Worker SIGTERM | RQ finishes the current job then exits |
| Worker SIGKILL | `RUNNING` row keeps its lease; on expiry the sweep re-queues it and the next claim reuses the same branch |
| Job exception | `job_failed` marks a still-`RUNNING` task `FAILED` with `job_crash` |
| Job timeout | RQ `on_failure` → `FAILED` |
| Hung process beyond `JOB_TIMEOUT_S` | RQ kills it; the lease is left to expire, then the sweep re-queues |

`job_failed` is deliberately conservative: it only moves a task that is *still* `RUNNING`. If the task already reached a terminal status or was re-queued, the handler does nothing, so a late failure cannot overwrite a completed run.

## Health reporting

`queue_health()` powers `GET /api/queue/health` (admin only) and the UI's worker pill:

| Field | Meaning |
| --- | --- |
| `ok` | Redis reachable |
| `queue`, `queue_key` | Queue name and its Redis key (`rq:queue:fixhub`) |
| `count` | Jobs waiting in Redis |
| `workers` | Workers registered in RQ for this queue |
| `workers_ready` | Processes beating for **this** queue, idle or busy |
| `workers_idle`, `workers_busy`, `workers_starting` | State from the heartbeat |
| `workers_other_queue` | Live processes that listen to a different queue |
| `worker_details` | Per-worker `{id, queue, state, current_job, busy_s, last_poll_s}` |
| `db_queued` | `QUEUED` rows in the database |
| `db_queued_stale` | `QUEUED` rows whose current wait is past the grace window |
| `cutoff_at` | Persisted clean-start cutoff |

`db_queued` differing from `count` is the signal that the reconciler has work to do.

Readiness means consumption, not existence. The heartbeat payload carries the
queue name and the state, and the worker only becomes `idle` after a real
dequeue. A process that is registered in RQ but never entered the loop stays
`starting` and is not ready. Readiness is therefore a usable signal:

| Signal | Meaning |
| --- | --- |
| `workers_registered: 0`, `workers_other_queue: 1` | The live process consumes another queue: check `QUEUE_NAME` and `REDIS_URL` |
| `workers_starting: 1` | Registered but not polling: read its log for a bootstrap error |
| `workers_busy: 1`, `workers_idle: 0` | The worker is executing a job; new tasks wait for it |
| `workers_ready: 0`, `count > 0` | A backlog that nobody consumes |

## Clean-start cutoff

A persisted timestamp (`dispatch_cutoff`, Alembic `0015`) excludes old queued
tasks from automatic dispatch while keeping every row and every RQ job. The
worker skips a dequeued pre-cutoff job in milliseconds, so the old backlog
drains and new tasks start. A manual Run resets `queued_at` and is therefore
allowed. See [clean-start cutoff](../operations/clean-start-cutoff.md).

## Scaling

`docker compose up --scale worker=3` is safe because of the claim CAS and deterministic branch names. It is **not load-tested**: no experiment in this repository runs more than one worker under sustained load. Treat multi-worker operation as correct-by-construction, not as proven by measurement. See [Scaling and capacity](../operations/scaling-and-capacity.md).

## Next

- [Task lifecycle](task-lifecycle.md)
- [Retries and recovery](../core-workflows/retries-and-recovery.md)
- [Redis](../integrations/redis.md)
- [Scaling and capacity](../operations/scaling-and-capacity.md)
