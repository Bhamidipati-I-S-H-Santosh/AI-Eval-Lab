# Run the whole project in Docker

One command starts the evaluation platform and the example system on this machine:

```bash
python deploy/local/setup.py
```

It needs Docker Desktop (or Docker Engine with Compose v2) and nothing else.
The first build takes several minutes (it downloads CPU-only PyTorch for the
example system's embeddings).

| Service | What it is | Address |
|---|---|---|
| `evalkit` | API, dashboard and job workers | http://localhost:8080 |
| `worker` | an extra job worker | scale with `--scale worker=3` |
| `monitor` | scores each conversation agents send in, within seconds | results on the Monitoring page |
| `postgres` | evalkit's own database (job queue, projects, connections...) | internal only |
| `otel-collector` | receives agents' OpenTelemetry traces | localhost:4318 |
| `hr-bot` | the demo HR chatbot, an HTTP agent to evaluate | `http://hr-bot:8766/chat` inside the stack |
| `mcp-tools` | the policy tools as an MCP server | `http://mcp-tools:8000/mcp` inside the stack |
| `app` | the Streamlit demo of the RAG pipeline and agent | http://localhost:8501 |

Published ports listen on 127.0.0.1 only. The database is not published at all.

## Signing in

Open http://localhost:8080 and sign in with the value of `EVALKIT_ADMIN_KEY` in
`deploy/local/.env`. `setup.py` creates that file once with random secrets. It is
git-ignored and never copied into an image.

## What setup.py loads

- the dataset **sample** (10 HR policy questions);
- the connection **hr-bot** to the demo chatbot, tested live;
- if the repository's `.env` has `LLM_API_KEY`: the connections **llm-judge**
  (that model) and **policy-tools** (the MCP server, driven by that model), both
  tested live. Skip them with `--no-llm`;
- two runs: the `hr-bot-sample` config, and the hr-bot connection on **sample**.

Running it again changes nothing that already exists.

To evaluate your own agent, open **Connections**, connect it, then start a
**New run**. From inside the stack, your host machine is `host.docker.internal`.

## Agents on another machine: send conversations in

An agent that evalkit cannot call (on another laptop, behind a firewall) can send
its conversations instead. Add OpenTelemetry to the agent and point it at the
dashboard's address with the ingest key (`EVALKIT_INGEST_KEY` in `deploy/local/.env`;
it can only send traces, not read anything):

```python
# pip install opentelemetry-sdk opentelemetry-exporter-otlp-proto-http
from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

provider = TracerProvider(resource=Resource.create({"service.name": "my-agent", "service.version": "1.0"}))
provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(
    endpoint="https://<dashboard address>/v1/traces", headers={"x-api-key": "<ingest key>"})))
trace.set_tracer_provider(provider)
tracer = trace.get_tracer("my-agent")

def answer(question):
    with tracer.start_as_current_span("agent") as span:
        span.set_attribute("openinference.span.kind", "AGENT")
        span.set_attribute("input.value", question)
        reply = my_agent(question)              # the agent's existing code
        span.set_attribute("output.value", reply)
        return reply
```

The `monitor` service scores each conversation a few seconds after it arrives (errors,
latency, relevance, faithfulness when retrieved documents are recorded, refusals) with
the model from the repository's `.env`: it appears under **Latest conversations** on
the Monitoring page, usually within 15 seconds. Every hour it also adds a trend window
by `service.version`, with regression alerts.
Change `deploy/local/monitor.yaml` to sample fewer conversations or pick metrics.
This measures real usage; the full evaluation against expected answers still needs
evalkit to call the agent (Connections).

## Everyday commands

```bash
docker compose -f deploy/local/docker-compose.yml ps
docker compose -f deploy/local/docker-compose.yml logs -f evalkit
docker compose -f deploy/local/docker-compose.yml up -d --scale worker=3
docker compose -f deploy/local/docker-compose.yml down        # stop; data is kept
docker compose -f deploy/local/docker-compose.yml down -v     # stop and delete all data
```

## Make it reachable from the internet

```bash
python deploy/local/setup.py --public
```

This adds a Cloudflare quick tunnel that publishes **only the dashboard** at an
`https://….trycloudflare.com` address (printed at the end). The demo app,
database and internal services stay private. The address changes whenever the
tunnel restarts, and the site is up only while this machine and Docker run; for a
permanent address use a named Cloudflare tunnel with your own domain, or a server.

Who can get in:

- **API keys (default).** As admin, open **Project & access > API keys** and
  create a key per person or per organisation: one project per organisation keeps
  their data apart. Prefer the viewer role; runner keys can start runs that spend
  your model quota. Keys can expire and be revoked at any time.
- **Google sign-in.** Create a Google OAuth client (Web application) whose
  redirect URI is `<public address>/auth/callback`, publish its consent screen,
  then add to `deploy/local/.env`:

  ```
  EVALKIT_AUTH_MODE=oidc
  EVALKIT_PUBLIC_URL=<public address>
  OIDC_CLIENT_ID=...
  OIDC_CLIENT_SECRET=...
  EVALKIT_ADMIN_EMAIL=<your Google email>
  ```

  and restart: `docker compose -f deploy/local/docker-compose.yml up -d --force-recreate evalkit worker`.
  Everyone who signs in starts as a viewer; you promote people in Project & access.
  API keys keep working alongside it.

## Keep these safe

- `EVALKIT_CONNECTIONS_KEY` decrypts saved connection secrets. If it is lost,
  every connection's keys must be entered again.
- `deploy/local/.env` holds all of this deployment's secrets.

This setup is for one machine. For a team, use SSO and a managed database: see
[docs/deployment.md](../../docs/deployment.md) and `deploy/helm`.
