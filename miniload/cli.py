"""MiniLoad CLI client for CI pipelines and local usage.

Exits non-zero (1) whenever a run fails thresholds or ends incomplete so CI
jobs can gate deployments on load-test results.
"""

from __future__ import annotations

import json
import os
import time
import uuid

import httpx
import typer

app = typer.Typer(add_completion=False, help="MiniLoad CLI — CI-friendly load testing client.")


def _headers(api_key: str, idempotency_key: str | None = None) -> dict[str, str]:
    h = {"X-API-Key": api_key}
    if idempotency_key:
        h["Idempotency-Key"] = idempotency_key
    return h


def _defaults(controller: str | None, api_key: str | None) -> tuple[str, str]:
    ctrl = (controller or os.getenv("MINILOAD_CONTROLLER_URL", "http://localhost:8000")).rstrip("/")
    key = api_key or os.getenv("MINILOAD_API_KEYS", "dev-api-key-change-me").split(",")[0].strip()
    return ctrl, key


@app.command("run")
def run_test(
    url: str = typer.Option(..., "--url", help="Target URL (allowlisted local target)"),
    name: str = typer.Option("cli-test", "--name", help="Test name"),
    mode: str = typer.Option("open", "--mode", help="open or closed"),
    rate: float = typer.Option(50.0, "--rate", help="Requests/sec (open mode)"),
    vus: int = typer.Option(10, "--vus", help="Virtual users (closed mode)"),
    duration: int = typer.Option(10, "--duration", help="Duration in seconds"),
    timeout: float = typer.Option(5.0, "--timeout", help="Per-request timeout in seconds"),
    max_p95: float | None = typer.Option(None, "--max-p95", help="Pass threshold: p95 latency ms"),
    max_p99: float | None = typer.Option(None, "--max-p99", help="Pass threshold: p99 latency ms"),
    max_error_rate: float | None = typer.Option(
        None, "--max-error-rate", help="Pass threshold: error rate (0.01 = 1%)"
    ),
    min_rps: float | None = typer.Option(None, "--min-rps", help="Pass threshold: minimum RPS"),
    idempotency_key: str | None = typer.Option(None, "--idempotency-key", help="Idempotency key"),
    controller: str | None = typer.Option(None, "--controller", help="Controller base URL"),
    api_key: str | None = typer.Option(None, "--api-key", help="Controller API key"),
) -> None:
    """Create a test, run it to completion, print JSON results, exit non-zero on FAIL."""
    ctrl, key = _defaults(controller, api_key)
    thresholds: dict[str, float] = {}
    if max_p95 is not None:
        thresholds["p95_ms"] = max_p95
    if max_p99 is not None:
        thresholds["p99_ms"] = max_p99
    if max_error_rate is not None:
        thresholds["error_rate"] = max_error_rate
    if min_rps is not None:
        thresholds["min_rps"] = min_rps

    idem = idempotency_key or str(uuid.uuid4())
    with httpx.Client(timeout=30.0) as client:
        r = client.post(
            f"{ctrl}/tests",
            headers=_headers(key),
            json={
                "name": name,
                "target_url": url,
                "mode": mode,
                "rate_rps": rate,
                "virtual_users": vus,
                "duration_sec": duration,
                "timeout_sec": timeout,
                "thresholds": thresholds,
            },
        )
        r.raise_for_status()
        cfg = r.json()

        r = client.post(
            f"{ctrl}/tests/{cfg['id']}/runs",
            headers=_headers(key, idempotency_key=idem),
            json={},
        )
        r.raise_for_status()
        run = r.json()
        run_id = run["id"]
        typer.echo(f"Started run {run_id} (workers={run['expected_workers']})", err=True)

        deadline = time.monotonic() + duration + timeout + 20.0
        while time.monotonic() < deadline:
            sr = client.get(f"{ctrl}/runs/{run_id}", headers=_headers(key))
            sr.raise_for_status()
            cur = sr.json()
            if cur["status"] in ("completed", "stopped", "failed", "incomplete"):
                break
            time.sleep(0.5)

        res_resp = client.get(f"{ctrl}/runs/{run_id}/results", headers=_headers(key))
        res_resp.raise_for_status()
        results = res_resp.json()
        typer.echo(json.dumps(results, indent=2))

        verdict = results.get("verdict")
        if verdict != "PASS":
            typer.echo(
                f"VERDICT: {verdict} — {'; '.join(results.get('verdict_reasons', []))}",
                err=True,
            )
            raise typer.Exit(code=1)
        typer.echo("VERDICT: PASS", err=True)


@app.command("stop")
def stop_run(
    run_id: str = typer.Argument(...),
    controller: str | None = typer.Option(None, "--controller"),
    api_key: str | None = typer.Option(None, "--api-key"),
) -> None:
    """Stop a running test."""
    ctrl, key = _defaults(controller, api_key)
    with httpx.Client(timeout=15.0) as client:
        r = client.post(f"{ctrl}/runs/{run_id}/stop", headers=_headers(key))
        r.raise_for_status()
        typer.echo(json.dumps(r.json(), indent=2))


@app.command("results")
def get_results(
    run_id: str = typer.Argument(...),
    controller: str | None = typer.Option(None, "--controller"),
    api_key: str | None = typer.Option(None, "--api-key"),
) -> None:
    """Fetch results for a run; exits non-zero if verdict != PASS."""
    ctrl, key = _defaults(controller, api_key)
    with httpx.Client(timeout=15.0) as client:
        r = client.get(f"{ctrl}/runs/{run_id}/results", headers=_headers(key))
        r.raise_for_status()
        results = r.json()
        typer.echo(json.dumps(results, indent=2))
        if results.get("verdict") != "PASS":
            raise typer.Exit(code=1)


@app.command("limit")
def find_limit(
    test_config_id: str = typer.Argument(...),
    start_rps: float = typer.Option(50.0, "--start-rps"),
    step_rps: float = typer.Option(50.0, "--step-rps"),
    max_rps: float = typer.Option(500.0, "--max-rps"),
    step_duration: int = typer.Option(5, "--step-duration"),
    controller: str | None = typer.Option(None, "--controller"),
    api_key: str | None = typer.Option(None, "--api-key"),
) -> None:
    """Run ascending load steps until thresholds break and report highest passing RPS."""
    ctrl, key = _defaults(controller, api_key)
    with httpx.Client(timeout=600.0) as client:
        r = client.post(
            f"{ctrl}/limits/find",
            headers=_headers(key),
            json={
                "test_config_id": test_config_id,
                "start_rps": start_rps,
                "step_rps": step_rps,
                "max_rps": max_rps,
                "step_duration_sec": step_duration,
            },
        )
        r.raise_for_status()
        data = r.json()
        typer.echo(json.dumps(data, indent=2))
        if data.get("highest_passing_rps") is None:
            raise typer.Exit(code=1)


@app.command("analyze")
def analyze_run(
    run_id: str = typer.Argument(...),
    controller: str | None = typer.Option(None, "--controller"),
    api_key: str | None = typer.Option(None, "--api-key"),
) -> None:
    """Generate and print a grounded AI analysis report for a run."""
    ctrl, key = _defaults(controller, api_key)
    with httpx.Client(timeout=60.0) as client:
        r = client.post(f"{ctrl}/runs/{run_id}/analyze", headers=_headers(key))
        r.raise_for_status()
        report = r.json()
        typer.echo(json.dumps(report, indent=2))
        if not report.get("verified"):
            raise typer.Exit(code=2)


if __name__ == "__main__":
    app()
