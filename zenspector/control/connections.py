"""Connections: agents, MCP tool servers, judge models and knowledge bases that a
project saves from the dashboard instead of writing them into a config file.

A connection is one catalog entry (which integration), its settings and its
secrets. A config, or the dashboard's New run dialog, refers to it by name:

    system:    {connection: support-bot}       # an agent or an MCP tool server
    judge:     {connection: groq-judge}        # a model
    retriever: {connection: policies-kb}       # a knowledge base

The worker swaps each reference for the full plugin block (secrets decrypted)
just before the run starts. The run's saved config.yaml keeps only the
reference, so no secret is ever written to a run's files.

Security
  * The catalog lists only integrations that talk to a network service. Plugins
    that import Python code (python, langchain, custom classes...), start local
    processes (MCP over stdio) or read server files (folder, OTel files) stay
    config-only: configs_dir is the administrator's, the dashboard is everyone's.
  * Secrets are encrypted (Fernet) before they reach the database, and the API
    never returns them: reads say only which secret fields are set.
  * Key: connections.encryption_key in server.yaml (use ${secret:...}) or the
    ZENSPECTOR_CONNECTIONS_KEY variable. A single-host install without either
    creates <storage root>/_platform/connections.key on first use (back it up:
    backups do not contain it). A PostgreSQL database means several servers, so
    there the key must be set explicitly.
  * Destinations: link-local and cloud metadata addresses are always refused;
    connections.allowed_hosts (glob patterns) limits where connections may point.
"""
from __future__ import annotations

import fnmatch
import ipaddress
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

from .. import audit
from ..errors import ConfigError, ConflictError
from .db import Database, valid_slug

KINDS = {"agent": "Agents", "tool": "Tool servers (MCP)", "model": "Judge models", "retriever": "Knowledge bases"}
# which config block a connection of each kind may fill
BLOCK_KINDS = {"system": ("agent", "tool"), "judge": ("model",), "retriever": ("retriever",)}
TEST_PROMPT = "This is a connection test from zenspector. Please reply with one short sentence."
_METADATA_HOSTS = {"metadata.google.internal", "metadata", "169.254.169.254", "fd00:ec2::254"}


# ---------------------------------------------------------------- catalog
def F(key: str, label: str, type: str = "text", *, required: bool = False, default: Any = None, help: str = "",
      placeholder: str = "", options: list | None = None, advanced: bool = False, show_if: dict | None = None,
      model_types: list[str] | None = None) -> dict:
    """One form field. type: text | url | secret | number | select | json | textarea | bool | connection."""
    f = {"key": key, "label": label, "type": type, "required": required, "help": help, "placeholder": placeholder,
         "advanced": advanced}
    if default is not None:
        f["default"] = default
    if options:
        f["options"] = options
    if show_if:
        f["show_if"] = show_if
    if model_types:
        f["model_types"] = model_types
    return f


def _opt(s: dict, *keys: str) -> dict:
    return {k: s[k] for k in keys if s.get(k) not in (None, "", [])}


def _http(s, _r):
    b = {"type": "http", "url": s["url"], "method": s.get("method") or "POST",
         "request": s.get("request") or {"input": "{input}"}, "answer_field": s.get("answer_field") or "answer",
         "timeout": s.get("timeout") or 60, **_opt(s, "trace_field", "retrieved_field", "status_field")}
    if s.get("verify_tls") is False:
        b["verify"] = False
    if s.get("auth") == "bearer":
        b["auth"] = {"type": "bearer", "token": s["token"]}
    elif s.get("auth") == "header":
        b["auth"] = {"type": "api_key", "header": s.get("header") or "X-API-Key", "key": s["token"]}
    return b


def _mcp(s, resolve):
    m = resolve(s["model_connection"], "model")
    server = {"url": s["url"]}
    if s.get("transport") == "sse":
        server["transport"] = "sse"
    if s.get("token"):
        server["headers"] = {"Authorization": f"Bearer {s['token']}"}
    tools = [t.strip() for t in str(s.get("tools") or "").split(",") if t.strip()]
    return {"type": "mcp", "server": server, "model": {**m["provider"], "model": s.get("model_name") or m["model"]},
            "max_steps": int(s.get("max_steps") or 6), **_opt(s, "system_prompt"), **({"tools": tools} if tools else {})}


def _model(ptype: str, *keys: str):
    def build(s, _r):
        return {"provider": {"type": ptype, **_opt(s, *keys)}, "model": s["model"]}
    return build


GEMINI_BASE = "https://generativelanguage.googleapis.com"


def _gemini(s, _r):
    """As a judge: the gemini provider. Agents use the same key natively through the gateway, /gemini/<name>."""
    return {"provider": {"type": "gemini", "api_key": s["api_key"], **_opt(s, "base_url")}, "model": s["model"]}


def _plain(ptype: str, *keys: str, fixed: dict | None = None):
    def build(s, _r):
        return {"type": ptype, **(fixed or {}), **_opt(s, *keys)}
    return build


_AUTH_HELP = "Leave blank to use the server's own identity"
CATALOG: list[dict] = [
    # ---- agents
    {"id": "http", "kind": "agent", "title": "HTTP / REST agent", "vendor": "Any API",
     "description": "Any chatbot or agent behind a JSON HTTP endpoint. Only its URL and response shape are needed.",
     "fields": [
         F("url", "Endpoint URL", "url", required=True, placeholder="https://bot.example.com/chat"),
         F("auth", "Authentication", "select", default="none",
           options=[["none", "None"], ["bearer", "Bearer token"], ["header", "API key header"]]),
         F("token", "Token or key", "secret", required=True, show_if={"auth": ["bearer", "header"]}),
         F("header", "Header name", default="X-API-Key", show_if={"auth": ["header"]}),
         F("request", "Request body", "json", default={"input": "{input}"},
           help="JSON sent for each question. {input} is replaced by the question text."),
         F("answer_field", "Answer field", default="answer", help="Dotted path to the answer in the response, e.g. reply.text"),
         F("method", "Method", "select", default="POST", options=[["POST", "POST"], ["GET", "GET"]], advanced=True),
         F("trace_field", "Tool-call trace field", advanced=True, help="Dotted path to a list of tool calls, if returned"),
         F("retrieved_field", "Retrieved documents field", advanced=True, help="Dotted path to the sources used, if returned"),
         F("status_field", "Status field", advanced=True, help="Dotted path to answered / unanswerable, if returned"),
         F("timeout", "Timeout (seconds)", "number", default=60, advanced=True),
         F("verify_tls", "Verify TLS certificate", "bool", default=True, advanced=True)],
     "build": _http},
    {"id": "openai_responses", "kind": "agent", "title": "OpenAI Responses", "vendor": "OpenAI",
     "description": "A model with tools through the OpenAI Responses API.",
     "fields": [F("model", "Model", required=True, placeholder="gpt-5.4-mini"),
                F("api_key", "API key", "secret", help="Leave blank to use OPENAI_API_KEY on the server"),
                F("instructions", "Instructions", "textarea", advanced=True),
                F("base_url", "Base URL", "url", advanced=True, help="For an OpenAI-compatible gateway")],
     "build": _plain("openai_responses", "model", "api_key", "instructions", "base_url")},
    {"id": "openai_assistants", "kind": "agent", "title": "OpenAI Assistants", "vendor": "OpenAI",
     "description": "An existing assistant, called through threads and runs.",
     "fields": [F("assistant_id", "Assistant ID", required=True, placeholder="asst_..."),
                F("api_key", "API key", "secret", help="Leave blank to use OPENAI_API_KEY on the server"),
                F("base_url", "Base URL", "url", advanced=True)],
     "build": _plain("openai_assistants", "assistant_id", "api_key", "base_url")},
    {"id": "azure_foundry", "kind": "agent", "title": "Azure AI Foundry agent", "vendor": "Microsoft",
     "description": "An agent in Azure AI Foundry Agent Service (threads and runs).",
     "fields": [F("endpoint", "Project endpoint", "url", required=True,
                  placeholder="https://<resource>.services.ai.azure.com/api/projects/<project>"),
                F("agent_id", "Agent ID", required=True, placeholder="asst_..."),
                F("tenant_id", "Tenant ID", help=_AUTH_HELP + " (managed identity or az login)"),
                F("client_id", "Client ID", help="Service principal; with tenant ID and secret"),
                F("client_secret", "Client secret", "secret")],
     "build": _plain("azure_foundry", "endpoint", "agent_id", "tenant_id", "client_id", "client_secret")},
    {"id": "bedrock_agent", "kind": "agent", "title": "Amazon Bedrock agent", "vendor": "AWS",
     "description": "A Bedrock Agent alias. Uses the server's AWS credentials (IAM role, SSO or environment).",
     "fields": [F("agent_id", "Agent ID", required=True), F("agent_alias_id", "Alias ID", required=True),
                F("region", "Region", placeholder="us-east-1")],
     "build": _plain("bedrock_agent", "agent_id", "agent_alias_id", "region")},
    {"id": "vertex_agent", "kind": "agent", "title": "Vertex AI Agent Engine", "vendor": "Google Cloud",
     "description": "A deployed Agent Engine (reasoning engine). Uses the server's Google credentials.",
     "fields": [F("project", "Project ID", required=True), F("location", "Location", default="us-central1"),
                F("reasoning_engine_id", "Reasoning engine ID", required=True)],
     "build": _plain("vertex_agent", "project", "location", "reasoning_engine_id")},
    {"id": "copilot_studio", "kind": "agent", "title": "Copilot Studio", "vendor": "Microsoft",
     "description": "A Copilot Studio agent over Direct Line. Give the Direct Line secret or a token endpoint.",
     "fields": [F("direct_line_secret", "Direct Line secret", "secret"),
                F("token_endpoint", "Token endpoint", "url", help="Instead of a secret"),
                F("user_id", "Test user ID", default="zenspector-user", advanced=True)],
     "check": lambda s: None if s.get("direct_line_secret") or s.get("token_endpoint")
     else "give the Direct Line secret or a token endpoint",
     "build": _plain("copilot_studio", "direct_line_secret", "token_endpoint", "user_id")},
    # ---- tool servers
    {"id": "mcp", "kind": "tool", "title": "MCP tool server", "vendor": "Model Context Protocol",
     "description": "A remote MCP server. A model you connected drives the tools, and the tool calls are scored.",
     "fields": [F("url", "Server URL", "url", required=True, placeholder="https://tools.example.com/mcp"),
                F("transport", "Transport", "select", default="streamable_http",
                  options=[["streamable_http", "Streamable HTTP"], ["sse", "Server-sent events"]]),
                F("token", "Bearer token", "secret"),
                F("model_connection", "Model that uses the tools", "connection", required=True,
                  model_types=["openai_compatible", "azure_openai"],
                  help="A connected OpenAI-compatible or Azure OpenAI model"),
                F("model_name", "Model name override", advanced=True),
                F("max_steps", "Max tool steps", "number", default=6, advanced=True),
                F("tools", "Only these tools", advanced=True, help="Comma-separated; blank = all"),
                F("system_prompt", "System prompt", "textarea", advanced=True)],
     "build": _mcp},
    # ---- models
    {"id": "openai_compatible", "kind": "model", "title": "OpenAI-compatible", "vendor": "OpenAI, Groq, vLLM, LM Studio…",
     "description": "Any endpoint that speaks the OpenAI chat API.",
     "fields": [F("base_url", "Base URL", "url", default="https://api.openai.com/v1",
                  help="Groq: https://api.groq.com/openai/v1"),
                F("api_key", "API key", "secret"), F("model", "Model", required=True, placeholder="gpt-5.4-mini")],
     "build": _model("openai_compatible", "base_url", "api_key")},
    {"id": "gemini", "kind": "model", "title": "Google Gemini", "vendor": "Google AI Studio",
     "description": "Gemini with an API key. Agents that use Gemini can also call it through Zenspector, "
                    "so each conversation is scored with no code change (see the gateway lines after saving).",
     "fields": [F("api_key", "Gemini API key", "secret", required=True, help="From aistudio.google.com"),
                F("model", "Model", required=True, default="gemini-2.5-flash"),
                F("base_url", "Base URL", "url", default=GEMINI_BASE, advanced=True)],
     "build": _gemini},
    {"id": "azure_openai", "kind": "model", "title": "Azure OpenAI", "vendor": "Microsoft",
     "description": "A deployment in Azure OpenAI or Azure AI Foundry.",
     "fields": [F("azure_endpoint", "Endpoint", "url", required=True, placeholder="https://<resource>.openai.azure.com"),
                F("api_key", "API key", "secret", help=_AUTH_HELP + " (Entra ID)"),
                F("model", "Deployment name", required=True), F("api_version", "API version", default="2024-10-21", advanced=True)],
     "build": _model("azure_openai", "azure_endpoint", "api_key", "api_version")},
    {"id": "anthropic", "kind": "model", "title": "Anthropic", "vendor": "Anthropic",
     "description": "Claude models through the Anthropic Messages API.",
     "fields": [F("api_key", "API key", "secret", required=True),
                F("model", "Model", required=True, placeholder="claude-sonnet-5-5")],
     "build": _model("anthropic", "api_key")},
    {"id": "ollama", "kind": "model", "title": "Ollama", "vendor": "Local models",
     "description": "A model served by Ollama.",
     "fields": [F("base_url", "Base URL", "url", default="http://localhost:11434"),
                F("model", "Model", required=True, placeholder="llama3.1")],
     "build": _model("ollama", "base_url")},
    {"id": "bedrock", "kind": "model", "title": "Amazon Bedrock", "vendor": "AWS",
     "description": "Bedrock Converse API. Uses the server's AWS credentials.",
     "fields": [F("region", "Region", placeholder="us-east-1"), F("model", "Model ID", required=True)],
     "build": _model("bedrock", "region")},
    {"id": "vertex", "kind": "model", "title": "Vertex AI (Gemini)", "vendor": "Google Cloud",
     "description": "Gemini models on Vertex AI. Uses the server's Google credentials.",
     "fields": [F("project", "Project ID", required=True), F("location", "Location", default="us-central1"),
                F("model", "Model", required=True, placeholder="gemini-2.5-flash")],
     "build": _model("vertex", "project", "location")},
    # ---- knowledge bases
    {"id": "qdrant", "kind": "retriever", "title": "Qdrant", "vendor": "Qdrant",
     "description": "A Qdrant collection.",
     "fields": [F("url", "URL", "url", required=True, placeholder="https://xyz.cloud.qdrant.io:6333"),
                F("api_key", "API key", "secret"), F("collection", "Collection", required=True),
                F("text_field", "Text field", default="text"),
                F("embedder", "Embedder", default="sentence-transformers:all-MiniLM-L6-v2", advanced=True,
                  help="Must match the model the collection was built with")],
     "build": _plain("qdrant", "url", "api_key", "collection", "text_field", "embedder")},
    {"id": "pinecone", "kind": "retriever", "title": "Pinecone", "vendor": "Pinecone",
     "description": "A Pinecone index.",
     "fields": [F("index_name", "Index name", required=True), F("api_key", "API key", "secret", required=True),
                F("namespace", "Namespace"), F("text_field", "Text field", default="text"),
                F("embedder", "Embedder", default="sentence-transformers:all-MiniLM-L6-v2", advanced=True)],
     "build": _plain("pinecone", "index_name", "api_key", "namespace", "text_field", "embedder")},
    {"id": "elasticsearch", "kind": "retriever", "title": "Elasticsearch", "vendor": "Elastic",
     "description": "BM25 search over an Elasticsearch index.",
     "fields": [F("url", "URL", "url", required=True), F("index", "Index", required=True),
                F("username", "Username"), F("password", "Password", "secret"),
                F("text_field", "Text field", default="content")],
     "build": _plain("elasticsearch", "url", "index", "username", "password", "text_field")},
    {"id": "opensearch", "kind": "retriever", "title": "OpenSearch", "vendor": "OpenSearch",
     "description": "BM25 search over an OpenSearch index.",
     "fields": [F("url", "URL", "url", required=True), F("index", "Index", required=True),
                F("username", "Username"), F("password", "Password", "secret"),
                F("text_field", "Text field", default="content")],
     "build": _plain("opensearch", "url", "index", "username", "password", "text_field")},
    {"id": "azure_ai_search", "kind": "retriever", "title": "Azure AI Search", "vendor": "Microsoft",
     "description": "Keyword search over an Azure AI Search index.",
     "fields": [F("endpoint", "Endpoint", "url", required=True, placeholder="https://<service>.search.windows.net"),
                F("index", "Index", required=True), F("api_key", "API key", "secret", help=_AUTH_HELP),
                F("text_field", "Text field", default="content")],
     "build": _plain("azure_ai_search", "endpoint", "index", "api_key", "text_field")},
]
_BY_ID = {c["id"]: c for c in CATALOG}
_PLUGIN_CATEGORY = {"agent": "system", "tool": "system", "model": "model", "retriever": "retriever"}


def catalog() -> list[dict]:
    """The catalog for the dashboard (no build functions), with each plugin's verification status."""
    from ..plugins import REGISTRY
    status = {(s.category, s.name): (s.status, s.extra) for s in REGISTRY.list()}
    out = []
    for c in CATALOG:
        st, extra = status.get((_PLUGIN_CATEGORY[c["kind"]], c["id"]), ("mock-tested", None))
        out.append({k: v for k, v in c.items() if k not in ("build", "check")} | {"status": st, "extra": extra})
    return out


def entry(type_id: str) -> dict:
    c = _BY_ID.get(type_id)
    if not c:
        raise ValueError(f"unknown connection type '{type_id}'. Choose one of: {', '.join(sorted(_BY_ID))}")
    return c


# ---------------------------------------------------------------- encryption
class SecretBox:
    """Fernet encryption for connection secrets."""

    def __init__(self, key: str | None = None, key_file: Path | None = None, require_explicit: bool = False):
        self._key = key or os.environ.get("ZENSPECTOR_CONNECTIONS_KEY") or None
        self.key_file, self.require_explicit = key_file, require_explicit
        self._f = None

    def _fernet(self):
        if self._f is None:
            from cryptography.fernet import Fernet
            key = self._key
            if not key:
                if self.require_explicit or self.key_file is None:
                    raise ConfigError("saving connection secrets needs an encryption key shared by every server: "
                                      "set connections.encryption_key in server.yaml (from a secrets manager) or "
                                      "ZENSPECTOR_CONNECTIONS_KEY. Create one with: python -m zenspector keygen")
                key = self._file_key()
            try:
                self._f = Fernet(key.encode() if isinstance(key, str) else key)
            except (ValueError, TypeError) as e:
                raise ConfigError("connections encryption key is not a valid Fernet key "
                                  "(create one with: python -m zenspector keygen)") from e
        return self._f

    def _file_key(self) -> str:
        from cryptography.fernet import Fernet
        p = self.key_file
        if p.is_file():
            return p.read_text(encoding="utf-8").strip()
        p.parent.mkdir(parents=True, exist_ok=True)
        key = Fernet.generate_key().decode()
        try:
            fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:             # another process created it first
            return p.read_text(encoding="utf-8").strip()
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(key)
        return key

    def seal(self, values: dict) -> str | None:
        if not values:
            return None
        return self._fernet().encrypt(json.dumps(values).encode()).decode()

    def open(self, token: str | None) -> dict:
        if not token:
            return {}
        from cryptography.fernet import InvalidToken
        try:
            return json.loads(self._fernet().decrypt(token.encode()))
        except InvalidToken as e:
            raise ConfigError("cannot decrypt connection secrets: the encryption key is not the one they were "
                              "saved with. Restore the old key, or enter the secrets again.") from e


# ---------------------------------------------------------------- validation
def _host_allowed(host: str, allowed: list[str] | None) -> str | None:
    h = (host or "").lower().strip("[]")
    if not h:
        return "has no host"
    if h in _METADATA_HOSTS:
        return f"points at a cloud metadata service ({h})"
    try:
        ip = ipaddress.ip_address(h)
        if ip.is_link_local:
            return f"points at a link-local address ({h})"
    except ValueError:
        pass
    if allowed is not None and not any(fnmatch.fnmatch(h, pat.lower()) for pat in allowed):
        return f"host '{h}' is not in connections.allowed_hosts"
    return None


def validate(c: dict, settings: dict, secrets: dict, allowed_hosts: list[str] | None,
             lookup: Callable[[str], dict | None]) -> tuple[dict, dict]:
    """Check and coerce a form. Returns (settings, secrets); raises ValueError with every problem."""
    fields = {f["key"]: f for f in c["fields"]}
    errors: list[str] = []
    unknown = sorted((set(settings) | set(secrets)) - set(fields))
    if unknown:
        errors.append(f"unknown field(s): {', '.join(unknown)}")
    out_s, out_x = {}, {}
    merged = {**settings, **secrets}

    def visible(f):
        cond = f.get("show_if") or {}
        return all(str(merged.get(k, fields[k].get("default"))) in [str(x) for x in v] for k, v in cond.items())

    for key, f in fields.items():
        v = merged.get(key)
        if v is None or v == "":
            if f["required"] and visible(f):
                errors.append(f"{f['label']} is required")
            continue
        if not visible(f):
            continue
        t = f["type"]
        try:
            if t == "number":
                v = float(v)
                v = int(v) if v.is_integer() else v
                if v <= 0:
                    raise ValueError
            elif t == "bool":
                v = v if isinstance(v, bool) else str(v).lower() in ("1", "true", "yes", "on")
            elif t == "json":
                if isinstance(v, str):
                    v = json.loads(v)
                if not isinstance(v, (dict, list)):
                    raise ValueError
            elif t == "select":
                if str(v) not in [o[0] for o in f["options"]]:
                    raise ValueError
            elif t == "connection":
                ref = lookup(valid_slug(str(v), "connection"))
                if not ref or ref["kind"] != "model":
                    errors.append(f"{f['label']}: no model connection named '{v}' in this project")
                    continue
                if f.get("model_types") and ref["type"] not in f["model_types"]:
                    errors.append(f"{f['label']}: '{v}' is a {ref['type']} model; this needs one of "
                                  f"{', '.join(f['model_types'])}")
                    continue
            else:
                v = str(v).strip()
                if len(v) > 20000:
                    raise ValueError
                if t == "url":
                    u = urlparse(v)
                    if u.scheme not in ("http", "https") or not u.hostname:
                        errors.append(f"{f['label']} must be an http(s) URL")
                        continue
                    bad = _host_allowed(u.hostname, allowed_hosts)
                    if bad:
                        errors.append(f"{f['label']} {bad}")
                        continue
        except (ValueError, TypeError):
            errors.append(f"{f['label']} has an invalid value")
            continue
        (out_x if t == "secret" else out_s)[key] = v
    if c.get("check") and not errors:
        msg = c["check"]({**out_s, **out_x})
        if msg:
            errors.append(msg)
    if errors:
        raise ValueError("; ".join(errors))
    return out_s, out_x


def _merge_secrets(saved: dict, incoming: dict | None) -> dict:
    """A blank secret field keeps the saved value; null clears it."""
    out = dict(saved)
    for k, v in (incoming or {}).items():
        if v is None:
            out.pop(k, None)
        elif v != "":
            out[k] = v
    return out


# ---------------------------------------------------------------- store
class Connections:
    def __init__(self, db: Database, box: SecretBox, allowed_hosts: list[str] | None = None,
                 test_timeout: float = 60):
        self.db, self.box, self.allowed_hosts, self.test_timeout = db, box, allowed_hosts, test_timeout

    @classmethod
    def from_config(cls, db: Database, cfg: dict | None, local_root: Path) -> "Connections":
        cfg = cfg or {}
        box = SecretBox(cfg.get("encryption_key"), Path(local_root) / "_platform" / "connections.key",
                        require_explicit=db.dialect == "postgres")
        hosts = cfg.get("allowed_hosts")
        return cls(db, box, list(hosts) if hosts is not None else None, float(cfg.get("test_timeout", 60)))

    # ----- reads (never include secret values) -----
    @staticmethod
    def _public(r: dict) -> dict:
        c = _BY_ID.get(r["type"]) or {"title": r["type"], "kind": r["kind"], "fields": []}
        secret_keys = [f["key"] for f in c["fields"] if f["type"] == "secret"]
        return {"name": r["name"], "project": r["project"], "kind": r["kind"], "type": r["type"],
                "title": c["title"], "description": r.get("description") or "",
                "settings": json.loads(r["settings"] or "{}"),
                "secrets_set": [k for k in secret_keys if k in json.loads(r.get("secret_keys") or "[]")],
                "created_by": r["created_by"], "created_at": r["created_at"],
                "updated_by": r["updated_by"], "updated_at": r["updated_at"],
                "last_test": None if r["last_test_at"] is None else
                {"at": r["last_test_at"], "ok": bool(r["last_test_ok"]), "detail": r["last_test_detail"] or "",
                 "latency_ms": r["last_test_ms"]}}

    def _row(self, project: str, name: str) -> dict | None:
        return self.db.one("SELECT * FROM connections WHERE project = %s AND name = %s", (project, name))

    def list(self, project: str) -> list[dict]:
        return [self._public(r) for r in
                self.db.query("SELECT * FROM connections WHERE project = %s ORDER BY kind, name", (project,))]

    def get(self, project: str, name: str) -> dict | None:
        r = self._row(project, name)
        return self._public(r) if r else None

    # ----- writes -----
    def save(self, project: str, name: str, type_id: str, settings: dict, secrets: dict, actor: str,
             description: str = "", create: bool = True) -> dict:
        valid_slug(name, "connection")
        c = entry(type_id)
        old = self._row(project, name)
        if create and old:
            raise ConflictError(f"a connection named '{name}' already exists in this project", {"name": name})
        if not create and not old:
            raise KeyError(f"no connection '{name}' in project '{project}'")
        if old and old["type"] != type_id:
            raise ValueError("a connection's type cannot change; create a new connection instead")
        secrets = _merge_secrets(self.box.open(old["secrets"]) if old else {}, secrets)
        s, x = validate(c, settings or {}, secrets, self.allowed_hosts, lambda n: self.get(project, n))
        now = time.time()
        args = (json.dumps(s), self.box.seal(x), json.dumps(sorted(x)), str(description or "")[:500])
        if old:
            self.db.execute("UPDATE connections SET settings = %s, secrets = %s, secret_keys = %s, description = %s, "
                            "updated_by = %s, updated_at = %s, last_test_at = NULL, last_test_ok = NULL, "
                            "last_test_detail = NULL, last_test_ms = NULL WHERE project = %s AND name = %s",
                            (*args, actor, now, project, name))
        else:
            self.db.execute("INSERT INTO connections (project, name, kind, type, settings, secrets, secret_keys, "
                            "description, created_by, created_at, updated_by, updated_at) "
                            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                            (project, name, c["kind"], type_id, *args, actor, now, actor, now))
        audit.emit("connection.updated" if old else "connection.created", project=project, connection=name,
                   type=type_id, secrets=sorted(x))
        return self.get(project, name)

    def delete(self, project: str, name: str) -> None:
        users = [r["name"] for r in self.db.query("SELECT name, settings FROM connections WHERE project = %s",
                                                   (project,))
                 if json.loads(r["settings"] or "{}").get("model_connection") == name]
        if users:
            raise ConflictError(f"'{name}' is used by {', '.join(users)}; change or delete those first",
                                {"used_by": users})
        if not self.db.execute("DELETE FROM connections WHERE project = %s AND name = %s", (project, name)):
            raise KeyError(f"no connection '{name}' in project '{project}'")
        audit.emit("connection.deleted", project=project, connection=name)

    def delete_project(self, project: str) -> None:
        self.db.execute("DELETE FROM connections WHERE project = %s", (project,))

    # ----- resolution (worker side; secrets included) -----
    def resolve(self, project: str, name: str, want: tuple[str, ...] | str | None = None, _depth: int = 0) -> dict:
        """The plugin block for a connection, secrets decrypted. Model connections resolve to
        {"provider": {...}, "model": name}."""
        if _depth > 3:
            raise ConfigError("connection references nest too deeply")
        r = self._row(project, name)
        if not r:
            raise ConfigError(f"no connection named '{name}' in project '{project}'. Connect it on the "
                              "Connections page, or fix the name in the config.")
        want = (want,) if isinstance(want, str) else want
        if want and r["kind"] not in want:
            raise ConfigError(f"connection '{name}' is a {r['kind']}; this needs a {' or '.join(want)}")
        values = {**json.loads(r["settings"] or "{}"), **self.box.open(r["secrets"])}
        from ..secrets import remember
        for k, v in values.items():
            if k in json.loads(r.get("secret_keys") or "[]"):
                remember(str(v))
        return entry(r["type"])["build"](values, lambda n, k: self.resolve(project, n, k, _depth + 1))

    def raw(self, project: str, name: str) -> tuple[str, dict]:
        """(type, settings with secrets decrypted) for server-side use such as the model gateway."""
        r = self._row(project, name)
        if not r:
            raise KeyError(f"no connection named '{name}' in project '{project}'")
        values = {**json.loads(r["settings"] or "{}"), **self.box.open(r["secrets"])}
        from ..secrets import remember
        for k in json.loads(r.get("secret_keys") or "[]"):
            if values.get(k):
                remember(str(values[k]))
        return r["type"], values

    def resolve_config(self, project: str, cfg: dict) -> dict:
        """Blocks of a config that refer to connections -> full blocks (only the changed keys)."""
        out = {}
        for block, kinds in BLOCK_KINDS.items():
            b = cfg.get(block)
            if not isinstance(b, dict) or "connection" not in b:
                continue
            extra = {k: v for k, v in b.items() if k != "connection"}
            res = self.resolve(project, str(b["connection"]), kinds)
            if block == "judge":
                out[block] = {"model": res["model"], "provider": res["provider"], **extra}
            elif block == "retriever" or block == "system":
                out[block] = {**res, **extra}
        return out

    # ----- live test -----
    def test(self, project: str, type_id: str, settings: dict, secrets: dict, name: str | None = None) -> dict:
        """Validate a form (merged with a saved connection's secrets when name is given) and call the service."""
        c = entry(type_id)
        old = self._row(project, name) if name else None
        secrets = _merge_secrets(self.box.open(old["secrets"]) if old else {}, secrets)
        s, x = validate(c, settings or {}, secrets, self.allowed_hosts, lambda n: self.get(project, n))
        from ..secrets import remember
        for v in x.values():
            remember(str(v))
        block = c["build"]({**s, **x}, lambda n, k: self.resolve(project, n, k, 1))
        return probe(c["kind"], block, self.test_timeout)

    def test_saved(self, project: str, name: str) -> dict:
        r = self._row(project, name)
        if not r:
            raise KeyError(f"no connection '{name}' in project '{project}'")
        result = probe(r["kind"], self.resolve(project, name), self.test_timeout)
        self.db.execute("UPDATE connections SET last_test_at = %s, last_test_ok = %s, last_test_detail = %s, "
                        "last_test_ms = %s WHERE project = %s AND name = %s",
                        (time.time(), 1 if result["ok"] else 0, result["detail"][:1000], result["latency_ms"],
                         project, name))
        audit.emit("connection.tested", project=project, connection=name, ok=result["ok"])
        return result


def _call(kind: str, block: dict) -> tuple[str, str]:
    """(detail, reply) from one real call to the service."""
    from ..plugins import REGISTRY
    if kind in ("agent", "tool"):
        agent = REGISTRY.build("system", block)
        try:
            r = agent.run(TEST_PROMPT)
        finally:
            agent.close()
        if r.error:
            raise RuntimeError(r.error)
        tools = f", {len(r.trace)} tool call(s)" if r.trace else ""
        return f"the agent answered{tools}", r.answer or ""
    if kind == "model":
        from ..providers import build_provider
        prov = build_provider(dict(block["provider"]))
        try:
            out = prov.complete([{"role": "user", "content": "Reply with the single word OK."}],
                                model=block["model"], max_tokens=16)
        finally:
            prov.close()
        return f"model {block['model']} replied", out.text or ""
    ret = REGISTRY.build("retriever", block)
    try:
        docs = ret.search("test", k=3)
    finally:
        ret.close()
    return f"search returned {len(docs)} document(s)", (docs[0].text if docs else "")


def probe(kind: str, block: dict, timeout: float = 60) -> dict:
    """One real request to the connected service, with a time limit. Never raises."""
    from ..secrets import redact
    t0 = time.perf_counter()
    ex = ThreadPoolExecutor(max_workers=1, thread_name_prefix="zenspector-conn-test")
    try:
        detail, reply = ex.submit(_call, kind, block).result(timeout=timeout)
        ok = True
    except FutureTimeout:
        ok, detail, reply = False, f"no reply within {timeout:g} s", ""
    except Exception as e:   # the service's own error is the useful message
        ok, detail, reply = False, f"{type(e).__name__}: {e}", ""
    finally:
        ex.shutdown(wait=False)
    return {"ok": ok, "detail": redact(detail)[:1000], "reply": redact(str(reply))[:400],
            "latency_ms": round((time.perf_counter() - t0) * 1000, 1)}


__all__ = ["CATALOG", "KINDS", "BLOCK_KINDS", "Connections", "SecretBox", "catalog", "entry", "probe", "validate"]
