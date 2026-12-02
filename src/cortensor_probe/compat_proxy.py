"""Zero-dependency loopback compatibility proxy for OpenMinion -> Azure/reasoning endpoints.

OpenMinion 0.1.24's OpenAIProvider sends:
  - POST {base_url}/chat/completions
  - Authorization: Bearer <key>
  - max_tokens (rejected by newer Azure/OpenAI reasoning models such as gpt-6-luna)
  - non-default temperature (rejected by models that only accept default 1)
  - tools without reasoning_effort="none" (rejected by gpt-6-luna in /v1/chat/completions)

This local loopback proxy normalizes those request parameters transparently and records
sanitized transport telemetry (never logging API keys) for diagnostic reporting.
"""

from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlencode, urlparse

import httpx


@dataclass
class ProxyRequestMetric:
    path: str
    status_code: int
    latency_ms: float
    rewrites: list[str] = field(default_factory=list)
    tool_calls_returned: int = 0
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    error_preview: str | None = None


@dataclass
class CompatProxyConfig:
    upstream_base_url: str
    api_key: str
    auth_mode: str = "bearer"  # "bearer" or "api-key"
    api_version: str | None = None
    rewrite_max_tokens: bool = True
    drop_non_default_temperature: bool = True
    force_reasoning_effort_none_for_tools: bool = True
    timeout_seconds: float = 120.0


def normalize_chat_payload(
    payload: dict[str, Any], cfg: CompatProxyConfig
) -> tuple[dict[str, Any], list[str]]:
    """Apply compatibility normalizations to an OpenAI chat/completions body."""
    body = dict(payload)
    rewrites: list[str] = []

    if cfg.rewrite_max_tokens and "max_tokens" in body:
        val = body.pop("max_tokens")
        if "max_completion_tokens" not in body and val is not None:
            body["max_completion_tokens"] = val
        rewrites.append("max_tokens->max_completion_tokens")

    if cfg.drop_non_default_temperature and "temperature" in body:
        temp = body.get("temperature")
        if temp is not None and float(temp) != 1.0:
            body.pop("temperature", None)
            rewrites.append(f"dropped_temperature({temp})")

    if (
        cfg.force_reasoning_effort_none_for_tools
        and body.get("tools")
        and body.get("reasoning_effort") != "none"
    ):
        body["reasoning_effort"] = "none"
        rewrites.append("injected_reasoning_effort=none")

    return body, rewrites


class CompatProxy:
    """In-process loopback HTTP server normalizing OpenMinion requests to upstream."""

    def __init__(self, config: CompatProxyConfig) -> None:
        self.config = config
        self.metrics: list[ProxyRequestMetric] = []
        self._lock = threading.Lock()
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._client = httpx.Client(timeout=config.timeout_seconds)

    @property
    def base_url(self) -> str:
        if self._server is None:
            raise RuntimeError("CompatProxy is not running")
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}/v1"

    def start(self) -> str:
        proxy = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _build_upstream_url(self) -> str:
                parsed = urlparse(self.path)
                rel = parsed.path
                if rel.startswith("/v1/"):
                    rel = rel[len("/v1") :]
                base = proxy.config.upstream_base_url.rstrip("/")
                url = f"{base}{rel}"
                if proxy.config.api_version and "api-version=" not in url:
                    sep = "&" if "?" in url else "?"
                    url = f"{url}{sep}{urlencode({'api-version': proxy.config.api_version})}"
                return url

            def _upstream_headers(self) -> dict[str, str]:
                headers = {"Content-Type": "application/json"}
                if proxy.config.auth_mode == "api-key":
                    headers["api-key"] = proxy.config.api_key
                else:
                    headers["Authorization"] = f"Bearer {proxy.config.api_key}"
                return headers

            def do_GET(self) -> None:  # noqa: N802
                t0 = time.perf_counter()
                url = self._build_upstream_url()
                try:
                    resp = proxy._client.get(url, headers=self._upstream_headers())
                    dt_ms = (time.perf_counter() - t0) * 1000.0
                    proxy._record(
                        ProxyRequestMetric(
                            path=self.path,
                            status_code=resp.status_code,
                            latency_ms=round(dt_ms, 1),
                        )
                    )
                    self.send_response(resp.status_code)
                    self.send_header("Content-Type", resp.headers.get("content-type", "application/json"))
                    self.end_headers()
                    self.wfile.write(resp.content)
                except Exception as exc:
                    self._send_json_error(502, f"upstream GET failed: {type(exc).__name__}: {exc}")

            def do_POST(self) -> None:  # noqa: N802
                t0 = time.perf_counter()
                length = int(self.headers.get("Content-Length", "0"))
                raw_body = self.rfile.read(length) if length > 0 else b"{}"
                try:
                    payload = json.loads(raw_body.decode("utf-8"))
                except json.JSONDecodeError as exc:
                    self._send_json_error(400, f"invalid JSON body: {exc}")
                    return

                rewrites: list[str] = []
                if isinstance(payload, dict) and self.path.rstrip("/").endswith("/chat/completions"):
                    payload, rewrites = normalize_chat_payload(payload, proxy.config)

                is_stream = isinstance(payload, dict) and bool(payload.get("stream"))
                url = self._build_upstream_url()
                try:
                    if is_stream:
                        with proxy._client.stream(
                            "POST", url, headers=self._upstream_headers(), json=payload
                        ) as resp:
                            self.send_response(resp.status_code)
                            self.send_header(
                                "Content-Type",
                                resp.headers.get("content-type", "text/event-stream"),
                            )
                            self.end_headers()
                            for chunk in resp.iter_bytes():
                                if chunk:
                                    self.wfile.write(chunk)
                                    self.wfile.flush()
                            dt_ms = (time.perf_counter() - t0) * 1000.0
                            proxy._record(
                                ProxyRequestMetric(
                                    path=self.path,
                                    status_code=resp.status_code,
                                    latency_ms=round(dt_ms, 1),
                                    rewrites=rewrites,
                                )
                            )
                    else:
                        resp = proxy._client.post(
                            url, headers=self._upstream_headers(), json=payload
                        )
                        dt_ms = (time.perf_counter() - t0) * 1000.0
                        tool_calls_count = 0
                        prompt_tokens = None
                        completion_tokens = None
                        error_preview = None
                        if resp.status_code == 200:
                            try:
                                parsed_resp = resp.json()
                                choices = parsed_resp.get("choices") or []
                                if choices and isinstance(choices[0], dict):
                                    msg = choices[0].get("message") or {}
                                    tcs = msg.get("tool_calls") or []
                                    tool_calls_count = len(tcs) if isinstance(tcs, list) else 0
                                usage = parsed_resp.get("usage") or {}
                                prompt_tokens = usage.get("prompt_tokens")
                                completion_tokens = usage.get("completion_tokens")
                            except Exception:
                                pass
                        else:
                            error_preview = resp.text[:240]

                        proxy._record(
                            ProxyRequestMetric(
                                path=self.path,
                                status_code=resp.status_code,
                                latency_ms=round(dt_ms, 1),
                                rewrites=rewrites,
                                tool_calls_returned=tool_calls_count,
                                prompt_tokens=prompt_tokens,
                                completion_tokens=completion_tokens,
                                error_preview=error_preview,
                            )
                        )
                        self.send_response(resp.status_code)
                        self.send_header(
                            "Content-Type",
                            resp.headers.get("content-type", "application/json"),
                        )
                        self.end_headers()
                        self.wfile.write(resp.content)
                except Exception as exc:
                    dt_ms = (time.perf_counter() - t0) * 1000.0
                    proxy._record(
                        ProxyRequestMetric(
                            path=self.path,
                            status_code=502,
                            latency_ms=round(dt_ms, 1),
                            rewrites=rewrites,
                            error_preview=f"{type(exc).__name__}: {exc}"[:240],
                        )
                    )
                    self._send_json_error(502, f"upstream POST failed: {type(exc).__name__}: {exc}")

            def _send_json_error(self, status: int, message: str) -> None:
                body = json.dumps({"error": {"message": message, "type": "proxy_error"}}).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self.base_url

    def _record(self, metric: ProxyRequestMetric) -> None:
        with self._lock:
            self.metrics.append(metric)

    def snapshot_metrics(self) -> list[dict[str, Any]]:
        with self._lock:
            return [
                {
                    "path": m.path,
                    "status_code": m.status_code,
                    "latency_ms": m.latency_ms,
                    "rewrites": list(m.rewrites),
                    "tool_calls_returned": m.tool_calls_returned,
                    "prompt_tokens": m.prompt_tokens,
                    "completion_tokens": m.completion_tokens,
                    "error_preview": m.error_preview,
                }
                for m in self.metrics
            ]

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
        self._client.close()

    def __enter__(self) -> "CompatProxy":
        self.start()
        return self

    def __exit__(self, *_: object) -> None:
        self.stop()
