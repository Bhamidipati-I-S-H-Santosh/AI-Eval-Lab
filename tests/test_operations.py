"""Operating the platform: shared-storage reads across servers, metrics, structured
logs, rate limiting and lockout, API-key expiry and rotation, backup / verify /
restore, retention, project deletion and the legacy purge command."""
from __future__ import annotations

import json
import logging
import time
from pathlib import Path

import pytest
import yaml

pytest.importorskip("starlette")
from starlette.testclient import TestClient  # noqa: E402

from zenspector import audit, runner  # noqa: E402
from zenspector.control import ops  # noqa: E402
from zenspector.control.db import Database  # noqa: E402
from zenspector.errors import ConfigError, ConflictError  # noqa: E402
from zenspector.server.app import create_app  # noqa: E402
from zenspector.server.auth import Authenticator, new_api_key  # noqa: E402
from zenspector.server.observability import JsonFormatter, RateLimiter, request_id  # noqa: E402
from tests.test_control_plane import _fresh_pg_db, _pg_admin_url, _server_files  # noqa: E402

ADMIN = "admin-key-0123456789abc"
RUNNER = "runner-key-0123456789"


def _h(k):
    return {"x-api-key": k}


@pytest.fixture(autouse=True)
def _audit(tmp_path, monkeypatch):
    monkeypatch.setenv("ZENSPECTOR_AUDIT_LOG", str(tmp_path / "audit.jsonl"))
    yield
    audit.configure_db(None)


def _cfg(tmp_path, db_url=None, **extra):
    cfg = _server_files(tmp_path, db_url or f"sqlite:///{tmp_path / 'cp.db'}", n_cases=4)
    cfg["auth"] = {"mode": "api_key", "api_keys": {ADMIN: {"name": "root", "roles": ["admin"]},
                                                    RUNNER: {"name": "ci", "roles": ["runner"]}}}
    cfg.update(extra)
    return cfg


def _run(c, key=RUNNER, **body):
    r = c.post("/api/v1/runs", json={"config": "demo", **body}, headers=_h(key))
    assert r.status_code == 202, r.text
    jid = r.json()["job"]
    for _ in range(600):
        j = c.get(f"/api/v1/jobs/{jid}", headers=_h(ADMIN)).json()
        if j["status"] in ("finished", "failed", "cancelled"):
            assert j["status"] == "finished", j
            return r.json()["run_id"]
        time.sleep(0.05)
    raise AssertionError("job did not finish")


# ---------- 7. API-key expiry, hashed keys, policy ----------
def test_api_key_expiry_hashed_keys_and_policy(tmp_path):
    key, hashed = new_api_key()
    soon = time.strftime("%Y-%m-%d", time.gmtime(time.time() + 3 * 86400))
    later = time.strftime("%Y-%m-%d", time.gmtime(time.time() + 200 * 86400))
    cfg = _cfg(tmp_path)
    cfg["auth"] = {"mode": "api_key", "key_policy": {"max_days": 365, "warn_days": 14},
                   "api_keys": {ADMIN: {"name": "root", "roles": ["admin"], "expires": later},
                                hashed: {"name": "ci-hashed", "roles": ["runner"], "expires": soon},
                                "old-key-000000000000": {"name": "old", "roles": ["runner"], "expires": "2020-01-01"}}}
    with TestClient(create_app(cfg)) as c:
        r = c.get("/api/v1/runs", headers=_h(key))                     # only the hash is configured
        assert r.status_code == 200 and r.headers["x-api-key-expires"] == soon
        r = c.get("/api/v1/runs", headers=_h("old-key-000000000000"))
        assert r.status_code == 401 and "expired on 2020-01-01" in r.json()["error"]
        assert "x-api-key-expires" not in c.get("/api/v1/runs", headers=_h(ADMIN)).headers
        assert c.get("/readyz").json()["api_keys"]["expired_or_expiring"] == ["ci-hashed", "old"]
    rep = {k["name"]: k["status"] for k in Authenticator(cfg["auth"]).key_report()}
    assert rep == {"root": "valid", "ci-hashed": "expiring soon", "old": "expired"}
    with pytest.raises(ConfigError, match="no expiry"):
        Authenticator({"mode": "api_key", "key_policy": {"require_expiry": True},
                       "api_keys": {RUNNER: {"name": "ci", "roles": ["runner"]}}})
    with pytest.raises(ConfigError, match="max_days"):
        Authenticator({"mode": "api_key", "key_policy": {"max_days": 30},
                       "api_keys": {RUNNER: {"name": "ci", "roles": ["runner"], "expires": later}}})


def test_project_keys_follow_the_key_policy(tmp_path):
    cfg = _cfg(tmp_path)
    cfg["auth"]["key_policy"] = {"require_expiry": True, "max_days": 90}
    cfg["auth"]["api_keys"] = {ADMIN: {"name": "root", "roles": ["admin"],
                                       "expires": time.strftime("%Y-%m-%d", time.gmtime(time.time() + 30 * 86400))}}
    with TestClient(create_app(cfg)) as c:
        assert c.post("/api/v1/projects", json={"id": "hr"}, headers=_h(ADMIN)).status_code == 201
        no_exp = c.post("/api/v1/projects/hr/keys", json={"name": "ci", "role": "runner"}, headers=_h(ADMIN))
        assert no_exp.status_code == 400 and "requires an expiry" in no_exp.json()["error"]
        too_long = c.post("/api/v1/projects/hr/keys", json={"name": "ci", "role": "runner", "expires_days": 400},
                          headers=_h(ADMIN))
        assert too_long.status_code == 400
        ok = c.post("/api/v1/projects/hr/keys", json={"name": "ci", "role": "runner", "expires_days": 60},
                    headers=_h(ADMIN))
        assert ok.status_code == 201


# ---------- 4. rate limiting and lockout ----------
def test_rate_limit_per_caller_and_lockout_after_failed_sign_ins(tmp_path):
    cfg = _cfg(tmp_path, rate_limit={"requests_per_minute": 60, "burst": 3,
                                     "failed_auth": {"max": 3, "window_seconds": 60, "lockout_seconds": 30}})
    with TestClient(create_app(cfg)) as c:
        codes = [c.get("/api/v1/configs", headers=_h(RUNNER)).status_code for _ in range(4)]
        assert codes == [200, 200, 200, 429]
        r = c.get("/api/v1/configs", headers=_h(RUNNER))
        assert r.status_code == 429 and int(r.headers["retry-after"]) >= 1
        assert c.get("/api/v1/configs", headers=_h(ADMIN)).status_code == 200     # other callers unaffected
        for _ in range(3):
            assert c.get("/api/v1/runs", headers=_h("guess-0000000000000000")).status_code == 401
        locked = c.get("/api/v1/runs", headers=_h(ADMIN))                   # even a valid key, same address
        assert locked.status_code == 429 and "failed sign-in" in locked.json()["error"]
        assert c.get("/healthz").status_code == 200                         # probes are never locked out
        m = c.app.state.metrics.render()
        assert 'zenspector_http_rejected_total{reason="rate_limited"}' in m and "zenspector_auth_failures_total 3" in m


def test_token_bucket_refills():
    rl = RateLimiter({"requests_per_minute": 600, "burst": 2})
    assert [rl.allow("a")[0] for _ in range(3)] == [True, True, False]
    time.sleep(0.25)                                                        # 10 tokens per second
    assert rl.allow("a")[0]


# ---------- 3. metrics, request ids, structured logs ----------
def test_metrics_endpoint_request_ids_and_json_logs(tmp_path):
    cfg = _cfg(tmp_path, metrics={"token": "scrape-token-123"})
    with TestClient(create_app(cfg)) as c:
        _run(c)
        r = c.get("/api/v1/runs", headers={**_h(RUNNER), "x-request-id": "req-abc-123"})
        assert r.headers["x-request-id"] == "req-abc-123"
        assert c.get("/metrics").status_code == 401
        assert c.get("/metrics", headers={"authorization": "Bearer wrong"}).status_code == 401
        m = c.get("/metrics", headers={"authorization": "Bearer scrape-token-123"})
        assert m.status_code == 200 and m.headers["content-type"].startswith("text/plain")
        t = m.text
        for needle in ('zenspector_jobs{status="finished"} 1', 'zenspector_database_up{engine="sqlite"} 1',
                       'zenspector_http_requests_total{method="GET",route="list_runs",status="200"}',
                       "zenspector_http_request_duration_seconds_bucket", 'zenspector_workers{status="running"}',
                       "zenspector_queue_oldest_seconds 0", "# TYPE zenspector_jobs gauge"):
            assert needle in t, needle
        ev = c.get("/api/v1/audit", headers=_h(ADMIN)).json()["events"]
        sub = [e for e in ev if e["event"] == "api.run.submitted"]
        assert sub and len(sub[0]["request_id"]) == 32                      # joins audit trail to access logs
    rec = logging.LogRecord("zenspector.access", logging.INFO, __file__, 1, "request", (), None)
    rec.status, rec.route = 200, "list_runs"
    tok = request_id.set("rid-1")
    try:
        line = json.loads(JsonFormatter().format(rec))
    finally:
        request_id.reset(tok)
    assert line["request_id"] == "rid-1" and line["status"] == 200 and line["level"] == "info"


# ---------- 2. several servers, shared storage ----------
def test_second_server_reads_runs_from_shared_storage(tmp_path):
    if not _pg_admin_url():
        pytest.skip("needs PostgreSQL for shared result storage")
    storage = {"type": "postgres", "dsn": _fresh_pg_db()}
    shared_db = f"sqlite:///{tmp_path / 'shared-cp.db'}"
    a_dir, b_dir = tmp_path / "server-a", tmp_path / "server-b"
    a_dir.mkdir()
    b_dir.mkdir()
    cfg_a = _cfg(a_dir, shared_db, storage=storage, output_dir=str(a_dir / "work"))
    cfg_b = _cfg(b_dir, shared_db, storage=storage, output_dir=str(b_dir / "work"))
    cfg_b["configs_dir"] = cfg_a["configs_dir"]
    with TestClient(create_app(cfg_a)) as a:
        r1 = _run(a)
        time.sleep(1.1)
        r2 = _run(a)
    with TestClient(create_app(cfg_b, start_workers=False)) as b:           # never ran anything
        assert not (b_dir / "work" / r1).exists()
        d = b.get(f"/api/v1/runs/{r1}", headers=_h(RUNNER)).json()
        assert d["meta"]["status"] == "complete" and d["report"]["cases"] == 4
        assert d["meta"]["progress"] == {"done": 4, "planned": 4}
        cases = b.get(f"/api/v1/runs/{r1}/cases", headers=_h(RUNNER)).json()["cases"]
        assert len(cases) == 4 and cases[0]["answer"].startswith("You get 24 days")
        cmp = b.get(f"/api/v1/compare?a={r1}&b={r2}", headers=_h(RUNNER))
        assert cmp.status_code == 200, cmp.text
        assert {m["metric"]: m for m in cmp.json()["metrics"]}["answer_contains"]["n"] == 4
        assert "# Eval report" in b.get(f"/api/v1/runs/{r1}/artifacts/report.md", headers=_h(RUNNER)).text


# ---------- 5. backup, verify, restore ----------
def _populate(tmp_path):
    cfg = _cfg(tmp_path)
    with TestClient(create_app(cfg)) as c:
        c.post("/api/v1/projects", json={"id": "hr", "name": "HR"}, headers=_h(ADMIN))
        c.post("/api/v1/projects/default/datasets", json={"name": "dev", "split": "dev"}, headers=_h(RUNNER))
        c.put("/api/v1/projects/default/datasets/dev/versions",
              content=b'{"id": "q1", "input": "How many leave days?", "expected_contains": ["24 days"]}\n',
              headers=_h(RUNNER))
        rid = _run(c, dataset="dev@v1")
        c.post(f"/api/v1/runs/{rid}/reviews", json={"case_id": "q1", "repeat": 0, "metric": "answer_contains",
                                                    "human_value": 1}, headers=_h(ADMIN))
        app = c.app
    return cfg, app, rid


def test_backup_verify_and_restore_into_an_empty_system(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    cfg, app, rid = _populate(src)
    plat, storage = app.state.platform, app.state.storage
    bdir = ops.backup(plat.db, storage, tmp_path / "backups", log=lambda *a: None)
    assert ops.verify_backup(bdir) == (True, [])
    assert any(e["event"] == "backup.created" and e["backup"] == bdir.name for e in audit.recent(50))
    m = json.loads((bdir / "manifest.json").read_text())
    assert m["tables"]["runs"] == 1 and m["tables"]["reviews"] == 1 and m["results"]["objects"] >= 6
    # a damaged backup is detected and refused
    victim = next((bdir / "results" / "objects").rglob("report.json"))
    original = victim.read_bytes()
    victim.write_bytes(original + b" ")
    ok, problems = ops.verify_backup(bdir)
    assert not ok and any("modified" in p for p in problems)
    victim.write_bytes(original)
    # restore into a brand-new system
    dst = tmp_path / "dst"
    dst.mkdir()
    db2 = Database(f"sqlite:///{dst / 'cp.db'}")
    from zenspector.control import Platform
    from zenspector.storage.local import LocalStorage
    local2 = LocalStorage(root=str(dst / "runs"))
    Platform({"database": {"url": db2.url}}, local2.root, dst)            # creates the schema
    res = ops.restore(db2, local2, bdir, log=lambda *a: None)
    assert res["rows"]["runs"] == 1 and res["rows"]["dataset_versions"] == 1 and "chain intact" in res["audit"]
    assert local2.read_text(f"{rid}/report.json") == storage.read_text(f"{rid}/report.json")   # identical
    assert json.loads(local2.read_text(f"{rid}/report.json"))["cases"] == 1
    assert db2.one("SELECT COUNT(*) AS n FROM projects WHERE id = 'hr'")["n"] == 1
    with pytest.raises(ConflictError, match="already holds data"):
        ops.restore(db2, local2, bdir, log=lambda *a: None)
    assert ops.restore(db2, local2, bdir, force=True, log=lambda *a: None)["rows"]["runs"] == 1
    db2.close()


def test_sqlite_backup_restores_into_postgres(tmp_path):
    if not _pg_admin_url():
        pytest.skip("needs PostgreSQL")
    src = tmp_path / "src"
    src.mkdir()
    cfg, app, rid = _populate(src)
    bdir = ops.backup(app.state.platform.db, app.state.storage, tmp_path / "b", log=lambda *a: None)
    from zenspector.control import Platform
    from zenspector.storage.local import LocalStorage
    pg = _fresh_pg_db()
    local2 = LocalStorage(root=str(tmp_path / "pgruns"))
    plat2 = Platform({"database": {"url": pg}}, local2.root, tmp_path)
    res = ops.restore(plat2.db, local2, bdir, log=lambda *a: None)
    assert res["rows"]["runs"] == 1 and "chain intact" in res["audit"]
    assert plat2.reviews.agreement("default", min_n=1)["metrics"]["answer_contains"]["n"] == 1
    plat2.db.close()


# ---------- 5. retention and project deletion ----------
def test_retention_policy_and_dry_run(tmp_path):
    cfg, app, rid = _populate(tmp_path)
    plat, storage, local = app.state.platform, app.state.storage, app.state.local
    old = time.time() - 200 * 86400
    plat.db.execute("UPDATE runs SET created_at = %s", (old,))
    plat.db.execute("UPDATE jobs SET finished_at = %s", (old,))
    plat.register_run("blind-run-1", "default", "demo", "t", None, {"name": "b", "version": "v1", "split": "blind"})
    plat.db.execute("UPDATE runs SET created_at = %s WHERE run_id = 'blind-run-1'", (old,))
    dry = ops.apply_retention(plat, storage, local, {"runs_days": 90, "jobs_days": 30}, dry_run=True,
                              log=lambda *a: None)
    assert dry["runs"] == [rid] and dry["jobs"] == 1 and local.read_text(f"{rid}/report.json")
    keep = ops.apply_retention(plat, storage, local, {"runs_days": 90, "projects": {"default": None}},
                               dry_run=True, log=lambda *a: None)
    assert keep["runs"] == []                                               # per-project override: keep
    done = ops.apply_retention(plat, storage, local, {"runs_days": 90, "jobs_days": 30}, log=lambda *a: None)
    assert done["runs"] == [rid] and local.read_text(f"{rid}/report.json") is None
    assert plat.db.one("SELECT COUNT(*) AS n FROM reviews")["n"] == 0
    assert plat.run_record("blind-run-1") is not None                       # blind runs are kept
    assert plat.db.one("SELECT COUNT(*) AS n FROM jobs")["n"] == 0
    assert any(e["event"] == "retention.applied" for e in audit.recent(100))


def test_delete_project_through_the_api(tmp_path):
    cfg = _cfg(tmp_path)
    (Path(cfg["configs_dir"]) / "hr").mkdir()
    (Path(cfg["configs_dir"]) / "hr" / "demo.yaml").write_text((Path(cfg["configs_dir"]) / "demo.yaml").read_text())
    with TestClient(create_app(cfg)) as c:
        c.post("/api/v1/projects", json={"id": "hr", "name": "HR"}, headers=_h(ADMIN))
        c.post("/api/v1/projects/hr/datasets", json={"name": "dev", "split": "dev"}, headers=_h(ADMIN))
        rid = _run(c, key=ADMIN, project="hr")
        assert c.delete("/api/v1/projects/hr?confirm=hr", headers=_h(RUNNER)).status_code == 403
        assert c.delete("/api/v1/projects/hr?confirm=wrong", headers=_h(ADMIN)).status_code == 400
        assert c.delete("/api/v1/projects/default?confirm=default", headers=_h(ADMIN)).status_code == 400
        r = c.delete("/api/v1/projects/hr?confirm=hr", headers=_h(ADMIN))
        assert r.status_code == 200 and r.json()["runs"] == 1 and r.json()["objects"] > 0
        assert c.get("/api/v1/projects/hr", headers=_h(ADMIN)).status_code == 404
        assert c.get(f"/api/v1/runs/{rid}", headers=_h(ADMIN)).status_code == 404
        plat = c.app.state.platform
        for t in ("jobs", "runs", "dataset_meta"):
            assert plat.db.one(f"SELECT COUNT(*) AS n FROM {t} WHERE project = 'hr'")["n"] == 0
        assert any(e["event"] == "project.deleted" and e["project"] == "hr"
                   for e in c.get("/api/v1/audit", headers=_h(ADMIN)).json()["events"])


def test_legacy_purge_deletes_only_old_runs(tmp_path):
    root = tmp_path / "runs"
    for rid, days in (("old-20200101-000000", 400), ("new-run", 1)):
        d = root / rid
        d.mkdir(parents=True)
        created = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(time.time() - days * 86400))
        (d / "meta.json").write_text(json.dumps({"created_at": created}))
        (d / "report.json").write_text("{}")
    cfg = tmp_path / "c.yaml"
    cfg.write_text(yaml.safe_dump({"name": "x", "system": {"type": "python", "target": "tests.test_server:echo_agent"},
                                   "dataset": {"path": "x.jsonl"}, "storage": {"type": "local", "root": str(root)}}))
    assert runner.purge(str(cfg), 30, dry_run=True, log=lambda *a: None) == ["LocalStorage:old-20200101-000000"]
    assert (root / "old-20200101-000000").exists()
    assert runner.purge(str(cfg), 30, log=lambda *a: None) == ["LocalStorage:old-20200101-000000"]
    assert not (root / "old-20200101-000000" / "report.json").exists() and (root / "new-run" / "report.json").exists()


def test_review_verdicts_with_identical_timestamps(tmp_path, monkeypatch):
    from zenspector.control import reviews as rv_mod
    from zenspector.control.reviews import Reviews
    db = Database(f"sqlite:///{tmp_path / 'r.db'}")
    monkeypatch.setattr(rv_mod.time, "time", lambda: 1_000_000.0)        # every verdict in the same instant
    rv = Reviews(db)
    for v in (1.0, 0.0, 1.0, 0.0):
        rv.submit("default", "run1", "c0", 0, "correctness", v, "ann", judge_value=1)
    cur = rv.current("default", "run1")
    assert len(cur) == 1 and cur[0]["human_value"] == 0.0               # the last verdict wins
    assert len(rv.history("default", "run1")) == 4
    db.close()
