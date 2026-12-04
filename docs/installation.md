# Installation

## Python package

```bash
pip install "zenspector"                    # core: no vendor SDKs (pyyaml, requests, dotenv, pydantic, cryptography, rank-bm25)
pip install "zenspector[openai]"            # + OpenAI-compatible judges/agents (OpenAI, Groq, vLLM, LiteLLM...)
pip install "zenspector[azure]"             # Azure OpenAI, AI Foundry agents, Key Vault, Blob Storage, Entra ID
pip install "zenspector[aws]"               # Bedrock (models + agents), S3, Secrets Manager, SigV4
pip install "zenspector[gcp]"               # Vertex AI, Cloud Storage, Secret Manager, service accounts
pip install "zenspector[server]"            # REST API, OTLP receiver, dashboard, OIDC SSO
pip install "zenspector[otel]"              # OTLP protobuf ingestion (JSON needs nothing extra)
pip install "zenspector[all]"               # everything above plus qdrant, pinecone, weaviate, postgres, mcp
```

Framework extras: `langchain`, `llamaindex`, `crewai`, `semantic-kernel`.
Retriever extras: `qdrant`, `pgvector`, `pinecone`, `weaviate` (Elasticsearch,
OpenSearch, Azure AI Search and Vertex AI Search use plain REST and need none).

Until the package is published to an index, install from the repository:

```bash
pip install "zenspector[openai] @ git+https://github.com/<owner>/AI-Eval-Lab.git@v0.3.0"
# or from a checkout:
pip install -e ".[dev]"
```

Python 3.10+ is supported. On Windows set `PYTHONUTF8=1` for the demo scripts
in `src/` (Zenspector itself reads and writes UTF-8 explicitly).

If a config uses an integration whose extra isn't installed, Zenspector stops with:

```
error: plugin 'model:anthropic' needs the package 'anthropic', which is not installed.
Install it with: pip install 'zenspector[anthropic]'
```

## First run

```bash
zenspector plugins list                          # every integration and its verification status
zenspector validate examples/qdrant_retrieval.yaml
python examples/load_qdrant.py --embedder hash:256
zenspector run examples/qdrant_retrieval.yaml    # no API key needed
```

`zenspector` and `python -m zenspector` are the same command.

## Docker

```bash
docker build -t zenspector:0.3.0 --build-arg EXTRAS="server,openai,azure" .
docker run --rm -v $PWD:/work -w /work zenspector:0.3.0 run evals/my-agent.yaml     # CLI
docker run -p 8080:8080 -v $PWD/deploy/examples:/etc/zenspector:ro -v zenspector-data:/data zenspector:0.3.0   # server
```

The image runs as UID 10001, keeps all state under `/data`, works with a
read-only root filesystem, and contains only the extras you chose.

Next: [Configuration](configuration.md), [Deployment](deployment.md).
