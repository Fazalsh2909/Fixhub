# Batched execution (`execute_code`)

`execute_code` lets the agent run one bounded bash or python script that does
several related steps in a single model round trip: search, inspect, read a
targeted range, apply a scoped edit, run the focused test, and report a
summary. It is **off by default** and must stay off until a live-model
benchmark shows it helps.

## What it is not

- It is not a second execution backend. The script is dispatched through
  `app.sandbox.backend.run_command`, so it runs in the same task Firecracker
  microVM as `run_command`, with the same jailed cwd, scrubbed environment,
  command denylist, output caps and process-group kill.
- It is not a replacement for understanding the repository. The prompt tells
  the model to batch related steps, not to hide the whole task in one script.
- It does not change publishing. FixHub still owns the diff, commit, branch,
  push and pull request. A successful script is not a successful task: the
  normal verification and publishing gates still decide the result.
- There is no host fallback. If the guest or the backend is unavailable, the
  tool returns `ERROR: blocked: ...` and nothing runs.

## Configuration

| Variable | Default | Meaning |
| --- | --- | --- |
| `BATCHED_EXECUTION_ENABLED` | `0` | `1` exposes the tool to the model; `0` hides the schema and refuses any call |
| `EXECUTE_CODE_MAX_TIMEOUT_S` | `180` | Per-script timeout ceiling |
| `EXECUTE_CODE_MAX_BYTES` | `50000` | Model-facing output cap (head and tail kept) |
| `EXECUTE_CODE_MAX_SCRIPT_CHARS` | `20000` | Input script size cap |

`app.config.validate_settings()` rejects any `BATCHED_EXECUTION_ENABLED` value
other than `0` or `1`, and any non-positive limit.

## Bounds enforced per call

- Script character limit and non-empty script.
- `language` must be `bash` or `python`; `working_directory` must resolve
  inside the task workspace (absolute paths, `..` and symlink escapes are
  rejected).
- Timeout is the tightest of the model request, `EXECUTE_CODE_MAX_TIMEOUT_S`,
  `COMMAND_TIMEOUT_S`, and **the runtime left in the agent deadline**. When no
  runtime is left the tool refuses instead of starting a script.
- Cancellation is checked during execution and the whole process group is
  killed. A cancelled or timed-out script reports `cancelled` / `timed_out`
  and `exit_code: null`.
- Registered secrets are redacted from output exactly as for `run_command`.

## Result contract

The rendering is line-oriented and stable:

```text
language: python
statements: 4
script_chars: 132
output_bytes: 812
cancelled: false
cancelled_uncertain: false
truncated: false
timeout_seconds: 60
exit_code: 0
cwd: .
duration_ms: 421
timed_out: false
--- stdout ---
...
--- stderr ---
...
```

`exit_code` is authoritative: `null` means timeout or cancellation, and a
non-zero value is a failed script. The agent loop parses this block, so a
failed script is never counted as a successful action, a patch, or evidence.

`statements` is an estimate (one non-blank, non-comment line) recorded for
observability only. It never affects scoring or publishing.

## Events and accounting

The `TOOL_CALL` event for `execute_code` carries `language`, `exit_code`,
`duration_ms`, `statements`, `script_chars`, `output_bytes`, `timed_out`,
`cancelled`, `cancelled_uncertain`, `truncated`, `timeout_seconds`, plus a
bounded, redacted output preview. The script text is never persisted. The run
also counts `execute_code_calls` and `script_time_s`, and a successful script
counts as one command in the agent budget.

## Enabling it

1. Run the focused suites on a Linux host that can reach the sandbox:
   `pytest tests/test_execute_code.py tests/test_execute_code_validation.py tests/test_cancel_uncertain_safety.py tests/test_agent_loop.py -q`.
2. On a KVM host, run `BATCHED_EXECUTION_ENABLED=1 bash tests/benchmark/firecracker-smoke.sh`
   to prove the guest path end to end.
3. Run the live-model comparison in `tests/benchmark/live-30-50.md`
   (Mode A `0` vs Mode B `1`) and compare success rate, model round trips and
   tool calls.
4. Only if Mode B is not worse, set `BATCHED_EXECUTION_ENABLED=1` in the
   worker environment (systemd drop-in or `.env` read by the worker) and
   restart the worker service. Start with one worker instance.
5. Watch the task events for `execute_code` counts, `timed_out` and
   `cancelled_uncertain`, and check that publish still happens through the
   normal gate.

## Rollback

Set `BATCHED_EXECUTION_ENABLED=0` and restart the worker. The schema
disappears, the tool refuses every call, and the individual tools
(`run_command`, `read_file`, `edit_file`, ...) behave exactly as before. No
data migration is needed.
