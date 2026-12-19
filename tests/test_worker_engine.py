"""Tests for LoadEngine: open/closed modes, error types, stall latency, and fast stop."""

from __future__ import annotations

import asyncio
import time

import aiohttp

from miniload.worker.engine import EngineConfig, LoadEngine


async def test_open_model_hits_fast_endpoint_accurately(local_target_url: str):
    cfg = EngineConfig(
        target_url=f"{local_target_url}/fast",
        mode="open",
        rate_rps=80.0,
        duration_sec=2.0,
        timeout_sec=3.0,
    )
    summary = await LoadEngine(cfg).run()
    assert summary.ok_count > 0
    assert summary.error_rate == 0.0
    assert abs(summary.achieved_rps - 80.0) / 80.0 <= 0.15  # generous margin for shared CI CPU


async def test_closed_model_with_virtual_users(local_target_url: str):
    cfg = EngineConfig(
        target_url=f"{local_target_url}/slow?delay_ms=30",
        mode="closed",
        virtual_users=4,
        duration_sec=1.5,
        timeout_sec=3.0,
    )
    summary = await LoadEngine(cfg).run()
    assert summary.total_requests > 10
    assert summary.ok_count == summary.total_requests
    assert summary.p50_ms is not None and summary.p50_ms >= 25.0


async def test_error_classification_http_timeout_and_connect(local_target_url: str):
    # HTTP 500
    s_http = await LoadEngine(
        EngineConfig(
            target_url=f"{local_target_url}/random?error_rate=1.0&timeout_rate=0.0&base_delay_ms=0",
            mode="open",
            rate_rps=10.0,
            duration_sec=0.5,
            timeout_sec=2.0,
        )
    ).run()
    assert s_http.http_error_count == s_http.total_requests > 0

    # Timeout
    s_timeout = await LoadEngine(
        EngineConfig(
            target_url=f"{local_target_url}/slow?delay_ms=1500",
            mode="open",
            rate_rps=5.0,
            duration_sec=0.5,
            timeout_sec=0.15,
        )
    ).run()
    assert s_timeout.timeout_count > 0

    # Connect error (closed port)
    s_conn = await LoadEngine(
        EngineConfig(
            target_url="http://127.0.0.1:1/unreachable",
            mode="open",
            rate_rps=5.0,
            duration_sec=0.5,
            timeout_sec=0.5,
        )
    ).run()
    assert s_conn.connect_error_count > 0


async def test_stop_event_aborts_traffic_within_3_seconds(local_target_url: str):
    stop_evt = asyncio.Event()
    cfg = EngineConfig(
        target_url=f"{local_target_url}/slow?delay_ms=5000",
        mode="open",
        rate_rps=20.0,
        duration_sec=30.0,
        timeout_sec=10.0,
    )
    t0 = time.monotonic()
    task = asyncio.create_task(LoadEngine(cfg).run(stop_event=stop_evt))
    await asyncio.sleep(0.3)
    stop_evt.set()
    summary = await asyncio.wait_for(task, timeout=3.0)
    elapsed = time.monotonic() - t0
    assert summary.stopped_early is True
    assert elapsed < 3.0


async def test_open_model_records_honest_latency_during_stall(local_target_url: str):
    async def trigger():
        await asyncio.sleep(0.3)
        async with aiohttp.ClientSession() as session:
            async with session.post(f"{local_target_url}/stall?seconds=1.2") as resp:
                await resp.read()

    stall_task = asyncio.create_task(trigger())
    try:
        summary = await LoadEngine(
            EngineConfig(
                target_url=f"{local_target_url}/fast",
                mode="open",
                rate_rps=20.0,
                duration_sec=2.0,
                timeout_sec=5.0,
            )
        ).run()
        await stall_task
    finally:
        async with aiohttp.ClientSession() as session:
            async with session.post(f"{local_target_url}/stall/clear") as resp:
                await resp.read()
    assert summary.p99_ms is not None
    assert summary.p99_ms >= 900.0  # Reflects the 1.2s stall honestly
