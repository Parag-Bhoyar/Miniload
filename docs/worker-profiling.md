# Single-Worker Profiling & Bottleneck Optimization (Milestone 3)

## How to Run the Benchmark

Start the local target server, then run:

```bash
uvicorn miniload.target.app:app --port 8080
python scripts/profile_worker.py --url http://127.0.0.1:8080/fast --rates 100,250,500,1000,1500 --duration 5
```

## Bottleneck Found & Fix Applied

1. **Before (`reuse_session=False`):**
   Creating a new `aiohttp.ClientSession` per request forces a fresh TCP handshake (3-way SYN/ACK),
   fresh DNS lookup, and ephemeral port allocation/TIME_WAIT churn on every single request. At a few
   hundred RPS, socket setup and event-loop allocation dominate CPU time, causing achieved RPS to
   drift below the requested rate and inflating tail latency.

2. **After (`reuse_session=True`):**
   - Single shared `aiohttp.ClientSession` with `TCPConnector(limit=0, ttl_dns_cache=300, enable_cleanup_closed=True)` reuses keep-alive HTTP/1.1 connections.
   - Pre-bound monotonic scheduling (`start_mono + i * interval`) removes drift from repeated `sleep(interval)`.
   - Per-second sparse histogram buckets avoid storing raw latency lists in memory during high-RPS runs.
   - `cProfile` output printed by `scripts/profile_worker.py` confirms where remaining CPU time goes
     (typically single-threaded Python/asyncio HTTP parsing + target server sharing the same CPU).

## Record Your Hardware Measurements Here

| Mode | Requested RPS | Achieved RPS | Drift % | Accurate (±2%) | p99 (ms) |
|---|---|---|---|---|---|
| Before (`reuse_session=False`) | 100 / 250 / 500 / 1000 | *(run script)* | *(run script)* | *(run script)* | *(run script)* |
| After (`reuse_session=True`) | 100 / 250 / 500 / 1000 | *(run script)* | *(run script)* | *(run script)* | *(run script)* |
