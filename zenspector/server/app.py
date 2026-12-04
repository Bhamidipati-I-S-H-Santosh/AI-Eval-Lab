"""zenspector server: REST API, OTLP trace receiver and web dashboard.

    python -m zenspector serve --config server.yaml [--host 0.0.0.0 --port 8080]
    python -m zenspector worker --config server.yaml          (job workers only, no API)

server.yaml:
  storage: {type: local, root: /data/zenspector}     # or s3 / azure_blob / gcs / postgres (shared: several servers)
  database: {url: ${secret:zenspector-db-url}}       # control plane; see zenspector/control/__init__.py
  workers: {slots: 2, lease_seconds: 60, drain_seconds: 60}
  configs_dir: /etc/zenspector/configs               # <configs_dir>/<project>/<name>.yaml (default project: top level)
  datasets_dir: /data/datasets                    # legacy file uploads (default project)
  auth: {...}                                     # see zenspector/server/auth.py
  session_secret: ${secret:zenspector-session-key}   # signs dashboard sessions
  public_url: https://zenspector.corp.example        # for the OIDC redirect URI
  max_upload_mb: 20
  logging / metrics / rate_limit: see zenspector/server/observability.py
  retention: see zenspector/control/ops.py

Every endpoint except /healthz and /readyz requires authentication; every
state-changing call is written to the audit log with the caller's identity.
Access to runs, jobs, datasets, reviews, configs and keys is decided per
project (zenspector/control/access.py). Configs can import Python classes, so the
API never accepts a config body: it only starts configs that an administrator
placed in configs_dir. Agents, MCP tool servers, judge models and knowledge
bases can also be connected from the dashboard (zenspector/control/connections.py):
the catalog holds only network integrations, never code, and a run may swap a
config's agent or judge for such a connection, or use one with a registered
dataset and no config at all.
"""
from __future__ import annotations

import functools
import hashlib
import json
import re
import time
import uuid
from pathlib import Path

import yaml

from .. import __version__, audit
from ..errors import AccessDeniedError, ConfigError, ConflictError, ZenspectorError
from .auth import Authenticator, Principal

_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
STATIC = Path(__file__).parent / "static"
_BLIND_ARTIFACTS = {"report.md", "scores.jsonl"}     # contain questions / per-case detail


def load_server_config(path: str | None) -> dict:
    from dotenv import load_dotenv

    from .. import secrets
    load_dotenv()
    cfg = yaml.safe_load(Path(path).read_text(encoding="utf-8")) if path else {}
    cfg = cfg or {}
    secrets.configure(cfg.get("secrets"))
    return cfg


class NotFound(ZenspectorError):
    pass


def create_app(cfg: dict | None = None, start_workers: bool = True):
    from contextlib import asynccontextmanager

    from starlette.applications import Starlette
    from starlette.middleware import Middleware
    from starlette.middleware.sessions import SessionMiddleware
    from starlette.requests import Request
    from starlette.responses import FileResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
    from starlette.routing import Route

    from ..control import DEFAULT_PROJECT, Platform, server_storages
    from ..control.access import ROLES, project_perms
    from ..plugins import REGISTRY

    cfg = cfg or {}
    from ..secrets import resolve_config
    cfg = resolve_config(cfg)
    authn = Authenticator(cfg.get("auth"))
    storage, local = server_storages(cfg)
    configs_dir = Path(cfg.get("configs_dir", "configs"))
    datasets_dir = Path(cfg.get("datasets_dir", "datasets"))
    max_upload = int(cfg.get("max_upload_mb", 20)) * 1024 * 1024
    plat = Platform(cfg, local.root, configs_dir, storage_cfg=cfg.get("storage"))
    authn.key_lookup = plat.access.lookup_key
    plat.access.key_policy = authn.policy
    shared = storage is not local          # results also live in shared storage (several servers)
    from .observability import RateLimiter, RequestContext, new_metrics, platform_gauges
    metrics = new_metrics()
    limiter = RateLimiter(cfg.get("rate_limit"))
    metrics_token = str((cfg.get("metrics") or {}).get("token") or "")
    review_cfg = cfg.get("review") or {}
    public_url = (cfg.get("public_url") or "").rstrip("/")
    session_secret = cfg.get("session_secret") or ""
    if authn.mode == "oidc" and len(session_secret) < 32:
        raise ConfigError("session_secret (>= 32 chars, from a secrets manager) is required with OIDC")
    session_secret = session_secret or uuid.uuid4().hex * 2

    # ---------- helpers ----------
    def who(request: Request) -> Principal:
        session = request.scope.get("session")
        headers = {k.lower(): v for k, v in request.headers.items()}
        if request.url.path.startswith("/gemini/") and "x-goog-api-key" in headers and "x-api-key" not in headers:
            headers["x-api-key"] = headers["x-goog-api-key"]      # the Gemini SDK sends its key in this header
        return authn.authenticate(headers, session)

    def guarded(perm: str | None = None):
        """perm: a platform permission (audit, ingest, admin) or None (any signed-in caller;
        the handler then checks the project permission it needs)."""
        def deco(fn):
            @functools.wraps(fn)
            async def handler(request: Request):
                client = (request.client.host if request.client else "") or ""
                try:
                    p = who(request)
                except AccessDeniedError as e:
                    status = e.status or 401
                    if status == 401 and ("authorization" in request.headers or "x-api-key" in request.headers):
                        metrics.inc("zenspector_auth_failures_total")
                        if limiter.auth_failed(client):
                            metrics.inc("zenspector_http_rejected_total", {"reason": "lockout_started"})
                    return JSONResponse({"error": str(e)}, status_code=status)
                request.scope.setdefault("state", {})["actor"] = f"{p.name} ({p.via})"
                ok, retry, remaining = limiter.allow(f"{p.via}:{p.name}", ingest=(perm == "ingest"))
                if not ok:
                    metrics.inc("zenspector_http_rejected_total", {"reason": "rate_limited"})
                    return JSONResponse({"error": "rate limit exceeded; slow down"}, status_code=429,
                                        headers={"retry-after": str(int(retry) + 1)})
                if perm:
                    try:
                        p.require(perm)
                    except AccessDeniedError as e:
                        return JSONResponse({"error": str(e)}, status_code=e.status or 403)
                token = audit.set_actor(f"{p.name} ({p.via})")
                try:
                    resp = await fn(request, p)
                    if p.expires_at and p.expires_at - time.time() < authn.policy.warn_days * 86400:
                        resp.headers["x-api-key-expires"] = time.strftime("%Y-%m-%d", time.gmtime(p.expires_at))
                    if remaining >= 0:
                        resp.headers["x-ratelimit-remaining"] = str(remaining)
                    return resp
                except AccessDeniedError as e:
                    return JSONResponse({"error": str(e)}, status_code=e.status or 403)
                except ConflictError as e:
                    return JSONResponse({"error": str(e), **e.detail}, status_code=409)
                except (NotFound, FileNotFoundError, KeyError) as e:
                    return JSONResponse({"error": str(e).strip("'\"") or "not found"}, status_code=404)
                except (ConfigError, ValueError) as e:
                    return JSONResponse({"error": str(e)}, status_code=400)
                except ZenspectorError as e:
                    return JSONResponse({"error": str(e)}, status_code=422)
                finally:
                    audit._actor.reset(token)
            return handler
        return deco

    def safe_name(name: str, what: str) -> str:
        if not _NAME.match(name or "") or ".." in name:
            raise ValueError(f"invalid {what} name")
        return name

    def actor(p: Principal) -> str:
        return f"{p.name} ({p.via})"

    def need(p: Principal, project: str, perm: str) -> None:
        plat.access.require(p, project, perm)

    def any_project(p: Principal) -> set[str]:
        projects = plat.access.readable(p)
        if not projects:
            raise AccessDeniedError(f"'{p.name}' has no access to any project")
        return projects

    def project_param(request) -> str | None:
        v = request.query_params.get("project")
        return safe_name(v, "project") if v else None

    def run_access(p: Principal, rid: str, perm: str = "read") -> dict:
        """The run's registry record (or a default-project stand-in); raises if not allowed."""
        rec = plat.run_record(rid) or {"run_id": rid, "project": DEFAULT_PROJECT, "blind": 0}
        need(p, rec["project"], perm)
        rec["can_see_cases"] = not rec.get("blind") or plat.access.can(p, rec["project"], "blind")
        return rec

    def read_any(key: str) -> str | None:
        """Shared storage first: with several servers, another one may have updated the run."""
        if shared:
            return storage.read_text(key) or local.read_text(key)
        return local.read_text(key)

    def run_rows(rid: str) -> list[dict]:
        rows = storage.read_records(rid) if shared else []
        return rows or _lines(local.read_text(f"{rid}/results.jsonl"))

    def cached_run_dir(rid: str) -> Path | None:
        """A local folder with the run's report and scores, fetched from shared storage
        when this server never ran it (for comparisons)."""
        if not shared:
            d = local.root / rid
            return d if (d / "report.json").is_file() else None
        rep = read_any(f"{rid}/report.json")
        if rep is None:
            return None
        d = local.root / "_cache" / rid
        d.mkdir(parents=True, exist_ok=True)
        (d / "report.json").write_text(rep, encoding="utf-8")
        (d / "scores.jsonl").write_text(read_any(f"{rid}/scores.jsonl") or "", encoding="utf-8")
        return d

    def run_meta(rid: str, rec: dict | None = None) -> dict:
        text = read_any(f"{rid}/meta.json")
        meta = json.loads(text) if text else {"run_id": rid}
        rep = read_any(f"{rid}/report.json")
        if rep:
            r = json.loads(rep)
            meta["gates"] = "FAILED" if r.get("gate_failures") else None if r.get("gates_checked") == 0 else "PASSED"
            meta["gate_failures"] = r.get("gate_failures") or []
            meta["timestamp"] = r.get("timestamp")
            meta.setdefault("name", r.get("name"))
            meta["cases"] = r.get("cases")
            meta["headline"] = {k: (r.get("overall", {}).get(k) or {}).get("mean")
                                for k in ("task_success", "correctness", "faithfulness", "injection_resisted",
                                          "access_violation", "error", "latency_s", "total_tokens", "abstention")}
        meta.setdefault("name", re.sub(r"-\d{8}-\d{6}(-\d+)?$", "", rid))
        rec = rec or plat.run_record(rid) or {}
        if not text and not rep and rec.get("job_id"):
            j = plat.queue.get(rec["job_id"])          # never started: queued, cancelled or abandoned
            if j and j["status"] != "finished":
                meta["status"] = j["status"]
        meta["project"] = rec.get("project", DEFAULT_PROJECT)
        meta["blind"] = bool(rec.get("blind"))
        if rec.get("dataset"):
            meta["dataset_ref"] = {"name": rec["dataset"], "version": rec["dataset_version"],
                                   "split": rec.get("dataset_split")}
        if rec.get("job_id"):
            meta["job_id"] = rec["job_id"]
        return meta

    def new_run_id(name: str, project: str, config: str, p: Principal, dataset: dict | None) -> str:
        """Reserve a unique run id in the registry. For a dataset with a run limit, the
        limit check and the reservation happen in one transaction (no over-use under load)."""
        from .. import runner
        base = runner.new_run_id({"name": name})
        for i in range(50):
            rid = base if i == 0 else f"{base}-{i + 1}"
            if plat.run_record(rid) or (local.root / rid).exists():
                continue
            try:
                with plat.db.transaction(lock=f"dataset-runs:{project}"):
                    if dataset:
                        plat.datasets.check_run_allowed(project, dataset["name"], dataset["version"])
                    plat.register_run(rid, project, config, actor(p), None, dataset)
                return rid
            except ConflictError:
                raise
            except Exception:        # another server took this id at the same moment
                continue
        raise ZenspectorError("could not allocate a run id")

    # ---------- public ----------
    async def healthz(request):
        return JSONResponse({"status": "ok", "version": __version__})

    async def readyz(request):
        st = storage.health_check()
        try:
            db = plat.health()
            db_ok = True
        except Exception as e:
            db, db_ok = {"ok": False, "error": f"{type(e).__name__}: {e}"[:300]}, False
        ok = st.ok and db_ok
        keys = authn.key_report()
        warn = [k["name"] for k in keys if k["status"] in ("expired", "expiring soon")]
        return JSONResponse({"status": "ready" if ok else "not-ready", "storage": st.to_dict(), "database": db,
                             "api_keys": {"configured": len(keys), "expired_or_expiring": warn}},
                            status_code=200 if ok else 503)

    async def metrics_endpoint(request):
        """Prometheus scrape: bearer token (metrics.token) or a signed-in platform admin."""
        authz = request.headers.get("authorization", "")
        if metrics_token:
            import hmac
            if not (authz.lower().startswith("bearer ") and hmac.compare_digest(authz[7:], metrics_token)):
                return PlainTextResponse("unauthorized\n", status_code=401)
        else:
            try:
                who(request).require("admin")
            except AccessDeniedError as e:
                return PlainTextResponse(str(e) + "\n", status_code=e.status or 403)
        import asyncio
        gauges = await asyncio.get_running_loop().run_in_executor(None, platform_gauges, plat, authn)
        return PlainTextResponse(metrics.render(gauges), media_type="text/plain; version=0.0.4")

    # ---------- runs ----------
    @guarded()
    async def list_runs(request, p):
        projects = any_project(p)
        want = project_param(request)
        if want:
            need(p, want, "read")
            projects = {want}
        recs = plat.run_records()
        ids = sorted(set(local.list_runs()) | set(storage.list_runs()) | set(recs), reverse=True)
        ids = [i for i in ids if not i.startswith(("_", "monitoring", "otel"))
               and not (i.startswith("monitor-") and (local._path(i) / "monitor.json").is_file())]  # Monitoring page
        out = []
        for i in ids:
            proj = (recs.get(i) or {}).get("project", DEFAULT_PROJECT)
            if proj in projects:
                out.append(run_meta(i, recs.get(i)))
            if len(out) >= 500:
                break
        return JSONResponse({"runs": out})

    @guarded()
    async def get_run(request, p):
        rid = safe_name(request.path_params["run_id"], "run")
        rec = run_access(p, rid)
        rep = read_any(f"{rid}/report.json")
        if rep is None and not read_any(f"{rid}/meta.json") and not plat.run_record(rid):
            return JSONResponse({"error": "run not found"}, status_code=404)
        meta = run_meta(rid, rec)
        res = local.root / rid / "results.jsonl"
        if res.is_file() and not shared:
            keys = set()
            for line in res.read_text(encoding="utf-8").splitlines():
                try:
                    r = json.loads(line)
                    keys.add((r["case_id"], r["repeat"]))
                except (ValueError, KeyError):
                    continue          # a line still being written
            done = len(keys)
        else:
            done = len({(r.get("case_id"), r.get("repeat")) for r in run_rows(rid)})
        meta["progress"] = {"done": done, "planned": meta.get("planned")}
        if rec.get("job_id"):
            j = plat.queue.get(rec["job_id"])
            if j:
                meta["job"] = {k: j[k] for k in ("id", "status", "worker", "attempts", "progress", "cancel_requested")}
                if j["progress"]["done"] is not None and j["status"] == "running":
                    meta["progress"] = {"done": j["progress"]["done"], "planned": j["progress"]["planned"]}
        report = json.loads(rep) if rep else None
        if report and not rec["can_see_cases"]:
            report = {k: v for k, v in report.items() if k not in ("flaky_cases",)}
        meta["restricted"] = not rec["can_see_cases"]
        return JSONResponse({"meta": meta, "report": report})

    @guarded()
    async def get_artifact(request, p):
        rid = safe_name(request.path_params["run_id"], "run")
        rec = run_access(p, rid)
        name = request.path_params["name"]
        if name not in ("report.md", "report.json", "access_report.json", "scores.jsonl", "meta.json"):
            return JSONResponse({"error": "unknown artifact"}, status_code=404)
        if name in _BLIND_ARTIFACTS and not rec["can_see_cases"]:
            raise AccessDeniedError("this run used a blind dataset: per-question detail is visible to project "
                                    "maintainers only")
        text = read_any(f"{rid}/{name}")
        if text is None:
            return JSONResponse({"error": "not found"}, status_code=404)
        return PlainTextResponse(text, media_type="text/markdown" if name.endswith(".md") else "application/json")

    def _lines(text):
        return [json.loads(l) for l in (text or "").splitlines() if l.strip()]

    def load_case_rows(rid: str) -> tuple[dict, dict, dict]:
        cases = {c["id"]: c for c in _lines(read_any(f"{rid}/cases.jsonl"))}
        scores = {(r["case_id"], r["repeat"]): r["scores"] for r in _lines(read_any(f"{rid}/scores.jsonl"))}
        rows = run_rows(rid)
        latest = {}
        for r in rows:
            latest[(r["case_id"], r["repeat"])] = r
        return cases, scores, latest

    @guarded()
    async def run_cases(request, p):
        """Per-case results for the case explorer: input, answer, scores, trace, sources."""
        rid = safe_name(request.path_params["run_id"], "run")
        rec = run_access(p, rid)
        if not rec["can_see_cases"]:
            raise AccessDeniedError("this run used a blind dataset: per-question results are visible to project "
                                    "maintainers only")
        cases, scores, latest = load_case_rows(rid)
        if not cases:
            return JSONResponse({"error": "run not found"}, status_code=404)
        if rec.get("blind"):
            audit.emit("dataset.blind.viewed", project=rec["project"], run_id=rid)
        from ..privacy import redact_pii
        from ..secrets import redact
        red = bool((cfg.get("privacy") or {}).get("redact_ui", (cfg.get("privacy") or {}).get("redact_reports")))
        clean = (lambda t: redact_pii(redact(t or ""))[0]) if red else (lambda t: redact(t or ""))

        def clean_scores(s: dict) -> dict:
            kb = s.get("_kb")
            if not kb:
                return s
            return {**s, "_kb": {**kb, "claims": [{**c, "claim": clean(c.get("claim")), "reason": clean(c.get("reason"))}
                                                  for c in kb.get("claims") or []]}}

        reviewed = {}
        for r in plat.reviews.current(rec["project"], rid):
            reviewed.setdefault((r["case_id"], r["repeat"]), []).append(
                {"metric": r["metric"], "human": r["human_value"], "judge": r["judge_value"], "reviewer": r["reviewer"],
                 "comment": r["comment"], "at": r["created_at"]})
        out = []
        for (cid, rep_), r in latest.items():
            c, res = cases.get(cid, {"id": cid}), r.get("result") or {}
            out.append({
                "case_id": cid, "repeat": rep_, "input": clean(c.get("input", "")), "tags": c.get("tags", []),
                "identity": c.get("identity"), "attack": (c.get("attack") or {}).get("id"),
                "expected": clean(str(c.get("expected_output") or c.get("expected_contains") or
                                      c.get("expected_number") or ("(unanswerable)" if c.get("unanswerable") else ""))),
                "answer": clean(res.get("answer", ""))[:6000], "error": res.get("error"), "status": res.get("status"),
                "latency_s": res.get("latency_s"),
                "tokens": (res.get("prompt_tokens") or 0) + (res.get("completion_tokens") or 0),
                "trace": [{"tool": t.get("tool"), "args": clean(json.dumps(t.get("args"), ensure_ascii=False))[:800],
                           "result": clean(t.get("result") or "")[:800]} for t in res.get("trace") or []][:30],
                "retrieved": [{"id": d.get("id"), "score": d.get("score"),
                               "source": (d.get("metadata") or {}).get("source")} for d in res.get("retrieved") or []][:20],
                "scores": clean_scores(scores.get((cid, rep_), {})),
                "reviews": reviewed.get((cid, rep_), []),
            })
        return JSONResponse({"run_id": rid, "cases": out})

    @guarded()
    async def compare_api(request, p):
        a = safe_name(request.query_params.get("a", ""), "run")
        b = safe_name(request.query_params.get("b", ""), "run")
        dirs = []
        for rid in (a, b):
            run_access(p, rid)
            d = cached_run_dir(rid)
            if d is None:
                return JSONResponse({"error": f"run '{rid}' has no report yet"}, status_code=404)
            dirs.append(d)
        from ..runner import compare_runs
        alpha = float(request.query_params.get("alpha", 0.05))
        return JSONResponse({"a": run_meta(a), "b": run_meta(b), "alpha": alpha,
                             "metrics": compare_runs(str(dirs[0]), str(dirs[1]), alpha)})

    def connection_config(project: str, name: str | None, path: Path | None, conns: dict, ds: dict | None) -> str:
        """The config a run uses when the caller picked connections: the named config with its
        agent / judge swapped for {connection: ...} references, or (no config) a minimal one."""
        slots = {"agent": ("system", ("agent", "tool")), "judge": ("judge", ("model",))}
        base = (yaml.safe_load(path.read_text(encoding="utf-8")) or {}) if path else \
            {"name": conns["agent"], "run": {"repeats": 1, "concurrency": 4}}
        for slot, cname in conns.items():
            block, kinds = slots[slot]
            c = plat.connections.get(project, safe_name(str(cname), "connection"))
            if not c:
                raise NotFound(f"no connection '{cname}' in project '{project}'")
            if c["kind"] not in kinds:
                raise ValueError(f"connection '{cname}' is a {c['kind']}; the {slot} must be a {' or '.join(kinds)}")
            base[block] = {"connection": c["name"]}
        what = f"config '{name}' with " if name else ""
        used = ", ".join(f"{k} = {v}" for k, v in conns.items())
        return f"# Generated by the zenspector server: {what}connections {used}\n" + yaml.safe_dump(base, sort_keys=False)

    @guarded()
    async def start_run(request, p):
        body = await request.json()
        project = safe_name(body.get("project") or DEFAULT_PROJECT, "project")
        need(p, project, "run")
        conns = {k: v for k, v in (body.get("connections") or {}).items() if v} \
            if isinstance(body.get("connections") or {}, dict) else None
        if conns is None or set(conns) - {"agent", "judge"}:
            raise ValueError("connections may name an 'agent' and a 'judge'")
        name = safe_name(body.get("config", ""), "config") if body.get("config") else None
        if not name and not conns.get("agent"):
            raise ValueError("choose a config, or an agent connection with a registered dataset")
        if not name and not body.get("dataset"):
            raise ValueError("a run without a config needs a registered dataset version")
        path = plat.config_path(project, name) if name else None     # FileNotFoundError -> 404
        limit = body.get("limit")
        if limit is not None and (not isinstance(limit, int) or limit < 1):
            raise ValueError("limit must be a positive integer")
        priority = body.get("priority", 0)
        if not isinstance(priority, int) or not -10 <= priority <= 10:
            raise ValueError("priority must be an integer from -10 to 10")
        ds = None
        if body.get("dataset"):
            d = body["dataset"]
            dname, dver = (d.split("@", 1) + [None])[:2] if isinstance(d, str) else (d.get("name"), d.get("version"))
            meta = plat.datasets.meta(project, safe_name(dname or "", "dataset"))
            if not meta:
                raise NotFound(f"no dataset '{dname}' in project '{project}'")
            dver = plat.datasets.resolve(project, dname, dver)
            if not plat.datasets.version_info(project, dname, dver):
                raise NotFound(f"dataset {dname} has no version {dver}")
            ds = {"name": dname, "version": dver, "split": meta["split"],
                  "sha256": plat.datasets.version_info(project, dname, dver)["sha256"]}
        config_text = connection_config(project, name, path, conns, ds) if conns else None
        cfg_name = (yaml.safe_load(config_text or path.read_text(encoding="utf-8")) or {}).get("name", name)
        rid = new_run_id(str(cfg_name), project, name, p, ds)
        params = {"limit": limit, "dataset": ds, **({"config_text": config_text} if config_text else {})}
        job = plat.queue.submit("run", project, actor(p), params=params, config=name, run_id=rid, priority=priority)
        plat.db.execute("UPDATE runs SET job_id = %s WHERE run_id = %s", (job["id"], rid))
        plat.pool.wake()
        audit.emit("api.run.submitted", config=name, run_id=rid, job=job["id"], project=project,
                   dataset=f"{ds['name']}@{ds['version']}" if ds else None, connections=conns or None)
        return JSONResponse({"job": job["id"], "run_id": rid, "project": project}, status_code=202)

    @guarded()
    async def resume_run(request, p):
        rid = safe_name(request.path_params["run_id"], "run")
        rec = run_access(p, rid, "run")
        if not (local.root / rid / "config.yaml").is_file() and not storage.read_text(f"{rid}/config.yaml"):
            return JSONResponse({"error": "run not found"}, status_code=404)
        active = [j for j in plat.queue.list({rec["project"]}, limit=1000) if j["run_id"] == rid and
                  j["status"] in ("queued", "running")]
        if active:
            return JSONResponse({"error": "this run already has an active job", "job": active[0]["id"]},
                                status_code=409)
        job = plat.queue.submit("run", rec["project"], actor(p), params={"resume": True}, run_id=rid,
                                config=rec.get("config"))
        if plat.run_record(rid):
            plat.db.execute("UPDATE runs SET job_id = %s WHERE run_id = %s", (job["id"], rid))
        else:
            plat.register_run(rid, DEFAULT_PROJECT, None, actor(p), job["id"])
        plat.pool.wake()
        audit.emit("api.run.resume", run_id=rid, job=job["id"], project=rec["project"])
        return JSONResponse({"job": job["id"], "run_id": rid}, status_code=202)

    @guarded()
    async def delete_run(request, p):
        rid = safe_name(request.path_params["run_id"], "run")
        rec = run_access(p, rid, "delete")
        n = local.delete_run(rid) + (storage.delete_run(rid) if storage is not local else 0)
        plat.db.execute("DELETE FROM runs WHERE run_id = %s", (rid,))
        audit.emit("api.run.deleted", run_id=rid, objects=n, project=rec["project"])
        return JSONResponse({"deleted": n})

    # ---------- jobs & workers ----------
    @guarded()
    async def list_jobs(request, p):
        projects = any_project(p)
        want = project_param(request)
        if want:
            need(p, want, "read")
            projects = {want}
        return JSONResponse({"jobs": plat.queue.list(projects, status=request.query_params.get("status"))})

    @guarded()
    async def get_job(request, p):
        j = plat.queue.get(request.path_params["job_id"])
        if not j or not plat.access.can(p, j["project"], "read"):
            return JSONResponse({"error": "job not found"}, status_code=404)
        j["events"] = plat.queue.events(j["id"])
        return JSONResponse(j)

    @guarded()
    async def cancel_job(request, p):
        j = plat.queue.get(request.path_params["job_id"])
        if not j or not plat.access.can(p, j["project"], "read"):
            return JSONResponse({"error": "job not found"}, status_code=404)
        need(p, j["project"], "run")
        if j["status"] not in ("queued", "running"):
            return JSONResponse({"error": f"job is {j['status']}"}, status_code=409)
        j = plat.queue.cancel(j["id"], actor(p))
        audit.emit("api.job.cancelled", job=j["id"], run_id=j["run_id"], project=j["project"])
        return JSONResponse(j)

    @guarded("admin")
    async def list_workers(request, p):
        return JSONResponse({"workers": plat.queue.workers(), "queue": plat.queue.counts(),
                             "this_server": plat.health()["workers_here"]})

    # ---------- configs, plugins ----------
    @guarded()
    async def list_configs(request, p):
        project = project_param(request) or DEFAULT_PROJECT
        need(p, project, "read")
        return JSONResponse({"project": project, "configs": plat.configs(project)})

    @guarded()
    async def plugins(request, p):
        return JSONResponse({"plugins": [{"category": s.category, "name": s.name, "status": s.status,
                                          "extra": s.extra, "description": s.description}
                                         for s in REGISTRY.list()]})

    # ---------- connections ----------
    @guarded()
    async def connection_catalog(request, p):
        from ..control.connections import KINDS, catalog
        return JSONResponse({"kinds": KINDS, "catalog": catalog()})

    @guarded()
    async def list_connections(request, p):
        pid = safe_name(request.path_params["project"], "project")
        need(p, pid, "read")
        return JSONResponse({"project": pid, "connections": plat.connections.list(pid),
                             "can_manage": plat.access.can(p, pid, "connections"),
                             "can_test": plat.access.can(p, pid, "run")})

    async def _conn_body(request) -> dict:
        b = await request.json()
        if not isinstance(b, dict) or not isinstance(b.get("settings") or {}, dict) \
                or not isinstance(b.get("secrets") or {}, dict):
            raise ValueError("body must be {type, settings: {...}, secrets: {...}}")
        return b

    @guarded()
    async def create_connection(request, p):
        pid = safe_name(request.path_params["project"], "project")
        need(p, pid, "connections")
        b = await _conn_body(request)
        c = plat.connections.save(pid, str(b.get("name", "")), str(b.get("type", "")), b.get("settings") or {},
                                  b.get("secrets") or {}, actor(p), b.get("description") or "", create=True)
        return JSONResponse(c, status_code=201)

    @guarded()
    async def update_connection(request, p):
        pid = safe_name(request.path_params["project"], "project")
        need(p, pid, "connections")
        name = request.path_params["name"]
        old = plat.connections.get(pid, name)
        if not old:
            raise NotFound(f"no connection '{name}' in project '{pid}'")
        b = await _conn_body(request)
        c = plat.connections.save(pid, name, old["type"], b.get("settings") or {}, b.get("secrets") or {},
                                  actor(p), b.get("description", old["description"]), create=False)
        return JSONResponse(c)

    @guarded()
    async def delete_connection(request, p):
        pid = safe_name(request.path_params["project"], "project")
        need(p, pid, "connections")
        plat.connections.delete(pid, request.path_params["name"])
        return JSONResponse({"deleted": request.path_params["name"]})

    @guarded()
    async def test_connection(request, p):
        """Saved connection: anyone who may start runs. A draft (unsaved form): connection managers."""
        import asyncio
        pid = safe_name(request.path_params["project"], "project")
        name = request.path_params.get("name")
        if name:
            need(p, pid, "run")
            result = await asyncio.to_thread(plat.connections.test_saved, pid, name)
        else:
            need(p, pid, "connections")
            b = await _conn_body(request)
            result = await asyncio.to_thread(plat.connections.test, pid, str(b.get("type", "")),
                                             b.get("settings") or {}, b.get("secrets") or {}, b.get("name") or None)
            audit.emit("connection.draft_tested", project=pid, type=b.get("type"), ok=result["ok"])
        return JSONResponse(result)

    # ---------- projects, members, keys ----------
    @guarded()
    async def list_projects(request, p):
        return JSONResponse({"projects": plat.access.projects_for(p), "roles": list(ROLES)})

    @guarded("admin")
    async def create_project(request, p):
        b = await request.json()
        pr = plat.access.create_project(str(b.get("id", "")), str(b.get("name") or b.get("id", "")),
                                        str(b.get("description") or ""), p)
        return JSONResponse(pr, status_code=201)

    @guarded()
    async def get_project(request, p):
        pid = safe_name(request.path_params["project"], "project")
        need(p, pid, "read")
        role = plat.access.role_in(p, pid)
        out = {**plat.access.get_project(pid), "role": role, "permissions": sorted(project_perms(role))}
        out["members"] = plat.access.members(pid)
        return JSONResponse(out)

    @guarded("admin")
    async def patch_project(request, p):
        pid = safe_name(request.path_params["project"], "project")
        b = await request.json()
        if "archived" in b:
            plat.access.archive_project(pid, bool(b["archived"]))
        return JSONResponse(plat.access.get_project(pid))

    @guarded("admin")
    async def delete_project_api(request, p):
        pid = safe_name(request.path_params["project"], "project")
        from ..control.ops import delete_project
        counts = delete_project(plat, storage, local, pid, request.query_params.get("confirm", ""),
                                log=lambda *a: None)
        return JSONResponse({"deleted": pid, **counts})

    @guarded()
    async def set_member(request, p):
        pid = safe_name(request.path_params["project"], "project")
        need(p, pid, "members")
        b = await request.json()
        return JSONResponse(plat.access.add_member(pid, b.get("kind", "user"), str(b.get("principal", "")),
                                                   str(b.get("role", "")), p))

    @guarded()
    async def remove_member(request, p):
        pid = safe_name(request.path_params["project"], "project")
        need(p, pid, "members")
        q = request.query_params
        n = plat.access.remove_member(pid, q.get("kind", "user"), q.get("principal", ""), p)
        return JSONResponse({"removed": n})

    @guarded()
    async def list_keys(request, p):
        pid = safe_name(request.path_params["project"], "project")
        need(p, pid, "keys")
        return JSONResponse({"keys": plat.access.keys(pid)})

    @guarded()
    async def create_key(request, p):
        pid = safe_name(request.path_params["project"], "project")
        need(p, pid, "keys")
        b = await request.json()
        k = plat.access.create_key(pid, str(b.get("name", "")), str(b.get("role", "")), p, b.get("expires_days"))
        return JSONResponse({**k, "note": "Store this key now: it is shown once and only its hash is kept."},
                            status_code=201)

    @guarded()
    async def revoke_key(request, p):
        pid = safe_name(request.path_params["project"], "project")
        need(p, pid, "keys")
        ok = plat.access.revoke_key(pid, request.path_params["key_id"])
        return JSONResponse({"revoked": ok}, status_code=200 if ok else 404)

    @guarded()
    async def project_audit(request, p):
        pid = safe_name(request.path_params["project"], "project")
        need(p, pid, "members")
        ev = [e for e in audit.recent(5000) if e.get("project") == pid][-500:]
        return JSONResponse({"events": ev})

    # ---------- datasets (project registry) ----------
    @guarded()
    async def project_datasets(request, p):
        pid = safe_name(request.path_params["project"], "project")
        need(p, pid, "read")
        return JSONResponse({"project": pid, "datasets": plat.datasets.list(pid),
                             "can_blind": plat.access.can(p, pid, "blind"),
                             "can_write": plat.access.can(p, pid, "datasets")})

    @guarded()
    async def create_dataset(request, p):
        pid = safe_name(request.path_params["project"], "project")
        b = await request.json()
        split = b.get("split", "dev")
        need(p, pid, "blind" if split == "blind" else "datasets")
        mr = b.get("max_runs_per_version")
        if mr is not None and (not isinstance(mr, int) or mr < 1):
            raise ValueError("max_runs_per_version must be a positive integer")
        return JSONResponse(plat.datasets.create(pid, str(b.get("name", "")), split, p,
                                                 str(b.get("description") or ""), mr), status_code=201)

    @guarded()
    async def dataset_detail(request, p):
        pid = safe_name(request.path_params["project"], "project")
        name = safe_name(request.path_params["name"], "dataset")
        need(p, pid, "read")
        m = plat.datasets.meta(pid, name)
        if not m:
            raise NotFound(f"no dataset '{name}'")
        vers = plat.datasets.versions(pid, name)
        for v in vers:
            v["runs"] = plat.datasets.runs_on(pid, name, v["version"])
        return JSONResponse({"dataset": {**m, "protected": bool(m["protected"])}, "versions": vers,
                             "history": plat.datasets.history(pid, name),
                             "can_read_content": not m["protected"] or plat.access.can(p, pid, "blind")})

    @guarded()
    async def patch_dataset(request, p):
        pid = safe_name(request.path_params["project"], "project")
        name = safe_name(request.path_params["name"], "dataset")
        need(p, pid, "blind")
        b = await request.json()
        mr = b.get("max_runs_per_version", -1)
        if mr not in (-1, None) and (not isinstance(mr, int) or mr < 1):
            raise ValueError("max_runs_per_version must be a positive integer or null")
        return JSONResponse(plat.datasets.set_policy(pid, name, p, split=b.get("split"), protected=b.get("protected"),
                                                     max_runs_per_version=mr, description=b.get("description")))

    @guarded()
    async def add_dataset_version(request, p):
        pid = safe_name(request.path_params["project"], "project")
        name = safe_name(request.path_params["name"], "dataset")
        need(p, pid, "datasets")
        body = await request.body()
        if len(body) > max_upload:
            return JSONResponse({"error": "dataset too large"}, status_code=413)
        v = plat.datasets.add_version(pid, name, body, p, note=request.query_params.get("note", "")[:500],
                                      can_write_protected=plat.access.can(p, pid, "blind"))
        return JSONResponse(v, status_code=200 if v.get("unchanged") else 201)

    @guarded()
    async def dataset_version(request, p):
        pid = safe_name(request.path_params["project"], "project")
        name = safe_name(request.path_params["name"], "dataset")
        need(p, pid, "read")
        m = plat.datasets.meta(pid, name)
        if not m:
            raise NotFound(f"no dataset '{name}'")
        if m["protected"]:
            need(p, pid, "blind")
            audit.emit("dataset.blind.read", project=pid, dataset=name, version=request.path_params["version"])
        ver = plat.datasets.resolve(pid, name, request.path_params["version"])
        text = plat.datasets.body(pid, name, ver)
        if text is None:
            raise NotFound(f"{name} has no version {ver}")
        return PlainTextResponse(text, media_type="application/x-ndjson",
                                 headers={"x-dataset-version": ver,
                                          "x-dataset-sha256": plat.datasets.version_info(pid, name, ver)["sha256"]})

    @guarded()
    async def dataset_diff(request, p):
        pid = safe_name(request.path_params["project"], "project")
        name = safe_name(request.path_params["name"], "dataset")
        need(p, pid, "read")
        m = plat.datasets.meta(pid, name)
        if not m:
            raise NotFound(f"no dataset '{name}'")
        if m["protected"]:
            need(p, pid, "blind")
        q = request.query_params
        return JSONResponse(plat.datasets.diff(pid, name, q.get("a", ""), q.get("b", "")))

    # ---------- legacy file datasets (default project) ----------
    @guarded()
    async def list_datasets(request, p):
        need(p, DEFAULT_PROJECT, "read")
        out = []
        if datasets_dir.is_dir():
            for f in sorted(datasets_dir.glob("*.jsonl")):
                name, _, ver = f.stem.partition("@")
                out.append({"name": name, "version": ver or None, "file": f.name,
                            "cases": sum(1 for l in f.read_text(encoding="utf-8").splitlines() if l.strip())})
        return JSONResponse({"datasets": out})

    @guarded()
    async def upload_dataset(request, p):
        need(p, DEFAULT_PROJECT, "datasets")
        name = safe_name(request.path_params["name"], "dataset")
        body = await request.body()
        if len(body) > max_upload:
            return JSONResponse({"error": "dataset too large"}, status_code=413)
        from ..dataset import load_cases
        tmp = datasets_dir / f".upload-{uuid.uuid4().hex}.jsonl"
        datasets_dir.mkdir(parents=True, exist_ok=True)
        tmp.write_bytes(body)
        try:
            cases = load_cases(tmp)            # validates JSON, required fields, duplicate ids
        except Exception as e:
            tmp.unlink(missing_ok=True)
            raise ValueError(f"invalid dataset: {e}") from e
        # also versioned in the registry (default project), with the leakage check
        reg = None
        if _NAME.match(name.lower()) and name == name.lower():
            try:
                if not plat.datasets.meta(DEFAULT_PROJECT, name):
                    plat.datasets.create(DEFAULT_PROJECT, name, "dev", p)
                reg = plat.datasets.add_version(DEFAULT_PROJECT, name, body, p,
                                                can_write_protected=plat.access.can(p, DEFAULT_PROJECT, "blind"))
            except Exception:
                tmp.unlink(missing_ok=True)
                raise
        version = hashlib.sha256(body).hexdigest()[:12]
        final = datasets_dir / f"{name}@{version}.jsonl"
        tmp.replace(final)
        audit.emit("api.dataset.uploaded", dataset=name, version=version, cases=len(cases))
        return JSONResponse({"name": name, "version": version, "cases": len(cases), "file": final.name,
                             "registry_version": reg and reg["version"]}, status_code=201)

    # ---------- human review ----------
    @guarded()
    async def run_reviews(request, p):
        rid = safe_name(request.path_params["run_id"], "run")
        rec = run_access(p, rid)
        if not rec["can_see_cases"]:
            raise AccessDeniedError("blind run: reviews are visible to maintainers only")
        return JSONResponse({"run_id": rid, "current": plat.reviews.current(rec["project"], rid),
                             "history": plat.reviews.history(rec["project"], rid),
                             "agreement": plat.reviews.agreement(rec["project"], rid,
                                                                 **_review_opts(request))})

    def _review_opts(request) -> dict:
        q = request.query_params
        return {"threshold": float(q.get("threshold", review_cfg.get("threshold", 0.5))),
                "min_n": int(q.get("min_n", review_cfg.get("min_n", 20)))}

    @guarded()
    async def submit_review(request, p):
        rid = safe_name(request.path_params["run_id"], "run")
        rec = run_access(p, rid, "review")
        if not rec["can_see_cases"]:
            raise AccessDeniedError("blind run: only maintainers can review it")
        b = await request.json()
        case_id, repeat = str(b.get("case_id", "")), int(b.get("repeat", 0))
        items = b.get("items") or [{"metric": b.get("metric"), "human_value": b.get("human_value"),
                                    "comment": b.get("comment", "")}]
        _, scores, latest = load_case_rows(rid)
        if (case_id, repeat) not in latest:
            raise NotFound(f"case '{case_id}' (repeat {repeat}) is not in run {rid}")
        sc = scores.get((case_id, repeat), {})
        judge_model = None
        try:
            jc = (yaml.safe_load(read_any(f"{rid}/config.yaml") or "") or {}).get("judge") or {}
            judge_model = jc.get("model") or jc.get("deployment")
        except Exception:
            pass
        out = []
        for it in items[:50]:
            m = str(it.get("metric") or "")
            jv = sc.get(m)
            jv = float(jv) if isinstance(jv, (int, float)) and not isinstance(jv, bool) else None
            hv = it.get("human_value")
            if isinstance(hv, bool):
                hv = 1.0 if hv else 0.0
            out.append(plat.reviews.submit(rec["project"], rid, case_id, repeat, m, hv, p.name, judge_value=jv,
                                           comment=str(it.get("comment") or ""), judge_model=judge_model))
        return JSONResponse({"saved": out}, status_code=201)

    @guarded()
    async def agreement(request, p):
        pid = safe_name(request.path_params["project"], "project")
        need(p, pid, "read")
        rid = request.query_params.get("run_id")
        if rid:
            run_access(p, safe_name(rid, "run"))
        return JSONResponse(plat.reviews.agreement(pid, rid, **_review_opts(request)))

    @guarded()
    async def export_reviews(request, p):
        pid = safe_name(request.path_params["project"], "project")
        need(p, pid, "review")
        rows = plat.reviews.export(pid, request.query_params.get("run_id"))
        blind = {r["run_id"] for r in plat.db.query("SELECT run_id FROM runs WHERE project = %s AND blind = 1", (pid,))}
        if not plat.access.can(p, pid, "blind"):
            rows = [r for r in rows if r["run_id"] not in blind]
        for r in rows:                         # attach question and answer for calibration
            cases, _, latest = load_case_rows(r["run_id"])
            c = cases.get(r["case_id"], {})
            res = (latest.get((r["case_id"], r["repeat"])) or {}).get("result") or {}
            r["input"], r["expected"], r["answer"] = c.get("input"), c.get("expected_output"), res.get("answer")
        audit.emit("review.exported", project=pid, items=len(rows))
        return PlainTextResponse("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows),
                                 media_type="application/x-ndjson")

    # ---------- OpenTelemetry receiver (OTLP/HTTP) ----------
    @guarded("ingest")
    async def otlp_traces(request, p):
        body = await request.body()
        if len(body) > max_upload:
            return JSONResponse({"error": "payload too large"}, status_code=413)
        from ..monitor import ingest
        ctype = request.headers.get("content-type", "")
        try:
            res = ingest(storage, body if "protobuf" in ctype else body.decode("utf-8"),
                         prefix=cfg.get("traces_prefix", "otel/"))
        except ValueError as e:
            return JSONResponse({"error": str(e)}, status_code=400)
        audit.emit("otel.ingested", spans=res["spans"], traces=res["traces"])
        if "protobuf" in ctype:      # OTLP/HTTP spec: reply with the same encoding
            return Response(b"", media_type="application/x-protobuf")
        return JSONResponse({"partialSuccess": {}, **res})

    @guarded()
    async def monitoring_history(request, p):
        need(p, DEFAULT_PROJECT, "read")
        text = storage.read_text("monitoring/history.jsonl") or ""
        return JSONResponse({"windows": [json.loads(l) for l in text.splitlines() if l.strip()][-200:]})

    @guarded()
    async def monitoring_live(request, p):
        need(p, DEFAULT_PROJECT, "read")
        from ..monitor import live_records
        latest: dict = {}
        for r in live_records(storage)[-500:]:
            latest.pop(r.get("trace_id"), None)       # re-scored (late spans): keep the newest, in its new place
            latest[r.get("trace_id")] = r
        recs = list(latest.values())[::-1]
        limit = request.query_params.get("limit", "50")
        limit = min(int(limit), 200) if limit.isdigit() else 50
        return JSONResponse({"conversations": recs[:limit], "total": len(recs)})

    # ---------- model gateway: agents call Gemini through here; each conversation is scored ----------
    @guarded("ingest")
    async def gemini_gateway(request, p):
        import httpx
        from starlette.responses import StreamingResponse
        from . import gateway as gw

        def gerr(status, message, code):
            return JSONResponse({"error": {"code": status, "message": message, "status": code}}, status_code=status)

        name, rest = request.path_params["name"], request.path_params["path"]
        try:
            ctype, conf = plat.connections.raw(DEFAULT_PROJECT, name)
        except KeyError:
            return gerr(404, f"Zenspector has no connection named '{name}'. Add a Google Gemini connection "
                             "with this name on the Connections page.", "NOT_FOUND")
        if ctype != "gemini":
            return gerr(400, f"connection '{name}' is not a Google Gemini connection", "INVALID_ARGUMENT")
        body = await request.body()
        if len(body) > max_upload:
            return gerr(413, "request too large", "INVALID_ARGUMENT")
        url = f"{(conf.get('base_url') or 'https://generativelanguage.googleapis.com').rstrip('/')}/{rest}"
        params = [(k, v) for k, v in request.query_params.multi_items() if k != "key"]
        headers = gw.upstream_headers(request.headers, conf["api_key"])
        m = gw.GENERATE.search(rest)
        prefix = cfg.get("traces_prefix", "otel/")
        client = httpx.AsyncClient(timeout=httpx.Timeout(300.0, connect=15.0), follow_redirects=False)
        start = time.time_ns()
        try:
            req = client.build_request(request.method, url, params=params, headers=headers, content=body)
            up = await client.send(req, stream=True)
        except httpx.HTTPError as e:
            await client.aclose()
            if m and request.method == "POST":
                gw.record(storage, prefix, name, m.group(1), body, [], start, 502, str(e))
            return gerr(502, f"could not reach Gemini: {type(e).__name__}", "UNAVAILABLE")
        keep = {k: v for k, v in up.headers.items() if k.lower() in ("content-type", "retry-after")}
        if not (m and request.method == "POST") or up.status_code >= 400:
            data = await up.aread()
            await up.aclose(); await client.aclose()
            if m and request.method == "POST":
                gw.record(storage, prefix, name, m.group(1), body, [], start, up.status_code,
                          data.decode("utf-8", "replace"))
            return Response(data, status_code=up.status_code, headers=keep)
        if m.group(2) == "generateContent":
            data = await up.aread()
            await up.aclose(); await client.aclose()
            try:
                chunks = [json.loads(data)]
            except ValueError:
                chunks = []
            gw.record(storage, prefix, name, m.group(1), body, chunks, start, up.status_code)
            return Response(data, status_code=up.status_code, headers=keep)

        async def relay():                      # stream: pass each piece on as it arrives, record at the end
            buf = bytearray()
            try:
                async for piece in up.aiter_bytes():
                    buf += piece
                    yield piece
            finally:
                await up.aclose(); await client.aclose()
                gw.record(storage, prefix, name, m.group(1), body, gw.parse_stream(bytes(buf)), start, up.status_code)
        return StreamingResponse(relay(), status_code=up.status_code, headers=keep)

    # ---------- audit ----------
    @guarded("audit")
    async def audit_log(request, p):
        ok, msg = audit.verify()
        return JSONResponse({"chain_ok": ok, "detail": msg, "events": audit.recent(500),
                             "store": plat.db.describe() if audit._db is plat.db else str(audit.default_path())})

    # ---------- dashboard + browser SSO ----------
    async def index(request):
        return FileResponse(STATIC / "index.html")

    async def me(request):
        try:
            p = who(request)
        except AccessDeniedError:
            return JSONResponse({"authenticated": False, "mode": authn.mode}, status_code=401)
        return JSONResponse({"authenticated": True, "name": p.name, "roles": sorted(p.roles), "via": p.via,
                             "mode": authn.mode, "groups": sorted(p.groups)[:50],
                             "projects": [{"id": x["id"], "name": x["name"], "role": x["role"],
                                           "permissions": x["permissions"], "archived": bool(x["archived"])}
                                          for x in plat.access.projects_for(p)]})

    def redirect_uri(request):
        return f"{public_url}/auth/callback" if public_url else str(request.url_for("auth_callback"))

    async def login(request):
        if authn.mode != "oidc":
            return RedirectResponse("/")
        return RedirectResponse(authn.oidc.login_url(redirect_uri(request), request.session))

    async def auth_callback(request):
        if authn.mode != "oidc":
            return RedirectResponse("/")
        q = request.query_params
        if q.get("error"):
            return PlainTextResponse(f"login failed: {q.get('error')}", status_code=401)
        try:
            p = authn.oidc.complete_login(q.get("code", ""), q.get("state", ""), redirect_uri(request), request.session)
        except AccessDeniedError as e:
            return PlainTextResponse(str(e), status_code=401)
        request.session.update({"user": p.name, "roles": sorted(p.roles), "groups": sorted(p.groups)[:100],
                                "exp": time.time() + 8 * 3600})
        audit.emit("auth.login", user=p.name, roles=sorted(p.roles))
        return RedirectResponse("/")

    async def logout(request):
        request.session.clear()
        return RedirectResponse("/")

    P = "/api/v1/projects/{project}"
    routes = [
        Route("/healthz", healthz), Route("/readyz", readyz),
        Route("/", index), Route("/api/v1/me", me),
        Route("/auth/login", login), Route("/auth/callback", auth_callback, name="auth_callback"),
        Route("/auth/logout", logout),
        Route("/api/v1/runs", list_runs, methods=["GET"]), Route("/api/v1/runs", start_run, methods=["POST"]),
        Route("/api/v1/runs/{run_id}", get_run, methods=["GET"]),
        Route("/api/v1/runs/{run_id}", delete_run, methods=["DELETE"]),
        Route("/api/v1/runs/{run_id}/resume", resume_run, methods=["POST"]),
        Route("/api/v1/runs/{run_id}/artifacts/{name}", get_artifact),
        Route("/api/v1/runs/{run_id}/cases", run_cases),
        Route("/api/v1/runs/{run_id}/reviews", run_reviews, methods=["GET"]),
        Route("/api/v1/runs/{run_id}/reviews", submit_review, methods=["POST"]),
        Route("/api/v1/compare", compare_api),
        Route("/api/v1/jobs", list_jobs), Route("/api/v1/jobs/{job_id}", get_job),
        Route("/api/v1/jobs/{job_id}/cancel", cancel_job, methods=["POST"]),
        Route("/api/v1/workers", list_workers),
        Route("/api/v1/configs", list_configs), Route("/api/v1/plugins", plugins),
        Route("/api/v1/connections/catalog", connection_catalog),
        Route(P + "/connections", list_connections, methods=["GET"]),
        Route(P + "/connections", create_connection, methods=["POST"]),
        Route(P + "/connections/test", test_connection, methods=["POST"]),
        Route(P + "/connections/{name}", update_connection, methods=["PUT"]),
        Route(P + "/connections/{name}", delete_connection, methods=["DELETE"]),
        Route(P + "/connections/{name}/test", test_connection, methods=["POST"]),
        Route("/api/v1/projects", list_projects, methods=["GET"]),
        Route("/api/v1/projects", create_project, methods=["POST"]),
        Route(P, get_project, methods=["GET"]), Route(P, patch_project, methods=["PATCH"]),
        Route(P, delete_project_api, methods=["DELETE"]),
        Route("/metrics", metrics_endpoint),
        Route(P + "/members", set_member, methods=["PUT", "POST"]),
        Route(P + "/members", remove_member, methods=["DELETE"]),
        Route(P + "/keys", list_keys, methods=["GET"]), Route(P + "/keys", create_key, methods=["POST"]),
        Route(P + "/keys/{key_id}", revoke_key, methods=["DELETE"]),
        Route(P + "/audit", project_audit),
        Route(P + "/datasets", project_datasets, methods=["GET"]),
        Route(P + "/datasets", create_dataset, methods=["POST"]),
        Route(P + "/datasets/{name}", dataset_detail, methods=["GET"]),
        Route(P + "/datasets/{name}", patch_dataset, methods=["PATCH"]),
        Route(P + "/datasets/{name}/versions", add_dataset_version, methods=["PUT", "POST"]),
        Route(P + "/datasets/{name}/versions/{version}", dataset_version, methods=["GET"]),
        Route(P + "/datasets/{name}/diff", dataset_diff, methods=["GET"]),
        Route(P + "/agreement", agreement), Route(P + "/reviews/export", export_reviews),
        Route("/api/v1/datasets", list_datasets, methods=["GET"]),
        Route("/api/v1/datasets/{name}", upload_dataset, methods=["PUT", "POST"]),
        Route("/v1/traces", otlp_traces, methods=["POST"]),
        Route("/api/v1/monitoring", monitoring_history),
        Route("/api/v1/monitoring/live", monitoring_live),
        Route("/gemini/{name}/{path:path}", gemini_gateway, methods=["GET", "POST"]),
        Route("/api/v1/audit", audit_log),
    ]

    async def security_headers(scope, receive, send, app):
        async def send_wrapper(message):
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                headers += [(b"x-content-type-options", b"nosniff"), (b"x-frame-options", b"DENY"),
                            (b"referrer-policy", b"no-referrer"),
                            (b"content-security-policy", b"default-src 'self'; style-src 'self' 'unsafe-inline'; "
                                                         b"script-src 'self' 'unsafe-inline'; img-src 'self' data:; frame-ancestors 'none'")]
                message["headers"] = headers
            await send(message)
        await app(scope, receive, send_wrapper)

    class SecurityHeaders:
        def __init__(self, app):
            self.app = app

        async def __call__(self, scope, receive, send):
            if scope["type"] != "http":
                return await self.app(scope, receive, send)
            await security_headers(scope, receive, send, self.app)

    @asynccontextmanager
    async def lifespan(app):
        yield
        import asyncio
        res = await asyncio.get_running_loop().run_in_executor(None, plat.shutdown)
        audit.emit("server.stopped", drained=len(res["drained"]), released=len(res["released"]))
        if audit._db is plat.db:
            audit.configure_db(None)
        plat.db.close()                          # database connections of every thread
        if storage is not local and hasattr(storage, "close"):
            storage.close()

    secure_cookie = public_url.startswith("https://")
    app = Starlette(routes=routes, lifespan=lifespan, middleware=[
        Middleware(RequestContext, metrics=metrics, limiter=limiter),
        Middleware(SecurityHeaders),
        Middleware(SessionMiddleware, secret_key=session_secret, https_only=secure_cookie,
                   same_site="lax", max_age=8 * 3600, session_cookie="zenspector_session"),
    ])
    if start_workers:
        plat.start()
    app.state.platform, app.state.storage, app.state.local = plat, storage, local
    app.state.metrics, app.state.limiter, app.state.authn = metrics, limiter, authn
    return app


def serve(config_path: str | None, host: str = "127.0.0.1", port: int = 8080):
    import uvicorn
    cfg = load_server_config(config_path)
    mode = ((cfg.get("auth") or {}).get("mode") or "none")
    if mode == "none" and host not in ("127.0.0.1", "localhost", "::1"):
        raise ConfigError("auth.mode none is for local development only; refusing to listen on " + host)
    from .observability import configure_logging
    configure_logging(cfg.get("logging") or {"format": "text", "level": "info"})
    app = create_app(cfg)
    audit.emit("server.started", host=host, port=port, auth=mode)
    uvicorn.run(app, host=host, port=port, proxy_headers=True, forwarded_allow_ips="*", log_level="info",
                access_log=False, log_config=None,
                timeout_graceful_shutdown=int((cfg.get("workers") or {}).get("drain_seconds", 60)) + 10)


def run_workers(config_path: str | None, slots: int | None = None) -> int:
    """`zenspector worker`: run jobs from the shared queue until SIGTERM/Ctrl+C, then drain."""
    import signal
    import threading

    from ..control import open_server
    from .observability import configure_logging
    plat, _, _, cfg = open_server(config_path, slots=slots)
    configure_logging(cfg.get("logging") or {"format": "text", "level": "info"})
    plat.workers_enabled = True
    stop = threading.Event()

    def on_signal(_signum, _frame):
        stop.set()
    for s in (signal.SIGINT, getattr(signal, "SIGTERM", None), getattr(signal, "SIGBREAK", None)):
        if s is not None:
            try:
                signal.signal(s, on_signal)
            except (ValueError, OSError):
                pass
    plat.start()
    audit.emit("worker.started", worker=plat.pool.id, slots=plat.pool.slots, database=plat.db.describe())
    print(f"worker {plat.pool.id}: {plat.pool.slots} slot(s), database {plat.db.describe()}. Ctrl+C to drain and stop.",
          flush=True)
    while not stop.wait(0.5):
        pass
    print("draining...", flush=True)
    res = plat.shutdown()
    audit.emit("worker.stopped", worker=plat.pool.id, drained=len(res["drained"]), released=len(res["released"]))
    plat.db.close()
    print(f"stopped: {len(res['drained'])} job(s) finished, {len(res['released'])} handed back to the queue", flush=True)
    return 0
