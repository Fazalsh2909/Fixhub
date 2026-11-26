# Frontend architecture

A React 18 single-page application built with Vite and TypeScript, styled with one hand-written stylesheet, and using Monaco only for code editing. There is no router library, no state-management library, and no component kit.

## Stack (verified from `frontend/package.json`)

| Dependency | Version | Use |
| --- | --- | --- |
| `react`, `react-dom` | ^18.3.1 | UI |
| `@monaco-editor/react` | ^4.7.0 | Editor tabs and diff-less file editing |
| `lucide-react` | ^1.52.0 | Icons |
| `vite` | ^5.4.8 | Dev server and build |
| `vitest` + `@testing-library/react` + `jsdom` | ^3.2.7 / ^16.3.3 / ^26.1.0 | Tests |

There is **no** `xterm`, no `react-router`, and no CSS framework. The terminal is a command box that calls `POST /api/tasks/{id}/terminal`, not an interactive PTY.

> Working-tree note: an uncommitted local change adds `graphify` and `jquery` to `frontend/package.json`. Neither is imported anywhere in `src/`. The document above describes the committed state on `rc/public-app-v1`.

## Entry point

```text
frontend/src/main.tsx        mounts <App /> into #root
frontend/src/App.tsx         authentication gate + application shell (865 lines)
frontend/src/api.ts          typed fetch client (ApiError, api.*)
frontend/src/types.ts        response contracts
frontend/src/activity.ts     event → activity-feed model
frontend/src/explorer.ts     tree helpers for the file explorer
frontend/src/github.ts       GitHub status derivation for UI hints
frontend/src/styles.css      the entire visual system
```

## Application shell

`App.tsx` renders one of two trees:

1. **`AuthView`** when `GET /api/auth/me` returns 401.
2. **The shell** otherwise: a left navigation rail, a centre pane that changes per view, and task-specific panels when a task is selected.

Navigation is local state, not URL routing:

```ts
type NavView = "Overview" | "Tasks" | "Issues" | "Repositories" | "Settings";
```

| View | Content |
| --- | --- |
| Overview | Recent tasks (first 8), GitHub connection hint, repository summary |
| Tasks | Full task list (up to 200 from the API) |
| Issues | Connected repositories → live open issues with a **Fix** button per issue |
| Repositories | Installations grouped by account, per-repo **Connect**, manual owner/repo form |
| Settings | GitHub connection card, LLM provider credentials, account status |

A `?view=settings` / `?view=repositories` query parameter preselects a view after an OAuth round trip (`App.tsx` reads it on mount).

```mermaid
flowchart TB
  APP["App.tsx"] --> AUTH{"/api/auth/me"}
  AUTH -->|"401"| AV["AuthView"]
  AUTH -->|"user"| SHELL["Shell"]
  SHELL --> NAV["Rail<br/>Overview / Tasks / Issues / Repositories / Settings<br/>+ Settings button"]
  SHELL --> LIST["Centre list pane"]
  LIST --> RB["RepoBlock<br/>(account + repos + issues)"]
  SHELL --> WORK{"Task selected?"}
  WORK -->|"no"| EMPTY["Empty state"]
  WORK -->|"yes"| TE["TaskExplorer"]
  TE --> FT["FileTree / RepoExplorer"]
  TE --> ET["EditorTabs (Monaco)"]
  TE --> DV["DiffView / ChangesView"]
  TE --> AF["ActivityFeed"]
  TE --> RP["ReviewPanel"]
  TE --> CP["ChatPanel"]
```

## Components

| Component | Responsibility |
| --- | --- |
| `AuthView.tsx` | Sign-in / sign-up form, Google and GitHub login buttons, provider availability from `GET /api/auth/providers` |
| `GitHubConnection.tsx` | `GithubConnectionCard` (connect/install/re-verify) and `GithubNotice` (inline warning banner), both driven by server-provided `install_url` / `start_url` |
| `TaskExplorer.tsx` | Task workspace shell: explorer, editor, diff, activity, review |
| `FileTree.tsx` | Workspace directory tree from `GET /api/tasks/{id}/files` |
| `RepoExplorer.tsx` | Read-only repository browse for a published ref (`/api/github/contents`, `/api/github/file`) |
| `EditorTabs.tsx` | Multi-tab Monaco editing with `Ctrl+S` / `Cmd+S` → `PUT /api/tasks/{id}/file` |
| `DiffView.tsx` | Unified diff rendering for a task or a single file |
| `ChangesView.tsx` | Changed-file list with counts and per-file selection |
| `ActivityFeed.tsx` | The agent activity timeline: current activity, grouped steps, expandable technical details |
| `ReviewPanel.tsx` | Enqueue / Run now / Cancel / Approve &amp; Commit, verification summary |
| `ChatPanel.tsx` | Append a review note to the task trace (`POST /api/tasks/{id}/chat`) |
| `LlmSettings.tsx` | BYOK credential list, save, test, delete |
| `ScrollReveal.tsx` | Progressive-enhancement fade/slide on first intersection |
| `ui.tsx` | `Button`, `Status`, `TaskStatus`, `Card`, `Input`, `SectionLabel`, `IconButton` |

## API client

`frontend/src/api.ts` is a thin typed wrapper over `fetch`.

```ts
export class ApiError extends Error {
  readonly status: number;
  readonly data: Record<string, unknown>;
  get authorizationRequired(): boolean; // data.github_authorization_required === true
  get startUrl(): string;               // data.start_url
}
```

Key behaviours:

- Every request uses `credentials: "include"`; there are no bearer tokens in JS.
- A transport failure becomes `ApiError(message, 0, {})` — deliberately distinct from a 4xx/5xx so the UI does not claim "GitHub disconnected" on a network blip.
- Error text prefers `detail`, then `error`, then `HTTP <status>`.
- `eventSource(id, after)` returns a raw `EventSource` for SSE; the caller owns closing it.

## Event pipeline

```mermaid
sequenceDiagram
  participant Comp as App / components
  participant Hook as useTaskEvents
  participant API as GET /api/tasks/{id}/events
  participant SSE as GET /api/tasks/{id}/chat/stream
  participant Feed as buildActivityFeed

  Comp->>Hook: taskId, live
  Hook->>API: events(after=0)
  Hook->>SSE: open (when live)
  SSE-->>Hook: message {id,type,data,at}
  loop every 3 s
    Hook->>API: events(after=lastId)
  end
  Hook-->>Comp: {events, streaming}
  Comp->>Feed: events
  Feed-->>Comp: Activity[]
```

`useTaskEvents` guarantees: one initial load, one stream, one poller; reset on `taskId` change; `mergeById` deduplication; `streaming` reflects the stream state so the UI can show "live" versus "polling".

`activity.ts` turns raw `task_events` into the feed model. Rules worth knowing:

- `TOOL_CALL` is the primary row. `FILE_CHANGED` and `COMMAND_RUN` with the same `tool` + `step` (or identical args) merge into it instead of repeating the activity.
- `LEASE_RENEWED` heartbeats are dropped (`return null`) — they are not user-visible progress.
- File bodies (`content`, `old`, `new`) are never rendered: `BODY_ARG_KEYS` is filtered out.
- `currentActivity(status, activities, error)` derives the "what is happening now" line from real status and the last activity, including the `AWAITING_CI` and `NEEDS_REVIEW` cases.

## Styling

`frontend/src/styles.css` is a single stylesheet: layout (app rail, centre pane, right panel), component classes, and the reveal animation.

The reveal system (`components/ScrollReveal.tsx`) is progressive enhancement: content is rendered with the reveal class on mount, then revealed when it intersects its **nearest scrollable ancestor** (found by `findScrollContainer`, which treats `overflow: auto|scroll` as scrollable and returns `null` for the viewport). Under `prefers-reduced-motion: reduce` the animation still runs, at a shorter transition, because the CSS block only shortens the duration. If `IntersectionObserver` is missing or throws, the class is removed and content is immediately visible.

## Build and serving

```bash
npm run build     # tsc --noEmit && vite build -> dist/
```

`vite.config.ts`:

- dev server on port 5173
- proxy `/api`, `/webhooks`, `/health` → `http://localhost:8001`
- `build.outDir = "dist"`, `sourcemap: false`

In Docker, nginx serves `dist/` and proxies the same three prefixes to `http://backend:8000` (`frontend/nginx.conf`), with `proxy_buffering off` on `/api/` so SSE frames are not held.

## State management

All state is local `useState`/`useRef` inside components. There is no global store. The consequences, visible in the code:

- Each panel re-fetches what it needs after a mutation (`onChanged` / `onDiffRefresh` / `refreshKey` props).
- Task selection is a prop drilled from `App.tsx`.
- The only cross-cutting hook is `useTaskEvents`.

This is adequate for the current single-window IDE and is the reason a task switch is a prop change rather than a route change.

## Next

- [API reference](../reference/api-reference.md)
- [Backend architecture](backend-architecture.md)
- [Testing](../development/testing.md)
