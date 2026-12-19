"""Tests for MergeableHistogram accuracy and cross-worker merging."""

from __future__ import annotations

from miniload.histogram import (
    MergeableHistogram,
    bucket_bounds_us,
    bucket_midpoint_ms,
    value_ms_to_bucket,
)


def test_bucket_roundtrip_accuracy():
    for ms in (0.005, 0.05, 0.1, 1.0, 12.3, 45.7, 123.4, 500.0, 4999.0, 30000.0):
        idx = value_ms_to_bucket(ms)
        low_us, high_us = bucket_bounds_us(idx)
        val_us = int(round(ms * 1000.0))
        assert low_us <= val_us <= high_us
        mid_ms = bucket_midpoint_ms(idx)
        rel_err = abs(mid_ms - ms) / ms
        assert rel_err <= 0.01  # < 1% worst-case midpoint error


def test_skewed_workers_p99_never_averaged():
    """Worker A: 1000 @ 10ms (p99=10ms). Worker B: 100 @ 500ms (p99=500ms).

    Naive average gives 255ms (WRONG).
    True global p99 across 1100 samples is 500ms (rank 1089).
    """
    w1 = MergeableHistogram()
    w1.record(10.0, count=1000)
    w2 = MergeableHistogram()
    w2.record(500.0, count=100)

    naive_avg = (w1.percentile(99) + w2.percentile(99)) / 2.0
    assert 240.0 <= naive_avg <= 270.0  # Demonstrates why naive avg is badly wrong

    merged = MergeableHistogram.merge_all([w1, w2])
    global_p99 = merged.percentile(99)
    assert global_p99 is not None
    assert 490.0 <= global_p99 <= 510.0


def test_skewed_minority_stays_low():
    """Worker A: 1000 @ 10ms. Worker B: 10 @ 500ms (0.99% of total).

    True global p99 rank = ceil(0.99 * 1010) = 1000 -> inside the 10ms group!
    """
    w1 = MergeableHistogram()
    w1.record(10.0, count=1000)
    w2 = MergeableHistogram()
    w2.record(500.0, count=10)

    merged = MergeableHistogram.merge_all([w1, w2])
    global_p99 = merged.percentile(99)
    assert global_p99 is not None
    assert 9.5 <= global_p99 <= 10.5


def test_merge_is_commutative_associative_and_json_roundtrips():
    a = MergeableHistogram()
    b = MergeableHistogram()
    c = MergeableHistogram()
    for v in (1.0, 2.5, 10.0, 50.0):
        a.record(v, 5)
    for v in (15.0, 100.0, 250.0):
        b.record(v, 7)
    c.record(1000.0, 3)

    m1 = MergeableHistogram.from_dict(a.to_dict()).merge(b).merge(c)
    m2 = MergeableHistogram.from_dict(c.to_dict()).merge(a).merge(b)
    assert m1.to_dict() == m2.to_dict()
    assert m1.percentiles((50, 95, 99)) == m2.percentiles((50, 95, 99))


def test_empty_histogram_returns_none():
    h = MergeableHistogram()
    assert h.percentile(95) is None
    assert h.percentiles((50, 95, 99)) == {"p50": None, "p95": None, "p99": None}
