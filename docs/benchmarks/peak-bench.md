# Benchmark peak-r3 (2026-11-30T12:53:47)

## Environment

- **os**: Windows 10 (10.0.26300)
- **machine**: AMD64
- **python**: 3.11.9
- **cpu**: 12th Gen Intel(R) Core(TM) i7-1255U
- **logical_cpus**: 12
- **database**: sqlite:results\bench\published\20261130-125316\peak-r3-20261130-125347\control.db (SQLite 3.45.1)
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
| wall_seconds | 12.74 |
| evaluations | 8000 |
| throughput_per_s | 627.8 |
| theoretical_max_per_s | 1280.0 |
| efficiency | 0.49 |
| jobs_finished | 4 |
| jobs_failed | 0 |
| case_failure_rate_after_retries | 0.0 |
| agent_latency_s | {"p50": 0.055, "p95": 0.078, "p99": 0.114, "mean": 0.0648} |
| queue_wait_s | {"p50": 0.1655, "max": 0.188} |
| job_duration_s | {"p50": 12.34, "max": 12.43} |
| worker_cpu_percent_of_one_core | {"mean": 271.0, "peak": 396.8} |
| worker_cpu_percent_of_machine | {"mean": 22.6, "peak": 33.1} |
| machine_cpu_percent | {"mean": 39.5, "peak": 54.3} |
| worker_rss_mb_total | {"mean": 114.2, "peak": 132.0} |
| tokens | {"input": 2807324, "output": 640709, "per_evaluation": 431.0} |
| cost_usd | {"total": 18.0326, "per_evaluation": 0.0022541, "per_1000_evaluations": 2.2541} |
| duplicate_successful_records | 0 |
| job_attempts_total | 4 |
| failover | None |
| control_plane_ops | {"jobs": 200, "seconds": 0.138, "jobs_per_s": 1451.8, "note": "claim + heartbeat + complete, one client, same database"} |
| database_size_mb | 0.21 |

## Jobs

| Job | Status | Attempts | Reclaimed | Cases | Errors | Queue wait s | Duration s |
|---|---|---|---|---|---|---|---|
| bench-000 | finished | 1 | False | 2000 | 0 | 0.157 | 11.47 |
| bench-001 | finished | 1 | False | 2000 | 0 | 0.159 | 12.41 |
| bench-002 | finished | 1 | False | 2000 | 0 | 0.172 | 12.27 |
| bench-003 | finished | 1 | False | 2000 | 0 | 0.188 | 12.43 |
