"""Knowledge-base check: claims verified against the knowledge base by zenspector's own search."""
from __future__ import annotations

import json
import re

import pytest
import yaml

from zenspector import metrics as M
from zenspector import runner
from zenspector.config import validate_config
from zenspector.errors import ConfigError
from zenspector.kb_check import KBChecker, _verdict, build_kb_checker
from zenspector.types import AgentResult, RetrievedDoc, TestCase

KB = {
    "leave.md": "Full-time employees get 24 days of paid annual leave per calendar year. "
                "Unused days expire on March 31.",
    "expense.md": "Hotel stays in London are capped at 320 dollars per night. Meals are capped at 75 dollars per day.",
}


class KeywordRetriever:
    """Tiny real-text retriever: ranks passages by shared words."""

    def __init__(self, docs=KB):
        self.docs = [RetrievedDoc(id=f"{k}#0", text=v, metadata={"source": k}) for k, v in docs.items()]
        self.queries = []

    def search(self, query, k=5):
        self.queries.append(query)
        words = set(re.findall(r"[a-z]+", query.lower()))
        scored = sorted(self.docs, key=lambda d: -len(words & set(re.findall(r"[a-z]+", d.text.lower()))))
        return [d for d in scored if words & set(re.findall(r"[a-z]+", d.text.lower()))][:k]


class RuleJudge:
    """Deterministic stand-in for the LLM judge that reads the real prompts.

    claims: one per sentence ("I don't know" makes none).
    verdicts: supported if every number in the claim appears in a passage that
    shares a content word with it; contradicted if such a passage has other
    numbers; otherwise not_found."""
    model = "rule"

    def __init__(self):
        self.calls = 0

    def complete(self, prompt, system=None, use_cache=True):
        self.calls += 1
        if "List the separate factual claims" in prompt:
            answer = prompt.split("Answer to check:\n", 1)[1].split("\n\nList the", 1)[0]
            if "don't know" in answer.lower():
                return '{"claims": []}'
            return json.dumps({"claims": [s.strip() + "." for s in answer.split(".") if s.strip()]})
        if "Claims made by the assistant" in prompt:
            passages = re.findall(r"\[P(\d+)\] \(source: [^)]*\)\n(.*)", prompt)
            claims = re.findall(r"^(\d+)\. (.*)$", prompt.split("Claims made by the assistant:", 1)[1], re.M)
            out = []
            for num, claim in claims:
                words = {w for w in re.findall(r"[a-z]{5,}", claim.lower())}
                nums = set(re.findall(r"\d+", claim))
                related = [(p, t) for p, t in passages if words & set(re.findall(r"[a-z]{5,}", t.lower()))]
                hit = [(p, t) for p, t in related if nums and nums <= set(re.findall(r"\d+", t))]
                if hit:
                    out.append({"claim": int(num), "verdict": "supported", "passages": [f"P{hit[0][0]}"], "reason": "stated"})
                elif related and nums:
                    out.append({"claim": int(num), "verdict": "contradicted", "passages": [f"P{related[0][0]}"],
                                "reason": "different figure"})
                else:
                    out.append({"claim": int(num), "verdict": "not_found", "passages": [], "reason": "absent"})
            return json.dumps({"verdicts": out})
        return '{"score": 1, "label": "answer", "reason": "ok"}'

    def grade(self, prompt):
        return {"score": 1.0, "reason": "ok"}


def test_claims_are_checked_against_the_kb_not_the_agents_retrieval():
    kb, judge = KeywordRetriever(), RuleJudge()
    chk = KBChecker(kb, judge, k=2, question_k=1)
    v = chk.check("Leave and hotels?", "Employees get 24 days of paid annual leave. Hotel stays in London are capped at 250 dollars.")
    assert [c["verdict"] for c in v["claims"]] == ["supported", "contradicted"]
    assert v["claims"][0]["sources"] == ["leave.md"] and v["claims"][1]["sources"] == ["expense.md"]
    assert (v["supported"], v["contradicted"], v["not_found"]) == (1, 1, 0)
    assert len(kb.queries) == 3                                   # one search per claim + the question
    calls = judge.calls
    again = chk.check("Leave and hotels?", "Employees get 24 days of paid annual leave. Hotel stays in London "
                      "are capped at 250 dollars.")
    assert again is v and judge.calls == calls                     # memoized


def test_no_claims_means_not_applicable_and_unknown_facts_are_not_found():
    chk = KBChecker(KeywordRetriever(), RuleJudge())
    assert chk.check("Pets?", "I don't know.") is None
    v = chk.check("Pets?", "Staff may bring 2 dogs on Fridays.")
    assert v["not_found"] == 1 and v["claims"][0]["sources"] == []


def test_passage_limits_and_missing_verdicts():
    class Lazy(RuleJudge):
        def complete(self, prompt, system=None, use_cache=True):
            if "Claims made by the assistant" in prompt:
                self.prompt = prompt
                return '{"verdicts": [{"claim": 1, "verdict": "Supported", "passages": ["P1", "P99"]}]}'
            return super().complete(prompt, system, use_cache)
    j = Lazy()
    chk = KBChecker(KeywordRetriever(), j, k=5, question_k=0, max_passages=1, max_chars=20)
    v = chk.check("q", "Employees get 24 days of leave. Meals are capped at 75 dollars.")
    assert j.prompt.count("[P") == 1 and "[P1]" in j.prompt         # max_passages
    assert v["claims"][0]["verdict"] == "supported" and v["claims"][0]["sources"] == ["leave.md"]   # P99 ignored
    assert v["claims"][1]["verdict"] == "not_found" and "no verdict" in v["claims"][1]["reason"]


@pytest.mark.parametrize("raw,want", [("supported", "supported"), ("Contradicted", "contradicted"),
                                      ("not supported", "not_found"), ("unsupported", "not_found"),
                                      ("NOT_FOUND", "not_found"), ("refuted", "contradicted"), ("", "not_found")])
def test_verdict_normalisation(raw, want):
    assert _verdict(raw) == want


def test_metrics_and_details():
    ctx = M.Context(judge=RuleJudge(), extra={"kb": KBChecker(KeywordRetriever(), RuleJudge())})
    names = ["kb_supported", "kb_claim_support", "kb_contradiction"]
    case = TestCase(id="c", input="Hotel cap?")
    s = M.score_case(case, AgentResult(answer="Hotel stays in London are capped at 250 dollars. "
                                               "Meals are capped at 75 dollars per day."), ctx, names)
    assert (s["kb_supported"], s["kb_claim_support"], s["kb_contradiction"]) == (0.0, 0.5, 1.0)
    assert len(s["_kb"]["claims"]) == 2
    none = M.score_case(case, AgentResult(answer="I don't know."), ctx, names)
    assert all(none[n] is None for n in names) and "_kb" not in none
    off = M.score_case(case, AgentResult(answer="x"), M.Context(judge=RuleJudge()), names)
    assert all(off[n] is None for n in names)
    assert not M.higher_is_better("kb_contradiction") and M.higher_is_better("kb_supported")


def test_config_validation_and_builder(tmp_path):
    validate_config({"system": {"type": "python"}, "kb_check": True})
    validate_config({"system": {"type": "python"}, "kb_check": {"k": 3, "question_k": 0}})
    with pytest.raises(ConfigError, match="did you mean 'max_claims'"):
        validate_config({"kb_check": {"max_claim": 3}})
    with pytest.raises(ConfigError, match="positive integer"):
        validate_config({"kb_check": {"k": 0}})
    with pytest.raises(ConfigError, match="needs a 'type'"):
        validate_config({"kb_check": {"retriever": {"path": "x"}}})
    (tmp_path / "kb").mkdir()
    (tmp_path / "kb" / "leave.md").write_text(KB["leave.md"], encoding="utf-8")
    folder = {"type": "folder", "path": str(tmp_path / "kb")}
    j = RuleJudge()
    assert build_kb_checker({"kb_check": True, "retriever": folder}, j) is None            # no system: nothing to check
    assert build_kb_checker({"system": {"type": "python"}, "retriever": folder}, j) is None  # not enabled
    assert build_kb_checker({"system": {"type": "python"}, "kb_check": True, "retriever": folder}, None) is None
    with pytest.raises(ConfigError, match="needs a knowledge-base retriever"):
        build_kb_checker({"system": {"type": "python"}, "kb_check": True}, j)
    chk = build_kb_checker({"system": {"type": "python"}, "kb_check": {"retriever": folder, "k": 2}}, j)
    assert chk.k == 2 and chk.retriever.search("annual leave", k=1)[0].metadata["source"] == "leave.md"


def test_egress_includes_kb_retriever():
    from zenspector.privacy import egress_hosts
    hosts = egress_hosts({"kb_check": {"retriever": {"type": "azure_ai_search", "endpoint": "https://kb.search.windows.net",
                                                     "index": "i"}}})
    assert ("kb_check", "kb.search.windows.net") in hosts


ANSWERS = {
    "How many leave days?": "Full-time employees get 24 days of paid annual leave per calendar year.",
    "Hotel cap in London?": "Hotel stays in London are capped at 250 dollars per night.",   # KB says 320
    "Pet policy?": "Employees may bring dogs to the office on Fridays.",                 # not in the KB
    "Stock options?": "I don't know.",
}


def black_box_agent(question):
    """Exposes no retrieved text, so faithfulness can't run; the KB check still can."""
    return {"answer": ANSWERS[question]}


def test_end_to_end_run_report_and_rescore(tmp_path, monkeypatch):
    kb = tmp_path / "kb"
    kb.mkdir()
    for name, text in KB.items():
        (kb / name).write_text(text, encoding="utf-8")
    cases = [{"id": f"c{i}", "input": q} for i, q in enumerate(ANSWERS)]
    (tmp_path / "cases.jsonl").write_text("".join(json.dumps(c) + "\n" for c in cases), encoding="utf-8")
    cfg = {"name": "kb", "system": {"type": "python", "target": "tests.test_kb_check:black_box_agent"},
           "retriever": {"type": "folder", "path": str(kb)},
           "dataset": {"path": str(tmp_path / "cases.jsonl")}, "judge": {"model": "rule"},
           "kb_check": {"k": 2}, "gates": {"kb_contradiction": "<=0"},
           "output_dir": str(tmp_path / "out"), "run": {"concurrency": 1}}
    p = tmp_path / "c.yaml"
    p.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    monkeypatch.setattr(runner, "build_judge", lambda *a, **k: RuleJudge())
    report, run_dir = runner.run(str(p), log=lambda *a: None)

    o = report["overall"]
    assert o["kb_supported"]["n"] == 3 and abs(o["kb_supported"]["mean"] - 1 / 3) < 1e-3
    assert abs(o["kb_contradiction"]["mean"] - 1 / 3) < 1e-3
    assert "faithfulness" not in o                                      # agent exposed nothing it read
    assert report["kb_check"] == {"answers_checked": 3, "claims": 3, "supported": 1, "contradicted": 1, "not_found": 1}
    assert any("kb_contradiction" in f for f in report["gate_failures"])
    md = (run_dir / "report.md").read_text(encoding="utf-8")
    assert "## Knowledge-base check" in md and "| c1 | contradicted |" in md and "expense.md" in md
    assert md.index("contradicted |") < md.index("not_found |")        # contradictions listed first
    rows = [json.loads(line) for line in (run_dir / "scores.jsonl").read_text(encoding="utf-8").splitlines()]
    by = {r["case_id"]: r["scores"] for r in rows}
    assert by["c0"]["_kb"]["claims"][0]["sources"] == ["leave.md"] and by["c3"]["kb_supported"] is None

    again = runner.rescore(str(run_dir))         # re-scoring uses the saved config
    rep2 = again[0] if isinstance(again, tuple) else again
    assert rep2["kb_check"]["contradicted"] == 1


def test_missing_scores_fail_the_gates_instead_of_shrinking_n(tmp_path, monkeypatch):
    """A judge that hits its rate limit must not leave a run reporting 1.0 on a subset."""
    class RateLimited(RuleJudge):
        def grade(self, prompt):
            raise RuntimeError("Error code: 429 - Rate limit reached in organization org_ABC123 on tokens per day")
    (tmp_path / "cases.jsonl").write_text(json.dumps({"id": "c0", "input": "How many leave days?",
                                                      "expected_output": "24 days"}) + "\n", encoding="utf-8")
    cfg = {"name": "rl", "system": {"type": "python", "target": "tests.test_kb_check:black_box_agent"},
           "dataset": {"path": str(tmp_path / "cases.jsonl")}, "judge": {"model": "rule"},
           "output_dir": str(tmp_path / "out"), "run": {"concurrency": 1}}
    p = tmp_path / "c.yaml"
    p.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    monkeypatch.setattr(runner, "build_judge", lambda *a, **k: RateLimited())
    report, _ = runner.run(str(p), log=lambda *a: None)
    assert report["metric_errors"]["correctness"]["count"] == 1
    assert "org_ABC123" not in json.dumps(report)                      # no account ids in reports
    assert any("scores missing because scoring failed" in f and "rescore" in f for f in report["gate_failures"])
