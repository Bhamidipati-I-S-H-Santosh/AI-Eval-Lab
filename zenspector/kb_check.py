"""Knowledge-base check: verify an answer's claims against the knowledge base itself.

`faithfulness` asks "is the answer supported by what the agent retrieved?".
This check asks "is it supported by the knowledge base?", independently of
what the agent chose to read:

  1. the judge splits the answer into standalone factual claims;
  2. Zenspector searches the knowledge base for each claim (and for the question)
     with its own retriever, which the agent can't influence;
  3. the judge labels each claim supported / contradicted / not_found, using
     only those passages.

It catches what faithfulness can't:
  - an answer that faithfully repeats the wrong or an outdated document
    (another passage in the knowledge base contradicts it);
  - a citation that doesn't say what the answer claims;
  - facts from the model's general knowledge that the knowledge base doesn't hold;
  - agents that don't expose what they retrieved (faithfulness is skipped for those).

Config (top level):

    kb_check:
      retriever: {...}       # default: the top-level `retriever` block
      k: 4                   # passages fetched per claim
      question_k: 3          # passages fetched for the question itself (0 = off)
      max_claims: 8          # most important claims checked per answer
      max_passages: 12       # passages shown to the judge per answer
      max_chars: 900         # characters kept per passage
      judge_model: ...       # optional: a different model on the judge's endpoint

Two judge calls per answered case (claims, then verdicts). Both are cached.
"""
from __future__ import annotations

import json
import re
import threading

from .errors import ConfigError

KB_KEYS = {"retriever", "k", "question_k", "max_claims", "max_passages", "max_chars", "judge_model"}

SYSTEM = "You are a strict, careful fact checker. Reply with JSON only."

CLAIMS_PROMPT = """Question: {question}

Answer to check:
{answer}

List the separate factual claims this answer makes about the organisation, its
policies, data or documents. Rules:
- Each claim is one standalone sentence that makes sense without the question
  (replace "it", "they", "this" with what they refer to).
- Keep numbers, amounts, dates, names and conditions exactly as the answer states them.
- If the answer applies a rule to the situation in the question (a trip length, a
  salary, a date), keep that situation in the claim, for example "For a 4-night trip
  to London, the hotel limit is 4 x $320 = $1,280".
- Skip greetings, offers to help, advice to contact someone, statements about what
  the assistant searched or could not find, and the citations themselves.
- Skip statements that the documents or policies do not mention, cover or say
  something (for example "the policy documents don't cover stock options"): they
  describe the search, not the organisation.
- At most {max_claims} claims, most important first.
Reply as JSON: {{"claims": ["...", "..."]}}. If the answer makes no factual claims
(for example it only says it doesn't know), reply {{"claims": []}}."""

VERIFY_PROMPT = """Passages from the organisation's knowledge base:

{passages}

Question the assistant was answering: {question}

Claims made by the assistant:
{claims}

Judge each claim using ONLY the passages above, not your own knowledge:
- "supported": a passage states it, or it follows directly from the passages.
  Applying the passages' rules to the situation in the question counts, including
  simple arithmetic (for example 4 nights x a $320 nightly cap = $1,280).
- "contradicted": a passage states something incompatible with it (a different
  number, date, rule, condition or exception).
- "not_found": the passages neither support nor contradict it.
Reply as JSON: {{"verdicts": [{{"claim": 1, "verdict": "supported|contradicted|not_found",
"passages": ["P2"], "reason": "<one short sentence>"}}]}} with one entry per claim, in order."""


def _json(text: str) -> dict:
    m = re.search(r"\{.*\}", text or "", flags=re.S)
    if not m:
        raise ValueError(f"no JSON in judge output: {(text or '')[:120]!r}")
    return json.loads(m.group(0))


def _verdict(v) -> str:
    v = str(v or "").lower().replace("-", "_").replace(" ", "_")
    if "contradict" in v or "refute" in v:
        return "contradicted"
    if "not" in v or "unsupported" in v or "insufficient" in v or "unknown" in v:
        return "not_found"
    if "support" in v:
        return "supported"
    return "not_found"


def _source(doc) -> str:
    return str((doc.metadata or {}).get("source") or doc.id)


class KBChecker:
    def __init__(self, retriever, judge, k: int = 4, question_k: int = 3, max_claims: int = 8,
                 max_passages: int = 12, max_chars: int = 900):
        self.retriever, self.judge = retriever, judge
        self.k, self.question_k, self.max_claims = int(k), int(question_k), int(max_claims)
        self.max_passages, self.max_chars = int(max_passages), int(max_chars)
        self._memo: dict = {}
        self._lock = threading.Lock()

    # -- steps --
    def claims(self, question: str, answer: str) -> list[str]:
        out = _json(self.judge.complete(
            CLAIMS_PROMPT.format(question=question, answer=answer[:4000], max_claims=self.max_claims),
            system=SYSTEM))
        claims = [str(c).strip() for c in out.get("claims") or [] if str(c).strip()]
        return claims[: self.max_claims]

    def evidence(self, question: str, claims: list[str]) -> list:
        """Passages for the claims (interleaved so every claim gets its top hits) plus the question."""
        per_claim = [self.retriever.search(c, k=self.k) for c in claims]
        ranked = [docs[i] for i in range(self.k) for docs in per_claim if i < len(docs)]
        if self.question_k > 0:
            ranked += self.retriever.search(question, k=self.question_k)
        seen, out = set(), []
        for d in ranked:
            key = (d.id, (d.text or "")[:200])
            if key in seen or not (d.text or "").strip():
                continue
            seen.add(key)
            out.append(d)
            if len(out) >= self.max_passages:
                break
        return out

    def verify(self, claims: list[str], passages: list, question: str = "") -> list[dict]:
        block = "\n\n".join(f"[P{i}] (source: {_source(d)})\n{d.text[: self.max_chars]}"
                            for i, d in enumerate(passages, 1)) or "(no passages found)"
        listing = "\n".join(f"{i}. {c}" for i, c in enumerate(claims, 1))
        out = _json(self.judge.complete(VERIFY_PROMPT.format(passages=block, question=question[:1000],
                                                             claims=listing), system=SYSTEM))
        by_num = {}
        for v in out.get("verdicts") or []:
            try:
                by_num[int(v.get("claim"))] = v
            except (TypeError, ValueError):
                continue
        rows = []
        for i, c in enumerate(claims, 1):
            v = by_num.get(i) or {}
            refs = []
            for p in v.get("passages") or []:
                m = re.search(r"\d+", str(p))
                if m and 1 <= int(m.group(0)) <= len(passages):
                    src = _source(passages[int(m.group(0)) - 1])
                    if src not in refs:
                        refs.append(src)
            rows.append({"claim": c, "verdict": _verdict(v.get("verdict")) if v else "not_found",
                         "sources": refs, "reason": str(v.get("reason", "") if v else "no verdict returned")[:300]})
        return rows

    # -- public --
    def check(self, question: str, answer: str) -> dict | None:
        """None if the answer makes no factual claims; otherwise the per-claim verdicts and counts."""
        key = (question, answer)
        with self._lock:
            if key in self._memo:
                return self._memo[key]
        claims = self.claims(question, answer)
        if not claims:
            result = None
        else:
            passages = self.evidence(question, claims)
            rows = self.verify(claims, passages, question)
            count = {v: sum(r["verdict"] == v for r in rows) for v in ("supported", "contradicted", "not_found")}
            result = {"claims": rows, **count, "passages": len(passages)}
        with self._lock:
            self._memo[key] = result
        return result


def validate(block) -> list[str]:
    if block is None or block is True or block is False:
        return []
    if not isinstance(block, dict):
        return [f"'kb_check' must be true or a mapping, got {type(block).__name__}"]
    import difflib
    errors = []
    for k in block:
        if k not in KB_KEYS:
            close = difflib.get_close_matches(k, sorted(KB_KEYS), n=1)
            errors.append(f"unknown key kb_check.{k}" + (f" (did you mean '{close[0]}'?)" if close else ""))
    for k in ("k", "max_claims", "max_passages", "max_chars"):
        if k in block and (not isinstance(block[k], int) or block[k] < 1):
            errors.append(f"kb_check.{k} must be a positive integer")
    if "question_k" in block and (not isinstance(block["question_k"], int) or block["question_k"] < 0):
        errors.append("kb_check.question_k must be 0 or a positive integer")
    r = block.get("retriever")
    if r is not None and (not isinstance(r, dict) or "type" not in r):
        errors.append("kb_check.retriever needs a 'type'")
    return errors


def build_kb_checker(cfg: dict, judge) -> KBChecker | None:
    """The checker for a run config, or None when kb_check is off, there is no judge,
    or the run has no system (a retrieval-only run has no answers to check)."""
    block = cfg.get("kb_check")
    if not block or judge is None or not cfg.get("system"):
        return None
    block = {} if block is True else dict(block)
    rcfg = block.pop("retriever", None) or cfg.get("retriever")
    if not rcfg:
        raise ConfigError("kb_check needs a knowledge-base retriever: set kb_check.retriever "
                          "or a top-level 'retriever' block")
    from .adapters import build_retriever
    model = block.pop("judge_model", None)
    if model and hasattr(judge, "with_model") and getattr(judge, "model", None) != model:
        judge = judge.with_model(model)
    return KBChecker(build_retriever(rcfg), judge, **block)
