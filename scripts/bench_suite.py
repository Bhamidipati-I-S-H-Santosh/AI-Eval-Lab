"""Run the published benchmark suite (docs/benchmarks.md) and collect results.

    python scripts/bench_suite.py [--out results/bench/suite] [--quick] [--postgres URL]

Scenarios: peak (burst), scale-out (more workers), sustained (steady arrivals),
failover (a worker is killed mid-run), and peak on PostgreSQL (an embedded
server from the `pgserver` package on a random port, or --postgres URL; never a
local server on 5432). Results: <out>/suite.json and one folder per scenario.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from zenspector.bench import run_bench  # noqa: E402


def embedded_postgres() -> str | None:
    try:
        import pgserver
    except ImportError:
        return None
    binp = Path(pgserver.__file__).parent / "pginstall" / "bin"
    os.environ["PATH"] = str(binp) + os.pathsep + os.environ.get("PATH", "")
    if os.name == "nt":
        os.environ.setdefault("PSYCOPG_IMPL", "python")
    srv = pgserver.get_server(tempfile.mkdtemp(prefix="zenspector-bench-pg-"), cleanup_mode="stop")
    embedded_postgres.srv = srv
    return srv.get_uri()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="results/bench/suite")
    ap.add_argument("--quick", action="store_true", help="10x smaller workloads (smoke test)")
    ap.add_argument("--postgres", help="PostgreSQL URL for the database scenario")
    ap.add_argument("--only", help="comma-separated scenario names")
    ap.add_argument("--repeat", type=int, default=3, help="runs per scenario; the median is reported")
    a = ap.parse_args()
    f = 10 if a.quick else 1
    scen = {
        "peak": dict(cases=2000 // f, jobs=4, workers=2, slots=2, concurrency=16),
        "scale-out": dict(cases=1000 // f, jobs=8, workers=4, slots=2, concurrency=16),
        "sustained": dict(cases=500 // f, jobs=12, workers=2, slots=2, concurrency=16, arrival="steady",
                          arrival_gap_s=4.0 / (f if f > 1 else 1)),
        # 3 workers for 4 jobs: spare slots, so a dead worker's job is reclaimed as soon as its lease expires
        "failover": dict(cases=2000 // f, jobs=4, workers=3, slots=2, concurrency=16, kill_worker=True,
                         lease_seconds=10.0),
        "peak-postgres": dict(cases=2000 // f, jobs=4, workers=2, slots=2, concurrency=16, database="pg"),
    }
    if a.only:
        scen = {k: v for k, v in scen.items() if k in a.only.split(",")}
    out = Path(a.out) / time.strftime("%Y%m%d-%H%M%S")
    out.mkdir(parents=True, exist_ok=True)
    results = {}
    # Warm-up, discarded: the first worker processes after a code change or a reboot run at
    # less than half speed (byte-code compilation, OS file cache, antivirus scanning new
    # processes). Without this, the first scenario measured is unfairly slow.
    print("\n=== warm-up (discarded) ===", flush=True)
    run_bench(out=str(out), label="warmup", cases=300 // f, jobs=2, workers=2, slots=1, concurrency=16,
              latency_ms=50, error_rate=0.01, agents=2)
    for name, kw in scen.items():
        if kw.get("database") == "pg":
            url = a.postgres or embedded_postgres()
            if not url:
                print(f"skip {name}: no PostgreSQL (pip install pgserver or pass --postgres)")
                continue
            kw["database"] = url
        kw.setdefault("agents", min(kw["jobs"], 8))
        runs = []
        for i in range(max(1, a.repeat)):
            print(f"\n=== {name} (run {i + 1}/{a.repeat}) ===", flush=True)
            runs.append(run_bench(out=str(out), label=f"{name}-r{i + 1}", latency_ms=50, error_rate=0.01, **kw))
        runs.sort(key=lambda r: r["results"]["throughput_per_s"] or 0)
        med = runs[len(runs) // 2]                      # the median run, reported whole
        results[name] = {"configuration": med["configuration"], "results": med["results"],
                         "environment": med["environment"], "output_dir": med["output_dir"],
                         "all_runs_throughput_per_s": [r["results"]["throughput_per_s"] for r in runs],
                         "all_runs_p95_s": [r["results"]["agent_latency_s"]["p95"] for r in runs]}
        (out / "suite.json").write_text(json.dumps(results, indent=2), encoding="utf-8")
    print(f"\nsuite: {out / 'suite.json'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
