"""Typed Pydantic schemas for probe results, diagnostics, and subagent triage."""

from __future__ import annotations

import json
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator


class CompatQuirk(BaseModel):
    """A single provider/model request compatibility issue detected during probing."""

    parameter: str = Field(description="Affected request parameter (e.g. max_tokens, temperature, tools).")
    status_code: int = Field(description="HTTP status returned by the upstream endpoint.")
    summary: str = Field(description="Concise explanation of the incompatibility.")
    workaround: str = Field(description="Actionable workaround or adapter adjustment.")


class EndpointDiagnosticReport(BaseModel):
    """Structured diagnostic output returned by the primary probe agent."""

    target_name: str = Field(description="Human-readable label of the probed endpoint.")
    provider: str = Field(description="Configured OpenMinion provider or preset.")
    model: str = Field(description="Target model or deployment id.")
    overall_status: Literal["healthy", "degraded", "incompatible", "unreachable"] = Field(
        description="Overall readiness verdict for OpenMinion workloads."
    )
    baseline_latency_ms: float = Field(description="Observed latency in milliseconds for a minimal completion.")
    native_tools_supported: bool = Field(
        description="Whether the endpoint reliably emits OpenAI-compatible native tool calls."
    )
    detected_quirks: list[CompatQuirk] = Field(
        default_factory=list,
        description="List of request-shaping incompatibilities observed during live probing.",
    )
    regression_summary: str = Field(
        description="Comparison against prior probe history in local session storage."
    )
    recommended_next_steps: list[str] = Field(
        default_factory=list,
        description="Concrete engineering actions for an OpenMinion / Cortensor builder.",
    )


class SubagentTriageResult(BaseModel):
    """Structured root-cause analysis returned by the bounded triage subagent."""

    severity: Literal["low", "medium", "high", "critical"] = Field(
        description="Impact level for OpenMinion SDK builders."
    )
    root_cause: str = Field(description="Concise technical root cause.")
    openminion_adapter_gap: str = Field(
        description="Specific gap or roughness in OpenMinion 0.1.x if applicable."
    )
    recommended_config_snippet: str = Field(
        default="{}",
        description="Recommended JSON snippet or setup command with no secrets.",
    )

    @field_validator("recommended_config_snippet", mode="before")
    @classmethod
    def _coerce_snippet(cls, value: Any) -> str:
        if isinstance(value, (dict, list)):
            return json.dumps(value, indent=2)
        return str(value or "{}")
