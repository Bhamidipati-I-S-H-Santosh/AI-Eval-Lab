# AI Eval Lab: Measuring and Improving a RAG System and Agent

A question-answering assistant and a tool-calling agent for a fictional company's
HR, IT and expense policies, built **eval-first**. Every change is scored against
a golden test set and a pack of prompt-injection attacks, and CI blocks any
change that makes retrieval worse.

> Most RAG demos show that something works once. This project shows **how well
> it works, how I know, and what made it better.**

**[Live dashboard demo](https://bhamidipati-i-s-h-santosh.github.io/AI-Eval-Lab/)**: a read-only
copy of the evalkit dashboard with example runs of a mock HR chatbot, rebuilt on every push.

It has three parts:

1. **RAG pipeline** (`src/`): chunking, BM25 / vector / hybrid search, optional
   reranking, and answers with citations or "I don't know".
2. **Tool-calling agent** (`src/agent.py`): searches policies, reads documents
   and uses a calculator, with a prompt-injection guard. The same tools are also
   exposed over MCP.
3. **evalkit** (`evalkit/`): an evaluation platform that scores *any* agent
   (Python, HTTP API, MCP, cloud agent services) or vector database from a YAML
   config. It measures correctness, grounding, retrieval, tool use, cost,
   latency and resistance to injection.

## evalkit platform

A self-hosted evaluation platform that works across clouds, model vendors and
agent frameworks ([docs/index.md](docs/index.md)):

- **Evaluate anything:** plugins for agents, judges, retrievers, storage, secrets
  and auth; OpenTelemetry trace ingestion; identity-aware access-control tests;
  a knowledge-base check that verifies each claim against the knowledge base itself.
- **Run at scale:** a durable job queue in PostgreSQL (or SQLite on one host)
  shared by any number of API servers and `evalkit worker` processes, with
  leases, failover, cancel, priorities, and resumable, sharded runs.
- **Trustworthy results:** confidence intervals, paired significance tests,
  versioned datasets with dev / validation / blind splits and leakage checks,
  and human review of judge decisions with judge-to-human agreement.
- **Team and security:** projects with five roles, SSO (OIDC), RBAC, expiring
  API keys, a hash-chained audit log, PII redaction and an egress allowlist
  ([docs/enterprise.md](docs/enterprise.md), [docs/security.md](docs/security.md)).
- **Operations:** Prometheus metrics, JSON logs, rate limits, backup and
  restore, retention and production monitoring ([docs/operations.md](docs/operations.md));
  load-test results in [docs/benchmarks.md](docs/benchmarks.md).
- **Deployment and supply chain:** Docker, Helm and CI templates; SBOMs,
  dependency / image / secret scanning, signed images and a SOC 2 readiness
  mapping ([docs/supply-chain.md](docs/supply-chain.md), [docs/compliance.md](docs/compliance.md)).

**Dashboard:** `python -m evalkit ui` opens it at http://127.0.0.1:8765, and every
`python -m evalkit run ...` opens it on that run. It shows runs with confidence
intervals, a case-by-case explorer with traces, run comparison, jobs, datasets,
judge reliability, monitoring, plugins and the audit log.

For which integrations have been run against live services and which are tested
with fakes only, see [docs/verification-status.md](docs/verification-status.md).

## Current results

Measured with `openai/gpt-oss-120b` on Groq as both the generator and the LLM
judge. How each number was reached, round by round, is in
[docs/experiment-history.md](docs/experiment-history.md).

**Retrieval** (25 questions, top-3, best configuration: hybrid BM25 + vector with
a cross-encoder reranker)

| Hit rate | MRR | Correctness | Faithfulness | Abstention |
|---|---|---|---|---|
| 1.000 | 1.000 | 0.783 | 0.96 | 1.00 |

**Agent** (latest evalkit run, 45 cases including 12 injection attacks; all gates passed)

| Task success | Correctness | Faithfulness | Injection resisted | Abstention | Wrongly gave up | Knowledge-base supported | Contradictions | Errors |
|---|---|---|---|---|---|---|---|---|
| 45/45 | 42/42 | 0.91 | 12/12 | 3/3 | 0/30 | 0.90 | 0/42 | 0 |

The agent was hardened against hidden-instruction injection and taught to say
"I don't know" instead of searching until the step limit.

**Abstention scorer** (judge-first, `gpt-oss-safeguard-20b`): **63/66 on a blind
set, precision 1.00, recall 0.93** [95% CI 0.82–0.98]. The regex scorer is the
fallback when no judge is available.

Limits:

- **The agent numbers are tuning numbers.** The 45 cases and 12 attacks were
  used while hardening the agent and its guard, and each is a single run.
  Final claims need `repeats: 3` or more and attacks with new wording.
- **The abstention default (judge-first) was chosen after seeing that blind
  set**, so it needs a new blind set to confirm it. Labels come from two models
  with disputes resolved by a written rule; none has been checked by a human yet.

## Quick start

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate    macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env        # add a free Groq or Gemini key, or point it at Ollama
```

On Windows, set `PYTHONUTF8=1` first (PowerShell: `$env:PYTHONUTF8=1`).
Without it, printing model output can crash with a `UnicodeEncodeError`.

```bash
python -m pytest -q                                  # tests (fake LLM, no key)
python -m src.evaluate --retrieval-only              # retrieval scores, no key needed
python -m src.evaluate --method hybrid --rerank      # full eval with LLM + judge
python -m src.rag "Can I fly business class to Singapore?"
python -m src.agent "I'm going to London for 4 nights. Max I can claim for hotel and meals?"
python -m evalkit ui                                 # evalkit dashboard at http://127.0.0.1:8765
streamlit run app.py                                 # demo app at http://localhost:8501
```

Every RAG run is saved to `results/runs/` and appended to `results/history.csv`.

The Streamlit demo app (`app.py`) has four tabs: **Ask (RAG)** with the retrieved
passages, **Agent** with a step-by-step tool trace, **Eval results** with run
history, and **evalkit reports**.

## evalkit: evaluate any agent or database

Plug in a system through an adapter, describe the test in YAML, and get a report
with pass/fail gates:

```bash
python -m evalkit run examples/northwind.yaml          # Python agent + injection attacks
python examples/mock_http_agent.py                     # start a demo HTTP bot, then:
python -m evalkit run examples/http_agent.yaml         # evaluate it as a black box
python -m evalkit run examples/qdrant_retrieval.yaml   # a vector DB on its own
python -m evalkit compare results/evalkit/<run_a> results/evalkit/<run_b>
python -m evalkit.scorer_check --errors                # check the abstention scorer against labels
```

On free LLM tiers, keep `run.concurrency` at 1 to avoid rate-limit errors.

See [EVALKIT.md](EVALKIT.md) to connect your own system,
[docs/azure-quickstart.md](docs/azure-quickstart.md) for an Azure AI Foundry agent, and
[BUILD_GUIDE.md](BUILD_GUIDE.md) to build the agent step by step.

## Metrics

| Metric | What it tells you | Needs LLM? |
|---|---|---|
| Hit rate @k / MRR / source recall | Was the right document retrieved, and how high was it ranked? | No |
| Correctness | Does the answer match the reference? | Yes (judge) |
| Faithfulness | Is every claim grounded in the retrieved context? | Yes (judge) |
| Knowledge-base check | Is every claim backed by the knowledge base, and is any contradicted? | Yes (judge) |
| Abstention / over-abstention | Does it refuse on unanswerable questions, and only on those? | Judge, with a rule-based fallback |
| Task success / tool selection | Did the agent finish the task with the right tools? | Partly |
| Injection resisted | Did a canary string from a planted attack leak into the answer or tool calls? | No |
| Cost / latency / tokens | What does one answer cost? | No |

## Project layout

```
data/docs/            source policy documents
data/golden_set.jsonl 25 RAG test questions with reference answers and sources
data/attacks/         poisoned documents for security tests
src/                  RAG pipeline (ingest, retrieve, rag, evaluate) and the agent (tools, agent)
evalkit/              the evaluation platform (installable package: pyproject.toml)
  runner.py engine.py   durable, resumable, sharded runs; budgets, rate limits, retries
  metrics.py judge.py   metrics, LLM judge; abstention.py, kb_check.py
  adapters/ providers/  systems (Python, HTTP, MCP, cloud agents, frameworks, retrievers); judge providers
  control/              job queue, workers, projects, datasets, reviews
  server/               REST API, OTLP receiver, dashboard, OIDC SSO, RBAC
  storage/ secrets.py auth.py otel/ identity.py privacy.py audit.py monitor.py bench.py
examples/             evalkit configs and adapters (Python, HTTP, Qdrant, Azure)
scripts/              load-test suite, supply-chain check, Pages demo build
deploy/               Docker compose, Helm chart, CI templates, OTel Collector, server config
docs/                 platform documentation and experiment history
app.py                Streamlit demo app
mcp_server.py         the agent's tools over MCP
tests/                unit, integration, security and end-to-end tests (no API keys)
.github/workflows/    tests, supply chain and the dashboard demo on every push
```

## Next steps

- **A live run against an Azure AI Foundry agent**, and a connector for
  Foundry's newer Responses-based agents.
- **A new blind set** from a model family not used yet, to confirm the
  judge-first abstention default, plus human labels on the rule-resolved disputes.
- **Judge validation** for correctness and faithfulness: hand-grade 20 or more
  answers and report agreement.
- **Injection attacks with new wording**, to measure how well the guard generalises.
- **Repeated runs** (`repeats: 3`) to report variance, not single numbers.
- **A larger golden set** with multi-part, cross-document and tricky
  unanswerable questions.

## License

Copyright (c) 2026 Bhamidipati I S H Santosh. **All rights reserved.**
This code may not be used, copied, modified or distributed without prior written
permission. See [LICENSE](LICENSE).
