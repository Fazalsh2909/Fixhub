# Prerequisites

What you need before running FixHub, and which parts are optional.

## Required for any installation

| Requirement | Version / detail | Why |
| --- | --- | --- |
| Python | 3.12 (pinned in `backend/requirements.txt` consumers and `.github/workflows/ci.yml`) | Backend runtime |
| Node.js | 20 (`frontend/Dockerfile`, CI) | Frontend build |
| Git | any recent version, on `PATH` | Workspace clones, commits, pushes |
| ripgrep | optional but recommended | `search_code` uses `rg` when present and falls back to `grep` (`backend/app/agent/tools.py`) |

Check:

```bash
python --version    # 3.12.x
node --version      # v20.x
git --version
rg --version        # optional
```

PowerShell equivalents are identical (`python --version`, `node --version`).

## Required for a working agent run

| Requirement | Notes |
| --- | --- |
| An OpenAI-compatible LLM endpoint that supports `tools` and `tool_choice` | Configured through `LLM_PROVIDER=bynara\|xkiro`, or a per-user BYOK credential. See [LLM providers](../integrations/llm-providers.md). |
| A GitHub App with a private key | Needed to clone, push and open pull requests. See [GitHub App](../integrations/github-app.md). |
| A public HTTPS endpoint for webhooks | GitHub must reach `POST /webhooks/github`. Locally this is usually a tunnel (ngrok, Cloudflare Tunnel, or similar). |

Without an LLM key, a task stops as `BLOCKED` with an explicit provider error. Without a GitHub App key or a connected repository, a task stops as `BLOCKED` with `no clone source` or an installation-token failure. Neither failure is silent.

## Required for the queue

| Requirement | Notes |
| --- | --- |
| Redis 7 | `docker-compose.yml` uses `redis:7-alpine` with `--appendonly yes`. |
| `rq` (installed from `backend/requirements.txt`) | Worker entry point is `python -m app.tasks.worker`. |

Redis is **not** strictly required to *create* tasks, but it is required to *execute* them asynchronously. With Redis unreachable, the queue reports `enqueued: false` and the task stays `QUEUED` with a recorded `QUEUE_FAILED`/error; a 60-second reconciler retries once Redis returns. Inline execution exists only as an explicit development path (`POST /api/tasks/{id}/run?sync=true`).

## Required for deployment (`ENV=staging` / `ENV=prod`)

The startup guards in `backend/app/main.py::_enforce_production_guards` refuse to boot a deployed environment unless all of the following hold:

- `DATABASE_URL` points at PostgreSQL (`postgres` prefix; SQLite is refused)
- `AUTH_COOKIE_SECURE=1`
- `FIXHUB_CREDENTIAL_ENCRYPTION_KEY` is a non-empty Fernet key
- `SANDBOX_BACKEND=firecracker`
- Firecracker prerequisites verify (`kernel`, rootfs, binaries, chroot base — `backend/app/sandbox/images.py`)
- timeout ladder and usage limits validate (`validate_timeout_ladder`, `validate_usage_limits` in `backend/app/config.py`)
- the workspace root is usable by the service identity (`backend/app/repo/workspace_preflight.py`)

Anything missing stops startup with a message naming the exact setting.

## Required for the microVM sandbox

Firecracker runs only on Linux with KVM. It needs:

- x86_64 (or aarch64 with a matching guest kernel) Linux host with `/dev/kvm`
- `firecracker` and `jailer` binaries from the same pinned release
- an uncompressed `vmlinux` guest kernel
- a base `ext4` root filesystem built with `infra/firecracker/build-rootfs.sh`
- `iproute2`, `nft`, `conntrack`, `e2fsprogs` on the host
- root-owned, non-world-writable `/srv/firecracker/{kernel,rootfs,jails}`

Windows and macOS cannot run the Firecracker backend. Development there uses `SANDBOX_BACKEND=host`, which is a subprocess sandbox and is **refused** in deployed environments. Full detail: [Firecracker host setup](../infrastructure/firecracker-host-setup.md).

## Optional

| Tool | Use |
| --- | --- |
| Docker + Compose | One-command stack — see [Docker setup](docker-setup.md) |
| `uv` | Faster dependency installation; `infra/deploy/deploy.sh` prefers it when present |
| `ruff`, `mypy`, `pytest` in the backend image | Preinstalled in `backend/Dockerfile` so agent runs do not spend their budget installing a validation toolchain |
| `aws` CLI + SSM access | Only for the automated staging deployment |

## Ports used locally

| Port | Owner |
| --- | --- |
| 8000 | Backend inside the Docker container (`uvicorn ... --port 8000`) |
| 8001 | Backend published on the host by Compose, and the target of the Vite dev proxy |
| 8080 | Frontend (nginx) in Docker |
| 5173 | Vite dev server |
| 6379 | Redis |
| 5432 | PostgreSQL (Compose service `postgres`) |

## Next

- [Local development](local-development.md)
- [Environment configuration](environment-configuration.md)
