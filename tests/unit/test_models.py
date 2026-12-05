from langchain_core.messages import HumanMessage

from kubeagent.agent.graph import TOOL_SCHEMAS
from kubeagent.agent.models import ScriptedChatModel, demo_bugfix_trace, make_chat_model
from kubeagent.config import load_settings


def test_scripted_model_is_resumable_from_conversation():
    model = ScriptedChatModel(turns=demo_bugfix_trace())
    first = model.invoke([HumanMessage(content="fix")])
    assert first.tool_calls[0]["name"] == "list_files"
    # Turn selection depends only on the conversation, not on hidden model state.
    again = model.invoke([HumanMessage(content="fix")])
    assert again.tool_calls[0]["id"] == first.tool_calls[0]["id"]


def test_anthropic_adapter_constructs_without_network():
    settings = load_settings(llm_provider="anthropic", llm_api_key="sk-test-not-real")
    model = make_chat_model(settings)
    assert model.model == "claude-opus-5-5"
    assert model.bind_tools(TOOL_SCHEMAS) is not None
