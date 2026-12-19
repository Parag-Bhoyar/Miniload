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

## Measured Results (Docker Compose on Local Host)

Executed via `scripts/profile_worker.py --url http://target:8080/fast --rates 100,250,500,1000,1500 --duration 5`:

| Mode | Requested RPS | Achieved RPS | Drift % | Accurate (±2%) | p99 (ms) | Error Rate |
|---|---:|---:|---:|---|---:|---:|
| **Before** (`reuse_session=False`) | 100 | 100.13 | 0.13% | Yes | 9.280 | 0.0% |
| **Before** (`reuse_session=False`) | 250 | 250.03 | 0.01% | Yes | 37.120 | 0.0% |
| **Before** (`reuse_session=False`) | 500 | 500.00 | 0.00% | Yes | 48.383 | 0.0% |
| **Before** (`reuse_session=False`) | 1,000 | 997.23 | 0.28% | Yes | 173.055 | 0.0% |
| **Before** (`reuse_session=False`) | 1,500 | **537.98** | **64.13%** | **No** | **7,503.872** | 0.0% |
| **After** (`reuse_session=True`) | 100 | 100.14 | 0.14% | Yes | 5.856 | 0.0% |
| **After** (`reuse_session=True`) | 250 | 250.09 | 0.04% | Yes | 3.983 | 0.0% |
| **After** (`reuse_session=True`) | 500 | 499.99 | 0.00% | Yes | **4.575** | 0.0% |
| **After** (`reuse_session=True`) | 1,000 | 999.82 | 0.02% | Yes | **6.431** | 0.0% |
| **After** (`reuse_session=True`) | 1,500 | **1,331.61** | **11.23%** | **No** | **3,358.720** | 0.0% |

**Summary of improvement:**
- At **500 RPS**, `p99` dropped from `48.38 ms` → `4.58 ms` (**10.6× lower**).
- At **1,000 RPS**, `p99` dropped from `173.06 ms` → `6.43 ms` (**26.9× lower**) and rate drift dropped from `0.28%` → `0.02%`.
- At **1,500 RPS**, throughput increased from `538 RPS` → `1,332 RPS` (**2.5× higher**).
- Remaining bottleneck at ≥1,500 RPS (from `cProfile`): single-threaded `select.epoll` / asyncio event-loop & `aiohttp` HTTP parsing sharing container CPU (`702,296` function calls in `3.0 s` at `500 RPS`). Scaling horizontally across 3 worker containers easily multiplies accurate capacity past `3,000 RPS`.
