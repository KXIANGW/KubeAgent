"""Tool layer with a fake context: policy denials never reach the sandbox."""

from kubeagent.agent.tools import SandboxTools, redact
from kubeagent.config import load_settings
from kubeagent.runtime.kube_exec import ExecResult


class FakeCtx:
    def __init__(self, results=None):
        self.settings = load_settings()
        self.execs = []
        self.events = []
        self.results = list(results or [])

    def exec(self, argv, **kw):
        self.execs.append(argv)
        if self.results:
            return self.results.pop(0)
        return ExecResult(0, b"ok", b"", False, False, False, False, 0.01)

    def emit(self, event_type, payload):
        self.events.append((event_type, payload))

    def ensure_current(self):
        if getattr(self, "fenced", False):
            from kubeagent.runtime.runner import StaleAssignment

            raise StaleAssignment("fenced")


def tools(ctx):
    return SandboxTools(ctx)  # type: ignore[arg-type]


def test_policy_denied_is_not_executed():
    ctx = FakeCtx()
    result = tools(ctx).call("run_command", {"argv": ["rm", "-rf", "/"]}, "c1")
    assert result.status == "POLICY_DENIED"
    assert result.executed is False and result.exit_code is None
    assert ctx.execs == []  # nothing reached the sandbox
    event_type, payload = ctx.events[-1]
    assert event_type == "TOOL_CALL" and payload["executed"] is False


def test_path_escape_denied_before_exec():
    ctx = FakeCtx()
    for name, args in [("read_file", {"path": "/etc/passwd"}),
                       ("write_file", {"path": "../x", "content": "y"}),
                       ("list_files", {"path": "/"}),
                       ("unknown_tool", {}),
                       ("read_file", {"wrong": "arg"})]:
        assert tools(ctx).call(name, args, "c").status == "POLICY_DENIED"
    assert ctx.execs == []


def test_execution_error_is_reported_with_exit_code():
    ctx = FakeCtx([ExecResult(1, b"", b"Traceback", False, False, False, False, 0.2)])
    result = tools(ctx).call("run_command", {"argv": ["python3", "main.py"]}, "c")
    assert result.status == "EXECUTION_ERROR" and result.executed and result.exit_code == 1
    assert ctx.execs == [["python3", "main.py"]]  # argv passed through, no shell


def test_timeout_reaps_processes():
    ctx = FakeCtx([ExecResult(None, b"", b"", False, False, True, False, 60.0),
                   ExecResult(0, b"2", b"", False, False, False, False, 0.1)])
    result = tools(ctx).call("run_tests", {}, "c")
    assert result.status == "TIMEOUT" and result.extra["reaped_processes"] == 2
    assert ctx.execs[1][0:3] == ["python3", "-I", "-c"]  # reaper ran


def test_timeout_without_confirmed_cleanup_loses_sandbox():
    import pytest

    from kubeagent.runtime.runner import SandboxLost

    ctx = FakeCtx([ExecResult(None, b"", b"", False, False, True, False, 60.0),
                   ExecResult(1, b"", b"still running", False, False, False, False, 1.0)])
    with pytest.raises(SandboxLost):
        tools(ctx).call("run_tests", {}, "c")


def test_write_file_content_goes_via_stdin_and_event_omits_body():
    ctx = FakeCtx()
    tools(ctx).call("write_file", {"path": "a.py", "content": "print('x')\n"}, "c")
    assert ctx.execs[0][-2:] == ["a.py", str(1024 * 1024)]
    payload = ctx.events[-1][1]
    assert "content" not in payload["args"] and payload["args"]["bytes"] == 11


def test_redaction():
    assert redact("key=supersecret123", ["supersecret123"]) == "key=[REDACTED]"


def test_result_after_fencing_is_rejected_not_recorded():
    import pytest

    from kubeagent.runtime.runner import StaleAssignment

    ctx = FakeCtx([ExecResult(143, b"", b"", False, False, False, False, 1.0)])
    ctx.fenced = True  # recovery started while the command was running
    with pytest.raises(StaleAssignment):
        tools(ctx).call("run_command", {"argv": ["python3", "main.py"]}, "c")
    assert ctx.events == []
