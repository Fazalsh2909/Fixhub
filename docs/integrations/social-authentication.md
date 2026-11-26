# Social authentication

Two optional login providers: Google (OpenID Connect) and GitHub (OAuth). Both create or link a FixHub account and then issue the **same** opaque session cookie that password login issues. Neither stores provider tokens for later API calls.

Implemented in `backend/app/api/auth_social.py` (766 lines), mounted under `/api/auth`.

## Distinguish this from the GitHub App

| | Social login (`GITHUB_LOGIN_*`) | GitHub App authorization (`GITHUB_APP_*`) |
| --- | --- | --- |
| Purpose | Prove who the human is, to sign in | Prove which installations/repositories they may use |
| Scope | `read:user`, `user:email` | App installation permissions |
| Tokens stored | **No** — read once, discarded | Yes — encrypted, needed for API calls |
| OAuth app | A separate OAuth App (or the App's client credentials) | The GitHub App |

A user can sign in with GitHub and still have zero connected repositories. That is a valid state.

## Flow

```mermaid
sequenceDiagram
  participant B as Browser
  participant API as Backend
  participant P as Provider

  B->>API: GET /api/auth/{provider}/start?next=/tasks
  API->>API: nonce + PKCE S256 verifier
  API->>API: HMAC-signed state (provider, nonce, next)
  API-->>B: 302 provider authorize<br/>Set-Cookie: fixhub_{provider}_state (HttpOnly, signed, 10 min)
  B->>P: authorize
  P-->>API: GET /api/auth/{provider}/callback?code&state
  API->>API: verify state signature, expiry, provider, nonce match
  API->>P: exchange code (PKCE verifier sent here only)
  API->>P: fetch identity (Google ID token / GitHub user + emails)
  API->>API: link or create user, insert auth_identities row
  API-->>B: 303 /?auth={provider}<br/>Set-Cookie: fixhub_session
```

Failure returns `303 /?auth_error=<code>` with a bounded, safe code — never a raw provider error.

## Endpoints

| Endpoint | Behaviour |
| --- | --- |
| `GET /api/auth/google/start?next=` | 302 to Google authorize |
| `GET /api/auth/google/callback` | Verify, exchange, link, 303 back |
| `GET /api/auth/github/start?next=` | 302 to GitHub authorize |
| `GET /api/auth/github/callback` | Verify, exchange, link, 303 back |
| `GET /api/auth/providers` | `{google:{enabled}, github:{enabled}}` for the UI |

`providers` reflects whether the client id/secret pair is configured, so the UI hides a button it cannot use.

## Security properties

| Property | Implementation |
| --- | --- |
| State integrity | HMAC-SHA256 over the base64url payload; key derived from `FIXHUB_CREDENTIAL_ENCRYPTION_KEY` (a process-local random key in dev only) |
| State binding | A signed `HttpOnly` cookie carries verifier/nonce/next; the state must match it |
| Replay protection | Single-use nonce, `STATE_TTL_S = 600` |
| PKCE | S256; verifier never leaves the cookie until the token exchange |
| No token exposure | Access tokens and ID tokens never reach the browser |
| No open redirect | `next` is restricted to app-relative paths |
| Google identity | RS256 signature via JWKS, issuer, audience, expiry, nonce, `email_verified` |
| GitHub identity | Immutable numeric user id as the subject; only a **primary verified** email from `GET /user/emails` is trusted |
| Account linking | An existing password account is linked only after the provider proves that email |

`GOOGLE_OAUTH_ISSUER` defaults to `https://accounts.google.com`; both documented spellings are accepted by the verifier.

The dev fallback key exists so local development and tests need no extra secret. It cannot weaken `staging`/`prod`, because those environments already refuse to boot without `FIXHUB_CREDENTIAL_ENCRYPTION_KEY`.

## Configuration

```dotenv
GOOGLE_OAUTH_CLIENT_ID=
GOOGLE_OAUTH_CLIENT_SECRET=
GOOGLE_OAUTH_REDIRECT_URI=
GITHUB_LOGIN_CLIENT_ID=
GITHUB_LOGIN_CLIENT_SECRET=
GITHUB_LOGIN_REDIRECT_URI=
GOOGLE_OAUTH_ISSUER=https://accounts.google.com
```

Redirect URIs must be registered with the provider and must match exactly:

- Google: `https://<host>/api/auth/google/callback`
- GitHub: `https://<host>/api/auth/github/callback`

## Identity linking

`auth_identities` has `UNIQUE (provider, provider_subject)`, so one provider identity maps to exactly one FixHub user.

| Situation | Behaviour |
| --- | --- |
| First social login, no matching email | New `users` row created with no password hash |
| First social login, matching verified email | Linked to the existing user |
| Same provider subject again | Signs into the linked user |
| Provider reports an unverified email | Rejected; no link |
| Unique-constraint race on concurrent first login | Caught and resolved to the existing identity |

A user created by social login has `password_hash = ""`. Password login for that account fails (there is nothing to verify), which is correct — they must use the provider.

## Session issuance

Both social and password login call the same `_issue_session` from `backend/app/api/auth.py`:

- 32-byte URL-safe random token
- stored as SHA-256 hash in `user_sessions.token_hash` (the raw token exists only in the cookie)
- `HttpOnly`, `SameSite` from `AUTH_COOKIE_SAMESITE` (default `lax`), `Secure` from `AUTH_COOKIE_SECURE`
- lifetime `AUTH_SESSION_DAYS` (7)
- logout revokes the row **and** deletes the cookie with matching attributes

## Testing

`backend/tests/test_auth_social.py` (23 test functions) covers state signing/expiry, nonce mismatch, provider mismatch, redirect sanitisation, identity linking and the unique-constraint race. Provider network calls are mocked.

## Next

- [Authentication and authorization](../security/authentication-and-authorization.md)
- [GitHub App](github-app.md)
- [Threat model](../security/threat-model.md)
