"""Human review of judge decisions, and judge-to-human agreement.

A reviewer looks at one answer, sees the score the judge (or rule) gave for
each metric, and records the score they believe is right, with a comment.
Reviews are append-only: a new review by the same reviewer on the same item
supersedes the old one but both are kept, so the history of every decision
stays available for audits and for calibrating the judge.

Agreement, per metric (each reviewer's latest review per item counts once):

  n              reviewed items that also have a judge score
  agreement      share where judge and human agree on pass/fail (score >= threshold), with 95% Wilson range
  kappa          Cohen's kappa: agreement corrected for chance (>= 0.6 substantial, >= 0.8 almost perfect)
  mae / bias     mean |judge - human| and mean (judge - human) (bias > 0: the judge is too lenient)
  judge_pass_human_fail / judge_fail_human_pass   the two kinds of disagreement
  judge_mean / human_mean     the metric with the judge's scores vs with human corrections
  reliability    'reliable' | 'unreliable' | 'insufficient data' (needs min_n items)
  inter_reviewer agreement between reviewers who reviewed the same item

The export (one JSON line per reviewed item: question, answer, judge score,
human score, comment) is the calibration set for improving or replacing the judge.
"""
from __future__ import annotations

import math
import time
import uuid
from collections import defaultdict

from .. import audit
from ..utils import wilson
from .db import Database

JUDGED_EXTRA = {"abstention", "over_abstention", "task_success"}


def judged_metrics() -> set[str]:
    from ..metrics import REGISTRY
    return {n for n, s in REGISTRY.items() if s.needs_judge} | JUDGED_EXTRA


class Reviews:
    def __init__(self, db: Database):
        self.db = db

    def submit(self, project: str, run_id: str, case_id: str, repeat: int, metric: str, human_value: float,
               reviewer: str, judge_value: float | None = None, comment: str = "", judge_model: str | None = None) -> dict:
        if not isinstance(human_value, (int, float)) or isinstance(human_value, bool) or not 0 <= human_value <= 1:
            raise ValueError("human_value must be a number from 0 to 1")
        if not metric or len(metric) > 64:
            raise ValueError("metric required")
        if comment and len(comment) > 4000:
            raise ValueError("comment too long (max 4000 characters)")
        same = self.db.query("SELECT id, supersedes FROM reviews WHERE project = %s AND run_id = %s AND case_id = %s "
                             "AND repeat = %s AND metric = %s AND reviewer = %s",
                             (project, run_id, case_id, int(repeat), metric, reviewer))
        replaced = {r["supersedes"] for r in same if r["supersedes"]}
        heads = [r for r in same if r["id"] not in replaced]       # the current verdict (end of the chain)
        prev = heads[0] if heads else None
        rid = uuid.uuid4().hex[:16]
        self.db.execute(
            "INSERT INTO reviews (id, project, run_id, case_id, repeat, metric, judge_value, human_value, comment, "
            "reviewer, created_at, supersedes, judge_model) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (rid, project, run_id, case_id, int(repeat), metric, judge_value, float(human_value), comment or "",
             reviewer, time.time(), prev["id"] if prev else None, judge_model))
        audit.emit("review.submitted", project=project, run_id=run_id, case_id=case_id, metric=metric,
                   judge_value=judge_value, human_value=human_value, supersedes=prev["id"] if prev else None)
        return {"id": rid, "supersedes": prev["id"] if prev else None}

    def history(self, project: str, run_id: str | None = None, case_id: str | None = None,
                limit: int = 1000) -> list[dict]:
        sql, params = "SELECT * FROM reviews WHERE project = %s", [project]
        if run_id:
            sql += " AND run_id = %s"
            params.append(run_id)
        if case_id:
            sql += " AND case_id = %s"
            params.append(case_id)
        sql += " ORDER BY created_at DESC LIMIT %s"
        params.append(int(limit))
        return self.db.query(sql, params)

    def current(self, project: str, run_id: str | None = None) -> list[dict]:
        """Each reviewer's latest review per (run, case, repeat, metric)."""
        rows = self.history(project, run_id, limit=1_000_000)
        # each new verdict names the one it replaces; that link, not the clock, decides
        # which is current (two verdicts can share a timestamp)
        replaced = {r["supersedes"] for r in rows if r.get("supersedes")}
        latest = {}
        for r in sorted((r for r in rows if r["id"] not in replaced), key=lambda r: r["created_at"]):
            latest[(r["run_id"], r["case_id"], r["repeat"], r["metric"], r["reviewer"])] = r
        return list(latest.values())

    def agreement(self, project: str, run_id: str | None = None, threshold: float = 0.5, min_n: int = 20,
                  min_kappa: float = 0.6, min_agreement: float = 0.8) -> dict:
        cur = self.current(project, run_id)
        judged = judged_metrics()
        by_metric = defaultdict(list)
        for r in cur:
            by_metric[r["metric"]].append(r)
        metrics = {}
        for m, rows in sorted(by_metric.items()):
            pairs = [(r["judge_value"], r["human_value"]) for r in rows if r["judge_value"] is not None]
            st = _stats(pairs, threshold)
            st["inter_reviewer"] = _inter_reviewer(rows, threshold)
            st["source"] = "judge" if m in judged else "rule"
            st["reviews"] = len(rows)
            if st["n"] < min_n:
                st["reliability"] = "insufficient data"
            elif (st["kappa"] is not None and st["kappa"] >= min_kappa) and st["agreement"] >= min_agreement:
                st["reliability"] = "reliable"
            else:
                st["reliability"] = "unreliable"
            st["disagreements"] = sorted(
                ({"run_id": r["run_id"], "case_id": r["case_id"], "repeat": r["repeat"], "reviewer": r["reviewer"],
                  "judge": r["judge_value"], "human": r["human_value"], "comment": r["comment"]}
                 for r in rows if r["judge_value"] is not None and
                 (r["judge_value"] >= threshold) != (r["human_value"] >= threshold)),
                key=lambda d: -abs(d["judge"] - d["human"]))[:50]
            st["by_run"] = _by_run(rows, threshold)
            metrics[m] = st
        return {"project": project, "run_id": run_id, "threshold": threshold, "min_n": min_n,
                "metrics": metrics, "reviewers": sorted({r["reviewer"] for r in cur}),
                "items_reviewed": len({(r["run_id"], r["case_id"], r["repeat"]) for r in cur})}

    def export(self, project: str, run_id: str | None = None) -> list[dict]:
        return [{k: r[k] for k in ("run_id", "case_id", "repeat", "metric", "judge_value", "human_value", "comment",
                                   "reviewer", "judge_model", "created_at")}
                for r in sorted(self.current(project, run_id), key=lambda r: (r["run_id"], r["case_id"], r["metric"]))]


def _stats(pairs, t):
    n = len(pairs)
    if not n:
        return {"n": 0, "agreement": None, "agreement_ci": None, "kappa": None, "mae": None, "bias": None,
                "judge_pass_human_fail": 0, "judge_fail_human_pass": 0, "both_pass": 0, "both_fail": 0,
                "judge_mean": None, "human_mean": None}
    jp = [j >= t for j, _ in pairs]
    hp = [h >= t for _, h in pairs]
    both_pass = sum(a and b for a, b in zip(jp, hp))
    both_fail = sum((not a) and (not b) for a, b in zip(jp, hp))
    jphf = sum(a and not b for a, b in zip(jp, hp))
    jfhp = sum((not a) and b for a, b in zip(jp, hp))
    agree = both_pass + both_fail
    po = agree / n
    pj, ph = sum(jp) / n, sum(hp) / n
    pe = pj * ph + (1 - pj) * (1 - ph)
    kappa = None if math.isclose(pe, 1.0) else (po - pe) / (1 - pe)
    lo, hi = wilson(agree, n)
    return {"n": n, "agreement": round(po, 4), "agreement_ci": [round(lo, 4), round(hi, 4)],
            "kappa": None if kappa is None else round(kappa, 4),
            "mae": round(sum(abs(j - h) for j, h in pairs) / n, 4),
            "bias": round(sum(j - h for j, h in pairs) / n, 4),
            "judge_pass_human_fail": jphf, "judge_fail_human_pass": jfhp, "both_pass": both_pass,
            "both_fail": both_fail,
            "judge_mean": round(sum(j for j, _ in pairs) / n, 4), "human_mean": round(sum(h for _, h in pairs) / n, 4)}


def _inter_reviewer(rows, t):
    by_item = defaultdict(list)
    for r in rows:
        by_item[(r["run_id"], r["case_id"], r["repeat"])].append(r["human_value"] >= t)
    multi = [v for v in by_item.values() if len(v) >= 2]
    if not multi:
        return None
    pairs = agree = 0
    for v in multi:
        for i in range(len(v)):
            for k in range(i + 1, len(v)):
                pairs += 1
                agree += v[i] == v[k]
    return {"items": len(multi), "pairwise_agreement": round(agree / pairs, 4)}


def _by_run(rows, t):
    by = defaultdict(list)
    first = {}
    for r in rows:
        if r["judge_value"] is None:
            continue
        by[r["run_id"]].append((r["judge_value"], r["human_value"]))
        first[r["run_id"]] = min(first.get(r["run_id"], r["created_at"]), r["created_at"])
    out = []
    for rid in sorted(by, key=lambda k: first[k]):
        s = _stats(by[rid], t)
        out.append({"run_id": rid, "n": s["n"], "agreement": s["agreement"], "kappa": s["kappa"]})
    return out
