"""Offline checks for the supply-chain workflow, admission policies, the local
scanner script and the hardened Dockerfile. No network, Docker or scanners."""
from __future__ import annotations

import importlib.util
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = ROOT / ".github" / "workflows" / "supply-chain.yml"
POLICIES = ROOT / "deploy" / "policies"
SCRIPT = ROOT / "scripts" / "supply_chain_check.py"
BASELINE = ROOT / "scripts" / "bandit_baseline.json"
WORKFLOW_IDENTITY = "Bhamidipati-I-S-H-Santosh/AI-Eval-Lab/.github/workflows/supply-chain.yml"

# Write scopes a job may hold, and only in the release job.
RELEASE_WRITES = {"packages", "id-token", "attestations"}


@pytest.fixture(scope="module")
def wf() -> dict:
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))


def _steps(job: dict) -> list[dict]:
    return job.get("steps", [])


def _runs(job: dict) -> str:
    return "\n".join(s.get("run", "") for s in _steps(job))


# ------------------------------------------------------------------ workflow
def test_workflow_parses_and_triggers(wf):
    on = wf.get("on", wf.get(True))          # PyYAML reads a bare `on` key as True
    assert "pull_request" in on
    assert "v*" in on["push"]["tags"]


def test_least_privilege_permissions(wf):
    assert wf["permissions"] == {}, "workflow default must grant nothing"
    for name, job in wf["jobs"].items():
        perms = job.get("permissions")
        assert isinstance(perms, dict), f"{name}: every job must declare its own permissions"
        assert perms.get("contents") in ("read", None), f"{name}: contents must not be writable"
        writes = {k for k, v in perms.items() if v == "write"}
        if name == "release":
            assert writes == RELEASE_WRITES
        else:
            assert not writes, f"{name} must be read-only, has write on {writes}"


def test_signing_job_has_oidc_and_runs_only_on_tags(wf):
    signing = [n for n, j in wf["jobs"].items() if "cosign sign" in _runs(j) or "cosign attest" in _runs(j)]
    assert signing == ["release"]
    rel = wf["jobs"]["release"]
    assert rel["permissions"]["id-token"] == "write"
    assert "refs/tags/v" in rel["if"]
    assert set(rel["needs"]) >= {"python-deps", "sast", "secret-scan", "image-scan"}, \
        "nothing is published unless every scan passed"
    uses = [s.get("uses", "") for s in _steps(rel)]
    assert any(u.startswith("actions/attest-build-provenance@") for u in uses)
    prov = next(s for s in _steps(rel) if s.get("uses", "").startswith("actions/attest-build-provenance@"))
    assert prov["with"]["push-to-registry"] is True


def test_verify_checks_identity_and_issuer(wf):
    job = wf["jobs"]["verify"]
    assert job["needs"] == "release"
    assert job["env"]["ISSUER"] == "https://token.actions.githubusercontent.com"
    assert ".github/workflows/supply-chain.yml@${{ github.ref }}" in job["env"]["IDENTITY"]
    runs = _runs(job)
    assert re.search(r"cosign verify --certificate-identity \"\$IDENTITY\" --certificate-oidc-issuer \"\$ISSUER\"", runs)
    assert "verify-attestation --type cyclonedx" in runs
    assert "gh attestation verify" in runs


def test_scanners_are_configured_to_fail(wf):
    jobs = wf["jobs"]
    trivy = next(s for s in _steps(jobs["image-scan"]) if s.get("uses", "").startswith("aquasecurity/trivy-action@"))
    assert trivy["with"]["exit-code"] == "1"
    assert trivy["with"]["severity"] == "HIGH,CRITICAL"
    assert trivy["with"]["ignore-unfixed"] is True
    syft = next(s for s in _steps(jobs["image-scan"]) if s.get("uses", "").startswith("anchore/sbom-action@"))
    assert syft["with"]["format"] == "cyclonedx-json"
    assert "--checks sbom,pip-audit" in _runs(jobs["python-deps"])
    assert "--checks bandit" in _runs(jobs["sast"])
    assert any(s.get("uses", "").startswith("gitleaks/gitleaks-action@") for s in _steps(jobs["secret-scan"]))


def test_actions_are_pinned_to_full_commit_shas(wf):
    for name, job in wf["jobs"].items():
        for s in _steps(job):
            if "uses" in s:
                assert re.fullmatch(r"[\w.-]+/[\w.-]+@[0-9a-f]{40}", s["uses"]), f"{name}: {s['uses']} not SHA-pinned"
    # every pin documents its tag in a trailing comment
    for line in WORKFLOW.read_text(encoding="utf-8").splitlines():
        if re.search(r"uses: \S+@[0-9a-f]{40}", line):
            assert re.search(r"# v\d", line), line


def test_no_untrusted_input_interpolated_into_shell(wf):
    # PR titles/branch names in run: blocks would allow script injection
    risky = ("github.event.pull_request", "github.head_ref", "github.event.head_commit")
    for name, job in wf["jobs"].items():
        for r in (s.get("run", "") for s in _steps(job)):
            assert not any(x in r for x in risky), f"{name}: untrusted context in run:"


# ------------------------------------------------------------------ policies
def test_policy_files_parse_and_pin_the_release_identity():
    files = sorted(POLICIES.glob("*.yaml"))
    assert {f.name for f in files} == {"sigstore-cluster-image-policy.yaml", "kyverno-verify-images.yaml"}
    docs = {f.name: [d for d in yaml.safe_load_all(f.read_text(encoding="utf-8")) if d] for f in files}

    (cip,) = docs["sigstore-cluster-image-policy.yaml"]
    assert cip["apiVersion"] == "policy.sigstore.dev/v1beta1" and cip["kind"] == "ClusterImagePolicy"
    auth = cip["spec"]["authorities"][0]
    ident = auth["keyless"]["identities"][0]
    assert ident["issuer"] == "https://token.actions.githubusercontent.com"
    rx = re.compile(ident["subjectRegExp"])
    assert rx.match(f"https://github.com/{WORKFLOW_IDENTITY}@refs/tags/v0.3.0")
    assert not rx.match(f"https://github.com/{WORKFLOW_IDENTITY}@refs/heads/main")
    assert not rx.match("https://github.com/someone/fork/.github/workflows/supply-chain.yml@refs/tags/v0.3.0")
    assert auth["attestations"][0]["predicateType"] == "cyclonedx"

    (kp,) = docs["kyverno-verify-images.yaml"]
    assert kp["apiVersion"] == "kyverno.io/v1" and kp["kind"] == "ClusterPolicy"
    vi = kp["spec"]["rules"][0]["verifyImages"][0]
    assert vi["failureAction"] == "Enforce" and vi["required"] is True and vi["mutateDigest"] is True
    keyless = vi["attestors"][0]["entries"][0]["keyless"]
    assert keyless["issuer"] == "https://token.actions.githubusercontent.com"
    assert keyless["subject"] == f"https://github.com/{WORKFLOW_IDENTITY}@refs/tags/v*"
    assert vi["attestations"][0]["type"] == "https://cyclonedx.org/bom"

    # both policies cover the image name the workflow pushes (lower-cased repo)
    assert cip["spec"]["images"][0]["glob"].startswith("ghcr.io/bhamidipati-i-s-h-santosh/ai-eval-lab")
    assert vi["imageReferences"][0].startswith("ghcr.io/bhamidipati-i-s-h-santosh/ai-eval-lab")


# ------------------------------------------------------------------ script
def test_script_help_works():
    r = subprocess.run([sys.executable, str(SCRIPT), "--help"], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    for flag in ("--out", "--env-python", "--requirements", "--checks", "--bandit-baseline"):
        assert flag in r.stdout


def test_script_rejects_unknown_check():
    r = subprocess.run([sys.executable, str(SCRIPT), "--checks", "nope"], capture_output=True, text=True, timeout=60)
    assert r.returncode == 2 and "unknown check" in r.stderr


def _load_script():
    spec = importlib.util.spec_from_file_location("supply_chain_check", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_bandit_baseline_entries_have_reasons():
    data = json.loads(BASELINE.read_text(encoding="utf-8"))
    assert data["gate"] == {"min_severity": "MEDIUM", "min_confidence": "MEDIUM"}
    for e in data["accepted"]:
        assert e["file"].startswith("zenspector/") and re.fullmatch(r"B\d{3}", e["test_id"])
        assert len(e["reason"]) > 30


def test_bandit_gate_counts_per_file_and_ignores_low_findings(tmp_path, monkeypatch):
    """A second finding of a baselined type in the same file must fail; LOW and
    low-confidence findings must not."""
    mod = _load_script()
    target = mod.REPO / "zenspector" / "embeddings.py"

    def issue(test_id, sev="HIGH", conf="HIGH", line=1):
        return {"filename": str(target), "test_id": test_id, "issue_severity": sev,
                "issue_confidence": conf, "line_number": line, "issue_text": "x"}

    def fake_bandit(results):
        def run(cmd, **kw):
            Path(cmd[cmd.index("-o") + 1]).write_text(json.dumps({"errors": [], "results": results,
                                                                 "metrics": {"_totals": {"loc": 1}}}))
            return subprocess.CompletedProcess(cmd, 1, "", "")
        return run

    baseline = tmp_path / "b.json"
    baseline.write_text(json.dumps({"accepted": [
        {"file": "zenspector/embeddings.py", "test_id": "B324", "count": 1, "reason": "feature hashing"}]}))
    args = mod.parse_args(["--checks", "bandit", "--bandit-baseline", str(baseline), "--out", str(tmp_path)])

    monkeypatch.setattr(mod, "run", fake_bandit([issue("B324"), issue("B110", "LOW"), issue("B608", "MEDIUM", "LOW")]))
    res = mod.check_bandit(args, tmp_path)
    assert res["status"] == "ok" and res["accepted_by_baseline"] == 1 and res["gated_issues"] == 1

    monkeypatch.setattr(mod, "run", fake_bandit([issue("B324", line=1), issue("B324", line=9)]))
    res = mod.check_bandit(args, tmp_path)
    assert res["status"] == "findings" and len(res["new_issues"]) == 2   # cannot tell which one is new

    baseline.write_text(json.dumps({"accepted": [{"file": "zenspector/embeddings.py", "test_id": "B324"}]}))
    with pytest.raises(ValueError, match="reason"):
        mod.check_bandit(args, tmp_path)


def test_pip_audit_ignores_the_unrelated_pypi_zenspector_and_dedupes(tmp_path, monkeypatch):
    mod = _load_script()
    report = {"dependencies": [
        {"name": "zenspector", "version": "0.2.0", "vulns": [{"id": "X-1", "fix_versions": ["9"]}]},
        {"name": "pip", "version": "24.0", "vulns": [
            {"id": "PYSEC-1", "aliases": ["CVE-1"], "fix_versions": ["26.2"]},
            {"id": "PYSEC-1", "aliases": ["GHSA-1"], "fix_versions": ["26.2.0"]}]},
        {"name": "local-thing", "skip_reason": "not on PyPI"}]}

    def run(cmd, **kw):
        Path(cmd[cmd.index("-o") + 1]).write_text(json.dumps(report))
        return subprocess.CompletedProcess(cmd, 1, "", "")

    monkeypatch.setattr(mod, "run", run)
    res = mod._audit(["pip-audit"], tmp_path / "a.json")
    assert res["status"] == "findings" and res["ignored_local_project"] == ["zenspector"]
    (v,) = res["vulnerabilities"]
    assert v["package"] == "pip" and v["aliases"] == ["CVE-1", "GHSA-1"] and v["fix_versions"] == ["26.2", "26.2.0"]
    assert res["skipped"] == [{"name": "local-thing", "reason": "not on PyPI"}]


def test_requirements_security_pins_exact_versions():
    lines = [ln.split("#")[0].strip() for ln in (ROOT / "requirements-security.txt").read_text().splitlines()]
    pins = [ln for ln in lines if ln]
    assert {p.split("==")[0] for p in pins} == {"pip-audit", "bandit", "cyclonedx-bom"}
    assert all(re.fullmatch(r"[\w-]+==\d+(\.\d+)+", p) for p in pins)


def test_scan_output_dir_is_git_ignored():
    assert "results/supply-chain/" in (ROOT / ".gitignore").read_text().splitlines()


# ------------------------------------------------------------------ Dockerfile
def test_dockerfile_keeps_contract_with_eval_container_job():
    df = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "ARG PYTHON_VERSION=3.12" in df and 'ARG EXTRAS="server,openai"' in df
    assert "--uid 10001" in df and "USER 10001:10001" in df
    assert 'ENTRYPOINT ["zenspector"]' in df and "EXPOSE 8080" in df and "/healthz" in df
    for label in ("source", "revision", "version"):
        assert f"org.opencontainers.image.{label}=" in df
