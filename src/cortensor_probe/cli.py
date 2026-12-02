"""Rich CLI entrypoint for Cortensor Probe."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from cortensor_probe.config import resolve_target_endpoint
from cortensor_probe.env_loader import load_dotenv
from cortensor_probe.probes import run_endpoint_compat_probes
from cortensor_probe.workflow import run_diagnostic_workflow

console = Console()


def _cmd_quick_probe(args: argparse.Namespace) -> int:
    work_dir = Path(args.work_dir).resolve()
    load_dotenv(work_dir / ".env")
    target = resolve_target_endpoint(args.preset)
    api_key = os.environ.get(target.api_key_env, "").strip()
    if not api_key:
        console.print(f"[red]Missing {target.api_key_env} for preset {target.provider_preset}[/red]")
        return 1

    console.print(f"Probing [bold]{target.name}[/bold] ({target.base_url}) ...")
    res = run_endpoint_compat_probes(target, api_key, timeout_seconds=args.timeout)

    table = Table(title=f"Compatibility Matrix: {target.model}")
    table.add_column("Check")
    table.add_column("HTTP")
    table.add_column("Latency (ms)")
    table.add_column("Result")
    for chk in res.get("checks") or []:
        status_str = "[green]PASS[/green]" if chk["ok"] else "[red]FAIL[/red]"
        table.add_row(
            str(chk["check"]),
            str(chk["status_code"]),
            str(chk["latency_ms"]),
            status_str,
        )
    console.print(table)

    if res.get("detected_quirks"):
        console.print("\n[yellow]Detected OpenMinion Request Quirks:[/yellow]")
        for q in res["detected_quirks"]:
            console.print(f"  - [bold]{q['parameter']}[/bold]: {q['summary']}")
            console.print(f"    Workaround: {q['workaround']}")

    if args.json:
        print(json.dumps(res, indent=2))
    return 0 if res.get("reachable") else 2


def _cmd_run(args: argparse.Namespace) -> int:
    work_dir = Path(args.work_dir).resolve()

    def _interactive_approve(tool_name: str, tool_args: dict, approval_id: str) -> bool:
        console.print(
            Panel(
                f"Tool: [bold]{tool_name}[/bold]\n"
                f"Approval ID: {approval_id}\n"
                f"Args: {json.dumps(tool_args, ensure_ascii=True)}",
                title="OpenMinion Approval Request",
                border_style="yellow",
            )
        )
        ans = input("Allow this action? [y/N]: ").strip().lower()
        return ans in ("y", "yes")

    summary = run_diagnostic_workflow(
        work_dir=work_dir,
        preset=args.preset,
        session_id=args.session_id,
        export_decision=args.export_decision,
        use_proxy=None if args.proxy == "auto" else (args.proxy == "on"),
        run_submitted_stream_check=not args.skip_submit_turn,
        timeout_seconds=args.timeout,
        on_status=lambda msg: console.print(f"[cyan]>[/cyan] {msg}"),
        approval_prompt_fn=_interactive_approve,
    )

    console.print()
    if summary.diagnostic_report is not None:
        rep = summary.diagnostic_report
        console.print(
            Panel(
                f"Target: [bold]{rep.target_name}[/bold] ({rep.model})\n"
                f"Status: [bold]{rep.overall_status}[/bold]\n"
                f"Baseline Latency: {rep.baseline_latency_ms} ms\n"
                f"Native Tools Supported: {rep.native_tools_supported}\n"
                f"Quirks Found: {len(rep.detected_quirks)}\n"
                f"Regression: {rep.regression_summary}",
                title="EndpointDiagnosticReport (OpenMinion output_type)",
                border_style="green",
            )
        )

    if summary.triage_result is not None:
        tr = summary.triage_result
        console.print(
            Panel(
                f"Severity: [bold]{tr.severity}[/bold]\n"
                f"Root Cause: {tr.root_cause}\n"
                f"OpenMinion Gap: {tr.openminion_adapter_gap}",
                title="SubagentTriageResult (Bounded Subagent)",
                border_style="magenta",
            )
        )

    if summary.exported_bundle_path:
        console.print(f"[green]Exported redacted bundle:[/green] {summary.exported_bundle_path}")

    if summary.errors:
        console.print("[red]Errors recorded:[/red]")
        for err in summary.errors:
            console.print(f"  - {err}")

    if args.json:
        out = {
            "target_name": summary.target_name,
            "provider_preset": summary.provider_preset,
            "model": summary.model,
            "session_id": summary.session_id,
            "openminion_version": summary.openminion_version,
            "sdk_import_seconds": summary.sdk_import_seconds,
            "total_seconds": summary.total_seconds,
            "stream_events_seen": summary.stream_events_seen,
            "submitted_turn_chunks": summary.submitted_turn_chunks,
            "approval_events": [
                {
                    "tool_name": e.tool_name,
                    "approval_id": e.approval_id,
                    "decision": e.decision,
                }
                for e in summary.approval_events
            ],
            "exported_bundle_path": summary.exported_bundle_path,
            "proxy_metrics": summary.proxy_metrics,
            "diagnostic_report": (
                summary.diagnostic_report.model_dump(mode="json")
                if summary.diagnostic_report
                else None
            ),
            "triage_result": (
                summary.triage_result.model_dump(mode="json")
                if summary.triage_result
                else None
            ),
            "follow_up_text": summary.follow_up_text,
            "errors": summary.errors,
        }
        print(json.dumps(out, indent=2))

    return 0 if summary.diagnostic_report is not None and not summary.errors else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cortensor-probe",
        description="OpenMinion 0.1 endpoint & model diagnostics agent (Cortensor Hackathon #5).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_quick = sub.add_parser(
        "quick-probe",
        help="Run fast HTTP compatibility checks without loading the full OpenMinion runtime.",
    )
    p_quick.add_argument("--preset", default=None, help="azure-v1 | cortensor-portal | cortensor-router | openai")
    p_quick.add_argument("--work-dir", default=".", help="Project working directory containing .env")
    p_quick.add_argument("--timeout", type=float, default=30.0)
    p_quick.add_argument("--json", action="store_true", help="Print full JSON result")
    p_quick.set_defaults(func=_cmd_quick_probe)

    p_run = sub.add_parser(
        "run",
        help="Run the full OpenMinion 0.1 diagnostic, subagent triage, approval export, and streaming workflow.",
    )
    p_run.add_argument("--preset", default=None, help="azure-v1 | cortensor-portal | cortensor-router | openai")
    p_run.add_argument("--work-dir", default=".", help="Project working directory")
    p_run.add_argument("--session-id", default=None, help="Explicit OpenMinion session_id")
    p_run.add_argument(
        "--export-decision",
        choices=["ask", "approve", "deny"],
        default="ask",
        help="Approval posture for export_redacted_diagnostic_bundle",
    )
    p_run.add_argument(
        "--proxy",
        choices=["auto", "on", "off"],
        default="auto",
        help="Control local OpenAI compatibility proxy",
    )
    p_run.add_argument("--skip-submit-turn", action="store_true")
    p_run.add_argument("--timeout", type=float, default=120.0)
    p_run.add_argument("--json", action="store_true")
    p_run.set_defaults(func=_cmd_run)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
