# Firecracker architecture

FixHub's production execution substrate is one Firecracker microVM per task, started through the official jailer. Docker is **not** the sandbox.

## Lifecycle

```mermaid
stateDiagram-v2
  [*] --> ArtifactsChecked
  ArtifactsChecked --> Isolated: net.ensure_isolation
  Isolated --> JailPrepared: jail dir + overlay + staged boot files
  JailPrepared --> Spawned: jailer spawn (per-VM uid/gid, cgroups)
  Spawned --> Booting: API boot config
  Booting --> Ready: guest agent answers on vsock
  Ready --> Synced: tokenless tree copied
  Synced --> Executing: agent tool calls
  Executing --> Synced: repeated sync + verify
  Synced --> Destroyed: destroy(task_id)
  Destroyed --> [*]
  ArtifactsChecked --> Failed: missing binary/kernel/rootfs
  Isolated --> Failed: isolation error
  Booting --> Failed: boot / vsock timeout
  Failed --> [*]
```

Any failure raises `SandboxBlockedError`. The task becomes `BLOCKED`; there is no fallback to the host subprocess backend.

## Jail layout

```text
<FC_CHROOT_BASE>/firecracker/task-<id>/root/
├── firecracker          # jailer copy of the binary
├── firecracker.pid      # pid file
├── api.socket           # explicit --api-sock /api.socket
├── vmlinux              # guest kernel
└── overlay.ext4         # writable copy of the base rootfs
```

Drive and kernel paths passed to the API are jail-relative (`./vmlinux`, `./overlay.ext4`). The host dials `<root>/api.socket` over the Unix socket to configure and boot. The jail root is root-owned and not world-writable; the per-task directory is chowned so the unprivileged API can stage files, while only the root daemon creates directories and spawns the jailer.

## Boot sequence

1. **Artifacts** — `images.require_artifacts()` verifies the firecracker binary, jailer binary, kernel and rootfs exist and are non-empty.
2. **Network isolation first** — `net.ensure_isolation(task_id)` creates the netns, TAP, veth, routes and nft rules. A failure here stops before any VM exists, so there is nothing to leak.
3. **Overlay** — the base rootfs is copied to `overlay.ext4`; the base is never written to, so one task cannot poison another.
4. **Staging** — binary, kernel, overlay and `firecracker.pid` are placed in the jail root.
5. **Spawn** — the jailer is executed with derived arguments: `--id`, `--exec-file`, `--uid/--gid` (100000 + task_id % 50000), `--chroot`, cgroup arguments, and resource limits. Under `FC_NETD_SOCKET` this happens inside `fixhub-netd`.
6. **Configure and boot** — the host talks to the Firecracker API socket: kernel image, cmdline (guest IP, gateway, vsock CID), root drive, network interface, vsock device, then `InstanceStart`.
7. **Wait for the guest agent** — bounded by `FC_BOOT_TIMEOUT_S`; a guest that does not answer is destroyed.
8. **Sync** — `sync_repo_to_guest` copies a tokenless working tree (no `.git`, credentials stripped from `.git/config`).

## Resource controls

| Control | Setting | Default | Enforcement |
| --- | --- | --- | --- |
| vCPUs | `FC_GUEST_VCPU` | 2 | jailer `--cgroup` + API machine config |
| Memory | `FC_GUEST_MEM_MIB` | 1024 | same |
| Process cap | `FC_PIDS_MAX` | 256 | `pids.max` |
| Disk | `FC_OVERLAY_MB` | 5120 | Overlay must fit; refused otherwise |
| Boot time | `FC_BOOT_TIMEOUT_S` | 30 | Host wait |
| vsock call | `FC_VSOCK_TIMEOUT_S` | 10 | Client timeout |
| VM lifetime | `FC_VM_MAX_RUNTIME_S` | 7500 | Overstay reaper |

`_verify_cgroup_applied` reads back the cgroup files after spawn, so a silently ignored limit is detected rather than assumed.

The resource triple is read **once** and used for both spawn and verification, so a config change mid-provision cannot produce a mismatch.

## vsock identity

Each VM gets a CID derived from the task id (`_cid_for`). The same value is used in the API's `/vsock` config and in every host `VsockClient` dial. A collision guard refuses to boot two live VMs that map to the same CID.

## Ownership and reaping

```text
owner.json  { host, worker, pid, pid_start, heartbeat, updated_at }
```

- Written **before** the jailer is spawned, so a crash leaves evidence.
- Touched on reuse.
- Reconciled with the database task lease.

`destroy_orphans()` destroys a VM only when the owner is provably dead: wrong host, dead pid, or stale heartbeat **and** no live DB lease. `FC_OWNER_STALE_S` (900) is the heartbeat threshold. A stale heartbeat alone never reaps a live-leased task.

Only the sandbox host's worker process runs the reaper. The API tier deliberately does not: it cannot see a foreign host's jails and would misjudge a live VM as orphaned. (An earlier version did run it in the API and this was a real bug.)

## VM reuse

`provision` returns an existing ready VM for the same task and re-syncs the repository tree, because a repair round re-clones the task branch and a CI checkout may have moved HEAD. A transfer failure on reuse is fail-closed, like the first sync.

## Destroy

`destroy(task_id)`:

1. send `SendCtrlAltDel` / kill the VMM pid
2. kill remaining processes in the jail
3. remove the jail tree and overlay
4. destroy the network namespace, TAP, veth, nft chains and routes (`net.destroy_isolation`)
5. clear the owner file and registry entry

Teardown is idempotent and never raises. A partial teardown is logged and retried by the next reaper pass. Only that task's objects are touched: the shared `10.200.0.1` loopback address, the shared nft table and other tasks' chains are never removed.

## Kernel and rootfs requirements

| Artifact | Requirement |
| --- | --- |
| `vmlinux` | Uncompressed, host architecture, with `CONFIG_VIRTIO_BLK`, `CONFIG_KVM_GUEST`, `CONFIG_ACPI`, `CONFIG_PCI` (and `CONFIG_VIRTIO_MMIO_CMDLINE_DEVICES` for the serial console) |
| `base.ext4` | Minimal Debian/Ubuntu with `python3`, `git`, `ripgrep`, `ca-certificates`, and `backend/app/sandbox/guest/agent.py` baked at `/opt/fixhub/agent.py` |

Build the rootfs with `infra/firecracker/build-rootfs.sh`. Its contract (pinned by `backend/tests/test_build_rootfs_script.py`):

1. works from any caller cwd (resolves the repo root from `BASH_SOURCE`)
2. mounts `/dev`, `/dev/pts`, `/proc`, `/sys` inside the chroot **before** any `apt-get`, and unwinds them in reverse
3. `DEBIAN_FRONTEND=noninteractive`
4. verifies `/dev/null` inside the chroot is a writable character device (1:3) before packages touch it
5. trap-based cleanup on `EXIT`/`INT`/`TERM` with lazy unmount fallback
6. promotes the finished image atomically (no cross-filesystem `mv` that can leave a partial `base.ext4`)

Rebuild the rootfs after any change to the guest agent. A stale guest image refuses the `manifest` op with an explicit "rebuild the guest image" error rather than silently using the old, broken sync.

## Symbols worth knowing

| Symbol | File | Role |
| --- | --- | --- |
| `provision` | `sandbox/firecracker.py` | Boot or reuse |
| `_spawn_jailer` | same | Jailer argv and spawn |
| `_configure_and_boot` | same | API configuration + start |
| `_wait_guest_agent` | same | Boot readiness |
| `sync_repo_to_guest` / `sync_guest_to_host` | same | Tree transfer both ways |
| `exec_in_guest` | same | Tool dispatch |
| `destroy` / `destroy_orphans` | same | Teardown and reaping |
| `jailer_cgroup_args` | same | cgroup argument construction |
| `_verify_cgroup_applied` | same | Post-spawn verification |
| `FirecrackerBackend` | same | Backend interface implementation |

## Next

- [Firecracker host setup](firecracker-host-setup.md)
- [Firecracker networking](firecracker-networking.md)
- [Sandbox security](../security/sandbox-security.md)
