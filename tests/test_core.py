"""Fast unit and local loopback integration tests for cortensor-probe."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest

from cortensor_probe.compat_proxy import (
    CompatProxy,
    CompatProxyConfig,
    normalize_chat_payload,
)
from cortensor_probe.config import (
    TargetEndpoint,
    resolve_target_endpoint,
    write_isolated_openminion_config,
)
from cortensor_probe.env_loader import load_dotenv, redact_mapping, redact_secrets
from cortensor_probe.models import SubagentTriageResult
from cortensor_probe.probes import ProbeHistoryStore, run_endpoint_compat_probes


def test_redact_secrets_and_mapping(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "SuperSecretAzureKey123456")
    raw = "Authorization: Bearer SuperSecretAzureKey123456 failed"
    cleaned = redact_secrets(raw)
    assert "SuperSecretAzureKey123456" not in cleaned
    assert "[REDACTED]" in cleaned

    data = redact_mapping(
        {
            "api_key": "SuperSecretAzureKey123456",
            "api_key_env": "AZURE_OPENAI_API_KEY",
            "nested": [{"note": "key=SuperSecretAzureKey123456"}],
        }
    )
    assert data["api_key"] == "[REDACTED]"
    assert data["api_key_env"] == "AZURE_OPENAI_API_KEY"
    assert "SuperSecretAzureKey123456" not in data["nested"][0]["note"]


def test_load_dotenv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("# comment\nTEST_PROBE_VAR=hello-world\n", encoding="utf-8")
    monkeypatch.delenv("TEST_PROBE_VAR", raising=False)
    loaded = load_dotenv(env_file)
    assert loaded == {"TEST_PROBE_VAR": "hello-world"}


def test_normalize_chat_payload() -> None:
    cfg = CompatProxyConfig(upstream_base_url="https://example.test/openai/v1", api_key="k")
    payload = {
        "model": "gpt-6-luna",
        "messages": [{"role": "user", "content": "hi"}],
        "max_tokens": 64,
        "temperature": 0.2,
        "tools": [{"type": "function", "function": {"name": "ping"}}],
    }
    normalized, rewrites = normalize_chat_payload(payload, cfg)
    assert "max_tokens" not in normalized
    assert normalized["max_completion_tokens"] == 64
    assert "temperature" not in normalized
    assert normalized["reasoning_effort"] == "none"
    assert "max_tokens->max_completion_tokens" in rewrites
    assert "injected_reasoning_effort=none" in rewrites


def test_write_isolated_openminion_config_for_presets(tmp_path: Path) -> None:
    portal = TargetEndpoint(
        name="Cortensor Portal",
        provider_preset="cortensor-portal",
        base_url="https://api.cortensor.app/v1",
        model="oss-20b",
        api_key_env="CORTENSOR_API_KEY",
    )
    cfg_path = write_isolated_openminion_config(
        tmp_path, target=portal, effective_base_url=portal.base_url
    )
    loaded = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert loaded["agents"]["probe"]["provider"] == "openai"
    assert loaded["agents"]["probe"]["default_channel"] == "console"
    assert loaded["providers"]["openai"]["api_key_env"] == "CORTENSOR_API_KEY"
    assert loaded["providers"]["openai"]["provider_identity"]["preset"] == "cortensor-portal"

    router = TargetEndpoint(
        name="Cortensor Router",
        provider_preset="cortensor-router",
        base_url="http://127.0.0.1:8080/api/v2/completions",
        model="gpt-oss-20b",
        api_key_env="CORTENSOR_API_KEY",
    )
    cfg_path2 = write_isolated_openminion_config(
        tmp_path, target=router, effective_base_url=router.base_url
    )
    loaded2 = json.loads(cfg_path2.read_text(encoding="utf-8"))
    assert loaded2["agents"]["probe"]["provider"] == "cortensor"
    assert loaded2["providers"]["cortensor"]["model"] == "gpt-oss-20b"


def test_resolve_target_endpoint_invalid() -> None:
    with pytest.raises(ValueError, match="Unknown preset"):
        resolve_target_endpoint("nonexistent-preset")


def test_compat_proxy_and_probe_quirk_detection() -> None:
    """Spin up a fake Azure gpt-6-luna endpoint and verify both probe detection and proxy rewrite."""
    received_bodies: list[dict[str, Any]] = []

    class _MockUpstream(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            received_bodies.append(body)

            if "max_tokens" in body:
                self._reply(400, {"error": {"message": "'max_tokens' is not supported"}})
                return
            if body.get("temperature") not in (None, 1, 1.0):
                self._reply(400, {"error": {"message": "'temperature' only default 1 supported"}})
                return
            if body.get("tools") and body.get("reasoning_effort") != "none":
                self._reply(400, {"error": {"message": "set reasoning_effort to 'none'"}})
                return

            if body.get("tools"):
                resp = {
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": None,
                                "tool_calls": [
                                    {
                                        "id": "call_1",
                                        "type": "function",
                                        "function": {
                                            "name": "ping_node",
                                            "arguments": '{"node_id":"alpha-1"}',
                                        },
                                    }
                                ],
                            }
                        }
                    ],
                    "usage": {"prompt_tokens": 12, "completion_tokens": 8},
                }
            else:
                resp = {
                    "choices": [{"message": {"role": "assistant", "content": "OK"}}],
                    "usage": {"prompt_tokens": 5, "completion_tokens": 2},
                }
            self._reply(200, resp)

        def _reply(self, code: int, data: dict[str, Any]) -> None:
            encoded = json.dumps(data).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(encoded)

    upstream = ThreadingHTTPServer(("127.0.0.1", 0), _MockUpstream)
    thread = threading.Thread(target=upstream.serve_forever, daemon=True)
    thread.start()
    host, port = upstream.server_address[:2]
    upstream_url = f"http://{host}:{port}/openai/v1"

    try:
        target = TargetEndpoint(
            name="Mock Azure Foundry",
            provider_preset="azure-v1",
            base_url=upstream_url,
            model="gpt-6-luna",
            api_key_env="AZURE_OPENAI_API_KEY",
            needs_compat_proxy=True,
        )
        probe_res = run_endpoint_compat_probes(target, "dummy-key", timeout_seconds=5.0)
        assert probe_res["reachable"] is True
        assert probe_res["native_tools_supported"] is True
        quirk_params = {q["parameter"] for q in probe_res["detected_quirks"]}
        assert quirk_params == {"max_tokens", "temperature", "reasoning_effort+tools"}

        with CompatProxy(CompatProxyConfig(upstream_base_url=upstream_url, api_key="dummy-key")) as proxy:
            resp = httpx.post(
                f"{proxy.base_url}/chat/completions",
                headers={"Authorization": "Bearer ignored"},
                json={
                    "model": "gpt-6-luna",
                    "messages": [{"role": "user", "content": "ping"}],
                    "max_tokens": 32,
                    "temperature": 0.2,
                    "tools": [{"type": "function", "function": {"name": "ping_node"}}],
                },
                timeout=5.0,
            )
            assert resp.status_code == 200
            metrics = proxy.snapshot_metrics()
            assert len(metrics) == 1
            assert metrics[0]["tool_calls_returned"] == 1
            assert "max_tokens->max_completion_tokens" in metrics[0]["rewrites"]
    finally:
        upstream.shutdown()
        upstream.server_close()


def test_probe_history_store(tmp_path: Path) -> None:
    store = ProbeHistoryStore(tmp_path / "history.jsonl")
    assert store.recent() == []
    store.append({"model": "gpt-6-luna", "baseline_latency_ms": 512.0})
    store.append({"model": "gpt-6-luna", "baseline_latency_ms": 480.0})
    recent = store.recent(limit=5)
    assert len(recent) == 2
    assert recent[-1]["baseline_latency_ms"] == 480.0


def test_subagent_triage_coerces_dict_snippet() -> None:
    res = SubagentTriageResult.model_validate(
        {
            "severity": "medium",
            "root_cause": "max_tokens rejected",
            "openminion_adapter_gap": "hardcoded max_tokens",
            "recommended_config_snippet": {"model": "gpt-6-luna"},
        }
    )
    assert '"gpt-6-luna"' in res.recommended_config_snippet

