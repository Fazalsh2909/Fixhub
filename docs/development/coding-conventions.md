# Coding conventions

These are the patterns the existing code follows consistently. Following them keeps changes reviewable and keeps invariants intact.

## Python (backend)

### Style baseline

- 4-space indentation, ~88 column soft limit (ruff defaults).
- `from __future__ import annotations` at the top of modules that use modern type syntax.
- Type hints on public functions; `-> None` where obvious.
- Module docstrings state the contract, not the history. Where history matters (a real incident), it is written as a comment explaining *why the guard exists*.
- Imports are grouped: stdlib, third-party, `app.*`. Heavy or optional imports are done **inside** functions (e.g. `from app.db.database import SessionLocal` inside a route) to keep import graphs shallow and avoid cycles.

### Layering

| Layer | May import | Must not |
| --- | --- | --- |
| `api/*` (routers) | `tasks`, `github`, `repo`, `db` | contain business rules that the worker also needs |
| `tasks/service.py` | everything except `api` | import the FastAPI app |
| `agent/*` | `sandbox`, `llm`, `config` | import `tasks` or `api` |
| `sandbox/*` | `config`, stdlib | import `tasks` |
| `db/*` | `config` | import `api` or `tasks` |

`tasks/service.py` must stay importable from the worker. That constraint is why `run_task_inline` takes a `task_id` and reloads everything from the database.

### Error handling

- Routers raise `HTTPException` for client errors; the service layer returns result dicts.
- Anything the scheduler depends on **never raises**: `enqueue_*`, `check_awaiting_ci`, `approve_task`, `_sweep_stale_running_tasks`, `destroy_orphans`, `reprocess_pending_deliveries`. They record the failure and return a status.
- Fail closed: if a security-relevant precondition cannot be verified, raise and stop. Never fall back to a weaker mode (`SANDBOX_BACKEND=host` in production, host exec when a VM fails, inline execution when Redis is down).
- Distinguish `BLOCKED` (capability missing) from `FAILED` (attempt failed). A bad API key is `BLOCKED`.

### Database

- Always filter by `owner_id` for user-facing queries.
- Use `cas_status` for status changes; never assign `task.status = …` outside the service helpers.
- Truncate free-text into columns: `[:1000]` for errors, `[:4000]` for event payloads, `[:500]` for titles.
- Aware UTC everywhere (`utcnow()`), with a tzinfo-strip guard for legacy naive rows.

### Security-relevant code

- Every new user-facing route needs `Depends(get_current_user)` and an ownership check.
- Every mutation needs `require_csrf(request)`.
- Every path that reaches the filesystem goes through `agent/paths.py::resolve` and `is_sensitive`.
- Every output that can contain a token goes through `sandbox.redact()` before being stored or returned.
- Never log a token, URL with credentials, password or key.

### Comments

Comments explain constraints that are invisible in the code: why a guard exists, what incident it prevents, what invariant must hold. They do not narrate what the next line does.

```python
# Phase 4.5: production/staging fail-fast. Never silently run a deployed
# environment on SQLite, insecure cookies, or without credential encryption.
```

That style is the house style.

## TypeScript (frontend)

### Components

- One default export per component file, `PascalCase.tsx`.
- Props typed inline or with a local `Props` interface; no `any` in component props.
- Named exports for helpers and shared pieces (`GithubConnectionCard`, `GithubNotice`, `Reveal`, `Button`).
- Data fetching inside `useEffect` with a local `loading`/`error` pair; no global store.
- Callbacks are props (`onChanged`, `onDiffRefresh`) rather than module-level events.

### API access

- All HTTP goes through `frontend/src/api.ts`. Do not call `fetch` in a component.
- Response shapes live in `types.ts`; keep them in sync with the backend serializer.
- Errors are `ApiError` with `status` and `data`; use `authorizationRequired` / `startUrl` rather than string-matching messages.

### Styling

- Class names in `styles.css`, applied via `className`. No inline style objects except computed CSS variables (`--reveal-delay`).
- Colour is an accent on a glyph or border, never a full fill for status.
- Motion respects the reveal system's contract (see [Frontend architecture](../architecture/frontend-architecture.md)).

### State and effects

- Reset dependent state when an id changes (`useEffect` on `taskId` clearing events before the connection effect runs).
- Deduplicate merged lists by id (`mergeById`), and sort by the server's ordering key.
- Close streams and clear timers in the cleanup function.

## Tests

- Backend: `test_<area>.py`, functions named `test_<behaviour>`, one assertion focus each.
- Frontend: `<Subject>.test.tsx` beside the subject, `describe` per behaviour group.
- Tests assert behaviour, not implementation details. Where a security invariant exists, the test name states it (`test_legacy_null_rows_invisible`).
- Do not weaken an assertion to make a change pass. If a guard is genuinely wrong, change the guard and the test together, and say why.

## Commits and pull requests

- One logical change per commit.
- The message says *why*, not only *what*. A constraint discovered while fixing something belongs in the message.
- No secrets, tokens, hostnames or personal paths in a commit, a test or an example.

## Things this codebase deliberately avoids

| Avoided | Because |
| --- | --- |
| A state-management library | The app is one window; props suffice |
| A router library | Navigation is five views, not URL state |
| Retry frameworks | Bounded, explicit retries are easier to reason about |
| ORM-level cascade surprises | Explicit status transitions with CAS |
| Silent fallbacks | Every degraded mode must be visible in a task state or an event |

## Next

- [Testing](testing.md)
- [Contributing](contributing.md)
- [Migrations](migrations.md)
