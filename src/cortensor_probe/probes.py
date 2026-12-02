"""Pure HTTP compatibility probes and durable JSONL probe history store."""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

from cortensor_probe.config import TargetEndpoint
from cortensor_probe.env_loader import redact_mapping, redact_secrets


def _headers_for_target(target: TargetEndpoint, api_key: str) -> dict[str, str]:
    headers = {"Content-Type": "application/json"}
    if target.auth_mode == "api-key":
        headers["api-key"] = api_key
    else:
        headers["Authorization"] = f"Bearer {api_key}"
    return headers


def _chat_url(target: TargetEndpoint) -> str:
    url = f"{target.base_url.rstrip('/')}/chat/completions"
    if target.api_version and "api-version=" not in url:
        sep = "&" if "?" in url else "?"
        url = f"{url}{sep}api-version={target.api_version}"
    return url


def run_endpoint_compat_probes(
    target: TargetEndpoint,
    api_key: str,
    *,
    timeout_seconds: float = 30.0,
) -> dict[str, Any]:
    """Probe an OpenAI-compatible endpoint for baseline health and OpenMinion request quirks."""
    if not target.base_url:
        return {
            "reachable": False,
            "error": "No base_url configured for target endpoint.",
            "checks": [],
            "detected_quirks": [],
        }

    headers = _headers_for_target(target, api_key)
    url = _chat_url(target)

    checks: list[dict[str, Any]] = []
    quirks: list[dict[str, Any]] = []
    baseline_latency_ms = 0.0
    reachable = False

    def _run_case(name: str, payload: dict[str, Any]) -> dict[str, Any]:
        t0 = time.perf_counter()
        try:
            resp = httpx.post(url, headers=headers, json=payload, timeout=timeout_seconds)
            dt_ms = round((time.perf_counter() - t0) * 1000.0, 1)
            entry: dict[str, Any] = {
                "check": name,
                "status_code": resp.status_code,
                "latency_ms": dt_ms,
                "ok": resp.status_code == 200,
            }
            if resp.status_code == 200:
                data = resp.json()
                msg = (data.get("choices") or [{}])[0].get("message") or {}
                entry["content_preview"] = str(msg.get("content") or "")[:120]
                entry["tool_calls_count"] = len(msg.get("tool_calls") or [])
                entry["usage"] = data.get("usage") or {}
            else:
                entry["error"] = redact_secrets(resp.text[:300])
            return entry
        except Exception as exc:
            dt_ms = round((time.perf_counter() - t0) * 1000.0, 1)
            return {
                "check": name,
                "status_code": 0,
                "latency_ms": dt_ms,
                "ok": False,
                "error": redact_secrets(f"{type(exc).__name__}: {exc}"),
            }

    # 1. Minimal baseline completion
    base_res = _run_case(
        "baseline_completion",
        {
            "model": target.model,
            "messages": [{"role": "user", "content": "Reply with the single word OK."}],
        },
    )
    checks.append(base_res)
    if base_res["ok"]:
        reachable = True
        baseline_latency_ms = float(base_res["latency_ms"])

    # 2. OpenMinion max_tokens compatibility check
    max_tok_res = _run_case(
        "openminion_max_tokens",
        {
            "model": target.model,
            "messages": [{"role": "user", "content": "Reply OK."}],
            "max_tokens": 32,
        },
    )
    checks.append(max_tok_res)
    if not max_tok_res["ok"] and max_tok_res["status_code"] == 400:
        err = str(max_tok_res.get("error") or "")
        if "max_tokens" in err:
            quirks.append(
                {
                    "parameter": "max_tokens",
                    "status_code": 400,
                    "summary": "Model rejects legacy max_tokens and requires max_completion_tokens.",
                    "workaround": "Rewrite max_tokens -> max_completion_tokens in OpenAIProvider or CompatProxy.",
                }
            )

    # 3. Non-default temperature check
    temp_res = _run_case(
        "openminion_temperature_0_2",
        {
            "model": target.model,
            "messages": [{"role": "user", "content": "Reply OK."}],
            "temperature": 0.2,
        },
    )
    checks.append(temp_res)
    if not temp_res["ok"] and temp_res["status_code"] == 400:
        err = str(temp_res.get("error") or "")
        if "temperature" in err:
            quirks.append(
                {
                    "parameter": "temperature",
                    "status_code": 400,
                    "summary": "Model rejects non-default temperature values (only default=1 supported).",
                    "workaround": "Omit temperature unless explicitly supported by the model capability profile.",
                }
            )

    # 4. Native tool calling check (raw OpenMinion shape first, then reasoning_effort='none')
    sample_tool = [
        {
            "type": "function",
            "function": {
                "name": "ping_node",
                "description": "Check whether a node id is online.",
                "parameters": {
                    "type": "object",
                    "properties": {"node_id": {"type": "string"}},
                    "required": ["node_id"],
                },
            },
        }
    ]
    tool_raw = _run_case(
        "native_tools_default",
        {
            "model": target.model,
            "messages": [{"role": "user", "content": "Use ping_node on node alpha-1."}],
            "tools": sample_tool,
            "tool_choice": "auto",
        },
    )
    checks.append(tool_raw)
    native_tools_supported = bool(tool_raw["ok"] and tool_raw.get("tool_calls_count", 0) > 0)

    if not tool_raw["ok"] and tool_raw["status_code"] == 400:
        err = str(tool_raw.get("error") or "")
        if "reasoning_effort" in err:
            quirks.append(
                {
                    "parameter": "reasoning_effort+tools",
                    "status_code": 400,
                    "summary": "Model rejects /chat/completions function tools unless reasoning_effort='none'.",
                    "workaround": "Inject reasoning_effort='none' when sending tools to /chat/completions.",
                }
            )
            tool_fixed = _run_case(
                "native_tools_with_reasoning_effort_none",
                {
                    "model": target.model,
                    "reasoning_effort": "none",
                    "messages": [{"role": "user", "content": "Use ping_node on node alpha-1."}],
                    "tools": sample_tool,
                    "tool_choice": "auto",
                },
            )
            checks.append(tool_fixed)
            native_tools_supported = bool(
                tool_fixed["ok"] and tool_fixed.get("tool_calls_count", 0) > 0
            )

    return redact_mapping(
        {
            "target_name": target.name,
            "provider_preset": target.provider_preset,
            "model": target.model,
            "reachable": reachable,
            "baseline_latency_ms": baseline_latency_ms,
            "native_tools_supported": native_tools_supported,
            "checks": checks,
            "detected_quirks": quirks,
            "probed_at_utc": datetime.now(timezone.utc).isoformat(),
        }
    )


class ProbeHistoryStore:
    """Append-only JSONL history store for cross-session regression comparisons."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def append(self, record: dict[str, Any]) -> None:
        safe = redact_mapping(record)
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(safe, ensure_ascii=True) + "\n")

    def recent(self, limit: int = 5) -> list[dict[str, Any]]:
        if not self.path.is_file():
            return []
        lines = [ln.strip() for ln in self.path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        entries: list[dict[str, Any]] = []
        for ln in lines[-limit:]:
            try:
                entries.append(json.loads(ln))
            except json.JSONDecodeError:
                continue
        return entries
