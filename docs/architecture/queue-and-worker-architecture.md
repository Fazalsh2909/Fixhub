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
_migrate.upgrade_head()
if settings.ENV.strip().lower() != "prod":
    Base.metadata.create_all(bind=engine); ensure_columns()
fc.destroy_orphans()          # Firecracker hosts only, non-fatal
worker = SimpleWorker([q]) if settings.ENV == "dev" else Worker([q])
worker.work()
```

Choices worth knowing:

- **Alembic runs before the worker listens.** A worker never serves against an unmigrated schema.
- **`SimpleWorker` in dev.** It runs jobs in-process, which makes the worker usable on Windows (no `fork`). Production uses the forking `Worker`.
- **Orphan reaping lives here, not in the API.** Only the host that owns a jail directory can decide a microVM is dead. `destroy_orphans()` reconciles a durable owner file (host, worker, pid, heartbeat) with the DB lease and destroys only provably dead owners. A failure is logged and non-fatal, because a broken reaper must not stop the queue.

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
| `queue` | Queue name |
| `count` | Jobs waiting in Redis |
| `workers` | Registered workers |
| `db_queued` | `QUEUED` rows in the database |
| `db_queued_stale` | `QUEUED` rows older than the stale threshold |

`db_queued` differing from `count` is the signal that the reconciler has work to do.

## Scaling

`docker compose up --scale worker=3` is safe because of the claim CAS and deterministic branch names. It is **not load-tested**: no experiment in this repository runs more than one worker under sustained load. Treat multi-worker operation as correct-by-construction, not as proven by measurement. See [Scaling and capacity](../operations/scaling-and-capacity.md).

## Next

- [Task lifecycle](task-lifecycle.md)
- [Retries and recovery](../core-workflows/retries-and-recovery.md)
- [Redis](../integrations/redis.md)
- [Scaling and capacity](../operations/scaling-and-capacity.md)
