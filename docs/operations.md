# Operating Zenspector

Running the server in production: monitoring, logs, rate limits, API-key
lifecycle, backup and recovery, retention and data deletion. All settings go
in `server.yaml`.

## Monitoring (Prometheus)

```yaml
metrics:
  token: ${secret:zenspector-metrics-token}   # scrape with: Authorization: Bearer <token>
```

`GET /metrics` returns the Prometheus text format. Without `metrics.token`,
only a signed-in platform admin can read it.

| Metric | Type | Meaning |
|---|---|---|
| `zenspector_http_requests_total{route,method,status}` | counter | requests handled by this process |
| `zenspector_http_request_duration_seconds{route}` | histogram | request latency |
| `zenspector_http_rejected_total{reason}` | counter | `rate_limited`, `locked_out`, `lockout_started` |
| `zenspector_auth_failures_total` | counter | failed API-key or token sign-ins |
| `zenspector_jobs{status}` | gauge | queued / running / finished / failed / cancelled, across all servers |
| `zenspector_queue_oldest_seconds` | gauge | how long the oldest queued job has waited |
| `zenspector_jobs_lease_expired` | gauge | running jobs whose worker stopped renewing its lease (about to fail over) |
| `zenspector_workers{status}` | gauge | running / draining / stopped / unresponsive workers |
| `zenspector_jobs_completed_last_hour{status}` | gauge | jobs that ended in the last hour |
| `zenspector_job_duration_seconds_last_hour{quantile}` | gauge | p50 / p95 job duration |
| `zenspector_database_up`, `zenspector_database_latency_seconds` | gauge | control-plane database health |
| `zenspector_api_key_expiring{name,status}` | gauge | configured keys that are expired or expire soon |

Suggested alerts:

- `zenspector_database_up == 0` for 2 minutes;
- `zenspector_queue_oldest_seconds > 900` (jobs waiting for workers);
- `zenspector_workers{status="unresponsive"} > 0`;
- a rising `rate(zenspector_auth_failures_total[5m])`;
- any `zenspector_api_key_expiring`.

## Logs

```yaml
logging: {format: json, level: info}
```

With `format: json`, every line is one JSON object. Each request writes one
access-log line from the `zenspector.access` logger, with:

- the method, path and route;
- the status and `duration_ms`;
- the client address;
- the actor (signed-in user or key);
- the request id.

Health probes and metric scrapes are not logged.

**Request ids.** The request id comes from the `X-Request-ID` header, or is
generated when the header is absent. It is returned in the response and is also
written to every audit event the request caused. To go from an audit entry to
the log lines behind it, search the logs for that `request_id`.

## Rate limits and lockout

```yaml
rate_limit:
  requests_per_minute: 600        # per caller: API key, user, or client address
  burst: 120
  ingest_requests_per_minute: 6000 # /v1/traces
  failed_auth: {max: 10, window_seconds: 300, lockout_seconds: 900}
```

- **Per-caller limit:** each caller gets a request budget that refills over time
  (a token bucket). Callers over it receive `429` with `Retry-After`.
- **Lockout:** after `max` failed sign-ins within `window_seconds`, the client
  address is refused for `lockout_seconds`. This applies even to valid
  credentials from that address, which stops guessing. `/healthz` and `/readyz`
  are never limited.
- **Per-process limits:** limits are held in each server process, so with N
  replicas the cluster allows up to N × the limit. Keep a global limit at your
  ingress or API gateway as well.

## API keys: expiry and rotation

```yaml
auth:
  key_policy: {require_expiry: true, max_days: 365, warn_days: 14}
  api_keys:
    "${secret:ci-key}":         {name: ci, roles: [runner], expires: 2027-06-30}
    "sha256:3b1f...":           {name: otel-collector, roles: [ingest], expires: 2027-03-31}
```

- **Expired keys** answer `401 ... expired on <date>; rotate it`.
- **Before expiry** (within `warn_days`), the key is reported in four places:
  - the server logs, at startup;
  - `/readyz` (`api_keys.expired_or_expiring`);
  - the `X-API-Key-Expires` response header on every call made with that key;
  - the `zenspector_api_key_expiring` metric.
- **Hashed keys:** `sha256:<hex>` entries mean the plaintext key never has to be
  stored where Zenspector can read it. `zenspector keygen --api-key` prints a new key
  and its `sha256:` form.
- **Project keys** follow the same policy. With `require_expiry`, a key must be
  created with `expires_days`, which may not exceed `max_days`.
- **Auditing key status:** `zenspector keys list --config server.yaml` prints every
  configured key's name, roles, expiry and status, never the key itself. It
  exits with code 1 if any key has expired.

**Rotating a key without downtime:**

1. Add the new key next to the old one; both are valid.
2. Deploy.
3. Switch the client (CI secret, collector) to the new key.
4. Remove the old entry and deploy again.

## Backup and recovery

```bash
python -m zenspector backup --config server.yaml --out /backups --keep 7
python -m zenspector backup-verify /backups/zenspector-backup-20261130-020000
python -m zenspector restore --config server.yaml --from /backups/zenspector-backup-20261130-020000
```

**What a backup contains:**

- every control-plane table (jobs, projects, members, keys, dataset versions,
  runs, reviews, audit trail, connections), in a portable format;
- every stored run file, plus per-case records for object or database storage;
- `manifest.json`, with the SHA-256 of every file.

A backup folder appears only once it is complete. `--keep N` removes older
backups.

Connection secrets are in the backup only in encrypted form. The encryption key
is not in the backup, so keep it separately: `connections.encryption_key` (or
`ZENSPECTOR_CONNECTIONS_KEY`), or on a single host the file
`<storage root>/_platform/connections.key`. Without the key, a restored
connection keeps its settings, but its secrets must be entered again.

**How restore works:**

1. It verifies every hash first and writes nothing if anything is damaged.
2. It refuses a target that already holds data; `--force` replaces that data.
3. Afterwards it re-checks the audit hash chain.

SQLite backups restore into PostgreSQL and the other way round, so the same
procedure moves a pilot onto production infrastructure.

**Helm:** `backup.enabled: true` schedules a nightly `zenspector backup` to
`backup.path`. Also use your database's native backups and point-in-time
recovery for PostgreSQL.

**Recovery drill (recommended quarterly):**

1. Restore the latest backup into an empty staging database.
2. Run `zenspector audit-verify --db URL`.
3. Open a few runs in the dashboard.

## Retention

```yaml
retention:
  runs_days: 90          # null = keep forever
  jobs_days: 30          # finished / failed / cancelled job records and their timelines
  projects: {hr-bot: 365, sandbox: 14}
  keep_blind_runs: true  # final, audited measurements are kept
```

`python -m zenspector retention --config server.yaml [--dry-run]` deletes:

- runs older than the limit, with their results, reports and reviews;
- old job records;
- worker entries that have been silent for more than 7 days.

The Helm chart runs it nightly (`retention.enabled`). The audit trail is never
deleted by retention, because its hash chain starts at the first event. Archive
it to write-once storage instead.

## Deleting a project's data

```bash
python -m zenspector delete-project hr-bot --config server.yaml --confirm hr-bot
# or: DELETE /api/v1/projects/hr-bot?confirm=hr-bot   (platform admins)
```

This removes the project and everything that belongs to it:

- runs and their stored results;
- jobs and their timelines;
- datasets and all their versions;
- reviews;
- members and API keys.

The project's queued and running jobs must be cancelled first. The `default`
project cannot be deleted. The audit trail keeps a `project.deleted` event with
the counts, and ids only.
