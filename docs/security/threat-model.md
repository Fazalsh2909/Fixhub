# Threat model

Assets, adversaries and the mitigations that actually exist. Each mitigation names the file that implements it. Residual risks are stated, not hidden.

## Assets

| Asset | Impact if compromised |
| --- | --- |
| GitHub App private key | Full control of every installed repository |
| Users' GitHub user tokens (`github_authorizations`) | Read/write access to those users' installations |
| Users' LLM API keys (`llm_credentials`) | Billing abuse |
| Session tokens (`user_sessions`) | Account takeover |
| `FIXHUB_CREDENTIAL_ENCRYPTION_KEY` | Decryption of all stored credentials |
| Repository contents in workspaces | Source disclosure |
| Host (KVM) integrity | Every tenant VM and the host itself |
| Database | All tasks, events, accounts, credentials |

## Adversaries

### A1 — A malicious repository

The repository FixHub is asked to fix contains hostile code: a `conftest.py` that deletes files, a build script that phones home, a test that reads `~/.ssh`.

**Mitigations:** code executes only inside the sandbox; the Firecracker backend provides a separate kernel, per-VM uid/gid, own network namespace, default-deny egress, no host `.git`, and no mounted secrets. The `host` backend is a subprocess jail (denylist, env scrub, tree kill) and is **refused in deployed environments** — it is a development convenience, not a boundary.

**Residual:** with `SANDBOX_BACKEND=host`, hostile code can reach anything the worker process can. This is why production refuses it.

### A2 — A malicious or compromised LLM response

The model is induced by prompt injection in an issue body or CI log to exfiltrate secrets or destroy data.

**Mitigations:** tool calls go through `agent/tools.py`, which has no network tool, no GitHub write tool and no tool that takes a secret. Paths are jailed. Sensitive files are denied. Commands run under a denylist and an environment scrub. Installation tokens are not in the environment of the sandboxed process. Egress is allowlisted at the host.

**Residual:** an allowlisted destination (e.g. `pypi.org`) could be used as a covert channel with a URL containing data. The egress proxy allowlists by SNI hostname only; it does not inspect paths. No DLP.

### A3 — An unauthenticated internet client

**Mitigations:** every non-public route depends on `get_current_user`; ownership lookups return 404 for foreign ids; mutations require a matching `Origin`; login is rate-limited and non-enumerable; `/health` and `/readiness` expose booleans only.

**Residual:** requests without an `Origin` header bypass the CSRF check by design. A cookie-less client gains nothing, but a browser extension able to strip `Origin` could. This is a known simplification.

### A4 — A tenant on a shared host

One user's task attempts to reach another user's workspace, network namespace, or credentials.

**Mitigations:** separate jail directory and uid/gid per task; separate netns, TAP and veth per task; RFC1918 drops covering the sibling `10.201/16` guest pool and `10.202/16` link pool; no shared bridge or L2; API scoping by `owner_id`; token redaction scoped to the task.

**Residual:** the host kernel is shared. A kernel privilege escalation in the jailer or KVM would break isolation; that is outside FixHub's control.

### A5 — A spoofed GitHub webhook

**Mitigations:** HMAC-SHA256 over the raw body; a missing or invalid signature is rejected before any database write; deliveries are deduped by `delivery_id`; a task is created only for a connected repository.

**Residual:** if `GITHUB_WEBHOOK_SECRET` leaks, an attacker can create tasks (spending LLM budget) but cannot publish anything they could not already publish through the agent's normal path.

### A6 — A spoofed installation id

A user submits someone else's `installation_id` to `POST /api/repositories/connect` (GitHub documents setup-URL ids as spoofable).

**Mitigations:** the value is accepted only after `GET /user/installations` and `GET /user/installations/{id}/repositories` confirm it with **that user's** token. Otherwise `404`. `GET /api/github/installations` serves only verified connections, never the App-wide listing.

**Residual:** if a user's GitHub token is stolen, the attacker inherits their verified set. Token storage is encrypted and never leaves the server.

### A7 — An operator mistake

Wrong `ENV`, missing `AUTH_COOKIE_SECURE`, SQLite in production, `host` sandbox in production, an incoherent timeout ladder.

**Mitigations:** `_enforce_production_guards` refuses to boot a deployed environment unless every invariant holds; `ENV` itself is validated so a typo (`production`) cannot skip guards; the timeout ladder is validated in every environment.

**Residual:** `dev` remains permissive by design.

### A8 — A malicious insider with host root

Nothing in the application can stop this. Root on the KVM host can read the App private key, the database and every workspace.

**Mitigations:** the deploy path keeps secrets in root-owned `0600` env files; the unprivileged service user cannot read them; systemd hardening limits what the API can do even if the process is compromised.

**Residual:** accepted. Host root is the trust anchor.

## Attack surface inventory

| Surface | Exposure | Guard |
| --- | --- | --- |
| `POST /webhooks/github` | public | HMAC |
| `POST /api/auth/signup`, `/login` | public | rate limit, validation |
| `GET /api/auth/{provider}/start|callback` | public | signed state, PKCE |
| `/api/**` (everything else) | authenticated | session + ownership + CSRF |
| `GET /health`, `/readiness` | public | booleans only |
| IDE file read/write | authenticated | path jail, sensitive deny, 500 KB write cap, 200 KB read cap |
| IDE terminal | authenticated | same sandbox policy as agent tools |
| SSE stream | authenticated | ownership |
| Guest vsock | host↔guest only | per-VM socket, no tokens in protocol |
| `/run/fixhub-netd.sock` | local unix socket | `root:fixhub` 0770 + `SO_PEERCRED` |
| PostgreSQL / Redis | network | deployment network policy (not in this repo) |

## STRIDE summary

| Threat | Example | Primary mitigation |
| --- | --- | --- |
| Spoofing | forged webhook, stolen installation id | HMAC; live GitHub verification |
| Tampering | modifying another user's task | ownership scoping; CAS transitions |
| Repudiation | denying a run happened | append-only `task_events` |
| Information disclosure | reading `.env` in a repo, leaking tokens in logs | sensitive deny; redaction; bounded output |
| Denial of service | runaway agent, fork bomb, budget exhaustion | iteration/time/request caps; denylist; tree kill; concurrency caps |
| Elevation of privilege | sandbox escape, API privilege gain | microVM; `NoNewPrivileges`; typed root daemon |

## Next

- [Security overview](security-overview.md)
- [Sandbox security](sandbox-security.md)
- [Network isolation](network-isolation.md)
- [Known limitations](../operations/known-limitations.md)
