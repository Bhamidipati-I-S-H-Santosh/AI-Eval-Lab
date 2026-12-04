"""Load test for the job platform: `python -m zenspector bench`.

What it does, end to end, with real processes:
  * starts mock agent servers (separate processes) that answer over HTTP after
    a configurable latency (with jitter), fail a configurable share of calls
    with HTTP 500, and report token usage like an LLM API;
  * starts W worker processes (`zenspector worker`) on a fresh control-plane
    database (SQLite by default, or --database postgresql://...);
  * submits J jobs of N questions each, all at once (peak) or one every few
    seconds (--arrival steady, sustained load);
  * samples CPU and memory of every worker process;
  * optionally kills a worker mid-run (--kill-worker) to measure failover;
  * writes bench.json and bench.md with environment, configuration, workload
    and results to --out.

The mock agent isolates the platform's own overhead and scaling. It does not
measure an LLM's latency or quality; cost figures use the token counts the
mock reports and the prices in --price-in / --price-out (USD per 1M tokens).
"""
from __future__ import annotations

import json
import os
import platform as _platform
import random
import socket
import statistics
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import yaml


# ---------- mock agent (run in its own process) ----------
def serve_mock_agent(port: int, latency_ms: float, error_rate: float, seed: int = 0) -> None:
    rnd = random.Random(seed or os.getpid())
    lock = threading.Lock()

    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def do_POST(self):
            n = int(self.headers.get("content-length") or 0)
            body = json.loads(self.rfile.read(n) or b"{}")
            with lock:
                delay = max(0.0, rnd.gauss(latency_ms, latency_ms * 0.25)) / 1000
                fail = rnd.random() < error_rate
                pt, ct = rnd.randint(250, 450), rnd.randint(40, 120)
            time.sleep(delay)
            if fail:
                out = json.dumps({"error": "upstream overloaded"}).encode()
                self.send_response(500)
            else:
                q = str(body.get("message", ""))
                out = json.dumps({"reply": {"text": f"You get 24 days of leave. ({q[:40]})"},
                                  "debug": {"sources": [{"doc_id": "leave_policy.md", "content": "24 days"}]},
                                  "usage": {"input_tokens": pt, "output_tokens": ct}}).encode()
                self.send_response(200)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

    class Server(ThreadingHTTPServer):
        def handle_error(self, request, _client_address):   # a killed client resets its sockets: expected
            pass

    srv = Server(("127.0.0.1", port), H)
    srv.daemon_threads = True
    srv.request_queue_size = 1024
    srv.serve_forever()


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def _pct(xs, q):
    if not xs:
        return None
    xs = sorted(xs)
    k = (len(xs) - 1) * q
    f = int(k)
    c = min(f + 1, len(xs) - 1)
    return round(xs[f] + (xs[c] - xs[f]) * (k - f), 4)


def _db_desc(db) -> str:
    try:
        v = db.one("SELECT version() AS v")["v"] if db.dialect == "postgres" else             "SQLite " + db.one("SELECT sqlite_version() AS v")["v"]
        return f"{db.describe()} ({v.split(',')[0]})"
    except Exception:
        return db.describe()


def _owner_pid(job: dict) -> int | None:
    try:                                   # worker id: host:pid:suffix
        return int((job.get("worker") or "").split(":")[-2])
    except (ValueError, IndexError):
        return None


def _family(proc, objects: bool = False):
    try:
        import psutil
        root = psutil.Process(proc.pid)
        fam = [root] + root.children(recursive=True)
    except Exception:
        return [] if objects else set()
    return fam if objects else {p.pid for p in fam}


def _busy_worker(wprocs, jobs):
    owners = {_owner_pid(j) for j in jobs if j["status"] == "running"}
    for p in wprocs:
        if _family(p) & owners:
            return p
    return None


def environment(db_desc: str) -> dict:
    env = {"os": f"{_platform.system()} {_platform.release()} ({_platform.version()})",
           "machine": _platform.machine(), "python": sys.version.split()[0],
           "cpu": _platform.processor() or "unknown", "logical_cpus": os.cpu_count(), "database": db_desc}
    if os.name == "nt":
        try:
            import winreg
            k = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DESCRIPTION\System\CentralProcessor\0")
            env["cpu"] = winreg.QueryValueEx(k, "ProcessorNameString")[0].strip()
        except Exception:
            pass
    elif Path("/proc/cpuinfo").is_file():
        for line in Path("/proc/cpuinfo").read_text().splitlines():
            if line.startswith("model name"):
                env["cpu"] = line.split(":", 1)[1].strip()
                break
    try:
        import psutil
        env["ram_gb"] = round(psutil.virtual_memory().total / 2**30, 1)
        env["physical_cpus"] = psutil.cpu_count(logical=False)
    except Exception:
        pass
    from . import __version__
    env["zenspector"] = __version__
    return env


class Sampler(threading.Thread):
    """CPU% and RSS of the worker processes, every 0.5 s."""

    def __init__(self, pids):
        super().__init__(daemon=True)
        import psutil
        self.procs = {}
        for p in pids:
            try:
                self.procs[p] = psutil.Process(p)
                self.procs[p].cpu_percent(None)
            except Exception:
                pass
        self.cpu, self.rss, self.stop_ev = [], [], threading.Event()
        self.seen = {}
        self.ncpu = psutil.cpu_count() or 1
        self.sys_cpu = []
        psutil.cpu_percent(None)
        self.psutil = psutil

    def run(self):
        while not self.stop_ev.wait(0.5):
            c = r = 0.0
            for root in list(self.procs.values()):
                try:      # on Windows a venv's python.exe is a launcher: the interpreter is its child
                    family = [root] + root.children(recursive=True)
                except Exception:
                    continue
                for p in family:
                    try:
                        if p.pid not in self.seen:
                            self.seen[p.pid] = p
                            p.cpu_percent(None)
                            continue
                        p = self.seen[p.pid]
                        c += p.cpu_percent(None)
                        r += p.memory_info().rss
                    except Exception:
                        continue
            self.cpu.append(c)
            self.rss.append(r / 2**20)
            self.sys_cpu.append(self.psutil.cpu_percent(None))


def run_bench(cases: int = 2000, jobs: int = 4, workers: int = 2, slots: int = 2, concurrency: int = 16,
              latency_ms: float = 50, error_rate: float = 0.01, database: str | None = None,
              kill_worker: bool = False, out: str = "results/bench", arrival: str = "burst",
              arrival_gap_s: float = 5.0, agents: int = 2, retries: int = 2, price_in: float = 3.0,
              price_out: float = 15.0, lease_seconds: float = 10.0, label: str = "", log=print) -> dict:
    from .control.db import Database
    from .control.jobs import JobQueue

    stamp = time.strftime("%Y%m%d-%H%M%S")
    work = Path(out) / f"{label + '-' if label else ''}{stamp}"
    work.mkdir(parents=True, exist_ok=True)
    root = work / "runs"
    configs = work / "configs"
    configs.mkdir()
    db_url = database or f"sqlite:///{(work / 'control.db').resolve()}"
    db = Database(db_url)
    q = JobQueue(db, lease_seconds=lease_seconds)

    # agents
    ports = [_free_port() for _ in range(agents)]
    agent_procs = [subprocess.Popen([sys.executable, "-c",
                                     f"from zenspector.bench import serve_mock_agent; serve_mock_agent({p}, {latency_ms}, "
                                     f"{error_rate}, {i + 1})"], cwd=os.getcwd())
                   for i, p in enumerate(ports)]
    for p in ports:
        for _ in range(100):
            try:
                socket.create_connection(("127.0.0.1", p), timeout=0.2).close()
                break
            except OSError:
                time.sleep(0.05)

    # dataset + one config per agent server (jobs alternate between them)
    ds = work / "cases.jsonl"
    ds.write_text("".join(json.dumps({"id": f"q{i:05d}", "input": f"How many leave days, variant {i}?",
                                      "expected_contains": ["24 days"], "expected_sources": ["leave_policy.md"]}) + "\n"
                          for i in range(cases)), encoding="utf-8")
    for i, p in enumerate(ports):
        (configs / f"bench{i}.yaml").write_text(yaml.safe_dump({
            "name": "bench", "system": {"type": "http", "url": f"http://127.0.0.1:{p}/chat",
                                        "request": {"message": "{input}"}, "answer_field": "reply.text",
                                        "retrieved_field": "debug.sources",
                                        "retrieved_map": {"id": "doc_id", "text": "content"},
                                        "usage_fields": {"prompt_tokens": "usage.input_tokens",
                                                         "completion_tokens": "usage.output_tokens"},
                                        "timeout": 30},
            "dataset": {"path": str(ds.resolve())},
            "run": {"concurrency": concurrency, "retries": {"max_attempts": retries + 1, "backoff_s": 0.05,
                                                            "max_backoff_s": 0.2}},
            "cost": {"input_per_1m": price_in, "output_per_1m": price_out},
            "gates": {"answer_contains": ">=0.9"}}), encoding="utf-8")
    server_cfg = {"storage": {"type": "local", "root": str(root.resolve())}, "configs_dir": str(configs.resolve()),
                  "database": {"url": db_url}, "auth": {"mode": "none"},
                  "workers": {"slots": slots, "lease_seconds": lease_seconds, "poll_seconds": 0.2,
                              "drain_seconds": 30}}
    (work / "server.yaml").write_text(yaml.safe_dump(server_cfg), encoding="utf-8")

    env = {**os.environ, "PYTHONUTF8": "1", "ZENSPECTOR_AUDIT_LOG": str(work / "audit.jsonl")}
    wprocs = [subprocess.Popen([sys.executable, "-m", "zenspector", "worker", "--config", str(work / "server.yaml")],
                               cwd=os.getcwd(), env=env, stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)
              for _ in range(workers)]
    sampler = Sampler([p.pid for p in wprocs])
    sampler.start()
    log(f"bench: {jobs} job(s) x {cases} questions, {workers} worker(s) x {slots} slot(s) x {concurrency} concurrency, "
        f"agent {latency_ms} ms, {error_rate:.1%} errors, db {db.describe()}")

    t0 = time.time()
    ids = []
    killed = None
    try:
        for j in range(jobs):
            ids.append(q.submit("run", "default", "bench", config=f"bench{j % len(ports)}",
                                run_id=f"bench-{j:03d}")["id"])
            if arrival == "steady" and j < jobs - 1:
                time.sleep(arrival_gap_s)
        total = cases * jobs
        last = -1
        while True:
            js = [q.get(i) for i in ids]
            done = sum((j["progress"]["done"] or 0) for j in js)
            if kill_worker and killed is None and done >= total * 0.3:
                victim = _busy_worker(wprocs, js) or wprocs[0]
                victim_jobs = [j["id"] for j in js if j["status"] == "running" and
                               _owner_pid(j) in _family(victim)]
                fam = _family(victim, objects=True)          # the venv launcher's interpreter child too
                victim.kill()
                for p in fam:
                    try:
                        p.kill()
                    except Exception:
                        pass
                killed = {"at": time.time(), "pid": victim.pid, "progress": done, "jobs": victim_jobs}
                log(f"  killed worker pid {victim.pid} (running {len(victim_jobs)} job(s)) at {done}/{total} cases")
            if done // max(1, total // 10) != last:
                last = done // max(1, total // 10)
                log(f"  {done}/{total} cases, {sum(j['status'] == 'finished' for j in js)}/{jobs} jobs finished, "
                    f"{time.time() - t0:.1f}s")
            if all(j["status"] in ("finished", "failed", "cancelled") for j in js):
                break
            if time.time() - t0 > 3600:
                raise TimeoutError("benchmark exceeded one hour")
            time.sleep(0.25)
        wall = time.time() - t0
    finally:
        sampler.stop_ev.set()
        for p in wprocs:
            if p.poll() is None:
                p.terminate()
        for p in wprocs:
            try:
                p.wait(60)
            except Exception:
                p.kill()
        for p in agent_procs:
            p.terminate()
            p.wait(10)

    # ---------- collect ----------
    js = [q.get(i) for i in ids]
    lat, errors, attempts_total, tokens_in, tokens_out = [], 0, 0, 0, 0
    dup_records = 0
    per_job = []
    for j in js:
        rd = root / j["run_id"]
        rows = [json.loads(l) for l in (rd / "results.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()] \
            if (rd / "results.jsonl").is_file() else []
        latest = {}
        for r in rows:
            k = (r["case_id"], r["repeat"])
            if k in latest and not (latest[k].get("result") or {}).get("error"):
                dup_records += 1
            latest[k] = r
        jl, je = [], 0
        for r in latest.values():
            res = r["result"]
            if res.get("error"):
                je += 1
            elif res.get("latency_s") is not None:
                jl.append(res["latency_s"])
            tokens_in += res.get("prompt_tokens") or 0
            tokens_out += res.get("completion_tokens") or 0
        lat += jl
        errors += je
        rep = json.loads((rd / "report.json").read_text(encoding="utf-8")) if (rd / "report.json").is_file() else {}
        meta = json.loads((rd / "meta.json").read_text(encoding="utf-8")) if (rd / "meta.json").is_file() else {}
        ev = q.events(j["id"])
        t_claim = next((e["ts"] for e in ev if e["event"] == "claimed"), None)
        t_sub = next((e["ts"] for e in ev if e["event"] == "submitted"), None)
        t_end = next((e["ts"] for e in reversed(ev) if e["event"] in ("finished", "failed")), None)
        per_job.append({"job": j["id"], "run_id": j["run_id"], "status": j["status"], "gates": j["gates"],
                        "attempts": j["attempts"], "worker": j["worker"], "cases": len(latest), "errors": je,
                        "queue_wait_s": round(t_claim - t_sub, 3) if t_claim and t_sub else None,
                        "duration_s": round(t_end - t_claim, 2) if t_end and t_claim else None,
                        "reclaimed": any(e["event"] == "reclaimed" for e in ev),
                        "report_cases": rep.get("cases"), "run_status": meta.get("status")})
        attempts_total += j["attempts"]
    done_cases = sum(p["cases"] for p in per_job)
    failover = None
    if killed:
        rec = [e["ts"] for j in js for e in q.events(j["id"]) if e["event"] == "reclaimed"
               and j["id"] in (killed.get("jobs") or [j["id"]])]
        failover = {"killed_pid": killed["pid"], "killed_at_progress": killed["progress"],
                    "jobs_on_killed_worker": len(killed.get("jobs") or []),
                    "jobs_reclaimed": len(rec),
                    "lease_expired_within_s": lease_seconds,
                    "seconds_until_first_reclaim": round(min(rec) - killed["at"], 2) if rec else None,
                    "lease_seconds": lease_seconds}
    # control-plane micro-benchmark: claim + heartbeat + complete round trips
    mq = JobQueue(db, lease_seconds=60)
    n_ops = 200
    for _ in range(n_ops):
        mq.submit("noop", "bench-micro", "bench")
    t = time.perf_counter()
    claimed = 0
    while True:
        c = mq.claim("micro")
        if not c or c["project"] != "bench-micro":
            if c:
                mq.release(c["id"], c["lease_token"], "micro")
            break
        mq.heartbeat(c["id"], c["lease_token"], 1, 1)
        mq.complete(c["id"], c["lease_token"], "micro", gates="PASSED")
        claimed += 1
    micro_s = time.perf_counter() - t
    cpu = sampler.cpu
    ncpu = sampler.ncpu
    busy_slots = min(jobs, workers * slots)       # slots that can have work at the same time
    theoretical = busy_slots * concurrency / (latency_ms / 1000) if latency_ms else None
    result = {
        "label": label, "started": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(t0)),
        "environment": environment(_db_desc(db)),
        "configuration": {"jobs": jobs, "cases_per_job": cases, "workers": workers, "slots_per_worker": slots,
                          "concurrency_per_job": concurrency, "agent_latency_ms": latency_ms,
                          "agent_error_rate": error_rate, "agent_servers": agents, "retries": retries,
                          "arrival": arrival, "arrival_gap_s": arrival_gap_s if arrival == "steady" else None,
                          "lease_seconds": lease_seconds, "kill_worker": kill_worker,
                          "price_usd_per_1m": {"input": price_in, "output": price_out}},
        "results": {
            "wall_seconds": round(wall, 2), "evaluations": done_cases,
            "throughput_per_s": round(done_cases / wall, 1) if wall else None,
            "theoretical_max_per_s": round(theoretical, 1) if theoretical else None,
            "efficiency": round(done_cases / wall / theoretical, 3) if theoretical and wall else None,
            "jobs_finished": sum(p["status"] == "finished" for p in per_job), "jobs_failed": sum(p["status"] == "failed" for p in per_job),
            "case_failure_rate_after_retries": round(errors / done_cases, 5) if done_cases else None,
            "agent_latency_s": {"p50": _pct(lat, 0.5), "p95": _pct(lat, 0.95), "p99": _pct(lat, 0.99),
                                "mean": round(statistics.fmean(lat), 4) if lat else None},
            "queue_wait_s": {"p50": _pct([p["queue_wait_s"] for p in per_job if p["queue_wait_s"] is not None], 0.5),
                             "max": max((p["queue_wait_s"] or 0) for p in per_job)},
            "job_duration_s": {"p50": _pct([p["duration_s"] for p in per_job if p["duration_s"]], 0.5),
                               "max": max((p["duration_s"] or 0) for p in per_job)},
            "worker_cpu_percent_of_one_core": {"mean": round(statistics.fmean(cpu), 1) if cpu else None,
                                               "peak": round(max(cpu), 1) if cpu else None},
            "worker_cpu_percent_of_machine": {"mean": round(statistics.fmean(cpu) / ncpu, 1) if cpu else None,
                                              "peak": round(max(cpu) / ncpu, 1) if cpu else None},
            "machine_cpu_percent": {"mean": round(statistics.fmean(sampler.sys_cpu), 1) if sampler.sys_cpu else None,
                                    "peak": round(max(sampler.sys_cpu), 1) if sampler.sys_cpu else None},
            "worker_rss_mb_total": {"mean": round(statistics.fmean(sampler.rss), 1) if sampler.rss else None,
                                    "peak": round(max(sampler.rss), 1) if sampler.rss else None},
            "tokens": {"input": tokens_in, "output": tokens_out,
                       "per_evaluation": round((tokens_in + tokens_out) / done_cases, 1) if done_cases else None},
            "cost_usd": {"total": round((tokens_in * price_in + tokens_out * price_out) / 1e6, 4),
                         "per_evaluation": round((tokens_in * price_in + tokens_out * price_out) / 1e6 / done_cases, 7)
                         if done_cases else None,
                         "per_1000_evaluations": round((tokens_in * price_in + tokens_out * price_out) / 1e3 / done_cases, 4)
                         if done_cases else None},
            "duplicate_successful_records": dup_records,
            "job_attempts_total": attempts_total,
            "failover": failover,
            "control_plane_ops": {"jobs": claimed, "seconds": round(micro_s, 3),
                                  "jobs_per_s": round(claimed / micro_s, 1) if micro_s else None,
                                  "note": "claim + heartbeat + complete, one client, same database"},
            "database_size_mb": round(Path(db.path).stat().st_size / 2**20, 2) if db.dialect == "sqlite" else None,
        },
        "jobs": per_job,
        "output_dir": str(work),
    }
    (work / "bench.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    (work / "bench.md").write_text(render_md(result), encoding="utf-8")
    db.close()
    log(f"bench: {done_cases} evaluations in {wall:.1f}s = {result['results']['throughput_per_s']}/s; "
        f"p95 {result['results']['agent_latency_s']['p95']}s; failures {result['results']['case_failure_rate_after_retries']}; "
        f"-> {work / 'bench.md'}")
    return result


def render_md(r: dict) -> str:
    e, c, x = r["environment"], r["configuration"], r["results"]
    lines = [f"# Benchmark {r['label'] or ''} ({r['started']})", "",
             "## Environment", "", *[f"- **{k}**: {v}" for k, v in e.items()], "",
             "## Configuration", "", *[f"- **{k}**: {v}" for k, v in c.items()], "",
             "## Results", "", "| Metric | Value |", "|---|---|"]
    for k, v in x.items():
        lines.append(f"| {k} | {json.dumps(v) if isinstance(v, (dict, list)) else v} |")
    lines += ["", "## Jobs", "", "| Job | Status | Attempts | Reclaimed | Cases | Errors | Queue wait s | Duration s |",
              "|---|---|---|---|---|---|---|---|"]
    for j in r["jobs"]:
        lines.append(f"| {j['run_id']} | {j['status']} | {j['attempts']} | {j['reclaimed']} | {j['cases']} | "
                     f"{j['errors']} | {j['queue_wait_s']} | {j['duration_s']} |")
    return "\n".join(lines) + "\n"


def main(a) -> int:
    run_bench(cases=a.cases, jobs=a.jobs, workers=a.workers, slots=a.slots, concurrency=a.concurrency,
              latency_ms=a.latency_ms, error_rate=a.error_rate, database=a.database, kill_worker=a.kill_worker,
              out=a.out, arrival=a.arrival, arrival_gap_s=a.gap, agents=a.agents or min(a.jobs, 8), lease_seconds=a.lease,
              label=a.label)
    return 0
