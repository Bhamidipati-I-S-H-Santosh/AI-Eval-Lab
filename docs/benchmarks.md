# Benchmarks: job platform under load

Published run: 30 November 2026, Zenspector 0.3.0. Each scenario ran **3 times
after a discarded warm-up**; the table shows the median run, with all three
throughputs alongside. Raw data: [benchmarks/](benchmarks/).

## Test environment

| | |
|---|---|
| Machine | laptop, 12th Gen Intel Core i7-1255U (10 cores / 12 threads), 15.6 GB RAM |
| OS / Python | Windows 11 (build 26300), Python 3.11.9 |
| Databases | SQLite 3.45.1 (file, WAL); PostgreSQL 16.2 (embedded, same machine, pure-Python `psycopg` driver because this machine's Application Control blocks the compiled one) |
| Co-located | the mock agents, the workers and the database all ran on this one laptop, competing for its CPU |

## Results

| Scenario | Workload | Throughput (evaluations/s) | All 3 runs | Agent latency p50 / p95 / p99 | Queue wait p50 | Jobs failed | Duplicate records |
|---|---|---|---|---|---|---|---|
| **Peak** (burst) | 4 jobs × 2,000 = 8,000 · 2 workers × 2 slots | **628** | 604 · 628 · 644 | 55 / 78 / 114 ms | 0.17 s | 0 | 0 |
| **Scale-out** | 8 jobs × 1,000 = 8,000 · 4 workers × 2 slots | **921** | 913 · 921 · 936 | 57 / 82 / 1,091 ms | 0.22 s | 0 | 0 |
| **Sustained** (a job every 4 s) | 12 jobs × 500 = 6,000 · 2 workers × 2 slots | 124 (= the offered load) | 123 · 124 · 126 | 55 / 78 / 100 ms | 0.06 s | 0 | 0 |
| **Failover** (a worker hard-killed at ~35%) | 4 jobs × 2,000 = 8,000 · 3 workers × 2 slots | **392** | 359 · 392 · 395 | 53 / 76 / 91 ms | 0.18 s | 0 | 0 |
| **Peak on PostgreSQL** | as Peak | **596** | 589 · 596 · 597 | 55 / 79 / 100 ms | 0.35 s | 0 | 0 |

Across all 15 published runs (not counting the warm-up): 114,000 evaluations
in 96 jobs, with 0 failed jobs, 0 cases left in error and 0 duplicate
successful records. In each of the 3 failover runs both orphaned jobs were
reclaimed after 9.6–9.8 s, and all 4 jobs passed their gates.

| Resource and cost (median run) | Peak | Scale-out | Sustained | Failover | Peak (PostgreSQL) |
|---|---|---|---|---|---|
| Worker CPU, mean (% of one core, all workers) | 271 % | 478 % | 60 % | 165 % | 271 % |
| Worker CPU per evaluation | 4.3 ms | 5.2 ms | — | — | 4.5 ms |
| Machine CPU, mean / peak | 40 / 54 % | 60 / 88 % | 18 / 43 % | 27 / 45 % | 40 / 58 % |
| Worker memory, total RSS peak | 132 MB | 216 MB | 92 MB | 157 MB | 150 MB |
| Failure rate after retries (1 % injected) | 0 | 0 | 0 | 0 | 0 |
| Tokens per evaluation | 431 | 431 | 431 | 431 | 431 |
| Cost per 1,000 evaluations (at $3 / $15 per M) | $2.25 | $2.25 | $2.25 | $2.25 | $2.25 |
| Control-plane DB after the run | 0.2 MB | 0.2 MB | 0.2 MB | 0.2 MB | – |
| Job cycles/s (claim + heartbeat + complete, 1 client) | 1,452 | 1,363 | 1,386 | 1,282 | 146 |

**Also checked against a containerized PostgreSQL** (`postgres:16-alpine` in
Docker, PostgreSQL 16.16, on port 5433): the control-plane tests pass, and a
failover run (4 jobs × 1,500, 3 workers, 5 s lease, a worker running 2 jobs
killed at 44 %) reclaimed both jobs after **4.8 s**. All 4 jobs finished with
0 duplicate records.

## What the numbers show

- **Scaling.** Going from 2 to 4 worker processes raised throughput from 628/s
  to 921/s (×1.47). It did not double, because the machine itself ran out of
  CPU: machine CPU peaked at 88 %, with eight mock agents on the same laptop.
  The same saturation explains scale-out's 1.1 s p99, since agent requests
  queued for CPU. On separate machines, workers scale out independently; the
  queue is not the limit.
- **Database.** SQLite and PostgreSQL give the same evaluation throughput
  (628 vs 596/s). Evaluations do not touch the database; only job claims,
  heartbeats every lease/3 and completions do. PostgreSQL's job cycles are
  slower here (146/s vs 1,452/s) because the pure-Python driver pays a TCP
  round trip per statement. That is still about 100× more than a queue of
  multi-second jobs needs.
- **Failover.** A worker running 2 of the 4 jobs was hard-killed (process and
  interpreter, no cleanup) at about 35 % progress. The other workers reclaimed
  both jobs **9.8 s** later, against a 10 s lease. Both jobs then resumed from
  their saved results and finished with gates passed, and no successful case
  was recorded twice. The cost was the wait for the lease to expire (wall time
  20 s against 13 s for Peak). A shorter lease fails over faster but needs more
  frequent heartbeats.
- **Sustained.** With a job arriving every 4 s, each job waited 0.06 s in the
  queue and took 3.3 s (p50) to run. Throughput equals the offered load, and
  workers sat idle 80 % of the time.
- **Retries.** The 1 % of calls that failed with HTTP 500 all succeeded on
  retry (2 retries), so no case ended in error.
- **Efficiency.** Throughput reached 30–49 % of the theoretical ceiling (busy
  slots × concurrency ÷ agent latency). The gap is client CPU: about 4.3 ms of
  Python per evaluation (HTTP client, JSON, persistence, scoring). One worker
  process therefore tops out at about 230 evaluations/s. Scale with more
  worker processes, not more slots per process. With real agents (1–10 s per
  call) the same CPU supports 20–200× more concurrent calls, so the agent's
  own rate limits become the bound.

## Bottlenecks found and fixed

Profiling with `cProfile`, during the work recorded here:

| Bottleneck | Evidence | Fix |
|---|---|---|
| `requests` re-read every environment variable and, on Windows, the registry proxy settings, on every call (`trust_env`) | 1.38 M → 0.55 M Python function calls per 300 agent calls (−60 %); `getproxies_environment` and `os.environ` iteration were the top entries | proxy and CA-bundle settings resolved once per adapter; `HTTP(S)_PROXY` / `NO_PROXY` still honoured (`zenspector/adapters/http_agent.py`) |
| Connection pool of 10 for 16+ concurrent calls | calls beyond 10 opened and discarded TCP connections | pool sized to 64 connections |
| An fsync per saved case, under the file lock | 2.2 ms per fsync on this machine, serialized | grouped fsync: at most every 200 ms plus once when the run's cases finish. A killed process still loses nothing (data reaches the OS at once); a power cut can lose up to 200 ms of results, which are re-run on resume. `fsync: always` restores the old behaviour (`zenspector/storage/local.py`) |
| Flaky-case detection was O(cases²) | 1.6 s of 2.8 s scoring time at 2,000 cases | single pass (`zenspector/runner.py`) |
| The dead-job sweep ran on every claim | 2 extra queries per claim | at most every min(5 s, lease/2) (`zenspector/control/jobs.py`) |

The first three fixes together cut a single 2,000-case job from 24.8 s to
18.7 s, end to end, against one mock-agent process, before the `trust_env`
fix was added. No clean before/after suite was recorded for all five fixes
together, so no overall speed-up is claimed here.

**Measurement pitfall found.** In the first suites, the first scenario ran at
less than half speed (284/s vs 618/s when re-run) on both databases. That was
cold start (fresh byte-code, file cache, antivirus scanning new processes),
not the database. The suite now runs a discarded warm-up and reports the
median of three runs.

## Method

`python -m zenspector bench` (single scenario) and `python scripts/bench_suite.py`
(the five scenarios below) run the real platform end to end:

- **Mock agents.** Separate processes answer over HTTP after a set latency
  (Gaussian, mean 50 ms, sd 12.5 ms). They fail 1% of calls with HTTP 500 and
  report 250–450 input and 40–120 output tokens per call. One process serves
  each job: a single Python HTTP server tops out at about 185 calls/s on this
  machine, so sharing one would measure the mock, not zenspector.
- **Workers.** Real `zenspector worker` processes on a fresh control-plane
  database (SQLite file, or an embedded PostgreSQL 16 on its own random port).
- **Jobs.** Ordinary evaluation runs: HTTP adapter, retries (2), per-case
  persistence, scoring, report and gates.
- **Measurements:**
  - wall time and throughput;
  - agent latency percentiles, from each case's recorded `latency_s`;
  - queue wait (submit → claim) and job duration;
  - CPU% and RSS of every worker process, including the interpreter child the
    venv launcher starts on Windows, sampled every 0.5 s;
  - machine CPU%;
  - failure rate after retries;
  - duplicate successful records;
  - tokens and cost per evaluation;
  - failover time;
  - a control-plane round-trip microbenchmark (claim + heartbeat + complete).

**What this measures, and what it doesn't.**
- It measures zenspector's own overhead, scaling and resilience.
- It does not measure an LLM's latency, rate limits or quality. Real agents are
  usually 1–10 s per call, so with real agents the platform overhead below is a
  much smaller share of the total.
- Cost uses the mock's token counts at $3 / $15 per million input / output
  tokens (a typical frontier-model list price). Substitute your model's prices;
  the token counts per evaluation are what carries over.
- No judge is configured in these runs. An LLM judge adds one model call per
  judged metric per case, with its own tokens and cost.

Reproduce:

```bash
pip install -e ".[dev]" pgserver psutil
python scripts/bench_suite.py                 # about 4 minutes on the machine below
python scripts/bench_suite.py --quick         # 10x smaller, under a minute
python -m zenspector bench --cases 5000 --jobs 8 --workers 4 --database postgresql://...   # your own setup
```

Raw outputs of the published run: [benchmarks/](benchmarks/) (`suite.json`, and
`bench.json` / `bench.md` per scenario).
