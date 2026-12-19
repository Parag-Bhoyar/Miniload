# MiniLoad — Distributed HTTP Load Testing Service

A small, honest distributed HTTP load tester built with **FastAPI**, **PostgreSQL**, **aiohttp**, **Alembic**, and **Streamlit**—with zero load-testing or job-queue libraries (no Locust, k6, JMeter, or Celery).

> **Safety Rule:** Only point MiniLoad at targets you own and explicitly allowlist in `MINILOAD_ALLOWED_HOSTS` (default: local `target` container, `127.0.0.1`, `localhost`).

---

## Quick Start (`docker compose up`)

```bash
cp .env.example .env
docker compose up --build
```

Services started:
- **PostgreSQL 16:** `localhost:5432`
- **Local Target Server:** `http://localhost:8080` (`/fast`, `/slow`, `/random`, `/stall`, `/verify-ownership`, `/redirect-test`, `/prompt-injection`)
- **Controller REST API:** `http://localhost:8000` (Swagger docs at `/docs`)
- **3 Worker Containers:** `worker-1`, `worker-2`, `worker-3`
- **Live Streamlit Dashboard:** `http://localhost:8501`

---

## Architecture Diagram

```mermaid
flowchart LR
    CLI["CLI Client\n(CI exit codes)"] -->|REST + X-API-Key| CTRL
    UI["Streamlit Dashboard\n(1s refresh)"] -->|REST + X-API-Key| CTRL
    CTRL["Controller API\n(FastAPI + Reaper Loop)"] <--> DB[(PostgreSQL\nPer-second aggregates)]
    W1["worker-1\n(aiohttp)"] <-->|heartbeat/poll/metrics| CTRL
    W2["worker-2\n(aiohttp)"] <-->|heartbeat/poll/metrics| CTRL
    W3["worker-3\n(aiohttp)"] <-->|heartbeat/poll/metrics| CTRL
    W1 --> TGT["Local Target Server"]
    W2 --> TGT
    W3 --> TGT
    CTRL --> LLM["AI Report Analyst\n(Numeric Verifier +\nInjection Quarantine)"]
```

---

## Database Schema Summary

Defined in `miniload/models.py` and migrated via `migrations/versions/0001_initial_schema.py`.
**No per-request rows are ever stored.**

- `test_configs`: target URL, method, mode (`open`/`closed`), rate/VUs, duration, timeout, thresholds JSON.
- `test_runs`: status lifecycle, unique `idempotency_key`, pinned IP, `incomplete` flag & reason, code-owned `verdict` & `verdict_reasons`, quarantined `untrusted_samples`, controller epoch.
- `workers`: worker registrations and heartbeat timestamps.
- `run_assignments`: per-worker shard (`assigned_rate_rps` / `assigned_vus`), heartbeat, stop ack, terminal status.
- `metric_buckets`: **per-second, per-worker aggregates** (`UNIQUE(run_id, worker_id, epoch_sec)`) including error counts by type, bytes, status counts, min/max/sum latency, and sparse mergeable histogram buckets.
- `controller_state`: singleton epoch counter incremented on controller restart.
- `analysis_reports`: LLM analyst output, `verified` flag, `flagged_numbers`, `injection_detected`, and immutable `code_verdict`.

---

## Key Design Decisions

1. **Honest open-model latency:** Open mode schedules at `start + i / rate_rps` and measures latency from *scheduled* start time to completion, avoiding coordinated omission during stalls. See [docs/coordinated-omission.md](docs/coordinated-omission.md).
2. **Mergeable log-linear histogram:** 64 bins per power-of-2 octave (1 µs–10 min, <0.8% midpoint error). Merging sums bucket counts across workers and seconds—never averaging per-worker `p99`. See [docs/percentile-merging.md](docs/percentile-merging.md).
3. **DB-backed coordination (no Celery):** Workers register, heartbeat every ~0.5–1.0s, poll for `START`/`STOP`/`IDLE`, and flush per-second aggregate buckets.
4. **Failure safety:**
   - Dead worker missed heartbeat > `4s` → assignment marked `dead`, run marked `incomplete=true` with reason, remaining workers continue.
   - Controller restart → increments `controller_epoch` and reconciles any `running`/`stopping` runs immediately on startup so runs are never stuck.
   - Stop pressed → `stopping` state persisted immediately, workers abort in-flight tasks on next poll (≤0.5s), finalized within `3.0s`.
   - Duplicate start → unique `idempotency_key` constraint returns existing run (`idempotent_replay: true`).
5. **SSRF & ownership safety:** Explicit allowlist, cloud metadata always blocked (`169.254.169.254`, etc.), private IPs blocked unless allowlisted, DNS IP pinning (defeats DNS rebinding), per-hop redirect validation, and ownership token verification via `/.well-known/miniload-verify`.
6. **Grounded AI analyst:** Pass/fail is strictly computed in Python (`thresholds.py`). Untrusted target text is quarantined as inert JSON and scanned for injection phrases. Every number emitted by the LLM is verified against ground-truth metrics; invented numbers flip `verified=false` and prefix a rejection notice.

---

## Common Commands

```bash
# Install locally (with dev/test tools)
pip install -e ".[dev]"

# Run full unit & integration test suite
pytest -v

# Milestone 1: 500 RPS for 60s (±2%) check
python scripts/bench_m1_500rps.py --url http://127.0.0.1:8080/fast --rate 500 --duration 60

# Milestone 1: Coordinated omission experiment (5s stall)
python scripts/bench_coord_omission.py --base-url http://127.0.0.1:8080 --stall-sec 5

# Milestone 3: Single-worker profiling (before vs after pooling)
python scripts/profile_worker.py --url http://127.0.0.1:8080/fast

# CLI (CI-friendly — exits non-zero on FAIL or INCOMPLETE)
miniload run --url http://target:8080/fast --mode open --rate 150 --duration 10 --max-p95 300 --max-error-rate 0.01

# Run AI analyst on a completed run
miniload analyze <run_id>
```

---

## 30-Minute Demo Walkthrough

1. Start stack: `docker compose up --build` (show all 7 containers healthy).
2. Open dashboard at `http://localhost:8501` — show `worker-1`, `worker-2`, `worker-3` alive.
3. Launch a 30s open-model test against `http://target:8080/fast` at 300 RPS.
4. **Kill a worker live:** `docker kill miniload-worker-2-1` (adjust container name if prefixed differently).
   - Within ~4s the run flags `INCOMPLETE DATA`, names `worker-2`, and still finishes cleanly with remaining workers' metrics (never stuck in `running`).
5. Trigger `POST /stall?seconds=5` during an open test vs. closed test to show honest vs. omitted `p99`.
6. Run a test against `http://target:8080/prompt-injection?status=500`, then click **Run AI Analyst** — show injection detected and code verdict stays `FAIL`.
7. Test SSRF guard: try creating/starting a test against `http://169.254.169.254/latest/meta-data/` → blocked with HTTP 400.

---

## Honest "What Is Broken or Missing" List

- **No TLS SNI override for pinned HTTPS IPs:** Connecting directly to a pinned IP over `https://` works cleanly for HTTP and IP-based certs, but full custom SNI hostname pinning for arbitrary external HTTPS servers would require a custom `ssl` context/resolver hook inside `aiohttp`.
- **No authentication on `/internal/*` worker endpoints:** Controller public APIs require `X-API-Key`, but internal worker endpoints assume a trusted private Docker network (should add mTLS or a shared internal worker token in production).
- **Single-controller active model:** PostgreSQL coordinates state and restart recovery safely, but running multiple active controllers simultaneously would need leader election or `SELECT ... FOR UPDATE SKIP LOCKED` on the reaper loop.
- **No automatic worker load rebalancing mid-run:** If one of three workers dies mid-run, the surviving two continue their original share rather than dynamically scaling up to absorb the dead worker's RPS (intentionally avoided to keep the run honest and flag `incomplete=true`).
- **Measured benchmarks are single-host Docker Compose runs:** Results recorded in [docs/coordinated-omission.md](docs/coordinated-omission.md) and [docs/worker-profiling.md](docs/worker-profiling.md) reflect local Docker Compose on one host; multi-host network jitter and TLS overhead are not yet measured.
- **Open-model response draining:** During extreme stalls longer than `timeout_sec`, in-flight tasks finish at timeout or cancel cleanly on `STOP`; metrics for omitted/timed-out requests reflect up to the configured timeout rather than unbounded waits.
- **Dashboard polls every 1s via `st.rerun()`:** Simple and reliable for demos, though WebSockets/SSE would reduce overhead at scale.
- **Numeric verifier uses regex heuristics:** Catches hallucinated integers, decimals, and percentages reliably, but spelled-out numbers (e.g., `"five hundred milliseconds"`) or arithmetic comparisons are not parsed yet.
- **Target server runs single-process Uvicorn:** For very high single-worker stress tests (>2,000 RPS), the target itself can become the CPU bottleneck before the worker does.
