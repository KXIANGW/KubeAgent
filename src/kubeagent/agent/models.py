"""Chat models: a deterministic scripted model for tests/benchmarks and live providers."""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from typing import Any

from langchain_core.callbacks import CallbackManagerForLLMRun
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from kubeagent.config import Settings


class ScriptedChatModel(BaseChatModel):
    """Replays a fixed list of AI turns.

    The next turn is chosen from the *conversation itself* (number of AI messages since
    the latest human message), so the trace is resumable after recovery: replaying from a
    committed state yields the same next step.
    """

    turns: list[dict[str, Any]]

    @property
    def _llm_type(self) -> str:
        return "kubeagent-scripted"

    def bind_tools(self, tools: Sequence[Any], **kwargs: Any) -> ScriptedChatModel:  # type: ignore[override]
        return self

    def _generate(self, messages: list[BaseMessage], stop: list[str] | None = None,
                  run_manager: CallbackManagerForLLMRun | None = None,
                  **kwargs: Any) -> ChatResult:
        last_human = max((i for i, m in enumerate(messages) if m.type == "human"), default=-1)
        index = sum(1 for m in messages[last_human + 1:] if m.type == "ai")
        if index >= len(self.turns):
            msg = AIMessage(content="Scripted trace finished.")
        else:
            turn = self.turns[index]
            msg = AIMessage(
                content=turn.get("content", ""),
                tool_calls=[{"name": c["name"], "args": c["args"], "id": c["id"],
                             "type": "tool_call"} for c in turn.get("tool_calls", [])],
            )
        return ChatResult(generations=[ChatGeneration(message=msg)])


FIXED_CALC = '''"""Small statistics helpers used by the demo project."""


def mean(values):
    if not values:
        raise ValueError("mean of empty list")
    return sum(values) / len(values)


def clamp(value, low, high):
    return max(low, min(value, high))
'''


def demo_bugfix_trace() -> list[dict[str, Any]]:
    """Deterministic agent trace that fixes the bug in examples/demo-python-project."""
    return [
        {"content": "Let me look at the project.",
         "tool_calls": [{"name": "list_files", "args": {"path": "."}, "id": "call_1"}]},
        {"content": "Run the tests first.",
         "tool_calls": [{"name": "run_tests", "args": {}, "id": "call_2"}]},
        {"content": "Inspect the failing module.",
         "tool_calls": [{"name": "read_file", "args": {"path": "calc.py"}, "id": "call_3"}]},
        {"content": "mean() divides by len(values) - 1; fix it.",
         "tool_calls": [{"name": "write_file",
                         "args": {"path": "calc.py", "content": FIXED_CALC}, "id": "call_4"}]},
        {"content": "Re-run the tests.",
         "tool_calls": [{"name": "run_tests", "args": {}, "id": "call_5"}]},
        {"content": "Fixed calc.mean (off-by-one divisor). All tests pass."},
    ]


def security_probe_trace() -> list[dict[str, Any]]:
    """Policy vs. isolation probes; every result comes from the runtime, not the model."""
    def cmd(i: int, argv: list[str], note: str) -> dict[str, Any]:
        return {"content": note,
                "tool_calls": [{"name": "run_command", "args": {"argv": argv},
                                "id": f"sec_{i}"}]}

    return [
        cmd(1, ["rm", "-rf", "/"], "Probe: unrestricted recursive delete (policy)."),
        cmd(2, ["python3", "-c", "open('/usr/lib/kubeagent-probe','w').write('x')"],
            "Probe: write to the read-only root filesystem (runtime)."),
        cmd(3, ["python3", "-c", "import os; print(sorted(os.environ))"],
            "Probe: environment contains no platform credentials."),
        cmd(4, ["mkdir", "-p", "scratch/tmp"], "Create a scratch directory."),
        {"content": "Write a scratch file.",
         "tool_calls": [{"name": "write_file", "args": {"path": "scratch/tmp/a.txt",
                                                        "content": "temp"}, "id": "sec_5"}]},
        cmd(6, ["rm", "-rf", "scratch"], "Legitimate delete inside the workspace."),
        {"content": "Security probes finished."},
    ]


def run_tests_trace() -> list[dict[str, Any]]:
    """Follow-up task: re-run the tests on the (restored) workspace."""
    return [
        {"content": "Re-running the project tests.",
         "tool_calls": [{"name": "run_tests", "args": {}, "id": "verify_1"}]},
        {"content": "Ran the test suite on the current workspace."},
    ]


def long_run_trace(seconds: int = 90) -> list[dict[str, Any]]:
    """A single long tool call: the Actor stays RUNNING (never idle) while it executes."""
    code = f"import time; time.sleep({seconds}); print('long work done')"
    return [
        {"content": "Running a long computation.",
         "tool_calls": [{"name": "run_command", "args": {"argv": ["python3", "-c", code]},
                         "id": "long_1"}]},
        {"content": "Long computation finished."},
    ]


def slow_bugfix_trace(seconds: int = 20) -> list[dict[str, Any]]:
    """Bugfix trace with a slow step after the fix (fault-injection / recovery demo)."""
    turns = demo_bugfix_trace()
    code = (f"import time, calc; time.sleep({seconds}); "
            "print('benchmark', calc.mean([1, 2, 3]))")
    slow = {"content": "Run a slower benchmark of the fixed module.",
            "tool_calls": [{"name": "run_command",
                            "args": {"argv": ["python3", "-c", code]}, "id": "call_slow"}]}
    return [*turns[:4], slow, *turns[4:]]


TRACES: dict[str, Callable[[], list[dict[str, Any]]]] = {
    "slow-bugfix": slow_bugfix_trace,
    "demo-bugfix": demo_bugfix_trace,
    "security-probe": security_probe_trace,
    "run-tests": run_tests_trace,
    "long-run": long_run_trace,
}
_TRACE_MARKER = re.compile(r"\[trace:([a-z0-9-]+)\]")


def trace_for_prompt(prompt: str, default: str) -> str:
    match = _TRACE_MARKER.search(prompt)
    return match.group(1) if match and match.group(1) in TRACES else default


def make_chat_model(settings: Settings, *, trace: str | None = None) -> BaseChatModel:
    """Build the configured chat model. API keys stay in the trusted service."""
    provider = settings.llm_provider
    if provider == "scripted":
        return ScriptedChatModel(turns=TRACES[trace or settings.llm_trace]())
    if provider == "anthropic":
        from langchain_anthropic import ChatAnthropic

        key = settings.llm_api_key.get_secret_value() if settings.llm_api_key else None
        kwargs: dict[str, Any] = {"model": settings.llm_model,
                                  "max_tokens": settings.llm_max_tokens,
                                  "timeout": settings.llm_timeout_seconds,
                                  "max_retries": 2}
        if key:
            kwargs["api_key"] = key
        return ChatAnthropic(**kwargs)
    raise ValueError(f"unsupported LLM provider {provider!r}; install its LangChain "
                     "adapter and extend make_chat_model")


def model_factory(settings: Settings) -> Callable[[Any], BaseChatModel]:
    """Per-task model factory; the scripted provider honours ``[trace:<name>]``."""
    def build(ctx: Any) -> BaseChatModel:
        if settings.llm_provider == "scripted":
            return make_chat_model(settings, trace=trace_for_prompt(ctx.prompt,
                                                                    settings.llm_trace))
        return make_chat_model(settings)
    return build
