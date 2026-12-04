"""The enterprise control plane: durable distributed jobs, projects and
project-level access, dataset versioning with blind-set protection, human
review with judge-agreement analytics, and a shared audit trail.

server.yaml:
  database:
    url: ${secret:zenspector-db-url}     # postgresql://... for several servers; sqlite:///... for one host
  workers:
    enabled: true                     # run jobs in this process (false: API only; use `zenspector worker`)
    slots: 2                          # jobs run at once by this process (old name: max_parallel_runs)
    lease_seconds: 60                 # a dead worker's job is picked up by another after this long
    drain_seconds: 60                 # on shutdown, wait this long for running jobs before handing them back
    max_attempts: 3                   # a job whose worker keeps dying is failed after this many tries
    poll_seconds: 1
  review: {threshold: 0.5, min_n: 20}
  connections:                        # agents / tools / models saved from the dashboard (connections.py)
    encryption_key: ${secret:zenspector-connections-key}   # required with PostgreSQL
    allowed_hosts: ["*.corp.example", "api.openai.com"] # optional allowlist for connection URLs
    test_timeout: 60
"""
from __future__ import annotations

import time
from pathlib import Path

import yaml

from .. import __version__, audit
from .access import DEFAULT_PROJECT, Access
from .connections import Connections
from .datasets import DatasetRegistry
from .db import Database, open_database
from .jobs import JobQueue
from .reviews import Reviews
from .worker import WorkerPool


def _local_db(platform_dir: Path) -> Path:
    """The single-host database file; one created before the rename to Zenspector keeps being used."""
    new, old = platform_dir / "zenspector.db", platform_dir / "evalkit.db"
    return old if old.exists() and not new.exists() else new


def server_storages(cfg: dict):
    """(storage, local) for a server config: the configured result storage, and the local
    working folder runs write to (the same object when storage is local)."""
    from ..storage import build_storage
    from ..storage.local import LocalStorage
    output_dir = cfg.get("output_dir", "results/zenspector")
    storage = build_storage(cfg.get("storage"), default_root=output_dir)
    if isinstance(storage, LocalStorage):
        return storage, storage
    return storage, LocalStorage(root=output_dir)


def open_server(config_path: str | None, slots: int | None = None):
    """(platform, storage, local, cfg) from server.yaml, without starting workers or the API.
    Used by `zenspector worker` and the admin commands (backup, restore, retention, ...)."""
    from ..secrets import resolve_config
    from ..server.app import load_server_config
    cfg = resolve_config(load_server_config(config_path))
    if slots:
        cfg.setdefault("workers", {})["slots"] = slots
    storage, local = server_storages(cfg)
    plat = Platform(cfg, local.root, cfg.get("configs_dir", "configs"), storage_cfg=cfg.get("storage"))
    return plat, storage, local, cfg


class Platform:
    def __init__(self, cfg: dict, local_root: str | Path, configs_dir: str | Path, storage_cfg: dict | None = None,
                 audit_to_db: bool = True):
        self.cfg = cfg
        self.local_root = Path(local_root)
        self.configs_dir = Path(configs_dir)
        self.storage_cfg = storage_cfg
        self.db: Database = open_database(cfg.get("database"), str(_local_db(self.local_root / "_platform")))
        w = cfg.get("workers") or {}
        self.queue = JobQueue(self.db, lease_seconds=w.get("lease_seconds", 60),
                              max_attempts=w.get("max_attempts", 3))
        self.access = Access(self.db)
        self.datasets = DatasetRegistry(self.db)
        self.reviews = Reviews(self.db)
        self.connections = Connections.from_config(self.db, cfg.get("connections"), self.local_root)
        if audit_to_db and (cfg.get("audit") or {}).get("sink", "database") == "database":
            audit.configure_db(self.db)
        self.pool = WorkerPool(self.queue, self.execute, slots=w.get("slots", cfg.get("max_parallel_runs", 2)),
                               poll_seconds=w.get("poll_seconds", 1.0), drain_seconds=w.get("drain_seconds", 60),
                               version=__version__)
        self.workers_enabled = bool(w.get("enabled", True))

    # ----- configs (project-scoped) -----
    def config_path(self, project: str, name: str) -> Path:
        """<configs_dir>/<project>/<name>.yaml; the default project also sees <configs_dir>/<name>.yaml."""
        p = self.configs_dir / project / f"{name}.yaml"
        if p.is_file():
            return p
        if project == DEFAULT_PROJECT:
            p = self.configs_dir / f"{name}.yaml"
            if p.is_file():
                return p
        raise FileNotFoundError(f"no config '{name}' in project '{project}'")

    def configs(self, project: str) -> list[str]:
        names = set()
        d = self.configs_dir / project
        if d.is_dir():
            names |= {f.stem for f in d.glob("*.yaml")}
        if project == DEFAULT_PROJECT and self.configs_dir.is_dir():
            names |= {f.stem for f in self.configs_dir.glob("*.yaml")}
        return sorted(names)

    # ----- runs registry -----
    def register_run(self, run_id: str, project: str, config: str | None, actor: str, job_id: str | None,
                     dataset: dict | None = None) -> None:
        ds = dataset or {}
        self.db.execute(
            "INSERT INTO runs (run_id, project, config, dataset, dataset_version, dataset_split, blind, job_id, "
            "created_by, created_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (run_id, project, config, ds.get("name"), ds.get("version"), ds.get("split"),
             1 if ds.get("split") == "blind" else 0, job_id, actor, time.time()))

    def run_record(self, run_id: str) -> dict | None:
        return self.db.one("SELECT * FROM runs WHERE run_id = %s", (run_id,))

    def run_records(self) -> dict[str, dict]:
        return {r["run_id"]: r for r in self.db.query("SELECT * FROM runs")}

    def _connection_overrides(self, project: str, config_file: Path) -> dict:
        """Full plugin blocks for the config's {connection: name} references (secrets decrypted here,
        in the worker, and never written to the run's files)."""
        raw = yaml.safe_load(config_file.read_text(encoding="utf-8")) or {}
        return self.connections.resolve_config(project, raw) if isinstance(raw, dict) else {}

    # ----- job execution -----
    def execute(self, job: dict, stop: dict, progress) -> dict:
        from .. import runner
        p = job.get("params") or {}
        rid = job["run_id"]
        log = (lambda *a: None)
        overrides: dict = {"output_dir": str(self.local_root), "_project": job["project"]}
        if self.storage_cfg and self.storage_cfg.get("type", "local") != "local":
            overrides["storage"] = self.storage_cfg
        if p.get("resume"):
            run_dir = self.local_root / rid
            if not (run_dir / "config.yaml").is_file():
                self._pull_run(rid)
            overrides.update(self._connection_overrides(job["project"], run_dir / "config.yaml"))
            report, run_dir = runner.run(None, resume=str(run_dir), log=log, stop=stop, on_progress=progress,
                                         overrides={k: v for k, v in overrides.items() if k != "output_dir"})
        else:
            ds = p.get("dataset")
            if ds:
                f = self.datasets.materialize(job["project"], ds["name"], ds["version"], self.local_root)
                overrides["dataset"] = {"path": str(f)}
                overrides["_dataset_ref"] = ds
            if p.get("config_text"):        # built by the server from a config and/or connections
                path = self.local_root / "_platform" / "generated" / f"{rid}.yaml"
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(p["config_text"], encoding="utf-8")
            else:
                path = self.config_path(job["project"], job["config"])
            overrides.update(self._connection_overrides(job["project"], path))
            report, run_dir = runner.run(str(path), limit=p.get("limit"),
                                         run_id=rid, overrides=overrides, log=log, stop=stop, on_progress=progress)
        if report is None:
            return {"run_id": rid, "complete": False}
        gates = "FAILED" if report.get("gate_failures") else None if report.get("gates_checked") == 0 else "PASSED"
        return {"run_id": rid, "gates": gates, "complete": True}

    def _pull_run(self, rid: str) -> None:
        """Resuming on a host that never saw the run: fetch it from shared storage."""
        from ..storage import build_storage
        if not self.storage_cfg or self.storage_cfg.get("type", "local") == "local":
            raise FileNotFoundError(f"run '{rid}' is not on this host and no shared storage is configured")
        st = build_storage(self.storage_cfg)
        for name in ("config.yaml", "cases.jsonl", "meta.json"):
            text = st.read_text(f"{rid}/{name}")
            if text is not None:
                (self.local_root / rid).mkdir(parents=True, exist_ok=True)
                (self.local_root / rid / name).write_text(text, encoding="utf-8")

    def start(self) -> None:
        if self.workers_enabled:
            self.pool.start()

    def shutdown(self, drain_seconds: float | None = None) -> dict:
        return self.pool.stop(drain_seconds)

    def health(self) -> dict:
        h = self.db.health()
        h["workers_here"] = {"enabled": self.workers_enabled, "slots": self.pool.slots,
                             "running": len(self.pool.running), "id": self.pool.id}
        h["queue"] = self.queue.counts()
        return h


__all__ = ["Platform", "open_server", "server_storages", "Database", "JobQueue", "WorkerPool", "Access",
           "DatasetRegistry", "Reviews", "Connections", "DEFAULT_PROJECT"]
