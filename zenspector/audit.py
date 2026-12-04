"""Append-only audit log: who did what, when.

Each line is a JSON event chained to the previous one by hash, so any edit or
deletion in the middle of the file is detectable (python -m zenspector audit-verify).
Events never contain answers, documents or secrets: only ids, counts and outcomes.

Location: ZENSPECTOR_AUDIT_LOG, or <output_dir>/_audit/audit.jsonl by default.
With a control-plane database (the API server configures one), events go to its
audit_events table instead, so every server and worker writes one shared chain;
appends are serialized by a database lock.
Actor: ZENSPECTOR_ACTOR (the API sets it per request from the signed-in user),
otherwise the OS user.
"""
from __future__ import annotations

import contextvars
import getpass
import hashlib
import json
import os
import socket
import threading
from datetime import datetime, timezone
from pathlib import Path

_lock = threading.Lock()
_db = None          # zenspector.platform.db.Database when the server configured one


def configure_db(db) -> None:
    """Send events to the control-plane database (None: back to the file)."""
    global _db
    _db = db
_actor: contextvars.ContextVar[str | None] = contextvars.ContextVar("zenspector_actor", default=None)
_FORBIDDEN = {"answer", "text", "content", "prompt", "api_key", "token", "password", "secret"}


def default_path() -> Path:
    return Path(os.environ.get("ZENSPECTOR_AUDIT_LOG", "results/zenspector/_audit/audit.jsonl"))


_request_id: contextvars.ContextVar[str | None] = contextvars.ContextVar("zenspector_audit_request_id", default=None)


def set_request_id(rid: str | None):
    """Tag events with the HTTP request that caused them (joins the audit trail to access logs)."""
    return _request_id.set(rid)


def reset_request_id(token) -> None:
    _request_id.reset(token)


def set_actor(actor: str | None):
    """Set the acting user for this thread/request (returns a reset token)."""
    return _actor.set(actor)


def current_actor() -> str:
    a = _actor.get() or os.environ.get("ZENSPECTOR_ACTOR")
    if a:
        return a
    try:
        return f"{getpass.getuser()}@{socket.gethostname()}"
    except Exception:
        return "unknown"


def _last_hash(path: Path) -> str:
    if not path.exists() or path.stat().st_size == 0:
        return "0" * 64
    with path.open("rb") as f:
        f.seek(max(0, path.stat().st_size - 4096))
        lines = f.read().decode("utf-8", "replace").strip().splitlines()
    try:
        return json.loads(lines[-1])["hash"]
    except (ValueError, KeyError, IndexError):
        return "0" * 64


def emit(event: str, path: str | Path | None = None, **fields) -> dict | None:
    """Record an event. Never raises: auditing must not break a run.
    `path` is the audit FILE to write to (tests, tools); never use it as an event field."""
    if os.environ.get("ZENSPECTOR_AUDIT", "on").lower() == "off":
        return None
    clean = {k: v for k, v in fields.items() if k.lower() not in _FORBIDDEN}
    rid = _request_id.get()
    if rid and "request_id" not in clean:
        clean["request_id"] = rid
    if _db is not None and path is None:
        try:
            return _emit_db(_db, event, clean)
        except Exception:
            return None
    path = Path(path) if path else default_path()
    try:
        with _lock:
            path.parent.mkdir(parents=True, exist_ok=True)
            prev = _last_hash(path)
            entry = {"ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
                     "actor": current_actor(), "event": event, **clean, "prev": prev}
            body = json.dumps(entry, sort_keys=True, ensure_ascii=False, default=str)
            entry["hash"] = hashlib.sha256((prev + body).encode("utf-8")).hexdigest()
            with path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False, default=str) + "\n")
                f.flush()
                os.fsync(f.fileno())
        return entry
    except Exception:
        return None


def _emit_db(db, event: str, clean: dict) -> dict:
    with db.transaction(lock="zenspector-audit"):
        last = db.one("SELECT seq, hash FROM audit_events ORDER BY seq DESC LIMIT 1")
        prev, seq = (last["hash"], int(last["seq"]) + 1) if last else ("0" * 64, 1)
        entry = {"ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
                 "actor": current_actor(), "event": event, **clean, "prev": prev}
        body = json.dumps(entry, sort_keys=True, ensure_ascii=False, default=str)
        entry["hash"] = hashlib.sha256((prev + body).encode("utf-8")).hexdigest()
        fields = {k: v for k, v in entry.items() if k not in ("ts", "actor", "event", "prev", "hash")}
        db.execute("INSERT INTO audit_events (seq, ts, actor, event, fields, prev, hash) VALUES (%s, %s, %s, %s, %s, %s, %s)",
                   (seq, entry["ts"], entry["actor"], event, json.dumps(fields, ensure_ascii=False, default=str),
                    prev, entry["hash"]))
    return entry


def _db_entries(db, limit: int | None = None) -> list[dict]:
    sql = "SELECT seq, ts, actor, event, fields, prev, hash FROM audit_events ORDER BY seq"
    rows = db.query(sql) if limit is None else list(reversed(db.query(
        "SELECT seq, ts, actor, event, fields, prev, hash FROM audit_events ORDER BY seq DESC LIMIT %s", (limit,))))
    out = []
    for r in rows:
        e = {"ts": r["ts"], "actor": r["actor"], "event": r["event"], **json.loads(r["fields"] or "{}"),
             "prev": r["prev"], "hash": r["hash"]}
        out.append(e)
    return out


def recent(limit: int = 500, path: str | Path | None = None) -> list[dict]:
    """The latest events (from the database when configured, else the file)."""
    if _db is not None and path is None:
        return _db_entries(_db, limit)
    path = Path(path) if path else default_path()
    lines = path.read_text(encoding="utf-8").splitlines()[-limit:] if path.exists() else []
    return [json.loads(l) for l in lines if l.strip()]


def verify_entries(entries) -> tuple[bool, str]:
    prev, count = "0" * 64, 0
    for n, entry in enumerate(entries, 1):
        entry = dict(entry)
        count += 1
        h = entry.pop("hash", None)
        if entry.get("prev") != prev:
            return False, f"event {n}: chain broken (an earlier event was edited or removed)"
        body = json.dumps(entry, sort_keys=True, ensure_ascii=False, default=str)
        if hashlib.sha256((prev + body).encode("utf-8")).hexdigest() != h:
            return False, f"event {n}: contents were modified"
        prev = h
    return True, f"{count} event(s), chain intact"


def verify_db(db) -> tuple[bool, str]:
    return verify_entries(_db_entries(db))


def verify(path: str | Path | None = None) -> tuple[bool, str]:
    """Check the hash chain. Returns (ok, message)."""
    if _db is not None and path is None:
        return verify_db(_db)
    path = Path(path) if path else default_path()
    if not path.exists():
        return True, "no audit log yet"
    prev = "0" * 64
    count = 0
    for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        count += 1
        entry = json.loads(line)
        h = entry.pop("hash", None)
        if entry.get("prev") != prev:
            return False, f"line {n}: chain broken (an earlier line was edited or removed)"
        body = json.dumps(entry, sort_keys=True, ensure_ascii=False, default=str)
        if hashlib.sha256((prev + body).encode("utf-8")).hexdigest() != h:
            return False, f"line {n}: contents were modified"
        prev = h
    return True, f"{count} event(s), chain intact"
