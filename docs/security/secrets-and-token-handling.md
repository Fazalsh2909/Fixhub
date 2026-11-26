# Secrets and token handling

Every secret FixHub needs, where it lives, how it is protected, and how to rotate it.

## Inventory

| Secret | Storage | Protection | Rotation |
| --- | --- | --- | --- |
| `GITHUB_APP_PRIVATE_KEY` / `_PATH` | PEM file, or env | `.gitignore`, `.dockerignore`, read-only mount, root-owned on the server | Update the App key in GitHub, replace the file, restart |
| `GITHUB_APP_CLIENT_SECRET` | env | never sent to the browser | Regenerate in the App settings |
| `GITHUB_WEBHOOK_SECRET` | env | HMAC only | Change in both places at once |
| `FIXHUB_CREDENTIAL_ENCRYPTION_KEY` | env | decrypts `llm_credentials` + `github_authorizations` + social state | See [rotation](#master-key-rotation) |
| User LLM keys | `llm_credentials.encrypted_secret` | Fernet | Per-user via the API |
| User GitHub tokens | `github_authorizations.encrypted_user_token` | Fernet | Re-authorize on GitHub |
| Session tokens | cookie only; hash in `user_sessions` | SHA-256 at rest, `HttpOnly` cookie | Logout revokes |
| Installation tokens | memory only | short-lived, registered for redaction | Minted per operation |
| Database password | `DATABASE_URL` | env / root-owned env file | Database-side |
| `AUTH_COOKIE_*` | env | not secret, but security-relevant | — |

Nothing in this list is committed. `.gitignore` excludes `.env`, `*.pem`, `*.key`, `*.db`; `backend/.dockerignore` keeps them out of images.

## Encryption at rest

`backend/app/llm/crypto.py` wraps Fernet (`cryptography`).

```text
version "v1" + Fernet token  → stored in the *_encrypted_* column
```

| Setting | Role |
| --- | --- |
| `FIXHUB_CREDENTIAL_ENCRYPTION_KEY` | Encrypts new values; decrypts current values |
| `FIXHUB_CREDENTIAL_ENCRYPTION_KEY_PREVIOUS` | Decrypts only, during rotation |

Generate a key:

```bash
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

A deployed environment refuses to start without a current key. A wrong key produces a decryption error at use time, which surfaces as a `BLOCKED` task (credential unavailable), not as a crash loop.

## Master-key rotation

```mermaid
sequenceDiagram
  participant O as Operator
  participant API
  participant DB

  O->>API: set new CURRENT, move old to PREVIOUS, restart
  O->>API: POST /api/llm/credentials/rotate (admin)
  API->>DB: read every credential (decrypt with CURRENT or PREVIOUS)
  API->>API: verify each decrypts under the NEW key
  API->>DB: write all rows re-encrypted (single transaction)
  alt any failure
    API->>DB: rollback — all rows remain under the old key
  end
  API-->>O: {rotated, already_current, total, by}
  O->>API: remove PREVIOUS, restart
```

Properties:

- The response contains counts only, never secrets.
- All rows move in one transaction; a mid-batch failure leaves a consistent, readable state.
- The old key is superseded, never deleted by the tool. Keep it offline until the next rotation, then destroy it.
- The endpoint is admin-only and CSRF-checked, and records who ran it (`by`).

Social-login state uses a key derived from the current master key (`sha256("fixhub-social-oauth|" + key)`), so a rotation invalidates in-flight OAuth states (10-minute lifetime) but nothing durable.

## Runtime redaction

Two independent mechanisms:

1. **Registration** — before a clone or publish, the task's installation token is passed to `sandbox.register_secret`. `sandbox.redact()` replaces every occurrence in tool output, command results, event payloads and error strings.
2. **URL sanitisation** — `repo/workspace.py::redact_url_credentials` strips `user:pass@` from URLs before logging, so a clone URL in a traceback does not carry a token.

`agent/tools.py::_cap()` calls `redact()` **before** truncation, so a token split across the truncation boundary cannot survive as a partial match.

## What is never logged or stored

| Never stored | Where it would have leaked |
| --- | --- |
| Raw session token | Only in the `HttpOnly` cookie |
| Password or hash | Hash in `users.password_hash`; never in events, logs or task context |
| Installation token | Only in the clone URL and the publisher's memory |
| LLM API key plaintext | `key_hint` (a short suffix) is all the UI sees |
| GitHub user token | Encrypted column only |
| Provider request/response bodies | Not persisted; only counts and error categories in `llm_usage` |
| Chain-of-thought | Never requested into storage; `task_events` holds tool calls only |

Tool event payloads are additionally truncated at 4000 characters at write time, which bounds accidental spill.

## Deployment-time secret files

The deploy path never puts secrets in git.

| File | Owner / mode | Contents |
| --- | --- | --- |
| `<repo>/backend/.env` | service owner | Runtime configuration, including keys |
| `/etc/fixhub/api-security.env` | root, `0600` | `AUTH_COOKIE_SECURE=1` |
| `/etc/fixhub/deploy.env` | root, `0600` | Deploy tuning (`DRAIN_TIMEOUT_S`, `PUBLIC_HEALTH_URL`, `UV_BIN`) |

`install_api_security.py` writes the security env file, installs the drop-in, reloads systemd, verifies the **live process** environment via `/proc/<MainPID>/environ`, and only then declares success. See [systemd services](../infrastructure/systemd-services.md).

`deploy.sh` never prints a secret and never rewrites `backend/.env`.

## Development vs production

| Setting | Development | Production |
| --- | --- | --- |
| `AUTH_COOKIE_SECURE` | `0` | `1` (guard-enforced) |
| `FIXHUB_CREDENTIAL_ENCRYPTION_KEY` | optional (dev fallback exists for OAuth state only) | required (guard-enforced) |
| Secrets source | `.env` | `.env` + root-owned systemd env files |
| Private key | local PEM file | read-only mounted PEM, root-owned |

The dev fallback key is a process-local random value; it cannot weaken a deployed environment because a deployed environment will not boot without a real key.

## Checklist before going live

- [ ] `FIXHUB_CREDENTIAL_ENCRYPTION_KEY` generated and stored in the secret manager
- [ ] `GITHUB_APP_PRIVATE_KEY_PATH` points at a root-owned, non-world-readable PEM
- [ ] `GITHUB_WEBHOOK_SECRET` matches GitHub exactly
- [ ] `AUTH_COOKIE_SECURE=1` verified in the live process environment
- [ ] `backend/.env` is not world-readable (`chmod 600`)
- [ ] No secret appears in `git log`, images, or task events

## Next

- [Authentication and authorization](authentication-and-authorization.md)
- [LLM providers](../integrations/llm-providers.md)
- [Production deployment](../infrastructure/production-deployment.md)
