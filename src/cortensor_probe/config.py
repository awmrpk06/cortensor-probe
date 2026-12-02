"""Isolated OpenMinion configuration builders for Azure, Cortensor Portal, Router, and OpenAI."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class TargetEndpoint:
    """Resolved target model endpoint configuration."""

    name: str
    provider_preset: str  # "azure-v1", "cortensor-portal", "cortensor-router", "openai"
    base_url: str
    model: str
    api_key_env: str
    auth_mode: str = "bearer"
    api_version: str | None = None
    needs_compat_proxy: bool = False


def resolve_target_endpoint(preset: str | None = None) -> TargetEndpoint:
    """Resolve the active endpoint from CLI preset or environment variables."""
    chosen = (preset or "").strip().lower()
    if not chosen:
        if os.environ.get("CORTENSOR_API_KEY"):
            chosen = "cortensor-portal"
        elif os.environ.get("AZURE_OPENAI_ENDPOINT") and os.environ.get("AZURE_OPENAI_API_KEY"):
            chosen = "azure-v1"
        elif os.environ.get("OPENAI_API_KEY"):
            chosen = "openai"
        else:
            chosen = "azure-v1"

    if chosen == "azure-v1":
        endpoint = os.environ.get("AZURE_OPENAI_ENDPOINT", "").strip()
        model = os.environ.get("AZURE_OPENAI_DEPLOYMENT", "gpt-6-luna").strip()
        api_version = os.environ.get("AZURE_OPENAI_API_VERSION", "").strip() or None
        is_v1 = "/openai/v1" in endpoint.lower()
        return TargetEndpoint(
            name=f"Azure AI Foundry ({model})",
            provider_preset="azure-v1",
            base_url=endpoint,
            model=model,
            api_key_env="AZURE_OPENAI_API_KEY",
            auth_mode="bearer" if is_v1 else "api-key",
            api_version=None if is_v1 else api_version,
            needs_compat_proxy=True,
        )

    if chosen == "cortensor-portal":
        return TargetEndpoint(
            name="Cortensor Portal",
            provider_preset="cortensor-portal",
            base_url=os.environ.get("CORTENSOR_PORTAL_URL", "https://api.cortensor.app/v1").strip(),
            model=os.environ.get("CORTENSOR_PORTAL_MODEL", "oss-20b").strip(),
            api_key_env="CORTENSOR_API_KEY",
            auth_mode="bearer",
            needs_compat_proxy=False,
        )

    if chosen == "cortensor-router":
        return TargetEndpoint(
            name="Cortensor Direct Router",
            provider_preset="cortensor-router",
            base_url=os.environ.get(
                "CORTENSOR_ROUTER_URL", "http://127.0.0.1:8080/api/v2/completions"
            ).strip(),
            model=os.environ.get("CORTENSOR_ROUTER_MODEL", "gpt-oss-20b").strip(),
            api_key_env="CORTENSOR_API_KEY",
            auth_mode="bearer",
            needs_compat_proxy=False,
        )

    if chosen == "openai":
        return TargetEndpoint(
            name="OpenAI Native",
            provider_preset="openai",
            base_url=os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1").strip(),
            model=os.environ.get("OPENAI_MODEL", "gpt-4.1-mini").strip(),
            api_key_env="OPENAI_API_KEY",
            auth_mode="bearer",
            needs_compat_proxy=False,
        )

    raise ValueError(
        f"Unknown preset {preset!r}. Expected one of: azure-v1, cortensor-portal, cortensor-router, openai"
    )


def write_isolated_openminion_config(
    work_dir: Path,
    *,
    target: TargetEndpoint,
    effective_base_url: str,
    timeout_seconds: float = 120.0,
) -> Path:
    """Create a secret-free OpenMinion agents.json isolated inside work_dir/.openminion."""
    om_dir = work_dir / ".openminion"
    om_dir.mkdir(parents=True, exist_ok=True)
    config_path = om_dir / "agents.json"

    if target.provider_preset == "cortensor-router":
        config_data: dict[str, Any] = {
            "default_agent": "probe",
            "agents": {
                "probe": {"provider": "cortensor", "default_channel": "console"},
                "triage": {"provider": "cortensor", "default_channel": "console"},
            },
            "providers": {
                "cortensor": {
                    "model": target.model,
                    "api_key_env": target.api_key_env,
                    "base_url": effective_base_url,
                    "timeout_seconds": timeout_seconds,
                }
            },
        }
    else:
        provider_block: dict[str, Any] = {
            "model": target.model,
            "api_key_env": target.api_key_env,
            "base_url": effective_base_url,
            "timeout_seconds": timeout_seconds,
        }
        if target.provider_preset == "cortensor-portal":
            provider_block["provider_identity"] = {
                "service_vendor": "cortensor",
                "preset": "cortensor-portal",
            }
        config_data = {
            "default_agent": "probe",
            "agents": {
                "probe": {"provider": "openai", "default_channel": "console"},
                "triage": {"provider": "openai", "default_channel": "console"},
            },
            "providers": {
                "openai": provider_block,
            },
        }

    config_path.write_text(json.dumps(config_data, indent=2) + "\n", encoding="utf-8")
    return config_path
