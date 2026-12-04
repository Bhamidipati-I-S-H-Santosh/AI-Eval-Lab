"""The GitHub Pages demo build: real runs, a complete API snapshot, a read-only shim."""
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import build_pages_demo  # noqa: E402


def test_pages_demo_build_has_every_page_the_dashboard_reads(tmp_path):
    out = tmp_path / "site"
    build_pages_demo.build(out)

    html = (out / "index.html").read_text(encoding="utf-8")
    assert html.index("demo-api/") < html.index('fetch("/api/v1/me"')     # shim loads before the app
    assert "Read-only demo" in html and (out / ".nojekyll").exists()

    manifest = json.loads((out / "demo-api" / "manifest.json").read_text(encoding="utf-8"))
    body = lambda key: json.loads((out / "demo-api" / manifest[key]["f"]).read_text(encoding="utf-8"))  # noqa: E731
    assert all(e["s"] < 500 for e in manifest.values())
    for key in ("/healthz", "/api/v1/me", "/api/v1/audit", "/api/v1/plugins", "/api/v1/workers",
                "/api/v1/jobs?project=default", "/api/v1/projects/default/datasets"):
        assert manifest[key]["s"] == 200, key
    conns = {c["name"]: c for c in body("/api/v1/projects/default/connections")["connections"]}
    assert conns["hr-bot-api"]["last_test"]["ok"] and conns["hr-bot-api"]["secrets_set"] == ["token"]
    assert "demo-key" not in json.dumps(conns) and "not-a-real-key" not in json.dumps(conns)

    runs = body("/api/v1/runs?project=default")["runs"]
    assert sorted(r["status"] for r in runs) == ["cancelled", "complete", "complete", "complete"]
    scored = [r["run_id"] for r in runs if r.get("headline")]
    for rid in scored:
        assert manifest[f"/api/v1/runs/{rid}"]["s"] == 200
        assert body(f"/api/v1/runs/{rid}/cases")["cases"]
        assert manifest[f"/api/v1/runs/{rid}/artifacts/report.md"]["s"] == 200
    assert f"/api/v1/compare?a={scored[0]}&b={scored[1]}" in manifest

    # every GET path the dashboard builds is covered by the crawl (POST/PUT/DELETE are refused by the shim)
    ui = (ROOT / "zenspector" / "server" / "static" / "index.html").read_text(encoding="utf-8")
    calls = set(re.findall(r'api\(\s*[`"](/[a-z0-9/_.-]+)', ui))
    shapes = {re.sub(r"(?<=[a-z])\*$", "", re.sub(r"\$\{[^}]*\}", "*", re.sub(r"\$\{[^}]*$", "", c)).split("?")[0])
              for c in re.findall(r'api\(\s*[`"]([^`"]+)', ui)}     # "agreement${q}" -> "agreement"
    covered = {re.sub(r"/(hr-bot-[\w-]+|default|it-helpdesk|hr-dev|hr-blind|v\d+$|[0-9a-f-]{8,})(?=/|$)", "/*", k.split("?")[0])
               for k in manifest}
    writes = {"/api/v1/runs/*/resume", "/api/v1/jobs/*/cancel", "/api/v1/projects/*/keys/*",
              "/api/v1/projects/*/members", "/api/v1/projects/*/datasets/*/versions",
              "/api/v1/projects/*/connections/*", "/api/v1/projects/*/connections/*/test",
              "/api/v1/projects/*/connections/test"}
    missing = {s for s in shapes if s.rstrip("/") not in covered and s not in writes}
    assert calls and not missing, missing
