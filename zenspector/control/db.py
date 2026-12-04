"""The control-plane database: jobs, workers, projects, access, datasets,
reviews and the audit trail. One schema, two engines:

    sqlite:///path/zenspector.db         single host (several processes may share it)
    postgresql://user:pass@host/db    several servers / workers (production)

SQL is written once with %s placeholders; for SQLite they become '?'. Every
value that must be compared across machines (leases, heartbeats) is a float
epoch, so both engines order and compare it the same way.

Safety: a PostgreSQL URL that points at port 5432 on this machine is refused
unless ZENSPECTOR_ALLOW_LOCAL_5432=1. Developer machines often run an unrelated
Postgres there; the platform must never create its tables in it by accident.
Run the platform's own database on another port (e.g. 5433, see
deploy/docker-compose.yml) or on a remote host.
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import sqlite3
import threading
import time
from pathlib import Path
from urllib.parse import urlparse

from ..errors import ConfigError

LOOPBACK = {"localhost", "127.0.0.1", "::1", ""}

# Each entry is applied once, in order, and recorded in schema_migrations.
# {REAL} {TEXTPK} etc. are filled per engine.
MIGRATIONS: list[tuple[int, str, list[str]]] = [
    (1, "control plane", [
        """CREATE TABLE IF NOT EXISTS jobs (
            id TEXT PRIMARY KEY, project TEXT NOT NULL, kind TEXT NOT NULL, config TEXT, run_id TEXT,
            params TEXT NOT NULL DEFAULT '{}', status TEXT NOT NULL, priority INTEGER NOT NULL DEFAULT 0,
            submitted_by TEXT, submitted_at {REAL} NOT NULL, started_at {REAL}, finished_at {REAL},
            worker TEXT, lease_token TEXT, lease_until {REAL}, heartbeat_at {REAL},
            attempts INTEGER NOT NULL DEFAULT 0, max_attempts INTEGER NOT NULL DEFAULT 3,
            cancel_requested INTEGER NOT NULL DEFAULT 0, progress_done INTEGER, progress_planned INTEGER,
            error TEXT, gates TEXT)""",
        "CREATE INDEX IF NOT EXISTS jobs_claim ON jobs (status, priority, submitted_at)",
        "CREATE INDEX IF NOT EXISTS jobs_project ON jobs (project, submitted_at)",
        """CREATE TABLE IF NOT EXISTS job_events (
            job_id TEXT NOT NULL, ts {REAL} NOT NULL, event TEXT NOT NULL, worker TEXT, detail TEXT)""",
        "CREATE INDEX IF NOT EXISTS job_events_job ON job_events (job_id, ts)",
        """CREATE TABLE IF NOT EXISTS workers (
            id TEXT PRIMARY KEY, host TEXT, pid INTEGER, started_at {REAL}, heartbeat_at {REAL},
            status TEXT, slots INTEGER, running INTEGER NOT NULL DEFAULT 0, version TEXT)""",
        """CREATE TABLE IF NOT EXISTS projects (
            id TEXT PRIMARY KEY, name TEXT NOT NULL, description TEXT, created_at {REAL} NOT NULL,
            created_by TEXT, archived INTEGER NOT NULL DEFAULT 0)""",
        """CREATE TABLE IF NOT EXISTS members (
            project TEXT NOT NULL, kind TEXT NOT NULL, principal TEXT NOT NULL, role TEXT NOT NULL,
            added_by TEXT, added_at {REAL} NOT NULL, PRIMARY KEY (project, kind, principal))""",
        """CREATE TABLE IF NOT EXISTS api_keys (
            id TEXT PRIMARY KEY, project TEXT NOT NULL, name TEXT NOT NULL, key_hash TEXT NOT NULL UNIQUE,
            role TEXT NOT NULL, created_by TEXT, created_at {REAL} NOT NULL, expires_at {REAL},
            revoked_at {REAL}, last_used_at {REAL})""",
        """CREATE TABLE IF NOT EXISTS dataset_meta (
            project TEXT NOT NULL, name TEXT NOT NULL, split TEXT NOT NULL, protected INTEGER NOT NULL DEFAULT 0,
            max_runs_per_version INTEGER, description TEXT, created_by TEXT, created_at {REAL} NOT NULL,
            PRIMARY KEY (project, name))""",
        """CREATE TABLE IF NOT EXISTS dataset_versions (
            project TEXT NOT NULL, name TEXT NOT NULL, version TEXT NOT NULL, seq INTEGER NOT NULL,
            sha256 TEXT NOT NULL, cases INTEGER NOT NULL, body TEXT NOT NULL, parent TEXT, note TEXT,
            fingerprints TEXT NOT NULL DEFAULT '[]', created_by TEXT, created_at {REAL} NOT NULL,
            PRIMARY KEY (project, name, version))""",
        """CREATE TABLE IF NOT EXISTS dataset_events (
            project TEXT NOT NULL, name TEXT NOT NULL, version TEXT, ts {REAL} NOT NULL, actor TEXT,
            event TEXT NOT NULL, detail TEXT)""",
        """CREATE TABLE IF NOT EXISTS runs (
            run_id TEXT PRIMARY KEY, project TEXT NOT NULL, config TEXT, dataset TEXT, dataset_version TEXT,
            dataset_split TEXT, blind INTEGER NOT NULL DEFAULT 0, job_id TEXT, created_by TEXT,
            created_at {REAL} NOT NULL)""",
        "CREATE INDEX IF NOT EXISTS runs_project ON runs (project, created_at)",
        """CREATE TABLE IF NOT EXISTS reviews (
            id TEXT PRIMARY KEY, project TEXT NOT NULL, run_id TEXT NOT NULL, case_id TEXT NOT NULL,
            repeat INTEGER NOT NULL DEFAULT 0, metric TEXT NOT NULL, judge_value {REAL}, human_value {REAL},
            comment TEXT, reviewer TEXT NOT NULL, created_at {REAL} NOT NULL, supersedes TEXT,
            judge_model TEXT)""",
        "CREATE INDEX IF NOT EXISTS reviews_item ON reviews (project, run_id, case_id, metric)",
        """CREATE TABLE IF NOT EXISTS audit_events (
            seq INTEGER PRIMARY KEY, ts TEXT NOT NULL, actor TEXT, event TEXT NOT NULL, fields TEXT NOT NULL,
            prev TEXT NOT NULL, hash TEXT NOT NULL)""",
    ]),
    (2, "connections", [
        """CREATE TABLE IF NOT EXISTS connections (
            project TEXT NOT NULL, name TEXT NOT NULL, kind TEXT NOT NULL, type TEXT NOT NULL, description TEXT,
            settings TEXT NOT NULL DEFAULT '{}', secrets TEXT, secret_keys TEXT NOT NULL DEFAULT '[]',
            created_by TEXT, created_at {REAL} NOT NULL, updated_by TEXT, updated_at {REAL},
            last_test_at {REAL}, last_test_ok INTEGER, last_test_detail TEXT, last_test_ms {REAL},
            PRIMARY KEY (project, name))""",
    ]),
]


def check_url(url: str) -> None:
    """Refuse a local Postgres on 5432 unless explicitly allowed (see module doc)."""
    u = urlparse(url)
    if u.scheme.startswith("postgres"):
        port = u.port or 5432
        if (u.hostname or "") in LOOPBACK and port == 5432 and os.environ.get("ZENSPECTOR_ALLOW_LOCAL_5432") != "1":
            raise ConfigError("refusing to use the PostgreSQL server on localhost:5432 (often another project's "
                              "database). Point database.url at the platform's own server/port, or set "
                              "ZENSPECTOR_ALLOW_LOCAL_5432=1 if that server really is zenspector's.")


class Database:
    """Thread-safe: each thread gets its own connection."""

    def __init__(self, url: str):
        self.url = url
        if url.startswith("sqlite:///"):
            self.dialect = "sqlite"
            self.path = url[len("sqlite:///"):]
            if self.path != ":memory:":
                Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        elif url.startswith(("postgresql://", "postgres://")):
            check_url(url)
            self.dialect = "postgres"
        else:
            raise ConfigError("database.url must start with sqlite:/// or postgresql://")
        self._local = threading.local()
        self._all: list = []
        self._lock = threading.Lock()
        self.migrate()

    # ----- connections -----
    def _connect(self):
        if self.dialect == "sqlite":
            c = sqlite3.connect(self.path, timeout=30, isolation_level=None, check_same_thread=False)
            c.row_factory = sqlite3.Row
            if self.path != ":memory:":
                c.execute("PRAGMA journal_mode=WAL")
            c.execute("PRAGMA busy_timeout=30000")
            c.execute("PRAGMA synchronous=NORMAL")
            return c
        try:
            import psycopg
            from psycopg.rows import dict_row
        except ImportError as e:
            raise ConfigError("PostgreSQL needs psycopg 3: pip install 'zenspector[postgres]'") from e
        return psycopg.connect(self.url, autocommit=True, row_factory=dict_row)

    @property
    def conn(self):
        c = getattr(self._local, "conn", None)
        if c is None:
            c = self._connect()
            self._local.conn = c
            with self._lock:
                self._all.append(c)
        return c

    def close(self):
        with self._lock:
            for c in self._all:
                with contextlib.suppress(Exception):
                    c.close()
            self._all.clear()
        self._local = threading.local()

    # ----- SQL -----
    def _sql(self, sql: str) -> str:
        sql = sql.replace("{REAL}", "DOUBLE PRECISION" if self.dialect == "postgres" else "REAL")
        if self.dialect == "sqlite":
            sql = sql.replace(" FOR UPDATE SKIP LOCKED", "").replace("%s", "?")
        return sql

    def execute(self, sql: str, params=()) -> int:
        """Run a statement; returns the affected row count."""
        cur = self.conn.execute(self._sql(sql), tuple(params))
        return cur.rowcount

    def query(self, sql: str, params=()) -> list[dict]:
        cur = self.conn.execute(self._sql(sql), tuple(params))
        return [dict(r) for r in cur.fetchall()]

    def one(self, sql: str, params=()) -> dict | None:
        rows = self.query(sql, params)
        return rows[0] if rows else None

    @contextlib.contextmanager
    def transaction(self, lock: str | None = None):
        """A write transaction. SQLite takes the database write lock up front
        (BEGIN IMMEDIATE), so read-then-write sequences are serialized across
        processes. On Postgres, `lock` names an advisory lock held until commit."""
        c = self.conn
        if self.dialect == "sqlite":
            for attempt in range(200):
                try:
                    c.execute("BEGIN IMMEDIATE")
                    break
                except sqlite3.OperationalError as e:
                    if "locked" not in str(e) or attempt == 199:
                        raise
                    time.sleep(0.05)
            try:
                yield self
                c.execute("COMMIT")
            except BaseException:
                c.execute("ROLLBACK")
                raise
        else:
            with c.transaction():
                if lock:
                    c.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (lock,))
                yield self

    # ----- schema -----
    def migrate(self) -> None:
        with self.transaction(lock="zenspector-migrate"):    # several servers may start at once
            self.execute("CREATE TABLE IF NOT EXISTS schema_migrations (version INTEGER PRIMARY KEY, name TEXT, "
                         "applied_at {REAL})")
            done = {r["version"] for r in self.query("SELECT version FROM schema_migrations")}
            for version, name, statements in MIGRATIONS:
                if version in done:
                    continue
                for s in statements:
                    self.execute(s)
                self.execute("INSERT INTO schema_migrations (version, name, applied_at) VALUES (%s, %s, %s)",
                             (version, name, time.time()))

    def schema_version(self) -> int:
        r = self.one("SELECT MAX(version) AS v FROM schema_migrations")
        return int(r["v"] or 0) if r else 0

    def health(self) -> dict:
        t = time.perf_counter()
        self.one("SELECT 1 AS ok")
        return {"ok": True, "engine": self.dialect, "latency_ms": round((time.perf_counter() - t) * 1000, 2),
                "schema": self.schema_version()}

    def describe(self) -> str:
        if self.dialect == "sqlite":
            return f"sqlite:{self.path}"
        u = urlparse(self.url)
        return f"postgresql://{u.hostname}:{u.port or 5432}{u.path}"


def dumps(v) -> str:
    return json.dumps(v, ensure_ascii=False, sort_keys=True, default=str)


def loads(v, default=None):
    if v is None or v == "":
        return default
    return json.loads(v) if isinstance(v, str) else v


_NAME = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")


def valid_slug(s: str, what: str) -> str:
    if not _NAME.match(s or ""):
        raise ValueError(f"invalid {what} id {s!r}: use lowercase letters, digits, '.', '_' or '-' (max 64)")
    return s


def open_database(cfg: dict | None, default_path: str) -> Database:
    """database: {url: ...}; default: a SQLite file next to the results."""
    from ..secrets import resolve_config
    cfg = resolve_config(cfg or {})
    url = cfg.get("url") or os.environ.get("ZENSPECTOR_DATABASE_URL") or f"sqlite:///{default_path}"
    return Database(url)
