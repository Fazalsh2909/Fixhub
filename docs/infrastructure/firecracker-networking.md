# Firecracker networking

Per-VM network isolation, enforced entirely on the host. Implementation: `backend/app/sandbox/net.py` (1035 lines), `backend/app/sandbox/egress.py`, `backend/app/sandbox/netd_client.py`, `infra/firecracker/fixhub-netd.py`.

## Topology

```mermaid
flowchart TB
  subgraph rootns["root namespace"]
    LO["lo: 10.200.0.1/32"]
    EGR["fixhub-egress<br/>:8443 proxy / :53 DNS"]
    VH["vh&lt;id&gt; (veth host end)"]
    NFT["inet fixhub_vm<br/>pre_* / out_* / in_*"]
  end
  subgraph taskns["netns fixhub-t&lt;id&gt;"]
    VG["vg&lt;id&gt; (veth ns end)"]
    TAP["ft&lt;id&gt; TAP"]
    DEF["default via link-host dev vg"]
  end
  subgraph guest["microVM"]
    G["guest 10.201.x.y/30<br/>gw 10.201.x.(y-1)"]
  end

  G --> TAP --> VG --> VH --> NFT --> EGR
  LO --- EGR
```

## Address pools

| Pool | Range | Carve | Addresses |
| --- | --- | --- | --- |
| Host service | `10.200.0.1/32` | one, on `lo` | proxy/DNS bind here |
| Guest | `10.201.0.0/16` | 16384 × `/30` | `.0` net, `.1` TAP gateway, `.2` guest, `.3` unused |
| veth link | `10.202.0.0/16` | 32768 × `/31` | even = root ns, odd = task ns |

`guest_addrs(task_id)` and `link_addrs(task_id)` are pure functions of the task id, which is why they are unit-testable without root.

Per-task guest subnets exist because identical guest IPs across tasks make host return routes ambiguous (ECMP splits replies) and conntrack tuples collide. `_assert_subnet_free` refuses a boot that would reuse a live subnet.

## Interfaces

| Interface | Namespace | Role |
| --- | --- | --- |
| `ft<id>` | task netns | TAP; guest's default gateway |
| `vg<id>` | task netns | veth end inside the netns |
| `vh<id>` | root ns | veth end in the root namespace; **this** is what nft rules match |

Interface names use the full task id. A name that would exceed the kernel limit is refused rather than truncated into a potential collision.

## Routing

Inside the task netns:

- `10.201.x.1/30 dev ft<id>` (TAP gateway)
- `10.202.y.0/31` on `vg<id>`
- `10.200.0.1/32 dev vg<id>` (so the permanent neighbour entry for the service IP is its real resolution)
- `default via <link-host> dev vg<id>` — one default route, exactly

In the root namespace:

- `10.200.0.1/32` on `lo` (created idempotently with `addr replace`, never torn down per task)
- `<guest-net>/30 dev vh<id>` (return path)
- permanent neighbour entries pinning the guest IP and the service IP

The default route is **transport, not permission**: it lets guest packets for public destinations reach the root namespace, where nft decides. Setup refuses boot unless the default is exactly the intended one.

## nftables

Table `inet fixhub_vm`, three per-task chains.

### `pre_<id>` (prerouting)

1. Match TCP 443 arriving on `vh<id>`.
2. Set mark `0x1` (proves the packet passed the redirect).
3. DNAT to `10.200.0.1:8443`.

The mark is re-applied to every guest→proxy packet because the guest socket stays bound to `public-ip:443`; the persistent `ct status dnat` proof is also accepted.

### `in_<id>` (input)

Accepts, in order, then drops:

- marked proxy traffic bound to exactly `10.200.0.1:8443` (or `ct status dnat` proven)
- DNS to `10.200.0.1:53`
- **drops:** `169.254.169.254/32`, `10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`, `127.0.0.0/8`, direct DNS, IPv6, and an interface-scoped catch-all

No base-chain policy: a chain policy applies to the whole hook and would affect unrelated host input. Every rule is `iifname`-qualified.

### `out_<id>` (forward)

Zero accepts. Drops the same target set plus residual TCP 443.

There is deliberately no `established,related` accept on either chain: a stale conntrack entry authorizes nothing. Conntrack flushing on setup/teardown exists only to avoid dead tuples blocking legitimate new flows, and a missing `conntrack` binary logs a warning without weakening the rules.

## Egress services

| Service | Port | Behaviour |
| --- | --- | --- |
| SNI proxy | `10.200.0.1:8443` | Reads the TLS ClientHello, extracts SNI, checks `FC_EGRESS_ALLOWLIST`, splices bytes. No TLS termination. |
| DNS stub | `10.200.0.1:53` | Answers allowlisted names from upstream; returns nothing otherwise (no DNS tunnelling). |

Both run in `fixhub-egress.service` as root (port 53 is privileged), separate from `fixhub-netd`.

`FC_EGRESS_ALLOWLIST` is a comma-separated list of host suffixes. Default:

```text
github.com, api.github.com, codeload.github.com, objects.githubusercontent.com,
pypi.org, files.pythonhosted.org, registry.npmjs.org
```

`github.com` is required for `git ls-remote`/clone; the others cover API, archive, LFS, and package installation. LLM provider endpoints are deliberately **not** in the allowlist: model calls happen on the host, never in the guest.

## Privilege delegation

| Setting | Effect |
| --- | --- |
| `FC_NETD_SOCKET=/run/fixhub-netd.sock` | Route privileged ops through the daemon |
| `FC_NETD_DIRECT=1` | Force direct execution (root debugging) |

Activation requires the socket variable **and** a non-root process. When delegation is active but the daemon is unreachable, `setup` raises `NetdError` → `SandboxBlockedError` → task `BLOCKED`. No host fallback.

`teardown` stays best-effort and never raises, so a destroyed task can still be cleaned up when the daemon is briefly unavailable (the next reaper pass retries).

## Verification inside `ensure_isolation`

The function does not assume its own commands worked. It reads back:

- each end holds exactly its own `/31`
- both permanent neighbour entries exist
- the task netns default route is the intended one
- the nft chains exist and end in the expected drop

A mismatch raises `NetworkIsolationError` and the VM never boots.

## Testing

| Layer | What it proves |
| --- | --- |
| Unit tests on `guest_addrs` / `link_addrs` / `_nft_rules` | Determinism, no collisions, rule shape, catch-all presence, no bare `established` |
| `tests/test_netd_boundary.py` (38 functions) | Typed-op boundary: unknown ops rejected, task id validation, no argv/path on the wire |
| `tests/test_sandbox_firecracker.py` (KVM only) | Real drops and real allowlisted egress; concurrent VMs isolated; survivor intact after one destroy |

`test_sandbox_firecracker.py` does **not** run in public CI (no KVM on hosted runners). Rule-shape tests are not evidence that packets are dropped.

## Troubleshooting

| Symptom | Check |
| --- | --- |
| Task `BLOCKED: network isolation failed` | `sudo nft list table inet fixhub_vm`; `ip netns list` |
| egress probe fails | `systemctl status fixhub-egress`; `ss -lntup \| grep -E '8443\|:53'` |
| guest cannot resolve | DNS stub down, or the name is not in `FC_EGRESS_ALLOWLIST` |
| `git clone` hangs in guest | `github.com` missing from the allowlist |
| subnet collision | `_assert_subnet_free` refused because another live task uses the same index; check leftover netns from a crashed run |
| leaked netns after crash | `sudo ip netns delete fixhub-t<id>`; the reaper normally handles it |

## Next

- [Network isolation](../security/network-isolation.md)
- [Firecracker architecture](firecracker-architecture.md)
- [systemd services](systemd-services.md)
