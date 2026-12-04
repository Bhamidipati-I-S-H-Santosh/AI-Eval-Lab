"""The ready-made Azure configs (examples/azure/): they validate, keep data inside Azure,
and say exactly what is missing before anything is configured."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from zenspector import runner
from zenspector.config import missing_settings, require_settings
from zenspector.errors import ConfigError

AGENT = "examples/azure/agent.yaml"
KB = "examples/azure/knowledge_base.yaml"
REQUIRED = ["AZURE_AI_PROJECT_ENDPOINT", "AZURE_AI_AGENT_ID", "AZURE_SEARCH_ENDPOINT", "AZURE_SEARCH_INDEX",
            "AZURE_OPENAI_ENDPOINT", "AZURE_OPENAI_JUDGE_DEPLOYMENT"]
VALUES = {
    "AZURE_AI_PROJECT_ENDPOINT": "https://contoso-ai.services.ai.azure.com/api/projects/hr",
    "AZURE_AI_AGENT_ID": "asst_test123",
    "AZURE_SEARCH_ENDPOINT": "https://contoso-search.search.windows.net",
    "AZURE_SEARCH_INDEX": "hr-policies",
    "AZURE_OPENAI_ENDPOINT": "https://contoso-aoai.openai.azure.com",
    "AZURE_OPENAI_JUDGE_DEPLOYMENT": "gpt-judge",
}


@pytest.fixture
def unset(monkeypatch):
    import dotenv
    monkeypatch.setattr(dotenv, "load_dotenv", lambda *a, **k: False)   # ignore a developer's real .env
    for k in REQUIRED + ["AZURE_SEARCH_MODE", "AZURE_SEARCH_KEY"]:
        monkeypatch.delenv(k, raising=False)
    return monkeypatch


def test_unconfigured_template_lists_every_missing_setting_at_once(unset):
    cfg = runner.load_config(AGENT)                    # loading and validating need no settings
    assert missing_settings(cfg) == REQUIRED           # optional ones have defaults and are not listed
    with pytest.raises(ConfigError) as e:
        runner.build_from_config(cfg)
    msg = str(e.value)
    assert "not configured yet" in msg and all(f"- {k}" in msg for k in REQUIRED) and ".env.example" in msg
    assert missing_settings(runner.load_config(KB)) == ["AZURE_SEARCH_ENDPOINT", "AZURE_SEARCH_INDEX"]


def test_configured_template_keeps_data_inside_azure(unset):
    for k, v in VALUES.items():
        unset.setenv(k, v)
    cfg = runner.load_config(AGENT)
    require_settings(cfg)
    hosts = dict((h, c) for c, h in cfg["_egress"])
    assert {"contoso-ai.services.ai.azure.com", "contoso-search.search.windows.net",
            "contoso-aoai.openai.azure.com"} <= set(hosts)
    unset.setenv("AZURE_OPENAI_ENDPOINT", "https://api.openai.com/v1")        # not an Azure host
    with pytest.raises(ConfigError, match="data egress blocked"):
        runner.load_config(AGENT)


def test_every_documented_setting_is_in_env_example():
    text = Path(".env.example").read_text(encoding="utf-8")
    yaml_text = Path(AGENT).read_text(encoding="utf-8") + Path(KB).read_text(encoding="utf-8")
    import re
    used = set(re.findall(r"\$\{([A-Z][A-Z0-9_]*)", yaml_text))
    assert used and all(f"{v}=" in text for v in used), sorted(v for v in used if f"{v}=" not in text)


def test_example_cases_are_valid_but_refuse_to_run(tmp_path):
    rows = [json.loads(line) for line in Path("examples/azure/cases.example.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()]
    assert any(r.get("unanswerable") for r in rows) and any(r.get("expected_sources") for r in rows)
    with pytest.raises(ConfigError, match="placeholders"):
        runner.build_cases({"dataset": {"path": "examples/azure/cases.example.jsonl"}}, None, None)
    missing = tmp_path / "cases.jsonl"
    (tmp_path / "cases.example.jsonl").write_text(Path("examples/azure/cases.example.jsonl").read_text(encoding="utf-8"),
                                                  encoding="utf-8")
    with pytest.raises(ConfigError, match="cases.example.jsonl.*zenspector generate"):
        runner.build_cases({"dataset": {"path": str(missing)}, "_path": AGENT}, None, None)


def test_missing_settings_ignores_defaults_and_private_keys(monkeypatch):
    monkeypatch.delenv("X_UNSET", raising=False)
    monkeypatch.setenv("X_EMPTY", "")
    cfg = {"a": "${X_UNSET}", "b": "${X_DEFAULT:-ok}", "c": ["${X_EMPTY}"], "_raw": "${X_RAW}",
           "d": "${secret:vault-name}"}
    assert missing_settings(cfg) == ["X_UNSET", "X_EMPTY"]
