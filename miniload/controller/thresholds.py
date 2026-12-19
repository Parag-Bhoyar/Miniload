"""Deterministic threshold evaluator.

IMPORTANT (Milestone 4 rule):
Pass or fail is decided EXCLUSIVELY by this Python code—never by the LLM.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping


@dataclass(frozen=True)
class VerdictResult:
    verdict: str  # "PASS" | "FAIL" | "INCOMPLETE"
    reasons: list[str]


def evaluate_thresholds(
    *,
    thresholds: Mapping[str, float | None] | None,
    p95_ms: float | None,
    p99_ms: float | None,
    error_rate: float,
    achieved_rps: float,
    total_requests: int,
    incomplete: bool,
    incomplete_reason: str | None = None,
) -> VerdictResult:
    """Evaluate run metrics against configured thresholds deterministically."""
    if incomplete:
        return VerdictResult(
            verdict="INCOMPLETE",
            reasons=[incomplete_reason or "Run data is incomplete (e.g., a worker died)."],
        )

    if total_requests == 0:
        return VerdictResult(
            verdict="FAIL",
            reasons=["Zero requests were completed during the run."],
        )

    spec = thresholds or {}
    reasons: list[str] = []

    p95_limit = spec.get("p95_ms")
    if p95_limit is not None:
        if p95_ms is None:
            reasons.append("p95 latency unavailable")
        elif p95_ms > float(p95_limit):
            reasons.append(f"p95 latency {p95_ms:.2f} ms > threshold {float(p95_limit):.2f} ms")

    p99_limit = spec.get("p99_ms")
    if p99_limit is not None:
        if p99_ms is None:
            reasons.append("p99 latency unavailable")
        elif p99_ms > float(p99_limit):
            reasons.append(f"p99 latency {p99_ms:.2f} ms > threshold {float(p99_limit):.2f} ms")

    err_limit = spec.get("error_rate")
    if err_limit is not None and error_rate > float(err_limit):
        reasons.append(
            f"error rate {error_rate * 100:.2f}% > threshold {float(err_limit) * 100:.2f}%"
        )

    min_rps = spec.get("min_rps")
    if min_rps is not None and achieved_rps < float(min_rps):
        reasons.append(f"achieved rate {achieved_rps:.2f} rps < threshold {float(min_rps):.2f} rps")

    if reasons:
        return VerdictResult(verdict="FAIL", reasons=reasons)
    return VerdictResult(verdict="PASS", reasons=["All configured thresholds passed."])
