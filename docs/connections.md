# Connections

A connection lets a project use an agent, an MCP tool server, a judge model or
a knowledge base without anyone writing a config file. Users connect it on the
dashboard's **Connections** page; the Zenspector server stores it and uses it in runs.

## Connecting

1. Open **Connections** and press **Connect** on an integration.
2. Fill in the form: endpoint, IDs, and keys or tokens. **Test connection** sends
   one real request (a question to an agent, a one-word prompt to a model, a
   search to a knowledge base) and shows the reply or the service's error.
3. Press **Connect**. The connection is saved and tested again, and the page
   shows whether it is working and how long the call took.

**Edit** changes the settings. A secret field left blank keeps the saved value.
**Test** on the list re-checks a saved connection at any time.

| Kind | Integrations |
|---|---|
| Agents | HTTP / REST, OpenAI Responses, OpenAI Assistants, Azure AI Foundry, Amazon Bedrock, Vertex AI Agent Engine, Copilot Studio |
| Tool servers | MCP over streamable HTTP or SSE, driven by a connected OpenAI-compatible or Azure OpenAI model |
| Judge models | OpenAI-compatible (OpenAI, Groq, vLLM, LM Studio...), Azure OpenAI, Anthropic, Ollama, Amazon Bedrock, Vertex AI |
| Knowledge bases | Qdrant, Pinecone, Elasticsearch, OpenSearch, Azure AI Search |

Each card shows whether the plugin is **verified** against the real service or
**mock-tested**; see [verification-status.md](verification-status.md).

## Using a connection in a run

- **New run** dialog: choose an agent and a judge. With a config, they replace
  the config's own agent and judge for that run. With **Config: None**, the run
  needs only the agent and a registered dataset version.
- **Config file:** refer to a connection by name, for example
  `system: {connection: hr-bot}`, `judge: {connection: groq-judge, cache: off}`
  or `retriever: {connection: policies-kb}`.
- **API:** `POST /api/v1/runs` with
  `{"connections": {"agent": "hr-bot", "judge": "groq-judge"}, "dataset": "hr-dev@v2"}`.

The worker replaces each reference with the full settings just before the run
starts. The run's saved `config.yaml` keeps only `connection: <name>`, so no
secret or endpoint is written to a run's files. A config that refers to a
connection runs only through the server; `zenspector run` on the command line
explains that.

## Who can do what

| Action | Roles |
|---|---|
| See connections (without secrets), use them in runs, test a saved one | runner and above |
| Create, edit, delete, test an unsaved form | maintainer, owner, platform admin |

Every create, update, delete and test is written to the audit log; secret values
never are.

## Security

- **Only network integrations.** The catalog leaves out plugins that import
  Python code (python, LangChain, LlamaIndex, CrewAI, Semantic Kernel, custom
  classes), start local processes (MCP over stdio) or read server files (folder,
  OpenTelemetry files). Those stay in config files, which only administrators control.
- **Secrets are encrypted** with Fernet before they reach the database. The API
  never returns them: it says only which secret fields are set.
- **Destinations.** Link-local and cloud-metadata addresses (such as
  169.254.169.254) are always refused. To limit connections to approved hosts,
  set `connections.allowed_hosts`. A config's `privacy.allowed_hosts` is also
  checked against each connection after it is resolved.

## Server settings

```yaml
connections:
  encryption_key: ${secret:zenspector-connections-key}   # required with PostgreSQL
  allowed_hosts: ["*.corp.example", "api.openai.com"] # optional
  test_timeout: 60                                    # seconds for a connection test
```

Create a key with `python -m zenspector keygen`. On a single host without a
configured key, Zenspector creates `<storage root>/_platform/connections.key` the
first time a secret is saved. With PostgreSQL several servers share the database,
so the key must be set explicitly. Back the key up separately: backups do not
include it (see [operations.md](operations.md#backup-and-recovery)).
