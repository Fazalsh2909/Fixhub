# Retries and recovery

FixHub executes at-least-once with side-effect fences. This page states exactly which failures recover automatically, which require a human, and what residual risk remains.

## Principles

1. **No hidden retries inside one attempt.** A run either finishes or records why it did not. Retrying is explicit (`POST /api/tasks/{id}/run`) or a bounded CI repair round.
2. **Recovery is idempotent, not clever.** Reconcilers re-enqueue; they never reconstruct state.
3. **Side effects are fenced.** Lease checks sit immediately before every LLM request and before every GitHub write.
4. **Fail closed.** A missing capability recording a `BLOCKED` is better than a silent downgrade to a weaker mode.

## Recovery mechanisms

| Mechanism | Trigger | What it does | Source |
| --- | --- | --- | --- |
| Lease expiry sweep | every 300 s + startup | `RUNNING` with expired lease → `QUEUED`, `claimed_by` cleared, `lease_expired` event | `main.py::_sweep_stale_running_tasks` |
| Legacy stale sweep | same tick | `RUNNING` with **no** lease older than `JOB_TIMEOUT_S + 600` → `FAILED`, dedupe keys released | same |
| Queued reconciler | every 60 s + startup | Orphaned `QUEUED` tasks re-enqueued | `tasks/reconciler.py` |
| Webhook replay | every 300 s | Deliveries stuck in `received` > `WEBHOOK_DELIVERY_STALE_S` re-applied | `webhook.py::reprocess_pending_deliveries` |
| CI watcher | every 60 s | `AWAITING_CI` → complete, repair, or fail | `tasks/ciwatch.py` |
| RQ `on_failure` | job exception/timeout | Still-`RUNNING` task → `FAILED` with `job_crash` | `tasks/queue.py::job_failed` |
| Orphan microVM reaper | worker startup | Destroys VMs with a provably dead owner | `sandbox/firecracker.py::destroy_orphans` |
| Workspace preflight | publish start | Blocks publishing when permissions are wrong, naming path/mode | `repo/workspace_preflight.py` |

## Lease fencing detail

```mermaid
sequenceDiagram
  participant L as Loop
  participant DB as Database
  participant GH as GitHub

  L->>DB: renew (UPDATE ... WHERE status=RUNNING AND lease >= now)
  alt 0 rows
    DB-->>L: lease lost
    L->>L: LoopResult(lease_lost=True)
    Note over L,GH: no further provider calls, no push, no PR
  else 1 row
    L->>L: continue
  end
```

Fence points:

1. **Before every LLM request** — top of each iteration and after every tool execution.
2. **After a long tool** — `run_command` exceeding `TOOL_CLEANUP_GRACE_S` forces renew + revalidate.
3. **Publish path, three times** — entry, before push, between push and PR creation. The local (no-token) push path is re-fenced too.
4. **Heartbeat** — every tool call renews when `LEASE_RENEW_EVERY_S` has elapsed.

A lease loss raises `PublishError("lease lost …")` **before** the API call, so a loser in a partition cannot create a PR.

## Crash scenarios

| Scenario | What recovers it | Result |
| --- | --- | --- |
| Worker SIGKILL mid-run | Lease expires → sweep → `QUEUED` → next claim reuses the same branch | Work is redone; no duplicate branch or PR |
| Worker SIGTERM | RQ finishes the current job | Clean stop |
| API crash while ticking | Ticks restart with the next process; each pass is idempotent | No lost work |
| Redis restart | `QUEUED` rows are reconciled; in-flight jobs are lost and recovered by lease expiry | Some delay, no duplication |
| Push succeeded, crash before DB commit | `ensure_branch` + `_find_open_pr` + 422 relist + row upsert | One PR, reconciled |
| Crash between webhook commit and effects | `received` row replayed | Handlers are idempotent |
| MicroVM leaks (owner died) | `destroy_orphans()` on worker startup, keyed on owner file + DB lease | VM destroyed; a live-leased task is never reaped |
| Workspace lost (`docker compose down -v`) | IDE returns `410`; re-run creates a fresh clone | Task history intact |

## Explicit retry endpoint

```
POST /api/tasks/{id}/run     (CSRF + ownership + GitHub authorization)
```

Behaviour by current status:

| Status | Result |
| --- | --- |
| `FAILED`, `BLOCKED`, `CANCELLED`, `NEEDS_REVIEW` | CAS to `QUEUED` with active keys re-taken and actor provenance persisted, then enqueue |
| `QUEUED`, `RUNNING` | Provenance updated, then enqueue (the claim decides who runs) |
| `COMPLETED`, `AWAITING_CI` | `409` with an explanation (`AWAITING_CI` notes it will be repaired automatically) |
| Another active task covers the same issue/revision | `409` (integrity error from the unique index) |
| State changed between read and CAS | `409` "task state changed; refresh and retry" |

`?sync=true` runs inline instead of enqueueing — a development path, never a production fallback.

## Retry-adjacent behaviour that is deliberately absent

| Would be nice | Reality |
| --- | --- |
| Automatic retry of a `FAILED` task | Not implemented. CI repair rounds are the only automatic retry, and they apply to `AWAITING_CI` only. |
| Dead-letter replay for missed webhooks | Not implemented. Redeliver from GitHub's App settings, or press **Fix** in the UI. |
| Provider-level model fallback | Not implemented. A blocked provider stops the run as `BLOCKED`. |
| Automatic branch rebase on conflict | Not implemented. `ensure_branch` fast-forwards when possible and otherwise creates from the recorded start point. |
| Database downgrade on failed deploy | Refused by design. See [Production deployment](../infrastructure/production-deployment.md). |

## Residual risk (accepted, documented)

These are real and are not claimed away.

1. **One duplicated LLM request** during a pathological worker/network partition: the lease expires mid-request, recovery re-runs, and the replacement repeats the call. Bounded to wasted tokens — push/PR fences stop the loser from creating a side effect.
2. **Slow-but-alive worker reaped.** A worker alive but slower than its lease is reaped and its replacement re-spends tokens. Narrowed by heartbeat and post-tool renewal; not eliminated.
3. **Push-then-crash** depends on the reuse path (`ensure_branch` + `_find_open_pr` + 422 relist). Mock-proven; live-proven only after the opt-in recovery test is run against a real disposable repository.
4. **Clock skew** between hosts is assumed NTP-bounded. Comparisons use DB `utcnow()` on both sides but skew is not measured.
5. **No live crash-recovery observation.** The opt-in test (`tests/test_github_recovery_live.py`) exists and skips cleanly without credentials; it has not been recorded as executed against real GitHub in this repository's history.
6. **Multi-instance API ticks.** Three daemon threads run per API process. With two API replicas, both would tick. Each tick is idempotent, but this is untested at scale.

## Recovery runbook

```bash
# 1. Is the worker alive?
ps aux | grep "app.tasks.worker"

# 2. Is the queue healthy?
curl -s http://127.0.0.1:8000/api/queue/health -b cookies.txt

# 3. What is stuck, and why?
psql "$DATABASE_URL" -c "select id,status,claimed_by,lease_expires_at,error from tasks where status in ('RUNNING','QUEUED') order by id desc limit 20;"

# 4. Force one recovery pass without waiting for a tick
curl -X POST http://127.0.0.1:8000/api/cron/ci-watch -b cookies.txt

# 5. Or re-queue a specific task
curl -X POST http://127.0.0.1:8000/api/tasks/123/run -b cookies.txt

# 6. Logs
sudo journalctl -u fixhub-worker -n 200 --no-pager
```

If a `RUNNING` row has a lease far in the future and no worker exists, the lease sweep will not help until it expires. Re-queue explicitly (it CASes to `QUEUED`) or cancel and re-run.

## Next

- [Queue and worker architecture](../architecture/queue-and-worker-architecture.md)
- [Task lifecycle](../architecture/task-lifecycle.md)
- [Troubleshooting](../operations/troubleshooting.md)
