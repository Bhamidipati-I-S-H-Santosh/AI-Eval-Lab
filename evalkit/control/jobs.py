"""Durable, distributed job queue with leases.

Life of a job:

    queued --claim--> running --complete--> finished
                         |  \--fail------> failed
                         |  \--cancel----> cancelled
                         |  \--release---> queued     (graceful shutdown: another worker resumes it)
                         \--lease expires--> claimed again by any worker (crash / network loss)

* Claiming is atomic: Postgres uses SELECT ... FOR UPDATE SKIP LOCKED, SQLite a
  database write lock, so two workers can never take the same job.
* Each claim issues a fresh lease token. Every later write (heartbeat, progress,
  finish) is conditional on that token ("fencing"), so a worker that lost its
  lease, e.g. after a long pause, can no longer change the job; it is told to stop.
* A worker renews its lease with heartbeats. If it dies, the lease runs out and
  another worker reclaims the job and resumes the run: finished cases are kept
  in the run's storage, only the unfinished ones run again.
* A job reclaimed max_attempts times is failed as abandoned, so a job that
  crashes its worker every time cannot loop forever.
"""
from __future__ import annotations

import os
import socket
import time
import uuid

from .db import Database, dumps, loads

ACTIVE = ("queued", "running")
FINAL = ("finished", "failed", "cancelled")


def worker_identity() -> str:
    return f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:6]}"


class LeaseLost(Exception):
    """This worker no longer owns the job (another worker reclaimed it)."""


class JobQueue:
    def __init__(self, db: Database, lease_seconds: float = 60.0, max_attempts: int = 3):
        self.db, self.lease_s, self.max_attempts = db, float(lease_seconds), int(max_attempts)
        self._last_reap = 0.0

    # ----- producers -----
    def submit(self, kind: str, project: str, actor: str, params: dict | None = None, config: str | None = None,
               run_id: str | None = None, priority: int = 0, max_attempts: int | None = None) -> dict:
        jid = uuid.uuid4().hex[:12]
        now = time.time()
        self.db.execute(
            "INSERT INTO jobs (id, project, kind, config, run_id, params, status, priority, submitted_by, "
            "submitted_at, max_attempts) VALUES (%s, %s, %s, %s, %s, %s, 'queued', %s, %s, %s, %s)",
            (jid, project, kind, config, run_id, dumps(params or {}), int(priority), actor, now,
             int(max_attempts or self.max_attempts)))
        self._event(jid, "submitted", None, actor)
        return self.get(jid)

    def cancel(self, jid: str, actor: str) -> dict | None:
        """Queued jobs are cancelled at once; running ones are asked to stop."""
        with self.db.transaction(lock=f"job:{jid}"):
            j = self.db.one("SELECT status FROM jobs WHERE id = %s", (jid,))
            if not j:
                return None
            if j["status"] == "queued":
                self.db.execute("UPDATE jobs SET status = 'cancelled', finished_at = %s, cancel_requested = 1 "
                                "WHERE id = %s", (time.time(), jid))
            elif j["status"] == "running":
                self.db.execute("UPDATE jobs SET cancel_requested = 1 WHERE id = %s", (jid,))
        self._event(jid, "cancel-requested", None, actor)
        return self.get(jid)

    # ----- workers -----
    def claim(self, worker: str) -> dict | None:
        """Take the next runnable job (or one whose lease expired). None if idle."""
        now = time.time()
        if now - self._last_reap >= min(5.0, self.lease_s / 2):   # the sweep is not needed on every claim
            self._last_reap = now
            self.reap(now)
        token = uuid.uuid4().hex
        with self.db.transaction():
            row = self.db.one(
                "SELECT id, status, worker FROM jobs WHERE (status = 'queued' OR (status = 'running' AND lease_until < %s)) "
                "AND cancel_requested = 0 AND attempts < max_attempts "
                "ORDER BY priority DESC, submitted_at LIMIT 1 FOR UPDATE SKIP LOCKED", (now,))
            if not row:
                return None
            self.db.execute(
                "UPDATE jobs SET status = 'running', worker = %s, lease_token = %s, lease_until = %s, "
                "heartbeat_at = %s, attempts = attempts + 1, started_at = COALESCE(started_at, %s), error = NULL "
                "WHERE id = %s", (worker, token, now + self.lease_s, now, now, row["id"]))
        detail = f"reclaimed from {row['worker']} (lease expired)" if row["status"] == "running" else None
        self._event(row["id"], "reclaimed" if detail else "claimed", worker, detail)
        return self.get(row["id"], with_token=True)

    def heartbeat(self, jid: str, token: str, done: int | None = None, planned: int | None = None) -> bool:
        """Renew the lease; returns True if the job was asked to cancel.
        Raises LeaseLost if another worker owns the job now."""
        now = time.time()
        n = self.db.execute(
            "UPDATE jobs SET lease_until = %s, heartbeat_at = %s, "
            "progress_done = COALESCE(%s, progress_done), progress_planned = COALESCE(%s, progress_planned) "
            "WHERE id = %s AND lease_token = %s AND status = 'running'",
            (now + self.lease_s, now, done, planned, jid, token))
        if n != 1:
            raise LeaseLost(jid)
        r = self.db.one("SELECT cancel_requested FROM jobs WHERE id = %s", (jid,))
        return bool(r and r["cancel_requested"])

    def _finish(self, jid, token, status, worker, event, detail=None, **cols) -> bool:
        sets = ", ".join(f"{k} = %s" for k in cols)
        n = self.db.execute(
            f"UPDATE jobs SET status = %s, finished_at = %s, lease_token = NULL, lease_until = NULL"
            f"{', ' + sets if sets else ''} WHERE id = %s AND lease_token = %s",
            (status, time.time(), *cols.values(), jid, token))
        if n == 1:
            self._event(jid, event, worker, detail)
        return n == 1

    def complete(self, jid, token, worker, run_id=None, gates=None) -> bool:
        return self._finish(jid, token, "finished", worker, "finished", gates, run_id=run_id, gates=gates)

    def fail(self, jid, token, worker, error: str) -> bool:
        return self._finish(jid, token, "failed", worker, "failed", error[:300], error=error[:2000])

    def cancelled(self, jid, token, worker) -> bool:
        return self._finish(jid, token, "cancelled", worker, "cancelled")

    def release(self, jid: str, token: str, worker: str, reason: str = "worker shutting down") -> bool:
        """Hand a running job back to the queue (graceful shutdown). The attempt
        is not counted against max_attempts: nothing went wrong with the job."""
        n = self.db.execute(
            "UPDATE jobs SET status = 'queued', worker = NULL, lease_token = NULL, lease_until = NULL, "
            "attempts = CASE WHEN attempts > 0 THEN attempts - 1 ELSE 0 END "
            "WHERE id = %s AND lease_token = %s AND status = 'running'", (jid, token))
        if n == 1:
            self._event(jid, "released", worker, reason)
        return n == 1

    def reap(self, now: float | None = None) -> int:
        """Fail jobs whose lease expired after their last allowed attempt."""
        now = now or time.time()
        rows = self.db.query("SELECT id, worker, attempts FROM jobs WHERE status = 'running' AND lease_until < %s "
                             "AND attempts >= max_attempts", (now,))
        n = 0
        for r in rows:
            k = self.db.execute(
                "UPDATE jobs SET status = 'failed', finished_at = %s, lease_token = NULL, lease_until = NULL, "
                "error = %s WHERE id = %s AND status = 'running' AND lease_until < %s",
                (now, f"abandoned: its worker stopped responding {r['attempts']} time(s)", r["id"], now))
            if k:
                n += 1
                self._event(r["id"], "abandoned", r["worker"], f"after {r['attempts']} attempt(s)")
        # a cancel request on a job whose worker died: nobody will act on it
        for r in self.db.query("SELECT id FROM jobs WHERE status = 'running' AND cancel_requested = 1 "
                               "AND lease_until < %s", (now,)):
            if self.db.execute("UPDATE jobs SET status = 'cancelled', finished_at = %s, lease_token = NULL "
                               "WHERE id = %s AND status = 'running' AND lease_until < %s", (now, r["id"], now)):
                self._event(r["id"], "cancelled", None, "worker gone")
        return n

    # ----- reads -----
    def get(self, jid: str, with_token: bool = False) -> dict | None:
        r = self.db.one("SELECT * FROM jobs WHERE id = %s", (jid,))
        return _public(r, with_token) if r else None

    def list(self, projects: set[str] | None = None, limit: int = 200, status: str | None = None) -> list[dict]:
        sql, params = "SELECT * FROM jobs", []
        where = []
        if projects is not None:
            if not projects:
                return []
            where.append("project IN (" + ", ".join(["%s"] * len(projects)) + ")")
            params += sorted(projects)
        if status:
            where.append("status = %s")
            params.append(status)
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY submitted_at DESC LIMIT %s"
        params.append(int(limit))
        return [_public(r) for r in self.db.query(sql, params)]

    def events(self, jid: str) -> list[dict]:
        return self.db.query("SELECT ts, event, worker, detail FROM job_events WHERE job_id = %s ORDER BY ts", (jid,))

    def counts(self) -> dict:
        rows = self.db.query("SELECT status, COUNT(*) AS n FROM jobs GROUP BY status")
        return {r["status"]: int(r["n"]) for r in rows}

    def _event(self, jid, event, worker, detail=None):
        self.db.execute("INSERT INTO job_events (job_id, ts, event, worker, detail) VALUES (%s, %s, %s, %s, %s)",
                        (jid, time.time(), event, worker, detail))

    # ----- worker registry (for operators) -----
    def register_worker(self, wid: str, slots: int, version: str) -> None:
        now = time.time()
        host, pid = wid.split(":")[0], os.getpid()
        self.db.execute("DELETE FROM workers WHERE id = %s", (wid,))
        self.db.execute("INSERT INTO workers (id, host, pid, started_at, heartbeat_at, status, slots, running, version) "
                        "VALUES (%s, %s, %s, %s, %s, 'running', %s, 0, %s)", (wid, host, pid, now, now, slots, version))

    def worker_heartbeat(self, wid: str, running: int, status: str = "running") -> None:
        self.db.execute("UPDATE workers SET heartbeat_at = %s, running = %s, status = %s WHERE id = %s",
                        (time.time(), running, status, wid))

    def workers(self, stale_after: float = 3600) -> list[dict]:
        now = time.time()
        rows = self.db.query("SELECT * FROM workers WHERE heartbeat_at > %s ORDER BY started_at DESC",
                             (now - stale_after,))
        for r in rows:
            if r["status"] == "running" and now - (r["heartbeat_at"] or 0) > max(self.lease_s, 30):
                r["status"] = "unresponsive"
        return rows


def _iso(t):
    if t is None:
        return None
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


def _public(r: dict, with_token: bool = False) -> dict:
    out = {k: r[k] for k in ("id", "project", "kind", "config", "run_id", "status", "priority", "submitted_by",
                             "worker", "attempts", "max_attempts", "error", "gates")}
    out["params"] = loads(r.get("params"), {})
    out["cancel_requested"] = bool(r.get("cancel_requested"))
    out["progress"] = {"done": r.get("progress_done"), "planned": r.get("progress_planned")}
    for k in ("submitted_at", "started_at", "finished_at", "heartbeat_at", "lease_until"):
        out[k] = _iso(r.get(k))
    if with_token:
        out["lease_token"] = r.get("lease_token")
    return out
