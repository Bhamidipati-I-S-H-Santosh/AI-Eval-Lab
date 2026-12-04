# Benchmark failover-r3 (2026-11-30T12:57:42)

## Environment

- **os**: Windows 10 (10.0.26300)
- **machine**: AMD64
- **python**: 3.11.9
- **cpu**: 12th Gen Intel(R) Core(TM) i7-1255U
- **logical_cpus**: 12
- **database**: sqlite:results\bench\published\20261130-125316\failover-r3-20261130-125742\control.db (SQLite 3.45.1)
- **ram_gb**: 15.6
- **physical_cpus**: 10
- **zenspector**: 0.3.0

## Configuration

- **jobs**: 4
- **cases_per_job**: 2000
- **workers**: 3
- **slots_per_worker**: 2
- **concurrency_per_job**: 16
- **agent_latency_ms**: 50
- **agent_error_rate**: 0.01
- **agent_servers**: 4
- **retries**: 2
- **arrival**: burst
- **arrival_gap_s**: None
- **lease_seconds**: 10.0
- **kill_worker**: True
- **price_usd_per_1m**: {'input': 3.0, 'output': 15.0}

## Results

| Metric | Value |
|---|---|
| wall_seconds | 20.4 |
| evaluations | 8000 |
| throughput_per_s | 392.1 |
| theoretical_max_per_s | 1280.0 |
| efficiency | 0.306 |
| jobs_finished | 4 |
| jobs_failed | 0 |
| case_failure_rate_after_retries | 0.0 |
| agent_latency_s | {"p50": 0.053, "p95": 0.076, "p99": 0.091, "mean": 0.0627} |
| queue_wait_s | {"p50": 0.1835, "max": 0.191} |
| job_duration_s | {"p50": 14.995, "max": 20.11} |
| worker_cpu_percent_of_one_core | {"mean": 164.9, "peak": 289.0} |
| worker_cpu_percent_of_machine | {"mean": 13.7, "peak": 24.1} |
| machine_cpu_percent | {"mean": 27.3, "peak": 45.1} |
| worker_rss_mb_total | {"mean": 112.5, "peak": 156.5} |
| tokens | {"input": 2807639, "output": 641013, "per_evaluation": 431.1} |
| cost_usd | {"total": 18.0381, "per_evaluation": 0.0022548, "per_1000_evaluations": 2.2548} |
| duplicate_successful_records | 0 |
| job_attempts_total | 6 |
| failover | {"killed_pid": 25816, "killed_at_progress": 2956, "jobs_on_killed_worker": 2, "jobs_reclaimed": 2, "lease_expired_within_s": 10.0, "seconds_until_first_reclaim": 9.83, "lease_seconds": 10.0} |
| control_plane_ops | {"jobs": 200, "seconds": 0.156, "jobs_per_s": 1282.4, "note": "claim + heartbeat + complete, one client, same database"} |
| database_size_mb | 0.21 |

## Jobs

| Job | Status | Attempts | Reclaimed | Cases | Errors | Queue wait s | Duration s |
|---|---|---|---|---|---|---|---|
| bench-000 | finished | 2 | True | 2000 | 0 | 0.176 | 19.37 |
| bench-001 | finished | 1 | False | 2000 | 0 | 0.176 | 9.62 |
| bench-002 | finished | 2 | True | 2000 | 0 | 0.191 | 20.11 |
| bench-003 | finished | 1 | False | 2000 | 0 | 0.191 | 10.62 |
