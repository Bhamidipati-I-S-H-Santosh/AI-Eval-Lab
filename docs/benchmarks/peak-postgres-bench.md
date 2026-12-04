# Benchmark peak-postgres-r2 (2026-11-30T12:58:22)

## Environment

- **os**: Windows 10 (10.0.26300)
- **machine**: AMD64
- **python**: 3.11.9
- **cpu**: 12th Gen Intel(R) Core(TM) i7-1255U
- **logical_cpus**: 12
- **database**: postgresql://127.0.0.1:52447/postgres (PostgreSQL 16.2 on x86_64-pc-mingw64)
- **ram_gb**: 15.6
- **physical_cpus**: 10
- **zenspector**: 0.3.0

## Configuration

- **jobs**: 4
- **cases_per_job**: 2000
- **workers**: 2
- **slots_per_worker**: 2
- **concurrency_per_job**: 16
- **agent_latency_ms**: 50
- **agent_error_rate**: 0.01
- **agent_servers**: 4
- **retries**: 2
- **arrival**: burst
- **arrival_gap_s**: None
- **lease_seconds**: 10.0
- **kill_worker**: False
- **price_usd_per_1m**: {'input': 3.0, 'output': 15.0}

## Results

| Metric | Value |
|---|---|
| wall_seconds | 13.42 |
| evaluations | 8000 |
| throughput_per_s | 596.3 |
| theoretical_max_per_s | 1280.0 |
| efficiency | 0.466 |
| jobs_finished | 4 |
| jobs_failed | 0 |
| case_failure_rate_after_retries | 0.0 |
| agent_latency_s | {"p50": 0.055, "p95": 0.079, "p99": 0.1, "mean": 0.0649} |
| queue_wait_s | {"p50": 0.347, "max": 0.359} |
| job_duration_s | {"p50": 12.29, "max": 12.8} |
| worker_cpu_percent_of_one_core | {"mean": 271.1, "peak": 377.1} |
| worker_cpu_percent_of_machine | {"mean": 22.6, "peak": 31.4} |
| machine_cpu_percent | {"mean": 39.9, "peak": 57.9} |
| worker_rss_mb_total | {"mean": 135.1, "peak": 149.6} |
| tokens | {"input": 2807324, "output": 640709, "per_evaluation": 431.0} |
| cost_usd | {"total": 18.0326, "per_evaluation": 0.0022541, "per_1000_evaluations": 2.2541} |
| duplicate_successful_records | 0 |
| job_attempts_total | 4 |
| failover | None |
| control_plane_ops | {"jobs": 200, "seconds": 1.366, "jobs_per_s": 146.4, "note": "claim + heartbeat + complete, one client, same database"} |
| database_size_mb | None |

## Jobs

| Job | Status | Attempts | Reclaimed | Cases | Errors | Queue wait s | Duration s |
|---|---|---|---|---|---|---|---|
| bench-000 | finished | 1 | False | 2000 | 0 | 0.32 | 11.49 |
| bench-001 | finished | 1 | False | 2000 | 0 | 0.34 | 12.09 |
| bench-002 | finished | 1 | False | 2000 | 0 | 0.354 | 12.49 |
| bench-003 | finished | 1 | False | 2000 | 0 | 0.359 | 12.8 |
