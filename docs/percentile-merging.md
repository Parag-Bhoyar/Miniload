# Why Averaging `p99` Across Workers Is Wrong

Suppose a test runs across two workers:

- **Worker 1:** 1,000 requests, all taking **10 ms** → Worker 1 `p99 = 10 ms`.
- **Worker 2:** 100 requests, all taking **500 ms** → Worker 2 `p99 = 500 ms`.

## Naive Average (WRONG)

$$\frac{p99_1 + p99_2}{2} = \frac{10 + 500}{2} = \mathbf{255\text{ ms}}$$

## True Global `p99` (RIGHT)

Combining all **1,100** requests:
- Requests 1–1,000 take 10 ms.
- Requests 1,001–1,100 take 500 ms.
- The 99th percentile rank is $\lceil 0.99 \times 1100 \rceil = 1089$, which falls squarely inside the 500 ms group!
- **True global `p99 = 500 ms`** — the naive average under-reported tail latency by nearly **2×**!

Conversely, if Worker 2 had only **10** requests at 500 ms (out of 1,010 total, i.e. 0.99%):
- Naive average still reports **255 ms**.
- True rank is $\lceil 0.99 \times 1010 \rceil = 1000$, which is inside the 10 ms group → **True global `p99 = 10 ms`**.

## How MiniLoad Solves It

`miniload/histogram.py` implements a sparse pure-Python **log-linear histogram**:
- 64 linear sub-buckets per power-of-2 octave (1.56% bucket width, < 0.8% midpoint error).
- Range: `1 µs` (`0.001 ms`) to `600,000 ms` (10 min).
- Each worker flushes `{bucket_index: count}` every second into PostgreSQL `metric_buckets`.
- Controller merges histograms across workers and time windows by summing counts per bucket index—an
  exact, commutative, associative operation.
