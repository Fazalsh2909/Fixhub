# Monitoring and logging

What to watch, where the information lives, and which signals actually indicate a problem.

## Health endpoints

### `GET /health`

Liveness. Returns `{"status": "ok", "env": "<env>"}`. No dependency checks — it answers as long as the process is alive.

Use it for: process supervision, container health checks, "is the socket open".

### `GET /readiness`

```json
{"ready": true, "postgres": true, "redis": true, "sandbox_backend": "firecracker", "sandbox_ready": true}
```

`200` when `ready`; `503` otherwise. Open (no auth) but returns booleans only.

| Field | False means |
| --- | --- |
| `postgres` | `SELECT 1` failed — every request will fail |
| `redis` | No queue; tasks queue in the database but do not run |
| `sandbox_ready` | Backend unusable (missing binaries/images/KVM, bad workspace root) |

Do not point a load balancer at `/readiness` if a Redis outage should not remove the API from service. The API still serves reads and writes without Redis.

### `GET /api/queue/health` (admin)

```json
{"ok": true, "queue": "fixhub", "count": 0, "workers": 1, "db_queued": 0, "db_queued_stale": 0}
```

| Field | Interpretation |
| --- | --- |
| `count` | Jobs waiting in Redis |
| `workers` | Workers currently registered |
| `db_queued` | Tasks in `QUEUED` |
| `db_queued_stale` | `QUEUED` with no recent `queue_job_id` activity |

`workers: 0` with `count > 0` is the highest-severity queue signal: nothing will drain.

## Queue and status queries

```bash
# queue depth and workers
redis-cli -u "$REDIS_URL" llen rq:queue:fixhub
rq info --url "$REDIS_URL"

# task distribution
psql "$DATABASE_URL" -c \
  "select status, count(*) from tasks group by status order by 2 desc;"

# stuck tasks: RUNNING long past the lease
psql "$DATABASE_URL" -c \
  "select id, status, claimed_by, lease_expires_at, updated_at
     from tasks where status in ('RUNNING','AWAITING_CI')
       and updated_at < now() - interval '3 hours';"

# tasks that never got a job id
psql "$DATABASE_URL" -c \
  "select id, status, queue_job_id, created_at from tasks
    where status='QUEUED' and queue_job_id='' order by id desc limit 20;"
```

## Log sources

| Source | Where | Content |
| --- | --- | --- |
| API | `journalctl -u fixhub-api -f` (prod) or the uvicorn terminal (dev) | Request errors, startup guards, guard decisions |
| Worker | `journalctl -u fixhub-worker -f` / `rq worker` output | Per-task progress, tracebacks |
| Egress proxy | `journalctl -u fixhub-egress -f` | Allowed and denied outbound connections |
| netd | `journalctl -u fixhub-netd -f` | Provision/teardown, peer-auth rejections |
| Task events | `task_events` table and the UI | The authoritative per-task trace |

The task event log is normally more useful than worker stdout, because it survives log rotation and is per-task. Worker stdout is where tracebacks land.

### What is not logged, by design

Tokens, cookies, passwords, encrypted secrets, private keys, full clone URLs with credentials. If you need to debug an authentication failure, log the *reason*, never the value. `sandbox.redact()` scrubs tool output before it is stored.

## The signals that matter

| Signal | Threshold worth acting on | Meaning |
| --- | --- | --- |
| `NEEDS_REVIEW` rate | Rising | Publishing or verification is failing more often |
| `BLOCKED` tasks | Any sustained rise | A capability is missing (key, authorization, sandbox) |
| `FAILED` with `lease_lost` | Any | Workers are slower than the lease, or the DB is slow |
| `AWAITING_CI` older than 30 min | Any | The CI watcher is not running or cannot observe checks |
| `db_queued_stale > 0` | Any | Tasks are queued but not in Redis |
| Webhook `failed` rows | Any | Signature or processing errors from GitHub |
| Egress denials | Steady stream | The allowlist is missing a host the agent needs |

### CI watcher health

`AWAITING_CI` tasks with `ci_unobservable_ticks` climbing means checks cannot be read. After `CI_UNOBSERVABLE_MAX_TICKS` (default 30) the task becomes `FAILED` with an `CI_UNOBSERVABLE` event — that is a monitoring signal, not a code bug.

```sql
select id, ci_run_id, ci_unobservable_ticks, updated_at
  from tasks where status='AWAITING_CI' order by ci_unobservable_ticks desc limit 20;
```

### Repair budget

```sql
select id, repository, ci_attempt_count, status
  from tasks where ci_attempt_count > 0 order by ci_attempt_count desc limit 20;
```

`ci_attempt_count = 3` with `FAILED` is the normal end of a repair budget, not an incident.

### Daemon ticks

Three threads run inside the API process:

| Thread | Interval | Function |
| --- | --- | --- |
| Queue reconciler | periodic | `reconciler.requeue_orphaned` |
| CI watcher | periodic | `ciwatch.check_awaiting_ci` |
| Stale sweeper | periodic | `_sweep_stale_running_tasks` |

If the API is running but `AWAITING_CI` never progresses, check whether these threads are alive — a thread that died on an unhandled exception stops its tick silently in the sense that only the worker log shows it.

## Metrics

There is **no Prometheus endpoint, no OpenTelemetry exporter and no APM integration** in this tree. Monitoring is log-, database- and endpoint-based. If you need metrics, derive them from SQL queries against `tasks`, `task_events`, `llm_usage` and `webhook_deliveries`, or scrape `/readiness`.

`llm_usage` gives cost and latency data:

```sql
select provider, model, count(*) as runs, sum(request_count) as requests,
       avg(latency_ms) as avg_ms, sum(input_tokens) as in_tok, sum(output_tokens) as out_tok
  from llm_usage group by 1,2 order by 3 desc;
```

Token columns are `NULL` when the provider did not report usage. Treat `NULL` as unknown, not zero.

## Log levels

`LOG_LEVEL` (default `info`) applies to the application logger.

| Situation | Suggestion |
| --- | --- |
| Normal operation | `info` |
| Debugging one task | Restart the worker with `LOG_LEVEL=debug`; revert after |
| High-volume production | `warning`, relying on task events for detail |

Do not run `debug` permanently: per-request tool payloads are large.

## Suggested alerts

| Alert | Condition |
| --- | --- |
| API down | `/health` fails 3× consecutively |
| DB down | `/readiness` reports `postgres: false` |
| No workers | `/api/queue/health` `workers == 0` for 5 min |
| Queue backing up | `count > 50` for 10 min |
| Stuck runs | Any `RUNNING` row with `lease_expires_at` in the past by > 2× lease |
| CI blind | Any `AWAITING_CI` older than 45 min |
| Disk | Host filesystem with `WORKSPACE_ROOT` above 80% |

## Log retention

- Journald: configured by the host (`SystemMaxUse`), not by FixHub.
- `task_events`: never pruned automatically. It is the audit of what the agent did.
- `webhook_deliveries`: pruned to `WEBHOOK_DELIVERY_RETENTION_HOURS` (default 168 = 7 days).
- `llm_usage`: never pruned.
- Workspaces: removed on terminal states unless `WORKSPACE_KEEP=1`.

## Next

- [Troubleshooting](troubleshooting.md)
- [Backup and recovery](backup-and-recovery.md)
- [Production deployment](../infrastructure/production-deployment.md)
