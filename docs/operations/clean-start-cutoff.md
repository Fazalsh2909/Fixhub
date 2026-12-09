# Clean-start cutoff

The cutoff makes FixHub start fresh for new work without deleting history. Tasks
created before it stay in the database and the UI. They do not run
automatically.

## What it does

| Task | Automatic dispatch |
| --- | --- |
| Created **after** the cutoff | Yes, normal path |
| Created **before** the cutoff and still queued from before | No |
| Created before the cutoff, but re-queued after it (Run/Retry, lease recovery, CI repair) | Yes, that is an explicit request |
| Created before the cutoff and already finished | Unchanged |

The rule is one predicate: `created_at < cutoff AND queued_at < cutoff`. The
queue clock `queued_at` is reset by every re-queue, which is why a user Run on
an old task still works.

## Where it is stored

One row in the `dispatch_cutoff` table (Alembic `0015_dispatch_cutoff`):

| Column | Meaning |
| --- | --- |
| `cutoff_at` | The active cutoff |
| `previous_cutoff_at` | The value it replaced (audit) |
| `reason`, `set_by` | Why and who |
| `created_at`, `updated_at` | When it was first set and last changed |

It lives in the database, so it survives API restarts, worker restarts and a
Redis restart. With no row the cutoff is unset and dispatch behaves as before.

## Set it

```bash
cd backend
python -m app.tasks.cutoff --show
python -m app.tasks.cutoff --set --reason "clean start" --by "$USER"
python -m app.tasks.cutoff --set --at 2026-12-09T12:00:00+00:00 --reason "backfill"
```

The value is cached in each process for 15 seconds (`cutoff.CACHE_S`). A new
value is active everywhere within that window; no restart is needed.

## Where it is enforced

| Path | Behaviour |
| --- | --- |
| `queue.enqueue_task` / `enqueue_repair` | Returns `{enqueued: false, excluded: true}`; no job is created |
| `reconciler.requeue_orphaned` | Filters the rows in SQL and reports `excluded_by_cutoff` |
| `worker` boot recovery | Same reconciler call, so the cutoff applies |
| `claim_task` | Refuses an excluded row, even if a job for it was dequeued |
| `service.run_task_inline` | Returns `{skipped: "before_cutoff"}`, records `QUEUE_SKIPPED_CUTOFF` once, leaves the row untouched |

An old RQ job that is still in Redis is not deleted. When a worker dequeues it,
the job returns in milliseconds without claiming the task, so the old backlog
drains fast and new tasks behind it start immediately.

## Check it

```bash
python -m app.tasks.diagnose --queue      # cutoff_at + excluded_queued
python -m app.tasks.diagnose 82           # cutoff.excluded for one task
curl -s /api/queue/status                 # cutoff_at
```

A skipped task shows one `QUEUE_SKIPPED_CUTOFF` event. Its status does not
change, so dashboard counts are not edited to look clean.

## Undo it

Setting an older cutoff re-admits tasks queued after that time. There is no
delete path; the row is history.
