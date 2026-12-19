"""Numeric grounding verifier for LLM-generated load test reports.

Extracts every numeric literal from the LLM answer and checks that it matches
a real number from the run results (or configured thresholds). Any invented or
hallucinated number is flagged and causes `verified = False`.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass

from miniload.schemas import RunResultsResponse

# Strip well-known percentile labels (p50, p95, p99, p99.9) and worker identifiers
# (e.g., worker-1, worker-2) before scanning numeric claims.
_LABEL_PATTERN = re.compile(
    r"\b(?:p(?:50|75|90|95|99(?:\.9)?)|worker[-_]\d+)\b",
    re.IGNORECASE,
)
# Match integers, decimals, and comma-formatted numbers (e.g., 1,234.56)
_NUMBER_PATTERN = re.compile(r"(?<![A-Za-z_])(\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?)(?![A-Za-z_])")


@dataclass(frozen=True)
class GroundingResult:
    verified: bool
    flagged_numbers: list[str]
    allowed_numbers_count: int


def collect_allowed_numbers(
    results: RunResultsResponse,
    thresholds: dict | None = None,
) -> set[float]:
    """Gather all legitimate numeric values from ground-truth run data."""
    allowed: set[float] = set()

    def add(val: float | int | None) -> None:
        if val is None or isinstance(val, bool):
            return
        f = float(val)
        if math.isfinite(f):
            allowed.add(f)

    # Core counts & rates
    for v in (
        results.duration_sec,
        results.elapsed_sec,
        results.requested_rate_rps,
        results.achieved_rps,
        results.total_requests,
        results.ok_count,
        results.http_error_count,
        results.timeout_count,
        results.connect_error_count,
        results.other_error_count,
        results.error_count,
        results.error_rate,
        results.error_rate * 100.0,
        results.bytes_received,
        results.latency_min_ms,
        results.latency_max_ms,
        results.latency_mean_ms,
        results.p50_ms,
        results.p95_ms,
        results.p99_ms,
        results.expected_workers,
        results.reporting_workers,
        len(results.dead_workers),
    ):
        add(v)

    # HTTP status codes and their counts
    for code_str, cnt in (results.status_counts or {}).items():
        try:
            add(int(code_str))
        except ValueError:
            pass
        add(cnt)

    # Threshold values (both raw error_rate fraction and percent form)
    for key, val in (thresholds or {}).items():
        if isinstance(val, (int, float)):
            add(val)
            if key == "error_rate":
                add(float(val) * 100.0)

    # Per-second aggregates (min/max/rps/p95/p99 if cited by analyst)
    for pt in results.timeseries:
        for v in (
            pt.requests,
            pt.ok_count,
            pt.errors,
            pt.error_rate,
            pt.error_rate * 100.0,
            pt.p50_ms,
            pt.p95_ms,
            pt.p99_ms,
            pt.workers_reporting,
        ):
            add(v)

    return allowed


def _is_grounded(value: float, allowed: set[float]) -> bool:
    for ref in allowed:
        # Tight tolerance for small numbers, slight rounding leeway for larger values
        tol_abs = 0.06 if abs(ref) < 10 else 0.51
        if math.isclose(value, ref, rel_tol=0.015, abs_tol=tol_abs):
            return True
    return False


def verify_report_numbers(
    text: str,
    results: RunResultsResponse,
    thresholds: dict | None = None,
) -> GroundingResult:
    """Scan `text` for numeric literals and reject/flag any that are ungrounded."""
    allowed = collect_allowed_numbers(results, thresholds)
    cleaned = _LABEL_PATTERN.sub(" ", text)

    flagged: list[str] = []
    seen_flagged: set[str] = set()
    for match in _NUMBER_PATTERN.finditer(cleaned):
        raw_token = match.group(1)
        numeric_str = raw_token.replace(",", "")
        try:
            val = float(numeric_str)
        except ValueError:
            continue
        if not _is_grounded(val, allowed):
            if raw_token not in seen_flagged:
                seen_flagged.add(raw_token)
                flagged.append(raw_token)

    return GroundingResult(
        verified=len(flagged) == 0,
        flagged_numbers=flagged,
        allowed_numbers_count=len(allowed),
    )
