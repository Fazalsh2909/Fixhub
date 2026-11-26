# Sandbox security

FixHub executes repository-controlled code. Two backends exist, with very different security properties. Confusing them is the single biggest mistake a reader can make here.

| Backend | `SANDBOX_BACKEND=host` | `SANDBOX_BACKEND=firecracker` |
| --- | --- | --- |
| Isolation | Same kernel, same filesystem namespace | Separate kernel, chroot, per-VM uid/gid, cgroup, own netns |
| Hostile-code resistant | **No** | Designed to be |
| Allowed in `dev` | Yes (default) | Only on a KVM host |
| Allowed in `staging`/`prod` | **Refused at startup** | Required |
| Used for tests | Yes, the default suite | Only with `FIXHUB_FIRECRACKER_TEST=1` on KVM |

The startup guard is explicit:

```python
backend = str(getattr(settings, "SANDBOX_BACKEND", "host") or "host").strip().lower()
if backend != "firecracker":
    raise RuntimeError(f"refusing {label} startup on SANDBOX_BACKEND={backend!r} ...")
```

## The `host` backend

`backend/app/sandbox/sandbox.py` runs commands with `subprocess` in the workspace. It provides:

| Control | Implementation |
| --- | --- |
| Fixed cwd inside the workspace | `cwd` resolved and validated against the workspace root |
| Wall-clock timeout | `COMMAND_TIMEOUT_S` (180), enforced by process-group kill |
| Process-tree kill | `CREATE_NEW_PROCESS_GROUP` + `taskkill /F /T` on Windows, `killpg` on POSIX |
| Output cap | `TOOL_OUTPUT_MAX_BYTES` (20 000) |
| Environment scrub | Removes `LLM_API_KEY`, `GITHUB_APP_PRIVATE_KEY`, `GITHUB_TOKEN`, `GH_TOKEN` |
| Command denylist | `rm -rf /`, `mkfs`, `dd`, `shutdown`, `reboot`, fork bombs, `curl\|sh`, `wget\|sh`, `ssh`, `scp`, `> /dev/sd*` |
| Secret redaction | `register_secret` / `redact` for the task's installation token |

What it does **not** do: prevent reading arbitrary host files, prevent outbound network access, or prevent a determined process from escaping a denylist (a denylist of shell patterns is not a sandbox).

Use it for development and the fast test suite. Never expose it to untrusted repositories.

## The Firecracker backend

`backend/app/sandbox/firecracker.py` (2070 lines) boots a microVM per task via the official jailer.

```mermaid
flowchart TD
  A["provision(task_id, workspace)"] --> B["images.require_artifacts"]
  B --> C["net.ensure_isolation(task_id)"]
  C --> D["create jail dir"]
  D --> E["copy base rootfs → overlay.ext4"]
  E --> F["stage firecracker, vmlinux, overlay"]
  F --> G["spawn jailer<br/>uid/gid 100000+task%50000"]
  G --> H["configure API: kernel, rootfs, vsock, net"]
  H --> I["boot"]
  I --> J["wait for guest agent (vsock)"]
  J --> K["sync tokenless repo tree"]
  K --> L["ready"]
```

Layers of isolation:

| Layer | Detail |
| --- | --- |
| Separate kernel | The guest runs its own kernel; a workload cannot call host syscalls directly |
| Jailer chroot | Each VM runs in its own directory with only the files it needs |
| Per-VM identity | `uid = gid = 100000 + (task_id % 50000)` |
| Cgroups | `FC_GUEST_VCPU`, `FC_GUEST_MEM_MIB`, `FC_PIDS_MAX`; verified applied after spawn |
| Disposable disk | Immutable base rootfs + a per-task overlay capped by `FC_OVERLAY_MB` |
| Network namespace | One netns + TAP per task; no shared bridge |
| Default-deny egress | Host-enforced nft + SNI proxy (see [Network isolation](network-isolation.md)) |
| No `.git` in guest | Objects and refs stay on the host; the tree is copied without credentials |
| No secrets in guest | The vsock protocol takes no token parameter |

### Resource and lifetime controls

| Control | Setting | Default |
| --- | --- | --- |
| vCPUs | `FC_GUEST_VCPU` | 2 |
| Memory | `FC_GUEST_MEM_MIB` | 1024 |
| Disk cap | `FC_OVERLAY_MB` | 5120 |
| Guest processes | `FC_PIDS_MAX` | 256 |
| Boot timeout | `FC_BOOT_TIMEOUT_S` | 30 |
| vsock timeout | `FC_VSOCK_TIMEOUT_S` | 10 |
| VM max runtime | `FC_VM_MAX_RUNTIME_S` | 7500 |
| Owner heartbeat staleness | `FC_OWNER_STALE_S` | 900 |

`FC_VM_MAX_RUNTIME_S` must stay below `JOB_TIMEOUT_S` (9000) so the RQ kill — not a leaked VM — is what normally bounds work.

### Ownership and reaping

An owner file per task records host, worker, pid and a heartbeat. Reaping (`destroy_orphans`) requires a provably dead owner: stale heartbeat **and** no live database lease. Only the same host's worker process reaps. The API tier never does, because it cannot see another host's jails and would misjudge a live VM as orphaned.

### Cleanup

`destroy(task_id)` halts the VM, kills remaining processes, removes the jail tree and overlay, and tears down the network namespace and nft chains. Teardown is idempotent and never raises; a failed teardown is logged and the next `destroy_orphans` pass retries.

## Guest↔host protocol

`backend/app/sandbox/guest_agent.py` (host side) and `backend/app/sandbox/guest/agent.py` (guest side, baked into the rootfs).

| Op | Purpose |
| --- | --- |
| `exec` / `exec_shell` | Run a command, return exit code, stdout, stderr, duration |
| `read` | Read a file (text, or `mode=raw` base64 for byte-exact transfer) |
| `write` | Write a file |
| `list` | List a directory |
| `manifest` | Per-file relative path + size + sha256, with an explicit `truncated` flag |

Two details that were bug fixes, not design:

- `read` with `mode=raw` exists because a text read with `errors="replace"` silently rewrote bytes, making digest verification meaningless.
- `manifest` exists because tree listings dropped `.github/*`, so a workflow edit never reached the host — the published PR then contained the original file.

`strip_token_from_git_config` removes credentials from `.git/config` before transfer, so a guest snapshot cannot leak an installation token.

### Sync integrity

`sync_guest_to_host` is manifest-based and **fail closed**:

- Any single-file failure (guest refusal, digest mismatch, post-write verify failure, cap exceeded) fails the whole sync, naming the path and stage.
- Caps: `FC_SYNC_MANIFEST_MAX_FILES` (8000), `FC_SYNC_MAX_FILES` (2000), `FC_SYNC_MAX_BYTES` (10485760), `FC_SYNC_FILE_MAX_BYTES` (2000000).
- Deletions reconcile only against the last fully verified snapshot (`WORKSPACE_ROOT/.fixhub-sync/task-<id>.json`), never against a truncated manifest.
- After sync, `_verify_declared_edits` requires every agent-declared edit to appear in host `git status`; a miss produces `NEEDS_REVIEW` with the workspace preserved.

## What the guest never receives

- FixHub session tokens or cookies
- Database credentials
- LLM API keys (provider calls happen on the host)
- The GitHub App private key
- Installation tokens (clone happens on the host; only the working tree is copied)
- Other users' data
- Host filesystem access outside the jail
- The Firecracker API socket
- Docker sockets (none exist in this design)

The absence is structural: the guest protocol has no parameter that could carry a secret.

## Verified vs intended

| Claim | Status |
| --- | --- |
| Jailer boot, vsock exec, sync, destroy | Implemented; exercised by `test_sandbox_firecracker.py` on a KVM host only |
| nft rules drop metadata/RFC1918/IPv6/direct DNS | Implemented; rule *shape* unit-tested; actual drops proven only by real-guest probes |
| Two concurrent VMs get distinct subnets and no cross-talk | Implemented; probe 19 in the KVM suite |
| Guest cannot reach the LLM provider | Intended and structurally true (no credentials, allowlist excludes it); not probed in this repository's committed test run |
| Escape resistance against a kernel exploit | **Not claimed.** Shared host kernel. |

## Next

- [Network isolation](network-isolation.md)
- [Firecracker architecture](../infrastructure/firecracker-architecture.md)
- [Firecracker host setup](../infrastructure/firecracker-host-setup.md)
- [Threat model](threat-model.md)
