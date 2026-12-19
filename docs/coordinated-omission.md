# Coordinated Omission: Closed vs. Open Model During a 5-Second Stall

*(One-page note for Milestone 1 / Day 4 Checkpoint)*

## Setup

Run `scripts/bench_coord_omission.py` against the local target server (`miniload/target/app.py`).
Both tests hit `GET /fast` for 10 seconds while a **5-second complete stall** (`POST /stall?seconds=5`)
is triggered at `t = 2 s`:

```bash
python scripts/bench_coord_omission.py --base-url http://127.0.0.1:8080 --rate 100 --vus 5 --duration 10 --stall-sec 5
```

## Why the `p99` Values Are So Different

Suppose the target normally responds in ~1 ms, then freezes for 5 seconds:

1. **Closed model (`N = 5` virtual users):**
   Each VU sends a request, waits for the reply, then sends the next request.
   During the 5-second stall, **all 5 VUs block on their single in-flight request**.
   Zero new requests are sent while the server is frozen.
   Over the entire 10-second run, the worker records hundreds of ~1 ms fast samples (during the 5 healthy seconds)
   and only **5** slow samples (~5,000 ms) from the stall.
   If there are 1,000+ total requests, `5 / 1,000 = 0.5%` — **less than 1%!**
   So the **closed-model p99 stays near ~1–5 ms**, completely hiding a 5-second total outage!

2. **Open model (`R = 100` req/s):**
   Arrivals are scheduled on a fixed wall-clock timeline (`start + i / R`) **regardless of target speed**.
   During the 5-second stall, **500 requests** are scheduled to arrive (`5 s × 100 req/s`).
   Even if the worker finishes them after the freeze clears, each request's honest latency is measured from
   its **intended scheduled time** (`completed_time - scheduled_time`):
   - The request scheduled at `t = 2.00 s` finishes at `t = 7.00 s` → **5,000 ms**
   - The request scheduled at `t = 4.50 s` finishes at `t = 7.00 s` → **2,500 ms**
   - The request scheduled at `t = 6.90 s` finishes at `t = 7.00 s` → **100 ms**
   Now roughly **50%** of all 1,000 requests in the run experienced severe delay, so **open-model p99 jumps close to ~4,900–5,000 ms**.

## What About Uncorrected Service Latency?

Even in an open model, if you measure latency only from when the socket *actually sent* the request
(`completed - sent`) instead of when it *should have been sent* (`completed - scheduled`), any time spent
waiting in a client semaphore or event-loop backlog is silently dropped. MiniLoad tracks both values in
`RunSummary` (`p99_ms` = honest scheduled latency; `service_p99_ms` = uncorrected) specifically so you
can inspect the difference.

## Which One Is Honest?

**The open model with scheduled-start latency is honest for user-facing web services.**

Real users do not politely stop clicking Refresh because your server froze. The closed model commits
**coordinated omission**: it coordinates the load generator's pauses with the target's outages,
omitting the exact requests that would have suffered the worst latency.

Use the **closed model** only when your real system genuinely has a fixed pool of callers (e.g., 20 batch
workers pulling from a queue). For APIs, websites, and SLO verification, use the **open model**.

## Measured Results (Docker Compose on Local Host)

Executed against `http://target:8080` with `stall_sec = 5.0`:

| Model | Total Requests | Achieved RPS | p50 (ms) | p95 (ms) | Honest p99 (ms) | Uncorrected Service p99 (ms) | Max (ms) |
|---|---:|---:|---:|---:|---:|---:|---:|
| **Closed (`N=5`)** | 14,867 | 1,486.45 | 1.464 | 3.119 | **4.768** | 4.704 | 5,002.402 |
| **Open (`R=100`)** | 1,000 | 99.82 | 126.463 | 4,554.752 | **4,947.967** | 4,947.967 | 5,021.511 |

**Key takeaway:** During the exact same 5-second total server freeze, the closed model reported a rosy `p99 = 4.77 ms` (only 5 of 14,867 requests waited on the stall), while the open model reported the honest `p99 = 4,947.97 ms` — over **1,000× higher**.

## M1 500 RPS Acceptance Check (60 Seconds)

Executed via `scripts/bench_m1_500rps.py --url http://target:8080/fast --rate 500 --duration 60`:

- **Requested / Achieved RPS:** `500.0` / **`500.0`** (**0.0% error**, target ±2%)
- **Total / OK Requests:** `30,000` / `30,000` (`0.0%` error rate)
- **Latency:** `p50 = 1.623 ms`, `p95 = 2.511 ms`, `p99 = 3.216 ms`, `max = 27.605 ms`
- **Result:** **PASS**
