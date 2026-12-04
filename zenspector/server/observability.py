"""Operating the server: Prometheus metrics, structured logs, request ids,
rate limiting and lockout after repeated failed sign-ins.

server.yaml:
  logging: {format: json, level: info}      # json: one JSON object per line (for Loki, ELK, Azure Monitor)
  metrics:
    token: ${secret:zenspector-metrics-token}  # Prometheus scrapes GET /metrics with "Authorization: Bearer <token>";
                                            # without a token, /metrics needs a signed-in platform admin
  rate_limit:
    requests_per_minute: 600                # per caller (API key, user, or client address if not signed in)
    burst: 120
    ingest_requests_per_minute: 6000        # OTLP trace ingestion (/v1/traces)
    failed_auth: {max: 10, window_seconds: 300, lockout_seconds: 900}   # per client address

Limits are kept in memory per server process. With several replicas each
enforces its own limit, so the effective cluster limit is replicas x the
setting; keep a global limit at the ingress as well.
"""
from __future__ import annotations

import contextvars
import json
import logging
import re
import threading
import time
import uuid
from collections import defaultdict

request_id: contextvars.ContextVar[str | None] = contextvars.ContextVar("zenspector_request_id", default=None)
_RID = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
access_log = logging.getLogger("zenspector.access")


# ---------- structured logging ----------
class JsonFormatter(logging.Formatter):
    _std = set(vars(logging.LogRecord("", 0, "", 0, "", (), None))) | {"message", "asctime"}

    def format(self, r: logging.LogRecord) -> str:
        out = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(r.created)) + f".{int(r.msecs):03d}Z",
               "level": r.levelname.lower(), "logger": r.name, "msg": r.getMessage()}
        rid = request_id.get()
        if rid:
            out["request_id"] = rid
        for k, v in vars(r).items():
            if k not in self._std and not k.startswith("_"):
                out[k] = v
        if r.exc_info:
            out["exc"] = self.formatException(r.exc_info)
        return json.dumps(out, ensure_ascii=False, default=str)


def configure_logging(cfg: dict | None) -> None:
    cfg = cfg or {}
    level = getattr(logging, str(cfg.get("level", "info")).upper(), logging.INFO)
    root = logging.getLogger()
    root.setLevel(level)
    if str(cfg.get("format", "text")).lower() == "json":
        h = logging.StreamHandler()
        h.setFormatter(JsonFormatter())
        root.handlers[:] = [h]
        for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
            lg = logging.getLogger(name)
            lg.handlers[:] = []
            lg.propagate = True
    elif not root.handlers:
        logging.basicConfig(level=level, format="%(asctime)s %(levelname)s %(name)s: %(message)s")


# ---------- metrics ----------
_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10)


def _labels(d: dict) -> str:
    if not d:
        return ""
    return "{" + ",".join(f'{k}="{_esc(v)}"' for k, v in sorted(d.items())) + "}"


def _esc(v) -> str:
    return str(v).replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


class Metrics:
    """Process-local counters and histograms, rendered in the Prometheus text format."""

    def __init__(self):
        self._lock = threading.Lock()
        self.counters: dict[tuple, float] = defaultdict(float)
        self.hist: dict[tuple, list] = {}
        self.help: dict[str, tuple[str, str]] = {}

    def describe(self, name: str, kind: str, text: str) -> None:
        self.help[name] = (kind, text)

    def inc(self, name: str, labels: dict | None = None, v: float = 1.0) -> None:
        with self._lock:
            self.counters[(name, tuple(sorted((labels or {}).items())))] += v

    def observe(self, name: str, labels: dict | None, v: float) -> None:
        key = (name, tuple(sorted((labels or {}).items())))
        with self._lock:
            h = self.hist.setdefault(key, [[0] * len(_BUCKETS), 0.0, 0])
            for i, b in enumerate(_BUCKETS):
                if v <= b:
                    h[0][i] += 1
            h[1] += v
            h[2] += 1

    def render(self, gauges: list[tuple[str, dict, float]] | None = None) -> str:
        lines, seen = [], set()

        def head(name):
            if name in seen:
                return
            seen.add(name)
            kind, text = self.help.get(name, ("untyped", ""))
            if text:
                lines.append(f"# HELP {name} {text}")
            lines.append(f"# TYPE {name} {kind}")
        with self._lock:
            for (name, lab), v in sorted(self.counters.items()):
                head(name)
                lines.append(f"{name}{_labels(dict(lab))} {v:g}")
            for (name, lab), (counts, total, n) in sorted(self.hist.items()):
                head(name)
                d = dict(lab)
                for b, c in zip(_BUCKETS, counts):
                    lines.append(f"{name}_bucket{_labels({**d, 'le': b})} {c}")
                lines.append(f"{name}_bucket{_labels({**d, 'le': '+Inf'})} {n}")
                lines.append(f"{name}_sum{_labels(d)} {total:.6f}")
                lines.append(f"{name}_count{_labels(d)} {n}")
        for name, lab, v in gauges or []:
            head(name)
            lines.append(f"{name}{_labels(lab)} {v:g}")
        return "\n".join(lines) + "\n"


def platform_gauges(plat, authn=None) -> list[tuple[str, dict, float]]:
    """Fleet-wide state from the control-plane database (all servers and workers)."""
    from .. import __version__
    g: list[tuple[str, dict, float]] = [("zenspector_info", {"version": __version__}, 1)]
    try:
        h = plat.db.health()
        g += [("zenspector_database_up", {"engine": h["engine"]}, 1),
              ("zenspector_database_latency_seconds", {}, h["latency_ms"] / 1000)]
    except Exception:
        g.append(("zenspector_database_up", {}, 0))
        return g
    now = time.time()
    counts = plat.queue.counts()
    for st in ("queued", "running", "finished", "failed", "cancelled"):
        g.append(("zenspector_jobs", {"status": st}, counts.get(st, 0)))
    r = plat.db.one("SELECT MIN(submitted_at) AS t FROM jobs WHERE status = 'queued'")
    g.append(("zenspector_queue_oldest_seconds", {}, (now - r["t"]) if r and r["t"] else 0))
    r = plat.db.one("SELECT COUNT(*) AS n FROM jobs WHERE status = 'running' AND lease_until < %s", (now,))
    g.append(("zenspector_jobs_lease_expired", {}, int(r["n"]) if r else 0))
    for st, n in _worker_counts(plat).items():
        g.append(("zenspector_workers", {"status": st}, n))
    rows = plat.db.query("SELECT status, started_at, finished_at FROM jobs WHERE finished_at > %s", (now - 3600,))
    done = defaultdict(int)
    durs = []
    for x in rows:
        done[x["status"]] += 1
        if x["status"] == "finished" and x["started_at"]:
            durs.append(x["finished_at"] - x["started_at"])
    for st in ("finished", "failed", "cancelled"):
        g.append(("zenspector_jobs_completed_last_hour", {"status": st}, done.get(st, 0)))
    if durs:
        durs.sort()
        for q in (0.5, 0.95):
            g.append(("zenspector_job_duration_seconds_last_hour", {"quantile": q},
                      durs[min(len(durs) - 1, int(q * len(durs)))]))
    if authn is not None:
        for k in authn.key_report():
            if k["status"] in ("expired", "expiring soon"):
                g.append(("zenspector_api_key_expiring", {"name": k["name"], "status": k["status"]}, 1))
    return g


def _worker_counts(plat) -> dict:
    out = defaultdict(int)
    for w in plat.queue.workers(stale_after=3600):
        out[w["status"]] += 1
    return out


# ---------- rate limiting ----------
class RateLimiter:
    def __init__(self, cfg: dict | None):
        cfg = cfg or {}
        self.enabled = bool(cfg.get("enabled", True))
        self.rpm = float(cfg.get("requests_per_minute", 600))
        self.burst = float(cfg.get("burst", max(1.0, self.rpm / 5)))
        self.ingest_rpm = float(cfg.get("ingest_requests_per_minute", 6000))
        fa = cfg.get("failed_auth") or {}
        self.fa_max = int(fa.get("max", 10))
        self.fa_window = float(fa.get("window_seconds", 300))
        self.fa_lock = float(fa.get("lockout_seconds", 900))
        self._buckets: dict[str, list[float]] = {}
        self._fails: dict[str, list[float]] = defaultdict(list)
        self._locked: dict[str, float] = {}
        self._lock = threading.Lock()
        self._last_prune = time.monotonic()

    def allow(self, key: str, ingest: bool = False) -> tuple[bool, float, int]:
        """(allowed, retry_after_seconds, remaining). Token bucket per key."""
        if not self.enabled:
            return True, 0.0, -1
        rate = (self.ingest_rpm if ingest else self.rpm) / 60.0
        cap = max(1.0, self.burst * (10 if ingest else 1))      # bucket size; rate is the refill per second
        now = time.monotonic()
        with self._lock:
            self._prune(now)
            tokens, last = self._buckets.get(key, [cap, now])
            tokens = min(cap, tokens + (now - last) * rate)
            if tokens >= 1:
                self._buckets[key] = [tokens - 1, now]
                return True, 0.0, int(tokens - 1)
            self._buckets[key] = [tokens, now]
            return False, (1 - tokens) / rate, 0

    def locked(self, client: str) -> float:
        """Seconds until the client may try to sign in again (0 = not locked)."""
        if not self.enabled or not client:
            return 0.0
        with self._lock:
            until = self._locked.get(client, 0)
        return max(0.0, until - time.monotonic())

    def auth_failed(self, client: str) -> bool:
        """Record a failed sign-in; True if the client is now locked out."""
        if not self.enabled or not client:
            return False
        now = time.monotonic()
        with self._lock:
            f = [t for t in self._fails[client] if now - t < self.fa_window] + [now]
            self._fails[client] = f
            if len(f) >= self.fa_max:
                self._locked[client] = now + self.fa_lock
                self._fails[client] = []
                return True
        return False

    def _prune(self, now: float) -> None:
        if now - self._last_prune < 60:
            return
        self._last_prune = now
        idle = 600.0
        for k in [k for k, (_, t) in self._buckets.items() if now - t > idle]:
            del self._buckets[k]
        for k in [k for k, t in self._locked.items() if t < now]:
            del self._locked[k]
        for k in [k for k, v in self._fails.items() if not v or now - v[-1] > self.fa_window]:
            del self._fails[k]


# ---------- per-request middleware ----------
class RequestContext:
    """Request id, access log, HTTP metrics, and the sign-in lockout check."""

    def __init__(self, app, metrics: Metrics, limiter: RateLimiter):
        self.app, self.metrics, self.limiter = app, metrics, limiter

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
        rid = headers.get("x-request-id", "")
        rid = rid if _RID.match(rid) else uuid.uuid4().hex
        token = request_id.set(rid)
        from .. import audit
        atok = audit.set_request_id(rid)
        client = (scope.get("client") or ("", 0))[0]
        scope.setdefault("state", {})["client"] = client
        start = time.perf_counter()
        status = {"code": 500}
        path = scope.get("path", "")

        async def send_wrapper(msg):
            if msg["type"] == "http.response.start":
                status["code"] = msg["status"]
                msg.setdefault("headers", [])
                msg["headers"] = list(msg["headers"]) + [(b"x-request-id", rid.encode())]
            await send(msg)
        try:
            wait = self.limiter.locked(client) if path.startswith(("/api/", "/v1/", "/auth/", "/metrics")) else 0
            if wait:
                self.metrics.inc("zenspector_http_rejected_total", {"reason": "locked_out"})
                body = json.dumps({"error": "too many failed sign-in attempts from this address; try again later"}).encode()
                await send_wrapper({"type": "http.response.start", "status": 429,
                                    "headers": [(b"content-type", b"application/json"),
                                                (b"retry-after", str(int(wait) + 1).encode())]})
                await send({"type": "http.response.body", "body": body})
                return
            await self.app(scope, receive, send_wrapper)
        finally:
            dur = time.perf_counter() - start
            ep = scope.get("endpoint")
            route = getattr(ep, "__name__", None) or ("static" if path == "/" else "unmatched")
            method = scope.get("method", "")
            self.metrics.inc("zenspector_http_requests_total", {"route": route, "method": method,
                                                             "status": str(status["code"])})
            self.metrics.observe("zenspector_http_request_duration_seconds", {"route": route}, dur)
            if route not in ("healthz", "readyz", "metrics_endpoint"):
                access_log.info("request", extra={"method": method, "path": path, "route": route,
                                                  "status": status["code"], "duration_ms": round(dur * 1000, 1),
                                                  "client": client, "actor": scope.get("state", {}).get("actor")})
            request_id.reset(token)
            audit.reset_request_id(atok)


def new_metrics() -> Metrics:
    m = Metrics()
    m.describe("zenspector_http_requests_total", "counter", "HTTP requests by route, method and status (this process)")
    m.describe("zenspector_http_request_duration_seconds", "histogram", "HTTP request duration (this process)")
    m.describe("zenspector_http_rejected_total", "counter", "Requests refused by rate limiting or lockout")
    m.describe("zenspector_auth_failures_total", "counter", "Failed authentication attempts")
    m.describe("zenspector_info", "gauge", "zenspector version")
    m.describe("zenspector_database_up", "gauge", "1 if the control-plane database answers")
    m.describe("zenspector_database_latency_seconds", "gauge", "Round trip of a trivial query")
    m.describe("zenspector_jobs", "gauge", "Jobs by status (all servers)")
    m.describe("zenspector_queue_oldest_seconds", "gauge", "Age of the oldest queued job")
    m.describe("zenspector_jobs_lease_expired", "gauge", "Running jobs whose worker stopped renewing its lease")
    m.describe("zenspector_workers", "gauge", "Workers by status, seen in the last hour")
    m.describe("zenspector_jobs_completed_last_hour", "gauge", "Jobs that ended in the last hour, by status")
    m.describe("zenspector_job_duration_seconds_last_hour", "gauge", "Duration of jobs finished in the last hour")
    m.describe("zenspector_api_key_expiring", "gauge", "Configured API keys that are expired or expire soon")
    return m
