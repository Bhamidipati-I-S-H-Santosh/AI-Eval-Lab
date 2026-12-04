# Enterprise control plane (0.3.0)

This page covers durable distributed jobs, projects and access, dataset
versioning and blind-set protection, human review and judge reliability, and
the shared audit trail. All of it lives in one **control-plane database**:

```yaml
# server.yaml
database:
  url: ${secret:zenspector-db-url}     # postgresql://user:pass@host:5432/zenspector  (several servers)
                                    # sqlite:////data/runs/_platform/zenspector.db (one host; the default)
workers: {enabled: true, slots: 2, lease_seconds: 60, drain_seconds: 60, max_attempts: 3}
review: {threshold: 0.5, min_n: 20}
```

Tables are created and migrated automatically (`schema_migrations`). Several
servers may start at once; migrations run under a database lock.

**Safety guard.** A PostgreSQL URL pointing at `localhost:5432` is refused
unless `ZENSPECTOR_ALLOW_LOCAL_5432=1`. Developer machines often run an unrelated
PostgreSQL there, and Zenspector must never create its tables in it by accident.
`deploy/docker-compose.yml` publishes the platform's own database on host port 5433.

## 1. Distributed jobs

| | |
|---|---|
| Queue | `jobs` table, shared by every API server and worker |
| Claiming | atomic: `SELECT … FOR UPDATE SKIP LOCKED` (PostgreSQL) or the SQLite write lock; two workers never take the same job |
| Leases | a claim grants a lease (`lease_seconds`), renewed by heartbeats every lease/3 |
| Fencing | every claim gets a new lease token; heartbeats, progress and the final status are written only with the current token, so a worker that lost its lease cannot overwrite the job and is told to stop |
| Failover | when a worker dies, its lease runs out and any other worker reclaims the job and **resumes** the run: finished cases are kept in the run's storage, only unfinished ones run again |
| Retry limit | a job reclaimed `max_attempts` times is failed as *abandoned* (a job that crashes its worker cannot loop forever) |
| Graceful shutdown | SIGTERM / Ctrl+C: stop claiming; running jobs get `drain_seconds` to finish; the rest stop between cases and are **handed back** to the queue (not counted as a failed attempt) |
| Cancel | `POST /api/v1/jobs/{id}/cancel`: queued jobs are cancelled at once and listed as *Cancelled* in Runs and Jobs; a running job sees the request at its next heartbeat (lease/3, 20 s by default) and stops between cases (results so far are kept; the run can be resumed). A job that finishes before its next heartbeat completes normally |
| Priority | `priority` −10…10 on `POST /api/v1/runs`; higher runs first |
| History | `job_events`: submitted, claimed, reclaimed (from which worker), released, finished / failed / cancelled / abandoned |

Run workers inside the API (`workers.enabled: true`, default) and/or as
separate processes, scaled independently:

```bash
python -m zenspector worker --config server.yaml --slots 4        # drains on Ctrl+C / SIGTERM
```

Helm: `workers.replicaCount` (a Deployment plus a PodDisruptionBudget;
`terminationGracePeriodSeconds` = drain + 30 s). Compose:
`docker compose up -d --scale worker=3`. The dashboard's **Workers** page
(admins) lists every worker with its heartbeat; **Jobs** shows each job's
worker, attempt, progress and timeline.

**Delivery guarantee.** Each job runs to completion exactly once. Each case
runs *at least* once: cases that were in flight when a worker died run again
after failover, and their records are de-duplicated by (case, repeat), so the
report counts each case once. Expect a few repeated agent calls per failover.

**Several hosts** need shared result storage (`storage: {type: postgres | s3 |
azure_blob | gcs}`, or one shared volume): a worker resuming a run started
elsewhere reads its cases and finished results from there. The control-plane
database alone is not enough.

Verified by `tests/test_control_plane.py` on SQLite and PostgreSQL: atomic
claims under 8 competing threads, lease expiry and fencing, abandonment,
cancel, graceful hand-back, three worker **processes** sharing one queue with
no job run twice, and a worker **killed** mid-run (hard kill) whose job another
process resumes without re-running finished cases. See also
[benchmarks.md](benchmarks.md).

## 2. Human review and judge reliability

In a run's **Cases** tab, a reviewer (project role `reviewer` or higher) opens
an answer and marks each judge or rule score **Pass** or **Fail**, with a
comment. The judge's score is read from the run on the server, not taken from
the browser. Reviews are append-only: a new verdict by the same reviewer on
the same item supersedes the old one, and both stay in the history.

**Judge reliability** (per project, optionally per run) reports for every metric:

| Field | Meaning |
|---|---|
| n | reviewed items that have a judge score (each reviewer's latest verdict counts) |
| Agreement | share where judge and human agree on pass/fail (score ≥ threshold), with a 95 % Wilson interval |
| Cohen's κ | agreement corrected for chance; ≥ 0.6 substantial, ≥ 0.8 almost perfect |
| MAE, bias | mean \|judge − human\|; mean (judge − human): positive = judge too lenient |
| Too lenient / too strict | judge pass & human fail / judge fail & human pass |
| Judge → human mean | the metric as the judge scored it vs with human corrections |
| Reliability | *reliable* (n ≥ min_n, κ ≥ 0.6, agreement ≥ 0.8), *unreliable*, or *need more reviews* |
| Reviewer agreement | pairwise agreement between reviewers on the same items (label quality) |
| By run | agreement per run over time, for tracking calibration |

The largest disagreements are listed first. **Export calibration set**
(`GET /api/v1/projects/{p}/reviews/export`) downloads every reviewed item with
its question, answer, judge score, human score and comment, for re-prompting,
few-shot examples or replacing the judge. Reviews of blind runs are visible to
maintainers only.

## 3. Projects and access

Every run, job, dataset, review, config and project API key belongs to a
project. Configs: `<configs_dir>/<project>/<name>.yaml` (the `default` project
also sees `<configs_dir>/*.yaml`, so 0.2 layouts keep working).

| Project role | Can |
|---|---|
| viewer | read runs, reports, non-blind datasets, review results |
| reviewer | + submit reviews |
| runner | + start, resume and cancel runs; add dev and validation dataset versions |
| maintainer | + blind datasets (read, add versions, policy); project API keys; delete runs |
| owner | + manage members |

A principal's role in a project comes from, highest first: platform `admin`
(owner everywhere); a **project API key** (that project only); membership by
**user** name; membership by **IdP group** (`auth.oidc.groups_claim`, e.g.
Entra ID or Okta groups); the platform roles `viewer`/`runner`, which apply to
the `default` project only.

- People cannot see projects they don't belong to: other projects' runs, jobs
  and datasets answer *404 not found*, not *403*.
- Nobody can grant a role, or create a key, above their own role, and a
  project keeps at least one owner.
- Project API keys (`ek_…`) are random, shown once, stored as SHA-256, and can
  expire and be revoked; `last_used_at` is tracked.
- Archived projects are read-only.
- Platform admins create projects (`POST /api/v1/projects`) and see every
  project, the Workers page and the full audit log. Owners see their project's
  audit events (`GET /api/v1/projects/{p}/audit`).

API: `GET/POST /api/v1/projects`, `GET/PATCH /api/v1/projects/{p}`,
`PUT/DELETE …/members`, `GET/POST …/keys`, `DELETE …/keys/{id}`. Every change
is in the audit log (`project.created`, `project.member.set`,
`project.member.removed`, `project.key.created`, `project.key.revoked`).

## 4. Datasets, versions and blind sets

| | |
|---|---|
| Splits | `dev` (tuning), `validation` (choosing between versions), `blind` (final held-out measurement) |
| Versions | immutable, numbered v1, v2, …; each stores content, SHA-256, parent version, note, author, time. Identical content returns the existing version |
| Traceability | every run records `project`, `dataset`, `dataset_version`, split and SHA-256 (run registry + `meta.json`), and freezes its own copy of the cases (`cases.jsonl`, `dataset_sha256`) |
| History | `dataset_events`: created, version-added, policy-changed (who, when, what) plus audit events; **diff** between versions (ids added / removed / changed) |
| Blind protection | blind sets are always protected and cannot be moved to another split. Anyone in the project may *run* them and see aggregate scores; questions, answers, per-case results, `report.md` and reviews are visible to maintainers only. Every maintainer view is audited (`dataset.blind.read`, `dataset.blind.viewed`) |
| Anti-tuning limit | `max_runs_per_version`: further runs on that version are refused (409), so the blind score cannot be hill-climbed by re-running; the limit check and the run reservation happen in one transaction |
| Leakage check | every question is normalized (Unicode, case, punctuation, spacing) and fingerprinted. A version whose questions appear in another split of the same project is rejected (409). Only counts are reported, so the check can't be used to discover blind questions |

API: `GET/POST /api/v1/projects/{p}/datasets`, `GET/PATCH …/datasets/{name}`,
`PUT …/datasets/{name}/versions` (JSONL body, `?note=`),
`GET …/versions/{v|latest}`, `GET …/diff?a=v1&b=v2`; start a run on a version
with `POST /api/v1/runs {"project", "config", "dataset": "name@v3"}`.

**Limits, stated plainly.** The leakage check catches the same question
however it is cased, punctuated or spaced. It does not catch paraphrases. The
0.2 endpoint `PUT /api/v1/datasets/{name}` still writes files and also
registers a dev version in the `default` project.

## 5. Audit trail

With a control-plane database, audit events go to its `audit_events` table:
one hash chain shared by every server and worker. Appends are serialized by a
database lock; `python -m zenspector audit-verify --db URL` and the Audit page
check the chain. Without a database, the file log works as before.

## Operations

| Task | How |
|---|---|
| Scale execution | add workers (`--scale worker=N`, `workers.replicaCount`) |
| Deploy without dropping runs | rolling restart: each pod drains, unfinished jobs go back to the queue |
| A worker host died | nothing to do: its jobs are reclaimed after `lease_seconds` (shown as *failover* in Jobs) |
| Stop a run | Cancel in the run page or Jobs; resume later with Resume |
| Health | `/readyz` checks storage and the database (latency, schema version, queue counts) |
| Back up | the control-plane database (PostgreSQL backups / PITR) and the result storage |
