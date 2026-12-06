import pytest
from langchain_core.messages import HumanMessage

from kubeagent.agent.graph import TOOL_SCHEMAS
from kubeagent.agent.models import (
    ScriptedChatModel,
    demo_bugfix_trace,
    make_chat_model,
    model_factory,
)
from kubeagent.config import load_settings


def test_scripted_model_is_resumable_from_conversation():
    model = ScriptedChatModel(turns=demo_bugfix_trace())
    first = model.invoke([HumanMessage(content="fix")])
    assert first.tool_calls[0]["name"] == "list_files"
    # Turn selection depends only on the conversation, not on hidden model state.
    again = model.invoke([HumanMessage(content="fix")])
    assert again.tool_calls[0]["id"] == first.tool_calls[0]["id"]


def test_anthropic_adapter_constructs_without_network():
    settings = load_settings(llm_provider="anthropic", llm_model="claude-opus-5-5",
                             anthropic_api_key="sk-test-not-real")
    model = make_chat_model(settings)
    assert model.model == "claude-opus-5-5"
    assert model.bind_tools(TOOL_SCHEMAS) is not None


def test_google_adapter_constructs_without_network():
    settings = load_settings(llm_provider="google", llm_model="gemini-3.5-flash-lite",
                             google_api_key="not-a-real-key", llm_requests_per_minute=12)
    model = make_chat_model(settings)
    assert model.model.endswith("gemini-3.5-flash-lite")
    assert model.max_output_tokens == settings.llm_max_tokens
    assert model.rate_limiter is not None  # shared client-side throttle
    assert model.rate_limiter is make_chat_model(settings).rate_limiter
    assert model.bind_tools(TOOL_SCHEMAS) is not None


def test_live_provider_without_key_fails_clearly(monkeypatch):
    monkeypatch.delenv("KUBEAGENT_GOOGLE_API_KEY", raising=False)
    with pytest.raises(ValueError, match="KUBEAGENT_GOOGLE_API_KEY"):
        make_chat_model(load_settings(llm_provider="google"))


class _Ctx:
    def __init__(self, prompt):
        self.prompt = prompt
        self.events = []

    def emit(self, kind, payload):
        self.events.append((kind, payload))


def test_factory_records_which_model_runs():
    live = load_settings(llm_provider="google", google_api_key="not-a-real-key")
    ctx = _Ctx("Fix the failing tests.")
    model = model_factory(live)(ctx)
    assert not isinstance(model, ScriptedChatModel)
    assert ctx.events == [("AGENT_MODEL", {"provider": "google",
                                           "model": "gemini-3.5-flash-lite"})]
    # A trace-marked prompt stays deterministic and is labelled as scripted.
    ctx = _Ctx("[trace:security-suite] probe")
    assert isinstance(model_factory(live)(ctx), ScriptedChatModel)
    assert ctx.events == [("AGENT_MODEL", {"provider": "scripted",
                                           "model": "trace:security-suite"})]
    # ...unless scripted traces are disabled for live runs.
    ctx = _Ctx("[trace:security-suite] probe")
    strict = load_settings(llm_provider="google", google_api_key="x",
                           llm_scripted_traces=False)
    assert not isinstance(model_factory(strict)(ctx), ScriptedChatModel)
