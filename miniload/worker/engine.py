"""Async HTTP load-generation engine supporting open and closed models.

Key accuracy guarantees:
1. Open model schedules arrivals at exact monotonic offsets (start + i / rate)
   to prevent sleep-drift accumulation.
2. Honest latency (open model) is measured from the *scheduled* send time to
   completion, eliminating coordinated omission during target stalls.
3. Uncorrected/service latency is also captured in RunSummary for educational
   comparison (used by docs/coordinated-omission.md and benchmarks).
4. Per-second aggregate buckets use MergeableHistogram so percentiles across
   multiple workers and seconds can be merged without averaging p99s.
5. Setting `stop_event` cancels all in-flight tasks immediately (<< 3s stop SLA).
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from urllib.parse import urlparse

import aiohttp

from miniload.histogram import MergeableHistogram
from miniload.safety import (
    SafetyError,
    rewrite_url_with_pinned_ip,
    validate_redirect_hop,
)

MAX_UNTRUSTED_SAMPLES = 5
MAX_SAMPLE_CHARS = 300


@dataclass
class EngineConfig:
    target_url: str
    method: str = "GET"
    headers: dict[str, str] = field(default_factory=dict)
    body: str | None = None
    mode: str = "open"  # "open" | "closed"
    rate_rps: float = 100.0
    virtual_users: int = 10
    duration_sec: float = 10.0
    timeout_sec: float = 5.0
    follow_redirects: bool = False
    max_redirects: int = 5
    pinned_ip: str | None = None
    allowed_hosts: list[str] | None = None
    worker_id: str = "local-worker"
    # Optimization toggle used by scripts/profile_worker.py for before/after comparison:
    reuse_session: bool = True
    connection_limit: int = 0  # 0 = unlimited pooled connections
    max_concurrency_open: int = 2000
    capture_error_samples: bool = True


@dataclass
class SecondBucket:
    epoch_sec: int
    total_requests: int = 0
    ok_count: int = 0
    http_error_count: int = 0
    timeout_count: int = 0
    connect_error_count: int = 0
    other_error_count: int = 0
    bytes_received: int = 0
    status_counts: dict[str, int] = field(default_factory=dict)
    latency_min_ms: float | None = None
    latency_max_ms: float | None = None
    latency_sum_ms: float = 0.0
    histogram: MergeableHistogram = field(default_factory=MergeableHistogram)
    scheduled_count: int = 0
    untrusted_samples: list[str] = field(default_factory=list)

    def record(
        self,
        *,
        status: int | None,
        latency_ms: float,
        num_bytes: int,
        error_type: str | None,
        sample: str | None = None,
    ) -> None:
        self.total_requests += 1
        self.bytes_received += max(0, num_bytes)
        self.latency_sum_ms += latency_ms
        if self.latency_min_ms is None or latency_ms < self.latency_min_ms:
            self.latency_min_ms = latency_ms
        if self.latency_max_ms is None or latency_ms > self.latency_max_ms:
            self.latency_max_ms = latency_ms
        self.histogram.record(latency_ms)

        if status is not None:
            key = str(status)
            self.status_counts[key] = self.status_counts.get(key, 0) + 1

        if error_type is None:
            self.ok_count += 1
        elif error_type == "http_error":
            self.http_error_count += 1
        elif error_type == "timeout":
            self.timeout_count += 1
        elif error_type == "connect_error":
            self.connect_error_count += 1
        else:
            self.other_error_count += 1

        if sample and len(self.untrusted_samples) < MAX_UNTRUSTED_SAMPLES:
            cleaned = sample[:MAX_SAMPLE_CHARS].strip()
            if cleaned and cleaned not in self.untrusted_samples:
                self.untrusted_samples.append(cleaned)

    def to_payload(self, worker_id: str) -> dict:
        return {
            "worker_id": worker_id,
            "epoch_sec": self.epoch_sec,
            "total_requests": self.total_requests,
            "ok_count": self.ok_count,
            "http_error_count": self.http_error_count,
            "timeout_count": self.timeout_count,
            "connect_error_count": self.connect_error_count,
            "other_error_count": self.other_error_count,
            "bytes_received": self.bytes_received,
            "status_counts": dict(self.status_counts),
            "latency_min_ms": round(self.latency_min_ms, 3) if self.latency_min_ms is not None else None,
            "latency_max_ms": round(self.latency_max_ms, 3) if self.latency_max_ms is not None else None,
            "latency_sum_ms": round(self.latency_sum_ms, 3),
            "histogram_buckets": self.histogram.to_dict(),
            "scheduled_count": self.scheduled_count,
            "untrusted_samples": list(self.untrusted_samples),
        }


@dataclass
class RunSummary:
    mode: str
    duration_sec: float
    scheduled_requests: int
    total_requests: int
    ok_count: int
    http_error_count: int
    timeout_count: int
    connect_error_count: int
    other_error_count: int
    bytes_received: int
    status_counts: dict[str, int]
    achieved_rps: float
    error_rate: float
    p50_ms: float | None
    p95_ms: float | None
    p99_ms: float | None
    max_ms: float | None
    service_p99_ms: float | None  # uncorrected latency (for coordinated omission note)
    stopped_early: bool
    histogram: MergeableHistogram
    untrusted_samples: list[str]


BucketCallback = Callable[[dict], Awaitable[None]]


class LoadEngine:
    """Executes an open- or closed-model HTTP load test against a target URL."""

    def __init__(
        self,
        config: EngineConfig,
        on_bucket_flush: BucketCallback | None = None,
    ) -> None:
        self.cfg = config
        self.on_bucket_flush = on_bucket_flush
        self._buckets: dict[int, SecondBucket] = {}
        self._overall_hist = MergeableHistogram()
        self._service_hist = MergeableHistogram()
        self._status_counts: dict[str, int] = {}
        self._untrusted_samples: list[str] = []
        self._scheduled = 0
        self._totals = {
            "total": 0,
            "ok": 0,
            "http_error": 0,
            "timeout": 0,
            "connect_error": 0,
            "other_error": 0,
            "bytes": 0,
        }
        self._max_ms: float | None = None

    def _get_bucket(self, epoch_sec: int) -> SecondBucket:
        bucket = self._buckets.get(epoch_sec)
        if bucket is None:
            bucket = SecondBucket(epoch_sec=epoch_sec)
            self._buckets[epoch_sec] = bucket
        return bucket

    def _record_result(
        self,
        *,
        status: int | None,
        honest_latency_ms: float,
        service_latency_ms: float,
        num_bytes: int,
        error_type: str | None,
        sample: str | None = None,
    ) -> None:
        now_sec = int(time.time())
        bucket = self._get_bucket(now_sec)
        bucket.record(
            status=status,
            latency_ms=honest_latency_ms,
            num_bytes=num_bytes,
            error_type=error_type,
            sample=sample,
        )

        self._totals["total"] += 1
        self._totals["bytes"] += max(0, num_bytes)
        if error_type is None:
            self._totals["ok"] += 1
        else:
            self._totals[error_type] += 1

        if status is not None:
            k = str(status)
            self._status_counts[k] = self._status_counts.get(k, 0) + 1

        if self._max_ms is None or honest_latency_ms > self._max_ms:
            self._max_ms = honest_latency_ms

        self._overall_hist.record(honest_latency_ms)
        self._service_hist.record(service_latency_ms)

        if sample and len(self._untrusted_samples) < MAX_UNTRUSTED_SAMPLES:
            cleaned = sample[:MAX_SAMPLE_CHARS].strip()
            if cleaned and cleaned not in self._untrusted_samples:
                self._untrusted_samples.append(cleaned)

    async def _do_single_request(
        self,
        session: aiohttp.ClientSession,
        scheduled_mono: float,
    ) -> None:
        current_url = self.cfg.target_url
        current_pinned_ip = self.cfg.pinned_ip
        req_headers = dict(self.cfg.headers)
        parsed = urlparse(current_url)
        default_port = 443 if parsed.scheme == "https" else 80
        orig_host = parsed.hostname or ""
        if orig_host:
            h = f"[{orig_host}]" if ":" in orig_host else orig_host
            if parsed.port and parsed.port != default_port:
                h = f"{h}:{parsed.port}"
            req_headers.setdefault("Host", h)

        sent_mono = time.monotonic()
        status: int | None = None
        num_bytes = 0
        error_type: str | None = None
        sample: str | None = None

        try:
            for _ in range(self.cfg.max_redirects + 1):
                wire_url = (
                    rewrite_url_with_pinned_ip(current_url, current_pinned_ip)
                    if current_pinned_ip
                    else current_url
                )
                async with session.request(
                    self.cfg.method,
                    wire_url,
                    headers=req_headers,
                    data=self.cfg.body,
                    allow_redirects=False,
                ) as resp:
                    status = resp.status
                    if (
                        self.cfg.follow_redirects
                        and status in (301, 302, 303, 307, 308)
                        and "Location" in resp.headers
                    ):
                        next_target = validate_redirect_hop(
                            current_url,
                            resp.headers["Location"],
                            allowed_hosts=self.cfg.allowed_hosts,
                        )
                        current_url = next_target.original_url
                        current_pinned_ip = next_target.pinned_ip
                        req_headers["Host"] = next_target.host_header
                        continue

                    body = await resp.read()
                    num_bytes = len(body)
                    if status >= 400:
                        error_type = "http_error"
                        if self.cfg.capture_error_samples and body:
                            sample = body.decode("utf-8", errors="replace")
                    elif self.cfg.capture_error_samples and body and len(self._untrusted_samples) < MAX_UNTRUSTED_SAMPLES:
                        # Only inspect tiny snippets when looking for prompt-injection payloads
                        if b"ignore" in body.lower() and b"instruction" in body.lower():
                            sample = body.decode("utf-8", errors="replace")
                    break
            else:
                error_type = "http_error"
        except asyncio.CancelledError:
            raise
        except SafetyError as exc:
            error_type = "other_error"
            sample = str(exc)
        except (asyncio.TimeoutError, aiohttp.ServerTimeoutError):
            error_type = "timeout"
        except (
            aiohttp.ClientConnectorError,
            aiohttp.ClientOSError,
            aiohttp.ServerDisconnectedError,
            ConnectionError,
        ):
            error_type = "connect_error"
        except aiohttp.ClientError:
            error_type = "other_error"
        except Exception:
            error_type = "other_error"

        done_mono = time.monotonic()
        honest_ms = max(0.001, (done_mono - scheduled_mono) * 1000.0)
        service_ms = max(0.001, (done_mono - sent_mono) * 1000.0)
        self._record_result(
            status=status,
            honest_latency_ms=honest_ms,
            service_latency_ms=service_ms,
            num_bytes=num_bytes,
            error_type=error_type,
            sample=sample,
        )

    async def _send_with_optional_session(
        self,
        shared_session: aiohttp.ClientSession | None,
        scheduled_mono: float,
        timeout: aiohttp.ClientTimeout,
    ) -> None:
        if shared_session is not None:
            await self._do_single_request(shared_session, scheduled_mono)
            return
        # Unoptimized baseline: creates a brand-new TCP session per request
        async with aiohttp.ClientSession(timeout=timeout) as temp_session:
            await self._do_single_request(temp_session, scheduled_mono)

    async def _flush_completed_buckets(self, force_all: bool = False) -> None:
        if not self.on_bucket_flush:
            return
        now_sec = int(time.time())
        keys = sorted(k for k in self._buckets if force_all or k < now_sec)
        for k in keys:
            bucket = self._buckets.pop(k, None)
            if bucket and (bucket.total_requests > 0 or bucket.scheduled_count > 0):
                try:
                    await self.on_bucket_flush(bucket.to_payload(self.cfg.worker_id))
                except Exception:
                    # Keep non-fatal so metric delivery hiccups don't abort load generation
                    pass

    async def _flusher_loop(self, stop_event: asyncio.Event) -> None:
        while not stop_event.is_set():
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=0.5)
            except asyncio.TimeoutError:
                await self._flush_completed_buckets(force_all=False)

    async def run(self, stop_event: asyncio.Event | None = None) -> RunSummary:
        stop_evt = stop_event or asyncio.Event()
        timeout = aiohttp.ClientTimeout(total=self.cfg.timeout_sec)
        connector = (
            aiohttp.TCPConnector(
                limit=self.cfg.connection_limit,
                limit_per_host=self.cfg.connection_limit,
                ttl_dns_cache=300,
                enable_cleanup_closed=True,
            )
            if self.cfg.reuse_session
            else None
        )

        start_mono = time.monotonic()
        end_mono = start_mono + self.cfg.duration_sec
        stopped_early = False

        flusher = asyncio.create_task(self._flusher_loop(stop_evt))

        async def _execute(shared_session: aiohttp.ClientSession | None) -> None:
            nonlocal stopped_early
            if self.cfg.mode == "closed":
                stopped_early = await self._run_closed(shared_session, timeout, end_mono, stop_evt)
            else:
                stopped_early = await self._run_open(
                    shared_session, timeout, start_mono, end_mono, stop_evt
                )

        try:
            if self.cfg.reuse_session:
                async with aiohttp.ClientSession(connector=connector, timeout=timeout) as session:
                    await _execute(session)
            else:
                await _execute(None)
        finally:
            stop_evt.set()
            flusher.cancel()
            try:
                await flusher
            except asyncio.CancelledError:
                pass
            await self._flush_completed_buckets(force_all=True)

        elapsed = max(0.001, time.monotonic() - start_mono)
        total = self._totals["total"]
        errors = (
            self._totals["http_error"]
            + self._totals["timeout"]
            + self._totals["connect_error"]
            + self._totals["other_error"]
        )
        pcts = self._overall_hist.percentiles((50.0, 95.0, 99.0))
        service_p99 = self._service_hist.percentile(99.0)

        return RunSummary(
            mode=self.cfg.mode,
            duration_sec=round(elapsed, 3),
            scheduled_requests=self._scheduled,
            total_requests=total,
            ok_count=self._totals["ok"],
            http_error_count=self._totals["http_error"],
            timeout_count=self._totals["timeout"],
            connect_error_count=self._totals["connect_error"],
            other_error_count=self._totals["other_error"],
            bytes_received=self._totals["bytes"],
            status_counts=dict(self._status_counts),
            achieved_rps=round(total / elapsed, 2),
            error_rate=round((errors / total) if total > 0 else 0.0, 5),
            p50_ms=pcts["p50"],
            p95_ms=pcts["p95"],
            p99_ms=pcts["p99"],
            max_ms=round(self._max_ms, 3) if self._max_ms is not None else None,
            service_p99_ms=service_p99,
            stopped_early=stopped_early,
            histogram=self._overall_hist,
            untrusted_samples=list(self._untrusted_samples),
        )

    async def _run_closed(
        self,
        shared_session: aiohttp.ClientSession | None,
        timeout: aiohttp.ClientTimeout,
        end_mono: float,
        stop_evt: asyncio.Event,
    ) -> bool:
        stopped_early = False

        async def vu_loop() -> None:
            while not stop_evt.is_set() and time.monotonic() < end_mono:
                scheduled_mono = time.monotonic()
                self._scheduled += 1
                self._get_bucket(int(time.time())).scheduled_count += 1
                await self._send_with_optional_session(shared_session, scheduled_mono, timeout)

        tasks = [asyncio.create_task(vu_loop()) for _ in range(max(1, self.cfg.virtual_users))]
        remaining = max(0.0, end_mono - time.monotonic())
        try:
            try:
                await asyncio.wait_for(stop_evt.wait(), timeout=remaining)
                stopped_early = True
            except asyncio.TimeoutError:
                stopped_early = False
            # Cancel all still-running tasks immediately so stop finishes well under 3s
            for t in tasks:
                if not t.done():
                    t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        except asyncio.CancelledError:
            for t in tasks:
                if not t.done():
                    t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
        return stopped_early

    async def _run_open(
        self,
        shared_session: aiohttp.ClientSession | None,
        timeout: aiohttp.ClientTimeout,
        start_mono: float,
        end_mono: float,
        stop_evt: asyncio.Event,
    ) -> bool:
        interval = 1.0 / max(0.01, self.cfg.rate_rps)
        sem = asyncio.Semaphore(max(1, self.cfg.max_concurrency_open))
        in_flight: set[asyncio.Task[None]] = set()
        stopped_early = False

        async def dispatch(scheduled_mono: float) -> None:
            try:
                async with sem:
                    await self._send_with_optional_session(shared_session, scheduled_mono, timeout)
            except asyncio.CancelledError:
                raise
            finally:
                # Reclaim references promptly during long high-RPS runs
                pass

        idx = 0
        while True:
            if stop_evt.is_set():
                stopped_early = True
                break
            scheduled_mono = start_mono + idx * interval
            if scheduled_mono >= end_mono:
                break

            now_mono = time.monotonic()
            delay = scheduled_mono - now_mono
            if delay > 0:
                try:
                    await asyncio.wait_for(stop_evt.wait(), timeout=delay)
                    stopped_early = True
                    break
                except asyncio.TimeoutError:
                    pass

            idx += 1
            self._scheduled += 1
            self._get_bucket(int(time.time())).scheduled_count += 1
            task = asyncio.create_task(dispatch(scheduled_mono))
            in_flight.add(task)
            task.add_done_callback(in_flight.discard)

        if stopped_early:
            # Hard cancel in-flight requests so STOP completes immediately
            for t in list(in_flight):
                t.cancel()
            if in_flight:
                await asyncio.gather(*in_flight, return_exceptions=True)
        elif in_flight:
            # Drain in-flight requests up to timeout_sec + 1s (abort early if stop_evt fires)
            drain_deadline = min(self.cfg.timeout_sec + 1.0, 10.0)
            drain_task = asyncio.ensure_future(
                asyncio.gather(*list(in_flight), return_exceptions=True)
            )
            stop_wait = asyncio.create_task(stop_evt.wait())
            done, _ = await asyncio.wait(
                [drain_task, stop_wait],
                timeout=drain_deadline,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if stop_evt.is_set() or stop_wait in done:
                stopped_early = True
            if not drain_task.done():
                drain_task.cancel()
                try:
                    await drain_task
                except asyncio.CancelledError:
                    pass
            for t in list(in_flight):
                if not t.done():
                    t.cancel()
            if in_flight:
                await asyncio.gather(*in_flight, return_exceptions=True)
            if not stop_wait.done():
                stop_wait.cancel()
                try:
                    await stop_wait
                except asyncio.CancelledError:
                    pass

        return stopped_early
