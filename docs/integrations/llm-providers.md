# LLM providers

FixHub speaks the OpenAI chat-completions API with function calling. Any endpoint that implements `tools` and `tool_choice` correctly works. Two presets ship with the code, and any user can supply their own key (BYOK).

## Resolution order

```python
# backend/app/config.py::active_llm
if settings.LLM_API_KEY:
    return (settings.LLM_BASE_URL, settings.LLM_API_KEY, settings.LLM_MODEL)
provider = (settings.LLM_PROVIDER or "bynara").strip().lower()
if provider == "xkiro":
    return (settings.XKIRO_BASE_URL, settings.XKIRO_API_KEY, settings.XKIRO_MODEL)
return (settings.BYNARA_BASE_URL, settings.BYNARA_API_KEY, settings.BYNARA_MODEL)
```

Three layers, in priority order:

1. **Task owner's BYOK credential** — resolved per run (`tasks/service.py::_resolve_llm_scope`), applied with `llm/client.py::use_runtime_credential` in a thread-local.
2. **Legacy explicit trio** — `LLM_API_KEY` / `LLM_BASE_URL` / `LLM_MODEL`. Setting `LLM_API_KEY` wins over the provider switch.
3. **Provider preset** — `LLM_PROVIDER=bynara|xkiro`.

An unknown `LLM_PROVIDER` value falls back to `bynara` rather than failing, which is a deliberate lenient default for a non-security setting.

## Presets

| Preset | Base URL | Default model |
| --- | --- | --- |
| `bynara` | `https://router.bynara.id/v1` | `nemotron-3.5-lightning-free` |
| `xkiro` | `https://api.xkiro.com/v1` | `qwen/qwen3-coder-plus:free` |

Both defaults are free-tier models. Latency, not correctness, is the practical constraint: a live run took roughly 20 minutes for 12 tool calls, dominated by provider latency.

`LLM_CI_MODEL` optionally selects a stronger model for CI tasks only. Empty means inherit the task owner's model.

## BYOK (bring your own key)

| Endpoint | Purpose |
| --- | --- |
| `GET /api/llm/providers` | Catalogue: name, label, default base URL, default model, whether a base URL is required, API format |
| `GET /api/llm/credentials` | The user's credentials — never the secret, only `key_hint` |
| `POST /api/llm/credentials` | Save `{provider, api_key, model?, base_url?}` |
| `POST /api/llm/credentials/test` | Live provider check |
| `DELETE /api/llm/credentials/{provider}` | Remove |
| `POST /api/llm/credentials/rotate` | Admin: re-encrypt all credentials under the new master key |

Storage: `llm_credentials` with `UNIQUE (user_id, provider)`. The secret is Fernet-encrypted (`llm/crypto.py`) under `FIXHUB_CREDENTIAL_ENCRYPTION_KEY`. `key_hint` stores only a short suffix so the UI can identify a key without revealing it. The plaintext key is never returned by any endpoint, never logged, and never written to a task event.

Key versioning: `FIXHUB_CREDENTIAL_ENCRYPTION_KEY_PREVIOUS` is accepted for **decryption only** during rotation, so a mixed state stays readable. Rotation procedure: [Secrets and token handling](../security/secrets-and-token-handling.md).

## Request construction

`llm/client.py::chat_completion` sends:

```json
{
  "model": "<resolved model>",
  "messages": [ ...system, ...compacted history... ],
  "tools": [ ...TOOL_SCHEMAS... ],
  "tool_choice": "auto",
  "max_tokens": <LLM_MAX_TOKENS>
}
```

with `Authorization: Bearer <key>` and a JSON content type. Responses are parsed for `choices[0].message.tool_calls` and for usage (`prompt_tokens`, `completion_tokens`, `total_tokens`) when present.

## Error classification

| Condition | Classification | Effect |
| --- | --- | --- |
| 401/403 | `LLMBlockedError` | Task → `BLOCKED` (a credential problem, not a code problem) |
| 429, 5xx, transport error, 200-with-error-body | transient | retried with backoff |
| Timeout | transient | retried, then counts against the budget |
| Repeated failure | `LLMError` | Task → `FAILED` with the real error |

Retry policy: `LLM_RETRY_ATTEMPTS` (4) attempts with backoff `LLM_RETRY_BASE_S` (20 s) doubling each time — 20 s, 40 s, 80 s. Each attempt is bounded by `LLM_TIMEOUT_S` (120 s).

The distinction between `BLOCKED` and `FAILED` is deliberate: a bad key should not read as "the agent tried and failed".

## Usage accounting

`llm_usage` records one row per run scope: `provider`, `model`, `started_at`, `completed_at`, `latency_ms`, `request_count`, `tool_calls`, token totals, `success`, `error_category`.

Per-task enforcement (`MAX_LLM_REQUESTS_PER_TASK`, token caps, `MAX_TASKS_PER_USER_PER_DAY`) reads these rows plus task events. A limit hit writes `USAGE_LIMIT_HIT` and moves the task to `FAILED` with the reason — never a silent truncation.

Token caps default to `0`, meaning **off**, because many providers omit usage. Fabricated counts are never invented: if the provider does not report tokens, token limits simply do not bind while request and daily limits still do.

## Prompt and tool contract

The system prompt (`agent/prompt.py`) plus the skill document define the model's job. The tool schemas are the only way it can act. Since FixHub controls the tool layer, a model cannot be talked into reaching the network, the host or Git: there is no tool for it.

## Cost and wall-clock expectations

| Component | Typical |
| --- | --- |
| One provider request | seconds to tens of seconds on free tiers |
| One issue task | 4–20 tool calls, minutes of wall clock |
| CI repair task | capped at 30 requests |
| Benchmark runtime | ~1.7 s per scenario on a Windows re-run (2.7 s in the committed baseline). Scripted LLM — measures the harness, not the model |

See the recorded trace in [examples/real-ci-repair-trace.md](../examples/real-ci-repair-trace.md) for a real timeline.

## Next

- [Agent architecture](../architecture/agent-architecture.md)
- [Secrets and token handling](../security/secrets-and-token-handling.md)
- [Configuration reference](../reference/configuration-reference.md)
