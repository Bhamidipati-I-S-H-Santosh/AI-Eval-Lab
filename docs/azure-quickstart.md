# Azure quickstart: Foundry agent + Azure AI Search knowledge base

Everything is already set up in `examples/azure/`. When you have your Azure
details, you fill in `.env` and run. No config file needs editing.

| File | What it evaluates |
|---|---|
| `examples/azure/agent.yaml` | The Foundry agent end to end: correctness, grounding, the knowledge-base check, "I don't know" handling, tool use, latency |
| `examples/azure/knowledge_base.yaml` | The Azure AI Search index on its own: does search return the right documents? |
| `examples/azure/cases.example.jsonl` | The format for your test questions (copy it to `cases.jsonl`) |

> **Which Foundry agent?** `azure_foundry` supports the classic Foundry Agent
> Service: agent ids look like `asst_...` and the agent uses threads and runs.
> Agents built on the newer Foundry Responses-based API (including Foundry IQ
> knowledge bases) are not supported yet. If the agent is published behind an
> HTTP endpoint, use `type: http` instead (see `examples/http_agent.yaml`).
>
> The Azure plugins are **mock-tested**: written against Microsoft's documented
> APIs and tested with simulated responses, never yet run against a live
> service. Step 5 below is designed to catch problems on the first real run.

## 1. Install and sign in

```powershell
pip install -e ".[azure,server]"
az login
```

The identity you sign in with (or the managed identity on a server) needs
read-only roles:

| Service | Role |
|---|---|
| Foundry project | **Azure AI User** |
| Azure AI Search | **Search Index Data Reader** (the service must allow role-based access) |
| Azure OpenAI (the judge) | **Cognitive Services OpenAI User** |

No keys are needed. If you must use a search query key, set `AZURE_SEARCH_KEY`
and swap the `auth` line for `api_key` in the two YAML files.

## 2. Fill in `.env`

Copy the **Azure** block from `.env.example` into `.env` and fill in:

| Setting | Where to find it |
|---|---|
| `AZURE_AI_PROJECT_ENDPOINT` | Foundry portal → your project → Overview → *Project endpoint* |
| `AZURE_AI_AGENT_ID` | Foundry portal → Agents → your agent |
| `AZURE_SEARCH_ENDPOINT` | Azure portal → your search service → Overview → *Url* |
| `AZURE_SEARCH_INDEX` | Azure portal → your search service → Indexes |
| `AZURE_OPENAI_ENDPOINT` | Azure portal → your Azure OpenAI resource → *Endpoint* |
| `AZURE_OPENAI_JUDGE_DEPLOYMENT` | Foundry → Models + endpoints → a deployment name |

Optional settings (search mode, semantic configuration, vector fields, field
names) only matter if your index differs from the defaults: `content` for
the text, `id` for the key, `metadata_storage_name` for the document name.
Look at one document in the index (Search explorer in the portal) to check.

For the judge, use a different model from the one inside the agent if you
can. A model grading its own answers tends to be generous.

Check what's still missing at any time:

```powershell
python -m zenspector validate examples/azure/agent.yaml
```

Until everything is set, this prints one list of the missing settings.
Once complete, it prints every host evaluation data will be sent to. The
config only allows your own Azure services (`privacy.allowed_hosts`).

## 3. Write the test questions

```powershell
copy examples\azure\cases.example.jsonl examples\azure\cases.jsonl
```

Replace every `REPLACE` with real content (a run refuses to start while any
remain). Aim for 20–50 questions your users really ask:

- `expected_output`: the correct answer, as your documents state it
- `expected_sources`: the document it comes from, using the name in your
  `AZURE_SEARCH_SOURCE_FIELD` (e.g. `Leave_Policy.pdf`)
- `expected_number`: for answers that are a figure
- `"unanswerable": true`: 5–10 questions the knowledge base can't answer

Or draft questions from the index, then review every one:

```powershell
python -m zenspector generate examples/azure/agent.yaml --n 30 --unanswerable 5 --out examples/azure/cases.jsonl
```

`examples/azure/cases.jsonl` is git-ignored, so internal content isn't committed.

## 4. Check the connections

```powershell
python -m zenspector plugins health examples/azure/agent.yaml
```

This probes the agent, the search index and the judge without running any tests.

## 5. Try three questions and read the raw output

```powershell
python -m zenspector smoke examples/azure/agent.yaml --n 3
```

This is the most important step on a first connection. Check that:

- **the answer is not empty**;
- **the knowledge-base search shows in the trace** (`azure_ai_search` or
  `file_search` tool calls, with the query);
- **the citations name your documents** the same way your `expected_sources` do.
  If not, fix the names in `cases.jsonl` or set `AZURE_SEARCH_SOURCE_FIELD`.

## 6. Run

```powershell
python -m zenspector run examples/azure/knowledge_base.yaml   # the index on its own (fast, no judge)
python -m zenspector run examples/azure/agent.yaml            # the agent end to end
```

Each run opens the dashboard on its results. Click any question to see the
answer, the expected answer, each claim checked against the knowledge base,
the tool calls and the judge's reasons.

## What each gate in `agent.yaml` protects

| Gate | Fails when |
|---|---|
| `task_success >= 0.85` | more than 15% of questions fail their checks |
| `faithfulness >= 0.90` | answers state things the retrieved passages don't support |
| `kb_contradiction <= 0.02` | answers conflict with the knowledge base |
| `abstention >= 0.80` | the agent invents answers to questions the knowledge base can't answer |
| `error <= 0.02` | calls to the agent fail (timeouts, throttling, permissions) |

Adjust them once you've seen a first run.

## In CI (Azure DevOps)

`deploy/ci/azure-pipelines.yml` runs the evaluation on every pull request,
signing in through a workload identity service connection, so no keys are
stored. Put the `.env` values in a variable group instead of a file.
