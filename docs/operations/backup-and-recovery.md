# Backup and recovery

Two different things are called "recovery" here: restoring data after loss (backups), and resuming work after a crash (the platform's own recovery machinery). Keep them separate.

## What is durable, what is disposable

| Item | Durable? | Backup required |
| --- | --- | --- |
| PostgreSQL database | yes | **yes** |
| `FIXHUB_CREDENTIAL_ENCRYPTION_KEY` | yes | **yes** (without it, stored credentials are unrecoverable) |
| GitHub App private key | yes | **yes** |
| `.env` / deployed configuration | yes | **yes** |
| `WORKSPACE_ROOT` | no | no — rebuildable from branches |
| Firecracker jail dirs | no | no — ephemeral |
| Redis | no | no — queue state is reconstructible |
| `task_events` | yes (in DB) | covered by the DB backup |

Losing the encryption key is the worst case that is easy to cause: every `llm_credentials` and `github_authorizations` row becomes unreadable and users must re-enter credentials. Back it up separately from the database — a single backup archive containing both defeats the purpose of encryption at rest.

## Database backup

### PostgreSQL (production)

```bash
# logical dump, compressed
pg_dump "$DATABASE_URL" --format=custom --file=/var/backups/fixhub-$(date +%F).dump

# restore
pg_restore --clean --if-exists --no-owner --dbname="$DATABASE_URL" /var/backups/fixhub-2026-11-26.dump
```

Schedule it from cron or systemd, keep the dumps off the host, and verify a restore into a scratch database periodically. A backup that has never been restored is a hypothesis.

Exclude nothing. The tables that matter for reconstructing history are `tasks`, `task_events`, `pull_requests` and `webhook_deliveries`; the ones that matter for continuing to operate are `users`, `user_sessions`, `auth_identities`, `github_connections`, `github_authorizations`, `llm_credentials`, `repositories`.

### SQLite (development only)

```bash
sqlite3 backend/fixhub.db ".backup '/tmp/fixhub-backup.db'"
```

`.backup` is safe while the database is in use; `cp` is not.

## Configuration backup

```bash
install -m 600 /dev/null /root/fixhub-secrets-$(date +%F).env
# then store, from the deployed env: DATABASE_URL, FIXHUB_CREDENTIAL_ENCRYPTION_KEY,
# GITHUB_APP_PRIVATE_KEY(_PATH target), GITHUB_WEBHOOK_SECRET,
# GITHUB_APP_CLIENT_SECRET, BYNARA_API_KEY or XKIRO_API_KEY, LLM_API_KEY if used
```

Store it in a secret manager, not in the repository and not on the same host.

## Restore procedure

```bash
# 1. stop writers
sudo systemctl stop fixhub-worker fixhub-api

# 2. restore the database
pg_restore --clean --if-exists --no-owner --dbname="$DATABASE_URL" /var/backups/fixhub-<date>.dump

# 3. restore the env file, verify the encryption key is the one that encrypted the rows
grep -c FIXHUB_CREDENTIAL_ENCRYPTION_KEY /home/ubuntu/Fixhub/backend/.env

# 4. migrate to head (the dump may predate the current revision)
cd /home/ubuntu/Fixhub
sudo -u ubuntu <venv>/bin/alembic -c backend/alembic.ini upgrade head

# 5. restart
sudo systemctl start fixhub-api fixhub-worker
curl -fsS https://<your-host>/readiness
```

Step 3 matters: if the key differs, credentials decrypt to errors. Rotation with `FIXHUB_CREDENTIAL_ENCRYPTION_KEY_PREVIOUS` covers a *scheduled* rotation, not a restored-from-wrong-key state.

After restoring, cancel tasks that were `RUNNING` at backup time — their workers are gone:

```sql
select id, status, claimed_by, updated_at from tasks where status='RUNNING';
```

## Crash recovery (built in)

These paths do not need an operator. Documented here so you do not duplicate them manually.

| Situation | Mechanism | Result |
| --- | --- | --- |
| Worker killed mid-run | `_sweep_stale_running_tasks` finds `RUNNING` with an expired lease | Re-queued as `QUEUED` with a `QUEUED`/`lease_expired` event |
| Task created but never enqueued | `reconciler.requeue_orphaned` | Enqueued, or marked `FAILED` if the queue is down |
| Redis unreachable at creation | Task row committed with an error event | Enqueue on the next reconciler tick |
| Webhook processed, then crashed | `webhook_deliveries` holds `received` rows | Replayed after `WEBHOOK_DELIVERY_STALE_S` |
| Push succeeded, DB write lost | Branch naming is deterministic; publisher reuses it | Same branch, one PR |
| VM or netns leaked | Firecracker reaper destroys stale owners | Resources reclaimed |
| Worker killed after editing files | Host workspace already synced; changes detected | `NEEDS_REVIEW` instead of silent loss |

Fencing makes the first case safe: a stale worker that wakes up cannot commit a transition (`cas_status` expects the old status) and cannot publish (publish checks the fence point).

## Restoring a single task

There is no task-level restore. A workspace is disposable, and the durable record is the branch plus the task row. To redo work, re-queue the task (`POST /api/tasks/{id}/run`) — the agent starts from a fresh clone of the default branch.

If a task's row is corrupt, the branch on GitHub is still the artifact of record; open the PR manually or delete the branch and re-run.

## Redis

Redis holds queue state and in-flight job data, no durable truth. Losing it:

```bash
redis-cli -u "$REDIS_URL" FLUSHDB      # only if you understand this empties the queue
```

Tasks whose jobs are gone appear as `QUEUED` with a `queue_job_id` that no longer exists; the reconciler re-enqueues them. In-flight `RUNNING` tasks are recovered by lease expiry.

Do not persist Redis as a substitute for the database. RQ's own persistence covers queued job payloads, not task state.

## Firecracker host state

```bash
# leaked namespaces / links after a crash
sudo ip netns list | grep fixhub
sudo ip -br link | grep fixhub
ls /srv/firecracker/jails

# the reaper normally clears these; if a host is wedged, stop the API and worker,
# then remove only entries whose task ids no longer exist in the DB
```

Never remove `/srv/firecracker/rootfs/base.ext4` — it is an artifact, not runtime state; rebuild it with `infra/firecracker/build-rootfs.sh` if lost, then re-run `provision-host.sh`.

## What is not backed up

| Item | Why not |
| --- | --- |
| Workspaces under `WORKSPACE_ROOT` | Rebuildable; contains no unique truth |
| Firecracker overlays | Per-run and disposable |
| Application logs | Operational, rotated by the host |
| `task_events` separately | Inside the database dump |
| Redis | No durable truth |

## Drill checklist

Run these quarterly against a scratch environment:

- [ ] Restore the latest database dump into a clean PostgreSQL.
- [ ] Start the API with the restored env file; `/readiness` is `200`.
- [ ] Open the UI, sign in with a real account, open an existing repository.
- [ ] Confirm a stored LLM credential still resolves (Settings shows `configured`, test passes).
- [ ] Confirm an old task's events render.
- [ ] Queue one task end-to-end.

If step 4 fails, the encryption key you restored is not the one that encrypted the data.

## Next

- [Monitoring and logging](monitoring-and-logging.md)
- [Production deployment](../infrastructure/production-deployment.md)
- [Secrets and token handling](../security/secrets-and-token-handling.md)
