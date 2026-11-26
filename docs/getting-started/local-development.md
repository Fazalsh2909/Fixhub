# Local development

Run FixHub from source without Docker. Expected outcome: a backend on port 8001, a worker consuming the queue, and a Vite frontend on port 5173 that can sign up, connect a repository and start a task.

## 1. Backend

```bash
cd backend
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
```

PowerShell:

```powershell
cd backend
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
copy .env.example .env
```

Edit `backend/.env` for local use. Minimum useful values:

```dotenv
ENV=dev
DATABASE_URL=sqlite:///./fixhub.db
WORKSPACE_ROOT=./workspaces
REDIS_URL=redis://localhost:6379/0
QUEUE_NAME=fixhub
LLM_PROVIDER=bynara
BYNARA_API_KEY=<your key>
```

Notes:

- `ENV=dev` is the only mode that creates tables with `Base.metadata.create_all` and `ensure_columns`. In `staging`/`prod` Alembic alone owns the schema.
- Keep `AUTH_COOKIE_SECURE=0` locally; plain HTTP on localhost cannot receive a `Secure` cookie.
- `WORKSPACE_ROOT=./workspaces` keeps per-task clones beside the backend so you can inspect them. `.gitignore` already excludes `workspaces/`.

Start the API:

```bash
python -m uvicorn app.main:app --port 8001 --reload
```

**Use port 8001.** `frontend/vite.config.ts` proxies `/api`, `/webhooks` and `/health` to `http://localhost:8001`. Starting the backend on 8000 will leave the dev UI unable to reach it (this contradicts several older documents that said 8000).

Verify:

```bash
curl http://localhost:8001/health
# {"status":"ok","env":"dev"}
curl http://localhost:8001/readiness
# {"ready":false,...,"redis":false} until Redis is up
```

## 2. Redis and the worker

```bash
redis-server            # or: docker run -p 6379:6379 redis:7-alpine
```

```bash
cd backend
python -m app.tasks.worker
```

The worker logs `fixhub worker listening on queue=fixhub`. It runs `destroy_orphans()` at startup (relevant only on a Firecracker host) and then blocks on the queue.

In `ENV=dev` the worker uses `rq.SimpleWorker`, which executes jobs in-process (no `fork`), so it behaves the same on Windows. In `staging`/`prod` it uses the forking `Worker`.

## 3. Frontend

```bash
cd frontend
npm install
npm run dev
```

Open <http://localhost:5173>. Available scripts (`frontend/package.json`):

| Script | Effect |
| --- | --- |
| `npm run dev` | Vite dev server on 5173 with the `/api` proxy |
| `npm run build` | `tsc --noEmit && vite build` → `dist/` |
| `npm run test` | `vitest run` (single pass) |
| `npm run test:watch` | Vitest watch mode |
| `npm run preview` | Serve the built `dist/` |

## 4. First sign-in and a first task

1. Sign up at `/` (email + password, minimum `AUTH_PASSWORD_MIN_LEN` characters — 10 by default).
2. Open **Repositories**. If the GitHub App is configured, the panel offers **Connect GitHub** → **Install GitHub App** → **Connect** per repository. FixHub verifies the installation and repository against GitHub server-side; installation IDs are never typed into the UI.
3. Open **Issues**, pick a connected repository, press **Fix** next to an open issue.
4. Watch the task under **Tasks**: the activity feed streams from `GET /api/tasks/{id}/chat/stream` with a 3-second polling fallback.

If the LLM key is missing the task ends `BLOCKED`; if the repository has no verified installation it ends `BLOCKED` with a re-verification message. Both are expected in a partially configured environment.

## 5. Running without Redis

For UI or agent-loop work that does not need asynchronous execution:

```bash
curl -X POST "http://localhost:8001/api/tasks/1/run?sync=true" -b cookies.txt
```

`?sync=true` runs `run_task_inline` in the API process. It is a development/debug path: the endpoint requires CSRF and a GitHub authorization check, and the response is `{"task_id": …, "result": {…}, "sync": true}`. A long run will block the request.

## 6. Tests

```bash
cd backend && python -m pytest tests/ -q
cd frontend && npm run test && npm run build
```

The full backend suite needs the packages in `backend/requirements.txt`; two modules additionally need Docker (`test_phase4_pg.py`) and one is opt-in against real GitHub (`test_github_recovery_live.py`). Details: [Testing](../development/testing.md).

## 7. Common local problems

| Symptom | Cause |
| --- | --- |
| UI shows "Not authenticated" on every call | Backend not on port 8001, so the Vite proxy 502s |
| `/readiness` returns 503 | PostgreSQL/SQLite or Redis unreachable — the body says which |
| Task stays `QUEUED` | No worker running, or Redis unreachable (check `/api/queue/health`) |
| Task ends `BLOCKED` immediately | Missing LLM key, missing GitHub App key, or no installation on the repository |
| `refusing startup: unknown ENV=...` | `ENV` must be exactly `dev`, `staging` or `prod` |

More: [Troubleshooting](../operations/troubleshooting.md).

## Next

- [Environment configuration](environment-configuration.md)
- [System overview](../architecture/system-overview.md)
- [Frontend architecture](../architecture/frontend-architecture.md)
