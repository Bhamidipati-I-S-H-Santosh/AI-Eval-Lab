# Deployment

The CLI, the CI templates, the server and the scheduled jobs all run the same
engine (`zenspector.runner`). Pick the shapes you need.

## 1. CLI on a workstation or build agent

```bash
pip install "zenspector[openai,server]"
zenspector run evals/hr-agent.yaml      # opens the dashboard on this run, live
zenspector ui                           # open the dashboard any time (http://127.0.0.1:8765)
zenspector ui --stop                    # stop a dashboard started in the background
```

On a workstation, `zenspector run` starts the local dashboard in the background
(bound to 127.0.0.1, no sign-in) if it isn't running, and opens your browser on
the run: progress updates live, and the report appears when scoring finishes.
It never opens in CI (`CI` env var), with `--no-ui`, or with `ZENSPECTOR_NO_UI=1`.

## 2. CI/CD quality gates

Templates in `deploy/ci/`: `github-actions.yml` (reusable workflow),
`azure-pipelines.yml`, `gitlab-ci.yml`, `Jenkinsfile`. Each:

1. installs Zenspector with the extras you name,
2. `zenspector validate` (prints where data will be sent),
3. `zenspector run` (fails on the config's threshold gates),
4. on pull/merge requests, downloads the last run from the main branch and runs
   `zenspector compare BASELINE NEW --fail-on-regression --metrics ...`, which
   fails **only on statistically significant regressions**, so a noisy
   one-case dip doesn't block a merge,
5. publishes `report.md` and the run directory as an artifact.

Use the platform's workload identity / OIDC federation (GitHub `id-token`,
Azure DevOps workload identity service connection, GitLab `id_tokens`) so no
cloud keys are stored in CI.

## 3. Server: API, OTLP receiver, dashboard

```bash
pip install "zenspector[server,openai]"
zenspector serve --config deploy/examples/server.yaml --host 0.0.0.0 --port 8080
```

| Endpoint | Role | Purpose |
|---|---|---|
| `GET /healthz`, `/readyz` | none | liveness / readiness (storage reachable) |
| `GET /` | signed in | dashboard: runs, reports, jobs, monitoring, plugins, audit |
| `GET /api/v1/runs`, `/runs/{id}`, `/runs/{id}/artifacts/{report.md,report.json,access_report.json,scores.jsonl,meta.json}` | viewer | results |
| `POST /api/v1/runs {"config": "<name>", "limit": n}` | runner | start a run of an admin-provided config |
| `POST /api/v1/runs/{id}/resume` | runner | continue an interrupted run |
| `DELETE /api/v1/runs/{id}` | admin | delete a run |
| `GET /api/v1/jobs`, `/jobs/{id}` | viewer | background run status |
| `GET /api/v1/datasets`, `PUT /api/v1/datasets/{name}` | viewer / runner | list; upload (validated, stored as `name@<hash>.jsonl`) |
| `POST /v1/traces` | ingest | OTLP/HTTP receiver (JSON or protobuf) |
| `GET /api/v1/monitoring` | viewer | monitoring windows and alerts |
| `GET /api/v1/audit` | admin | audit log and hash-chain check |
| `GET /api/v1/plugins`, `/configs`, `/me` | viewer | catalogue, startable configs, current identity |

**The API never accepts a config body.** Configs can name Python classes, so
accepting them over HTTP would allow code execution. Runs can only start
configs an administrator placed in `configs_dir`.

### Single sign-on

`auth.mode: oidc` works with any OpenID Connect provider:

| IdP | `issuer` | Roles claim |
|---|---|---|
| Microsoft Entra ID | `https://login.microsoftonline.com/<tenant>/v2.0` | `roles` (app roles) |
| Okta | `https://<org>.okta.com/oauth2/default` | `groups` |
| Google | `https://accounts.google.com` | none: use `default_role` + API keys for elevated roles |
| Keycloak / Auth0 / Ping | the realm / tenant issuer URL | configurable |

The dashboard uses the authorization-code flow with PKCE, state and nonce
checks; API clients send `Authorization: Bearer <access token>` (validated
against the IdP's JWKS: signature, issuer, audience, expiry). CI jobs and
OTLP exporters use API keys (`x-api-key`), stored only as SHA-256 hashes in
memory. `auth.mode: none` is refused on anything but localhost.

Register a redirect URI of `<public_url>/auth/callback` with the IdP.

## 4. Docker / docker-compose

```bash
docker build -t zenspector:0.3.0 --build-arg EXTRAS="server,openai,aws" .
docker compose -f deploy/docker-compose.yml up -d     # zenspector + OpenTelemetry Collector
```

## 5. Kubernetes (Helm)

```bash
kubectl create secret generic zenspector-secrets --from-env-file=zenspector.env   # or External Secrets / CSI driver
helm install zenspector deploy/helm/zenspector -f my-values.yaml
```

The chart: non-root, read-only root filesystem, all capabilities dropped,
seccomp `RuntimeDefault`, a NetworkPolicy (optional egress restriction),
workload-identity service account annotations (IRSA, Azure WI, GKE WI),
config checksums for rollouts, a PVC for local storage, a separately scaled
worker Deployment (`workers.replicaCount`), and CronJobs for `zenspector monitor`,
retention (`zenspector retention`) and optional nightly backups (`zenspector backup`).

## 6. Distributed runs

Jobs submitted to the server (dashboard, API) are spread over all workers by the
shared job queue, with failover: see [enterprise.md](enterprise.md). To split one
very large run across machines without the server, run shards against shared
storage:

```bash
zenspector prepare evals/big.yaml --run-id nightly-42                 # freezes the cases (incl. attack tokens)
zenspector run evals/big.yaml --run-id nightly-42 --shard 0/8 --no-score   # on 8 workers (k8s Job, CI matrix)
...
zenspector finalize nightly-42 --config evals/big.yaml                # merge, score, report, gate
```

Every case is assigned to exactly one shard by a stable hash; a failed worker
is simply re-run (finished cases are skipped).

## 7. Read-only public demo (GitHub Pages)

`.github/workflows/pages.yml` publishes a static, read-only copy of the dashboard on every
push to `main`. `scripts/build_pages_demo.py` runs real evaluations of the mock HR chatbot
(no LLM, no secrets) through an in-process server, saves every API response the dashboard
reads, and adds a small script that serves those files and refuses writes. Nothing from a
real deployment is published.

One-time setup: **Settings > Pages > Build and deployment > Source: GitHub Actions**.
Build it locally with `python scripts/build_pages_demo.py --out _site` and serve `_site/`
with any static file server.

## Scaling notes

- The job queue lives in the control-plane database. With the default SQLite
  file and local storage, run one host. For several API replicas and workers,
  use PostgreSQL (`database.url`) and shared result storage, then scale workers
  (`zenspector worker`, Helm `workers.replicaCount`). Operations (metrics, logs,
  backups, retention): [operations.md](operations.md).
- `run.concurrency` and `run.rate_limit` bound the load on the system under
  test; `budget` bounds spend per run.
