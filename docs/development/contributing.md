# Contributing

How to make a change to FixHub without breaking an invariant. `CONTRIBUTING.md` at the repository root has the short version; this page has the reasoning.

## Before you start

```bash
git clone https://github.com/Fazalsh2909/Fixhub.git
cd Fixhub
git checkout rc/public-app-v1
```

Read, in this order:

1. [System overview](../architecture/system-overview.md) — 10 minutes, orients everything.
2. [Task lifecycle](../architecture/task-lifecycle.md) — the state machine you will be touching.
3. [Testing](testing.md) — what exists and how to run it.
4. [Coding conventions](coding-conventions.md) — the patterns reviewers expect.

## Setting up

```bash
cd backend
python -m venv .venv
source .venv/bin/activate          # PowerShell: .venv\Scripts\Activate.ps1
pip install -r requirements.txt
cp .env.example .env               # then set ENV=dev and your LLM key
uvicorn app.main:app --reload --port 8000

# second terminal
cd backend && source .venv/bin/activate
rq worker fixhub

# third terminal
cd frontend
npm ci
npm run dev                        # http://localhost:5173, proxying to :8001
```

The frontend dev server proxies `/api` to `http://localhost:8001`. If you run uvicorn on 8000, either change the proxy target in `frontend/vite.config.ts` locally (do not commit it) or run uvicorn on 8001. The Docker Compose stack publishes the API on 8001 for this reason.

## Branch and commit

| Rule | Detail |
| --- | --- |
| Branch from | `rc/public-app-v1` |
| Branch name | `feat/…`, `fix/…`, `docs/…`, `chore/…` |
| Commit subject | Imperative, ≤ 72 characters |
| Commit body | Why. A constraint discovered while fixing something belongs here |
| One commit | One logical change |

Do not commit: `.env`, PEM files, tokens, `workspaces/`, `fixhub.db`, `node_modules/`, `dist/`, generated graphs.

## What needs a test

Always:

- A new route (auth, CSRF, ownership, error codes).
- A state transition or a change to `cas_status` callers.
- A change to the tool surface, the path jail or the denylist.
- A security-relevant change: signature verification, ownership check, redaction, encryption.
- A migration.

Not always:

- Copy changes in the frontend.
- Documentation.
- A pure refactor with an unchanged behaviour and existing coverage.

## Checklist for a security-relevant change

- [ ] Route requires `get_current_user`.
- [ ] Mutation calls `require_csrf(request)`.
- [ ] Query filters by `owner_id`.
- [ ] Filesystem access goes through `agent/paths.py::resolve` and `is_sensitive`.
- [ ] Output that could carry a token passes through `sandbox.redact()`.
- [ ] No token, password or key in a log line, an event payload or an error message.
- [ ] Failure is closed, not degraded (no fallback to a weaker mode).
- [ ] A test names the invariant.

## Checklist for a change to detection or filtering

If you touch `.gitignore` handling, path normalisation or the denylist, ask:

- Could a path be reached by a different spelling that skips the check (`./`, `..`, symlink, case difference, unicode normalisation)?
- Does the exclusion change what "changed file" means for verification?
- Does it alter what the agent is told about the workspace?

Those three questions are where bugs have historically come from.

## Reviewing a pull request

| Look for | Why |
| --- | --- |
| Silent fallbacks | A degraded mode must be visible in a state or an event |
| Unbounded loops or retries | Every agent path needs a budget |
| Status assignment outside `cas_status` | Racing transitions are the classic bug |
| Missing `owner_id` filter | Cross-tenant leak |
| New exception swallowing | `except Exception: pass` hides failures that should surface |
| Comments that narrate code | Prefer a comment that explains the constraint |
| Versioned defaults changed without a doc update | `config.py` and the docs must agree |

## Documentation changes

Docs live in `docs/`. If you change behaviour, update the page that claims it. Specifically:

| Change | Update |
| --- | --- |
| New setting | [Environment variables](../reference/environment-variables.md) + [Configuration reference](../reference/configuration-reference.md) |
| New route | [API reference](../reference/api-reference.md) |
| New status or event | [Task states](../reference/task-states.md) |
| New table or column | [Database models](../reference/database-models.md) + [Database](../architecture/database-and-persistence.md) |
| Deploy step | [Production deployment](../infrastructure/production-deployment.md) |
| Sandbox capability | [Sandbox security](../security/sandbox-security.md) |

Because one behaviour is described in several places, a stale sentence is more likely than a missing one. Grep for the old value before you finish.

## Community files

- `CODE_OF_CONDUCT.md` — participation rules.
- `SECURITY.md` — reporting a vulnerability privately. Do not open a public issue for a security problem.
- `CHANGELOG.md` — notable changes; add an entry for user-visible behaviour.

## Next

- [Testing](testing.md)
- [Coding conventions](coding-conventions.md)
- [Migrations](migrations.md)
