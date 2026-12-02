# What We Learned — Actionable Feedback for OpenMinion & Cortensor

Building `cortensor-probe` end-to-end on `openminion==0.1.24` gave us a clear picture of what already feels great in the SDK and where targeted improvements will have the biggest payoff for Cortensor builders.

## What Already Works Well

1. **Ergonomic declarative Python API:** `@tool(...)`, `Agent(...)`, `subagent(parent, ...)`, and `approval_callback` compose cleanly. A developer can build a multi-step, policy-gated, typed agent in a couple hundred lines of readable Python without touching runtime internals.
2. **Real policy enforcement on custom tools:** Marking a decorated tool `min_scope="WRITE_SAFE", dangerous=True` genuinely pauses execution and routes through `approval_callback` before the Python function runs. Both allow and deny decisions behave predictably and safely.
3. **Isolated runtime state:** Setting `OPENMINION_HOME` and `OPENMINION_DATA_ROOT` keeps `agents.json`, SQLite state, telemetry, and artifacts strictly scoped to the project directory — ideal for reproducible hackathon repos and CI.
4. **Typed streaming & telemetry:** Both `Agent.run_stream(..., on_delta=...)` and `APIRuntime.submit_turn()`'s `TurnChunk` iterator expose clean, structured progress without leaking raw provider transport details.

---

## Prioritized Product & SDK Recommendations

### 1. Default `channel` to `"console"` when omitted in `agents.json` (Quick Win / Bug Fix)
- **Problem:** A minimal `agents.json` copied from the Configuration docs omits `default_channel`, causing `Agent.run()` to fail with `RuntimeError: inbound authenticity denied (reason=invalid_channel, mode=warn)`.
- **Suggestion:** In `openminion/services/runtime/ingress/requests.py`, fall back to `"console"` when both `payload.get("channel")` and `agent_profile.default_channel` are empty (`... or agent_profile.default_channel or "console"`), or default `AgentProfile.default_channel = "console"` in config loading.

### 2. Add a Modern OpenAI / Reasoning-Model Capability Profile (High Impact)
- **Problem:** Newer OpenAI and Azure AI Foundry models (`gpt-5*`, `gpt-6*`, `o3*`, `o4*`) reject `max_tokens`, reject non-default `temperature`, and require `reasoning_effort="none"` (or `/v1/responses`) for function tools in `/v1/chat/completions`. Classic Azure deployments also require `api-key` headers and `?api-version=` query params.
- **Suggestion:** Extend `OpenAIRequestCompatProfile` in `openminion/modules/llm/providers/openai/request_compatibility.py` with declarative flags:
  - `use_max_completion_tokens: bool`
  - `omit_non_default_temperature: bool`
  - `tool_call_reasoning_effort: str | None`
  - Optional `auth_header` (`"Authorization"` vs `"api-key"`) and `query_params` in `providers.openai` config.

### 3. Enforce `output_type` Upstream Instead of Post-Hoc Only
- **Problem:** `Agent(output_type=MyModel)` currently parses `result.text` after generation (and has to work around the `"<agent_id>: "` prefix via `_extract_json_object`). Even strong models occasionally wrap or omit fields when they never receive the schema or `response_format`.
- **Suggestion:**
  - Strip any runtime speaker prefix (`"<agent_id>: "`) before validating `output_type`.
  - Pass OpenAI `response_format={"type": "json_schema", ...}` (when supported by the provider profile) or automatically append a compact schema reminder + 1 bounded repair retry on `ValidationError`.

### 4. Lazy-Load `openminion.api` and Built-in Tool Plugins for Faster Local Dev & Windows UX
- **Problem:** `from openminion.api import Agent` eagerly imports 1,585 `openminion` modules, and `APIRuntime` bootstraps all built-in tool families even when the caller supplies an explicit `tools=[...]` allowlist. On Windows this turns quick CLI scripts and pytest runs into 10–150s waits.
- **Suggestion:**
  - Make `openminion/api/__init__.py` use lazy `__getattr__` (matching `openminion/__init__.py`).
  - Defer importing built-in tool plugins in `build_runtime_bootstrap()` until a tool family is actually referenced or requested by the active agent's allowlist.

### 5. Document a "Low Round-Trip / Lean Brain" Mode for Cortensor Portal Builders
- **Problem:** Our 4-turn workflow triggered 18 upstream LLM requests (~4.5 calls per turn). While fine on sub-3s hosted APIs, decentralized inference endpoints (like Cortensor Portal in Mainnet Full Alpha) have higher tail latency, so 4–5 LLM round-trips per turn can quickly trip timeouts.
- **Suggestion:** Expose and document a lightweight `Agent(..., brain_mode="direct")` or single-pass tool-loop option specifically recommended in the Cortensor Portal quickstart, alongside realistic per-turn timeout recommendations.
