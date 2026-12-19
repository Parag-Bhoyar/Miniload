# MiniLoad — Written Design (Day 2 Checkpoint)

## 1. Goal & Principles

MiniLoad is a distributed HTTP load-testing service designed around one rule: **produce numbers that are true.**

Core principles:
1. **Honest latency accounting:** Open-model load generation schedules arrivals independently of response time and measures latency from the *scheduled* send time to eliminate coordinated omission.
2. **Accurate cross-worker percentiles:** Workers emit mergeable log-linear histogram buckets each second. Percentiles (`p50`, `p95`, `p99`) are computed from the summed histogram—never averaged across workers.
3. **Database as the source of truth:** All run state, leases, idempotency keys, and per-second aggregates live in PostgreSQL. No external job queue (Celery/Redis) is used.
4. **Defense in depth:** Targets must be explicitly allowlisted and verified via ownership token; private/metadata IPs, unsafe redirects, and DNS rebinding are blocked; untrusted target response text can never influence the pass/fail verdict or LLM numbers.

---

## 2. Components

```mermaid
flowchart LR
    CLI["CLI Client\n(CI exit codes)"] -->|REST + X-API-Key| CTRL
    UI["Streamlit Dashboard\n(1s live refresh)"] -->|REST + X-API-Key| CTRL
    CTRL["Controller API\n(FastAPI + Reaper Loop)"] <--> DB[(PostgreSQL\nPer-second aggregates)]
    W1["Worker 1\n(aiohttp)"] <-->|HTTP poll/heartbeat/report| CTRL
    W2["Worker 2\n(aiohttp)"] <-->|HTTP poll/heartbeat/report| CTRL
    W3["Worker 3\n(aiohttp)"] <-->|HTTP poll/heartbeat/report| CTRL
    W1 -->|HTTP traffic| TGT["Target Server\n(/fast /slow /random /stall)"]
    W2 -->|HTTP traffic| TGT
    W3 -->|HTTP traffic| TGT
    CTRL --> LLM["LLM Analyst\n(Numeric Verifier +\nPrompt-Injection Guard)"]
```

| Component | Responsibility |
|---|---|
| **Target Server** (`miniload/target/app.py`) | Controlled local FastAPI server with `/fast`, `/slow`, `/random`, `/stall`, `/verify-ownership`, `/redirect-test`, and `/prompt-injection` endpoints. |
| **Worker Engine** (`miniload/worker/engine.py`) | Pure asyncio/`aiohttp` request scheduler supporting closed (`N` VUs) and open (`R` RPS) models, error classification, per-second aggregation, and immediate stop cancellation. |
| **Worker Daemon** (`miniload/worker/service.py`) | Registers with controller, sends 1s heartbeats, polls for assigned run shards, reports per-second buckets, and terminates traffic in well under 3 seconds on `STOP`. |
| **Controller API** (`miniload/controller/app.py`) | Authenticated REST API for test definitions, runs, step-load limit finding, results, and AI analysis. Runs a background reaper loop for dead-worker detection and restart recovery. |
| **PostgreSQL** (`miniload/models.py`) | Stores definitions, runs, idempotency keys, worker assignments, heartbeats, and per-second aggregate rows (never one row per request). |
| **Safety Verifier** (`miniload/safety.py`) | Blocks private/link-local/loopback/cloud-metadata IPs unless explicitly allowlisted, pins resolved IPs against DNS rebinding, validates redirects per hop, and verifies the target's ownership secret token. |
| **Dashboard & CLI** | Streamlit live UI (1s refresh) and Typer CLI client returning non-zero exit codes when thresholds fail. |
| **AI Report Analyst** (`miniload/analyst/`) | Sends sanitized run metrics + quarantined untrusted samples to an LLM (or local deterministic fallback), verifies every number in the output against real metrics, and keeps pass/fail strictly code-owned. |

---

## 3. PostgreSQL Schema (Per-Second Aggregates)

Migrations live in `migrations/versions/0001_initial_schema.py`.

1. **`test_configs`** — Reusable test definitions
   - `id` (UUID PK), `name`, `target_url`, `method`, `headers` (JSONB), `body`
   - `mode` (`open` | `closed`), `rate_rps` (float), `virtual_users` (int), `duration_sec` (int), `timeout_sec` (float)
   - `thresholds` (JSONB, e.g. `{"p95_ms": 300, "error_rate": 0.01}`), `follow_redirects` (bool)
   - `created_at`

2. **`test_runs`** — Individual executions (never stuck in `running`)
   - `id` (UUID PK), `test_config_id` (FK), `idempotency_key` (unique nullable string)
   - `status` (`pending` | `running` | `stopping` | `completed` | `stopped` | `failed` | `incomplete`)
   - `requested_rate_rps`, `requested_vus`, `duration_sec`, `mode`
   - `expected_workers` (int), `incomplete` (bool), `incomplete_reason` (text)
   - `verdict` (`PASS` | `FAIL` | `INCOMPLETE` | null), `verdict_reasons` (JSONB)
   - `untrusted_samples` (JSONB, truncated response snippets quarantined for analysis)
   - `parent_step_run_id` (nullable UUID for "Find my limit" step sequences)
   - `started_at`, `stop_requested_at`, `finished_at`, `deadline_at`, `controller_epoch` (int)

3. **`workers`** — Registered worker fleet
   - `id` (string PK), `hostname`, `status` (`alive` | `dead`), `capabilities` (JSONB)
   - `last_heartbeat_at`, `registered_at`

4. **`run_assignments`** — Per-worker shard of a run
   - `id` (UUID PK), `run_id` (FK), `worker_id` (FK)
   - `assigned_rate_rps` (float), `assigned_vus` (int)
   - `status` (`assigned` | `running` | `completed` | `stopped` | `dead`)
   - `last_heartbeat_at`, `started_at`, `finished_at`, `stop_acked_at`
   - Unique `(run_id, worker_id)`

5. **`metric_buckets`** — **Per-second, per-worker aggregates (NO per-request rows)**
   - `id` (bigserial PK), `run_id` (FK), `worker_id` (FK), `epoch_sec` (bigint)
   - `total_requests`, `ok_count`, `http_error_count`, `timeout_count`, `connect_error_count`, `other_error_count`
   - `bytes_received` (bigint), `status_counts` (JSONB)
   - `latency_min_ms`, `latency_max_ms`, `latency_sum_ms` (float)
   - `histogram_buckets` (JSONB sparse map of `bucket_index -> count`, log-linear)
   - Unique `(run_id, worker_id, epoch_sec)` so retries/flushes are idempotent

6. **`analysis_reports`** — Stored LLM analyst reports with verification results
   - `id` (UUID PK), `run_id` (FK), `provider`, `raw_output`, `summary`, `likely_problem`, `suggested_next_test`
   - `verified` (bool), `flagged_numbers` (JSONB), `injection_detected` (bool), `code_verdict` (string), `created_at`

---

## 4. How Workers Talk to the Controller

No job queue library is used. Coordination uses **HTTP over FastAPI + PostgreSQL state**:

1. **Registration:** On startup, each worker calls `POST /internal/workers/register` with its `worker_id`.
2. **Heartbeat & command polling (every 0.5–1.0s):** Worker calls `POST /internal/workers/{id}/heartbeat` with its active `run_id` (if any). Controller returns one command:
   - `START` (with `run_id`, shard `assigned_rate_rps`/`assigned_vus`, `target_url`, `pinned_ip`, `duration_sec`, `timeout_sec`, `mode`)
   - `STOP` (with `run_id`) — worker cancels its asyncio task group immediately and acknowledges via `POST /internal/runs/{id}/ack-stop`
   - `IDLE`
3. **Metric flushing (every 1.0s):** While running, the worker aggregates completed requests in memory for each integer second `epoch_sec` and posts the bucket via `POST /internal/runs/{id}/metrics` (upsert on `(run_id, worker_id, epoch_sec)`).
4. **Load splitting:** When starting a run, the controller selects all `alive` workers (at least 1, typically 3). For `open` mode, `rate_rps` is split evenly (`R / k`, with remainder on the first worker). For `closed` mode, `virtual_users` is split as evenly as possible using `divmod(N, k)`.

---

## 5. Failure Handling Design

| Failure Scenario | How MiniLoad Handles It |
|---|---|
| **Worker killed mid-run** | Controller reaper checks `last_heartbeat_at` every 1s. If a worker misses heartbeats beyond `worker_stale_sec` (default 4s), its assignment is marked `dead`, the run is flagged `incomplete = true` with reason `"Worker <id> died during run"`, and remaining workers continue until completion so results are never lost or stuck. |
| **Controller restarts mid-run** | On startup, controller increments `controller_epoch` and inspects PostgreSQL for any run in `running` or `stopping` state. If past `deadline_at + grace`, it finalizes the run (`incomplete = true` if assignments didn't finish). Otherwise, returning workers immediately resume reporting/polling seamlessly because all state is in the DB. |
| **Stop pressed** | `POST /runs/{id}/stop` sets `status = 'stopping'` and `stop_requested_at = now()` atomically in DB. Workers poll every `0.5s` (or faster when active), cancel in-flight `aiohttp` requests immediately on receiving `STOP`, flush their final partial bucket, and ack. Controller marks run `stopped` as soon as all alive workers ack (or deadline of `3.0s` expires). Total shutdown time is < 1–2s (well within 3s). |
| **Duplicate start request** | Clients supply `Idempotency-Key` header (or `idempotency_key` body field). PostgreSQL `UNIQUE` constraint on `test_runs.idempotency_key` guarantees exactly one run row is ever created; duplicate calls return the existing run (`200 OK`, `idempotent_replay: true`). |

---

## 6. Mergeable Histogram Design

We implement a pure-Python **log-linear histogram** (`miniload/histogram.py`):
- Sub-bucket resolution: 64 linear bins per power-of-2 octave (≈1.56% worst-case relative error, far tighter than naive wide buckets).
- Coverage: `0.001 ms` (1 µs) up to `600,000 ms` (10 min).
- Sparse storage: only non-zero `{bucket_index: count}` pairs are serialized to JSONB in PostgreSQL.
- Exact additive merging: `merged[i] = sum(h[i] for h in histograms)` across any subset of workers and seconds—commutative, associative, and exact up to bucket width.
- **Why averaging p99 is wrong:** If Worker A has 1,000 requests at 10ms (`p99=10ms`) and Worker B has 10 requests at 500ms (`p99=500ms`), naive average gives `255ms`. True global p99 across 1,010 requests is `10ms` (only 0.99% are slow—wait, 10/1010 = 0.99%, so the 99th percentile rank is inside the 10ms group!). Conversely, if Worker B had 100 requests at 500ms (9.1% slow), naive average still says `255ms`, while true global p99 is `500ms`.

---

## 7. Security & AI Guardrails

1. **Target Safety (`miniload/safety.py`):**
   - Rejects non-HTTP(S) schemes.
   - Resolves DNS once and validates **every** returned IP against blocked ranges (RFC1918 private, loopback, link-local, multicast, CGNAT, cloud metadata `169.254.169.254`).
   - Explicit allowlist (`MINILOAD_ALLOWED_HOSTS`) permits only configured local targets (e.g., `target`, `127.0.0.1`, `localhost`).
   - **DNS rebinding mitigation:** Workers connect to the validated/pinned IP with the original `Host` header (and TLS SNI for HTTPS).
   - **Redirect safety:** Automatic redirects are disabled; each `3xx` hop is re-validated through the full allowlist/IP check (max 5 hops).
   - **Ownership verification:** Before starting a run, controller fetches `<origin>/.well-known/miniload-verify` (or `/verify-ownership`) and confirms it matches the configured secret token.
2. **LLM Grounding & Prompt-Injection Defense (`miniload/analyst/`):**
   - Pass/fail verdict is computed **exclusively** by deterministic Python code (`thresholds.py`).
   - Untrusted target response excerpts are wrapped inside explicit data delimiters and stripped of control directives.
   - Every numeric token in the LLM's response (percentages, latencies, RPS, counts, ratios) is extracted and checked against the real run metrics dictionary (with tolerance for rounding). Any ungrounded/invented number flags and rejects the report (`verified = false`).
