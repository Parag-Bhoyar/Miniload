"""Tests for deterministic threshold checks and Find My Limit step loader."""

from __future__ import annotations

from miniload.controller.step_runner import find_my_limit
from miniload.controller.thresholds import evaluate_thresholds
from miniload.schemas import StepResult


def test_thresholds_pass_fail_and_incomplete():
    thresholds = {"p95_ms": 300.0, "error_rate": 0.01}

    ok = evaluate_thresholds(
        thresholds=thresholds,
        p95_ms=120.0,
        p99_ms=200.0,
        error_rate=0.005,
        achieved_rps=100.0,
        total_requests=1000,
        incomplete=False,
    )
    assert ok.verdict == "PASS"

    fail = evaluate_thresholds(
        thresholds=thresholds,
        p95_ms=350.0,
        p99_ms=500.0,
        error_rate=0.02,
        achieved_rps=100.0,
        total_requests=1000,
        incomplete=False,
    )
    assert fail.verdict == "FAIL"
    assert len(fail.reasons) == 2

    inc = evaluate_thresholds(
        thresholds=thresholds,
        p95_ms=50.0,
        p99_ms=60.0,
        error_rate=0.0,
        achieved_rps=50.0,
        total_requests=500,
        incomplete=True,
        incomplete_reason="Worker w2 died",
    )
    assert inc.verdict == "INCOMPLETE"


async def test_find_my_limit_reports_highest_passing_rate():
    async def fake_step(rate_rps: float, dur_sec: int) -> StepResult:
        verdict = "PASS" if rate_rps <= 200.0 else "FAIL"
        return StepResult(
            rate_rps=rate_rps,
            run_id=f"run-{rate_rps}",
            status="completed",
            verdict=verdict,
            achieved_rps=rate_rps,
            error_rate=0.0 if verdict == "PASS" else 0.05,
            p95_ms=50.0 if verdict == "PASS" else 450.0,
            p99_ms=80.0 if verdict == "PASS" else 900.0,
            reasons=[] if verdict == "PASS" else ["p95 exceeded"],
        )

    res = await find_my_limit(
        test_config_id="cfg-1",
        start_rps=100.0,
        step_rps=50.0,
        max_rps=400.0,
        step_duration_sec=5,
        run_step=fake_step,
    )
    assert res.highest_passing_rps == 200.0
    assert [s.rate_rps for s in res.steps] == [100.0, 150.0, 200.0, 250.0]
