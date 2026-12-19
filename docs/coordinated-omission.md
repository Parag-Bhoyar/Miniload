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

## Recording Your Local Numbers

Paste the JSON output from running `scripts/bench_coord_omission.py` on your machine here:

| Model | Total Requests | Achieved RPS | p50 (ms) | p95 (ms) | Honest p99 (ms) | Uncorrected Service p99 (ms) |
|---|---|---|---|---|---|---|
| Closed (`N=5`) | *(run script)* | *(run script)* | *(run script)* | *(run script)* | *(run script)* | *(run script)* |
| Open (`R=100`) | *(run script)* | *(run script)* | *(run script)* | *(run script)* | *(run script)* | *(run script)* |
