#!/usr/bin/env python3
"""Local supply-chain checks for Zenspector (no Docker needed).

  1. sbom       CycloneDX SBOM (JSON, spec 1.6) of an installed Python environment
  2. pip-audit  known vulnerabilities in requirements.txt, requirements-ci.txt and
                in the packages actually installed in that environment
  3. bandit     SAST on zenspector/, gated at medium severity + medium confidence,
                minus the triaged findings in scripts/bandit_baseline.json

The tools come from requirements-security.txt and are run with the interpreter
that runs this script, so install them in a separate virtualenv and point
--env-python at the Zenspector environment you want described:

  python -m venv .venv-security
  .venv-security/bin/pip install -r requirements-security.txt
  .venv-security/bin/python scripts/supply_chain_check.py --env-python .venv/bin/python

Outputs go to results/supply-chain/ (git-ignored). Exit code: 0 clean,
1 findings (vulnerabilities or new bandit issues), 2 a tool is missing or failed.
CI runs the same script (.github/workflows/supply-chain.yml), so a local pass
predicts the CI pass for these three checks.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess  # nosec B404 - runs fixed scanner commands, never a shell
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
CHECKS = ("sbom", "pip-audit", "bandit")
SEVERITY = {"UNDEFINED": 0, "LOW": 1, "MEDIUM": 2, "HIGH": 3}
TOOLS = {"sbom": "cyclonedx_py", "pip-audit": "pip_audit", "bandit": "bandit"}
# The project itself is not a PyPI dependency. A different, unrelated project
# named "zenspector" exists on PyPI, so pip-audit results for that name describe
# someone else's package and are ignored here (see docs/supply-chain.md).
LOCAL_PROJECTS = {"zenspector"}


def parse_args(argv=None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="supply_chain_check.py",
        description="Generate a CycloneDX SBOM, run pip-audit and bandit; exit non-zero on findings.",
        epilog="Exit codes: 0 clean, 1 findings, 2 tool missing or failed.")
    p.add_argument("--out", default=str(REPO / "results" / "supply-chain"),
                   help="output directory (default: results/supply-chain/, git-ignored)")
    p.add_argument("--env-python", default=sys.executable,
                   help="python interpreter of the environment to describe in the SBOM and to audit "
                        "(default: the interpreter running this script)")
    p.add_argument("--requirements", nargs="*",
                   default=[str(REPO / "requirements.txt"), str(REPO / "requirements-ci.txt")],
                   help="requirements files for pip-audit (default: requirements.txt requirements-ci.txt)")
    p.add_argument("--checks", default=",".join(CHECKS),
                   help=f"comma-separated subset of {', '.join(CHECKS)} (default: all)")
    p.add_argument("--bandit-target", default=str(REPO / "zenspector"), help="directory bandit scans")
    p.add_argument("--bandit-baseline", default=str(REPO / "scripts" / "bandit_baseline.json"),
                   help="triaged findings that do not fail the check ('' for none)")
    p.add_argument("--no-installed-audit", action="store_true",
                   help="skip auditing the packages installed in --env-python")
    a = p.parse_args(argv)
    # absolute (tools run with cwd=repo) but NOT resolve(): a venv python is a symlink on Linux
    a.env_python = os.path.abspath(a.env_python)
    a.checks = [c.strip() for c in a.checks.split(",") if c.strip()]
    bad = [c for c in a.checks if c not in CHECKS]
    if bad:
        p.error(f"unknown check(s): {', '.join(bad)}; choose from {', '.join(CHECKS)}")
    return a


def run(cmd: list[str], **kw) -> subprocess.CompletedProcess:
    print("  $ " + " ".join(cmd), flush=True)
    return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",  # nosec B603
                          cwd=REPO, check=False, **kw)


def tool_available(module: str) -> bool:
    import importlib.util
    return importlib.util.find_spec(module) is not None


def warn_if_tracked(out: Path) -> None:
    try:
        rel = out.resolve().relative_to(REPO)
    except ValueError:
        return  # outside the repository: nothing can be committed by accident
    r = subprocess.run(["git", "check-ignore", "-q", str(rel / "probe.json")],  # nosec B603 B607
                       cwd=REPO, capture_output=True, check=False)
    if r.returncode == 1:
        print(f"WARNING: {rel} is not git-ignored; scan outputs could be committed. "
              f"Add it to .gitignore.", file=sys.stderr)


# --------------------------------------------------------------------------- sbom
def check_sbom(a, out: Path) -> dict:
    target = a.env_python
    dest = out / "sbom-python.cdx.json"
    cmd = [sys.executable, "-m", "cyclonedx_py", "environment", "--of", "JSON", "--sv", "1.6",
           "--output-reproducible", "--mc-type", "application", "-o", str(dest)]
    if (REPO / "pyproject.toml").exists():
        cmd += ["--pyproject", str(REPO / "pyproject.toml")]
    dest.unlink(missing_ok=True)
    r = run(cmd + [target])
    if r.returncode != 0 or not dest.exists():
        return {"status": "error", "detail": (r.stderr or r.stdout).strip()[-2000:]}
    bom = json.loads(dest.read_text(encoding="utf-8"))
    comps = bom.get("components", [])
    note = None
    if os.path.normcase(target) == os.path.normcase(os.path.abspath(sys.executable)):
        note = ("SBOM describes the interpreter running the scanners (scanner packages included); "
                "pass --env-python <zenspector venv python> to describe only zenspector's environment")
    return {"status": "ok", "file": dest.name, "spec_version": bom.get("specVersion"),
            "components": len(comps), "environment": target, "note": note}


# ---------------------------------------------------------------------- pip-audit
def _audit(cmd: list[str], dest: Path) -> dict:
    dest.unlink(missing_ok=True)          # never read a stale report from an earlier run
    r = run(cmd + ["--progress-spinner", "off", "--desc", "on", "--aliases", "on", "-f", "json",
                   "-o", str(dest)])
    if not dest.exists() or dest.stat().st_size == 0:
        return {"status": "error", "detail": (r.stderr or r.stdout).strip()[-2000:]}
    data = json.loads(dest.read_text(encoding="utf-8"))
    deps = data.get("dependencies", [])
    found: dict[tuple, dict] = {}
    skipped, ignored = [], []
    for d in deps:
        if d.get("skip_reason"):
            skipped.append({"name": d["name"], "reason": d["skip_reason"]})
            continue
        if d["name"].lower() in LOCAL_PROJECTS:
            ignored.append(d["name"])
            continue
        for v in d.get("vulns", []):
            # the advisory feed can list the same id twice (e.g. fixed in "26.2" and "26.2.0")
            e = found.setdefault((d["name"], d.get("version"), v.get("id")),
                                 {"package": d["name"], "version": d.get("version"), "id": v.get("id"),
                                  "aliases": [], "fix_versions": []})
            e["aliases"] = sorted(set(e["aliases"]) | set(v.get("aliases", [])))
            e["fix_versions"] = sorted(set(e["fix_versions"]) | set(v.get("fix_versions", [])))
    vulns = list(found.values())
    return {"status": "findings" if vulns else "ok", "file": dest.name, "dependencies": len(deps),
            "vulnerabilities": vulns, "skipped": skipped, "ignored_local_project": ignored}


def check_pip_audit(a, out: Path) -> dict:
    results = {}
    for req in a.requirements:
        path = Path(req)
        if not path.exists():
            results[path.name] = {"status": "error", "detail": f"{req} not found"}
            continue
        # -r resolves the file in a throwaway venv (pip --dry-run), so ranges are
        # audited at the versions a fresh install would get today.
        results[path.name] = _audit([sys.executable, "-m", "pip_audit", "-r", str(path.resolve())],
                                    out / f"pip-audit-{path.stem}.json")
    if not a.no_installed_audit:
        r = run([a.env_python, "-c", "import sysconfig,json;p=sysconfig.get_paths();"
                                     "print(json.dumps(sorted({p['purelib'],p['platlib']})))"])
        if r.returncode != 0:
            results["installed"] = {"status": "error", "detail": r.stderr.strip()[-2000:]}
        else:
            cmd = [sys.executable, "-m", "pip_audit", "--skip-editable"]
            for sp in json.loads(r.stdout):
                cmd += ["--path", sp]
            results["installed"] = _audit(cmd, out / "pip-audit-installed.json")
            results["installed"]["environment"] = a.env_python
    statuses = {v["status"] for v in results.values()}
    status = "error" if "error" in statuses else "findings" if "findings" in statuses else "ok"
    return {"status": status, "sources": results}


# ------------------------------------------------------------------------- bandit
def load_baseline(path: str) -> tuple[dict, Counter, dict]:
    gate = {"min_severity": "MEDIUM", "min_confidence": "MEDIUM"}
    if not path:
        return gate, Counter(), {}
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    gate.update(data.get("gate") or {})
    allowed, reasons = Counter(), {}
    for e in data.get("accepted", []):
        if not e.get("reason"):
            raise ValueError(f"baseline entry without a reason: {e}")
        key = (e["file"].replace("\\", "/"), e["test_id"])
        allowed[key] += int(e.get("count", 1))
        reasons[key] = e["reason"]
    return gate, allowed, reasons


def check_bandit(a, out: Path) -> dict:
    dest = out / "bandit.json"
    dest.unlink(missing_ok=True)
    r = run([sys.executable, "-m", "bandit", "-r", str(Path(a.bandit_target).resolve()), "-f", "json",
             "-o", str(dest), "-q"])
    if not dest.exists():
        return {"status": "error", "detail": (r.stderr or r.stdout).strip()[-2000:]}
    data = json.loads(dest.read_text(encoding="utf-8"))
    if data.get("errors"):
        return {"status": "error", "detail": f"bandit could not scan: {data['errors'][:5]}"}
    gate, allowed, reasons = load_baseline(a.bandit_baseline)
    min_sev, min_conf = SEVERITY[gate["min_severity"].upper()], SEVERITY[gate["min_confidence"].upper()]

    def rel(f: str) -> str:
        try:
            return Path(f).resolve().relative_to(REPO).as_posix()
        except ValueError:
            return Path(f).as_posix()

    results = data.get("results", [])
    gated = [i for i in results
             if SEVERITY[i["issue_severity"]] >= min_sev and SEVERITY[i["issue_confidence"]] >= min_conf]
    found = Counter((rel(i["filename"]), i["test_id"]) for i in gated)
    new = []
    for key, n in sorted(found.items()):
        if n > allowed.get(key, 0):
            for i in gated:
                if (rel(i["filename"]), i["test_id"]) == key:
                    new.append({"file": key[0], "line": i["line_number"], "test_id": i["test_id"],
                                "severity": i["issue_severity"], "confidence": i["issue_confidence"],
                                "issue": i["issue_text"],
                                "baselined_in_file": allowed.get(key, 0), "found_in_file": n})
    stale = sorted(f"{f}:{t}" for (f, t) in allowed if (f, t) not in found)
    by_sev = Counter(i["issue_severity"] for i in results)
    return {"status": "findings" if new else "ok", "file": dest.name,
            "gate": f"severity>={gate['min_severity']} and confidence>={gate['min_confidence']}",
            "all_issues_by_severity": dict(by_sev), "gated_issues": len(gated),
            "accepted_by_baseline": sum(min(n, allowed.get(k, 0)) for k, n in found.items()),
            "new_issues": new, "stale_baseline_entries": stale,
            "loc_scanned": data.get("metrics", {}).get("_totals", {}).get("loc")}


# ---------------------------------------------------------------------- reporting
def print_summary(summary: dict) -> None:
    print("\n==== supply-chain summary ====")
    for name, res in summary["checks"].items():
        print(f"[{res['status'].upper():8}] {name}")
        if res["status"] == "error":
            print("    " + str(res.get("detail", "")).replace("\n", "\n    "))
        if name == "sbom" and res["status"] == "ok":
            print(f"    {res['components']} components, CycloneDX {res['spec_version']} -> {res['file']}")
            if res.get("note"):
                print(f"    note: {res['note']}")
        if name == "pip-audit":
            for src, s in res.get("sources", {}).items():
                if s["status"] == "error":
                    print(f"    {src}: ERROR {s.get('detail', '')[:300]}")
                    continue
                print(f"    {src}: {s['dependencies']} dependencies, {len(s['vulnerabilities'])} known "
                      f"vulnerabilities, {len(s['skipped'])} skipped")
                for v in s["vulnerabilities"]:
                    fix = ", ".join(v["fix_versions"]) or "no fix released"
                    print(f"      {v['package']} {v['version']}: {v['id']} "
                          f"({', '.join(v['aliases']) or '-'}) -> fixed in {fix}")
        if name == "bandit" and res["status"] in ("ok", "findings"):
            print(f"    all issues {res['all_issues_by_severity']}; gate {res['gate']}: "
                  f"{res['gated_issues']} gated, {res['accepted_by_baseline']} accepted by baseline, "
                  f"{len(res['new_issues'])} new")
            for i in res["new_issues"]:
                print(f"      {i['file']}:{i['line']} {i['test_id']} [{i['severity']}/{i['confidence']}] {i['issue']}")
            for s in res["stale_baseline_entries"]:
                print(f"      stale baseline entry (no longer found): {s}")
    print(f"overall: {summary['overall'].upper()}  (outputs in {summary['out']})")


def main(argv=None) -> int:
    a = parse_args(argv)
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    warn_if_tracked(out)
    missing = [c for c in a.checks if not tool_available(TOOLS[c])]
    if missing:
        print(f"Missing tools for: {', '.join(missing)}. Install them with\n"
              f"  {sys.executable} -m pip install -r requirements-security.txt", file=sys.stderr)
        return 2
    summary = {"generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
               "out": str(out), "checks": {}}
    runners = {"sbom": check_sbom, "pip-audit": check_pip_audit, "bandit": check_bandit}
    for name in a.checks:
        print(f"\n--> {name}", flush=True)
        try:
            summary["checks"][name] = runners[name](a, out)
        except Exception as e:  # a broken tool must fail loudly, not pass silently
            summary["checks"][name] = {"status": "error", "detail": f"{type(e).__name__}: {e}"}
    statuses = {r["status"] for r in summary["checks"].values()}
    summary["overall"] = "error" if "error" in statuses else "findings" if "findings" in statuses else "ok"
    (out / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print_summary(summary)
    return {"ok": 0, "findings": 1, "error": 2}[summary["overall"]]


if __name__ == "__main__":
    if os.name == "nt":
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main())
