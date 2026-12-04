"""Enterprise control plane: durable distributed jobs, failover, graceful
shutdown, project access, dataset versioning / blind protection, human review
and the shared audit trail. Runs against SQLite always and against a real
PostgreSQL when one is available (ZENSPECTOR_TEST_PG_URL, or the embedded
`pgserver` package), never the developer's own server on localhost:5432."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

import pytest
import yaml

from zenspector import audit
from zenspector.control.access import Access
from zenspector.control.datasets import DatasetRegistry, fingerprints
from zenspector.control.db import Database, check_url
from zenspector.control.jobs import JobQueue, LeaseLost
from zenspector.control.reviews import Reviews
from zenspector.control.worker import WorkerPool
from zenspector.errors import AccessDeniedError, ConfigError, ConflictError
from zenspector.server.auth import Principal

ROOT = Path(__file__).resolve().parents[1]


# ---------- the agent used by real runs ----------
_CALLS_LOCK = threading.Lock()


def _calls(tmp_path) -> list[str]:
    out = []
    for f in tmp_path.glob("calls.txt.*"):
        out += f.read_text(encoding="utf-8").splitlines()
    return out


def slow_agent(q):
    delay = float(os.environ.get("ZENSPECTOR_TEST_AGENT_DELAY", "0"))
    calls = os.environ.get("ZENSPECTOR_TEST_CALLS")
    if calls:                      # one file per process: appends from several processes can interleave
        with _CALLS_LOCK, open(f"{calls}.{os.getpid()}", "a", encoding="utf-8") as f:
            f.write(q + "\n")
    if delay:
        time.sleep(delay)
    return {"answer": f"You get 24 days [leave_policy.md] for: {q}", "prompt_tokens": 5, "completion_tokens": 5}


# ---------- databases ----------
_PG = {}


def _pg_admin_url():
    if "url" in _PG:
        return _PG["url"]
    url = os.environ.get("ZENSPECTOR_TEST_PG_URL")
    if not url:
        try:
            import pgserver
            binp = Path(pgserver.__file__).parent / "pginstall" / "bin"
            os.environ["PATH"] = str(binp) + os.pathsep + os.environ.get("PATH", "")
            os.environ.setdefault("PSYCOPG_IMPL", "python" if os.name == "nt" else os.environ.get("PSYCOPG_IMPL", ""))
            if not os.environ["PSYCOPG_IMPL"]:
                del os.environ["PSYCOPG_IMPL"]
            import tempfile
            srv = pgserver.get_server(tempfile.mkdtemp(prefix="zenspector-pg-"), cleanup_mode="stop")
            _PG["srv"] = srv
            url = srv.get_uri()
        except Exception:
            url = None
    if url:
        try:
            import psycopg
            psycopg.connect(url, autocommit=True).close()
            check_url(url)
        except Exception:
            url = None
    _PG["url"] = url
    return url


def _fresh_pg_db():
    import psycopg
    admin = _pg_admin_url()
    name = "zenspector_t_" + uuid.uuid4().hex[:10]
    with psycopg.connect(admin, autocommit=True) as c:
        c.execute(f"CREATE DATABASE {name}")
    base, _, _ = admin.rpartition("/")
    return f"{base}/{name}"


@pytest.fixture(params=["sqlite", "postgres"])
def db_url(request, tmp_path):
    if request.param == "sqlite":
        return f"sqlite:///{tmp_path / 'cp.db'}"
    if not _pg_admin_url():
        pytest.skip("no PostgreSQL available (set ZENSPECTOR_TEST_PG_URL or pip install pgserver)")
    return _fresh_pg_db()


@pytest.fixture
def db(db_url):
    d = Database(db_url)
    yield d
    d.close()


def admin():
    return Principal("root", {"admin"}, "api_key")


def user(name, roles=(), groups=()):
    return Principal(name, set(roles), "oidc-session", groups=set(groups))


@pytest.fixture(autouse=True)
def _audit_to_tmp(tmp_path, monkeypatch):
    monkeypatch.setenv("ZENSPECTOR_AUDIT_LOG", str(tmp_path / "audit.jsonl"))
    yield
    audit.configure_db(None)


# ---------- 0. safety ----------
def test_refuses_developer_postgres_on_localhost_5432(monkeypatch):
    monkeypatch.delenv("ZENSPECTOR_ALLOW_LOCAL_5432", raising=False)
    for url in ("postgresql://u:p@localhost:5432/x", "postgresql://u@127.0.0.1/x", "postgres://localhost/db"):
        with pytest.raises(ConfigError, match="5432"):
            check_url(url)
    check_url("postgresql://u@localhost:5433/x")
    check_url("postgresql://u@db.internal:5432/x")
    monkeypatch.setenv("ZENSPECTOR_ALLOW_LOCAL_5432", "1")
    check_url("postgresql://u@localhost:5432/x")


# ---------- 1. job queue ----------
def test_claim_is_atomic_under_contention(db):
    q = JobQueue(db, lease_seconds=30)
    ids = {q.submit("run", "default", "t")["id"] for _ in range(40)}
    got, lock = [], threading.Lock()

    def grab(w):
        while True:
            j = q.claim(f"w{w}")
            if not j:
                return
            with lock:
                got.append(j["id"])
    ts = [threading.Thread(target=grab, args=(i,)) for i in range(8)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert sorted(got) == sorted(ids)                    # every job exactly once
    assert q.counts() == {"running": 40}


def test_lease_expiry_failover_and_fencing(db):
    q = JobQueue(db, lease_seconds=0.5, max_attempts=3)
    jid = q.submit("run", "default", "t")["id"]
    a = q.claim("worker-a")                              # worker A "crashes": no heartbeat
    assert q.claim("worker-b") is None                   # lease still valid
    time.sleep(0.6)
    b = q.claim("worker-b")
    assert b["id"] == jid and b["attempts"] == 2 and b["worker"] == "worker-b"
    with pytest.raises(LeaseLost):                       # A wakes up: fenced out
        q.heartbeat(jid, a["lease_token"])
    assert not q.complete(jid, a["lease_token"], "worker-a", run_id="x", gates="PASSED")
    assert q.complete(jid, b["lease_token"], "worker-b", run_id="x", gates="PASSED")
    ev = [e["event"] for e in q.events(jid)]
    assert ev == ["submitted", "claimed", "reclaimed", "finished"]


def test_job_abandoned_after_max_attempts(db):
    q = JobQueue(db, lease_seconds=0.2, max_attempts=2)
    jid = q.submit("run", "default", "t")["id"]
    q.claim("a")
    time.sleep(0.25)
    q.claim("b")
    time.sleep(0.25)
    assert q.claim("c") is None
    j = q.get(jid)
    assert j["status"] == "failed" and "abandoned" in j["error"]


def test_cancel_queued_and_running(db):
    q = JobQueue(db, lease_seconds=30)
    j1 = q.submit("run", "default", "t")["id"]
    assert q.cancel(j1, "me")["status"] == "cancelled"
    j2 = q.submit("run", "default", "t")["id"]
    c = q.claim("w")
    assert q.cancel(j2, "me")["status"] == "running"
    assert q.heartbeat(j2, c["lease_token"]) is True    # the worker is told to stop
    assert q.cancelled(j2, c["lease_token"], "w")
    assert q.get(j2)["status"] == "cancelled"


def test_worker_pool_graceful_shutdown_hands_job_back(db):
    q = JobQueue(db, lease_seconds=5)
    started, release = threading.Event(), threading.Event()
    seen = []

    def execute(job, stop, progress):
        seen.append(job["attempts"])
        started.set()
        for i in range(200):
            if stop.get("reason"):
                return {"run_id": job["run_id"], "complete": False}
            progress(i, 200)
            time.sleep(0.01)
            if release.is_set():
                break
        return {"run_id": job["run_id"], "gates": "PASSED", "complete": True}

    jid = q.submit("run", "default", "t", run_id="r1")["id"]
    pool = WorkerPool(q, execute, slots=1, poll_seconds=0.05).start()
    assert started.wait(5)
    res = pool.stop(drain_seconds=0)                     # SIGTERM with no drain time
    assert res["released"] == [jid]
    j = q.get(jid)
    assert j["status"] == "queued" and j["attempts"] == 0      # a shutdown is not a failed attempt
    release.set()
    pool2 = WorkerPool(q, execute, slots=1, poll_seconds=0.05).start()
    for _ in range(200):
        if q.get(jid)["status"] == "finished":
            break
        time.sleep(0.05)
    pool2.stop()
    assert q.get(jid)["status"] == "finished" and seen == [1, 1]
    assert [e["event"] for e in q.events(jid)][-2:] == ["claimed", "finished"]


# ---------- 1b. real runs across processes ----------
def _server_files(tmp_path, db_url, n_cases=12, lease=2.0):
    configs = tmp_path / "configs"
    configs.mkdir(exist_ok=True)
    (tmp_path / "cases.jsonl").write_text("".join(json.dumps({"id": f"c{i}", "input": f"leave question {i}?",
                                                              "expected_contains": ["24 days"]}) + "\n"
                                                  for i in range(n_cases)), encoding="utf-8")
    (configs / "demo.yaml").write_text(yaml.safe_dump({
        "name": "demo", "system": {"type": "python", "target": "tests.test_control_plane:slow_agent"},
        "dataset": {"path": str(tmp_path / "cases.jsonl")}, "run": {"concurrency": 2},
        "gates": {"answer_contains": ">=0.9"}}), encoding="utf-8")
    cfg = {"storage": {"type": "local", "root": str(tmp_path / "runs")}, "configs_dir": str(configs),
           "database": {"url": db_url}, "auth": {"mode": "none"},
           "workers": {"slots": 2, "lease_seconds": lease, "poll_seconds": 0.1, "drain_seconds": 0}}
    (tmp_path / "server.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")
    return cfg


def _worker(tmp_path, env):
    return subprocess.Popen([sys.executable, "-m", "zenspector", "worker", "--config", str(tmp_path / "server.yaml")],
                            cwd=str(ROOT), env=env, stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)


def _env(tmp_path, delay):
    env = {**os.environ, "ZENSPECTOR_TEST_AGENT_DELAY": str(delay), "ZENSPECTOR_TEST_CALLS": str(tmp_path / "calls.txt"),
           "ZENSPECTOR_AUDIT_LOG": str(tmp_path / "audit.jsonl"), "PYTHONUTF8": "1"}
    return env


def _wait_jobs(q, ids, timeout=90):
    end = time.time() + timeout
    while time.time() < end:
        js = [q.get(i) for i in ids]
        if all(j["status"] in ("finished", "failed", "cancelled") for j in js):
            return js
        time.sleep(0.2)
    raise AssertionError([q.get(i) for i in ids])


def test_several_worker_processes_share_the_queue(tmp_path, db_url):
    _server_files(tmp_path, db_url, n_cases=6)
    db = Database(db_url)
    q = JobQueue(db)
    ids = [q.submit("run", "default", "t", config="demo", run_id=f"demo-{i}")["id"] for i in range(6)]
    procs = [_worker(tmp_path, _env(tmp_path, 0.05)) for _ in range(3)]
    try:
        js = _wait_jobs(q, ids)
    finally:
        for p in procs:
            p.terminate()
        for p in procs:
            p.wait(30)
    assert all(j["status"] == "finished" and j["gates"] == "PASSED" for j in js), js
    assert all(j["attempts"] == 1 for j in js)                          # nobody ran a job twice
    assert len({j["worker"] for j in js}) >= 2                          # work was spread out
    assert len(_calls(tmp_path)) == 36                                  # 6 jobs x 6 cases, no duplicates
    for i in range(6):
        rows = (tmp_path / "runs" / f"demo-{i}" / "results.jsonl").read_text(encoding="utf-8").splitlines()
        assert len(rows) == 6
    db.close()


def test_killed_worker_job_is_resumed_without_losing_progress(tmp_path, db_url):
    _server_files(tmp_path, db_url, n_cases=16, lease=1.5)
    db = Database(db_url)
    q = JobQueue(db)
    jid = q.submit("run", "default", "t", config="demo", run_id="demo-crash")["id"]
    env = _env(tmp_path, 0.4)
    a = _worker(tmp_path, env)
    results = tmp_path / "runs" / "demo-crash" / "results.jsonl"
    end = time.time() + 60
    while time.time() < end:
        if results.is_file() and len(results.read_text(encoding="utf-8").splitlines()) >= 6:
            break
        time.sleep(0.1)
    a.kill()                                                            # hard crash, no cleanup
    a.wait(30)
    done_before = {json.loads(l)["case_id"] for l in results.read_text(encoding="utf-8").splitlines() if l.strip()}
    assert 6 <= len(done_before) < 16
    assert q.get(jid)["status"] == "running"                            # lease not yet expired
    b = _worker(tmp_path, {**env, "ZENSPECTOR_TEST_AGENT_DELAY": "0.01"})
    try:
        (j,) = _wait_jobs(q, [jid])
    finally:
        b.terminate()
        b.wait(30)
    assert j["status"] == "finished" and j["gates"] == "PASSED" and j["attempts"] == 2
    events = [e["event"] for e in q.events(jid)]
    assert events[:3] == ["submitted", "claimed", "reclaimed"]
    rows = [json.loads(l) for l in results.read_text(encoding="utf-8").splitlines() if l.strip()]
    per_case = {}
    for r in rows:
        per_case[r["case_id"]] = per_case.get(r["case_id"], 0) + 1
    assert set(per_case) == {f"c{i}" for i in range(16)}
    assert all(per_case[c] == 1 for c in done_before)                   # finished cases were not run again
    meta = json.loads((tmp_path / "runs" / "demo-crash" / "meta.json").read_text(encoding="utf-8"))
    assert meta["status"] == "complete"
    db.close()


# ---------- 3. projects and access ----------
def test_project_isolation_groups_keys_and_grants(db):
    acc = Access(db)
    acc.create_project("hr-bot", "HR bot", "", admin())
    acc.create_project("finance", "Finance", "", admin())
    acc.add_member("hr-bot", "group", "hr-eval-team", "runner", admin())
    acc.add_member("hr-bot", "user", "lead@corp", "owner", admin())
    jane = user("jane@corp", groups=["hr-eval-team"])
    assert acc.role_in(jane, "hr-bot") == "runner" and acc.role_in(jane, "finance") is None
    assert acc.readable(jane) == {"hr-bot"}
    with pytest.raises(AccessDeniedError) as e:
        acc.require(jane, "finance", "read")
    assert e.value.status == 404                                        # existence not revealed
    with pytest.raises(AccessDeniedError, match="lacks 'blind'"):
        acc.require(jane, "hr-bot", "blind")
    lead = user("LEAD@corp")
    with pytest.raises(AccessDeniedError, match="higher"):
        acc.add_member("hr-bot", "user", "x", "owner", jane)
    acc.add_member("hr-bot", "user", "rev@corp", "reviewer", lead)
    with pytest.raises(ValueError, match="at least one owner"):
        acc.remove_member("hr-bot", "user", "lead@corp", lead)
    k = acc.create_key("hr-bot", "ci", "runner", lead, expires_days=30)
    p = acc.lookup_key(k["key"])
    assert p.scope == {"hr-bot": "runner"} and acc.role_in(p, "finance") is None
    assert acc.revoke_key("hr-bot", k["id"]) and acc.lookup_key(k["key"]) is None
    assert acc.role_in(user("old", roles=["runner"]), "default") == "runner"     # global roles: default only
    assert acc.role_in(user("old", roles=["runner"]), "hr-bot") is None
    acc.add_member("finance", "user", "fin@corp", "owner", admin())
    acc.archive_project("finance", True)
    assert acc.can(user("fin@corp"), "finance", "read") and not acc.can(user("fin@corp"), "finance", "run")


# ---------- 4. datasets ----------
def _jsonl(*qs, prefix="q"):
    return "".join(json.dumps({"id": f"{prefix}{i}", "input": q, "expected_output": "24 days",
                               "expected_contains": ["24 days"]}) + "\n"
                   for i, q in enumerate(qs)).encode()


def test_dataset_versions_history_and_leakage(db):
    Access(db)
    reg = DatasetRegistry(db)
    owner = admin()
    reg.create("default", "hr-dev", "dev", owner)
    reg.create("default", "hr-blind", "blind", owner, max_runs_per_version=2)
    assert reg.meta("default", "hr-blind")["protected"] == 1
    v1 = reg.add_version("default", "hr-dev", _jsonl("How many leave days?", "Who approves travel?"), owner)
    assert v1["version"] == "v1" and v1["cases"] == 2
    assert reg.add_version("default", "hr-dev", _jsonl("How many leave days?", "Who approves travel?"),
                           owner)["unchanged"]
    v2 = reg.add_version("default", "hr-dev", _jsonl("How many leave days?", "When is payday?"), owner, note="fix")
    assert v2["version"] == "v2" and v2["parent"] == "v1"
    assert reg.diff("default", "hr-dev", "v1", "v2") == {"from": "v1", "to": "v2", "added": [], "removed": [],
                                                         "changed": ["q1"]}
    with pytest.raises(AccessDeniedError):                              # protected: maintainers only
        reg.add_version("default", "hr-blind", _jsonl("Brand new blind question?"), user("x"))
    reg.add_version("default", "hr-blind", _jsonl("Brand new blind question?", prefix="b"), owner,
                    can_write_protected=True)
    # the same question, differently cased and punctuated, in the dev set: rejected, counts only
    with pytest.raises(ConflictError) as e:
        reg.add_version("default", "hr-dev", _jsonl("brand NEW blind question", "How many leave days?"), owner)
    assert e.value.detail["clashes"] == [{"dataset": "hr-blind", "split": "blind", "overlapping_questions": 1}]
    assert "brand" not in str(e.value).lower()
    with pytest.raises(ValueError, match="cannot be moved"):
        reg.set_policy("default", "hr-blind", owner, split="dev")
    hist = [h["event"] for h in reg.history("default", "hr-dev")]
    assert hist == ["created", "version-added", "version-added"]
    assert fingerprints([{"input": "Hello, World!"}]) == fingerprints([{"input": "hello world"}])


# ---------- 2. reviews ----------
def test_agreement_statistics(db):
    rv = Reviews(db)
    # 10 items: judge and human agree on 8 (5 pass, 3 fail), judge passes 2 the human fails
    pairs = [(1, 1)] * 5 + [(0, 0)] * 3 + [(1, 0)] * 2
    for i, (j, h) in enumerate(pairs):
        rv.submit("default", "run1", f"c{i}", 0, "correctness", h, "ann", judge_value=j)
    rv.submit("default", "run1", "c0", 0, "correctness", 0.0, "ann", judge_value=1)     # changed mind
    rv.submit("default", "run1", "c0", 0, "correctness", 1.0, "ann", judge_value=1)     # and back
    rv.submit("default", "run1", "c1", 0, "correctness", 0.0, "bob", judge_value=1)     # second reviewer
    a = rv.agreement("default", min_n=5)["metrics"]["correctness"]
    # items: ann's 10 latest + bob's 1 = 11 pairs; agree = 8, judge_pass_human_fail = 3
    assert a["n"] == 11 and a["judge_pass_human_fail"] == 3 and a["judge_fail_human_pass"] == 0
    po, pj, ph = 8 / 11, 8 / 11, 5 / 11          # judge passes 8 of 11, humans pass 5 of 11
    pe = pj * ph + (1 - pj) * (1 - ph)
    assert a["agreement"] == round(po, 4) and a["kappa"] == round((po - pe) / (1 - pe), 4)
    assert a["bias"] > 0 and a["source"] == "judge" and a["reliability"] == "unreliable"
    assert a["inter_reviewer"] == {"items": 1, "pairwise_agreement": 0.0}
    assert len(rv.history("default", "run1", "c0")) == 3                # history kept
    assert len([r for r in rv.current("default", "run1") if r["case_id"] == "c0"]) == 1


# ---------- audit ----------
def test_audit_chain_in_database_is_shared_and_tamper_evident(db):
    audit.configure_db(db)
    ts = [threading.Thread(target=lambda i=i: [audit.emit("t.event", n=i, k=k) for k in range(10)]) for i in range(6)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    ok, msg = audit.verify()
    assert ok and msg.startswith("60 event"), msg
    db.execute("UPDATE audit_events SET fields = %s WHERE seq = 7", ('{"n": 99, "k": 0}',))
    ok, msg = audit.verify()
    assert not ok and "event 7" in msg


# ---------- end to end through the API ----------
pytest.importorskip("starlette")
from starlette.testclient import TestClient  # noqa: E402

from zenspector.server.app import create_app  # noqa: E402

KEYS = {"admin-key-0123456789abc": {"name": "root", "roles": ["admin"]},
        "runner-key-0123456789": {"name": "ci", "roles": ["runner"]}}


def _h(key):
    return {"x-api-key": key}


@pytest.fixture
def api(tmp_path, db_url):
    cfg = _server_files(tmp_path, db_url, n_cases=4)
    (tmp_path / "configs" / "hr-bot").mkdir()
    (tmp_path / "configs" / "hr-bot" / "hr.yaml").write_text((tmp_path / "configs" / "demo.yaml").read_text(),
                                                             encoding="utf-8")
    cfg["auth"] = {"mode": "api_key", "api_keys": KEYS}
    app = create_app(cfg)
    with TestClient(app) as c:
        yield c, app
    audit.configure_db(None)


def test_run_cancelled_while_queued_is_listed_as_cancelled(tmp_path, db_url):
    cfg = _server_files(tmp_path, db_url, n_cases=2)
    with TestClient(create_app(cfg, start_workers=False)) as c:    # no worker: the job stays queued
        first = c.post("/api/v1/runs", json={"config": "demo"}).json()
        second = c.post("/api/v1/runs", json={"config": "demo"}).json()   # "-2" suffix if in the same second
        assert c.post(f"/api/v1/jobs/{second['job']}/cancel").json()["status"] == "cancelled"
        runs = {r["run_id"]: r for r in c.get("/api/v1/runs").json()["runs"]}
        assert runs[second["run_id"]]["status"] == "cancelled"
        assert runs[first["run_id"]]["status"] == "queued"
        assert runs[first["run_id"]]["name"] == runs[second["run_id"]]["name"] == "demo"   # not "demo-<date>[-2]"
    audit.configure_db(None)


def _wait(c, job, key, timeout=60):
    end = time.time() + timeout
    while time.time() < end:
        j = c.get(f"/api/v1/jobs/{job}", headers=_h(key)).json()
        if j.get("status") in ("finished", "failed", "cancelled"):
            return j
        time.sleep(0.1)
    raise AssertionError(j)


def test_api_projects_blind_datasets_reviews_end_to_end(api):
    c, app = api
    A = "admin-key-0123456789abc"
    assert c.post("/api/v1/projects", json={"id": "hr-bot", "name": "HR"}, headers=_h("runner-key-0123456789")).status_code == 403
    assert c.post("/api/v1/projects", json={"id": "hr-bot", "name": "HR"}, headers=_h(A)).status_code == 201
    # project keys for a maintainer, a runner and a reviewer
    keys = {r: c.post("/api/v1/projects/hr-bot/keys", json={"name": r, "role": r}, headers=_h(A)).json()["key"]
            for r in ("maintainer", "runner", "reviewer")}
    M, R, V = keys["maintainer"], keys["runner"], keys["reviewer"]
    assert c.get("/api/v1/runs?project=default", headers=_h(R)).status_code == 404      # not their project
    assert c.get("/api/v1/projects", headers=_h(R)).json()["projects"][0]["id"] == "hr-bot"
    assert c.get("/api/v1/configs?project=hr-bot", headers=_h(R)).json()["configs"] == ["hr"]
    # datasets: runner cannot create a blind set; maintainer can
    assert c.post("/api/v1/projects/hr-bot/datasets", json={"name": "golden", "split": "blind"},
                  headers=_h(R)).status_code == 403
    assert c.post("/api/v1/projects/hr-bot/datasets", json={"name": "golden", "split": "blind",
                                                            "max_runs_per_version": 2}, headers=_h(M)).status_code == 201
    assert c.post("/api/v1/projects/hr-bot/datasets", json={"name": "dev", "split": "dev"},
                  headers=_h(R)).status_code == 201
    blind = _jsonl("What is the notice period?", "How much leave do interns get?", prefix="g")
    assert c.put("/api/v1/projects/hr-bot/datasets/golden/versions", content=blind, headers=_h(R)).status_code == 403
    assert c.put("/api/v1/projects/hr-bot/datasets/golden/versions", content=blind, headers=_h(M)).status_code == 201
    leak = c.put("/api/v1/projects/hr-bot/datasets/dev/versions",
                 content=_jsonl("what is the notice period"), headers=_h(R))
    assert leak.status_code == 409 and leak.json()["clashes"][0]["overlapping_questions"] == 1
    assert c.get("/api/v1/projects/hr-bot/datasets/golden/versions/v1", headers=_h(R)).status_code == 403
    assert c.get("/api/v1/projects/hr-bot/datasets/golden/versions/latest", headers=_h(M)).text == blind.decode()
    # a run on the blind set: runner sees aggregates only
    r = c.post("/api/v1/runs", json={"project": "hr-bot", "config": "hr", "dataset": "golden@v1"}, headers=_h(R))
    assert r.status_code == 202, r.text
    rid = r.json()["run_id"]
    j = _wait(c, r.json()["job"], R)
    assert j["status"] == "finished" and j["gates"] == "PASSED"
    d = c.get(f"/api/v1/runs/{rid}", headers=_h(R)).json()
    assert d["meta"]["restricted"] and d["meta"]["dataset_ref"] == {"name": "golden", "version": "v1", "split": "blind"}
    assert d["meta"]["dataset"]["version"] == "v1" and d["report"]["cases"] == 2
    assert c.get(f"/api/v1/runs/{rid}/cases", headers=_h(R)).status_code == 403
    assert c.get(f"/api/v1/runs/{rid}/artifacts/report.md", headers=_h(R)).status_code == 403
    assert len(c.get(f"/api/v1/runs/{rid}/cases", headers=_h(M)).json()["cases"]) == 2
    c.post("/api/v1/runs", json={"project": "hr-bot", "config": "hr", "dataset": "golden@v1"}, headers=_h(R))
    third = c.post("/api/v1/runs", json={"project": "hr-bot", "config": "hr", "dataset": "golden@v1"}, headers=_h(R))
    assert third.status_code == 409 and third.json()["limit"] == 2                    # anti-tuning limit
    # reviews on a dev run
    c.put("/api/v1/projects/hr-bot/datasets/dev/versions", content=_jsonl("Who approves travel?", "When is payday?"),
          headers=_h(R))
    r = c.post("/api/v1/runs", json={"project": "hr-bot", "config": "hr", "dataset": {"name": "dev"}}, headers=_h(R))
    rid2 = r.json()["run_id"]
    _wait(c, r.json()["job"], R)
    item = {"case_id": "q0", "repeat": 0, "metric": "answer_contains", "human_value": 0, "comment": "wrong policy"}
    assert c.post(f"/api/v1/runs/{rid2}/reviews", json=item, headers=_h(V)).status_code == 201
    assert c.post(f"/api/v1/runs/{rid2}/reviews", json={**item, "human_value": 7}, headers=_h(V)).status_code == 400
    ag = c.get("/api/v1/projects/hr-bot/agreement?min_n=1", headers=_h(V)).json()["metrics"]["answer_contains"]
    assert ag["n"] == 1 and ag["judge_pass_human_fail"] == 1 and ag["source"] == "rule"
    cases = c.get(f"/api/v1/runs/{rid2}/cases", headers=_h(V)).json()["cases"]
    assert [x["reviews"][0]["comment"] for x in cases if x["case_id"] == "q0"] == ["wrong policy"]
    exp = c.get("/api/v1/projects/hr-bot/reviews/export", headers=_h(V)).text.splitlines()
    assert json.loads(exp[0])["input"] == "Who approves travel?"
    # jobs and audit
    assert {x["project"] for x in c.get("/api/v1/jobs", headers=_h(R)).json()["jobs"]} == {"hr-bot"}
    ev = c.get("/api/v1/audit", headers=_h(A)).json()
    assert ev["chain_ok"]
    names = {e["event"] for e in ev["events"]}
    assert {"project.created", "project.key.created", "dataset.version.added", "dataset.blind.read",
            "dataset.blind.viewed", "review.submitted", "api.run.submitted"} <= names
    w = c.get("/api/v1/workers", headers=_h(A)).json()
    assert w["workers"] and w["queue"].get("finished", 0) >= 3
    assert c.get("/readyz").json()["database"]["ok"]
