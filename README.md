# Cortensor Probe (`cortensor-probe`)

**Cortensor Hackathon #5 Submission** — A local-first endpoint diagnostics & compatibility agent built on the **OpenMinion `0.1.24` Python SDK**.

`cortensor-probe` helps Cortensor and OpenMinion builders validate any OpenAI-compatible or Cortensor model endpoint (`cortensor-portal`, `cortensor-router`, Azure AI Foundry, or OpenAI) before deploying real agents: it detects request-shaping incompatibilities, compares latency against local history, delegates root-cause triage to a bounded OpenMinion `subagent`, and gates exporting a secret-redacted incident bundle behind OpenMinion's `approval_callback`.

---

## OpenMinion SDK Workflow

Each `cortensor-probe run` invocation executes a repeatable 4-step workflow inside an isolated `.openminion/` runtime directory (`OPENMINION_HOME` + `OPENMINION_DATA_ROOT`):

1. **Primary Diagnostic Agent (`Agent.run_stream` + `@tool` + `output_type`)**
   - Registers three read-only tools (`@tool(min_scope="READ_ONLY", idempotent=True)`):
     - `probe_target_endpoint` — runs live HTTP checks for baseline completion, `max_tokens`, non-default `temperature`, and native function calling (default vs. `reasoning_effort="none"`).
     - `inspect_openminion_config` — reads the isolated `agents.json` with all secrets redacted.
     - `load_probe_history` — loads prior JSONL probe snapshots for latency & quirk regression tracking.
   - Streams runtime progress events through `Agent.run_stream(..., on_delta=...)` and validates the response into a typed Pydantic `EndpointDiagnosticReport`.
2. **Bounded Subagent Triage (`openminion.subagent`)**
   - Spawns an isolated child agent (`subagent(parent, name="compat_triage", output_type=SubagentTriageResult, timeout_seconds=90)`) sharing the parent's `APIRuntime` without inheriting parent transcript history.
   - Classifies severity, pinpoints OpenMinion adapter gaps, and emits a secret-free config recommendation.
3. **Approval-Gated Bundle Export (`approval_callback` + same `session_id`)**
   - Registers a mutating tool (`@tool(min_scope="WRITE_SAFE", dangerous=True, idempotent=False)`) named `export_redacted_diagnostic_bundle`.
   - OpenMinion's action policy pauses execution and invokes `approval_callback(tool_name, args, approval_id)`.
   - Supports interactive `[y/N]` confirmation, `--export-decision approve`, or `--export-decision deny`. When approved, writes redacted `.json` and `.md` bundles to `probe_artifacts/`.
4. **Typed Submitted-Turn Streaming (`APIRuntime.submit_turn`)**
   - Submits a follow-up turn on the same `session_id`, iterates typed `TurnChunk` events via `handle.stream()`, denies unexpected approvals by default, and reads the final `TurnResponse`.

When targeting endpoints whose models reject OpenMinion's default `/chat/completions` parameters (such as Azure AI Foundry `gpt-6-luna`), `cortensor-probe` automatically starts a zero-dependency in-process loopback proxy (`CompatProxy`) that normalizes requests (`max_tokens` -> `max_completion_tokens`, omits unsupported `temperature`, injects `reasoning_effort="none"` when tools are present) and records sanitized transport telemetry.

---

## Setup

**Requirements:** Python `3.11+` (tested on Python `3.13.17` on Windows 11 with `openminion==0.1.24`).

```bash
git clone https://github.com/awmrpk06/cortensor-probe.git
cd cortensor-probe
python -m venv .venv
```

Activate the virtual environment:
- **Windows (PowerShell):** `.\.venv\Scripts\Activate.ps1`
- **macOS / Linux:** `source .venv/bin/activate`

Install dependencies:
```bash
pip install -e ".[dev]"
```

Configure credentials (never commit `.env`):
```bash
cp .env.example .env
```

Edit `.env` for your provider:
- **Azure AI Foundry / Azure OpenAI v1:** set `AZURE_OPENAI_ENDPOINT`, `AZURE_OPENAI_API_KEY`, `AZURE_OPENAI_DEPLOYMENT`
- **Cortensor Portal:** set `CORTENSOR_API_KEY` (and optional `CORTENSOR_PORTAL_URL`, `CORTENSOR_PORTAL_MODEL`)
- **Cortensor Direct Router:** set `CORTENSOR_API_KEY`, `CORTENSOR_ROUTER_URL`, `CORTENSOR_ROUTER_MODEL`
- **OpenAI:** set `OPENAI_API_KEY` (and optional `OPENAI_MODEL`)

---

## Usage & Working Examples

### 1. Fast HTTP Compatibility Probe (<5 seconds)
Checks endpoint reachability, latency, and OpenMinion request quirks without booting the full runtime:

```bash
cortensor-probe quick-probe --preset azure-v1
```

Example output against Azure AI Foundry (`gpt-6-luna`):
```text
                     Compatibility Matrix: gpt-6-luna
+------------------------------------------------------------------------+
| Check                                   | HTTP | Latency (ms) | Result |
|-----------------------------------------+------+--------------+--------|
| baseline_completion                     | 200  | 3981.3       | PASS   |
| openminion_max_tokens                   | 400  | 790.3        | FAIL   |
| openminion_temperature_0_2              | 400  | 750.8        | FAIL   |
| native_tools_default                    | 400  | 691.2        | FAIL   |
| native_tools_with_reasoning_effort_none | 200  | 1773.7       | PASS   |
+------------------------------------------------------------------------+
```

### 2. Full OpenMinion 0.1 Agent Workflow
Runs all 4 stages (primary streaming agent + tools + structured output, bounded subagent triage, approval-gated export, and `submit_turn()` typed streaming):

```bash
# Interactive approval prompt (default)
cortensor-probe run --preset azure-v1

# Non-interactive approved export
cortensor-probe run --preset azure-v1 --session-id demo-run --export-decision approve

# Verify policy denial path (no files written)
cortensor-probe run --preset azure-v1 --session-id demo-run --export-decision deny

# Run against Cortensor Portal (when CORTENSOR_API_KEY is set)
cortensor-probe run --preset cortensor-portal
```

### 3. Run Automated Tests
```bash
pytest -v
```
Tests cover secret redaction, `.env` loading, OpenAI request normalization, isolated config generation for all 4 presets (`azure-v1`, `cortensor-portal`, `cortensor-router`, `openai`), live local loopback quirk detection & proxy metrics, history persistence, and structured output coercion.

---

## Submission Notes

- **Building Blocks Tested:** see [`BUILDING_BLOCKS_TESTED.md`](BUILDING_BLOCKS_TESTED.md)
- **What We Learned & Actionable Feedback:** see [`WHAT_WE_LEARNED.md`](WHAT_WE_LEARNED.md)

## License

Apache-2.0 — see [`LICENSE`](LICENSE).
