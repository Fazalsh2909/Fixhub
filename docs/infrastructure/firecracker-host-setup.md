# Firecracker host setup

Firecracker does not run on Windows or macOS. All real-VM work happens on a dedicated Linux/KVM host: bare metal preferred, or a cloud instance with nested virtualisation enabled.

## 1. Host requirements

| Requirement | Detail |
| --- | --- |
| Architecture | x86_64 (or aarch64 with a matching guest kernel) |
| Kernel | 5.10 / 6.1 / 6.18 family, KVM module loaded |
| `/dev/kvm` | Present and read/write for the operator |
| Binaries | `firecracker` and `jailer` from the **same pinned release**, musl static |
| Packages | `iproute2`, `nft`, `conntrack`, `acl`, `e2fsprogs`, `curl`, `python3` |
| Layout | `/srv/firecracker/{kernel,rootfs,jails}` — root-owned; `jails/` mode 0750 `root:fixhub` |
| Service user | `fixhub`, unprivileged, `NoNewPrivileges=true` |

Check:

```bash
[ -r /dev/kvm ] && [ -w /dev/kvm ] && echo KVM-OK
```

`jails/` must be root-owned and **not group-writable**, but group-traversable: the unprivileged API stages files into per-task directories it owns, and the jailer treats its inputs as trusted. A mode of 0700 blocks that traversal; a world-writable directory breaks the jailer's trust assumption.

## 2. Artifacts

```bash
sudo bash infra/firecracker/build-rootfs.sh
```

Produces `/srv/firecracker/rootfs/base.ext4` plus a `.sha256` sidecar. Place the kernel at `/srv/firecracker/kernel/vmlinux`. Record checksums with every build.

Production boot verifies artifacts through `backend/app/sandbox/images.py::verify_artifacts()` and refuses to start when a file is missing or empty.

## 3. One-time provisioning

```bash
sudo bash infra/firecracker/provision-host.sh
# non-default checkout path:
sudo REPO_DIR=/srv/fixhub bash infra/firecracker/provision-host.sh
```

Idempotent. It:

1. installs `conntrack`
2. creates the `fixhub` user if missing
3. installs `/usr/local/sbin/fixhub-netd` (root-owned, 0755 — writable only by root)
4. installs and enables `fixhub-netd.service` and `fixhub-egress.service`
5. drops `10-netd.conf` into the API and worker units (adds only `FC_NETD_SOCKET` and ordering; keeps `User=fixhub` and `NoNewPrivileges=true`)
6. starts everything

It never grants capabilities, sudo rules, or weaker file modes.

## 4. Restart and verify

```bash
sudo systemctl restart fixhub-api fixhub-worker
sudo systemctl status fixhub-netd fixhub-egress fixhub-api fixhub-worker --no-pager
```

Expected state:

```bash
id fixhub
ls -l /run/fixhub-netd.sock /usr/local/sbin/fixhub-netd
# socket: srwxrwx--- root fixhub
# helper: -rwxr-xr-x root root
stat -c '%a %U %G' /usr/local/sbin/fixhub-netd      # 755 root root
sudo systemctl is-active fixhub-netd fixhub-egress  # active / active
```

Functional checks, run as the service user with no root and no VM boot:

```bash
sudo -u fixhub FC_NETD_SOCKET=/run/fixhub-netd.sock \
  python3 -c "from app.sandbox import netd_client as c; print(c.probe())"

sudo -u fixhub FC_NETD_SOCKET=/run/fixhub-netd.sock \
  python3 -c "from app.sandbox import net as n; print(n.ensure_isolation(91099))"
sudo nft list chain inet fixhub_vm out_ft91099 | tail -3   # must end in a drop
sudo -u fixhub FC_NETD_SOCKET=/run/fixhub-netd.sock \
  python3 -c "from app.sandbox import net as n; n.destroy_isolation(91099); print('torn down')"
```

Real sandbox task (KVM host only):

```bash
FIXHUB_FIRECRACKER_TEST=1 FC_REQUIRE_KVM=1 \
  python -m pytest backend/tests/test_sandbox_firecracker.py -q
```

Both flags make missing KVM, binaries or images **fail** rather than skip. Without them the module skips cleanly, which is why public CI does not run it.

## 5. Logs

```bash
sudo journalctl -u fixhub-api -u fixhub-worker -n 200 --no-pager
sudo journalctl -u fixhub-netd -n 200 --no-pager     # one line per op: op/task/peer/ok
sudo journalctl -u fixhub-egress -n 100 --no-pager
```

## 6. Rollback of privilege delegation

```bash
sudo systemctl disable --now fixhub-netd.service fixhub-egress.service
sudo rm -f /usr/local/sbin/fixhub-netd \
  /etc/systemd/system/fixhub-netd.service \
  /etc/systemd/system/fixhub-egress.service \
  /etc/systemd/system/fixhub-api.service.d/10-netd.conf \
  /etc/systemd/system/fixhub-worker.service.d/10-netd.conf
sudo systemctl daemon-reload
```

Then unset `FC_NETD_SOCKET` and run the API/worker as root — which is **not recommended** and defeats the privilege boundary. Rolling back delegation is a debugging measure, not a supported production posture.

## 7. Workspace ownership and the publish path

This section exists because two production incidents (tasks #70 and #71) failed at `git add` with `open("CONTRIBUTING.md"): Permission denied`, after an agent edit to `.github/workflows/ci.yml` silently failed to reach the host workspace. Two independent causes, both fixed.

### 7.1 One identity for the whole workspace lifecycle

The worker (clone/sync) and the publisher share **one** unprivileged identity (`fixhub:fixhub`). Workspace modes are explicit, not umask-derived:

| Setting | Value | Meaning |
| --- | --- | --- |
| `WORKSPACE_DIR_MODE` | `0o770` (decimal env: `504`) | Group-traversable, group-writable directories |
| `WORKSPACE_FILE_MODE` | `0o644` | Group-readable files, owner-writable |

The atomic workspace writer preserves an existing file's mode on re-sync and applies the configured mode to new files.

Never run publishing as a different user than the worker. Never blanket `chown -R`/`chmod -R` a workspace as a workaround: fix the bits of the directory named by the error.

One-time migration for directories created before this fix (workspace dirs only, bounded depth, never the checkout or rootfs):

```bash
sudo find /srv/fixhub/workspaces -maxdepth 2 -type d -exec chmod 2770 {} +
sudo find /srv/fixhub/workspaces -maxdepth 2 -type f -name '*.py' -exec chmod 0644 {} +
sudo chgrp -R fixhub /srv/fixhub/workspaces
```

The preflight logs path + uid/gid + mode for anything unreadable; that message is the whole diagnosis.

### 7.2 `safe.directory` is never the fix

A `git add` failing with `Permission denied` on a **workspace file** is not a "dubious ownership" case. `git config --global --add safe.directory` does nothing for file-level EACCES and only hides the misconfiguration. Do not add FixHub workspace paths to `safe.directory`; fix the mode the preflight names.

### 7.3 The required rootfs rebuild

The manifest and raw-read contract live in the guest agent baked into the image. After deploying a backend that expects them:

1. deploy the backend
2. `sudo bash infra/firecracker/build-rootfs.sh` and update `FC_ROOTFS_IMAGE` checksums
3. `sudo systemctl restart fixhub-worker fixhub-api`

Until the rebuild lands, a Firecracker task fails with `guest agent does not support the 'manifest' op — Rebuild the guest image …`. That is deliberate fail-closed behaviour; there is no silent fallback.

### 7.4 Publish gating added with the fix

- `sync_guest_to_host` is manifest-based and fail-closed (any single-file failure fails the whole sync).
- Deletions reconcile only against the last fully verified snapshot.
- `_verify_declared_edits` requires every declared edit to appear in host `git status`.
- `workspace_preflight` runs before `git add` and proves the identity can open each target file and write `.git/index`.

## 8. Windows and macOS development

1. Develop with `SANDBOX_BACKEND=host` (the default).
2. `pytest backend/tests/test_sandbox_backend.py` runs everywhere (63 test functions, no KVM).
3. Real-VM tests run only on a KVM host with both env flags.
4. Under the `firecracker` backend, provisioning fails closed on Windows with an explicit message instead of falling back.

## Next

- [Firecracker architecture](firecracker-architecture.md)
- [Firecracker networking](firecracker-networking.md)
- [systemd services](systemd-services.md)
