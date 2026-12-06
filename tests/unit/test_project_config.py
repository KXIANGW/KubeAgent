"""Shared YAML config + per-developer .env + environment precedence."""

from __future__ import annotations

import os
import stat

import pytest
from pydantic import ValidationError

from kubeagent.config import (
    DEFAULT_CONFIG_FILE,
    ensure_env_secrets,
    load_settings,
    load_yaml_config,
)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for key in list(os.environ):
        if key.startswith("KUBEAGENT_"):
            monkeypatch.delenv(key)


YAML = """
llm:
  use: lite
  models:
    lite: {provider: google, model: gemini-3.5-flash-lite}
    opus: {provider: anthropic, model: claude-opus-5-5, max_tokens: 16000}
  max_tokens: 4096
agent:
  max_steps: 12
sandbox:
  slots: 3
idle_timeout_seconds: 45
postgres:
  port: 25432
"""


def write(tmp_path, name, text):
    path = tmp_path / name
    path.write_text(text)
    return path


def test_committed_project_yaml_is_valid_and_selects_gemini_flash_lite():
    s = load_settings(config_file=DEFAULT_CONFIG_FILE)
    assert (s.llm_provider, s.llm_model) == ("google", "gemini-3.5-flash-lite")
    assert s.agent_max_steps <= 20 and s.llm_requests_per_minute > 0  # bounded usage


def test_yaml_groups_flatten_and_model_selection(tmp_path):
    s = load_settings(config_file=write(tmp_path, "c.yaml", YAML))
    assert (s.llm_provider, s.llm_model, s.llm_max_tokens) == (
        "google", "gemini-3.5-flash-lite", 4096)
    assert (s.agent_max_steps, s.sandbox_slots, s.idle_timeout_seconds) == (12, 3, 45)
    assert s.postgres_port == 25432
    swapped = write(tmp_path, "d.yaml", YAML.replace("use: lite", "use: opus"))
    s = load_settings(config_file=swapped)
    assert (s.llm_provider, s.llm_model, s.llm_max_tokens) == (
        "anthropic", "claude-opus-5-5", 16000)  # model entry overrides the group value


def test_precedence_env_file_over_yaml_and_environment_over_both(tmp_path, monkeypatch):
    cfg = write(tmp_path, "c.yaml", YAML)
    env = write(tmp_path, ".env", "KUBEAGENT_IDLE_TIMEOUT_SECONDS=30\n"
                                  "KUBEAGENT_GOOGLE_API_KEY=k-from-dotenv\n"
                                  "KUBEAGENT_ANTHROPIC_API_KEY=\n")
    s = load_settings(env_file=env, config_file=cfg)
    assert s.idle_timeout_seconds == 30
    assert s.llm_api_key().get_secret_value() == "k-from-dotenv"
    assert s.anthropic_api_key is None  # empty value means unset
    monkeypatch.setenv("KUBEAGENT_IDLE_TIMEOUT_SECONDS", "20")
    assert load_settings(env_file=env, config_file=cfg).idle_timeout_seconds == 20
    assert load_settings(env_file=env, config_file=cfg,
                         idle_timeout_seconds=10).idle_timeout_seconds == 10


@pytest.mark.parametrize("text, message", [
    ("llm:\n  use: nope\n  models: {lite: {provider: google}}\n", "llm.use"),
    ("agent:\n  max_stepz: 3\n", "unknown setting"),
    ("google_api_key: abc\n", "belong in .env"),
    ("postgres:\n  password: abc\n", "belong in .env"),
])
def test_invalid_yaml_is_rejected(tmp_path, text, message):
    with pytest.raises(ValueError, match=message):
        load_yaml_config(write(tmp_path, "bad.yaml", text))


def test_hard_limits_still_apply_through_yaml(tmp_path):
    with pytest.raises(ValidationError):
        load_settings(config_file=write(tmp_path, "c.yaml", "sandbox:\n  slots: 4\n"))


def test_storage_endpoints_derive_from_ports_and_password(tmp_path):
    env = write(tmp_path, ".env", "KUBEAGENT_POSTGRES_PASSWORD=p@ss/word\n")
    s = load_settings(env_file=env, config_file=write(tmp_path, "c.yaml", YAML))
    assert s.database_url.get_secret_value() == \
        "postgresql://kubeagent:p%40ss%2Fword@127.0.0.1:25432/kubeagent"
    assert s.s3_endpoint == "http://127.0.0.1:19000"
    assert "p@ss/word" in s.secret_values()
    assert load_settings().database_url is None  # no password -> no URL


def test_ensure_env_secrets_migrates_legacy_then_keeps_values(tmp_path):
    legacy = tmp_path / "legacy"
    legacy.mkdir()
    (legacy / "postgres_password").write_text("old-pg-password")
    env = write(tmp_path, ".env", "# mine\nKUBEAGENT_GOOGLE_API_KEY=keep-me\n"
                                  "KUBEAGENT_POSTGRES_PASSWORD=changeme\n")
    filled = ensure_env_secrets(env, legacy)
    assert filled == ["KUBEAGENT_POSTGRES_PASSWORD", "KUBEAGENT_S3_ACCESS_KEY",
                      "KUBEAGENT_S3_SECRET_KEY"]
    text = env.read_text()
    assert "# mine" in text and "KUBEAGENT_GOOGLE_API_KEY=keep-me" in text
    assert "KUBEAGENT_POSTGRES_PASSWORD=old-pg-password" in text  # existing DB still works
    assert stat.S_IMODE(env.stat().st_mode) == 0o600
    s = load_settings(env_file=env)
    assert len(s.s3_secret_key.get_secret_value()) >= 30
    assert ensure_env_secrets(env, legacy) == []  # idempotent
    assert env.read_text() == text


def test_project_step_budget_fits_every_scripted_demo_trace():
    from kubeagent.agent.models import TRACES

    s = load_settings(config_file=DEFAULT_CONFIG_FILE)
    sample = {k: "10.0.0.1:1" for k in ("pg", "s3", "api", "dns", "internet", "peer")}
    for name, trace in TRACES.items():
        turns = trace(**sample) if name == "security-suite" else trace()
        assert len(turns) <= s.agent_max_steps, name


def test_committed_system_prompt_file_is_used_by_default():
    settings = load_settings(config_file=DEFAULT_CONFIG_FILE)
    assert settings.agent_system_prompt_file == "config/prompts/system.md"
    assert settings.agent_system_prompt().startswith("You are a careful Python coding agent")


def test_system_prompt_file_is_reread_and_validated(tmp_path):
    prompt = write(tmp_path, "prompt.md", "first\n")
    settings = load_settings(agent_system_prompt_file=str(prompt))
    assert settings.agent_system_prompt() == "first"
    prompt.write_text("second")  # edits apply without reloading settings
    assert settings.agent_system_prompt() == "second"
    prompt.write_text("  \n")
    with pytest.raises(ValueError, match="empty"):
        settings.agent_system_prompt()
    missing = load_settings(agent_system_prompt_file=str(tmp_path / "nope.md"))
    with pytest.raises(ValueError, match="cannot read"):
        missing.agent_system_prompt()


def test_graph_sends_the_given_system_prompt():
    from langchain_core.messages import HumanMessage
    from langgraph.checkpoint.memory import InMemorySaver

    from kubeagent.agent.graph import build_graph
    from kubeagent.agent.models import ScriptedChatModel

    seen = []

    class Recording(ScriptedChatModel):
        def _generate(self, messages, *args, **kwargs):
            seen.append(messages)
            return super()._generate(messages, *args, **kwargs)

    graph = build_graph(Recording(turns=[{"content": "done"}]), tools=None,
                        system_prompt="PROMPT FROM FILE",
                        task_status_prompt="files: $files_written", max_steps=2,
                        checkpointer=InMemorySaver())
    graph.invoke({"messages": [HumanMessage("hi")], "steps": 0},
                 {"configurable": {"thread_id": "t"}})
    assert seen[0][0].type == "system"
    assert seen[0][0].content == "PROMPT FROM FILE\n\nfiles: none"
