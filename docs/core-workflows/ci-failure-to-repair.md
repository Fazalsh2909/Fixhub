# CI failure to repair

How a red pipeline becomes a task, what evidence the agent sees, and how a self-repair round is bounded.

## 1. Which events count

`CI_TRIGGER_EVENTS` defaults to `workflow_run`. `check_run` is opt-in because it fires once per **job**, duplicating `workflow_run`.

```
backend/app/github/webhook.py::_event_enabled, _handle_workflow_run, _handle_check_run
```

A run counts as a failure only when:

- the event is `completed`, and
- the conclusion is in `CI_FAILURE_CONCLUSIONS` (default `failure,timed_out,startup_failure`).

With `check_run` enabled, `CI_ACTIONS_CHECKS_ONLY=1` accepts only GitHub Actions checks, so third-party checks (Vercel, CodeQL, Dependabot) never start agent runs.

## 2. Trigger policy

| Setting | Default | Effect |
| --- | --- | --- |
| `CI_WORKFLOW_ALLOWLIST` | empty (all) | Comma-separated workflow names or paths |
| `CI_BRANCH_POLICY` | `all` | `all` \| `default_only` \| `allowlist` |
| `CI_BRANCH_ALLOWLIST` | empty | Used when the policy is `allowlist` |
| `CI_IGNORE_BRANCH_PREFIXES` | `fixhub-fixes/` | FixHub's own branches never create new tasks |

The last rule is essential: FixHub pushes to `fixhub-fixes/…`. Without the ignore, its own PR would trigger another task in a loop. Repairs for those branches are handled by the CI watcher on the *existing* task instead.

## 3. Deduplication

```
backend/app/github/webhook.py::_dedupe_key, _existing_ci_task, _insert_task
```

`dedupe_key = "ci:<owner/repo>:<head_sha>"` with a unique index. One task per failing commit, regardless of how many deliveries or jobs report it.

An active task for the same repo + sha + job is reused rather than duplicated (`_active_ci_task`), returning `duplicate: "active_task"`.

## 4. Context assembly

```
backend/app/github/webhook.py::build_ci_context
```

The stored context includes provider, workflow file path and content, run id, SHA, branch, job, step, annotations, changed files and the run URL. For `check_run`, the parent workflow run is fetched so the workflow content and run-level SHA/branch are present — the check payload names only the job.

The webhook stores only a one-line failure summary. The real evidence is fetched by the worker.

## 5. Evidence enrichment

```
backend/app/tasks/service.py::_enrich_ci_logs
```

Before the agent starts, the worker fetches the failing job's log tail, persists it on the task and emits `CI_EVIDENCE` with `has_logs`, `has_workflow` and a `signal`. Metadata-only excerpts (a `JOB … conclusion=failure` header plus step names) do **not** count as evidence (`context.has_failure_signal`), so a task cannot proceed believing it has logs when it does not.

The task message leads with a `PRIMARY FAILURE SIGNAL` line extracted from that tail, and shows the workflow content up to a bounded size, so the model starts at the failing symbol instead of re-reading YAML.

## 6. Checkout of the failing revision

```
backend/app/tasks/service.py::_pin_ci_workspace
```

The workspace checks out the exact failing SHA (`CI_CHECKOUT`). If the SHA is unreachable it falls back to the default branch and records that fact. Working on `main` when the failure was on a branch would produce a fix for the wrong code.

## 7. The repair budget

CI tasks have their own limits on top of the global ones:

| Setting | Default | Meaning |
| --- | --- | --- |
| `LLM_CI_MAX_ITERATIONS` | 100 | Loop backstop |
| `LLM_CI_MAX_REQUESTS_PER_TASK` | 30 | Task-wide provider calls |
| `MAX_INPUT_TOKENS_PER_CI_TASK` | 300000 | Task-wide input tokens |
| `LLM_CI_MODEL` | empty | Optional stronger model for CI only |
| `MAX_CI_REPAIRS` (constant) | 3 | Post-publish repair rounds |
| `CI_UNOBSERVABLE_MAX_TICKS` | 30 | Ticks before "cannot observe" becomes `FAILED` |

The request cap is deliberately low: a stateless provider re-charges the whole context on every call, and investigation alone consumed the previous defaults.

## 8. Publish target

```
backend/app/tasks/service.py::_ci_publish_target
```

A CI fix does not push to the failing branch. It publishes to a FixHub branch `fixhub-fixes/ci-<shortsha>-task-<id>` and opens a PR against the repository's base. This keeps the original branch untouched and puts the change behind review.

## 9. Post-publish observation loop

```mermaid
sequenceDiagram
  participant T as Task (AWAITING_CI)
  participant CW as ciwatch (60 s)
  participant GH as GitHub checks
  participant Q as Queue

  loop every tick
    CW->>GH: sha_check_conclusion(repo, commit_sha)
    alt success
      CW->>T: COMPLETED
    else failure and attempts < 3
      CW->>T: RUNNING + CI_FAILED + CI_REPAIR_STARTED
      CW->>Q: enqueue repair (same branch/PR)
    else failure and attempts >= 3
      CW->>T: FAILED (preserved tail)
    else pending
      CW->>T: no change
    else unobservable
      CW->>T: ci_unobservable_ticks += 1
      alt ticks >= 30
        CW->>T: FAILED (CI_UNOBSERVABLE)
      end
    end
  end
```

`_unobservable` counts only `unknown` conclusions and observation failures. A legitimately long-running job reports `pending` and is never failed for taking time.

## 10. Repair semantics

A repair round is a normal run on the same task: same workspace (re-cloned), same branch, same PR. `create_pull_request` is called at most once per task because `_find_open_pr` finds the existing PR first. Several tests assert this (see `backend/tests/test_concurrency.py`).

If the agent finds nothing to change during a repair, the task completes with `no_changes: True` and the CI result decides (`CI_ALREADY_GREEN` when already green), never a fabricated success.

## 11. The CI-weakening gate

```
backend/app/tasks/service.py::_ci_weakening_signal
CI_WEAKENING_GATE=block|warn|off   (default: block)
```

Before publishing, the workspace diff is inspected for changes that weaken required CI: deleting or disabling workflow triggers, removing test steps, adding `continue-on-error`, `|| true`, `if: false`, or skipping tests. This runs no repository commands — it reads the diff only.

- `block` → the run stops at `NEEDS_REVIEW` with `CI_WEAKENING_GATE`
- `warn` → publishes and records `CI_WEAKENING_WARNING`
- `off` → no check

The rationale: the cheapest way to make CI green is to delete the test. This gate makes that path visible and, by default, non-publishable by the agent.

## 12. What is not implemented

- **No live repair round has been observed against real GitHub.** The watcher transition, same-branch clone and single-PR update are covered by unit and mocked tests, and the benchmark includes a scripted repair scenario. The full live loop is unverified. See [Known limitations](../operations/known-limitations.md).
- **No automatic rollback of a bad PR.** A published PR that turns out wrong is a human decision (close it or push a follow-up).
- **No cross-workflow correlation.** `dedupe_key` is `ci:<owner/repo>:<head_sha>` and contains no workflow or job identifier. Two different workflows failing on the same commit therefore collapse into **one** task: the second delivery is deduplicated, and the agent repairs what the first task observed. The second workflow's details are not merged into the running task.

## Next

- [Verification and publishing](verification-and-publishing.md)
- [GitHub webhooks](../integrations/github-webhooks.md)
- [Retries and recovery](retries-and-recovery.md)
