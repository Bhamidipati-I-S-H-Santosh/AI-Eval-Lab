"""Backup, restore, retention and project deletion.

    python -m zenspector backup    --config server.yaml --out /backups [--keep 7]
    python -m zenspector backup-verify /backups/zenspector-backup-20261130-020000
    python -m zenspector restore   --config server.yaml --from /backups/zenspector-backup-...  [--force]
    python -m zenspector retention --config server.yaml [--dry-run]
    python -m zenspector delete-project PROJECT --config server.yaml --confirm PROJECT

A backup is a folder: control/<table>.jsonl (every control-plane table, in a
portable format, so a SQLite backup can be restored into PostgreSQL and back),
results/objects/... (every stored run file), results/records/<run>.jsonl (per-
case records of object/database storage), and manifest.json with a SHA-256 of
every file. backup-verify re-checks all hashes; restore verifies before it
writes anything, and re-checks the audit hash chain afterwards.

For PostgreSQL in production also use its native backups (point-in-time
recovery); this backup is engine-independent and covers result storage too.

server.yaml:
  retention:
    runs_days: 90                 # delete runs (results, reports, reviews) older than this; null = keep
    jobs_days: 30                 # delete finished/failed/cancelled job records and their timelines
    projects: {hr-bot: 365}       # per-project overrides of runs_days
    keep_blind_runs: true         # never delete runs on blind datasets (the final, audited measurements)
The audit trail is never deleted by retention (the hash chain starts at the
first event); archive it to write-once storage instead.
"""
from __future__ import annotations

import hashlib
import json
import shutil
import time
from datetime import datetime, timezone
from pathlib import Path

from .. import __version__, audit
from ..errors import ConfigError, ConflictError
from .db import Database

# order matters for restore readability only (no foreign keys)
TABLES = ["projects", "members", "api_keys", "dataset_meta", "dataset_versions", "dataset_events", "runs",
          "jobs", "job_events", "workers", "reviews", "audit_events", "connections"]
_SKIP_PREFIXES = ("_platform/", "_cache/", "_ui/", "_health/", "_datasets/", "_audit/")


def _sha(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _safe_rel(key: str) -> str:
    rel = key.replace("\\", "/")
    if rel.startswith("/") or ".." in rel.split("/"):
        raise ConfigError(f"unsafe storage key in backup: {key!r}")
    return rel


def backup(db: Database, storage, out_root: str | Path, keep: int | None = None, log=print) -> Path:
    from ..storage.local import LocalStorage
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    out = Path(out_root) / f"zenspector-backup-{stamp}"
    tmp = Path(out_root) / f".zenspector-backup-{stamp}.partial"
    if tmp.exists():
        shutil.rmtree(tmp)
    (tmp / "control").mkdir(parents=True)
    manifest = {"format": 1, "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "zenspector_version": __version__, "database": db.describe(), "schema_version": db.schema_version(),
                "tables": {}, "files": {}}
    for t in TABLES:
        rows = db.query(f"SELECT * FROM {t}")
        p = tmp / "control" / f"{t}.jsonl"
        p.write_text("".join(json.dumps(r, ensure_ascii=False, default=str) + "\n" for r in rows), encoding="utf-8",
                     newline="")
        manifest["tables"][t] = len(rows)
    n_obj = n_rec = 0
    if storage is not None:
        local = isinstance(storage, LocalStorage)
        for key in storage.list(""):
            if key.startswith(_SKIP_PREFIXES) or key.endswith(".tmp"):
                continue
            text = storage.read_text(key)
            if text is None:
                continue
            dst = tmp / "results" / "objects" / _safe_rel(key)
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_text(text, encoding="utf-8", newline="")      # byte-for-byte on every OS
            n_obj += 1
        if not local:                       # object/database storage keeps per-case records separately
            for rid in storage.list_runs():
                recs = storage.read_records(rid)
                if recs:
                    dst = tmp / "results" / "records" / f"{_safe_rel(rid)}.jsonl"
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    dst.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in recs), encoding="utf-8",
                                   newline="")
                    n_rec += len(recs)
    for f in sorted(tmp.rglob("*")):
        if f.is_file():
            manifest["files"][f.relative_to(tmp).as_posix()] = _sha(f)
    manifest["results"] = {"objects": n_obj, "records": n_rec}
    (tmp / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    tmp.replace(out)                         # a backup only appears once it is complete
    audit.emit("backup.created", backup=out.name, tables=sum(manifest["tables"].values()), objects=n_obj, records=n_rec)
    log(f"backup: {sum(manifest['tables'].values())} rows, {n_obj} objects, {n_rec} records -> {out}")
    if keep:
        olds = sorted((p for pre in ("zenspector", "evalkit") for p in Path(out_root).glob(f"{pre}-backup-*") if p.is_dir()),
                      key=lambda p: p.name.split("-backup-", 1)[1])     # evalkit-: backups from before the rename
        for p in olds[:-int(keep)]:
            shutil.rmtree(p)
            log(f"backup: removed old backup {p.name} (keep {keep})")
    return out


def verify_backup(path: str | Path) -> tuple[bool, list[str]]:
    path = Path(path)
    mf = path / "manifest.json"
    if not mf.is_file():
        return False, ["manifest.json missing"]
    m = json.loads(mf.read_text(encoding="utf-8"))
    problems = []
    for rel, digest in m.get("files", {}).items():
        f = path / rel
        if not f.is_file():
            problems.append(f"missing: {rel}")
        elif _sha(f) != digest:
            problems.append(f"modified: {rel}")
    listed = set(m.get("files", {}))
    for f in path.rglob("*"):
        if f.is_file() and f.name != "manifest.json" and f.relative_to(path).as_posix() not in listed:
            problems.append(f"unexpected file: {f.relative_to(path).as_posix()}")
    for t, n in m.get("tables", {}).items():
        f = path / "control" / f"{t}.jsonl"
        if f.is_file():
            rows = sum(1 for line in f.read_text(encoding="utf-8").splitlines() if line.strip())
            if rows != n:
                problems.append(f"table {t}: {rows} rows, manifest says {n}")
    return not problems, problems


def _target_empty(db: Database) -> list[str]:
    busy = []
    for t in ("runs", "jobs", "dataset_versions", "reviews", "audit_events", "api_keys", "members", "connections"):
        r = db.one(f"SELECT COUNT(*) AS n FROM {t}")
        if r and int(r["n"]):
            busy.append(f"{t}: {r['n']} rows")
    r = db.one("SELECT COUNT(*) AS n FROM projects WHERE id <> 'default'")
    if r and int(r["n"]):
        busy.append(f"projects: {r['n']} rows")
    return busy


def restore(db: Database, storage, src: str | Path, force: bool = False, log=print) -> dict:
    src = Path(src)
    ok, problems = verify_backup(src)
    if not ok:
        raise ConfigError("backup failed verification, nothing restored: " + "; ".join(problems[:5]))
    busy = _target_empty(db)
    if busy and not force:
        raise ConflictError("the target already holds data (" + ", ".join(busy) +
                            "). Restore into an empty database, or pass --force to replace it.", {"existing": busy})
    m = json.loads((src / "manifest.json").read_text(encoding="utf-8"))
    counts = {}
    cols_of = {}
    with db.transaction(lock="zenspector-restore"):
        for t in TABLES:
            db.execute(f"DELETE FROM {_ident(t, TABLES)}")
        for t in TABLES:
            f = src / "control" / f"{t}.jsonl"
            if not f.is_file():
                continue
            n = 0
            for line in f.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                row = json.loads(line)
                if t not in cols_of:
                    cols_of[t] = _columns(db, t)
                row = {k: v for k, v in row.items() if k in cols_of[t]}
                ks = [_ident(k, cols_of[t]) for k in row]
                db.execute(f"INSERT INTO {t} ({', '.join(ks)}) VALUES ({', '.join(['%s'] * len(ks))})",
                           [row[k] for k in ks])
                n += 1
            counts[t] = n
    objs = recs = 0
    if storage is not None:
        base = src / "results" / "objects"
        if base.is_dir():
            for f in sorted(base.rglob("*")):
                if f.is_file():
                    storage.write_text(_safe_rel(f.relative_to(base).as_posix()), f.read_bytes().decode("utf-8"))
                    objs += 1
        rbase = src / "results" / "records"
        if rbase.is_dir():
            from ..storage import record_key
            for f in sorted(rbase.glob("*.jsonl")):
                for line in f.read_text(encoding="utf-8").splitlines():
                    if line.strip():
                        r = json.loads(line)
                        storage.append_record(f.stem, record_key(r["case_id"], r["repeat"]), r)
                        recs += 1
    chain_ok, msg = audit.verify_db(db)
    if not chain_ok:
        raise ConfigError(f"restored audit trail failed verification: {msg}")
    audit.emit("backup.restored", source=src.name, created_at=m.get("created_at"),
               rows=sum(counts.values()), objects=objs, records=recs)
    log(f"restore: {sum(counts.values())} rows, {objs} objects, {recs} records from {src.name}; audit chain: {msg}")
    return {"rows": counts, "objects": objs, "records": recs, "audit": msg}


_IDENT = __import__("re").compile(r"^[a-z_][a-z0-9_]{0,62}$")


def _ident(name: str, allowed) -> str:
    """Identifiers are interpolated into SQL only after this check (values are always bound)."""
    if not _IDENT.match(name or "") or name not in allowed:
        raise ConfigError(f"unexpected SQL identifier {name!r}")
    return name


def _columns(db: Database, table: str) -> set[str]:
    if db.dialect == "sqlite":
        return {r["name"] for r in db.query(f"PRAGMA table_info({table})")}
    return {r["column_name"] for r in db.query(
        "SELECT column_name FROM information_schema.columns WHERE table_name = %s", (table,))}


# ---------- retention ----------
def _delete_run(storage, local, rid: str) -> int:
    n = 0
    if local is not None:
        n += local.delete_run(rid)
    if storage is not None and storage is not local:
        n += storage.delete_run(rid)
    return n


def apply_retention(plat, storage, local, policy: dict | None, now: float | None = None,
                    dry_run: bool = False, log=print) -> dict:
    policy = policy or {}
    now = now or time.time()
    runs_days = policy.get("runs_days", 90)
    jobs_days = policy.get("jobs_days", 30)
    per_project = policy.get("projects") or {}
    keep_blind = bool(policy.get("keep_blind_runs", True))
    db = plat.db
    out = {"runs": [], "jobs": 0, "workers": 0, "dry_run": dry_run}
    registered = {r["run_id"]: r for r in db.query("SELECT run_id, project, blind, created_at FROM runs")}
    candidates = dict(registered)
    for store in [s for s in (local, storage) if s is not None]:      # runs started from the CLI
        for rid in store.list_runs():
            if rid in candidates or rid.startswith(("_", "monitoring", "otel")):
                continue
            created = _created_from_meta(store, rid)
            if created is not None:
                candidates[rid] = {"run_id": rid, "project": "default", "blind": 0, "created_at": created}
    for rid, r in candidates.items():
        days = per_project.get(r["project"], runs_days)
        if days is None or (keep_blind and r.get("blind")):
            continue
        if r["created_at"] and r["created_at"] < now - float(days) * 86400:
            out["runs"].append(rid)
            if not dry_run:
                _delete_run(storage, local, rid)
                db.execute("DELETE FROM reviews WHERE run_id = %s", (rid,))
                db.execute("DELETE FROM runs WHERE run_id = %s", (rid,))
    if jobs_days is not None:
        old = db.query("SELECT id FROM jobs WHERE status IN ('finished', 'failed', 'cancelled') AND finished_at < %s",
                       (now - float(jobs_days) * 86400,))
        out["jobs"] = len(old)
        if not dry_run:
            for j in old:
                db.execute("DELETE FROM job_events WHERE job_id = %s", (j["id"],))
                db.execute("DELETE FROM jobs WHERE id = %s", (j["id"],))
    stale = db.query("SELECT id FROM workers WHERE heartbeat_at < %s", (now - 7 * 86400,))
    out["workers"] = len(stale)
    if not dry_run:
        for w in stale:
            db.execute("DELETE FROM workers WHERE id = %s", (w["id"],))
        audit.emit("retention.applied", runs=len(out["runs"]), jobs=out["jobs"], workers=out["workers"],
                   runs_days=runs_days, jobs_days=jobs_days)
    log(f"retention{' (dry run)' if dry_run else ''}: {len(out['runs'])} run(s), {out['jobs']} job record(s), "
        f"{out['workers']} stale worker record(s)")
    return out


def _created_from_meta(store, rid: str) -> float | None:
    t = store.read_text(f"{rid}/meta.json")
    if t:
        try:
            return datetime.fromisoformat(json.loads(t)["created_at"]).timestamp()
        except (ValueError, KeyError, TypeError):
            pass
    try:
        return datetime.strptime(rid.rsplit("-", 2)[-2] + rid.rsplit("-", 1)[-1], "%Y%m%d%H%M%S").timestamp()
    except (ValueError, IndexError):
        return None


# ---------- project deletion ----------
def delete_project(plat, storage, local, pid: str, confirm: str, log=print) -> dict:
    """Remove a project and everything in it: runs and their results, jobs, datasets,
    reviews, members and keys. The audit trail keeps the record that it happened."""
    from .access import DEFAULT_PROJECT
    if pid == DEFAULT_PROJECT:
        raise ValueError("the default project cannot be deleted")
    if confirm != pid:
        raise ValueError("confirmation does not match the project id")
    db = plat.db
    if not db.one("SELECT id FROM projects WHERE id = %s", (pid,)):
        raise KeyError(f"no project '{pid}'")
    active = db.query("SELECT id FROM jobs WHERE project = %s AND status IN ('queued', 'running')", (pid,))
    if active:
        raise ConflictError(f"project has {len(active)} queued or running job(s); cancel them first",
                            {"jobs": [j["id"] for j in active]})
    runs = [r["run_id"] for r in db.query("SELECT run_id FROM runs WHERE project = %s", (pid,))]
    objects = sum(_delete_run(storage, local, rid) for rid in runs)
    jobs = db.query("SELECT id FROM jobs WHERE project = %s", (pid,))
    counts = {"runs": len(runs), "objects": objects, "jobs": len(jobs)}
    with db.transaction(lock=f"project-delete:{pid}"):
        for j in jobs:
            db.execute("DELETE FROM job_events WHERE job_id = %s", (j["id"],))
        for t in ("jobs", "runs", "reviews", "dataset_versions", "dataset_events", "dataset_meta", "members", "api_keys",
                  "connections"):
            db.execute(f"DELETE FROM {_ident(t, TABLES)} WHERE project = %s", (pid,))
        db.execute("DELETE FROM projects WHERE id = %s", (pid,))
    if local is not None:
        d = Path(local.root) / "_datasets" / pid
        if d.is_dir():
            shutil.rmtree(d, ignore_errors=True)
    audit.emit("project.deleted", project=pid, **counts)
    log(f"deleted project {pid}: {counts}")
    return counts
