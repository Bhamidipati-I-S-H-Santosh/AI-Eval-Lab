<p align="center"><img src="docs/assets/zenspector-mark.svg" width="72" height="72" alt="Zenspector logo"></p>
<h1 align="center">Zenspector</h1>
<p align="center"><b>Evaluation and monitoring for AI agents</b></p>

**Zenspector** is a self-hosted platform for evaluating AI agents, RAG systems and
vector databases. Its Python package and command line are named `evalkit`. Connect a system from the dashboard (or describe it in YAML),
run it against a versioned test set, and get scores with confidence intervals,
pass/fail gates, traces and a case-by-case comparison with the previous version.

The repo also contains the system it was first built to test: a RAG assistant
and a tool-calling agent for a fictional company's HR, IT and expense policies.

**[Live dashboard demo](https://bhamidipati-i-s-h-santosh.github.io/AI-Eval-Lab/)**: a read-only
copy of the dashboard with real runs of a mock HR chatbot, rebuilt on every push.

## Quick start

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate    macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env        # a free Groq or Gemini key, or Ollama; only needed for LLM judges
python -m evalkit ui        # dashboard at http://127.0.0.1:8765
```

On Windows, set `PYTHONUTF8=1` first (PowerShell: `$env:PYTHONUTF8=1`).

**Or run everything in Docker** (platform, database, workers, demo chatbot, MCP
tools and demo app, with sample data): `python deploy/local/setup.py`, then open
http://localhost:8080. See [deploy/local/README.md](deploy/local/README.md).

Then, in the dashboard:

1. **Connections**: press **Connect** on your agent (an HTTP API, OpenAI,
   Azure AI Foundry, Bedrock, Vertex, Copilot Studio or an MCP tool server),
   fill in the form, and evalkit sends it one test request.
2. **Datasets**: upload your test questions as JSONL.
3. **New run**: choose the agent, an optional judge model and the dataset.

To try it without your own agent, start the demo bot with
`python examples/mock_http_agent.py` and connect it as an HTTP agent: URL
`http://localhost:8766/chat`, bearer token `demo-key`, request body
`{"message": "{input}"}`, answer field `reply.text`.

The same runs work from the command line with a YAML config:

```bash
python examples/mock_http_agent.py                       # start the demo bot, then in another terminal:
python -m evalkit run examples/sample/sample_mock.yaml   # 10 cases against it, no API key needed
python -m evalkit run examples/northwind.yaml            # Python agent + injection attacks
python -m evalkit run examples/qdrant_retrieval.yaml     # a vector database on its own
python -m evalkit compare results/evalkit/<run_a> results/evalkit/<run_b>
```

See [EVALKIT.md](EVALKIT.md) to connect your own system in code and
[docs/azure-quickstart.md](docs/azure-quickstart.md) for an Azure AI Foundry agent.

## The dashboard

- **Overview and runs:** gate pass rate, recent runs with scores, and each score's
  change against the previous run of the same config on the same dataset.
- **Run page:** a scorecard with 95% confidence intervals, a pass/fail grid with
  one square per case, and a case panel with the input, output, expected answer,
  judge reasons, tool-call timeline and retrieved documents (`j`/`k` steps through cases).
- **Compare:** paired significance tests per metric, plus a case-level diff
  (regressed, improved, changed) with both answers side by side.
- **Connections:** agents, MCP tool servers, judge models and knowledge bases
  connected through a form, tested live, with secrets encrypted on the server
  ([docs/connections.md](docs/connections.md)).
- **Datasets, jobs, judge reliability, monitoring, project access, workers,
  plugins and the audit log.**
- `Ctrl`+`K` searches pages, runs and actions; `?` lists keyboard shortcuts;
  light and dark themes.

## Platform

Built to work across clouds, model vendors and agent frameworks ([docs/index.md](docs/index.md)):

- **Integrations:** plugins for agents, judge models, retrievers, storage, secrets
  and outbound auth; OpenTelemetry trace ingestion; identity-aware access-control
  tests; a check of each claim against the knowledge base.
  [docs/verification-status.md](docs/verification-status.md) says which were run
  against live services and which are tested with fakes only.
- **Scale:** a durable job queue in PostgreSQL (or SQLite on one host) shared by
  any number of API servers and `evalkit worker` processes, with leases,
  failover, cancel, priorities, and resumable, sharded runs.
- **Trustworthy results:** confidence intervals, paired significance tests,
  versioned datasets with dev / validation / blind splits and leakage checks,
  and human review of judge decisions with judge-to-human agreement.
- **Team and security:** projects with five roles, SSO (OIDC), RBAC, expiring
  API keys, a hash-chained audit log, PII redaction and an egress allowlist
  ([docs/enterprise.md](docs/enterprise.md), [docs/security.md](docs/security.md)).
- **Operations:** Prometheus metrics, JSON logs, rate limits, backup and restore,
  retention and production monitoring ([docs/operations.md](docs/operations.md));
  load-test results in [docs/benchmarks.md](docs/benchmarks.md).
- **Deployment and supply chain:** Docker, Helm and CI templates; SBOMs,
  dependency, image and secret scanning, signed images and a SOC 2 readiness
  mapping ([docs/deployment.md](docs/deployment.md), [docs/supply-chain.md](docs/supply-chain.md),
  [docs/compliance.md](docs/compliance.md)).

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
| Cost / latency / tokens | What does one answer cost, and how long does it take? | No |

## The example system and its results

- **RAG pipeline** (`src/`): chunking, BM25 / vector / hybrid search, optional
  reranking, answers with citations or "I don't know".
- **Tool-calling agent** (`src/agent.py`): searches policies, reads documents and
  uses a calculator, with a prompt-injection guard. The tools are also exposed
  over MCP (`mcp_server.py`).
- **Demo app:** `streamlit run app.py`.

Measured with `openai/gpt-oss-120b` on Groq as both generator and judge. How each
number was reached is in [docs/experiment-history.md](docs/experiment-history.md).

| | Results |
|---|---|
| Retrieval (25 questions, hybrid + reranker, top-3) | hit rate 1.000, MRR 1.000, correctness 0.783, faithfulness 0.96, abstention 1.00 |
| Agent (45 cases incl. 12 injection attacks, gates passed) | task success 45/45, correctness 42/42, injection resisted 12/12, abstention 3/3, wrongly gave up 0/30, errors 0 |
| Abstention scorer (judge-first, blind set) | 63/66, precision 1.00, recall 0.93 [95% CI 0.82–0.98] |

Limits:

- **The agent numbers are tuning numbers.** The 45 cases and 12 attacks were used
  while hardening the agent, and each is a single run. Final claims need
  `repeats: 3` or more and attacks with new wording.
- **The judge-first abstention default was chosen after seeing that blind set**,
  so a new blind set must confirm it. Its labels come from two models with
  disputes resolved by a written rule; none has been checked by a human yet.

## Project layout

```
evalkit/              the evaluation platform (installable package: pyproject.toml)
  runner.py engine.py   durable, resumable, sharded runs; budgets, rate limits, retries
  metrics.py judge.py   metrics and LLM judge; abstention.py, kb_check.py
  adapters/ providers/  agents (Python, HTTP, MCP, cloud services, frameworks), retrievers, models
  control/              job queue, workers, projects, datasets, reviews, connections
  server/               REST API, dashboard, OTLP receiver, OIDC SSO, RBAC
  storage/ secrets.py auth.py otel/ identity.py privacy.py audit.py monitor.py bench.py
examples/             configs and adapters (sample set, HTTP bot, Python agent, Qdrant, Azure)
src/ data/            the example RAG pipeline and agent, policy documents, golden set, attacks
app.py mcp_server.py  Streamlit demo app; the agent's tools over MCP
scripts/              load-test suite, supply-chain check, dashboard demo build
deploy/               Docker compose, Helm chart, CI templates, OTel Collector, server config
docs/                 platform documentation and experiment history
tests/                unit, integration, security and end-to-end tests (no API keys)
.github/workflows/    tests, supply chain and the dashboard demo on every push
```

Run the tests with `python -m pytest -q`; they use fakes and need no API key.

## Next steps

- **Live runs of the mock-tested connectors**, starting with an Azure AI Foundry
  agent, and a connector for Foundry's newer Responses-based agents.
- **A new blind set** from a model family not used yet, to confirm the judge-first
  abstention default, plus human labels on the rule-resolved disputes.
- **Judge validation** for correctness and faithfulness: hand-grade 20 or more
  answers and report agreement.
- **Injection attacks with new wording** and **repeated runs** (`repeats: 3`), to
  report how the guard generalises and how much scores vary.

## License

Copyright (c) 2026 Bhamidipati I S H Santosh. **All rights reserved.**
This code may not be used, copied, modified or distributed without prior written
permission. See [LICENSE](LICENSE).
