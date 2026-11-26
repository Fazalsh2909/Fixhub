# Production deployment

Deployment is automatic on push to the release branch, gated by CI, and executed on the server by `infra/deploy/deploy.sh`. There is no SSH access for GitHub and no long-lived AWS key in the repository.

> Host-specific values (account id, instance id, public hostname) are intentionally placeholders below. Never commit real infrastructure identifiers, keys or hostnames to documentation or code.

## Pipeline

```mermaid
flowchart TB
  PUSH["push to rc/public-app-v1"] --> CI["CI: backend tests + frontend build"]
  CI -->|"both pass"| DJ["deploy job (needs: backend, frontend)"]
  DJ --> OIDC["OIDC → short-lived AWS credentials"]
  OIDC --> ROLE["assume deployment IAM role<br/>(repo + branch restricted)"]
  ROLE --> PRE{"instance SSM-Online?"}
  PRE -->|"no"| FAIL["job fails with runbook pointer"]
  PRE -->|"yes"| SSM["SSM Run Command<br/>fetch + checkout EXACT SHA<br/>exec deploy.sh"]
  SSM --> SRV["server: sync trees → deps → systemd<br/>→ migrations → drain → restart<br/>→ security verify → health checks"]
  SRV --> POLL["workflow polls command status"]
  POLL -->|"non-zero"| FAIL
  POLL -->|"zero"| DONE["deployed"]
```

`.github/workflows/ci.yml` implements this. Key properties:

| Property | Implementation |
| --- | --- |
| Only the release branch deploys | `if:` checks `github.ref == 'refs/heads/rc/public-app-v1'` and event `push`/`workflow_dispatch` |
| One deploy at a time | `concurrency: {group: deploy-staging, cancel-in-progress: false}` |
| Pull requests never deploy | they satisfy neither the event nor the ref condition |
| No stored AWS keys | OIDC `id-token: write` only |
| Exact commit deployed | the bootstrap checks out `github.sha`, never a moving branch head |
| Firecracker tests stay off public CI | `test_sandbox_firecracker.py` is excluded; privileged KVM tests run only on a dedicated host |

CI jobs:

```yaml
backend:  pip install -r requirements.txt
          python -m pytest tests/ -q --ignore=tests/test_sandbox_firecracker.py
          python -m pytest tests/test_sandbox_backend.py -q
frontend: npm ci
          npm run build      # tsc --noEmit && vite build
```

## One-time AWS setup

Region: the region of the staging instance (set the console region first).

1. **Find the instance id.** EC2 → Instances → copy `i-…`.
2. **Make the instance SSM-managed.**
   - Confirm the SSM agent is running (`systemctl status amazon-ssm-agent` or the snap unit).
   - Attach an instance profile containing `AmazonSSMManagedInstanceCore`. If a profile already exists, **add the policy** — never recreate the profile, it may carry other permissions the app depends on.
   - Allow outbound HTTPS (443) to `ssm.<region>.amazonaws.com`, `ssmmessages.<region>.amazonaws.com`, `ec2messages.<region>.amazonaws.com`. SSM is outbound-only; open no inbound ports for it.
   - Confirm the instance shows **Online** in Fleet Manager.
3. **Create the GitHub OIDC provider** (once per account): URL `https://token.actions.githubusercontent.com`, audience `sts.amazonaws.com`. Reuse it if it exists.
4. **Create the deployment role** with a trust policy restricted to this repository **and** this branch:

```json
{
  "Version": "2012-10-17",
  "Statement": [{
    "Effect": "Allow",
    "Principal": {"Federated": "arn:aws:iam::<ACCOUNT_ID>:oidc-provider/token.actions.githubusercontent.com"},
    "Action": "sts:AssumeRoleWithWebIdentity",
    "Condition": {"StringEquals": {
      "token.actions.githubusercontent.com:aud": "sts.amazonaws.com",
      "token.actions.githubusercontent.com:sub": "repo:<OWNER>/<REPO>:ref:refs/heads/rc/public-app-v1"
    }}
  }]
}
```

5. **Attach a least-privilege permissions policy** — describe one instance's SSM status, send `AWS-RunShellScript` to that one instance, read that one command's result. No `AdministratorAccess`, no wildcard SSM, no other regions.

## One-time GitHub setup

1. **Environment** `staging` → *Deployment branches* → **Selected branches** → add `rc/public-app-v1`. This is a second gate on top of the workflow condition.
2. **Repository variables** (not secrets):

| Name | Value |
| --- | --- |
| `AWS_REGION` | deployment region |
| `EC2_INSTANCE_ID` | `i-…` |
| `AWS_ROLE_ARN` | `arn:aws:iam::<ACCOUNT_ID>:role/<deploy-role>` |

No secret is required: OIDC issues short-lived credentials per run.

## Server layout

| Path | Role |
| --- | --- |
| `/home/ubuntu/Fixhub` | Canonical Git checkout; the **only** tree with `.git`. Runs `fixhub-api` and `fixhub-worker` |
| `/opt/fixhub` | Service-code tree executed by `fixhub-netd` and `fixhub-egress`; has no `.git` and never needs one |
| `/etc/fixhub/deploy.env` | Root-owned `0600`, optional tuning |
| `/etc/fixhub/api-security.env` | Root-owned `0600`, `AUTH_COOKIE_SECURE=1` |
| `/var/log/fixhub/deploy-<utc>.log` | Full deploy log; `deploy-latest.log` symlink |
| `/var/lib/fixhub/deploy-state.json` | Last successfully deployed SHA (rollback target) |

`/opt/fixhub` is synchronized from a validated `git archive` of the exact commit, taken from the canonical checkout's object database. Only **tracked** paths are copied or removed, so untracked runtime state (`backend/.venv`, `backend/.env`, workspaces, databases) is untouched by construction.

### Optional tuning

```bash
# /etc/fixhub/deploy.env
DRAIN_TIMEOUT_S=900
PUBLIC_HEALTH_URL=https://<your-host>/health
PUBLIC_HEALTH_REQUIRED=1
# FRONTEND_DIST_DIR=/var/www/fixhub
# UV_BIN=/home/ubuntu/.local/bin/uv
```

## What `deploy.sh` does

```mermaid
flowchart TD
  A["validate SHA (40-hex, ancestor of origin/rc/public-app-v1)"] --> B["sync /home/ubuntu/Fixhub to SHA"]
  B --> C["sync /opt/fixhub from git archive"]
  C --> D{"requirements.txt changed?"}
  D -->|"yes"| E["dependency sync<br/>uv → venv pip → ensurepip"]
  D -->|"no"| F["skip"]
  E --> G["systemd drop-ins + install_api_security.py<br/>(only if infra/systemd changed)"]
  F --> G
  G --> H["alembic upgrade head (once)"]
  H --> I["drain RQ worker"]
  I --> J["restart egress → netd → worker → api"]
  J --> K["verify live AUTH_COOKIE_SECURE=1"]
  K --> L["health check local (mandatory) + public (configurable)"]
  L --> M["record SHA in deploy-state.json"]
  L -->|"fail"| N["code-only rollback to previous SHA<br/>no DB downgrade"]
```

Explicitly **will not**:

- run `git clean`
- require or create `.git` under `/opt/fixhub`
- delete or rewrite `backend/.env`, virtualenvs, databases or workspaces
- delete a directory during sync (an upstream directory removal fails the deploy instead of destroying runtime data)
- touch host-managed systemd units
- restart netd/egress unless their code or configuration changed
- recreate a virtualenv or modify the system Python
- downgrade the database
- kill a running RQ job to make deployment easier
- print secrets

## Health checks and rollback

| Check | Required |
| --- | --- |
| Live process has `AUTH_COOKIE_SECURE=1` (via `/proc/<MainPID>/environ`) | yes |
| Local health endpoint returns 200 | yes |
| Public health endpoint returns 200 | configurable (`PUBLIC_HEALTH_REQUIRED`) |

On failure the script collects bounded diagnostics, rolls **application code** back to the previous SHA, and exits non-zero so GitHub reports the failure. The database is **never** downgraded: if the previous code cannot serve the migrated schema, the log says so and names the manual steps.

A first deployment has no previous SHA; the log states `no previously deployed SHA recorded; automatic rollback not possible` instead of pretending.

## Operational notes

| Situation | Behaviour |
| --- | --- |
| Worker busy at deploy time | Waits up to `DRAIN_TIMEOUT_S`, then fails without killing the job |
| Two pushes in quick succession | Second waits (`cancel-in-progress: false`) then deploys its own SHA |
| SSM output truncated (~24k chars) | The server log file is complete; it never truncates |
| Dependency install cannot find an installer | Fails with `FATAL: … dependency sync failed` naming uv locations, venv pip and ensurepip |
| Deployment fails at health checks | Code-only rollback; check `deploy-latest.log` |

### Known limitation

The restart planner restarts `fixhub-egress` only when sandbox/netd code changes. Backend changes outside `app/sandbox/` (for example `app/config.py`) are synced into `/opt/fixhub` on every deploy, but the running egress process keeps the previous code until the next sandbox/netd change restarts it.

## Manual fallback

If the pipeline is unavailable, prepare the server by hand **in the canonical checkout only**:

```bash
cd /home/ubuntu/Fixhub
sudo -u ubuntu git fetch origin rc/public-app-v1
sudo -u ubuntu git checkout -B rc/public-app-v1 <40-hex-sha>
sudo bash infra/deploy/deploy.sh <40-hex-sha>
```

Never run `git` in `/opt/fixhub`. The script re-validates the commit and re-syncs both trees.

## Post-deploy verification

```bash
curl -fsS https://<your-host>/health
curl -fsS https://<your-host>/readiness
sudo systemctl is-active fixhub-api fixhub-worker fixhub-netd fixhub-egress
sudo tr '\0' '\n' < /proc/$(systemctl show -p MainPID --value fixhub-api)/environ | grep AUTH_COOKIE_SECURE
```

`/readiness` returning 503 means PostgreSQL or Redis is unreachable — the body says which.

## Next

- [systemd services](systemd-services.md)
- [Monitoring and logging](../operations/monitoring-and-logging.md)
- [Backup and recovery](../operations/backup-and-recovery.md)
