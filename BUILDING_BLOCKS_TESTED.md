# Building Blocks Tested — OpenMinion `0.1.24`

**Environment:**
- OS: Windows 11 (`win32`, AMD64)
- Python: `3.13.17`
- OpenMinion: `0.1.24` (PyPI wheel)
- Real model tested: Azure AI Foundry OpenAI v1 endpoint (`gpt-6-luna`), plus local mock upstream for unit/integration tests
- Cortensor Portal / Gemma4: Not tested live (no Portal key available during this build); preset config (`cortensor-portal` and `cortensor-router`) is implemented and unit-tested.

---

## Summary Matrix

| Building Block | Status | Notes |
|---|---|---|
| `@tool` decorator (`min_scope`, `dangerous`, `idempotent`) | **Worked** | Clean Pydantic argument schema derivation, temporary run-scoped registration, and automatic cleanup. |
| `Agent(..., tools=..., forced_tools=...)` | **Worked** | Reliably exposed user tools and enforced `forced_tools` in `0.1.24`. |
| `Agent.run_stream(..., on_delta=...)` | **Worked** | Emitted 38–41 progress events per diagnostic turn while returning the typed `AgentRunResult`. |
| `Agent(..., output_type=BaseModel)` | **Partial / Rough** | Post-hoc validation only; does not send `response_format` or schema to provider. Also `result.text` is prefixed with `<agent_id>: `, relying on `_extract_json_object()` fallback. |
| `subagent(parent, ...)` | **Worked** | Clean runtime sharing, isolated context, bounded `timeout_seconds`, and typed `SubagentTriageResult` handback. |
| `approval_callback` (allow & deny) | **Worked** | Triggered reliably for `min_scope="WRITE_SAFE", dangerous=True`. Both `True` (export succeeded) and `False` (export blocked, zero files written) verified live. |
| `APIRuntime.submit_turn()` + `handle.stream()` | **Worked** | Streamed 12 typed `TurnChunk` events (`status#1..10`, `final_text#11`, `status#12`) on an existing session. |
| Isolated config (`OPENMINION_HOME`, `agents.json`) | **Bug Found** | Hand-written `agents.json` matching official docs without `default_channel` crashes with `RuntimeError: inbound authenticity denied (reason=invalid_channel, mode=warn)`. |
| `OpenAIProvider` compatibility (`adapter.py`) | **Gap Found** | Hardcodes `max_tokens`, sends non-default `temperature`, and does not set `reasoning_effort="none"` for tools on newer reasoning models (`gpt-6-luna`), causing HTTP 400s. |
| SDK startup & runtime bootstrap on Windows | **Rough** | `from openminion.api import Agent` eagerly loads 1,585 `openminion` modules (2,206 total); `APIRuntime` eagerly imports all built-in tool plugins even when `tools=[...]` is explicit. |

---

## Detailed Findings & Reproductions

### 1. Bug: Hand-written `agents.json` without `default_channel` fails in `mode=warn`

- **Affected version:** `openminion==0.1.24`
- **Where:**
  - `openminion/services/runtime/ingress/requests.py:116-117`
  - `openminion/modules/controlplane/channels/authenticity.py:82-89`
  - `openminion/services/gateway/security.py:132-135`
- **Steps to reproduce:**
  1. Create a minimal `agents.json` matching the [Configuration docs](https://www.openminion.com/docs/getting-started/configuration/):
     ```json
     {
       "default_agent": "probe",
       "agents": { "probe": { "provider": "openai" } },
       "providers": { "openai": { "model": "gpt-4.1-mini", "api_key_env": "OPENAI_API_KEY" } }
     }
     ```
  2. Run `Agent(agent_id="probe", config_path="agents.json").run("Hello")`.
- **Expected behavior:** `channel` defaults to `"console"` (or `warn` mode logs a warning and allows execution).
- **Actual behavior:** `agent_profile.default_channel` resolves to `""`, `Agent._build_payload()` does not pass `"channel"`, and `enforce_inbound_authenticity` raises:
  ```text
  RuntimeError: inbound authenticity denied (reason=invalid_channel, mode=warn)
  ```
- **Workaround used:** Explicitly set `"default_channel": "console"` under each agent profile in `agents.json`.

### 2. Compatibility Gap: Newer OpenAI / Azure AI Foundry models reject `OpenAIProvider` request defaults

- **Affected version:** `openminion==0.1.24`
- **Where:** `openminion/modules/llm/providers/openai/adapter.py:657-664` and `request_compatibility.py:61-72`
- **Observed live against Azure AI Foundry (`gpt-6-luna` on `/openai/v1/chat/completions`):**
  - Sending `max_tokens: 32` -> **HTTP 400** (`'max_tokens' is not supported with this model. Use 'max_completion_tokens' instead.`)
  - Sending `temperature: 0.2` -> **HTTP 400** (`'temperature' does not support 0.2 with this model. Only the default (1) value is supported.`)
  - Sending `tools` without `reasoning_effort: "none"` -> **HTTP 400** (`Function tools with reasoning_effort are not supported for gpt-6-luna in /v1/chat/completions. To use function tools, use /v1/responses or set reasoning_effort to 'none'.`)
  - Sending `tools` **with** `reasoning_effort: "none"` -> **HTTP 200** (1.7–2.9s latency, valid native `tool_calls`).
- **Workaround used:** Built an in-process loopback `CompatProxy` (`src/cortensor_probe/compat_proxy.py`) that rewrites these fields transparently and captures request telemetry.

### 3. Rough Edge: `Agent(output_type=BaseModel)` relies on post-hoc parsing + `<agent_id>:` prefix

- **Where:** `openminion/api/agent.py:253-278`
- **Observation:**
  - `Agent(output_type=...)` does not pass OpenAI `response_format` or inject the Pydantic schema into the system prompt.
  - Furthermore, `APIRuntime.run_turn()` returns `body` prefixed with `"<agent_id>: "` (e.g., `"probe: {...}"`), so `model_validate_json(text)` fails on the first attempt and always falls back to `_extract_json_object(text)`.
  - If the model outputs prose or echoes a raw tool JSON object before the final JSON, `_extract_json_object` extracts the wrong JSON block and raises `AgentOutputValidationError`.
- **Workaround used:** Included an explicit concise JSON key template in `instructions` and added a Pydantic `field_validator` to coerce dict-valued snippet fields cleanly.

### 4. Rough Edge: Eager module & tool-plugin imports cause slow startup on Windows

- **Measured on Windows 11 / Python 3.13 (`openminion==0.1.24`):**
  - `import openminion` -> instant (uses `_LAZY_EXPORTS`)
  - `from openminion.api import Agent` -> loads **1,585 `openminion` modules** (`2,206` total `sys.modules`):
    - Cold (no `.pyc`): `1,516s` (Windows filesystem + Defender overhead across ~2,774 `.py` files)
    - First warm (`.pyc` present, cold OS cache): `150.8s`
    - Warm OS cache: `7.3s – 39.1s`
  - First `agent.run()` additionally executes `build_runtime_bootstrap()`, importing all built-in tool plugins (search/serper, graph, ops, etc.) even when the caller explicitly passed `tools=[...]`.

### 5. Observation: High LLM call fan-out per SDK turn

- **Measured via `CompatProxy` telemetry:**
  - Our 4-step workflow (primary probe turn + subagent triage + approval export + `submit_turn`) issued **18 `/chat/completions` HTTP calls** (~4.5 LLM round-trips per user turn, 17 of which carried tool contracts).
  - Latency was ~1.1s–5.5s per call on Azure AI Foundry (plus one 14.1s call), completing comfortably within a 120s per-turn timeout.
  - On slower decentralized inference endpoints (such as Cortensor Portal during Alpha capacity limits), 4–5 internal model calls per user turn can compound latency significantly.
