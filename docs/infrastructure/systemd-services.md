# systemd services

Four units run FixHub on a Linux host. Three are tracked in this repository; `fixhub-api.service` is a host-managed base unit that this repository only extends through tracked drop-ins.

## Units

| Unit | Tracked? | User | Role |
| --- | --- | --- | --- |
| `fixhub-api.service` | no (host-managed) | `fixhub` | `uvicorn app.main:app` |
| `fixhub-worker.service` | yes (installed by `install_worker_unit.py`) | `fixhub` | `python -m app.tasks.worker` |
| `fixhub-netd.service` | yes | `root` | Privileged network/jail daemon |
| `fixhub-egress.service` | yes | `root` | SNI proxy + DNS stub |

Tracked drop-ins: `infra/systemd/fixhub-api.service.d-10-netd.conf`, `…-10-security.conf`, and `infra/systemd/install_api_security.py`.

## `fixhub-worker.service`

A service file in the repository does not install itself. `infra/systemd/install_worker_unit.py` renders the tracked unit for the real host and writes `/etc/systemd/system/fixhub-worker.service`:

```ini
[Service]
User=fixhub
WorkingDirectory=/home/ubuntu/Fixhub/backend
EnvironmentFile=/home/ubuntu/Fixhub/backend/.env
ExecStart=/home/ubuntu/.venvs/fixhub312/bin/python -m app.tasks.worker
Restart=always
```

| Fact | Value |
| --- | --- |
| Repository | `/home/ubuntu/Fixhub` |
| Backend | `/home/ubuntu/Fixhub/backend` |
| Python | `/home/ubuntu/.venvs/fixhub312/bin/python` |
| Environment | `/home/ubuntu/Fixhub/backend/.env` (the same file the API reads) |
| Unit | `/etc/systemd/system/fixhub-worker.service` |

The installer refuses to install a broken definition: it fails when there is not exactly one `ExecStart`, when the entrypoint is not `python -m app.tasks.worker`, when `Restart=always` is missing, or when the interpreter, backend directory or `.env` is absent. After a restart it reads `/proc/<MainPID>/cmdline` and fails unless the live process is the worker.

`deploy.sh` runs the installer with `--no-restart` whenever `infra/systemd/**` changes, then restarts the worker itself (drain first).

```bash
sudo python3 infra/systemd/install_worker_unit.py            # install + restart + verify
sudo python3 infra/systemd/install_worker_unit.py --no-restart
```

`/opt/fixhub` is the netd/egress service tree and is never used to run the worker.

## `fixhub-netd.service`

```ini
[Unit]
After=network.target fixhub-egress.service
Wants=fixhub-egress.service

[Service]
User=root
Group=root
NoNewPrivileges=true
ExecStart=/opt/fixhub/backend/.venv/bin/python /usr/local/sbin/fixhub-netd \
  --socket /run/fixhub-netd.sock --backend-dir /opt/fixhub/backend
Environment=PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
Restart=always
RestartSec=2
```

Deliberately **light** sandboxing. Its children include the jailer and the Firecracker VMM, which need chroot, cgroups, `/dev/kvm` and netns. `ProtectSystem=strict`, `PrivateTmp` or `SystemCallFilter` would be inherited by the VMM and break boots. `RestrictSUIDSGID=yes` must **not** be set: the jailer must setgid/setuid to drop to the per-VM uid/gid.

The daemon's own attack surface is constrained by:

- a strict typed op enum (`probe`, `setup`, `teardown`, `prepare-jail`, `finalize-jail`, `spawn-jailer`, `grant-vsock`, `destroy-jail`)
- `SO_PEERCRED` peer authentication (only the `fixhub` uid)
- no `shell=True`, no argv or executable paths on the wire
- fixed argv lists with server-derived values

`PATH` is set because the canonical network code resolves `ip`, `nft` and `conntrack` through `PATH`.

## `fixhub-egress.service`

```ini
[Unit]
After=network.target
Before=fixhub-netd.service

[Service]
User=root
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
RestrictSUIDSGID=yes
ReadWritePaths=/var/run
ExecStartPre=/sbin/ip addr replace 10.200.0.1/32 dev lo
WorkingDirectory=/opt/fixhub/backend
ExecStart=/opt/fixhub/backend/.venv/bin/python -m app.sandbox.egress serve
Restart=always
```

Normal hardening **is** safe here: the process binds two ports and runs threads, no privileged children. `ExecStartPre` is idempotent (`addr replace`), so a restart on a host that already has the address succeeds.

Binding port 53 requires root; this is why the egress service is separate from the API rather than spawned by it.

## `10-netd.conf` (API and worker)

```ini
[Unit]
Requires=fixhub-netd.service fixhub-egress.service
After=fixhub-netd.service fixhub-egress.service

[Service]
Environment=FC_NETD_SOCKET=/run/fixhub-netd.sock
```

It **only** adds the socket path and ordering. It never grants capabilities, sudo rules or file modes that would weaken the sandbox. `User=fixhub` and `NoNewPrivileges=true` on the base unit stay as they are.

Install it for both units:

```text
/etc/systemd/system/fixhub-api.service.d/10-netd.conf
/etc/systemd/system/fixhub-worker.service.d/10-netd.conf
```

`provision-host.sh` does this automatically.

## `10-security.conf` and the cookie runbook

### Why it exists

`app/main.py::_enforce_production_guards` refuses `ENV=staging` and `ENV=prod` unless `AUTH_COOKIE_SECURE=1`, and `app/api/auth.py` uses the same setting to set the `Secure` cookie flag. A deployed HTTPS app must never issue a cookie that could travel over plain HTTP.

If the service crash-loops with:

```text
RuntimeError: refusing staging startup with insecure auth cookie (set AUTH_COOKIE_SECURE=1)
```

the guard is working; the deployed process is missing the setting.

### Why a drop-in, not an edit

The base `fixhub-api.service` is host-managed and not tracked, so the repository adds a drop-in rather than overwriting the unit. The base unit reads `backend/.env` through `EnvironmentFile=`, and systemd gives `EnvironmentFile=` precedence over `Environment=`. The drop-in therefore appends a **second, later** `EnvironmentFile=`:

```ini
[Service]
Environment=AUTH_COOKIE_SECURE=1
EnvironmentFile=/etc/fixhub/api-security.env
```

systemd reads multiple `EnvironmentFile=` entries in order, later wins, so `/etc/fixhub/api-security.env` overrides `backend/.env` for this setting. `Environment=` remains as defence in depth.

### Apply

```bash
cd /home/ubuntu/Fixhub
git pull
sudo python3 infra/systemd/install_api_security.py
```

The installer is idempotent and:

1. verifies `fixhub-api.service` exists
2. writes `/etc/fixhub/api-security.env` (root, `0600`) with `AUTH_COOKIE_SECURE=1`
3. installs the drop-in to `/etc/systemd/system/fixhub-api.service.d/10-security.conf`
4. runs `systemctl daemon-reload`
5. checks the merged `EnvironmentFile=` order and **fails unless the security file is read last**
6. restarts only `fixhub-api`
7. verifies the **running** process has `AUTH_COOKIE_SECURE=1` (reads `/proc/<MainPID>/environ`) and that `http://127.0.0.1:8000/health` returns 200
8. retries transient startup states for up to 30 seconds; a readable wrong value fails immediately

It exits non-zero rather than claiming success, and never edits the base unit, the worker, the database, migrations or Firecracker configuration.

### Verify

```bash
systemctl status fixhub-api --no-pager
sudo tr '\0' '\n' < /proc/$(systemctl show -p MainPID --value fixhub-api)/environ | grep AUTH_COOKIE_SECURE
curl -fsS http://127.0.0.1:8000/health
```

The `/proc` check must print `AUTH_COOKIE_SECURE=1`. Do not treat the service as fixed until it does.

### If verification fails

| Message | Meaning | Action |
| --- | --- | --- |
| `environment is not readable` | Process exited or had not exec'd yet | Installer retries 30 s; then check `systemctl status` and the journal |
| `has AUTH_COOKIE_SECURE=0, expected 1` | systemd really started with the old value | Inspect the merged unit, `daemon-reload`, restart, re-run |
| `EnvironmentFile` order hint | Another drop-in (e.g. `20-*.conf`) sorts later | Rename this drop-in so it sorts later and re-run |

```bash
systemctl show fixhub-api -p EnvironmentFiles
systemctl cat fixhub-api --no-pager | grep -E 'EnvironmentFile|Environment='
```

### Rollback

```bash
sudo rm /etc/systemd/system/fixhub-api.service.d/10-security.conf
sudo rm -f /etc/fixhub/api-security.env
sudo systemctl daemon-reload
sudo systemctl restart fixhub-api
```

Removing the drop-in while `ENV=staging|prod` makes the startup guard refuse to boot again unless another source sets `AUTH_COOKIE_SECURE=1`.

## Restart order

`deploy.sh` restarts in dependency order:

```text
fixhub-egress → fixhub-netd → fixhub-worker → fixhub-api
```

A netd restart also restarts api and worker, because their tracked drop-ins `Require=` it.

## Common operations

```bash
sudo systemctl status fixhub-api fixhub-worker fixhub-netd fixhub-egress --no-pager
sudo journalctl -u fixhub-api -n 200 --no-pager
sudo journalctl -u fixhub-netd -n 100 --no-pager
sudo systemctl restart fixhub-worker          # safe: drains current job
sudo systemctl daemon-reload                  # after changing any unit/drop-in
```

## Verification of delegation

```bash
sudo -u fixhub FC_NETD_SOCKET=/run/fixhub-netd.sock \
  python3 -c "from app.sandbox import netd_client as c; print(c.probe())"
```

Expected: a dict with the daemon's capability report. `NetdError` means the socket is absent, the peer uid is not allowed, or the daemon is down.

## Next

- [Production deployment](production-deployment.md)
- [Firecracker host setup](firecracker-host-setup.md)
- [Monitoring and logging](../operations/monitoring-and-logging.md)
