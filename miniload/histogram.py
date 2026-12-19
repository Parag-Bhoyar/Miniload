"""Pure-Python mergeable log-linear latency histogram (HDR-style).

Design:
- Internal unit: integer microseconds (1 us = 0.001 ms).
- Range: 1 us (0.001 ms) up to 600,000,000 us (10 minutes).
- Resolution: SUB_BUCKETS = 64 linear bins per power-of-2 octave (~1.56% bucket
  width; returning the bucket midpoint yields < 0.8% worst-case relative error).
- Storage: sparse dict[bucket_index, count] serialized directly to JSONB.
- Merge property: adding two histograms sums counts per bucket index. This is
  commutative and associative, so percentiles computed from a merged histogram
  across workers and time windows are mathematically sound—unlike averaging
  each worker's p99.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterable, Mapping

SUB_BUCKETS = 64
SUB_SHIFT = 6  # 2**6 == SUB_BUCKETS
MIN_VALUE_US = 1
MAX_VALUE_US = 600_000_000  # 10 minutes


def value_ms_to_bucket(value_ms: float) -> int:
    """Map a latency in milliseconds to its log-linear bucket index."""
    v = int(round(value_ms * 1000.0))
    if v < MIN_VALUE_US:
        v = MIN_VALUE_US
    elif v > MAX_VALUE_US:
        v = MAX_VALUE_US

    if v < SUB_BUCKETS:
        return v

    msb = v.bit_length() - 1
    shift = msb - SUB_SHIFT
    octave = shift + 1
    sub = (v >> shift) & (SUB_BUCKETS - 1)
    return (octave << SUB_SHIFT) + sub


def bucket_bounds_us(index: int) -> tuple[int, int]:
    """Return inclusive (low_us, high_us) bounds for a bucket index."""
    if index < SUB_BUCKETS:
        return index, index
    octave = index >> SUB_SHIFT
    sub = index & (SUB_BUCKETS - 1)
    shift = octave - 1
    low = (SUB_BUCKETS + sub) << shift
    high = low + (1 << shift) - 1
    return low, high


def bucket_midpoint_ms(index: int) -> float:
    """Representative latency in milliseconds (midpoint of bucket bounds)."""
    low, high = bucket_bounds_us(index)
    return ((low + high) / 2.0) / 1000.0


@dataclass
class MergeableHistogram:
    """Sparse mergeable histogram for latency values in milliseconds."""

    buckets: dict[int, int] = field(default_factory=dict)
    total_count: int = 0

    def record(self, value_ms: float, count: int = 1) -> None:
        if count <= 0:
            return
        idx = value_ms_to_bucket(value_ms)
        self.buckets[idx] = self.buckets.get(idx, 0) + count
        self.total_count += count

    def merge(self, other: "MergeableHistogram") -> "MergeableHistogram":
        """Merge another histogram into this one in-place and return self."""
        for idx, count in other.buckets.items():
            if count > 0:
                self.buckets[idx] = self.buckets.get(idx, 0) + count
                self.total_count += count
        return self

    def merge_raw(self, raw: Mapping[str | int, int] | None) -> "MergeableHistogram":
        """Merge a JSON-deserialized {bucket_index: count} mapping in-place."""
        if not raw:
            return self
        for k, count in raw.items():
            c = int(count)
            if c > 0:
                idx = int(k)
                self.buckets[idx] = self.buckets.get(idx, 0) + c
                self.total_count += c
        return self

    def percentile(self, p: float) -> float | None:
        """Compute percentile p in [0, 100] in milliseconds.

        Uses nearest-rank ceiling: rank = max(1, ceil(p/100 * total_count)).
        Returns None if the histogram is empty.
        """
        if self.total_count == 0 or not self.buckets:
            return None
        if p <= 0:
            return bucket_midpoint_ms(min(self.buckets))
        if p >= 100:
            return bucket_midpoint_ms(max(self.buckets))

        # Exact integer ceil without floating-point overshoot on boundaries
        target_rank = max(1, int((p / 100.0) * self.total_count + 0.999999999))
        cumulative = 0
        for idx in sorted(self.buckets):
            cumulative += self.buckets[idx]
            if cumulative >= target_rank:
                return round(bucket_midpoint_ms(idx), 3)
        return round(bucket_midpoint_ms(max(self.buckets)), 3)

    def percentiles(self, ps: Iterable[float] = (50.0, 95.0, 99.0)) -> dict[str, float | None]:
        """Compute multiple percentiles in a single pass."""
        sorted_items = sorted(self.buckets.items())
        result: dict[str, float | None] = {}
        for p in ps:
            key = f"p{int(p)}" if float(p).is_integer() else f"p{p}"
            if self.total_count == 0 or not sorted_items:
                result[key] = None
                continue
            if p <= 0:
                result[key] = round(bucket_midpoint_ms(sorted_items[0][0]), 3)
                continue
            if p >= 100:
                result[key] = round(bucket_midpoint_ms(sorted_items[-1][0]), 3)
                continue
            target_rank = max(1, int((p / 100.0) * self.total_count + 0.999999999))
            cumulative = 0
            val = bucket_midpoint_ms(sorted_items[-1][0])
            for idx, count in sorted_items:
                cumulative += count
                if cumulative >= target_rank:
                    val = bucket_midpoint_ms(idx)
                    break
            result[key] = round(val, 3)
        return result

    def to_dict(self) -> dict[str, int]:
        """Serialize as JSON-compatible {str(bucket_index): count}."""
        return {str(idx): count for idx, count in sorted(self.buckets.items()) if count > 0}

    @classmethod
    def from_dict(cls, raw: Mapping[str | int, int] | None) -> "MergeableHistogram":
        h = cls()
        h.merge_raw(raw)
        return h

    @classmethod
    def merge_all(cls, histograms: Iterable["MergeableHistogram"]) -> "MergeableHistogram":
        out = cls()
        for h in histograms:
            out.merge(h)
        return out
