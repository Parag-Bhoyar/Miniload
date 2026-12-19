"""Profile a single worker: find where rate accuracy breaks (before vs after pooling)."""

from __future__ import annotations

import argparse
import asyncio
import cProfile
import io
import json
import pstats

from miniload.worker.engine import EngineConfig, LoadEngine


async def _run_sweep(url: str, rates: list[float], duration: float, reuse_session: bool) -> list[dict]:
    results = []
    for rate in rates:
        cfg = EngineConfig(
            target_url=url,
            mode="open",
            rate_rps=rate,
            duration_sec=duration,
            timeout_sec=5.0,
            reuse_session=reuse_session,
        )
        summary = await LoadEngine(cfg).run()
        drift_pct = abs(summary.achieved_rps - rate) / rate * 100.0
        results.append(
            {
                "reuse_session": reuse_session,
                "requested_rps": rate,
                "achieved_rps": summary.achieved_rps,
                "drift_pct": round(drift_pct, 2),
                "accurate_within_2pct": drift_pct <= 2.0,
                "p99_ms": summary.p99_ms,
                "error_rate": summary.error_rate,
            }
        )
    return results


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default="http://127.0.0.1:8080/fast")
    parser.add_argument("--duration", type=float, default=5.0)
    parser.add_argument("--rates", default="100,250,500,1000,1500")
    parser.add_argument("--profile-rate", type=float, default=500.0)
    args = parser.parse_args()

    rates = [float(x.strip()) for x in args.rates.split(",") if x.strip()]

    print("Running BEFORE (reuse_session=False, new session per request)...")
    before = await _run_sweep(args.url, rates, args.duration, reuse_session=False)

    print("Running AFTER (reuse_session=True, pooled keep-alive + DNS cache)...")
    after = await _run_sweep(args.url, rates, args.duration, reuse_session=True)

    # Capture cProfile snapshot for the optimized worker
    pr = cProfile.Profile()
    pr.enable()
    await LoadEngine(
        EngineConfig(
            target_url=args.url,
            mode="open",
            rate_rps=args.profile_rate,
            duration_sec=3.0,
            reuse_session=True,
        )
    ).run()
    pr.disable()
    buf = io.StringIO()
    pstats.Stats(pr, stream=buf).sort_stats("tottime").print_stats(12)

    print(json.dumps({"before_naive": before, "after_pooled": after}, indent=2))
    print("\n--- cProfile top functions (after_pooled) ---")
    print(buf.getvalue())


if __name__ == "__main__":
    asyncio.run(main())
