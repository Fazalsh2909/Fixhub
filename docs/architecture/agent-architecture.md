# Agent architecture

The agent is a bounded tool-calling loop. It is not a framework, has no planner, and stores no chain-of-thought. It reads a task context, calls tools, and stops when it declares done or a governor stops it.

## Components

| File | Role |
| --- | --- |
| `backend/app/agent/context.py` | Builds `TaskContext` once per run |
| `backend/app/agent/prompt.py` | System prompt (path rules, command contract, failure discipline) |
| `backend/app/agent/skills/registry.py` | Maps `trigger_type` → instruction document |
| `backend/app/agent/skills/loader.py` | Loads `skills/*.md` with a fallback |
| `backend/app/agent/instructions/CI_REPAIR.md`, `skills/fix_issues.md` | Trigger-specific instructions |
| `backend/app/agent/loop.py` | The loop, governors and budgets |
| `backend/app/agent/tools.py` | 8 tool implementations + JSON schemas |
| `backend/app/agent/paths.py` | Path jail and sensitive-file policy |

## Sequence

```mermaid
sequenceDiagram
  participant SVC as service.run_task_inline
  participant CTX as context.build
  participant LOOP as agent.loop.run_agent
  participant LLM as llm.client.chat_completion
  participant T as tools
  participant SB as sandbox backend

  SVC->>CTX: repository, trigger, issue/CI struct, branch, base sha
  CTX-->>SVC: TaskContext
  SVC->>LOOP: run_agent(context, workspace, ...)
  LOOP->>LOOP: resolve skill for trigger
  LOOP->>LLM: messages + TOOL_SCHEMAS
  alt tool_calls returned
    LLM-->>LOOP: assistant message with tool calls
    LOOP->>LOOP: lease_guard, cancel check, governors
    LOOP->>T: dispatch(tool, args)
    T->>SB: read/write/exec via active backend
    SB-->>T: output (capped, redacted)
    T-->>LOOP: tool result text
    LOOP->>LOOP: persist TOOL_CALL / FILE_CHANGED / COMMAND_RUN
    LOOP->>LLM: result appended, next iteration
  else no tool calls
    LLM-->>LOOP: final text
    LOOP-->>SVC: LoopResult(summary, ok, stalled?, lease_lost?, cancelled?)
  end
```

## Tool reference

Eight tools. Every path is repository-relative. `paths.resolve()` rejects empty paths, NUL bytes, absolute paths, `~`, drive letters and `..` escapes. `paths.is_sensitive()` blocks `.env*`, `.git/*`, `*.pem`, `*.key`, and names containing `secret`, `token` or `credentials` for read, write, edit and search.

| Tool | Arguments | Returns | Notes |
| --- | --- | --- | --- |
| `list_directory` | `path="."` | newline-separated entries, dirs suffixed `/` | Max 500 entries, then a truncation note |
| `read_file` | `path`, `offset=1`, `limit=200` | header + numbered range | Header states `lines X-Y of N` |
| `search_code` | `pattern`, `include=""` | `path:line` matches | `rg` if present, else `grep`; max 120 lines; sensitive hits dropped |
| `write_file` | `path`, `content` | `WROTE <path> (n bytes)` | Creates parent dirs |
| `edit_file` | `path`, `old`, `new` | `EDITED <path>` or an error | Exact match, then a whitespace-tolerant unique-block fallback; refuses ambiguous or no-op edits |
| `run_command` | `command`, `cwd="."` | structured block | `exit_code`, `cwd`, `duration_ms`, `timed_out`, stdout/stderr sections |
| `git_status` | — | `git status --porcelain=v1 -uall` | Under Firecracker, guest edits are synced to the host first |
| `git_diff` | — | `--stat` + capped unified diff | Same guest→host reconciliation |

### The `run_command` contract

```text
exit_code: <int|null>      # null ONLY on timeout; authoritative success signal
cwd: <repo-relative dir>
duration_ms: <int>
timed_out: <true|false>
--- stdout ---
...
--- stderr ---
...
```

Two deliberate behaviours:

1. **Raw `git` is refused under Firecracker.** The guest has no `.git`, so `git status` would fail with exit 128/129 and the model would burn turns rediscovering it. `_is_raw_git()` detects `git` as the first token of any `&&` segment and returns an error naming `git_status` / `git_diff` as the correct tools.
2. **Output is capped and redacted.** `_cap()` first calls `sandbox.redact()` (registered installation tokens), then truncates at `TOOL_OUTPUT_MAX_BYTES` (20 000) with a byte count.

### `edit_file` fallback, in detail

Models routinely lose indentation when copying YAML or Python blocks. `_apply_edit` therefore:

1. tries an exact single-occurrence replacement;
2. otherwise normalises CRLF, strips blank leading/trailing lines from `old`, and searches for a **unique** contiguous run of lines comparing `line.strip()`;
3. re-indents the replacement per line to the file's own indentation, preserving the model's relative indentation;
4. refuses when the match is ambiguous, when the found block contains tabs (indentation is semantic), or when the result is byte-identical (a no-op is reported as an error, never as success).

When no match is found it returns the closest lines with line numbers so the model can copy exact text.

## Budgets and governors

All values default from `backend/app/config.py` and are validated at startup.

| Control | Setting | Default | Effect |
| --- | --- | --- | --- |
| Iterations | `LLM_MAX_ITERATIONS` | 100 | Hard stop on loop turns |
| CI iterations | `LLM_CI_MAX_ITERATIONS` | 100 | Separate CI backstop |
| Per-run wall clock | `LLM_MAX_RUNTIME_S` | 3600 | Loop deadline |
| Cumulative agent budget | `AGENT_BUDGET_S` | 7200 | Shared across initial run and follow-up rounds |
| Per-command wall clock | `COMMAND_TIMEOUT_S` | 180 | One tool/process call |
| Per-request timeout | `LLM_TIMEOUT_S` | 120 | One provider call |
| Requests per task | `MAX_LLM_REQUESTS_PER_TASK` | 1000 | Task-wide provider calls |
| Requests per CI task | `LLM_CI_MAX_REQUESTS_PER_TASK` | 30 | Task-wide for CI |
| Input tokens | `MAX_INPUT_TOKENS_PER_TASK` / `_CI_TASK` | 0 (off) / 300000 | Provider-reported totals |
| Output bytes | `LLM_MAX_OUTPUT_BYTES` | 200000 | Summary cap |

Governors that keep the loop from spinning without acting:

| Governor | Setting | Default | Behaviour |
| --- | --- | --- | --- |
| Repeated reads | `LLM_REPEAT_SUPPRESS_READS` | 3 | Identical read answered from cache, then suppressed |
| Repeated commands | `LLM_REPEAT_SUPPRESS_COMMANDS` | 3 | Identical command not re-executed |
| Repeated failed edits | `LLM_REPEAT_SUPPRESS_FAILED_EDITS` | 5 | Identical failing edit blocked with a strategy hint |
| Reads per path | `LLM_MAX_READS_PER_PATH` | 4 | Further reads of one path return "act on what you have" |
| Stall window | `LLM_STALL_WINDOW` | 8 | Consecutive steps without new evidence ⇒ nudge, then stop as `stalled` |

A stalled loop is reported as `stalled`, never as a successful `COMPLETED`. `stall` appears in the activity feed as an error-kind row.

## Context and history

`context.py` builds a `TaskContext` once per run: repository, trigger type, issue or CI struct, branch, base commit, and the resolved skill. The model never constructs filesystem paths; the workspace path is injected by the service.

History compaction (`LLM_HISTORY_GROUPS`, `LLM_CONTEXT_MAX_CHARS`) keeps only the last few exchange groups and bounds the serialized conversation. Tool results are capped per category:

| Setting | Default | Category |
| --- | --- | --- |
| `LLM_TOOL_RESULT_MAX_CHARS` | 3000 | generic tool output |
| `LLM_READ_RESULT_MAX_CHARS` | 10000 | `read_file` / `git_diff` (a targeted read needs the exact failing lines) |
| `LLM_MAX_TOKENS` | 4096 | completion cap per call |

## Skills

`resolve_skill(trigger_type)` maps exactly two triggers:

| Trigger | Skill | Instruction document |
| --- | --- | --- |
| `issue` | `fix-issues` | `agent/skills/fix_issues.md` |
| `ci` | `ci-repair` | `agent/instructions/CI_REPAIR.md` |

Anything else raises `UnknownSkill`, and the caller fails safe to `BLOCKED`. A missing instruction file emits `SKILL_LOAD_FALLBACK` and continues with the base prompt — a recorded warning, not a silent substitution.

## Progress reporting

The loop persists events as it works, not at the end:

| Event | When |
| --- | --- |
| `TOOL_CALL` | Every dispatched tool call, with tool name, args (minus bodies), ok/blocked, step |
| `FILE_CHANGED` | After a successful write/edit |
| `COMMAND_RUN` | After a command, with `exit_code`, `duration_ms`, `timed_out` |
| `AGENT_STARTED` / `AGENT_FINISHED` | Loop boundaries |
| `LEASE_RENEWED` / `LEASE_LOST` | Heartbeat and fencing |
| `USAGE_LIMIT_HIT` | Request/token/daily cap hit |

`frontend/src/activity.ts` merges `FILE_CHANGED`/`COMMAND_RUN` into the matching `TOOL_CALL` row by `tool` + `step`, which is why the feed shows one row per action instead of three.

## What the agent cannot do

This is a hard architectural boundary, not a prompt instruction:

- It cannot branch, commit, push, or open a pull request. No tool reaches `publisher` or the GitHub API for writes.
- It cannot see another task's workspace. Each run's tools are bound to one workspace path.
- It cannot read or write sensitive files.
- It cannot install a package outside the sandbox, or reach the network except through the host egress allowlist.
- It cannot exceed its budget: the loop, the queue job and the lease each bound it independently.

## Next

- [Queue and worker architecture](queue-and-worker-architecture.md)
- [Sandbox security](../security/sandbox-security.md)
- [LLM providers](../integrations/llm-providers.md)
- [Configuration reference](../reference/configuration-reference.md)
