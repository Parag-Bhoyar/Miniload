"""Standalone single-worker CLI runner (used for Milestone 1 experiments)."""

from __future__ import annotations

import asyncio
import json

import typer

from miniload.worker.engine import EngineConfig, LoadEngine

cli = typer.Typer(add_completion=False, help="Run a single MiniLoad worker locally (Milestone 1).")


@cli.command()
def run(
    url: str = typer.Option(..., "--url", help="Target URL (local server you own)"),
    mode: str = typer.Option("open", "--mode", help="Load model: open or closed"),
    rate: float = typer.Option(100.0, "--rate", help="Requests per second (open mode)"),
    vus: int = typer.Option(10, "--vus", help="Virtual users (closed mode)"),
    duration: float = typer.Option(10.0, "--duration", help="Duration in seconds"),
    timeout: float = typer.Option(5.0, "--timeout", help="Per-request timeout in seconds"),
    naive: bool = typer.Option(False, "--naive", help="Disable session pooling (baseline)"),
) -> None:
    cfg = EngineConfig(
        target_url=url,
        mode=mode,
        rate_rps=rate,
        virtual_users=vus,
        duration_sec=duration,
        timeout_sec=timeout,
        reuse_session=not naive,
    )
    summary = asyncio.run(LoadEngine(cfg).run())
    out = {
        "mode": summary.mode,
        "duration_sec": summary.duration_sec,
        "scheduled_requests": summary.scheduled_requests,
        "total_requests": summary.total_requests,
        "achieved_rps": summary.achieved_rps,
        "ok_count": summary.ok_count,
        "http_error_count": summary.http_error_count,
        "timeout_count": summary.timeout_count,
        "connect_error_count": summary.connect_error_count,
        "other_error_count": summary.other_error_count,
        "error_rate": summary.error_rate,
        "bytes_received": summary.bytes_received,
        "p50_ms": summary.p50_ms,
        "p95_ms": summary.p95_ms,
        "p99_ms": summary.p99_ms,
        "service_p99_ms_uncorrected": summary.service_p99_ms,
        "max_ms": summary.max_ms,
    }
    typer.echo(json.dumps(out, indent=2))


if __name__ == "__main__":
    cli()
