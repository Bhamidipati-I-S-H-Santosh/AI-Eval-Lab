"""Build a read-only, static demo of the Zenspector dashboard for GitHub Pages.

The dashboard normally talks to the Zenspector server. A static host has no server,
so this script:

1. starts two copies of the mock HR chatbot (examples/mock_http_agent.py): v1
   retrieves 1 passage, v2 retrieves 3;
2. runs real evaluations against them through an in-process Zenspector server
   (no LLM judge, no API keys, nothing leaves the machine);
3. saves every API response the dashboard reads as a file, plus a manifest;
4. writes a copy of the dashboard with a small fetch shim that serves those
   files and refuses writes ("read-only demo").

    python scripts/build_pages_demo.py --out _site

The data is example data from mock agents, and the page says so.
"""
from __future__ import annotations

import argparse
import itertools
import json
import shutil
import sys
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import unquote

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "examples"))

REPO_URL = "https://github.com/Bhamidipati-I-S-H-Santosh/AI-Eval-Lab"

SHIM = """<script>
/* Read-only demo: answer the dashboard's API calls from a saved snapshot (built by scripts/build_pages_demo.py). */
(() => {
  const realFetch = window.fetch.bind(window);
  const base = new URL("demo-api/", document.baseURI);
  let manifest;
  const load = () => manifest || (manifest = realFetch(new URL("manifest.json", base)).then(r => r.json()));
  const json = (status, body) => new Response(JSON.stringify(body), {status, headers: {"content-type": "application/json"}});
  window.fetch = async (input, opts = {}) => {
    const raw = typeof input === "string" ? input : input.url;
    if (!/^\\/(api\\/|healthz)/.test(raw)) return realFetch(input, opts);
    if ((opts.method || "GET").toUpperCase() !== "GET")
      return json(403, {error: "This is a read-only demo of Zenspector. Install it and run `zenspector ui` to start runs and make changes."});
    let key = raw; try { key = decodeURIComponent(raw); } catch { /* keep raw */ }
    const e = (await load())[key];
    if (!e) return json(404, {error: "Not included in this demo snapshot."});
    const r = await realFetch(new URL(e.f, base));
    return new Response(await r.blob(), {status: e.s, headers: {"content-type": e.ct}});
  };
})();
</script>"""

BANNER = f"""<div id="demo-banner" role="note" style="position:fixed;left:50%;bottom:14px;transform:translateX(-50%);z-index:9999;
  background:#111827;color:#f9fafb;font:13px/1.4 system-ui,-apple-system,Segoe UI,sans-serif;padding:8px 14px;border-radius:999px;
  box-shadow:0 4px 16px rgba(0,0,0,.25);max-width:calc(100vw - 28px);text-align:center">
  <b>Read-only demo</b> &middot; example runs of a mock HR chatbot (no LLM), rebuilt on every push &middot;
  <a href="{REPO_URL}" style="color:#93c5fd">source and install guide</a></div>"""


def config(name: str, url: str, dataset: Path) -> dict:
    return {
        "name": name,
        "system": {"type": "http", "url": url, "headers": {"Authorization": "Bearer demo-key"},
                   "request": {"message": "{input}"}, "answer_field": "reply.text",
                   "trace_field": "debug.tool_calls", "trace_map": {"tool": "name", "args": "arguments", "result": "output"},
                   "retrieved_field": "debug.sources", "retrieved_map": {"id": "doc_id", "text": "content"},
                   "usage_fields": {"prompt_tokens": "usage.input_tokens", "completion_tokens": "usage.output_tokens"},
                   "timeout": 30},
        "dataset": {"path": str(dataset), "tags": ["rag"]},
        "run": {"repeats": 1, "concurrency": 4},
        "gates": {"source_recall": ">=0.80", "error": "<=0.0"},
    }


def start_agent(k: int):
    from mock_http_agent import make_server
    server = make_server(0, k=k)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}/chat"


def check(r, what: str):
    if r.status_code >= 400:
        raise SystemExit(f"{what}: HTTP {r.status_code} {r.text[:300]}")
    return r


def wait(c, job: str, timeout: float = 300) -> dict:
    end = time.time() + timeout
    while time.time() < end:
        j = c.get(f"/api/v1/jobs/{job}").json()
        if j.get("status") in ("finished", "failed", "cancelled", "abandoned"):
            return j
        time.sleep(0.2)
    raise SystemExit(f"job {job} did not finish: {j}")


def seed(c, cases: list[dict]) -> None:
    """Project members, datasets (with a blocked blind-set leak) and three real runs."""
    rag = [x for x in cases if "rag" in x.get("tags", [])]
    dev, blind = rag[:15], rag[15:]
    jl = lambda cs: "".join(json.dumps(x) + "\n" for x in cs).encode()  # noqa: E731
    m = "/api/v1/projects/default/members"
    check(c.put(m, json={"kind": "group", "principal": "hr-eval-team", "role": "runner"}), "member")
    check(c.put(m, json={"kind": "user", "principal": "maintainer@example.com", "role": "maintainer"}), "member")
    check(c.put(m, json={"kind": "user", "principal": "reviewer@example.com", "role": "reviewer"}), "member")
    check(c.post("/api/v1/projects/default/keys", json={"name": "ci-pipeline", "role": "runner", "expires_days": 90}), "key")
    check(c.post("/api/v1/projects", json={"id": "it-helpdesk", "name": "IT helpdesk",
                                           "description": "Password and laptop policy bot"}), "project")
    d = "/api/v1/projects/default/datasets"
    check(c.post(d, json={"name": "hr-dev", "split": "dev", "description": "Tuning set"}), "dataset")
    check(c.post(d, json={"name": "hr-blind", "split": "blind", "description": "Held-out final test",
                          "max_runs_per_version": 3}), "dataset")
    check(c.put(d + "/hr-dev/versions?note=initial", content=jl(dev[:12])), "version")
    check(c.put(d + "/hr-dev/versions?note=three more questions", content=jl(dev)), "version")
    check(c.put(d + "/hr-blind/versions?note=held out, labels frozen", content=jl(blind)), "version")
    leak = c.put(d + "/hr-dev/versions?note=copied a blind question", content=jl(dev + blind[:1]))
    print("blind-leak upload refused:", leak.status_code >= 400)

    for cfg, ds in (("hr-bot-v1", "hr-dev@v2"), ("hr-bot-v2", "hr-dev@v2"), ("hr-bot-v2", "hr-blind@v1")):
        r = check(c.post("/api/v1/runs", json={"config": cfg, "dataset": ds}), "run").json()
        j = wait(c, r["job"])
        print(f"{cfg} on {ds}: {j['status']} gates={j.get('gates')} {j.get('error') or ''}")
        if j["status"] != "finished":
            raise SystemExit("demo run failed")
        time.sleep(1.1)                     # distinct run timestamps


def connect(c, url: str) -> None:
    """Connections made the way the dashboard makes them: the HR bot (tested live) and a judge model."""
    conns = "/api/v1/projects/default/connections"
    check(c.post(conns, json={"name": "hr-bot-api", "type": "http", "description": "HR chatbot, staging",
                              "settings": {"url": url, "auth": "bearer", "request": {"message": "{input}"},
                                           "answer_field": "reply.text", "trace_field": "debug.tool_calls",
                                           "retrieved_field": "debug.sources"},
                              "secrets": {"token": "demo-key"}}), "connection")
    r = check(c.post(conns + "/hr-bot-api/test"), "connection test").json()
    print("connection test:", r["ok"], r["detail"])
    check(c.post(conns, json={"name": "groq-judge", "type": "openai_compatible", "description": "Judge for correctness",
                              "settings": {"base_url": "https://api.groq.com/openai/v1", "model": "openai/gpt-oss-120b"},
                              "secrets": {"api_key": "not-a-real-key"}}), "connection")


def crawl(c) -> dict[str, object]:
    """Every GET the dashboard makes, keyed exactly as the dashboard requests it."""
    out: dict[str, object] = {}

    def get(path: str):
        r = c.get(path)
        if r.status_code >= 500:
            raise SystemExit(f"{path}: HTTP {r.status_code} {r.text[:300]}")
        out[unquote(path)] = r
        try:
            return r.json() if r.status_code < 400 else None
        except ValueError:                  # text, markdown or JSON Lines
            return None

    for p in ("/healthz", "/api/v1/me", "/api/v1/audit", "/api/v1/monitoring", "/api/v1/monitoring/live?limit=25", "/api/v1/plugins",
              "/api/v1/workers", "/api/v1/projects", "/api/v1/connections/catalog"):
        get(p)
    me = c.get("/api/v1/me").json()
    for proj in me["projects"]:
        P = proj["id"]
        q = f"project={P}"
        runs = get(f"/api/v1/runs?{q}")["runs"]
        jobs = get(f"/api/v1/jobs?{q}")["jobs"]
        get(f"/api/v1/configs?{q}")
        for path in ("", "/keys", "/agreement", "/reviews/export", "/connections"):
            get(f"/api/v1/projects/{P}{path}")
        ids = [r["run_id"] for r in runs]
        for rid in ids:
            for path in ("", "/cases", "/reviews", "/artifacts/report.md", "/artifacts/access_report.json"):
                get(f"/api/v1/runs/{rid}{path}")
            get(f"/api/v1/projects/{P}/agreement?run_id={rid}")
            get(f"/api/v1/projects/{P}/reviews/export?run_id={rid}")
        scored = [r["run_id"] for r in runs if r.get("headline")]
        for a, b in itertools.permutations(scored, 2):
            get(f"/api/v1/compare?a={a}&b={b}")
        for j in jobs:
            get(f"/api/v1/jobs/{j['id']}")
        for ds in (get(f"/api/v1/projects/{P}/datasets") or {}).get("datasets", []):
            N = ds["name"]
            detail = get(f"/api/v1/projects/{P}/datasets/{N}") or {}
            vs = [str(v.get("version")) for v in detail.get("versions", [])]
            for v in vs:
                get(f"/api/v1/projects/{P}/datasets/{N}/versions/{v}")
            for a, b in itertools.permutations(vs, 2):
                get(f"/api/v1/projects/{P}/datasets/{N}/diff?a={a}&b={b}")
    return out


def write_site(out: Path, responses: dict) -> None:
    if out.exists():
        shutil.rmtree(out)
    api = out / "demo-api"
    api.mkdir(parents=True)
    manifest = {}
    for i, (key, r) in enumerate(sorted(responses.items())):
        ct = r.headers.get("content-type", "application/json")
        f = f"{i}.{'json' if 'json' in ct else 'txt'}"
        (api / f).write_bytes(r.content)
        manifest[key] = {"f": f, "s": r.status_code, "ct": ct}
    (api / "manifest.json").write_text(json.dumps(manifest, indent=0), encoding="utf-8")

    html = (ROOT / "zenspector" / "server" / "static" / "index.html").read_text(encoding="utf-8")
    if html.count("<head>") != 1 or html.count("</body>") != 1:
        raise SystemExit("index.html layout changed: cannot insert the demo shim")
    html = html.replace("<head>", "<head>\n" + SHIM, 1).replace("</body>", BANNER + "\n</body>", 1)
    (out / "index.html").write_text(html, encoding="utf-8")
    (out / ".nojekyll").write_text("", encoding="utf-8")
    print(f"wrote {out} ({len(manifest)} API responses)")


def build(out: Path) -> None:
    import yaml
    from starlette.testclient import TestClient

    from zenspector import audit
    from zenspector.server.app import create_app

    cases_path = ROOT / "examples" / "northwind_cases.jsonl"
    cases = [json.loads(line) for line in cases_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    work = Path(tempfile.mkdtemp(prefix="zenspector-pages-"))
    agents = [start_agent(1), start_agent(3)]
    try:
        configs = work / "configs"
        configs.mkdir()
        for (_, url), ver in zip(agents, ("v1", "v2")):
            (configs / f"hr-bot-{ver}.yaml").write_text(yaml.safe_dump(config("hr-bot", url, cases_path)),
                                                       encoding="utf-8")
        cfg = {"storage": {"type": "local", "root": str(work / "runs")}, "configs_dir": str(configs),
               "datasets_dir": str(work / "datasets"), "database": {"url": f"sqlite:///{(work / 'zenspector.db').as_posix()}"},
               "auth": {"mode": "none"},
               "workers": {"slots": 1, "lease_seconds": 60, "poll_seconds": 0.1, "drain_seconds": 0}}
        with TestClient(create_app(cfg)) as c:
            seed(c, cases)
            connect(c, agents[1][1])
        audit.configure_db(None)
        with TestClient(create_app(cfg, start_workers=False)) as c:     # no workers: this job stays queued
            r = check(c.post("/api/v1/runs", json={"config": "hr-bot-v1", "dataset": "hr-dev@v1"}), "run").json()
            check(c.post(f"/api/v1/jobs/{r['job']}/cancel"), "cancel")
            responses = crawl(c)
        audit.configure_db(None)
        write_site(out, responses)
    finally:
        for server, _ in agents:
            server.shutdown()
        shutil.rmtree(work, ignore_errors=True)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out", default="_site", help="output folder (default: _site)")
    build(Path(ap.parse_args(argv).out).resolve())
    return 0


if __name__ == "__main__":
    sys.exit(main())
