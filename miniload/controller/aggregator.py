"""Aggregates per-second, per-worker MetricBucket rows using MergeableHistogram."""

from __future__ import annotations

from collections import defaultdict

from sqlalchemy import select
from sqlalchemy.orm import Session

from miniload.histogram import MergeableHistogram
from miniload.models import MetricBucket, RunAssignment, TestRun
from miniload.schemas import PerSecondPoint, RunResultsResponse


def aggregate_run_results(db: Session, run: TestRun) -> RunResultsResponse:
    buckets = db.scalars(
        select(MetricBucket)
        .where(MetricBucket.run_id == run.id)
        .order_by(MetricBucket.epoch_sec.asc())
    ).all()

    assignments = db.scalars(
        select(RunAssignment).where(RunAssignment.run_id == run.id)
    ).all()
    dead_workers = sorted(a.worker_id for a in assignments if a.status == "dead")

    overall_hist = MergeableHistogram()
    per_sec_hist: dict[int, MergeableHistogram] = defaultdict(MergeableHistogram)
    per_sec_totals: dict[int, dict] = defaultdict(
        lambda: {"requests": 0, "ok": 0, "errors": 0, "bytes": 0, "workers": set()}
    )

    total_requests = 0
    ok_count = 0
    http_error_count = 0
    timeout_count = 0
    connect_error_count = 0
    other_error_count = 0
    bytes_received = 0
    status_counts: dict[str, int] = defaultdict(int)
    latency_min_ms: float | None = None
    latency_max_ms: float | None = None
    latency_sum_ms = 0.0
    reporting_workers: set[str] = set()

    for b in buckets:
        reporting_workers.add(b.worker_id)
        total_requests += b.total_requests
        ok_count += b.ok_count
        http_error_count += b.http_error_count
        timeout_count += b.timeout_count
        connect_error_count += b.connect_error_count
        other_error_count += b.other_error_count
        bytes_received += b.bytes_received
        latency_sum_ms += b.latency_sum_ms

        if b.latency_min_ms is not None and (
            latency_min_ms is None or b.latency_min_ms < latency_min_ms
        ):
            latency_min_ms = b.latency_min_ms
        if b.latency_max_ms is not None and (
            latency_max_ms is None or b.latency_max_ms > latency_max_ms
        ):
            latency_max_ms = b.latency_max_ms

        for code, cnt in (b.status_counts or {}).items():
            status_counts[str(code)] += int(cnt)

        # True additive histogram merge — never average per-worker percentiles!
        overall_hist.merge_raw(b.histogram_buckets)
        per_sec_hist[b.epoch_sec].merge_raw(b.histogram_buckets)

        sec_errors = (
            b.http_error_count + b.timeout_count + b.connect_error_count + b.other_error_count
        )
        pt = per_sec_totals[b.epoch_sec]
        pt["requests"] += b.total_requests
        pt["ok"] += b.ok_count
        pt["errors"] += sec_errors
        pt["bytes"] += b.bytes_received
        pt["workers"].add(b.worker_id)

    timeseries: list[PerSecondPoint] = []
    for sec in sorted(per_sec_totals):
        pt = per_sec_totals[sec]
        pcts = per_sec_hist[sec].percentiles((50.0, 95.0, 99.0))
        req = pt["requests"]
        err = pt["errors"]
        timeseries.append(
            PerSecondPoint(
                epoch_sec=sec,
                requests=req,
                ok_count=pt["ok"],
                errors=err,
                error_rate=round(err / req, 5) if req > 0 else 0.0,
                bytes_received=pt["bytes"],
                p50_ms=pcts["p50"],
                p95_ms=pcts["p95"],
                p99_ms=pcts["p99"],
                workers_reporting=len(pt["workers"]),
            )
        )

    error_count = http_error_count + timeout_count + connect_error_count + other_error_count
    error_rate = round(error_count / total_requests, 5) if total_requests > 0 else 0.0
    elapsed_sec = len(timeseries)
    denom = elapsed_sec if elapsed_sec > 0 else max(1, run.duration_sec)
    achieved_rps = round(total_requests / denom, 2) if total_requests > 0 else 0.0
    latency_mean_ms = round(latency_sum_ms / total_requests, 3) if total_requests > 0 else None
    overall_pcts = overall_hist.percentiles((50.0, 95.0, 99.0))

    return RunResultsResponse(
        run_id=run.id,
        status=run.status,
        mode=run.mode,
        incomplete=bool(run.incomplete),
        incomplete_reason=run.incomplete_reason,
        verdict=run.verdict,
        verdict_reasons=list(run.verdict_reasons or []),
        duration_sec=run.duration_sec,
        elapsed_sec=elapsed_sec,
        requested_rate_rps=run.requested_rate_rps,
        achieved_rps=achieved_rps,
        total_requests=total_requests,
        ok_count=ok_count,
        http_error_count=http_error_count,
        timeout_count=timeout_count,
        connect_error_count=connect_error_count,
        other_error_count=other_error_count,
        error_count=error_count,
        error_rate=error_rate,
        bytes_received=bytes_received,
        status_counts=dict(status_counts),
        latency_min_ms=round(latency_min_ms, 3) if latency_min_ms is not None else None,
        latency_max_ms=round(latency_max_ms, 3) if latency_max_ms is not None else None,
        latency_mean_ms=latency_mean_ms,
        p50_ms=overall_pcts["p50"],
        p95_ms=overall_pcts["p95"],
        p99_ms=overall_pcts["p99"],
        expected_workers=run.expected_workers,
        reporting_workers=len(reporting_workers),
        dead_workers=dead_workers,
        untrusted_samples=list(run.untrusted_samples or []),
        timeseries=timeseries,
    )
