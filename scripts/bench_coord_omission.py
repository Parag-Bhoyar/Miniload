"""Coordinated omission experiment: closed vs open model during a 5-second stall."""

from __future__ import annotations

import argparse
import asyncio
import json

import aiohttp

from miniload.worker.engine import EngineConfig, LoadEngine


async def _trigger_stall(base_url: str, delay_sec: float, stall_sec: float) -> None:
    await asyncio.sleep(delay_sec)
    async with aiohttp.ClientSession() as session:
        async with session.post(f"{base_url}/stall?seconds={stall_sec}") as resp:
            await resp.read()


async def _run_case(base_url: str, mode: str, rate: float, vus: int, duration: float, stall_sec: float) -> dict:
    cfg = EngineConfig(
        target_url=f"{base_url}/fast",
        mode=mode,
        rate_rps=rate,
        virtual_users=vus,
        duration_sec=duration,
        timeout_sec=max(10.0, stall_sec + 5.0),
    )
    stall_task = asyncio.create_task(_trigger_stall(base_url, delay_sec=2.0, stall_sec=stall_sec))
    summary = await LoadEngine(cfg).run()
    await stall_task
    return {
        "mode": mode,
        "total_requests": summary.total_requests,
        "achieved_rps": summary.achieved_rps,
        "p50_ms": summary.p50_ms,
        "p95_ms": summary.p95_ms,
        "p99_ms_honest": summary.p99_ms,
        "p99_ms_uncorrected_service": summary.service_p99_ms,
        "max_ms": summary.max_ms,
    }


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://127.0.0.1:8080")
    parser.add_argument("--rate", type=float, default=100.0)
    parser.add_argument("--vus", type=int, default=5)
    parser.add_argument("--duration", type=float, default=10.0)
    parser.add_argument("--stall-sec", type=float, default=5.0)
    args = parser.parse_args()

    closed = await _run_case(args.base_url, "closed", args.rate, args.vus, args.duration, args.stall_sec)
    await asyncio.sleep(1.0)
    open_res = await _run_case(args.base_url, "open", args.rate, args.vus, args.duration, args.stall_sec)

    print(json.dumps({"stall_sec": args.stall_sec, "closed": closed, "open": open_res}, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
