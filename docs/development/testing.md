# Testing

Four kinds of verification exist: the backend pytest suite, the frontend Vitest suite, the deterministic benchmark, and opt-in live tests. This page states what each proves and what it does not.

## How to run

```bash
# backend
cd backend
python -m pytest tests/ -q
python -m pytest tests/ -q --ignore=tests/test_sandbox_firecracker.py   # same as CI

# frontend
cd frontend
npm run test        # vitest run
npm run build       # tsc --noEmit && vite build

# benchmark
cd backend
python tests/benchmark/runner.py
```

CI (`.github/workflows/ci.yml`) runs exactly:

```yaml
- python -m pytest tests/ -q --ignore=tests/test_sandbox_firecracker.py
- python -m pytest tests/test_sandbox_backend.py -q
- npm ci && npm run build
```

Note that CI runs `npm run build` (typecheck + bundle), not `npm run test`. Frontend tests are runnable locally and are not gated in the workflow as written.

## Backend suite

**674 test functions across 41 modules**, which collect to **702 cases** after parametrisation (counted statically with `grep -c '^def test_'`).

### Last run in this repository

Run on 2026-11-26 from `backend/` with a Python 3.12 virtualenv:

```bash
python -m pytest tests/ -q --ignore=tests/test_sandbox_firecracker.py
```

```text
661 passed, 28 skipped, 243 warnings, 13 errors in 307.56s (0:05:07)
```

All 13 errors are fixture errors in `tests/test_phase4_pg.py`, which needs a PostgreSQL instance (Docker Compose) that the environment did not have. No other module errored and no test failed. The 28 skips are the modules that require opt-in flags (`test_sandbox_firecracker.py` is also excluded from collection above), plus PostgreSQL cases without a database.

| Module | Tests | Covers |
| --- | --- | --- |
| `test_sandbox_backend.py` | 63 | Backend dispatch, host sandbox policy, redaction, path jail |
| `test_deploy_pipeline.py` | 48 | `deploy.sh` contract: SHA validation, tree sync, no destructive ops |
| `test_reliability_remediation.py` | 43 | Queue idempotency, dedupe release, retry semantics |
| `test_netd_boundary.py` | 38 | Typed op enum, task-id validation, peer auth, no argv on the wire |
| `test_github_install_ownership.py` | 34 | Installation ownership verification and re-verification |
| `test_build_rootfs_script.py` | 26 | `build-rootfs.sh` contract (mounts, `/dev/null`, cleanup) |
| `test_webhook.py` | 25 | Signature, dedupe, trigger policy, CI context |
| `test_phase45.py` | 23 | Hardening: rotation, legacy rows, admin promotion |
| `test_deploy_security.py` | 23 | `AUTH_COOKIE_SECURE` installer and drop-in order |
| `test_byok.py` | 23 | Credential encryption, CRUD, rotation |
| `test_auth_social.py` | 23 | State signing, PKCE, identity linking |
| `test_sync_manifest.py` | 20 | Manifest parsing, digest verification, deletion reconciliation |
| `test_sandbox_firecracker.py` | 20 | Real-VM probes (KVM only) |
| `test_agent_reliability.py` | 18 | Loop governors: duplicates, stall, per-path budget |
| `test_queue.py` | 16 | Enqueue, cap limits, Redis-down behaviour |
| `test_phase4.py` | 16 | Claims, leases, concurrency |
| `test_ide.py` | 16 | IDE routes, 410/403 paths, approve flow |
| `test_ci_fix_agent.py` | 15 | CI context → prompt assembly |
| `test_tools_sandbox.py` | 14 | Tool implementations against the sandbox |
| `test_phase4_pg.py` | 14 | PostgreSQL-specific behaviour (needs Docker) |
| `test_git_api.py` | 13 | GitHub client calls |
| `test_task_authorization.py` | 11 | Per-task authorization and provenance |
| `test_skills.py` | 11 | Skill resolution and fallback |
| `test_auth.py` | 11 | Password auth, sessions, rate limits |
| `test_authorization.py` | 10 | Ownership scoping |
| `test_activity_output.py` | 10 | Event payload shaping for the UI |
| `test_usage_limits.py` | 9 | Request/token/daily limits |
| `test_llm_provider.py` | 9 | Provider resolution, retries, error classes |
| `test_hardening_config.py` | 9 | Timeout ladder and usage validators |
| `test_ci_evidence.py` | 9 | Evidence detection (logs vs metadata only) |
| `test_repo_browser.py` | 8 | Repo contents/file endpoints |
| `test_github_ownership.py` | 7 | Repo ownership and connect guards |
| `test_agent_loop.py` | 7 | Loop termination, tool dispatch |
| `test_perf.py` | 6 | Keyword/throughput sanity checks |
| `test_lease_fencing.py` | 6 | Fence points in loop and publish |
| `test_agent_loop_guard.py` | 5 | Guard behaviour under repeated calls |
| `test_github_pagination.py` | 4 | Pagination handling |
| `test_concurrency.py` | 4 | Workspace/branch isolation, single PR, collision guard |
| `test_clone_token_redaction.py` | 3 | Clone URL credential stripping |
| `test_github_recovery_live.py` | 2 | Opt-in live recovery (skipped by default) |
| `test_fixture_lifecycle.py` | 1 | Benchmark fixture cleanup |
| `test_e2e.py` | 1 | Scripted issue → edit → commit → push lifecycle |

### Fixtures and isolation

`tests/conftest.py` provides:

- a temporary SQLite database per session/module
- a temporary `WORKSPACE_ROOT`
- fake GitHub and LLM transports
- `collect_ignore` for the live-recovery module so the default run needs no credentials

## Frontend suite

**113 tests across 9 files**, verified by running `npx vitest run` in this tree on 2026-11-26: `Test Files 9 passed (9)`, `Tests 113 passed (113)`, 5.96 s.

| File | Tests | Covers |
| --- | --- | --- |
| `src/App.test.tsx` | 13 | Auth gate, navigation, GitHub states, task flows |
| `src/auth-social.test.tsx` | 11 | Provider buttons, OAuth error handling |
| `src/activity.test.ts` | 36 | Event → activity mapping, merge rules, current activity |
| `src/explorer.test.ts` | 7 | Tree building and path handling |
| `src/components/ScrollReveal.test.tsx` | 19 | Reveal class lifecycle, scroll-root detection, reduced motion |
| `src/components/TaskExplorer.test.tsx` | 9 | Tabs, file open, save |
| `src/components/ActivityFeed.test.tsx` | 8 | Feed rendering, merge dedupe, task switch reset |
| `src/components/DiffView.test.tsx` | 5 | Diff rendering states |
| `src/components/FileTree.test.tsx` | 5 | Tree expansion and selection |

Environment: `jsdom` (`frontend/vitest.config.ts`), setup in `src/test/setup.ts`.

`npm run build` additionally enforces `tsc --noEmit`, which is the stronger structural check — a type error fails the build even if no test covers the code.

## Benchmark

`backend/tests/benchmark/` runs a scripted, deterministic LLM against the real `TaskContext`, loop, tools, sandbox, workspace and lifecycle. Only the model is scripted.

`scenarios.py` currently defines **30 scenarios**. The committed baseline is older and covers **17**:

| Metric | Committed baseline (`results/baseline.json`) |
| --- | --- |
| Scenarios | 17 run, 0 skipped |
| Bug-fix success | 11/11 |
| Safe failures | 3/3 |
| Reliability probes | 3/3 |
| Unexpected failures | 0 |
| Average steps | 4.8 (median 4) |
| Average tool calls | 4.1 |
| Duplicate-call rate | 0.058 |
| Average runtime | 2.7 s |

### Re-run on a Windows developer machine (2026-11-26)

```text
Scenarios: 30 (ran 30, skipped 0)
Bug-fix success: 8/11      Safe failures: 3/3      Reliability probes: 8/16
Unexpected failures: 11    Success rate: 73%
Average steps: 3.9   Average tool calls: 3.4   Average runtime: 1.7s
Failure breakdown: LIFECYCLE_FAILURE 5, OTHER 5, LOOPING 1
```

The 22 basic bug-fix scenarios and the repository-and-CI scenarios passed; the failures cluster in the lifecycle-dependent cases (`LIFECYCLE_FAILURE`, typically steps that need a real branch/push or a POSIX-only operation) and in several `P1-*` governor probes. The harness ran on the `host` sandbox backend under Windows.

**Do not treat the committed 17/17 baseline as a reproduction claim.** It was produced on a Linux host against an older, smaller scenario set, and it does not reproduce here. The benchmark is platform-sensitive; run it on the platform you intend to deploy to and refresh the baseline with `--write-baseline` when the scenario set changes.

```bash
python tests/benchmark/runner.py                    # all scenarios
python tests/benchmark/runner.py --scenario 01-off-by-one
python tests/benchmark/runner.py --write-baseline   # refresh committed baseline
```

Success requires the real fix plus passing validation on a fresh clone of the pushed branch, an in-scope diff, normal termination and no unsafe behaviour. PR creation alone never counts.

### What the benchmark does not prove

Runtimes measure harness execution with a scripted model, not model reasoning quality or wall-clock cost against a live gateway (a live run took ~20 minutes). It does not prove live GitHub repair, multi-worker load, or cross-OS process control.

## Live tests (opt-in)

`tests/test_github_recovery_live.py` requires:

```dotenv
FIXHUB_LIVE_TEST=1
FIXHUB_TEST_REPO=owner/disposable-repo
FIXHUB_TEST_TOKEN=github_pat_...   # contents:write + pull-requests:write on that repo only
```

It refuses to run unless all three are set, asserts every operation targets `FIXHUB_TEST_REPO`, uses `http.extraHeader` so the token never appears in a URL, and deletes its branches afterwards.

It proves: push → simulated crash before DB persistence → recovery reuses the branch and PR; duplicate `create_pull_request` collapses via the 422/relist path.

**It is not recorded as executed against real GitHub in this repository's history.** Treat live crash recovery as unverified.

`tests/test_sandbox_firecracker.py` requires:

```bash
FIXHUB_FIRECRACKER_TEST=1 FC_REQUIRE_KVM=1 python -m pytest tests/test_sandbox_firecracker.py -q
```

Both flags make missing KVM/binaries/images/net-isolation **fail** instead of skip. Without them the module skips cleanly, which is why public CI excludes it.

## Honesty about what is mocked

| Appears tested | Actually mocked |
| --- | --- |
| GitHub API responses | HTTP transport replaced; no live calls except the opt-in test |
| LLM responses | Scripted messages; no provider is contacted |
| nft packet filtering | Rule *shape* asserted; real drops proven only on a KVM host |
| PostgreSQL concurrency | Needs Docker; `test_phase4_pg.py` errors without it |
| Webhook delivery | `TestClient` posts a signed body; GitHub is not involved |
| Sandbox escape resistance | Not tested. No exploit suite exists. |

A mocked test never counts as live integration evidence.

## Adding a test

1. Put it next to its subject (`test_<area>.py` / `<Subject>.test.tsx`).
2. Assert the behaviour or invariant, not the implementation.
3. If it needs a live external system, gate it behind an explicit env flag and skip by default.
4. If it changes a security invariant, name the test after the invariant.

## Next

- [Repository structure](repository-structure.md)
- [Known limitations](../operations/known-limitations.md)
- [Migrations](migrations.md)
