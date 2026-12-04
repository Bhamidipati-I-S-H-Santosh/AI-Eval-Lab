# Zenspector documentation

Zenspector (Python package and CLI: `zenspector`) is a vendor-neutral platform for evaluating AI agents, RAG systems and
retrievers. One engine runs everywhere: on a laptop, in CI, in a container, on
Kubernetes, against agents on Azure, AWS, Google Cloud, local models or any
framework that emits OpenTelemetry traces.

| Start here | |
|---|---|
| [Installation](installation.md) | pip extras, Docker, first run |
| [Azure quickstart](azure-quickstart.md) | Foundry agent + Azure AI Search: ready-made configs, fill in `.env` and run |
| [Configuration](configuration.md) | every config block, with examples |
| [What is verified](verification-status.md) | which integrations were run live vs. tested with fakes |

| Integrations | |
|---|---|
| [Agent systems](integrations/agent-systems.md) | OpenAI Responses/Assistants, Azure AI Foundry, Bedrock Agents, Vertex AI, Copilot Studio |
| [Frameworks and MCP](integrations/frameworks.md) | LangChain, LlamaIndex, CrewAI, Semantic Kernel, MCP tool servers |
| [Retrievers](integrations/retrievers.md) | Qdrant, pgvector, Pinecone, Weaviate, Elasticsearch/OpenSearch, Azure AI Search, Vertex AI Search |
| [Models, storage, secrets, auth](integrations/platform.md) | judges and providers, where results live, secrets managers, outbound auth |
| [OpenTelemetry](opentelemetry.md) | evaluate any agent from its traces; the OTLP receiver |
| [Writing a plugin](plugins.md) | add an integration without touching the engine |
| [Connections](connections.md) | connect agents, MCP tool servers, judge models and knowledge bases from the dashboard, without config files |

| Operating it | |
|---|---|
| [Deployment](deployment.md) | server, dashboard, SSO, Docker, Helm, CI/CD templates, distributed runs |
| [Operations](operations.md) | monitoring (Prometheus), JSON logs, rate limits, API-key expiry and rotation, backup and restore, retention, data deletion |
| [Enterprise control plane](enterprise.md) | durable distributed jobs and failover, projects and access, dataset versions and blind sets, human review and judge reliability |
| [Benchmarks](benchmarks.md) | load-test method and published results: throughput, latency, failover, cost |
| [Supply chain](supply-chain.md) | SBOM, vulnerability and secret scanning, signed images, admission policies |
| [Compliance readiness](compliance.md) | SOC 2 / ISO 27001 controls mapped to features and evidence |
| [Security and privacy](security.md) | data flows, egress allowlist, PII redaction, RBAC, audit log, retention |
| [Identity-aware testing](identity-testing.md) | catch agents that leak documents across permission boundaries |
| [Production monitoring](monitoring.md) | score live traffic, version tracking, regression alerts |
| [Troubleshooting](troubleshooting.md) | common errors and what they mean |
| [Licensing](licensing.md) | the current license and an evaluation of open-core options |

The evaluation method itself (metrics, abstention scoring, injection testing,
reliable numbers) is described in [ZENSPECTOR.md](../ZENSPECTOR.md).
