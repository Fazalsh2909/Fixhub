# Docker setup

The Compose stack runs four services and is the fastest way to get a working installation.

## Topology (`docker-compose.yml`)

| Service | Image / build | Ports | Purpose |
| --- | --- | --- | --- |
| `redis` | `redis:7-alpine` with `--appendonly yes` | internal 6379 | RQ queue, append-only persistence |
| `postgres` | `postgres:16-alpine` | internal 5432 | Optional production-shaped database |
| `backend` | `./backend` | host **8001** → container **8000** | FastAPI |
| `worker` | `./backend`, command `python -m app.tasks.worker` | — | RQ worker |
| `frontend` | `./frontend` (multi-stage) | host **8080** → container **80** | nginx serving the built SPA |

```mermaid
flowchart LR
  B["browser"] -->|":8080"| N["frontend<br/>nginx"]
  N -->|"/api /webhooks /health<br/>http://backend:8000"| A["backend<br/>uvicorn :8000"]
  A -->|"redis://redis:6379/0"| R[("redis")]
  A -->|"sqlite:////srv/backend/data/fixhub.db"| V[("dbdata volume")]
  W["worker"] --> R
  W --> V
  A --- WS[("workspaces volume<br/>/tmp/fixhub-workspaces")]
  W --- WS
```

## Start

```bash
cp backend/.env.example backend/.env
# set LLM key, GITHUB_APP_ID, GITHUB_WEBHOOK_SECRET
# place the GitHub App private key at backend/fixhub-app.pem
docker compose up --build
```

Health:

```bash
curl http://localhost:8001/health          # {"status":"ok","env":"dev"}
curl http://localhost:8001/api/queue/health
```

Frontend: <http://localhost:8080>.

## Port mapping, explained

`docker-compose.yml` publishes `"8001:8000"`. The container still listens on 8000 (`backend/Dockerfile` CMD), and nginx proxies to `http://backend:8000` (`frontend/nginx.conf`). Only the **host** port differs.

Consequence for local development without Docker: the Vite dev proxy targets `http://localhost:8001` (`frontend/vite.config.ts`), so run `uvicorn --port 8001`. Older documentation claimed 8000 here; the config file is the source of truth.

## Volumes

| Volume | Mount | Contents |
| --- | --- | --- |
| `workspaces` | `/tmp/fixhub-workspaces` | One clone per task (`task-{id}`) plus `<root>/.fixhub-sync/task-{id}.json` sync snapshots |
| `dbdata` | `/srv/backend/data` | SQLite file when `DATABASE_URL` is SQLite |
| `redisdata` | `/data` | Redis AOF |
| `pgdata` | `/var/lib/postgresql/data` | PostgreSQL data (only used when you point `DATABASE_URL` at it) |

All four are **shared between `backend` and `worker`** where relevant. The workspace volume must be shared: the worker creates and edits clones, and the API serves files and diffs from them.

## Switching Compose to PostgreSQL

The Compose file defaults `backend` and `worker` to SQLite. To use the bundled `postgres` service, override in `backend/.env` and in Compose environment:

```dotenv
DATABASE_URL=postgresql+psycopg://fixhub:fixhub@postgres:5432/fixhub
```

Because Compose sets `DATABASE_URL` explicitly in the service `environment:` block (which overrides `env_file`), edit both blocks or remove the explicit `DATABASE_URL` lines. Then add `postgres` to `depends_on`. The `postgres` service already has a `pg_isready` healthcheck.

`ENV=staging`/`prod` in Compose will be refused unless you also set `AUTH_COOKIE_SECURE=1`, `FIXHUB_CREDENTIAL_ENCRYPTION_KEY`, `SANDBOX_BACKEND=firecracker` and a working Firecracker host — which is not possible inside a container that has no `/dev/kvm` access by default. **Compose is a development tool**; production uses systemd on a KVM host. See [Production deployment](../infrastructure/production-deployment.md).

## The GitHub App private key

```yaml
- "./backend/fixhub-app.pem:/srv/backend/fixhub-app.pem:ro"
```

The key is mounted read-only into `backend` and `worker` and excluded from the image by `backend/.dockerignore`. Set `GITHUB_APP_PRIVATE_KEY_PATH=./fixhub-app.pem` in `backend/.env` so the container path resolves relative to `/srv/backend`.

## Scaling workers

```bash
docker compose up --scale worker=3
```

The DB claim (`claim_task`, `QUEUED → RUNNING` CAS) makes this **safe by construction**: two workers cannot claim the same row. It is **not load-tested**; see [Scaling and capacity](../operations/scaling-and-capacity.md).

SQLite is a poor choice for multiple workers because of writer contention — use PostgreSQL when scaling beyond one worker.

## Reset local state

```bash
docker compose down -v
```

Removes workspaces, Redis data, the SQLite file and the PostgreSQL data directory. This is destructive and intended for local environments only.

## Frontend container

`frontend/Dockerfile` is two-stage: `node:20-alpine` runs `npm install` then `npm run build`; `nginx:alpine` serves `dist/` with `frontend/nginx.conf`, which:

- proxies `/api/` (with `proxy_buffering off`, required for SSE), `/webhooks/` and `/health` to `backend:8000`
- falls back to `index.html` for client-side routes

## Next

- [Production deployment](../infrastructure/production-deployment.md)
- [Environment configuration](environment-configuration.md)
