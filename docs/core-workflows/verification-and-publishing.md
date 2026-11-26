# Verification and publishing

What happens between "the agent says it is done" and "a pull request exists", and what is actually verified.

## The publish gate

```mermaid
flowchart TD
  A["agent loop returns"] --> B{"cancelled?"}
  B -->|"yes"| C["CANCELLED"]
  B -->|"no"| D{"lease held?"}
  D -->|"no"| E["FAILED · LEASE_LOST"]
  D -->|"yes"| F{"meaningful changes?"}
  F -->|"no"| G["COMPLETED · no_changes"]
  F -->|"yes"| H{"declared edits present<br/>in host git status?"}
  H -->|"no"| I["NEEDS_REVIEW · WORKSPACE_SYNC_INCOMPLETE<br/>workspace preserved"]
  H -->|"yes"| J{"CI weakening detected?"}
  J -->|"block"| K["NEEDS_REVIEW · CI_WEAKENING_GATE"]
  J -->|"warn/off"| L{"AUTO_PUBLISH"}
  L -->|"0"| M["NEEDS_REVIEW"]
  L -->|"1"| N["publish"]
  M -->|"approve"| N
  N --> O["AWAITING_CI"]
```

## What verification actually exists

Be precise about this, because older documentation overstated it.

| Mechanism | Real? | Where |
| --- | --- | --- |
| Host-side pinned `ruff` / `pytest` gate engine | **No — removed.** `backend/app/verify/gates.py` does not exist in this tree. | — |
| Agent runs the repository's own tests/linters | Yes, as a *tool choice* | `agent/tools.py::run_command` |
| Declared-edit verification | Yes | `tasks/service.py::_verify_declared_edits` |
| Meaningful-change check | Yes | `github/publisher.py::has_meaningful_changes` |
| Sensitive-file exclusion from diffs/commits | Yes | `repo/changes.py::is_excluded` |
| CI-weakening detection | Yes | `tasks/service.py::_ci_weakening_signal` |
| Real CI result after publishing | Yes | `tasks/ciwatch.py` |
| Sync manifest with per-file digest verification | Yes (Firecracker) | `sandbox/firecracker.py::sync_guest_to_host`, `sandbox/manifest.py` |
| Workspace permission preflight before `git add` | Yes | `repo/workspace_preflight.py`, `publisher.py::_preflight_stage` |

The distinction matters for anyone evaluating the engineering: the design does **not** claim that green local tests imply a working fix. The authoritative signal is CI, and the task stays `AWAITING_CI` until CI reports.

## Declared-edit verification

An agent can claim an edit that never reached the host workspace — this happened in production when a `.github/workflows/ci.yml` edit was silently dropped and `git add` later failed on an unrelated file.

`_verify_declared_edits` closes that hole:

1. Read `TOOL_CALL` events with `ok` and a `write_file`/`edit_file` tool.
2. Extract the declared paths (`_declared_edit_paths`, normalised).
3. Compare with host `git status` (including untracked files).
4. Any missing path → `WORKSPACE_SYNC_INCOMPLETE` + `NEEDS_REVIEW`, workspace preserved, missing paths named in the error.

There is no silent continuation. A partial sync is a stop, not a warning.

## Publishing

```python
publisher.publish(full_name, branch, workspace, *, token, title, body, start, lease_check)
```

Order of operations:

1. `_preflight_stage` — prove this identity can traverse ancestors, open each target file, write `.git/index` and loose objects. Failures name path + mode + uid/gid (never content).
2. `_unstage_bytecode` — drop `__pycache__` before staging.
3. Lease fence (entry).
4. `ensure_branch` — resolve the deterministic branch.
5. Stage and commit as `fixhub <fixhub@fixhub.local>`.
6. Lease fence (before push).
7. `git push -u origin <branch>`.
8. Lease fence (between push and PR).
9. `_find_open_pr` → reuse, or `create_pull_request` → on 422 relist and reuse.
10. Upsert the `pull_requests` row.

### Branch naming

| Trigger | Branch |
| --- | --- |
| Issue | `fixhub-fixes/issue-<issue_number>-task-<task_id>` |
| CI | `fixhub-fixes/ci-<short_sha>-task-<task_id>` |

Embedding the task id makes the name unique per task. `ensure_branch` is re-entrant, so the initial run, an approval, and every repair round resolve the same branch.

### Collision guard

Before publishing, the service checks whether a *different* active task (`RUNNING`, `AWAITING_CI`, `NEEDS_REVIEW`) owns the same branch. If so the run fails with `branch_collision` and no push occurs. This turns a last-writer-wins data race into a loud error.

### Tokenless push fallback

When no installation token is available (some local/test configurations), `_local_commit_push` commits and pushes using the ambient credentials, still behind the same fences and preflight. In a deployed environment there is no ambient credential, so this path fails closed.

## Approval (`AUTO_PUBLISH=0`)

```
backend/app/tasks/service.py::approve_task
POST /api/tasks/{id}/approve   {title?, body?}
```

- Allowed from `NEEDS_REVIEW`, `FAILED` and `RUNNING` (a run that produced work but stopped).
- Requires ownership and CSRF.
- Re-checks GitHub authorization for the acting user before minting a token, unless the task was created by trusted automation.
- Publishes to the same deterministic branch and reuses the existing PR.
- Emits the publish result; the caller gets `{status, pr?, branch?}`.

`approve_task` never raises out of the top level — the caller always receives a status it can render.

## `NEEDS_REVIEW` is not a failure

`NEEDS_REVIEW` means work exists and is preserved. The workspace is kept on disk specifically so a human can open the Explorer, look at the diff, edit files in the Monaco editor, run a command in the terminal box, and then approve.

Resuming from `NEEDS_REVIEW` is `NEEDS_REVIEW → RUNNING` (explicit re-run) or `NEEDS_REVIEW → AWAITING_CI` (approve → publish).

## Duplicate prevention across retries

| Risk | Mechanism |
| --- | --- |
| Two branches for one task | Deterministic branch name embedding `task_id` |
| Two PRs for one task | `_find_open_pr` + 422 relist + `pull_requests` upsert |
| Two tasks for one commit | `dedupe_key` unique |
| Two active tasks for one issue | `active_issue_key` unique, released on terminal transition |
| Duplicate commits | The publish path runs once per approved round, on a fresh workspace synced from the branch |

## What is not verified by this pipeline

- **That the fix is correct.** Only that it is committed, pushed, and (eventually) that CI accepts it.
- **That the repository's tests cover the bug.** A green suite can pass with a wrong fix.
- **That the PR is mergeable.** Conflicts, required reviews and branch protection are GitHub's concern; FixHub does not rebase or resolve conflicts.
- **That a repair round converges.** It is bounded, not guaranteed.

## Next

- [Retries and recovery](retries-and-recovery.md)
- [GitHub App](../integrations/github-app.md)
- [Sandbox security](../security/sandbox-security.md)
