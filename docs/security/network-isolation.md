# Network isolation

Firecracker performs **no** packet filtering. Every policy described here is enforced on the host by `backend/app/sandbox/net.py` and `backend/app/sandbox/egress.py`. Environment variables and prompt instructions are not controls.

## Address plan

| Pool | Range | Carve | Purpose |
| --- | --- | --- | --- |
| Host service | `10.200.0.1/32` on `lo` | single address | SNI proxy `:8443` and DNS stub `:53` bind here |
| Guest link | `10.201.0.0/16` | per task `/30` | TAP gateway `.1`, guest `.2` |
| veth link | `10.202.0.0/16` | per task `/31` (RFC 3021) | host end even, netns end odd |

Per-task `/30`s exist because identical guest IPs across tasks make host return routes ambiguous and conntrack tuples collide. The `/31` pool is separate, so a link address never collides with a guest subnet.

Names are derived from the task id: netns `fixhub-t<id>`, TAP `ft<id>`, veth `vh<id>`/`vg<id>`. Overlong names are refused rather than truncated into a collision.

## Packet path

```mermaid
flowchart LR
  G["guest 10.201.x.y/30"] -->|"default via TAP gw"| T["TAP ft&lt;id&gt;"]
  T --> VG["veth vg&lt;id&gt;"]
  VG --> VH["veth vh&lt;id&gt; (root ns)"]
  VH --> PRE["nft prerouting<br/>mark 0x1 + DNAT :443"]
  PRE --> IN["nft INPUT (local delivery)<br/>marked proxy + stub DNS only<br/>then drops"]
  PRE --> FWD["nft FORWARD (onward routing)<br/>zero accepts, then drops"]
  IN --> EGR["fixhub-egress<br/>10.200.0.1:8443 / :53"]
```

Two subtleties that the code comments call out:

1. **Rules match the veth-host device, not the TAP.** nft runs in the default namespace; the TAP name exists only inside the task netns. Matching the TAP would silently match nothing.
2. **DNAT to a local address hits INPUT, not FORWARD.** Enforcement therefore exists on both hooks: INPUT guards host-local delivery, FORWARD guards anything routed onward.

## What is allowed

All TCP 443 from the guest is redirected to the host SNI proxy, which allowlists by hostname:

```text
github.com, api.github.com, codeload.github.com,
objects.githubusercontent.com, pypi.org,
files.pythonhosted.org, registry.npmjs.org
```

(default `FC_EGRESS_ALLOWLIST`, comma-separated suffixes; operators may extend it)

DNS goes only to the host stub at `10.200.0.1:53`, which answers allowlisted names and returns nothing for the rest.

## What is blocked

| Target | Where |
| --- | --- |
| `169.254.169.254/32` (cloud metadata) | INPUT and FORWARD drops |
| `10.0.0.0/8` (covers sibling guest `/16` and link pool) | both |
| `172.16.0.0/12`, `192.168.0.0/16`, `127.0.0.0/8` | both |
| Direct DNS (any port 53 not to the stub) | both |
| All IPv6 (v1) | both |
| Residual TCP 443 not redirected | FORWARD drop |
| Unmarked direct connections to the proxy port | INPUT drops |
| Any other host-local service | INPUT catch-all drop |

There is deliberately **no** generic `established,related` accept on either hook. A stale conntrack entry therefore authorizes nothing. `conntrack -D` on setup/teardown exists only to avoid dead-tuple collisions for legitimate new flows; the boundary does not depend on it.

The INPUT chain also has no base-chain drop policy (that would affect all host input); every rule is `iifname`-qualified and the chain ends in an explicit catch-all drop scoped to that interface.

## Privilege boundary

The API and worker cannot run `ip`, `nft`, `sysctl`, `conntrack` or the jailer. They send typed operations to `fixhub-netd`:

| Op | Effect |
| --- | --- |
| `probe` | Daemon liveness + capability report |
| `setup` | Create netns/TAP/veth/routes/nft for one task |
| `teardown` | Remove them for one task |
| `prepare-jail` / `finalize-jail` | Jail directory creation, chown, staging handoff |
| `spawn-jailer` | Spawn the jailer with derived argv and bounded resources |
| `grant-vsock` | Allow the per-VM vsock device |
| `destroy-jail` | Remove the jail tree |

Wire schema: `{op, task_id}` plus, for `spawn-jailer`, three bounded scalars (`vcpu` 1–16, `mem_mib` 128–16384, `pids_max` 16–4096). Everything else is derived server-side.

Authentication: `SO_PEERCRED` — only the configured API uid is served. No `shell=True`, no argv over the wire, no executable paths over the wire.

`setup`/`teardown` call the *same* `net.ensure_isolation` / `net.destroy_isolation` functions in-process, so delegated and direct modes cannot drift.

## Activation

```text
delegation active  ⟺  FC_NETD_SOCKET set  AND  process is not root  AND  FC_NETD_DIRECT != 1
```

| Context | Behaviour |
| --- | --- |
| Deployed API/worker (`fixhub` user, socket set) | Delegated |
| Laptop dev / pytest (socket unset) | Direct execution (requires root for net ops, which is why dev uses the `host` backend) |
| Root manual run with socket set | Direct (explicitly allowed for debugging) |
| Delegation active but daemon down | `NetdError` → `SandboxBlockedError` → task `BLOCKED` (fail closed) |

Teardown stays best-effort and never raises; a leaked namespace is reclaimed by the next destroy pass.

## Egress daemon

`fixhub-egress` is its own root systemd unit and binds the two privileged ports:

- `10.200.0.1:8443` — TLS SNI proxy. It snoops the ClientHello, extracts SNI, checks the allowlist, then splices bytes. It does not terminate TLS.
- `10.200.0.1:53` — UDP DNS stub. Answers allowlisted names from an upstream resolver and returns NXDOMAIN (or nothing) otherwise.

`FC_EGRESS_PROXY_ADDR`, `FC_EGRESS_PROXY_PORT`, `FC_DNS_STUB_ADDR` configure these. `ensure_available()` is probe-only: if the service is down it names the unit instead of forking a copy that could never bind `:53`.

Because the proxy works on SNI, a connection to an allowlisted **hostname** is permitted regardless of path. It is a hostname allowlist, not content inspection.

## What this does and does not prove

| Claim | Evidence |
| --- | --- |
| Rules have the right shape (veth match, mark order, catch-all, no policy, no bare `established`) | Unit tests inspect generated rules |
| Traffic is actually dropped | Only real-guest probes on a KVM host (`test_sandbox_firecracker.py`, probes 6–7, 17, 19). **Not run in public CI.** |
| Two VMs cannot reach each other | Probe 19 (concurrent boot, distinct subnets, mutual egress, no cross-talk) — KVM host only |
| No IPv6 escape | Rule presence asserted; not probed with a real IPv6 packet in committed results |

A mocked test never counts as filtering evidence. If you need certainty, run the KVM suite on your host.

## Known gaps

- **No rate limiting implemented in `net.py`.** Firecracker's own `rx/tx_rate_limiter` and `tc` are mentioned in comments as available, but no code sets them.
- **No IPv6 support** (dropped entirely, which is safe but means IPv6-only destinations fail).
- **No content inspection.** Allowed hostnames can carry data in paths.
- **Allowlist is per-deployment, not per-task.** Every task gets the same policy.

## Next

- [Sandbox security](sandbox-security.md)
- [Firecracker networking](../infrastructure/firecracker-networking.md)
- [Threat model](threat-model.md)
