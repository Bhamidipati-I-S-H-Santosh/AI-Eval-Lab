# Software supply chain

What Zenspector does to let you trust the code and the container you run, and
how to check each piece yourself.

| Control | Tool | Where | Fails the build when |
|---|---|---|---|
| Python SBOM | `cyclonedx-py` (CycloneDX 1.6 JSON) | CI `python-deps`, local script | the tool errors |
| Dependency vulnerabilities | `pip-audit` | CI `python-deps`, local script | any known vulnerability in a resolved or installed package |
| SAST | `bandit` on `zenspector/` | CI `sast`, local script | a medium+ severity, medium+ confidence finding not in the triaged baseline |
| Secret scanning | `gitleaks` | CI `secret-scan` | a secret in the pushed / PR commits |
| Container SBOM | `syft` (`anchore/sbom-action`, CycloneDX JSON) | CI `image-scan`, `release` | the tool errors |
| Container vulnerabilities | Trivy | CI `image-scan` | a HIGH or CRITICAL finding that has a fix |
| Signing | cosign, keyless (GitHub OIDC -> Fulcio, logged in Rekor) | CI `release` (`v*` tags) | signing fails |
| SBOM attestation | `cosign attest --type cyclonedx` | CI `release` | attesting fails |
| Build provenance | `actions/attest-build-provenance` (SLSA provenance, pushed to the registry) | CI `release` | attesting fails |
| Verification | `cosign verify`, `cosign verify-attestation`, `gh attestation verify` | CI `verify`, by hand, admission control | identity, issuer or attestation do not match |
| Admission | Sigstore policy-controller or Kyverno | [`deploy/policies/`](../deploy/policies/) | an unsigned / wrongly signed image is deployed |

The workflow is [`.github/workflows/supply-chain.yml`](../.github/workflows/supply-chain.yml).
It runs on every push and pull request; the publish, sign and verify jobs run
only for tags matching `v*`, and only after every scan job has passed.

## Run it locally

What can run without Docker is wrapped in
[`scripts/supply_chain_check.py`](../scripts/supply_chain_check.py): the CI jobs
call the same script, so a local pass predicts the CI pass for these checks.

```bash
# 1. scanners in their own venv (keeps them out of the SBOM)
python -m venv .venv-security
.venv-security/bin/pip install -r requirements-security.txt        # Windows: .venv-security\Scripts\pip

# 2. run against the environment zenspector is installed in
.venv-security/bin/python scripts/supply_chain_check.py --env-python .venv/bin/python
```

| Option | Default | |
|---|---|---|
| `--env-python` | the interpreter running the script | environment described by the SBOM and audited as installed |
| `--requirements` | `requirements.txt requirements-ci.txt` | files pip-audit resolves |
| `--checks` | `sbom,pip-audit,bandit` | subset to run |
| `--out` | `results/supply-chain/` (git-ignored) | output directory |
| `--bandit-baseline` | `scripts/bandit_baseline.json` | triaged findings |
| `--no-installed-audit` | off | skip auditing the installed packages |

Outputs: `sbom-python.cdx.json`, `pip-audit-<source>.json`, `bandit.json` and a
`summary.json`. Exit code 0 = clean, 1 = findings, 2 = a tool is missing or failed.

### What each check does

**SBOM.** `cyclonedx-py environment <python>` lists every distribution installed
in the target environment, with versions, PURLs and licences, and takes the root
component from `pyproject.toml`. `--output-reproducible` keeps it diff-able.

**pip-audit.** Three sources:

- `requirements.txt` and `requirements-ci.txt`: pip-audit resolves each file in a
  throwaway environment (`pip install --dry-run`). These files use minimum
  versions (`>=`), not exact pins, so this audits what a **fresh install would
  get today**.
- the packages **actually installed** in `--env-python` (`pip-audit --path
  <site-packages> --skip-editable`). This catches stale environments, including
  the venv's own `pip` and `setuptools`.

pip-audit queries the PyPI advisory data (OSV-backed). Results for the name
`zenspector` are ignored: Zenspector is not published to PyPI (`Private :: Do Not
Upload`), so advisories under that name would describe someone else's code. The
name is unclaimed on PyPI today, but anyone could register it, which is a
dependency-confusion risk: always install Zenspector from this repository, a wheel
you built, or your private index, never with a bare `pip install zenspector` from
public PyPI. The container builds from source and is not affected.

**bandit.** Scans `zenspector/` and writes every finding to `bandit.json`. Only
findings of **medium or high severity and medium or high confidence** gate the
build; low-severity patterns (try/except/pass, `random` for sampling,
`subprocess` with fixed argument lists) are reported, not gated. Gated findings
that were triaged as false positives are listed in
[`scripts/bandit_baseline.json`](../scripts/bandit_baseline.json), each with
a reason. Matching is by file + test id + **count**, so a second issue of the same
kind in the same file fails the build even though line numbers are ignored.
`stale baseline entry` in the output means a triaged finding disappeared: delete
the entry. To accept a new finding, read the code, then add an entry with a
reason a reviewer can check.

### Steps that need Docker or CI

```bash
# image + SBOM + scan (Docker, syft, Trivy installed)
docker build -t zenspector:scan --build-arg EXTRAS="server,openai" .
syft zenspector:scan -o cyclonedx-json=sbom-image.cdx.json
trivy image --severity HIGH,CRITICAL --ignore-unfixed --exit-code 1 zenspector:scan

# secrets (gitleaks installed)
gitleaks git --log-opts="origin/main..HEAD"     # or: gitleaks dir .
```

## Signing and verification (release tags)

On `v*` tags the `release` job:

1. builds the image with OCI labels (`org.opencontainers.image.source`,
   `.revision` = commit SHA, `.version` = tag) and pushes it to
   `ghcr.io/<owner>/<repo>` (lower-cased), as a single manifest
   (BuildKit's own provenance/SBOM are turned off; the attestations below
   replace them);
2. signs the pushed **digest** with `cosign sign --yes`. No key exists: the job's
   GitHub OIDC token (`id-token: write`) is exchanged for a short-lived Fulcio
   certificate whose subject is the workflow identity, and the signature is
   recorded in the public Rekor transparency log;
3. generates a CycloneDX SBOM of the pushed image with syft and attaches it as a
   signed in-toto attestation (`cosign attest --type cyclonedx`);
4. creates SLSA build provenance with `actions/attest-build-provenance` and
   pushes it to the registry next to the image.

The `verify` job then checks, from a fresh runner:

```bash
cosign verify \
  --certificate-identity "https://github.com/<owner>/<repo>/.github/workflows/supply-chain.yml@refs/tags/<tag>" \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com  IMAGE@DIGEST
cosign verify-attestation --type cyclonedx  (same identity flags)  IMAGE@DIGEST
gh attestation verify oci://IMAGE@DIGEST --repo <owner>/<repo> --signer-workflow <owner>/<repo>/.github/workflows/supply-chain.yml
```

Pinning the identity to **this workflow file at this tag** means a signature made
by any other workflow, branch, fork or person does not verify. Manual
verification and the admission policies are described in
[`deploy/policies/README.md`](../deploy/policies/README.md).

## Hardening of the image

The [`Dockerfile`](../Dockerfile) builds in a separate stage, runs as the
non-root uid/gid 10001, applies Debian security updates at build time, and ships
**no `pip`** in the runtime image (removed from both the app venv and the base
interpreter), so a compromised process cannot install packages and scanners see
fewer stale tools. The Helm chart adds `runAsNonRoot`, a read-only root
filesystem, `allowPrivilegeEscalation: false`, all capabilities dropped and the
`RuntimeDefault` seccomp profile ([`deploy/helm/zenspector/values.yaml`](../deploy/helm/zenspector/values.yaml)).

Not done (deliberately, for now): pinning the base image by digest. It makes
builds reproducible but needs a bot (Dependabot / Renovate) to keep the digest
current, otherwise it freezes known CVEs in. Add it together with such a bot.

## Workflow security

- `permissions: {}` at the top; each job requests only what it needs. Only
  `release` can write (`packages`, `id-token`, `attestations`); `contents` is
  read-only everywhere. `tests/test_supply_chain.py` enforces this.
- Every third-party action is pinned to a full commit SHA, resolved from the
  release tag shown in the trailing comment and checked against that commit's
  `action.yml`. Update pins with Dependabot (`package-ecosystem: github-actions`)
  or Renovate so the SHA and the comment move together.
- `actions/checkout` runs with `persist-credentials: false`; no untrusted
  event fields (PR titles, branch names) are interpolated into shell steps.
- `gitleaks-action` needs a free `GITLEAKS_LICENSE` secret only if the
  repository belongs to an organization.

## Verification status

| Step | Status |
|---|---|
| `scripts/supply_chain_check.py` (SBOM, pip-audit, bandit) | Run locally on Windows / Python 3.11 against the development venv. |
| Workflow structure, permissions, pins, policies | `tests/test_supply_chain.py` (offline). |
| Container build, syft, Trivy, gitleaks, GHCR push, cosign sign / attest / verify, provenance, admission policies | **Not run yet.** Verified only by CI on the first push and the first `v*` tag (Docker, cosign, Trivy, syft and gitleaks were not available where this was written). Treat the first tagged release as the integration test. |
