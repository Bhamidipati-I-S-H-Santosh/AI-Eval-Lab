# Benchmark sustained-r2 (2026-11-30T12:55:20)

## Environment

- **os**: Windows 10 (10.0.26300)
- **machine**: AMD64
- **python**: 3.11.9
- **cpu**: 12th Gen Intel(R) Core(TM) i7-1255U
- **logical_cpus**: 12
- **database**: sqlite:results\bench\published\20261130-125316\sustained-r2-20261130-125520\control.db (SQLite 3.45.1)
- **ram_gb**: 15.6
- **physical_cpus**: 10
- **zenspector**: 0.3.0

## Configuration

- **jobs**: 12
- **cases_per_job**: 500
- **workers**: 2
- **slots_per_worker**: 2
- **concurrency_per_job**: 16
- **agent_latency_ms**: 50
- **agent_error_rate**: 0.01
- **agent_servers**: 8
- **retries**: 2
- **arrival**: steady
- **arrival_gap_s**: 4.0
- **lease_seconds**: 10.0
- **kill_worker**: False
- **price_usd_per_1m**: {'input': 3.0, 'output': 15.0}

## Results

| Metric | Value |
|---|---|
| wall_seconds | 48.37 |
| evaluations | 6000 |
| throughput_per_s | 124.1 |
| theoretical_max_per_s | 1280.0 |
| efficiency | 0.097 |
| jobs_finished | 12 |
| jobs_failed | 0 |
| case_failure_rate_after_retries | 0.0 |
| agent_latency_s | {"p50": 0.055, "p95": 0.078, "p99": 0.1, "mean": 0.0662} |
| queue_wait_s | {"p50": 0.062, "max": 0.167} |
| job_duration_s | {"p50": 3.26, "max": 4.38} |
| worker_cpu_percent_of_one_core | {"mean": 59.6, "peak": 137.1} |
| worker_cpu_percent_of_machine | {"mean": 5.0, "peak": 11.4} |
| machine_cpu_percent | {"mean": 17.5, "peak": 42.6} |
| worker_rss_mb_total | {"mean": 87.2, "peak": 92.0} |
| tokens | {"input": 2105440, "output": 480172, "per_evaluation": 430.9} |
| cost_usd | {"total": 13.5189, "per_evaluation": 0.0022532, "per_1000_evaluations": 2.2531} |
| duplicate_successful_records | 0 |
| job_attempts_total | 12 |
| failover | None |
| control_plane_ops | {"jobs": 200, "seconds": 0.144, "jobs_per_s": 1386.4, "note": "claim + heartbeat + complete, one client, same database"} |
| database_size_mb | 0.22 |

## Jobs

| Job | Status | Attempts | Reclaimed | Cases | Errors | Queue wait s | Duration s |
|---|---|---|---|---|---|---|---|
| bench-000 | finished | 1 | False | 500 | 0 | 0.167 | 2.87 |
| bench-001 | finished | 1 | False | 500 | 0 | 0.068 | 4.04 |
| bench-002 | finished | 1 | False | 500 | 0 | 0.089 | 3.54 |
| bench-003 | finished | 1 | False | 500 | 0 | 0.028 | 3.21 |
| bench-004 | finished | 1 | False | 500 | 0 | 0.057 | 3.31 |
| bench-005 | finished | 1 | False | 500 | 0 | 0.022 | 4.38 |
| bench-006 | finished | 1 | False | 500 | 0 | 0.072 | 2.82 |
| bench-007 | finished | 1 | False | 500 | 0 | 0.064 | 3.52 |
| bench-008 | finished | 1 | False | 500 | 0 | 0.064 | 2.28 |
| bench-009 | finished | 1 | False | 500 | 0 | 0.004 | 2.49 |
| bench-010 | finished | 1 | False | 500 | 0 | 0.06 | 2.27 |
| bench-011 | finished | 1 | False | 500 | 0 | 0.009 | 4.26 |
