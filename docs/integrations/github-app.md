# GitHub App integration

FixHub acts as a GitHub App: it authenticates as the App for repository reads and writes, and additionally performs **user authorization** to prove which installations a given FixHub user may use.

Two different things that are easy to confuse:

| | GitHub App installation | GitHub App user authorization (OAuth) |
| --- | --- | --- |
| Answers | "Which repositories may the App touch?" | "Which human, and which of their installations, is this FixHub user?" |
| Credential | App JWT → installation token | User access token (encrypted at rest) |
| Endpoint | `POST /app/installations/{id}/access_tokens` | `GET /user/installations` with the user token |
| Used for | Clone, push, PR, checks | Verifying ownership before connecting a repository |

Both are required. An installation alone is account-wide and is not consent for FixHub to work on a specific repository.

## Credentials

| Variable | Purpose |
| --- | --- |
| `GITHUB_APP_ID` | Numeric App ID (not an installation id) |
| `GITHUB_APP_PRIVATE_KEY` | Inline PEM contents |
| `GITHUB_APP_PRIVATE_KEY_PATH` | Path to the PEM (preferred; Compose mounts it read-only) |
| `GITHUB_WEBHOOK_SECRET` | HMAC secret shared with GitHub |
| `GITHUB_APP_CLIENT_ID` | OAuth client id from the App settings page |
| `GITHUB_APP_CLIENT_SECRET` | OAuth client secret (server-side only) |
| `GITHUB_APP_REDIRECT_URI` | Optional explicit callback; empty = the App's first registered callback |
| `GITHUB_APP_SLUG` | Public slug for the "Install GitHub App" button |
| `GITHUB_APP_INSTALL_URL` | Optional full install URL; overrides the slug-derived one |
| `GITHUB_API_URL` | `https://api.github.com` or a GHES base URL |

`GITHUB_APP_SLUG` and `GITHUB_APP_INSTALL_URL` are public values. The client secret and private key are not.

## App permissions

From the code paths that exist (`github/client.py`, `webhook.py`, `publisher.py`, `ciwatch.py`), the App needs:

| Permission | Access | Used for |
| --- | --- | --- |
| Contents | read & write | Clone, commit, push |
| Pull requests | read & write | Create/update PR, list PR files, read diff |
| Issues | read | Read issue title/body, list open issues |
| Actions | read | Workflow runs, jobs, logs |
| Checks | read | Check conclusions, annotations |
| Metadata | read | Implicit; required by GitHub for any App |

Webhook events: **Issues**, **Workflow run**, and optionally **Check run**.

## Token minting

`backend/app/github/app_auth.py`:

- Builds an App JWT (RS256) from the App ID and private key.
- Exchanges it for an installation token scoped to one installation.
- Tokens are short-lived and never logged; `repo/workspace.py::redact_url_credentials` strips userinfo from URLs before any log line, and `sandbox.register_secret` registers the token for output redaction.

## Ownership verification

```
backend/app/github/install.py::installation_verified_for_user
```

A `repositories` row is usable only when the persisted binding *and* a live GitHub check agree:

1. The FixHub user completed the App user-authorization flow (`get_user_token` returns a decrypted token).
2. `GET /user/installations` with **that user's** token includes the installation.
3. `GET /user/installations/{id}/repositories` includes the repository.

`POST /api/repositories/connect` accepts a client-supplied `installation_id` only if all three hold; otherwise it returns `404 repository not found` and creates nothing. GitHub documents setup-URL `installation_id` as spoofable, which is why it is treated as untrusted input.

Legacy rows with `github_user_id = NULL` (created before this check) are refused with a message telling the owner to re-authorize. That is intentional: it forces one OAuth round trip that re-verifies the binding server-side.

## Listing endpoints

| Endpoint | Returns |
| --- | --- |
| `GET /api/github/config` | `{install_url, oauth_enabled, start_url}` — public configuration only |
| `GET /api/github/installations` | Connections verified for the current user (`{id, account, type}`) |
| `GET /api/github/repos` | Installations grouped with their repositories, each marked `connected` for the current user |

`GET /api/github/installations` deliberately does **not** expose the App-wide `/app/installations` listing, which would enumerate every installation of the App across all users.

## Install flow

```mermaid
sequenceDiagram
  participant U as User
  participant UI as Frontend
  participant API as Backend
  participant GH as GitHub

  U->>UI: Connect GitHub
  UI->>API: GET /api/github/install/start?next=/repositories
  API-->>U: 302 to GitHub authorize (state + PKCE)
  U->>GH: authorize
  GH-->>API: GET /api/github/install/callback?code&state
  API->>GH: exchange code (server-side)
  API->>GH: GET /user + /user/installations
  API->>API: encrypt + store user token (github_authorizations)
  API-->>U: 303 /repositories?view=repositories
  U->>UI: Connect (per repository)
  UI->>API: POST /api/repositories/connect
  API->>GH: revalidate installation + repository
  API-->>UI: {id, github_full_name, connected: true}
```

The callback stores the encrypted user token; the browser never sees it. `next` is restricted to app-relative paths (no open redirect).

## Handling a `installation` / `installation_repositories` event

The webhook handler reacts to issue, workflow-run and check-run events. Repository rows are created by an explicit connect, not by an installation event: an App-wide installation grants access to more repositories than the user consented to work on.

## Failure modes

| Symptom | Cause |
| --- | --- |
| `connect your GitHub account first (GitHub App user authorization required)` | `GITHUB_APP_CLIENT_ID` / `SECRET` unset, or the user never authorized |
| `400 … needs GitHub re-verification` on issues/clone | Row predates the ownership check, or GitHub no longer lists the installation for this user |
| `404 repository not found` on connect | The installation was not in `GET /user/installations`, or the repo was not in it |
| `502 github api failed` | Network, credentials, or GitHub outage |
| `BLOCKED: no clone source` | `installation_id` empty on the repository row |
| PR creation 422 then success | Reuse path: an open PR already exists from this branch |

## Local testing without a public URL

You need a public HTTPS endpoint for webhooks. Options: a tunnel (ngrok, Cloudflare Tunnel, `ssh -R`), or a GitHub App pointed at a staging host. The install/OAuth flow works on `localhost` only if you register `http://localhost:<port>/api/github/install/callback` as a callback URL on the App.

## Next

- [GitHub webhooks](github-webhooks.md)
- [Social authentication](social-authentication.md)
- [Secrets and token handling](../security/secrets-and-token-handling.md)
