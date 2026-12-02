"""Core OpenMinion 0.1 SDK diagnostic workflow for Cortensor Hackathon #5."""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from cortensor_probe.compat_proxy import CompatProxy, CompatProxyConfig
from cortensor_probe.config import (
    TargetEndpoint,
    resolve_target_endpoint,
    write_isolated_openminion_config,
)
from cortensor_probe.env_loader import load_dotenv, redact_mapping, redact_secrets
from cortensor_probe.models import EndpointDiagnosticReport, SubagentTriageResult
from cortensor_probe.probes import ProbeHistoryStore, run_endpoint_compat_probes


@dataclass
class ApprovalEvent:
    tool_name: str
    args: dict[str, Any]
    approval_id: str
    decision: bool


@dataclass
class WorkflowRunSummary:
    target_name: str
    provider_preset: str
    model: str
    session_id: str
    openminion_version: str
    sdk_import_seconds: float
    total_seconds: float
    diagnostic_report: EndpointDiagnosticReport | None = None
    triage_result: SubagentTriageResult | None = None
    follow_up_text: str | None = None
    submitted_turn_chunks: list[str] = field(default_factory=list)
    stream_events_seen: int = 0
    approval_events: list[ApprovalEvent] = field(default_factory=list)
    exported_bundle_path: str | None = None
    proxy_metrics: list[dict[str, Any]] = field(default_factory=list)
    raw_probe_snapshot: dict[str, Any] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)


def _format_markdown_bundle(
    *,
    summary_data: dict[str, Any],
) -> str:
    report = summary_data.get("diagnostic_report") or {}
    triage = summary_data.get("triage_result") or {}
    quirks = report.get("detected_quirks") or []
    lines = [
        f"# Cortensor Probe Diagnostic Bundle",
        "",
        f"- **Generated (UTC):** {datetime.now(timezone.utc).isoformat()}",
        f"- **Target:** {summary_data.get('target_name')}",
        f"- **Provider Preset:** `{summary_data.get('provider_preset')}`",
        f"- **Model:** `{summary_data.get('model')}`",
        f"- **OpenMinion Version:** `{summary_data.get('openminion_version')}`",
        f"- **Session ID:** `{summary_data.get('session_id')}`",
        f"- **Overall Status:** `{report.get('overall_status', 'unknown')}`",
        f"- **Baseline Latency:** {report.get('baseline_latency_ms', 0)} ms",
        f"- **Native Tools Supported:** `{report.get('native_tools_supported')}`",
        "",
        "## Detected Compatibility Quirks",
        "",
    ]
    if quirks:
        for q in quirks:
            lines.append(
                f"- **`{q.get('parameter')}` (HTTP {q.get('status_code')}):** "
                f"{q.get('summary')} — *Workaround:* {q.get('workaround')}"
            )
    else:
        lines.append("- None detected.")

    lines.extend(
        [
            "",
            "## Regression Summary",
            "",
            str(report.get("regression_summary") or "No prior runs."),
            "",
            "## Subagent Root-Cause Triage",
            "",
            f"- **Severity:** `{triage.get('severity', 'n/a')}`",
            f"- **Root Cause:** {triage.get('root_cause', 'n/a')}",
            f"- **OpenMinion Adapter Gap:** {triage.get('openminion_adapter_gap', 'n/a')}",
            "",
            "```json",
            str(triage.get("recommended_config_snippet") or "{}"),
            "```",
            "",
            "## Recommended Next Steps",
            "",
        ]
    )
    for step in report.get("recommended_next_steps") or []:
        lines.append(f"- {step}")
    lines.append("")
    return "\n".join(lines)


def run_diagnostic_workflow(
    *,
    work_dir: Path,
    preset: str | None = None,
    session_id: str | None = None,
    export_decision: str = "ask",  # "approve", "deny", "ask"
    use_proxy: bool | None = None,
    run_submitted_stream_check: bool = True,
    timeout_seconds: float = 120.0,
    on_status: Callable[[str], None] | None = None,
    approval_prompt_fn: Callable[[str, dict[str, Any], str], bool] | None = None,
) -> WorkflowRunSummary:
    """Execute the full OpenMinion 0.1 diagnostic & triage workflow."""
    started = time.perf_counter()
    emit = on_status or (lambda _msg: None)

    load_dotenv(work_dir / ".env")
    target: TargetEndpoint = resolve_target_endpoint(preset)
    api_key = os.environ.get(target.api_key_env, "").strip()
    if not api_key:
        raise RuntimeError(
            f"Missing credential env var {target.api_key_env} for preset {target.provider_preset!r}."
        )

    # Scope OpenMinion runtime state strictly inside work_dir/.openminion
    om_home = str(work_dir.resolve())
    om_data = str((work_dir / ".openminion").resolve())
    os.environ["OPENMINION_HOME"] = om_home
    os.environ["OPENMINION_DATA_ROOT"] = om_data

    emit("Importing OpenMinion 0.1 Python SDK (first import on Windows may take 1-3 min)...")
    t_import = time.perf_counter()
    import openminion
    from openminion import (
        APIRuntime,
        Agent,
        AgentOutputValidationError,
        ProviderError,
        TurnTimeoutError,
        subagent,
        tool,
    )

    sdk_import_seconds = round(time.perf_counter() - t_import, 2)
    emit(f"Loaded openminion {openminion.__version__} in {sdk_import_seconds:.2f}s")

    resolved_session_id = (session_id or "").strip() or (
        f"cortensor-probe-{datetime.now(timezone.utc).strftime('%Y%m%d')}"
    )
    history_store = ProbeHistoryStore(work_dir / ".openminion" / "probe_history.jsonl")
    artifacts_dir = work_dir / "probe_artifacts"

    summary = WorkflowRunSummary(
        target_name=target.name,
        provider_preset=target.provider_preset,
        model=target.model,
        session_id=resolved_session_id,
        openminion_version=openminion.__version__,
        sdk_import_seconds=sdk_import_seconds,
        total_seconds=0.0,
    )

    proxy_enabled = target.needs_compat_proxy if use_proxy is None else use_proxy
    proxy: CompatProxy | None = None
    effective_base_url = target.base_url
    if proxy_enabled:
        proxy = CompatProxy(
            CompatProxyConfig(
                upstream_base_url=target.base_url,
                api_key=api_key,
                auth_mode=target.auth_mode,
                api_version=target.api_version,
                timeout_seconds=timeout_seconds,
            )
        )
        effective_base_url = proxy.start()
        emit(f"Started local OpenAI compatibility proxy on {effective_base_url}")

    try:
        config_path = write_isolated_openminion_config(
            work_dir,
            target=target,
            effective_base_url=effective_base_url,
            timeout_seconds=timeout_seconds,
        )
        emit(f"Wrote isolated OpenMinion config: {config_path}")

        latest_probe_cache: dict[str, Any] = {}

        # --- OpenMinion @tool definitions (READ_ONLY vs mutating/dangerous) ---

        @tool(min_scope="READ_ONLY", idempotent=True)
        def probe_target_endpoint(probe_timeout_s: int = 30) -> str:
            """Run live HTTP health, latency, and OpenMinion request-compatibility probes against the target endpoint."""
            result = run_endpoint_compat_probes(
                target, api_key, timeout_seconds=float(probe_timeout_s)
            )
            latest_probe_cache.clear()
            latest_probe_cache.update(result)
            summary.raw_probe_snapshot = result
            return json.dumps(result, ensure_ascii=True)

        @tool(min_scope="READ_ONLY", idempotent=True)
        def inspect_openminion_config() -> str:
            """Inspect the active isolated OpenMinion agents.json configuration with all secrets redacted."""
            raw = json.loads(config_path.read_text(encoding="utf-8"))
            return json.dumps(
                redact_mapping(
                    {
                        "config_path": str(config_path),
                        "openminion_version": openminion.__version__,
                        "proxy_active": proxy_enabled,
                        "config": raw,
                    }
                ),
                ensure_ascii=True,
            )

        @tool(min_scope="READ_ONLY", idempotent=True)
        def load_probe_history(limit: int = 5) -> str:
            """Load the most recent redacted probe snapshots from local history for regression comparison."""
            entries = history_store.recent(limit=max(1, min(limit, 20)))
            return json.dumps({"count": len(entries), "recent_runs": entries}, ensure_ascii=True)

        @tool(min_scope="WRITE_SAFE", dangerous=True, idempotent=False)
        def export_redacted_diagnostic_bundle(filename_stem: str) -> str:
            """Write a secret-redacted JSON and Markdown diagnostic report bundle into probe_artifacts/."""
            safe_stem = "".join(
                ch if (ch.isalnum() or ch in ("-", "_")) else "_"
                for ch in (filename_stem or "diagnostic_bundle")
            ).strip("_") or "diagnostic_bundle"
            artifacts_dir.mkdir(parents=True, exist_ok=True)
            bundle_payload = redact_mapping(
                {
                    "target_name": summary.target_name,
                    "provider_preset": summary.provider_preset,
                    "model": summary.model,
                    "session_id": summary.session_id,
                    "openminion_version": summary.openminion_version,
                    "sdk_import_seconds": summary.sdk_import_seconds,
                    "diagnostic_report": (
                        summary.diagnostic_report.model_dump(mode="json")
                        if summary.diagnostic_report is not None
                        else None
                    ),
                    "triage_result": (
                        summary.triage_result.model_dump(mode="json")
                        if summary.triage_result is not None
                        else None
                    ),
                    "raw_probe_snapshot": summary.raw_probe_snapshot,
                    "proxy_metrics": proxy.snapshot_metrics() if proxy else [],
                }
            )
            json_path = artifacts_dir / f"{safe_stem}.json"
            md_path = artifacts_dir / f"{safe_stem}.md"
            json_path.write_text(json.dumps(bundle_payload, indent=2) + "\n", encoding="utf-8")
            md_path.write_text(
                _format_markdown_bundle(summary_data=bundle_payload), encoding="utf-8"
            )
            summary.exported_bundle_path = str(md_path)
            return json.dumps(
                {"status": "exported", "json_path": str(json_path), "markdown_path": str(md_path)}
            )

        def _approval_callback(tool_name: str, args: dict[str, Any], approval_id: str) -> bool:
            safe_args = redact_mapping(args)
            if export_decision == "approve":
                allowed = True
            elif export_decision == "deny":
                allowed = False
            elif approval_prompt_fn is not None:
                allowed = bool(approval_prompt_fn(tool_name, safe_args, approval_id))
            else:
                allowed = False
            summary.approval_events.append(
                ApprovalEvent(
                    tool_name=tool_name,
                    args=safe_args,
                    approval_id=approval_id,
                    decision=allowed,
                )
            )
            emit(
                f"Approval callback triggered for {tool_name} (id={approval_id}): "
                f"{'APPROVED' if allowed else 'DENIED'}"
            )
            return allowed

        def _on_delta(event: object) -> None:
            summary.stream_events_seen += 1

        # --- Step 1: Primary Probe Agent (Tools + Streaming + Structured Output) ---
        emit("Step 1/4: Running primary diagnostic Agent (tools + run_stream + output_type)...")
        with Agent(
            name="cortensor_probe",
            agent_id="probe",
            config_path=str(config_path),
            session_id=resolved_session_id,
            instructions=(
                "You are Cortensor Probe, a diagnostic agent for OpenMinion 0.1 endpoints. "
                "Step 1: Call probe_target_endpoint, inspect_openminion_config, and load_probe_history. "
                "Step 2: Synthesize the results into ONE JSON object (no prose, no markdown fences, "
                "do NOT echo the raw tool JSON). Use these EXACT top-level keys:\n"
                "{\n"
                '  "target_name": string,\n'
                '  "provider": string,\n'
                '  "model": string,\n'
                '  "overall_status": "healthy" | "degraded" | "incompatible" | "unreachable",\n'
                '  "baseline_latency_ms": number,\n'
                '  "native_tools_supported": boolean,\n'
                '  "detected_quirks": [{"parameter": str, "status_code": int, "summary": str, "workaround": str}],\n'
                '  "regression_summary": string,\n'
                '  "recommended_next_steps": [string]\n'
                "}\n"
                "Include EVERY item from probe_target_endpoint's detected_quirks array without omitting any."
            ),
            tools=[probe_target_endpoint, inspect_openminion_config, load_probe_history],
            forced_tools=["probe_target_endpoint"],
            output_type=EndpointDiagnosticReport,
        ) as primary_agent:
            try:
                probe_res = primary_agent.run_stream(
                    (
                        f"Diagnose target endpoint '{target.name}' (preset={target.provider_preset}, "
                        f"model={target.model}). Call all three inspection tools, compare latency against "
                        "load_probe_history, copy every detected quirk, and reply with ONLY the "
                        "EndpointDiagnosticReport JSON object."
                    ),
                    on_delta=_on_delta,
                    timeout_seconds=timeout_seconds,
                )
                summary.diagnostic_report = probe_res.output
                emit(
                    f"Primary report ready: status={probe_res.output.overall_status} "
                    f"latency={probe_res.output.baseline_latency_ms}ms "
                    f"quirks={len(probe_res.output.detected_quirks)} "
                    f"stream_events={summary.stream_events_seen}"
                )
            except AgentOutputValidationError as exc:
                raw_preview = redact_secrets((exc.raw_text or "")[:200])
                summary.errors.append(
                    f"primary_agent: AgentOutputValidationError: {redact_secrets(str(exc))} | raw_preview={raw_preview!r}"
                )
                emit(f"Primary agent validation error (raw_preview={raw_preview!r})")
            except (ProviderError, TurnTimeoutError) as exc:
                summary.errors.append(f"primary_agent: {type(exc).__name__}: {redact_secrets(str(exc))}")
                emit(f"Primary agent error: {type(exc).__name__}: {exc}")

            # Persist probe snapshot to local history for future runs
            if summary.raw_probe_snapshot:
                history_store.append(
                    {
                        "probed_at_utc": summary.raw_probe_snapshot.get("probed_at_utc"),
                        "target_name": target.name,
                        "model": target.model,
                        "baseline_latency_ms": summary.raw_probe_snapshot.get("baseline_latency_ms"),
                        "native_tools_supported": summary.raw_probe_snapshot.get(
                            "native_tools_supported"
                        ),
                        "quirk_count": len(
                            summary.raw_probe_snapshot.get("detected_quirks") or []
                        ),
                    }
                )

            # --- Step 2: Bounded Subagent for Root-Cause Triage ---
            emit("Step 2/4: Delegating compatibility root-cause triage to bounded subagent...")
            triage_child = subagent(
                primary_agent,
                name="compat_triage",
                instructions=(
                    "You are a bounded compatibility triage specialist for OpenMinion 0.1. "
                    "Reply with ONLY ONE raw JSON object (no prose, no markdown fences) using "
                    "these EXACT four keys:\n"
                    "{\n"
                    '  "severity": "low" | "medium" | "high" | "critical",\n'
                    '  "root_cause": string,\n'
                    '  "openminion_adapter_gap": string,\n'
                    '  "recommended_config_snippet": string\n'
                    "}"
                ),
                output_type=SubagentTriageResult,
                timeout_seconds=int(min(timeout_seconds, 90)),
            )
            triage_input = json.dumps(
                {
                    "target_name": target.name,
                    "provider_preset": target.provider_preset,
                    "model": target.model,
                    "diagnostic_report": (
                        summary.diagnostic_report.model_dump(mode="json")
                        if summary.diagnostic_report
                        else None
                    ),
                    "raw_probe_snapshot": summary.raw_probe_snapshot,
                },
                ensure_ascii=True,
            )
            try:
                triage_res = triage_child.run(
                    (
                        "Triage this OpenMinion endpoint diagnostic snapshot and return ONLY "
                        f"raw JSON matching SubagentTriageResult:\n{triage_input}"
                    ),
                    timeout_seconds=min(timeout_seconds, 90.0),
                )
                summary.triage_result = triage_res.output
                emit(f"Subagent triage complete: severity={triage_res.output.severity}")
            except AgentOutputValidationError as exc:
                raw_preview = redact_secrets((exc.raw_text or "")[:200])
                summary.errors.append(
                    f"triage_subagent: AgentOutputValidationError: {redact_secrets(str(exc))} | raw_preview={raw_preview!r}"
                )
                emit(f"Subagent triage validation error (raw_preview={raw_preview!r})")
            except (ProviderError, TurnTimeoutError) as exc:
                summary.errors.append(f"triage_subagent: {type(exc).__name__}: {redact_secrets(str(exc))}")
                emit(f"Subagent triage error: {type(exc).__name__}: {exc}")

            # --- Step 3: Session Continuity + Approval-Gated Export ---
            emit("Step 3/4: Running approval-gated bundle export on same session...")
            export_agent = Agent(
                name="cortensor_exporter",
                runtime=primary_agent._ensure_runtime(),
                agent_id="probe",
                session_id=resolved_session_id,
                instructions=(
                    "You are the operator export step on the same diagnostic session. "
                    "Call export_redacted_diagnostic_bundle once using a concise filename_stem "
                    "based on the model name, then summarize in 2 sentences what was remembered "
                    "from the previous turn in this session and whether the export succeeded or was denied."
                ),
                tools=[export_redacted_diagnostic_bundle],
                forced_tools=["export_redacted_diagnostic_bundle"],
            )
            try:
                export_res = export_agent.run(
                    (
                        f"Export the redacted diagnostic bundle for {target.model} as "
                        f"'{target.provider_preset}_{target.model}_report' and summarize the session verdict."
                    ),
                    timeout_seconds=timeout_seconds,
                    approval_callback=_approval_callback,
                )
                summary.follow_up_text = export_res.text
                emit(
                    f"Export turn complete (approvals_seen={len(summary.approval_events)}, "
                    f"exported={bool(summary.exported_bundle_path)})"
                )
            except (ProviderError, TurnTimeoutError) as exc:
                summary.errors.append(f"export_agent: {type(exc).__name__}: {redact_secrets(str(exc))}")
                emit(f"Export agent error: {type(exc).__name__}: {exc}")

            # --- Step 4: Typed APIRuntime.submit_turn() streaming verification ---
            if run_submitted_stream_check:
                emit("Step 4/4: Exercising APIRuntime.submit_turn() typed TurnChunk stream...")
                try:
                    runtime: APIRuntime = primary_agent._ensure_runtime()
                    handle = runtime.submit_turn(
                        payload={
                            "message": (
                                "In one short sentence, state the model name and overall status "
                                "from our earlier turns in this session."
                            ),
                            "session_id": resolved_session_id,
                            "agent_id": "probe",
                            "timeout_seconds": min(timeout_seconds, 60.0),
                            "deliver": False,
                        }
                    )
                    for chunk in handle.stream():
                        summary.submitted_turn_chunks.append(f"{chunk.kind}#{chunk.sequence}")
                        if chunk.kind == "approval" and chunk.data.get("phase") == "requested":
                            handle.resolve_approval(
                                approval_id=str(chunk.data["approval_id"]),
                                decision="deny",
                            )
                    turn_resp = handle.result(timeout_s=min(timeout_seconds, 60.0))
                    if turn_resp.final_text and not summary.follow_up_text:
                        summary.follow_up_text = turn_resp.final_text
                    emit(
                        f"submit_turn() completed: chunks={len(summary.submitted_turn_chunks)}"
                    )
                except Exception as exc:
                    summary.errors.append(
                        f"submit_turn: {type(exc).__name__}: {redact_secrets(str(exc))}"
                    )
                    emit(f"submit_turn error: {type(exc).__name__}: {exc}")
    finally:
        if proxy is not None:
            summary.proxy_metrics = proxy.snapshot_metrics()
            proxy.stop()

    summary.total_seconds = round(time.perf_counter() - started, 2)
    return summary
