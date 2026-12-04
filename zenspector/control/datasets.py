"""Dataset registry: versions, splits, blind-set protection and leakage checks.

* A dataset belongs to a project and has a split: dev (tuning), validation
  (model selection) or blind (final, held-out measurement).
* Versions are immutable and numbered (v1, v2, ...); each stores its content,
  SHA-256 and the parent version it replaced. Uploading identical content
  returns the existing version instead of creating a new one.
* Every run records the exact dataset version it used; the run also freezes a
  copy of its cases, so a result can always be traced and reproduced.
* Blind datasets are always protected: their questions and answers, and the
  per-case results of runs on them, are visible only to project maintainers
  and owners. Others can run evaluations on them and see aggregate scores,
  which is what a held-out set is for. A limit on runs per version
  (max_runs_per_version) stops people from tuning against the blind set by
  re-running it until the score looks good.
* Leakage check: each case's question is normalized and fingerprinted. A new
  version is rejected if any of its questions already appears in a dataset of
  another split in the same project (dev vs validation vs blind). Only counts
  are reported, so the check cannot be used to discover blind questions.
"""
from __future__ import annotations

import hashlib
import json
import re
import tempfile
import time
import unicodedata
from pathlib import Path

from .. import audit
from ..errors import AccessDeniedError, ConflictError
from .db import Database, dumps, loads, valid_slug

SPLITS = ("dev", "validation", "blind")


def normalize(text: str) -> str:
    t = unicodedata.normalize("NFKC", text or "").lower()
    t = re.sub(r"[^\w\s]", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def fingerprints(cases: list[dict]) -> list[str]:
    out = set()
    for c in cases:
        inp = c.get("input")
        if isinstance(inp, list):      # multi-turn: fingerprint the conversation
            inp = " ".join(str(t.get("content", t)) if isinstance(t, dict) else str(t) for t in inp)
        n = normalize(str(inp or ""))
        if n:
            out.add(hashlib.sha256(n.encode("utf-8")).hexdigest()[:24])
    return sorted(out)


class DatasetRegistry:
    def __init__(self, db: Database):
        self.db = db

    # ----- datasets -----
    def create(self, project: str, name: str, split: str, actor, description: str = "",
               max_runs_per_version: int | None = None) -> dict:
        valid_slug(name, "dataset")
        if split not in SPLITS:
            raise ValueError(f"split must be one of {', '.join(SPLITS)}")
        if self.meta(project, name):
            raise ValueError(f"dataset '{name}' already exists in project '{project}'")
        self.db.execute(
            "INSERT INTO dataset_meta (project, name, split, protected, max_runs_per_version, description, "
            "created_by, created_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
            (project, name, split, 1 if split == "blind" else 0, max_runs_per_version, description or "",
             actor.name, time.time()))
        self._event(project, name, None, actor.name, "created", {"split": split})
        audit.emit("dataset.created", project=project, dataset=name, split=split)
        return self.meta(project, name)

    def meta(self, project: str, name: str) -> dict | None:
        return self.db.one("SELECT * FROM dataset_meta WHERE project = %s AND name = %s", (project, name))

    def set_policy(self, project: str, name: str, actor, split: str | None = None, protected: bool | None = None,
                   max_runs_per_version: int | None = -1, description: str | None = None) -> dict:
        m = self.meta(project, name)
        if not m:
            raise KeyError(name)
        new = dict(m)
        if split is not None:
            if split not in SPLITS:
                raise ValueError(f"split must be one of {', '.join(SPLITS)}")
            if m["split"] == "blind" and split != "blind":
                raise ValueError("a blind dataset cannot be moved to another split (its questions may already have "
                                 "been held out); create a new dataset instead")
            if split != m["split"]:
                self._check_leakage(project, name, split, self._all_fingerprints(project, name))
            new["split"] = split
        if protected is not None:
            if new["split"] == "blind" and not protected:
                raise ValueError("blind datasets are always protected")
            new["protected"] = 1 if protected else 0
        if new["split"] == "blind":
            new["protected"] = 1
        if max_runs_per_version != -1:
            new["max_runs_per_version"] = max_runs_per_version
        if description is not None:
            new["description"] = description
        self.db.execute("UPDATE dataset_meta SET split = %s, protected = %s, max_runs_per_version = %s, "
                        "description = %s WHERE project = %s AND name = %s",
                        (new["split"], new["protected"], new["max_runs_per_version"], new["description"],
                         project, name))
        changes = {k: [m[k], new[k]] for k in ("split", "protected", "max_runs_per_version", "description")
                   if m[k] != new[k]}
        if changes:
            self._event(project, name, None, actor.name, "policy-changed", changes)
            audit.emit("dataset.policy.changed", project=project, dataset=name,
                       changes={k: v for k, v in changes.items() if k != "description"})
        return self.meta(project, name)

    def list(self, project: str) -> list[dict]:
        out = []
        for m in self.db.query("SELECT * FROM dataset_meta WHERE project = %s ORDER BY name", (project,)):
            latest = self.db.one("SELECT version, seq, sha256, cases, created_at, created_by FROM dataset_versions "
                                 "WHERE project = %s AND name = %s ORDER BY seq DESC LIMIT 1", (project, m["name"]))
            n = self.db.one("SELECT COUNT(*) AS n FROM dataset_versions WHERE project = %s AND name = %s",
                            (project, m["name"]))
            out.append({**m, "protected": bool(m["protected"]), "latest": latest, "versions": int(n["n"])})
        return out

    # ----- versions -----
    def add_version(self, project: str, name: str, body: bytes, actor, note: str = "",
                    can_write_protected: bool = False) -> dict:
        m = self.meta(project, name)
        if not m:
            raise KeyError(name)
        if m["protected"] and not can_write_protected:
            raise AccessDeniedError(f"dataset '{name}' is protected ({m['split']}): only maintainers can add versions")
        cases = _parse_cases(body)
        sha = hashlib.sha256(body).hexdigest()
        latest = self.db.one("SELECT version, seq, sha256 FROM dataset_versions WHERE project = %s AND name = %s "
                             "ORDER BY seq DESC LIMIT 1", (project, name))
        if latest and latest["sha256"] == sha:
            return {**self.version_info(project, name, latest["version"]), "unchanged": True}
        fps = fingerprints(cases)
        self._check_leakage(project, name, m["split"], fps)
        with self.db.transaction(lock=f"dataset:{project}/{name}"):
            row = self.db.one("SELECT MAX(seq) AS s FROM dataset_versions WHERE project = %s AND name = %s",
                              (project, name))
            seq = int(row["s"] or 0) + 1 if row else 1
            version = f"v{seq}"
            self.db.execute(
                "INSERT INTO dataset_versions (project, name, version, seq, sha256, cases, body, parent, note, "
                "fingerprints, created_by, created_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (project, name, version, seq, sha, len(cases), body.decode("utf-8"),
                 latest["version"] if latest else None, note or "", dumps(fps), actor.name, time.time()))
        self._event(project, name, version, actor.name, "version-added",
                    {"cases": len(cases), "sha256": sha, "parent": latest["version"] if latest else None})
        audit.emit("dataset.version.added", project=project, dataset=name, version=version, cases=len(cases),
                   sha256=sha, split=m["split"])
        return self.version_info(project, name, version)

    def resolve(self, project: str, name: str, version: str | None) -> str:
        if not version or version == "latest":
            r = self.db.one("SELECT version FROM dataset_versions WHERE project = %s AND name = %s "
                            "ORDER BY seq DESC LIMIT 1", (project, name))
            if not r:
                raise KeyError(f"{name} has no versions")
            return r["version"]
        return version

    def version_info(self, project: str, name: str, version: str) -> dict | None:
        r = self.db.one("SELECT project, name, version, seq, sha256, cases, parent, note, created_by, created_at "
                        "FROM dataset_versions WHERE project = %s AND name = %s AND version = %s",
                        (project, name, version))
        return r

    def body(self, project: str, name: str, version: str) -> str | None:
        r = self.db.one("SELECT body FROM dataset_versions WHERE project = %s AND name = %s AND version = %s",
                        (project, name, version))
        return r["body"] if r else None

    def versions(self, project: str, name: str) -> list[dict]:
        return self.db.query("SELECT version, seq, sha256, cases, parent, note, created_by, created_at "
                             "FROM dataset_versions WHERE project = %s AND name = %s ORDER BY seq DESC",
                             (project, name))

    def diff(self, project: str, name: str, a: str, b: str) -> dict:
        """Case ids added / removed / changed between two versions."""
        ca, cb = (_by_id(self.body(project, name, v) or "") for v in (a, b))
        return {"from": a, "to": b, "added": sorted(set(cb) - set(ca)), "removed": sorted(set(ca) - set(cb)),
                "changed": sorted(k for k in set(ca) & set(cb) if ca[k] != cb[k])}

    def history(self, project: str, name: str) -> list[dict]:
        rows = self.db.query("SELECT version, ts, actor, event, detail FROM dataset_events WHERE project = %s AND "
                             "name = %s ORDER BY ts", (project, name))
        for r in rows:
            r["detail"] = loads(r["detail"], {})
        return rows

    def runs_on(self, project: str, name: str, version: str) -> int:
        r = self.db.one("SELECT COUNT(*) AS n FROM runs WHERE project = %s AND dataset = %s AND dataset_version = %s",
                        (project, name, version))
        return int(r["n"]) if r else 0

    def check_run_allowed(self, project: str, name: str, version: str) -> None:
        m = self.meta(project, name)
        if m and m["max_runs_per_version"]:
            used = self.runs_on(project, name, version)
            if used >= m["max_runs_per_version"]:
                raise ConflictError(f"dataset {name}@{version} allows {m['max_runs_per_version']} run(s) and has "
                                    f"had {used}; ask a maintainer for a new version or a higher limit",
                                    {"limit": m["max_runs_per_version"], "used": used})

    def materialize(self, project: str, name: str, version: str, root: str | Path) -> Path:
        """Write a version to a file a run can read (content-addressed, so concurrent writers agree)."""
        info = self.version_info(project, name, version)
        if not info:
            raise KeyError(f"{name}@{version}")
        d = Path(root) / "_datasets" / project
        d.mkdir(parents=True, exist_ok=True)
        f = d / f"{name}@{version}-{info['sha256'][:12]}.jsonl"
        if not f.is_file():
            tmp = d / f".{f.name}.{time.time_ns()}.tmp"
            tmp.write_text(self.body(project, name, version), encoding="utf-8")
            tmp.replace(f)
        return f

    # ----- internals -----
    def _all_fingerprints(self, project: str, name: str) -> list[str]:
        fps = set()
        for r in self.db.query("SELECT fingerprints FROM dataset_versions WHERE project = %s AND name = %s",
                               (project, name)):
            fps |= set(loads(r["fingerprints"], []))
        return sorted(fps)

    def _check_leakage(self, project: str, name: str, split: str, fps: list[str]) -> None:
        mine = set(fps)
        if not mine:
            return
        clashes = []
        for other in self.db.query("SELECT name, split FROM dataset_meta WHERE project = %s AND name <> %s",
                                   (project, name)):
            if other["split"] == split:
                continue
            theirs = set(self._all_fingerprints(project, other["name"]))
            n = len(mine & theirs)
            if n:
                clashes.append({"dataset": other["name"], "split": other["split"], "overlapping_questions": n})
        if clashes:
            total = sum(c["overlapping_questions"] for c in clashes)
            raise ConflictError(f"leakage check failed: {total} question(s) also appear in another split "
                                f"({', '.join(c['dataset'] + ' [' + c['split'] + ']' for c in clashes)}). "
                                "Remove them; dev, validation and blind sets must not share questions.",
                                {"clashes": clashes})

    def _event(self, project, name, version, actor, event, detail):
        self.db.execute("INSERT INTO dataset_events (project, name, version, ts, actor, event, detail) "
                        "VALUES (%s, %s, %s, %s, %s, %s, %s)",
                        (project, name, version, time.time(), actor, event, dumps(detail)))


def _parse_cases(body: bytes) -> list[dict]:
    from ..dataset import load_cases
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "upload.jsonl"
        p.write_bytes(body)
        try:
            load_cases(p)                 # validates JSON, required fields, duplicate ids
        except Exception as e:
            raise ValueError(f"invalid dataset: {e}") from e
    return [json.loads(line) for line in body.decode("utf-8").splitlines() if line.strip()]


def _by_id(text: str) -> dict:
    out = {}
    for line in text.splitlines():
        if line.strip():
            c = json.loads(line)
            out[str(c.get("id"))] = json.dumps(c, sort_keys=True)
    return out
