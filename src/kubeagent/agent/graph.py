"""LangGraph serial coding-agent workflow.

agent (LLM) --tool call?--> tools (exactly one tool executed) --> agent ... --> END

The graph is compiled with ``interrupt_after=["tools"]`` so every executed tool is a
step boundary at which the runner can commit a paired workflow/workspace recovery
point (P4a) before the next LLM step starts.
"""

from __future__ import annotations

from typing import Annotated, Any, TypedDict

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, AnyMessage, SystemMessage, ToolMessage
from langchain_core.tools import StructuredTool
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages

from kubeagent.agent.tools import SandboxTools

SYSTEM_PROMPT = """You are a careful Python coding agent. The user's project is in /workspace \
inside an isolated sandbox without network access or package installation. Use the tools to \
inspect files, edit them and run the tests. Call exactly one tool per step. run_command \
takes an argv list (no shell syntax, pipes or redirection) and only allowlisted programs \
(python3, pytest, read-only git, ls/cat/grep/find, mkdir/cp/mv/rm inside the workspace). \
Before your final reply, run the tests in this task (earlier results in the conversation may \
be stale). Then reply with a short summary of what you changed and the test result. \
Report only what tool results in this task show: claim a code change only if you made it with \
write_file in this task, and if the tests already pass and you changed nothing, say exactly \
that."""


class AgentState(TypedDict):
    messages: Annotated[list[AnyMessage], add_messages]
    steps: int


def _tool_schemas() -> list[StructuredTool]:
    def list_files(path: str = ".") -> str:
        """List files under a workspace directory (relative path)."""
        return ""

    def read_file(path: str) -> str:
        """Read a text file from the workspace (relative path)."""
        return ""

    def write_file(path: str, content: str) -> str:
        """Create or overwrite a workspace file with the full new content."""
        return ""

    def run_command(argv: list[str]) -> str:
        """Run one allowlisted program with an argv list, e.g. ["python3", "main.py"]."""
        return ""

    def run_tests(path: str | None = None) -> str:
        """Run pytest in the workspace, optionally for a single test path."""
        return ""

    return [StructuredTool.from_function(f) for f in
            (list_files, read_file, write_file, run_command, run_tests)]


TOOL_SCHEMAS = _tool_schemas()


def build_graph(model: BaseChatModel, tools: SandboxTools, *, max_steps: int,
                checkpointer: Any, on_tool_result: Any = None):
    bound = model.bind_tools(TOOL_SCHEMAS)

    def agent_node(state: AgentState) -> dict[str, Any]:
        steps = state.get("steps", 0)
        if steps >= max_steps:
            return {"messages": [AIMessage(content=f"Stopped: step budget of {max_steps} "
                                           "LLM steps exhausted.")], "steps": steps}
        response = bound.invoke([SystemMessage(content=SYSTEM_PROMPT), *state["messages"]])
        return {"messages": [response], "steps": steps + 1}

    def tools_node(state: AgentState) -> dict[str, Any]:
        last = state["messages"][-1]
        assert isinstance(last, AIMessage)  # noqa: S101 - guaranteed by the router
        out: list[ToolMessage] = []
        for index, call in enumerate(last.tool_calls):
            if index > 0:  # serialise: never run several tools in one step
                out.append(ToolMessage(
                    content="Not executed: only one tool call per step is allowed.",
                    tool_call_id=call["id"], status="error"))
                continue
            result = tools.call(call["name"], dict(call["args"]), call["id"])
            if on_tool_result:
                on_tool_result(result)
            out.append(ToolMessage(
                content=result.output[:16000], tool_call_id=call["id"],
                status="success" if result.status == "SUCCESS" else "error",
                artifact={"status": result.status, "executed": result.executed,
                          "exit_code": result.exit_code}))
        return {"messages": out}

    def route(state: AgentState) -> str:
        last = state["messages"][-1]
        return "tools" if isinstance(last, AIMessage) and last.tool_calls else END

    builder = StateGraph(AgentState)
    builder.add_node("agent", agent_node)
    builder.add_node("tools", tools_node)
    builder.add_edge(START, "agent")
    builder.add_conditional_edges("agent", route, {"tools": "tools", END: END})
    builder.add_edge("tools", "agent")
    return builder.compile(checkpointer=checkpointer, interrupt_after=["tools"])


def final_text(messages: list[AnyMessage]) -> str:
    for message in reversed(messages):
        if isinstance(message, AIMessage) and not message.tool_calls:
            content = message.content
            if isinstance(content, list):
                return "".join(b.get("text", "") for b in content if isinstance(b, dict))
            return str(content)
    return ""
