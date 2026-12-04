# Benchmark scale-out-r2 (2026-11-30T12:54:11)

## Environment

- **os**: Windows 10 (10.0.26300)
- **machine**: AMD64
- **python**: 3.11.9
- **cpu**: 12th Gen Intel(R) Core(TM) i7-1255U
- **logical_cpus**: 12
- **database**: sqlite:results\bench\published\20261130-125316\scale-out-r2-20261130-125410\control.db (SQLite 3.45.1)
- **ram_gb**: 15.6
- **physical_cpus**: 10
- **zenspector**: 0.3.0

## Configuration

- **jobs**: 8
- **cases_per_job**: 1000
- **workers**: 4
- **slots_per_worker**: 2
- **concurrency_per_job**: 16
- **agent_latency_ms**: 50
- **agent_error_rate**: 0.01
- **agent_servers**: 8
- **retries**: 2
- **arrival**: burst
- **arrival_gap_s**: None
- **lease_seconds**: 10.0
- **kill_worker**: False
- **price_usd_per_1m**: {'input': 3.0, 'output': 15.0}

## Results

| Metric | Value |
|---|---|
| wall_seconds | 8.69 |
| evaluations | 8000 |
| throughput_per_s | 921.1 |
| theoretical_max_per_s | 2560.0 |
| efficiency | 0.36 |
| jobs_finished | 8 |
| jobs_failed | 0 |
| case_failure_rate_after_retries | 0.0 |
| agent_latency_s | {"p50": 0.057, "p95": 0.082, "p99": 1.091, "mean": 0.0693} |
| queue_wait_s | {"p50": 0.221, "max": 0.26} |
| job_duration_s | {"p50": 7.865, "max": 8.36} |
| worker_cpu_percent_of_one_core | {"mean": 478.3, "peak": 693.7} |
| worker_cpu_percent_of_machine | {"mean": 39.9, "peak": 57.8} |
| machine_cpu_percent | {"mean": 59.9, "peak": 88.0} |
| worker_rss_mb_total | {"mean": 190.4, "peak": 216.3} |
| tokens | {"input": 2808852, "output": 638441, "per_evaluation": 430.9} |
| cost_usd | {"total": 18.0032, "per_evaluation": 0.0022504, "per_1000_evaluations": 2.2504} |
| duplicate_successful_records | 0 |
| job_attempts_total | 8 |
| failover | None |
| control_plane_ops | {"jobs": 200, "seconds": 0.147, "jobs_per_s": 1362.6, "note": "claim + heartbeat + complete, one client, same database"} |
| database_size_mb | 0.21 |

## Jobs

| Job | Status | Attempts | Reclaimed | Cases | Errors | Queue wait s | Duration s |
|---|---|---|---|---|---|---|---|
| bench-000 | finished | 1 | False | 1000 | 0 | 0.2 | 7.15 |
| bench-001 | finished | 1 | False | 1000 | 0 | 0.202 | 7.56 |
| bench-002 | finished | 1 | False | 1000 | 0 | 0.203 | 7.09 |
| bench-003 | finished | 1 | False | 1000 | 0 | 0.215 | 8.29 |
| bench-004 | finished | 1 | False | 1000 | 0 | 0.227 | 7.89 |
| bench-005 | finished | 1 | False | 1000 | 0 | 0.232 | 7.84 |
| bench-006 | finished | 1 | False | 1000 | 0 | 0.245 | 8.12 |
| bench-007 | finished | 1 | False | 1000 | 0 | 0.26 | 8.36 |
