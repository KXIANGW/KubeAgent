"""LangGraph serial coding-agent workflow.

agent (LLM) --tool call?--> tools (exactly one tool executed) --> agent ... --> END

The graph is compiled with ``interrupt_after=["tools"]`` so every executed tool is a
step boundary at which the runner can commit a paired workflow/workspace recovery
point (P4a) before the next LLM step starts.

The system prompt is not part of the code: it is read from ``agent.system_prompt_file``
(default ``config/prompts/system.md``) when each task starts. Every LLM call appends a
record of what the *current* task actually did (``agent.task_status_prompt_file``), built
from the durable tool results, so the model does not mistake earlier tasks' changes in the
conversation history for its own.
"""

from __future__ import annotations

import shlex
from string import Template
from typing import Annotated, Any, TypedDict

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, AnyMessage, SystemMessage, ToolMessage
from langchain_core.tools import StructuredTool
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages

from kubeagent.agent.tools import SandboxTools

FILE_COMMANDS = frozenset({"rm", "mv", "cp", "mkdir"})


def task_activity(messages: list[AnyMessage]) -> dict[str, Any]:
    """What the current task (since the latest human message) actually executed.

    Derived only from tool results, never from model text: files written by write_file,
    successful file commands, python3 runs (which may also change files), calls refused by
    the policy (not executed) and the status of the last run_tests call.
    """
    last_human = max((i for i, m in enumerate(messages) if m.type == "human"), default=-1)
    calls: dict[str, dict[str, Any]] = {}
    tools = 0
    written: list[str] = []
    commands: list[str] = []
    denied: list[str] = []
    last_test = None
    for message in messages[last_human + 1:]:
        if isinstance(message, AIMessage):
            calls.update({c["id"]: c for c in message.tool_calls})
            continue
        if not isinstance(message, ToolMessage):
            continue
        call = calls.get(message.tool_call_id)
        artifact = message.artifact if isinstance(message.artifact, dict) else {}
        if call is None:
            continue
        name, args = call["name"], call.get("args") or {}
        if artifact.get("status") == "POLICY_DENIED":
            denied.append(call_summary(name, args))
        if not artifact.get("executed"):
            continue
        tools += 1
        ok = artifact.get("status") == "SUCCESS"
        if name == "write_file" and ok and args.get("path") not in written:
            written.append(str(args.get("path")))
        elif name == "run_command" and isinstance(args.get("argv"), list) and args["argv"]:
            argv = [str(a) for a in args["argv"]]
            if (argv[0] in FILE_COMMANDS and ok) or (
                    argv[0] == "python3" and argv[1:3] != ["-m", "pytest"]):
                commands.append(shlex.join(argv))
        elif name == "run_tests":
            last_test = artifact.get("status")
    return {"tools_executed": tools, "files_written": written, "file_commands": commands,
            "denied_calls": denied, "last_test_status": last_test}


def call_summary(name: str, args: dict[str, Any]) -> str:
    if name == "run_command" and isinstance(args.get("argv"), list):
        return shlex.join(str(a) for a in args["argv"])
    if args.get("path"):
        return f"{name} {args['path']}"
    return name


TEST_STATUS_TEXT = {"SUCCESS": "passed", "EXECUTION_ERROR": "failed", "TIMEOUT": "timed out"}


def test_status_text(status: str | None) -> str:
    if status is None:
        return "not run"
    return TEST_STATUS_TEXT.get(status, status)


def render_task_status(template: str, activity: dict[str, Any]) -> str:
    def listing(items: list[str]) -> str:
        return ", ".join(items) if items else "none"

    return Template(template).safe_substitute(
        tools=activity["tools_executed"],
        files_written=listing(activity["files_written"]),
        file_commands=listing(activity["file_commands"]),
        denied=listing(activity.get("denied_calls") or []),
        last_test=test_status_text(activity["last_test_status"]))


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


def build_graph(model: BaseChatModel, tools: SandboxTools, *, system_prompt: str,
                task_status_prompt: str = "", max_steps: int, checkpointer: Any,
                on_tool_result: Any = None):
    bound = model.bind_tools(TOOL_SCHEMAS)

    def agent_node(state: AgentState) -> dict[str, Any]:
        steps = state.get("steps", 0)
        if steps >= max_steps:
            return {"messages": [AIMessage(content=f"Stopped: step budget of {max_steps} "
                                           "LLM steps exhausted.")], "steps": steps}
        system = system_prompt
        if task_status_prompt:
            record = render_task_status(task_status_prompt, task_activity(state["messages"]))
            system = f"{system_prompt}\n\n{record}"
        response = bound.invoke([SystemMessage(content=system), *state["messages"]])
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
