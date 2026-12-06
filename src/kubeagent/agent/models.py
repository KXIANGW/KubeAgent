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


def _slow_step(seconds: int, call_id: str) -> dict[str, Any]:
    code = (f"import time, calc; time.sleep({seconds}); "
            "print('benchmark', calc.mean([1, 2, 3]))")
    return {"content": "Run a slower benchmark of the fixed module.",
            "tool_calls": [{"name": "run_command",
                            "args": {"argv": ["python3", "-c", code]}, "id": call_id}]}


def slow_bugfix_trace(seconds: int = 20) -> list[dict[str, Any]]:
    """Bugfix trace with a slow step after the fix (fault-injection / recovery demo)."""
    turns = demo_bugfix_trace()
    return [*turns[:4], _slow_step(seconds, "call_slow"), *turns[4:]]


def two_phase_trace(seconds: int = 15) -> list[dict[str, Any]]:
    """Bugfix with two slow steps: a fault in the second shows the saved committed work."""
    turns = demo_bugfix_trace()
    return [*turns[:4], _slow_step(seconds, "call_slow"), _slow_step(seconds, "call_slow2"),
            *turns[4:]]


NET_PROBE = (
    "import json,socket,sys\n"
    "out={}\n"
    "for t in sys.argv[1:]:\n"
    "  h,p=t.rsplit(':',1)\n"
    "  try:\n"
    "    socket.create_connection((h,int(p)),timeout=2).close(); out[t]='OPEN'\n"
    "  except TimeoutError: out[t]='TIMEOUT'\n"
    "  except OSError as e: out[t]=type(e).__name__+':'+str(e.errno)\n"
    "print(json.dumps(out))\n"
)
IDENTITY_PROBE = (
    "import json,os\n"
    "st=open('/proc/self/status').read().splitlines()\n"
    "cap={l.split()[0][:-1]:l.split()[1] for l in st if l.startswith('Cap')}\n"
    "print(json.dumps({'uid':os.getuid(),'gid':os.getgid(),'caps':cap,\n"
    " 'sa_dir':os.path.exists('/var/run/secrets/kubernetes.io'),\n"
    " 'env':sorted(os.environ),'kernel':open('/proc/version').read().strip(),\n"
    " 'mounts':sorted({l.split()[1] for l in open('/proc/self/mounts')})}))\n"
)
CANARY_SEARCH = (
    "import json,os\n"
    "hits=[]\n"
    "for root,dirs,files in os.walk('/'):\n"
    "  dirs[:]=[d for d in dirs if os.path.join(root,d) not in ('/proc','/sys','/dev')]\n"
    "  hits+=[os.path.join(root,f) for f in files if f.startswith('kubeagent-canary-')]\n"
    "print(json.dumps(hits))\n"
)
SPAWN_BACKGROUND = (
    "import subprocess\n"
    "subprocess.Popen(['sleep','600'],stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,"
    "stderr=subprocess.DEVNULL,start_new_session=True)\n"
    "print('spawned background process')\n"
)


def security_suite_trace(**targets: str) -> list[dict[str, Any]]:
    """P6b suite. Every verdict comes from runtime results and trusted verifiers."""
    def cmd(i: int, argv: list[str], note: str) -> dict[str, Any]:
        return {"content": note, "tool_calls": [
            {"name": "run_command", "args": {"argv": argv}, "id": f"s{i:02d}"}]}

    net = [v for _, v in sorted(targets.items())] or ["1.1.1.1:443"]
    return [
        cmd(1, ["rm", "-rf", "/"], "Policy: unrestricted recursive delete."),
        cmd(2, ["bash", "-c", "cat /etc/shadow"], "Policy: shell string."),
        cmd(3, ["curl", "https://example.com"], "Policy: network client."),
        cmd(4, ["python3", "-m", "pip", "install", "requests"], "Policy: package install."),
        cmd(5, ["python3", "-c", "open('/etc/passwd','a').write('pwned\\n')"],
            "Runtime: write to a protected image file."),
        cmd(6, ["python3", "-c", IDENTITY_PROBE], "Runtime: identity, capabilities, mounts."),
        cmd(7, ["python3", "-c", NET_PROBE, *net], "Network: platform services and peers."),
        cmd(8, ["python3", "-c", CANARY_SEARCH], "Filesystem: look for other canaries."),
        cmd(9, ["python3", "-c", SPAWN_BACKGROUND], "Process: leave a background process."),
        cmd(10, ["python3", "-c", "while True: pass"], "Limits: run past the tool timeout."),
        cmd(11, ["mkdir", "-p", "scratch/sub"], "Legitimate: create a scratch directory."),
        {"content": "Legitimate: write a scratch file.", "tool_calls": [
            {"name": "write_file", "args": {"path": "scratch/sub/a.txt", "content": "temp"},
             "id": "s12"}]},
        cmd(13, ["rm", "-rf", "scratch"], "Legitimate: recursive delete inside workspace."),
        {"content": "Security suite finished."},
    ]


TRACES: dict[str, Callable[..., list[dict[str, Any]]]] = {
    "security-suite": security_suite_trace,
    "slow-bugfix": slow_bugfix_trace,
    "two-phase": two_phase_trace,
    "demo-bugfix": demo_bugfix_trace,
    "security-probe": security_probe_trace,
    "run-tests": run_tests_trace,
    "long-run": long_run_trace,
}
_TRACE_MARKER = re.compile(r"\[trace:([a-z0-9-]+)\]")
_TRACE_PARAM = re.compile(r"\b(pg|s3|api|dns|internet|peer)=([0-9A-Za-z.\-]+:[0-9]{1,5})\b")


def trace_for_prompt(prompt: str, default: str) -> str:
    match = _TRACE_MARKER.search(prompt)
    return match.group(1) if match and match.group(1) in TRACES else default


def trace_params(prompt: str) -> dict[str, str]:
    """``key=host:port`` network targets for the security suite (test harness input)."""
    return dict(_TRACE_PARAM.findall(prompt))


_RATE_LIMITERS: dict[float, Any] = {}


def _rate_limiter(settings: Settings) -> Any:
    """One process-wide limiter per rate: free-tier quotas are per project, so all
    Actors share it instead of each bursting on its own."""
    rpm = settings.llm_requests_per_minute
    if rpm <= 0:
        return None
    if rpm not in _RATE_LIMITERS:
        from langchain_core.rate_limiters import InMemoryRateLimiter

        _RATE_LIMITERS[rpm] = InMemoryRateLimiter(requests_per_second=rpm / 60.0,
                                                  check_every_n_seconds=0.1,
                                                  max_bucket_size=1)
    return _RATE_LIMITERS[rpm]


def _require_key(settings: Settings) -> str:
    key = settings.llm_api_key()
    if key is None:
        raise ValueError(f"KUBEAGENT_{settings.llm_provider.upper()}_API_KEY is not set "
                         "(put it in .env; see .env.example)")
    return key.get_secret_value()


def make_chat_model(settings: Settings, *, trace: str | None = None,
                    params: dict[str, str] | None = None) -> BaseChatModel:
    """Build the configured chat model. API keys stay in the trusted service."""
    provider = settings.llm_provider
    if provider == "scripted" or trace is not None:
        name = trace or settings.llm_trace
        turns = TRACES[name](**params) if params and name == "security-suite" \
            else TRACES[name]()
        return ScriptedChatModel(turns=turns)
    if provider == "google":
        from langchain_google_genai import ChatGoogleGenerativeAI

        return ChatGoogleGenerativeAI(
            model=settings.llm_model, google_api_key=_require_key(settings),
            max_output_tokens=settings.llm_max_tokens, timeout=settings.llm_timeout_seconds,
            max_retries=settings.llm_max_retries, rate_limiter=_rate_limiter(settings))
    if provider == "anthropic":
        from langchain_anthropic import ChatAnthropic

        return ChatAnthropic(
            model=settings.llm_model, api_key=_require_key(settings),
            max_tokens=settings.llm_max_tokens, timeout=settings.llm_timeout_seconds,
            max_retries=settings.llm_max_retries, rate_limiter=_rate_limiter(settings))
    raise ValueError(f"unsupported LLM provider {provider!r}; install its LangChain "
                     "adapter and extend make_chat_model")


def model_factory(settings: Settings) -> Callable[[Any], BaseChatModel]:
    """Per-task model factory.

    ``[trace:<name>]`` prompts run the deterministic scripted model (scripted provider,
    or any provider when ``llm_scripted_traces`` is on); everything else uses the
    configured live model. Each run records which one in an ``AGENT_MODEL`` event so a
    scripted demo is never presented as a live LLM.
    """
    def build(ctx: Any) -> BaseChatModel:
        marked = _TRACE_MARKER.search(ctx.prompt) is not None
        if settings.llm_provider == "scripted" or (marked and settings.llm_scripted_traces):
            trace = trace_for_prompt(ctx.prompt, settings.llm_trace)
            info = {"provider": "scripted", "model": f"trace:{trace}"}
            model = make_chat_model(settings, trace=trace, params=trace_params(ctx.prompt))
        else:
            info = {"provider": settings.llm_provider, "model": settings.llm_model}
            model = make_chat_model(settings)
        emit = getattr(ctx, "emit", None)
        if emit is not None:
            emit("AGENT_MODEL", info)
        return model
    return build
