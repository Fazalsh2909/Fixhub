# Authentication and authorization

Two concepts, one implementation each: `backend/app/api/deps.py` for both.

## Session model

Sessions are **opaque, server-side, and revocable**. No JWT is issued to browsers.

```mermaid
sequenceDiagram
  participant B as Browser
  participant API
  participant DB

  B->>API: POST /api/auth/login {email, password}
  API->>DB: SELECT user by email
  API->>API: argon2 verify
  API->>DB: INSERT user_sessions(token_hash, expires_at)
  API-->>B: Set-Cookie: fixhub_session=<32-byte token><br/>HttpOnly; SameSite=Lax; Secure(prod)
  B->>API: GET /api/tasks (cookie)
  API->>DB: SELECT session WHERE token_hash = sha256(token)
  API->>DB: SELECT user
  API-->>B: data
```

| Property | Value |
| --- | --- |
| Cookie name | `AUTH_COOKIE_NAME` (default `fixhub_session`) |
| Token | `secrets.token_urlsafe(32)` |
| At rest | SHA-256 hex in `user_sessions.token_hash` (unique) |
| Lifetime | `AUTH_SESSION_DAYS` (default 7) |
| Flags | `HttpOnly=true`, `path=/`, `SameSite` from `AUTH_COOKIE_SAMESITE` (default `lax`), `Secure` from `AUTH_COOKIE_SECURE` |
| Revocation | `revoked=1` on logout, or delete the row |
| Expiry check | aware UTC comparison; legacy naive rows assumed UTC |

Because the raw token exists only in the cookie, a database read does not yield a usable session.

### Password rules

- Hash: Argon2id via `argon2-cffi` (`PasswordHasher()` defaults).
- Minimum length: `AUTH_PASSWORD_MIN_LEN` (default 10).
- Email: normalised (trim + lowercase), regex-validated, max 255 characters.
- Signup with an existing email returns `409`.
- A user created by social login has `password_hash=""`; password login for that account fails rather than matching an empty hash.

### Login rate limiting

`backend/app/api/ratelimit.py` with the `login_attempts` table:

| Setting | Default |
| --- | --- |
| `LOGIN_MAX_ATTEMPTS` | 5 |
| `LOGIN_WINDOW_S` | 900 |
| `LOGIN_LOCKOUT_S` | 900 |

Buckets are keyed by email and by a **hashed** client IP (the raw IP is not stored). A locked bucket returns the same generic 401 as a wrong password, so the lockout is not an enumeration oracle. Successful login clears the email bucket.

## CSRF posture

```python
def _csrf_ok(request) -> bool:
    if request.method in ("GET", "HEAD", "OPTIONS"): return True
    origin = request.headers.get("origin", "")
    if not origin: return True
    return urlparse(origin).hostname == request.headers["host"].split(":")[0]
```

Applied through `require_csrf(request)` on every state-changing route: signup is exempt (no session yet); login uses rate limiting; logout, repository connect, task creation, run, cancel, cleanup, IDE save, terminal, chat, approve, credential writes and the CI-watch trigger all call it.

Characteristics:

- A cross-site forgery from a browser sends the attacker's `Origin` and is rejected with `403`.
- A request with **no** `Origin` (curl, server-to-server, `TestClient`) passes. This is intentional for scripted administration and tests, and it is the reason this is described as "minimal" rather than "token-based".
- `Cookie` `SameSite=lax` already blocks cross-site `POST` with cookies in modern browsers; the `Origin` check is defence in depth.

## Authorization

### Ownership scoping

```python
def require_owned_task(task_id, user, db) -> Task:
    t = db.query(Task).filter(Task.id == task_id, Task.owner_id == user.id).first()
    if not t: raise HTTPException(404, "task not found")
```

Foreign and missing rows are indistinguishable: no existence leak. The same pattern applies to `require_owned_repository_by_name`.

Every IDE route uses `_task_or_404(db, task_id, user)`; every task route takes `user: User = Depends(get_current_user)` and then `require_owned_task`.

### Admin routes

`require_admin` gates operational endpoints:

| Route | Why admin |
| --- | --- |
| `GET /api/queue/health` | Reveals queue/worker topology |
| `POST /api/cron/ci-watch` | Triggers GitHub API traffic for all tasks |
| `POST /api/tasks/cancel-unconnected` | Bulk-cancels tasks across users |
| `POST /api/tasks/{id}/cleanup` | Destroys a workspace on disk |
| `POST /api/llm/credentials/rotate` | Re-encrypts every credential |

Admins are `users.is_admin = 1`. `ADMIN_EMAILS` promotes matching accounts idempotently at startup (`_promote_admins`); it never demotes.

### Task-level GitHub authorization

A run that will mint an installation token revalidates the acting user's current GitHub access:

```
backend/app/github/install.py::task_github_authorization
```

`run_origin` records provenance:

| Value | Meaning | Revalidation |
| --- | --- | --- |
| `user` | A browser session triggered it | Acting user's GitHub access is re-checked before the token is minted |
| trusted automation (webhook) | No browser actor | Ownership resolves from the trusted user→installation mapping |

This exists so that losing GitHub access on GitHub actually removes the ability to publish, instead of relying on a stale row.

## Legacy ownerless rows

Rows with `owner_id = NULL` predate authentication. They are unreachable: every query filters on the authenticated user id, which never equals `NULL`. They are **never** adopted automatically by webhooks.

Policy and enforcement: `backend/tests/test_phase45.py::test_legacy_null_rows_invisible`, `test_legacy_null_never_adopted_by_webhook`.

## Logout

`POST /api/auth/logout` revokes the session row and deletes the cookie **with the same attributes** it was issued with (`path`, `secure`, `httponly`, `samesite`). A mismatch would leave the browser holding a cookie it keeps sending.

## Failure responses

| Condition | Status |
| --- | --- |
| No cookie | `401 not authenticated` |
| Unknown/revoked token | `401 not authenticated` |
| Expired session | `401 session expired` |
| Inactive user | `401 not authenticated` |
| Foreign/nonexistent resource | `404` |
| Non-admin on admin route | `403 administrator access required` |
| Cross-origin mutation | `403 cross-origin request rejected` |
| Locked login bucket | `401 invalid email or password` |

## Next

- [Social authentication](../integrations/social-authentication.md)
- [API reference](../reference/api-reference.md)
- [Threat model](threat-model.md)
