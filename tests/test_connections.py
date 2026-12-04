"""Connections: agents, tool servers, models and knowledge bases connected from the dashboard."""
import json
import sqlite3
import threading
import time

import pytest
import yaml

pytest.importorskip("starlette")
from starlette.testclient import TestClient  # noqa: E402

from zenspector.control.connections import CATALOG, SecretBox, catalog  # noqa: E402
from zenspector.errors import ConfigError, PluginDependencyError  # noqa: E402
from zenspector.plugins import REGISTRY, validate_options  # noqa: E402
from zenspector.server.app import create_app  # noqa: E402

RUNNER, ADMIN = "runner-key-0123456789", "admin-key-0123456789abc"
TOKEN = "demo-key"          # the mock agent's bearer token: must never appear in an API response or run file


def h(key):
    return {"x-api-key": key}


def echo_agent(q):
    return {"answer": f"echo: {q}"}


@pytest.fixture
def bot():
    from examples.mock_http_agent import make_server
    server = make_server(0, k=3)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}/chat"
    server.shutdown()


def make(tmp_path, monkeypatch, **extra):
    monkeypatch.setenv("ZENSPECTOR_AUDIT_LOG", str(tmp_path / "audit.jsonl"))
    monkeypatch.delenv("ZENSPECTOR_CONNECTIONS_KEY", raising=False)
    configs = tmp_path / "configs"
    configs.mkdir(exist_ok=True)
    (tmp_path / "cases.jsonl").write_text("".join(json.dumps({"id": f"c{i}", "input": q}) + "\n" for i, q in
                                                  enumerate(["How many days of annual leave do I get?",
                                                             "What is the minimum password length?"])),
                                          encoding="utf-8")
    (configs / "demo.yaml").write_text(yaml.safe_dump({
        "name": "demo", "system": {"type": "python", "target": "tests.test_connections:echo_agent"},
        "dataset": {"path": str(tmp_path / "cases.jsonl")}, "run": {"concurrency": 1}}), encoding="utf-8")
    cfg = {"storage": {"type": "local", "root": str(tmp_path / "runs")}, "configs_dir": str(configs),
           "auth": {"mode": "api_key", "api_keys": {RUNNER: {"name": "ci", "roles": ["runner"]},
                                                     ADMIN: {"name": "root", "roles": ["admin"]}}},
           **extra}
    return TestClient(create_app(cfg))


def http_conn(url, token=TOKEN, name="hr-bot"):
    return {"name": name, "type": "http", "description": "HR chatbot",
            "settings": {"url": url, "auth": "bearer", "request": {"message": "{input}"}, "answer_field": "reply.text",
                         "retrieved_field": "debug.sources"},
            "secrets": {"token": token}}


def wait(c, job, timeout=60):
    end = time.time() + timeout
    while time.time() < end:
        j = c.get(f"/api/v1/jobs/{job}", headers=h(ADMIN)).json()
        if j["status"] in ("finished", "failed", "cancelled"):
            return j
        time.sleep(0.05)
    raise AssertionError("job did not finish")


C = "/api/v1/projects/default/connections"


# ---------------------------------------------------------------- catalog
def test_catalog_lists_only_network_integrations_that_exist():
    ids = {c["id"] for c in CATALOG}
    # code-importing, process-starting and file-reading plugins stay config-only
    assert not ids & {"python", "custom", "langchain", "llamaindex", "crewai", "semantic_kernel", "folder",
                      "otel_replay", "pgvector"}
    cat = {"agent": "system", "tool": "system", "model": "model", "retriever": "retriever"}
    for c in catalog():
        assert (cat[c["kind"]], c["id"]) in {(s.category, s.name) for s in REGISTRY.list()}, c["id"]
        assert "build" not in c and c["status"] in ("verified", "mock-tested")


def test_every_catalog_form_builds_options_its_plugin_accepts():
    def fill(f):
        return {"url": "https://svc.example.com/x", "number": 3, "bool": True, "json": {"input": "{input}"},
                "select": f.get("options", [[None]])[0][0], "connection": "m"}.get(f["type"], "value-123456")
    model = {"provider": {"type": "openai_compatible", "base_url": "https://api.example.com/v1", "api_key": "k"},
             "model": "gpt"}
    for c in CATALOG:
        s = {f["key"]: f.get("default", fill(f)) for f in c["fields"]}
        if c["id"] == "http":
            s["auth"] = "bearer"
        block = c["build"](s, lambda n, k: model)
        if c["kind"] == "model":
            block = dict(block["provider"])
        category = {"agent": "system", "tool": "system", "model": "model", "retriever": "retriever"}[c["kind"]]
        try:
            cls = REGISTRY.get(category, block.pop("type"))
        except PluginDependencyError:
            continue                       # vendor SDK not installed here: its signature can't be loaded
        validate_options(cls, block, c["id"])      # raises on a misspelt or missing option


# ---------------------------------------------------------------- API
def test_connect_test_and_run_an_agent_without_a_config(tmp_path, monkeypatch, bot):
    c = make(tmp_path, monkeypatch)
    assert c.get("/api/v1/connections/catalog", headers=h(RUNNER)).json()["catalog"]
    # runners may use connections but not create them
    assert c.post(C, json=http_conn(bot), headers=h(RUNNER)).status_code == 403
    r = c.post(C, json=http_conn(bot), headers=h(ADMIN))
    assert r.status_code == 201, r.text
    assert r.json()["secrets_set"] == ["token"] and TOKEN not in r.text
    assert c.post(C, json=http_conn(bot), headers=h(ADMIN)).status_code == 409          # duplicate name

    listing = c.get(C, headers=h(RUNNER))
    assert TOKEN not in listing.text and listing.json()["can_manage"] is False
    row = sqlite3.connect(tmp_path / "runs" / "_platform" / "zenspector.db").execute(
        "SELECT settings, secrets FROM connections").fetchone()
    assert TOKEN not in row[0] and TOKEN not in row[1]                                   # encrypted at rest

    t = c.post(C + "/hr-bot/test", headers=h(RUNNER)).json()
    assert t["ok"] and "According to" in t["reply"], t
    assert c.get(C, headers=h(RUNNER)).json()["connections"][0]["last_test"]["ok"] is True
    bad = c.post(C + "/test", json=http_conn(bot, token="wrong-token-123"), headers=h(ADMIN)).json()
    assert not bad["ok"] and "401" in bad["detail"]
    # editing with a blank secret keeps the saved one
    upd = http_conn(bot)
    upd["secrets"] = {"token": ""}
    assert c.put(C + "/hr-bot", json=upd, headers=h(ADMIN)).status_code == 200
    assert c.post(C + "/hr-bot/test", headers=h(RUNNER)).json()["ok"]

    # a run from a connection and a registered dataset: no config file at all
    d = "/api/v1/projects/default/datasets"
    assert c.post(d, json={"name": "hr", "split": "dev"}, headers=h(ADMIN)).status_code == 201
    c.put(d + "/hr/versions", content=(tmp_path / "cases.jsonl").read_bytes(), headers=h(ADMIN))
    r = c.post("/api/v1/runs", json={"connections": {"agent": "hr-bot"}, "dataset": "hr"}, headers=h(RUNNER))
    assert r.status_code == 202, r.text
    assert wait(c, r.json()["job"])["status"] == "finished"
    rid = r.json()["run_id"]
    saved = (tmp_path / "runs" / rid / "config.yaml").read_text(encoding="utf-8")
    assert "connection: hr-bot" in saved and TOKEN not in saved and bot not in saved
    cases = c.get(f"/api/v1/runs/{rid}/cases", headers=h(RUNNER)).json()["cases"]
    by_id = {x["case_id"]: x for x in cases}
    assert len(cases) == 2 and "24 days" in by_id["c0"]["answer"] and not any(x.get("error") for x in cases)
    assert not any(TOKEN in p.read_text(encoding="utf-8", errors="ignore")
                   for p in (tmp_path / "runs" / rid).iterdir() if p.is_file())

    # the same connection replaces a config's own agent
    r = c.post("/api/v1/runs", json={"config": "demo", "connections": {"agent": "hr-bot"}}, headers=h(RUNNER))
    assert wait(c, r.json()["job"])["status"] == "finished"
    cases = c.get(f"/api/v1/runs/{r.json()['run_id']}/cases", headers=h(RUNNER)).json()["cases"]
    assert any("24 days" in x["answer"] for x in cases)          # the bot answered, not echo_agent

    # wrong kind / unknown connection / no dataset
    assert c.post("/api/v1/runs", json={"connections": {"agent": "nope"}, "dataset": "hr"},
                  headers=h(RUNNER)).status_code == 404
    assert c.post("/api/v1/runs", json={"connections": {"judge": "hr-bot"}, "config": "demo"},
                  headers=h(RUNNER)).status_code == 400
    assert c.post("/api/v1/runs", json={"connections": {"agent": "hr-bot"}}, headers=h(RUNNER)).status_code == 400

    assert c.delete(C + "/hr-bot", headers=h(RUNNER)).status_code == 403
    assert c.delete(C + "/hr-bot", headers=h(ADMIN)).status_code == 200
    log = c.get("/api/v1/audit", headers=h(ADMIN))
    assert {"connection.created", "connection.tested", "connection.updated", "connection.deleted"} <=         {e["event"] for e in log.json()["events"]}
    assert TOKEN not in log.text


def test_validation_refuses_bad_destinations_and_fields(tmp_path, monkeypatch):
    c = make(tmp_path, monkeypatch, connections={"allowed_hosts": ["127.0.0.1", "*.example.com"]})

    def err(body):
        r = c.post(C, json=body, headers=h(ADMIN))
        assert r.status_code == 400, r.text
        return r.json()["error"]

    assert "metadata" in err(http_conn("http://169.254.169.254/latest"))
    assert "allowed_hosts" in err(http_conn("https://evil.test/chat"))
    assert "http(s) URL" in err(http_conn("file:///etc/passwd"))
    body = http_conn("https://bot.example.com/chat")
    body["settings"]["class"] = "os:system"
    assert "unknown field" in err(body)
    assert "Token or key is required" in err({**http_conn("https://bot.example.com/chat"), "secrets": {}})
    assert "unknown connection type" in err({**http_conn("https://bot.example.com/chat"), "type": "python"})
    # an MCP server needs a connected model that can call tools
    assert c.post(C, json={"name": "claude", "type": "anthropic", "settings": {"model": "claude-sonnet-5-5"},
                           "secrets": {"api_key": "sk-ant-123456"}}, headers=h(ADMIN)).status_code == 201
    mcp = {"name": "tools", "type": "mcp", "settings": {"url": "https://mcp.example.com/mcp",
                                                        "model_connection": "claude"}}
    assert "needs one of" in err(mcp)
    assert c.post(C, json={"name": "gpt", "type": "openai_compatible",
                           "settings": {"base_url": "https://api.example.com/v1", "model": "gpt-5.4-mini"},
                           "secrets": {"api_key": "sk-123456"}}, headers=h(ADMIN)).status_code == 201
    mcp["settings"]["model_connection"] = "gpt"
    assert c.post(C, json=mcp, headers=h(ADMIN)).status_code == 201
    assert c.delete(C + "/gpt", headers=h(ADMIN)).status_code == 409          # still used by 'tools'


def test_resolution_builds_full_blocks_and_cli_refuses_references(tmp_path, monkeypatch):
    c = make(tmp_path, monkeypatch)
    c.post(C, json={"name": "gpt", "type": "openai_compatible",
                    "settings": {"base_url": "https://api.example.com/v1", "model": "gpt-5.4-mini"},
                    "secrets": {"api_key": "judge-key-1111"}}, headers=h(ADMIN))
    c.post(C, json={"name": "tools", "type": "mcp", "settings": {"url": "https://mcp.example.com/mcp",
                                                                 "model_connection": "gpt"},
                    "secrets": {"token": "mcp-token-123456"}}, headers=h(ADMIN))
    from zenspector.control import Platform
    conns = Platform({}, tmp_path / "runs", tmp_path / "configs", audit_to_db=False).connections   # the worker's view
    out = conns.resolve_config("default", {"system": {"connection": "tools"}, "judge": {"connection": "gpt", "cache": "off"}})
    assert out["system"]["server"] == {"url": "https://mcp.example.com/mcp",
                                       "headers": {"Authorization": "Bearer mcp-token-123456"}}
    assert out["system"]["model"]["api_key"] == "judge-key-1111" and out["system"]["model"]["model"] == "gpt-5.4-mini"
    assert out["judge"] == {"model": "gpt-5.4-mini", "cache": "off", "provider": {
        "type": "openai_compatible", "base_url": "https://api.example.com/v1", "api_key": "judge-key-1111"}}
    with pytest.raises(ConfigError, match="is a model"):
        conns.resolve_config("default", {"system": {"connection": "gpt"}})

    from zenspector import runner
    cfg = tmp_path / "ref.yaml"
    cfg.write_text(yaml.safe_dump({"name": "x", "system": {"connection": "tools"},
                                   "dataset": {"path": str(tmp_path / "cases.jsonl")}}), encoding="utf-8")
    with pytest.raises(ConfigError, match="resolved by the zenspector server"):
        runner.run(str(cfg), log=lambda *a: None)


def test_secret_box_needs_the_same_key(tmp_path, monkeypatch):
    monkeypatch.delenv("ZENSPECTOR_CONNECTIONS_KEY", raising=False)
    a = SecretBox(key_file=tmp_path / "k")
    token = a.seal({"api_key": "s3cret-value"})
    assert "s3cret" not in token and SecretBox(key_file=tmp_path / "k").open(token) == {"api_key": "s3cret-value"}
    from cryptography.fernet import Fernet
    with pytest.raises(ConfigError, match="not the one they were saved with"):
        SecretBox(Fernet.generate_key().decode()).open(token)
    with pytest.raises(ConfigError, match="shared by every server"):
        SecretBox(key_file=tmp_path / "k2", require_explicit=True).seal({"x": "y"})
