# Migrations

Alembic is the schema authority in every environment. This is not optional: the API and worker both call `upgrade_head()` at startup, and in `staging`/`prod` a failed migration aborts the process.

## Layout

```text
backend/
├── alembic.ini
├── alembic/
│   ├── env.py                engine + metadata wiring
│   ├── script.py.mako        revision template
│   └── versions/
│       ├── 0001_baseline.py
│       ├── 0002_phase2_auth.py
│       ├── 0003_phase3_byok.py
│       ├── 0004_phase4_claims.py
│       ├── 0005_phase45_hardening.py
│       ├── 0006_drop_memories.py
│       ├── 0007_task_dedupe.py
│       ├── 0008_reliability.py
│       ├── 0009_github_install_ownership.py
│       ├── 0010_task_run_provenance.py
│       └── 0011_social_auth_identities.py
└── app/db/migrate.py         upgrade_head() called by API and worker
```

The chain is linear: each revision's `down_revision` is the previous one.

| Revision | Schema change |
| --- | --- |
| 0001 | Core tables: repositories, tasks, task_events, pull_requests |
| 0002 | users, user_sessions, github_connections; owner columns |
| 0003 | llm_credentials (unique user+provider), llm_usage |
| 0004 | `QUEUED` birth state, lease columns, connection uniqueness, indexes |
| 0005 | login_attempts, users.is_admin |
| 0006 | Drop the memories table |
| 0007 | tasks.dedupe_key + unique index |
| 0008 | webhook_deliveries, CI source columns, active_issue_key |
| 0009 | repositories/github_connections verified identity columns |
| 0010 | tasks.run_origin, run_actor_id |
| 0011 | auth_identities + unique (provider, provider_subject) |

## Adding a migration

```bash
cd backend
alembic revision -m "what it changes"      # then write the operations
alembic upgrade head
alembic downgrade -1                       # verify the down path locally
```

Rules:

1. **One logical change per revision.** Renaming a phase is not a change.
2. **Write the `downgrade()`.** It may raise `NotImplementedError` only for a genuinely irreversible data drop, and then the docstring must say so.
3. **Portable SQL.** No PG-only DDL if SQLite must still boot in `dev`. `test_phase4_pg.py` covers the PostgreSQL path.
4. **Backfill with a bounded query.** Do not load an unbounded table into memory in a migration.
5. **New columns are nullable or have a server default.** A deployed migration must not need a table rewrite of a large table.
6. **Update `app/db/models.py` in the same commit** and keep the two in sync.
7. **Add a test** if the migration encodes a rule (unique constraint, dedupe key release).

## Startup behaviour

```python
# backend/app/main.py
_migrate.upgrade_head()
if _env_name() == "dev":
    Base.metadata.create_all(bind=engine)
    ensure_columns()
```

```python
# backend/app/tasks/worker.py
_migrate.upgrade_head()
if settings.ENV.strip().lower() != "prod":
    Base.metadata.create_all(bind=engine)
    ensure_columns()
```

| Environment | Migrations | `create_all` |
| --- | --- | --- |
| `dev` | yes | yes (convenience for a fresh SQLite file) |
| `staging` | yes; failure aborts | no |
| `prod` | yes; failure aborts | no |

`ensure_columns()` is a development-only helper that adds missing columns to an existing SQLite file. It is **not** a migration and must never be relied on for schema change.

Note the asymmetry: the worker skips `create_all` for `ENV=prod` only, while the API skips it for `staging` **and** `prod`. In `staging` the worker would therefore run `create_all`. Since `create_all` is a no-op once tables exist, this is harmless in practice, but do not add schema that only exists because `create_all` created it — always write the migration.

## Deployment sequencing

`deploy.sh` runs `alembic upgrade head` **once**, before restarting services:

```text
sync code → sync deps → systemd config → alembic upgrade head → drain worker
  → restart egress → netd → worker → api → verify → health
```

Consequences:

- The old code must tolerate the new schema for the short window between migration and restart. Additive migrations (new nullable columns, new tables) are safe; a rename or a drop is not.
- A failed migration leaves services running on the old code and exits non-zero.
- **The database is never downgraded**, not even on rollback. If a migration is not backward compatible and the deploy fails after it, the log says so and names the manual steps. Manual recovery is:

  ```bash
  cd /home/ubuntu/Fixhub
  sudo -u ubuntu <venv>/bin/alembic -c backend/alembic.ini downgrade <revision>
  ```

  Only do this if you are certain the previous code does not depend on data written since.

## Data-safety rules

| Rule | Reason |
| --- | --- |
| Never drop a table in the same release that stops writing to it | Rolling back code would then need data that no longer exists |
| Never narrow a column type without a backfill revision | SQLite and PostgreSQL behave differently |
| Never assume `owner_id` is populated | Legacy rows are intentionally `NULL` |
| Release dedupe keys explicitly on terminal transitions | A stuck key blocks that issue/commit forever |
| Keep `dedupe_key` / `active_issue_key` nullable | `NULL` is how "released" is expressed with a unique index |

## Verifying a migration locally

```bash
cd backend
rm -f /tmp/mig.db
DATABASE_URL=sqlite:////tmp/mig.db alembic upgrade head
DATABASE_URL=sqlite:////tmp/mig.db alembic downgrade base
DATABASE_URL=sqlite:////tmp/mig.db alembic upgrade head
```

For PostgreSQL, use the Compose service:

```bash
docker compose up -d postgres
cd backend
DATABASE_URL=postgresql+psycopg://fixhub:fixhub@localhost:5432/fixhub alembic upgrade head
```

`test_phase4_pg.py` (14 test functions) exercises PostgreSQL-specific behaviour and requires Docker.

## Next

- [Database and persistence](../architecture/database-and-persistence.md)
- [Database models](../reference/database-models.md)
- [Testing](testing.md)
