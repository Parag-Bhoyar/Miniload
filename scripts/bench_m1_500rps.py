"""Milestone 1 acceptance script: 500 RPS for 60s within ±2% against /fast."""

from __future__ import annotations

import argparse
import asyncio
import json

from miniload.worker.engine import EngineConfig, LoadEngine


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default="http://127.0.0.1:8080/fast")
    parser.add_argument("--rate", type=float, default=500.0)
    parser.add_argument("--duration", type=float, default=60.0)
    parser.add_argument("--tolerance", type=float, default=0.02, help="0.02 = ±2%")
    args = parser.parse_args()

    cfg = EngineConfig(
        target_url=args.url,
        mode="open",
        rate_rps=args.rate,
        duration_sec=args.duration,
        timeout_sec=5.0,
    )
    summary = await LoadEngine(cfg).run()
    err_pct = abs(summary.achieved_rps - args.rate) / args.rate
    passed = err_pct <= args.tolerance

    print(
        json.dumps(
            {
                "requested_rps": args.rate,
                "achieved_rps": summary.achieved_rps,
                "rate_error_pct": round(err_pct * 100.0, 3),
                "tolerance_pct": round(args.tolerance * 100.0, 3),
                "passed": passed,
                "total_requests": summary.total_requests,
                "ok_count": summary.ok_count,
                "error_rate": summary.error_rate,
                "p50_ms": summary.p50_ms,
                "p95_ms": summary.p95_ms,
                "p99_ms": summary.p99_ms,
                "max_ms": summary.max_ms,
            },
            indent=2,
        )
    )
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
