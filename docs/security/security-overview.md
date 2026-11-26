# Security overview

FixHub runs untrusted repository code and holds powerful credentials. This page lists the controls that exist in this tree, with the file that implements each. Controls that were only ever intended are listed separately at the end.

## Control inventory

| # | Control | Implementation | Enforced by |
| --- | --- | --- | --- |
| 1 | Opaque server-side sessions | `api/auth.py::_issue_session`, `api/deps.py::get_current_user` | Database row with SHA-256 token hash, expiry and revocation |
| 2 | `HttpOnly` + `SameSite` + `Secure` cookie | `api/auth.py` | Browser + `AUTH_COOKIE_SECURE=1` guard in deployed envs |
| 3 | Same-origin CSRF check | `api/deps.py::_csrf_ok`, `require_csrf` | `Origin` header compared to `Host` on every mutation |
| 4 | Password hashing | `argon2-cffi`, `PasswordHasher` | Argon2id with library defaults |
| 5 | Login rate limiting | `api/ratelimit.py`, `login_attempts` table | Buckets keyed by email and by hashed client IP |
| 6 | Account non-enumeration | `api/auth.py::login` | Identical 401 for unknown email and wrong password |
| 7 | Ownership scoping on every resource | `api/deps.py::require_owned_task`, `require_owned_repository_by_name` | 404 for both missing and foreign rows |
| 8 | Admin-only operational routes | `api/deps.py::require_admin` | `users.is_admin` |
| 9 | Social login state integrity | `api/auth_social.py` | HMAC-signed state + `HttpOnly` binding cookie + nonce + PKCE S256 |
| 10 | Google token verification | `api/auth_social.py` | RS256 JWKS, issuer, audience, expiry, nonce, verified email |
| 11 | GitHub install ownership | `github/install.py::installation_verified_for_user` | Live `GET /user/installations` + per-user repo listing |
| 12 | Webhook signature | `github/webhook.py::verify_signature` | HMAC-SHA256 over the raw body |
| 13 | Webhook replay protection | `webhook_deliveries` unique + `received` state | Durable inbox before effects |
| 14 | Path jail | `agent/paths.py::resolve` | Rejects absolute, `~`, drive letters, `..` escapes, NUL |
| 15 | Sensitive-file denial | `agent/paths.py::is_sensitive`, `api/ide.py::_SENSITIVE` | `.env*`, `.git/*`, `*.pem`, `*.key`, `secret`/`token`/`credentials` |
| 16 | Command denylist | `sandbox/sandbox.py::_check_allowed` | Blocks `rm -rf /`, `mkfs`, `dd`, `shutdown`, fork bombs, `curl\|sh`, `ssh`, `> /dev/sd*` |
| 17 | Environment scrubbing | `sandbox/sandbox.py::_scrubbed_env` | Drops `LLM_API_KEY`, `GITHUB_APP_PRIVATE_KEY`, `GITHUB_TOKEN`, `GH_TOKEN` |
| 18 | Secret redaction | `sandbox/sandbox.py::register_secret` / `redact` | Per-task installation token removed from all output |
| 19 | Output bounding | `agent/tools.py::_cap`, `TOOL_OUTPUT_MAX_BYTES` | 20 000-byte cap with explicit truncation note |
| 20 | Credential encryption at rest | `llm/crypto.py` | Fernet under `FIXHUB_CREDENTIAL_ENCRYPTION_KEY`, versioned key rotation |
| 21 | MicroVM isolation | `sandbox/firecracker.py` | Jailer, per-VM uid/gid, chroot, cgroups, overlay disk |
| 22 | Default-deny egress | `sandbox/net.py`, `sandbox/egress.py` | netns, nft, SNI proxy, DNS stub |
| 23 | Tokenless guest checkout | `sandbox/guest_agent.py::strip_token_from_git_config` | `.git` never enters the guest |
| 24 | Privilege separation | `infra/firecracker/fixhub-netd.py` | Root daemon, typed ops, `SO_PEERCRED` |
| 25 | Deploy-time secret handling | `infra/deploy/deploy.sh`, `install_api_security.py` | `/etc/fixhub/*.env` root-owned 0600; live env verified |
| 26 | Fail-closed startup | `main.py::_enforce_production_guards` | Refuses to boot a deployed env without the invariants |
| 27 | Branch collision guard | `tasks/service.py::_publish_task` | Fails loudly instead of last-writer-wins |
| 28 | CI weakening gate | `tasks/service.py::_ci_weakening_signal` | Blocks publishing a diff that disables CI |

## Trust model in one diagram

```mermaid
flowchart LR
  subgraph untrusted["Untrusted"]
    CODE["repository code"]
    MODEL["LLM output"]
    WH["webhook payload"]
  end
  subgraph semi["Semi-trusted"]
    BROWSER["authenticated browser"]
  end
  subgraph trusted["Trusted"]
    API["API process<br/>User=fixhub, NoNewPrivileges"]
    WRK["worker process"]
    ROOT["fixhub-netd / egress<br/>root"]
  end

  WH -->|"HMAC verified, deduped"| API
  BROWSER -->|"session cookie + Origin check"| API
  MODEL -->|"tool calls, jailed"| WRK
  CODE -->|"executed only inside the microVM"| WRK
  WRK -->|"typed ops"| ROOT
```

The LLM is treated as untrusted input, not as an operator. Its output can only reach the eight tools, and those tools are jailed to one workspace.

## What is *not* claimed

These are honest gaps, not oversights in this document.

1. **No host-side validation gates.** `app/verify/gates.py` does not exist; earlier documentation claimed pinned ruff/pytest gates before every push. Only declared-edit verification, meaningful-change detection, the CI-weakening gate and real CI remain.
2. **No per-request CSRF token.** The check compares `Origin` to `Host`; requests without an `Origin` header (curl, server-to-server) pass. That is a deliberately minimal posture, not a token-based scheme.
3. **No RBAC beyond `is_admin`.** Two roles exist.
4. **No audit log of admin actions** beyond the task events and `llm_usage`.
5. **No secrets manager integration.** Values come from the environment; the deploy path writes root-owned env files.
6. **No signature verification on inbound GitHub *API* responses.** TLS is the only integrity control for outbound calls.
7. **No host filesystem sandbox for `SANDBOX_BACKEND=host`.** That backend is a subprocess jail (denylist + env scrub + tree kill) and is refused in `staging`/`prod` precisely because it is not a security boundary against hostile code.
8. **No packet-filtering proof from mocks.** nft rules are unit-tested for shape; whether they actually drop traffic is proven only by real-guest tests on a KVM host.

## Reporting

See [SECURITY.md](../../SECURITY.md). Report privately; do not open a public issue.

## Next

- [Threat model](threat-model.md)
- [Authentication and authorization](authentication-and-authorization.md)
- [Sandbox security](sandbox-security.md)
- [Network isolation](network-isolation.md)
- [Secrets and token handling](secrets-and-token-handling.md)
