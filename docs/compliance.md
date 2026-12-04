# Enterprise security controls and compliance readiness

> **Readiness, not certification.** Zenspector is not SOC 2 audited and not ISO/IEC
> 27001 certified, and installing it does not make an organization compliant.
> This page maps zenspector's **product capabilities** to SOC 2 Trust Services
> Criteria (2017 TSC) and, where the fit is clear, to ISO/IEC 27001:2022 Annex A,
> so a customer's auditor can see which control activities Zenspector supports and
> where the evidence lives. Auditors test how *your* deployment operates over a
> period; the shared-responsibility table below shows what remains yours.

Every claim below points at code, a test, or a CI job in this repository. An
ISO column cell is left as "-" where no Annex A control maps cleanly.
Related pages: [security.md](security.md) (how to configure the controls),
[supply-chain.md](supply-chain.md) (SBOM, scanning, signing),
[verification-status.md](verification-status.md) (what is tested live vs with fakes).

## Controls matrix

### CC6 Logical and physical access

| TSC | Control | Implementation | Evidence | ISO 27001:2022 |
|---|---|---|---|---|
| CC6.1, CC6.2 | Users authenticate through the customer's IdP (OIDC) | JWT validated for signature (JWKS, one refetch on unknown `kid` for key rotation), issuer, audience, expiry; allowed algorithms are an explicit RS/ES/PS list. Browser sign-in is authorization code + **PKCE (S256)** with `state` (constant-time compare) and `nonce`. | `zenspector/server/auth.py` (`OidcVerifier.verify`, `login_url`, `complete_login`); tests `test_oidc_bearer_tokens`, `test_oidc_login_flow_checks_state_and_nonce` (`tests/test_server.py`) | 5.16, 5.17, 8.5 |
| CC6.1 | Machine credentials are not stored in clear | API keys must be >= 16 chars, come from secret references, and are kept in memory **only as SHA-256 hashes**; lookups hash the presented key. | `zenspector/server/auth.py` (`Authenticator.__init__`, `authenticate`); `test_rbac_and_full_run_lifecycle` | 5.17 |
| CC6.3 | Role-based, least-privilege authorization | Four roles with fixed permission sets: `viewer` (read), `ingest` (traces only), `runner` (+ runs, datasets), `admin` (+ delete, audit). Every route except `/healthz`, `/readyz` goes through `guarded(perm)`; IdP groups map to roles via `role_map`, unmapped users get `default_role`. | `zenspector/server/auth.py` (`PERMISSIONS`, `Principal.require`); `zenspector/server/app.py` (`guarded`); tests `test_health_is_public_everything_else_needs_auth`, `test_rbac_and_full_run_lifecycle`, `test_otlp_receiver_json_and_protobuf_and_roles` | 5.15, 5.18, 8.2, 8.3 |
| CC6.1 | Session management | Signed session cookie; with OIDC a `session_secret` >= 32 chars is mandatory (startup fails otherwise); `HttpOnly`, `SameSite=Lax`, `Secure` when `public_url` is https, 8 h lifetime. | `zenspector/server/app.py` (`create_app`, `SessionMiddleware` setup); `test_oidc_requires_session_secret_and_none_mode_is_local_only` | 8.5 |
| CC6.1 | No unauthenticated network exposure | `auth.mode: none` refuses to listen on anything but localhost. | `zenspector/server/app.py` (`serve`); same test as above | 8.5 |
| CC6.1 | Secrets kept out of config and logs | `${secret:NAME}` references resolved at runtime from Azure Key Vault, AWS Secrets Manager, GCP Secret Manager, HashiCorp Vault or env; values cached in memory only and masked in logs/reports (`redact`). Helm supports workload identity so no cloud keys live in the cluster. | `zenspector/secrets.py`; `deploy/helm/zenspector/values.yaml` (`serviceAccount.annotations`, `existingSecret`); tests `test_secret_references_env_and_redaction`, `test_vault_and_aws_and_named_providers` (cloud providers are mock-tested, see verification-status.md) | 5.17 |
| CC6.6 | Boundary protection of the web/API surface | Security headers on every response: `Content-Security-Policy` (`frame-ancestors 'none'`), `X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`. Path parameters validated against a strict name regex; upload size limit (`max_upload_mb`, HTTP 413); the API never accepts a config body, only starts configs an admin placed in `configs_dir`. | `zenspector/server/app.py` (`SecurityHeaders`, `_NAME`, upload handlers); `test_health_is_public_everything_else_needs_auth` (asserts headers), `test_dataset_upload_is_validated_and_versioned` | 8.26 |
| CC6.6 | Network segmentation in Kubernetes | `NetworkPolicy` admits ingress only from listed namespaces; optional egress restriction to approved CIDRs + DNS. | `deploy/helm/zenspector/templates/resources.yaml`, `values.yaml` (`networkPolicy`); CI `helm` job renders it (`.github/workflows/eval.yml`) | 8.20, 8.22 |
| CC6.7 | Restrict where data is transmitted | Opt-in **egress allowlist** `privacy.allowed_hosts`: startup fails if any configured destination, including implicit vendor defaults, is not allowed. `zenspector validate` prints every destination. TLS is terminated at the customer's ingress. | `zenspector/privacy.py` (`egress_hosts`, `check_egress`); tests `test_egress_allowlist_blocks_unapproved_hosts` (`tests/test_platform.py`), `test_egress_includes_kb_retriever` (`tests/test_kb_check.py`) | 8.12 |
| CC6.8 | Only authorized software runs | Release images are signed keylessly (cosign + GitHub OIDC), carry a signed SBOM attestation and SLSA provenance; example admission policies admit only images signed by the release workflow. The runtime image contains no `pip`. | `.github/workflows/supply-chain.yml` (`release`, `verify`); `deploy/policies/`; `Dockerfile`; `tests/test_supply_chain.py` | 8.19 |
| CC6.8 | Hardened workload | Container runs as non-root uid/gid 10001; Helm sets `runAsNonRoot`, read-only root FS, no privilege escalation, all capabilities dropped, `RuntimeDefault` seccomp. | `Dockerfile`; `deploy/helm/zenspector/values.yaml`; CI `container` job asserts `id -u` = 10001 (`.github/workflows/eval.yml`) | 8.9 |

### CC7 System operations: monitoring and vulnerability management

| TSC | Control | Implementation | Evidence | ISO 27001:2022 |
|---|---|---|---|---|
| CC7.1 | Dependency and image vulnerability scanning | `pip-audit` on requirements files and the installed environment; Trivy on the container (fails on fixable HIGH/CRITICAL); CycloneDX SBOMs for the Python environment and the image. | `.github/workflows/supply-chain.yml` (`python-deps`, `image-scan`); `scripts/supply_chain_check.py`; [supply-chain.md](supply-chain.md) | 8.8 |
| CC7.1 | Static analysis of zenspector's code | bandit on `zenspector/`, gated at medium severity + confidence; accepted false positives listed with reasons and counted per file. | CI `sast`; `scripts/bandit_baseline.json`; `tests/test_supply_chain.py::test_bandit_gate_counts_per_file_and_ignores_low_findings` | 8.28, 8.29 |
| CC7.1 | Secret leakage detection | gitleaks on every push / PR; PII and credential patterns are also masked in zenspector's own log records. | CI `secret-scan`; `zenspector/privacy.py` (`RedactingFilter`, `install_log_redaction`, `credential` detector) | 8.12 |
| CC7.1 | Testing the AI system under evaluation for security weaknesses | Prompt-injection attacks through retrieved content and tool results; identity-aware tests catch an agent leaking documents a user may not see. | `zenspector/injection.py`, `zenspector/identity.py`; tests `test_end_to_end_gullible_agent_is_caught` (`tests/test_zenspector.py`), `test_leaky_agent_is_caught_for_the_right_identity` (`tests/test_identity.py`) | 8.29 |
| CC7.2 | Tamper-evident audit trail | Every state-changing action (run submitted/finished/deleted, dataset uploaded, traces ingested, sign-in, purge, server start) is appended with actor, timestamp and ids; content-like fields (`answer`, `prompt`, `token`, `secret`, ...) are dropped. Each entry is **SHA-256 hash-chained** to the previous one; `zenspector audit-verify` and the admin-only `/api/v1/audit` endpoint check the chain. | `zenspector/audit.py` (`emit`, `verify`, `_FORBIDDEN`); `zenspector/__main__.py` (`audit-verify`); `test_audit_chain_detects_tampering` (`tests/test_platform.py`), `test_rbac_and_full_run_lifecycle` (actor recorded) | 8.15 |
| CC7.2 | Monitoring the production AI system | `zenspector monitor` scores sampled live traces (OTLP receiver `/v1/traces`) per window and alerts on regressions; the webhook carries metric names and values only. Helm schedules it as a CronJob. | `zenspector/monitor.py`; `zenspector/server/app.py` (`/v1/traces`); `deploy/helm/zenspector/templates/cronjobs.yaml`; `test_monitoring_detects_regression_between_windows` | 8.16 |
| CC7.2 | Health signals | `/healthz`, `/readyz`, container `HEALTHCHECK`; `zenspector plugins health` probes every configured dependency. | `zenspector/server/app.py`; `Dockerfile`; `zenspector/health.py` | - |

### CC8 Change management

| TSC | Control | Implementation | Evidence | ISO 27001:2022 |
|---|---|---|---|---|
| CC8.1 | Automated checks on every change to Zenspector | Unit/integration/security tests, retrieval quality gate, clean core-only install, container smoke test (non-root, auth enforced), Helm lint/render, plus the supply-chain jobs. | `.github/workflows/eval.yml` (`test-and-eval`, `package`, `container`, `helm`); `.github/workflows/supply-chain.yml` | 8.25, 8.29, 8.32 |
| CC8.1 | Release integrity | Images are published only from `v*` tags, only after every scan job passed, by digest, signed, with provenance; `verify` re-checks the signature identity and issuer. | `.github/workflows/supply-chain.yml` (`release.needs`, `verify`); `tests/test_supply_chain.py` | 8.32 |
| CC8.1 | Least-privilege, pinned CI | Workflow default `permissions: {}`; only the release job can write; third-party actions pinned to commit SHAs. | `.github/workflows/supply-chain.yml`; `tests/test_supply_chain.py::test_least_privilege_permissions`, `test_actions_are_pinned_to_full_commit_shas` | 8.25 |
| CC8.1 | Change control **for the customer's AI system** | Quality gates (`gates:`) fail a run below the bar; `zenspector compare --fail-on-regression` is a paired significance test between two versions, usable as a deployment gate in any CI (examples for GitHub Actions, Azure Pipelines, GitLab, Jenkins). | `zenspector/runner.py`, `zenspector/metrics.py`; `deploy/ci/`; `test_end_to_end_compare_two_systems` | 8.29, 8.32 |
| CC8.1 | Controlled configuration and test data | Eval configs can import code, so the API only runs admin-placed files in `configs_dir`; uploaded datasets are validated and versioned by content hash. | `zenspector/server/app.py`; `test_dataset_upload_is_validated_and_versioned` | 8.9 |

### CC9 Risk mitigation and vendor management

| TSC | Control | Implementation | Evidence | ISO 27001:2022 |
|---|---|---|---|---|
| CC9.2 | Inventory of third parties that receive data | `zenspector validate CONFIG` lists every outbound destination (model providers, agents, retrievers, storage, secrets manager); the allowlist enforces it; no telemetry or phone-home. | `zenspector/privacy.py` (`egress_hosts`); [security.md](security.md#where-data-goes) | 5.19, 5.23 |
| CC9.2 | Software component inventory | CycloneDX SBOMs of the Python environment and of each image; signed SBOM attestation on releases. | [supply-chain.md](supply-chain.md) | 5.21 |
| CC9.2 | Minimal dependency footprint | Core installs 6 dependencies; each vendor SDK is an optional extra loaded only when configured; images carry only the extras chosen at build time (`EXTRAS`). | `pyproject.toml`; CI `package` job; `test_every_builtin_plugin_module_imports_without_vendor_sdks` | 5.21 |
| CC9.2 | Transparency about integration maturity | Each plugin is labelled `verified` or `mock-tested` (`zenspector plugins list`). | [verification-status.md](verification-status.md); `zenspector/plugins.py` | 5.21 |
| CC9.2 | Dependency-confusion awareness | The `zenspector` name is unclaimed on public PyPI but could be registered by anyone; Zenspector is marked `Private :: Do Not Upload`, images build from source, and the docs require installing from source / a private index. | `pyproject.toml` classifiers; [supply-chain.md](supply-chain.md) | 5.21 |

### C1 Confidentiality

| TSC | Control | Implementation | Evidence | ISO 27001:2022 |
|---|---|---|---|---|
| C1.1 | Mask PII and credentials | Pattern detectors (email, phone, Luhn-checked cards, SSN, IBAN, IP, credentials) mask data in reports (`redact_reports`), before results are written (`redact_stored`), and in all Zenspector log records. | `zenspector/privacy.py` (`redact_pii`, `Redactor`, `RedactingFilter`); `test_pii_redaction`, `test_redact_stored_results` | 8.11 |
| C1.1 | Encrypt cached grading prompts at rest | `judge.cache: encrypted` stores the judge cache with Fernet (AES-128-CBC + HMAC-SHA256) using a key from the secrets manager (`zenspector keygen`); `off` disables caching. | `zenspector/judge.py`; `zenspector/__main__.py` (`keygen`); `test_judge_uses_any_provider_counts_tokens_and_encrypts_cache` | 8.24 |
| C1.1 | Audit log never holds content | Content-like keys are stripped before an event is written. | `zenspector/audit.py` (`_FORBIDDEN`) | 8.15 |
| C1.1 | Storage isolation | Local storage rejects keys that escape the storage root; document tools block path traversal. | `zenspector/storage/local.py`; `test_local_storage_survives_torn_write_and_blocks_escape`, `test_read_document_blocks_path_traversal` | 8.3 |
| C1.1 | Detect confidential-data leaks by the evaluated agent | Identity-aware testing runs the same questions as different users against ACLs (static, SharePoint, Google Drive, Confluence) and fails on leaked documents. | `zenspector/identity.py`; [identity-testing.md](identity-testing.md); `tests/test_identity.py` | 8.12 |
| C1.2 | Dispose of confidential data | Server retention policy (`zenspector retention`, scheduled daily by the Helm chart; default 90 days, per-project overrides), project deletion, and `zenspector purge CONFIG --older-than-days N` for CLI-only setups (all audit-logged); admins can delete a single run via `DELETE /api/v1/runs/{id}`. | `zenspector/control/ops.py` (`apply_retention`, `delete_project`), `zenspector/runner.py` (`purge`); `deploy/helm/zenspector/templates/cronjobs.yaml`; `test_retention_policy_and_dry_run`, `test_delete_project_through_the_api`, `test_legacy_purge_deletes_only_old_runs`, `test_rbac_and_full_run_lifecycle` | 8.10 |

### Privacy (where relevant)

Zenspector processes whatever personal data is in the customer's test datasets,
agent answers and traces. It is not a system of record for personal data.

| TSC | Control | Implementation | Evidence | ISO 27001:2022 |
|---|---|---|---|---|
| P4.2, P4.3 | Retention and disposal | Configurable retention via `purge` / Helm CronJob; per-run deletion. | as C1.2 | 8.10 |
| P6.1 | Disclosure to third parties limited to configured, allowlisted processors | Egress allowlist; data-flow table; no telemetry. | `zenspector/privacy.py`; [security.md](security.md#where-data-goes) | 5.34 |
| P4.1 | Minimize personal data held | `redact_stored` masks PII before persistence; monitoring webhooks carry metrics only. | `zenspector/privacy.py`; `zenspector/monitor.py` | 5.34, 8.11 |

## Shared responsibility

| Area | Zenspector provides | The customer operates |
|---|---|---|
| Identity | OIDC validation, PKCE login, RBAC, role mapping, hashed API keys | The IdP, MFA and conditional access, joiner/mover/leaver process, group-to-role assignments, periodic access reviews, API key rotation (change the secret, restart) |
| Secrets | Secret references, five secrets-manager integrations, in-memory caching, redaction | The secrets manager, its access policies and rotation; workload identity setup |
| Network | NetworkPolicy template, egress allowlist, localhost-only dev mode | Ingress, TLS certificates and HSTS, WAF / rate limiting, egress CIDR list, private endpoints |
| Data at rest | Encrypted judge cache, PII redaction options, retention command | Encryption and backups of the volume, bucket or database Zenspector writes to; choosing the retention period; approving datasets for evaluation |
| Logging | Hash-chained, content-free audit log; `audit-verify` | Shipping the log to a SIEM / WORM store, alerting on it, retention of logs, time synchronization of nodes |
| Vulnerabilities | SBOMs, pip-audit, bandit, Trivy, signed images, provenance | Rebuilding / upgrading on new advisories within your SLA; scanning your own derived images; running the admission controller |
| Change management | CI gates, signed releases, regression gates for AI systems | Branch protection and required reviews in your fork, deployment approvals, wiring Zenspector gates into your release process |
| Incident response | Audit trail and evidence | Detection, triage, notification and recovery procedures |
| Vendors | Egress inventory, SBOM, integration maturity labels | Contracts / DPAs with model providers and other processors Zenspector is configured to call |
| Infrastructure | Hardened container and Helm defaults | Kubernetes / cloud platform security, node patching, physical security (your cloud provider) |

## Known gaps and limits

Stated plainly so they can be risk-accepted or fixed:

- **Audit chain is tamper-evident, not tamper-proof.** Editing or deleting a line
  in the middle breaks the chain, but truncating the newest entries or rewriting
  the whole file from some point on is not detectable locally. Ship the log to
  WORM storage or a SIEM.
- **No HSTS header** is set by the app, and the CSP allows `'unsafe-inline'`
  scripts/styles for the bundled dashboard. Set HSTS at the ingress.
- **Rate limits are per server process** (0.3.0 adds per-caller limits and a
  lockout after repeated failed sign-ins). With several replicas, the effective
  cluster limit is replicas × the setting; keep a global limit at the ingress.
- **Key expiry is opt-in**: `auth.key_policy.require_expiry` must be switched on
  to refuse keys without an expiry date (the Helm chart ships it off so that
  existing deployments keep working).
- **PII detection is pattern-based**: a safety net, not a guarantee.
- Cloud secrets managers, cloud storage and several IdP-facing integrations are
  **mock-tested**, not yet run live ([verification-status.md](verification-status.md)).
- The container build, Trivy, gitleaks, signing, provenance and admission
  policies are **verified only by CI** on the first push / first `v*` tag; they
  were not run on the machine where this page was written.

## Controls added in 0.3.0

Details: [enterprise.md](enterprise.md). Each row is covered by
`tests/test_control_plane.py`, which runs on SQLite and on a real PostgreSQL
(CI job `control-plane-postgres`).

| TSC | Control | Implementation | Evidence | ISO 27001:2022 |
|---|---|---|---|---|
| CC6.1, CC6.3 | Project-level least privilege | Every run, job, dataset, review, config and key belongs to a project; five project roles (viewer, reviewer, runner, maintainer, owner); roles come from user or **IdP-group** membership (`groups_claim`). Other projects' resources answer 404 (existence is not disclosed). | `zenspector/control/access.py`; `zenspector/server/app.py` (`need`, `run_access`); `test_project_isolation_groups_keys_and_grants`, `test_api_projects_blind_datasets_reviews_end_to_end` | 5.15, 5.18, 8.3 |
| CC6.2, CC6.3 | Controlled grants | Nobody can grant a role or create a key above their own; a project keeps at least one owner; archived projects are read-only; only platform admins create projects. | `Access.add_member`, `remove_member`, `create_key`, `can`; same tests | 5.18 |
| CC6.1 | Scoped, expiring machine credentials | Project API keys: 256-bit random, shown once, stored as SHA-256, valid in one project with a capped role, optional expiry, revocable, `last_used_at` tracked. (Closes the gap "API keys do not expire" for project keys; keys in `server.yaml` still rotate manually.) | `Access.create_key`, `lookup_key`, `revoke_key`; same tests | 5.17, 8.5 |
| CC7.2, CC4.1 | Audit of sensitive operations | Project/member/key changes, dataset versions and policy changes, every view of blind data, review submissions and exports, job submissions and cancellations are audited. With a database, all servers write one hash chain (serialized by a database lock); `audit-verify --db`. | `zenspector/audit.py` (`_emit_db`, `verify_db`); `test_audit_chain_in_database_is_shared_and_tamper_evident` (60 concurrent events, then a modified row is detected) | 8.15 |
| CC8.1, PI1.4 | Dataset change management and traceability | Immutable numbered versions with SHA-256, parent, author, note; change history and diffs; every run records project, dataset name, version, split and hash, and freezes its own copy of the cases. | `zenspector/control/datasets.py`; `test_dataset_versions_history_and_leakage` | 8.32 |
| C1.1, PI1.2 | Protected blind test data | Blind sets are always protected; questions, answers and per-case results only for maintainers; aggregates for others; optional run limit per version against tuning on the test set; leakage check rejects questions shared across dev / validation / blind (counts only are disclosed). | `DatasetRegistry`; `app.py` (`run_cases`, `get_artifact`, `dataset_version`); `test_api_projects_blind_datasets_reviews_end_to_end` | 5.12, 8.3 |
| PI1.3, CC4.1 | Monitoring of evaluator (judge) quality | Human review of judge decisions with append-only history; per-metric judge-to-human agreement, Cohen's kappa, bias, reliability labels and reviewer-to-reviewer agreement; calibration export. | `zenspector/control/reviews.py`; `test_agreement_statistics` (kappa checked against a hand calculation) | - |
| A1.2, CC7.4 | Resilient processing | Durable job queue with leases, fencing tokens, failover to another worker, abandonment after max attempts, graceful drain on shutdown, cancel; Helm worker Deployment with PodDisruptionBudget. | `zenspector/control/jobs.py`, `worker.py`; `test_lease_expiry_failover_and_fencing`, `test_killed_worker_job_is_resumed_without_losing_progress` (hard kill of a worker process), `test_worker_pool_graceful_shutdown_hands_job_back`; [benchmarks.md](benchmarks.md) | 8.14 |
| A1.1 | Capacity evidence | Repeatable load test (`zenspector bench`, `scripts/bench_suite.py`) with published environment, configuration and results. | `zenspector/bench.py`; [benchmarks.md](benchmarks.md) | 8.6 |

| CC6.1, CC6.6 | Abuse protection | Per-caller request limits (token bucket) and lockout of a client address after repeated failed sign-ins; HTTP 429 with Retry-After. | `zenspector/server/observability.py` (`RateLimiter`); `test_rate_limit_per_caller_and_lockout_after_failed_sign_ins` | 8.5, 8.20 |
| CC6.1, CC6.2 | Credential lifetime | Expiry dates for configured API keys (expired keys answer 401), keys stored only as SHA-256 if desired, key policy (require expiry, maximum lifetime) applied to configured and project keys, warnings before expiry (logs, `/readyz`, `X-API-Key-Expires`, metrics), `zenspector keygen --api-key`, `zenspector keys list`. | `zenspector/server/auth.py` (`KeyPolicy`); `test_api_key_expiry_hashed_keys_and_policy`, `test_project_keys_follow_the_key_policy` | 5.17, 8.5 |
| CC7.2 | Platform monitoring | Prometheus `/metrics` (HTTP traffic and latency, job queue, worker fleet, database health, expiring keys), JSON logs, request ids joining access logs to audit events. | `zenspector/server/observability.py`; `test_metrics_endpoint_request_ids_and_json_logs` | 8.15, 8.16 |
| A1.2, A1.3 | Backup and recovery | Engine-independent backup of the control plane and results with a SHA-256 manifest; verification; restore into an empty system (also SQLite to PostgreSQL), re-checking the audit chain. | `zenspector/control/ops.py`; `test_backup_verify_and_restore_into_an_empty_system`, `test_sqlite_backup_restores_into_postgres` | 8.13 |
| C1.2, P4.2 | Retention and disposal | Retention policy for runs (per-project overrides, blind runs kept) and job records; deletion of a whole project's data on request, audited. | `apply_retention`, `delete_project`; `test_retention_policy_and_dry_run`, `test_delete_project_through_the_api`, `test_legacy_purge_deletes_only_old_runs` | 8.10 |

Still open: HSTS at the ingress, a cluster-wide (not per-process) rate limit at
the ingress, semantic (paraphrase) leakage detection, and live runs of the
mock-tested cloud integrations.
