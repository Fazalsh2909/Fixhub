# Redis

Redis holds the RQ queue. It is not a cache in FixHub: nothing is stored in Redis that is not reconstructible from the database.

## Configuration

| Setting | Local default | Docker |
| --- | --- | --- |
| `REDIS_URL` | `redis://localhost:6379/0` | `redis://redis:6379/0` |
| `QUEUE_NAME` | `fixhub` | `fixhub` |

Compose runs `redis:7-alpine` with `--appendonly yes` and a `redisdata` volume. AOF persistence means queued jobs survive a Redis restart, though in-flight jobs do not.

## What lives in Redis

| Key type | Contents |
| --- | --- |
| Queue list | Job ids for `QUEUE_NAME` |
| Job hash | Function path (`app.tasks.queue.run_task_job`), args, status, result |
| Worker registry | Heartbeats of connected workers |
| Failed registry | Jobs that raised, kept for inspection |

The **database** owns task state. Redis owns "there is a job waiting". Losing Redis loses pending jobs, not tasks: `queued` rows are re-enqueued by the reconciler.

## Failure behaviour

```mermaid
flowchart TD
  A["task created / re-run"] --> B["enqueue_for_task"]
  B --> C{"Redis ping ok?"}
  C -->|"yes"| D["job on queue"]
  C -->|"no"| E["{enqueued: false, error}<br/>task stays QUEUED"]
  E --> F["QUEUE_FAILED event + task.error"]
  F --> G["reconciler retries every 60 s"]
  G --> C
```

Key properties:

- `enqueue_for_task` never raises; callers record the failure.
- `GET /api/queue/health` reports `ok: false` with an error string, and the UI shows the queue as offline.
- There is **no silent inline fallback** in production. An earlier design fell back to running the task inside the API request; that is gone. Inline execution exists only as the explicit `?sync=true` development path.
- A worker that cannot reach Redis at startup exits (`conn.ping()` raises). That is intentional: a worker that cannot consume is not useful.

## Operational commands

```bash
redis-cli -u "$REDIS_URL" ping
redis-cli -u "$REDIS_URL" llen rq:queue:fixhub
redis-cli -u "$REDIS_URL" keys 'rq:worker:*'
redis-cli -u "$REDIS_URL" lrange rq:failed:fixhub 0 10
```

In Docker:

```bash
docker compose exec redis redis-cli llen rq:queue:fixhub
```

## Relationship to database state

| Redis | Database | Meaning |
| --- | --- | --- |
| job waiting | `QUEUED` | Normal |
| no job | `QUEUED` | Orphan — reconciler will enqueue |
| job running | `RUNNING` | Normal |
| no job | `RUNNING` | Worker died; lease expiry re-queues |
| job failed | `FAILED`/`NEEDS_REVIEW` | `job_failed` reconciled the row |

`db_queued` vs `count` in `/api/queue/health` exposes the first mismatch directly.

## Known limitations

- **No cluster or sentinel support.** A single `REDIS_URL`; no failover logic in the code.
- **No AOF tuning documented for production.** The default `appendonly yes` is what Compose uses.
- **No job cancellation in Redis.** FixHub cancels through the database flag, not by removing the job, because the job may already be running.
- **Multi-worker load is untested.** See [Scaling and capacity](../operations/scaling-and-capacity.md).

## Next

- [Queue and worker architecture](../architecture/queue-and-worker-architecture.md)
- [Retries and recovery](../core-workflows/retries-and-recovery.md)
- [Troubleshooting](../operations/troubleshooting.md)
