"""'Find my limit' step-load runner.

Increases target RPS in steps until configured thresholds break (or max_rps is
reached), then reports the highest passing rate.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

from miniload.schemas import FindLimitResponse, StepResult


RunStepFunc = Callable[[float, int], Awaitable[StepResult]]


async def find_my_limit(
    *,
    test_config_id: str,
    start_rps: float,
    step_rps: float,
    max_rps: float,
    step_duration_sec: int,
    run_step: RunStepFunc,
    stop_on_first_fail: bool = True,
) -> FindLimitResponse:
    """Run ascending RPS steps and return the highest rate whose verdict is PASS."""
    steps: list[StepResult] = []
    highest_passing: float | None = None

    current = start_rps
    while current <= max_rps + 1e-9:
        rate = round(current, 2)
        result = await run_step(rate, step_duration_sec)
        steps.append(result)
        if result.verdict == "PASS":
            highest_passing = rate
        elif stop_on_first_fail:
            break
        current += step_rps
        await asyncio.sleep(0)

    return FindLimitResponse(
        test_config_id=test_config_id,
        highest_passing_rps=highest_passing,
        steps=steps,
    )
