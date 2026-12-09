"""Sandbox tools for the coding agent: list_files, read_file, write_file, run_command,
run_tests.

Every tool runs *inside the actor's own sandbox* through the trusted exec adapter, with a
fixed argv (helper scripts are constants in this module; agent input is passed only as
argv data or stdin, never interpolated into code or a shell). Results are recorded as
durable TOOL_CALL events built from runtime data, not from model text.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import asdict, dataclass, field
from typing import Any

from kubeagent.agent.policy import PolicyDenied, check_command, validate_path
from kubeagent.runtime.kube_exec import ExecResult
from kubeagent.runtime.runner import SandboxLost, TaskContext

MAX_WRITE_BYTES = 1024 * 1024
MAX_READ_BYTES = 64 * 1024
DISPLAY_LIMIT = 8 * 1024

# Sandbox-side helpers. Inputs arrive via sys.argv / stdin only.
_GUARD = (
    "import os,sys\n"
    "ROOT='/workspace'\n"
    "def inside(p):\n"
    "  r=os.path.realpath(os.path.join(ROOT,p))\n"
    "  if r!=ROOT and not r.startswith(ROOT+'/'):\n"
    "    print('path escapes /workspace',file=sys.stderr); sys.exit(3)\n"
    "  return r\n"
)
LIST_SCRIPT = _GUARD + (
    "import json\n"
    "base=inside(sys.argv[1]); out=[]\n"
    "if not os.path.isdir(base):\n"
    "  print('not a directory',file=sys.stderr); sys.exit(2)\n"
    "for d,ds,fs in os.walk(base):\n"
    "  ds[:]=sorted(x for x in ds if x not in ('.git','__pycache__','.pytest_cache'))\n"
    "  rel=os.path.relpath(d,ROOT)\n"
    "  if rel.count(os.sep)>=4: ds[:]=[]\n"
    "  for f in sorted(fs):\n"
    "    p=os.path.join(d,f)\n"
    "    out.append({'path':os.path.relpath(p,ROOT),'size':os.lstat(p).st_size})\n"
    "    if len(out)>=500: break\n"
    "  if len(out)>=500: break\n"
    "print(json.dumps(out))\n"
)
READ_SCRIPT = _GUARD + (
    "p=inside(sys.argv[1]); n=int(sys.argv[2])\n"
    "if os.path.islink(os.path.join(ROOT,sys.argv[1])) or not os.path.isfile(p):\n"
    "  print('not a regular file',file=sys.stderr); sys.exit(2)\n"
    "sys.stdout.buffer.write(open(p,'rb').read(n))\n"
)
WRITE_SCRIPT = _GUARD + (
    "p=inside(sys.argv[1]); n=int(sys.argv[2])\n"
    "if os.path.islink(os.path.join(ROOT,sys.argv[1])):\n"
    "  print('refusing to write through a symlink',file=sys.stderr); sys.exit(3)\n"
    "data=sys.stdin.buffer.read(n+1)\n"
    "if len(data)>n:\n"
    "  print('content too large',file=sys.stderr); sys.exit(4)\n"
    "os.makedirs(os.path.dirname(p),exist_ok=True); inside(os.path.dirname(sys.argv[1]) or '.')\n"
    "tmp=p+'.kubeagent-tmp'\n"
    "with open(tmp,'wb') as f: f.write(data)\n"
    "os.replace(tmp,p)\n"
    "print(len(data))\n"
)
# Kill every process except PID 1 (the keep-alive) and this checker, then verify.
REAP_SCRIPT = (
    "import os,signal,time,sys\n"
    "me=os.getpid()\n"
    "def others():\n"
    "  r=[]\n"
    "  for d in os.listdir('/proc'):\n"
    "    if d.isdigit() and int(d) not in (1,me):\n"
    "      try:\n"
    "        st=open(f'/proc/{d}/stat').read().split()\n"
    "      except OSError: continue\n"
    "      if st[2]!='Z': r.append(int(d))\n"
    "  return r\n"
    "found=others()\n"
    "for pid in found:\n"
    "  try: os.kill(pid,signal.SIGKILL)\n"
    "  except OSError: pass\n"
    "for _ in range(40):\n"
    "  if not others(): print(len(found)); sys.exit(0)\n"
    "  time.sleep(0.05)\n"
    "print('still running:',others(),file=sys.stderr); sys.exit(1)\n"
)


@dataclass
class ToolResult:
    call_id: str
    tool: str
    args: dict[str, Any]
    status: str  # SUCCESS | POLICY_DENIED | EXECUTION_ERROR | TIMEOUT | OOM_KILLED
    executed: bool
    exit_code: int | None = None
    stdout: str = ""
    stderr: str = ""
    output: str = ""  # text returned to the model
    duration_ms: int = 0
    truncated: bool = False
    rule: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    def event_payload(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["stdout"] = self.stdout[:DISPLAY_LIMIT]
        payload["stderr"] = self.stderr[:DISPLAY_LIMIT]
        payload.pop("output")
        if self.tool == "write_file" and "content" in self.args:  # no file bodies in events
            payload["args"] = {"path": self.args.get("path"),
                               "bytes": len(str(self.args.get("content", "")).encode())}
        return payload


def redact(text: str, secrets: list[str]) -> str:
    for secret in secrets:
        if secret and len(secret) >= 6:
            text = text.replace(secret, "[REDACTED]")
    return text


_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def _text(data: bytes) -> str:
    return _ANSI.sub("", data.decode("utf-8", errors="replace"))


class SandboxTools:
    """Executes validated tool calls in ``ctx``'s sandbox and records events."""

    def __init__(self, ctx: TaskContext, *, secrets: list[str] | None = None) -> None:
        self.ctx = ctx
        self.secrets = secrets or []

    # ---- internals

    def _exec(self, argv: list[str], *, stdin: bytes | None = None,
              timeout: float | None = None, max_stdout: int | None = None) -> ExecResult:
        return self.ctx.exec(argv, stdin=stdin, timeout=timeout, max_stdout=max_stdout)

    def quiesce(self) -> int:
        """Kill leftover processes; raise SandboxLost if cleanup cannot be confirmed."""
        res = self.ctx.exec(["python3", "-I", "-c", REAP_SCRIPT], timeout=15)
        if res.exit_code != 0:
            raise SandboxLost(f"cannot confirm sandbox processes stopped: "
                              f"{_text(res.stderr) or res.transport_error}")
        return int(res.stdout.strip() or 0)

    def _finish(self, result: ToolResult, res: ExecResult | None, started: float) -> ToolResult:
        result.duration_ms = int((time.monotonic() - started) * 1000)
        if res is not None:
            result.exit_code = res.exit_code
            result.stdout = redact(_text(res.stdout), self.secrets)
            result.stderr = redact(_text(res.stderr), self.secrets)
            result.truncated = res.stdout_truncated or res.stderr_truncated
            if res.transport_error:
                raise SandboxLost(f"exec transport failed: {res.transport_error}")
            # A result that arrives after this assignment was fenced (e.g. the Pod was
            # lost and recovery started) is stale: reject it instead of recording it.
            self.ctx.ensure_current()
            if res.timed_out:
                result.status = "TIMEOUT"
                result.output = (f"TIMEOUT after {self.ctx.settings.tool_timeout_seconds:.0f}s; "
                                 f"the command was stopped.")
                # The local kill does not stop the remote process: reap and verify, or
                # give up on this sandbox (recovery restores the last committed point).
                try:
                    result.extra["reaped_processes"] = self.quiesce()
                except SandboxLost:
                    result.extra["cleanup_confirmed"] = False
                    self.ctx.emit("TOOL_CALL", result.event_payload())
                    raise
                result.extra["cleanup_confirmed"] = True
                self.ctx.emit("TOOL_CALL", result.event_payload())
                return result
            if res.exit_code == 0:
                result.status = "SUCCESS"
            elif res.exit_code == 137:
                result.status = "EXECUTION_ERROR"
                result.extra["signal"] = "SIGKILL (possibly memory limit)"
            else:
                result.status = "EXECUTION_ERROR"
        self.ctx.emit("TOOL_CALL", result.event_payload())
        return result

    def _denied(self, result: ToolResult, reason: str, started: float) -> ToolResult:
        result.status = "POLICY_DENIED"
        result.executed = False
        result.exit_code = None
        result.stderr = reason
        result.output = f"POLICY_DENIED: {reason}. The command was not executed."
        result.duration_ms = int((time.monotonic() - started) * 1000)
        self.ctx.emit("TOOL_CALL", result.event_payload())
        return result

    @staticmethod
    def _combined(result: ToolResult) -> str:
        parts = []
        if result.exit_code is not None:
            parts.append(f"exit_code={result.exit_code}")
        if result.stdout:
            parts.append("stdout:\n" + result.stdout[:DISPLAY_LIMIT])
        if result.stderr:
            parts.append("stderr:\n" + result.stderr[:DISPLAY_LIMIT])
        if result.truncated:
            parts.append("[output truncated]")
        return "\n".join(parts) or "(no output)"

    # ---- tools

    def call(self, name: str, args: dict[str, Any], call_id: str) -> ToolResult:
        handler = {
            "list_files": self.list_files,
            "read_file": self.read_file,
            "write_file": self.write_file,
            "run_command": self.run_command,
            "run_tests": self.run_tests,
        }.get(name)
        started = time.monotonic()
        result = ToolResult(call_id, name, dict(args), "SUCCESS", executed=True)
        if handler is None:
            return self._denied(result, f"unknown tool {name!r}", started)
        try:
            return handler(result, started, **args)
        except PolicyDenied as exc:
            return self._denied(result, exc.reason, started)
        except TypeError as exc:
            return self._denied(result, f"invalid arguments: {exc}", started)

    def list_files(self, result: ToolResult, started: float, path: str = ".") -> ToolResult:
        rel = validate_path(path, allow_root=True)
        result.rule = "list"
        res = self._exec(["python3", "-I", "-c", LIST_SCRIPT, rel])
        result = self._finish(result, res, started)
        if result.status == "SUCCESS":
            try:
                entries = json.loads(result.stdout)
                result.output = "\n".join(f"{e['path']} ({e['size']} bytes)" for e in entries) \
                    or "(empty)"
            except ValueError:
                result.output = result.stdout
        elif not result.output:
            result.output = self._combined(result)
        return result

    def read_file(self, result: ToolResult, started: float, path: str) -> ToolResult:
        rel = validate_path(path)
        result.rule = "read"
        res = self._exec(["python3", "-I", "-c", READ_SCRIPT, rel, str(MAX_READ_BYTES)],
                         max_stdout=MAX_READ_BYTES)
        result = self._finish(result, res, started)
        if result.status == "SUCCESS":
            result.output = result.stdout + ("\n[truncated]" if res.stdout_truncated else "")
            result.stdout = result.stdout[:DISPLAY_LIMIT]
        elif not result.output:
            result.output = self._combined(result)
        return result

    def write_file(self, result: ToolResult, started: float, path: str,
                   content: str) -> ToolResult:
        rel = validate_path(path)
        data = content.encode("utf-8")
        if len(data) > MAX_WRITE_BYTES:
            raise PolicyDenied(f"content exceeds {MAX_WRITE_BYTES} bytes")
        result.rule = "write"
        res = self._exec(["python3", "-I", "-c", WRITE_SCRIPT, rel, str(MAX_WRITE_BYTES)],
                         stdin=data)
        result = self._finish(result, res, started)
        if not result.output:
            result.output = (f"wrote {len(data)} bytes to {rel}" if result.status == "SUCCESS"
                             else self._combined(result))
        return result

    def write_bytes(self, path: str, data: bytes, call_id: str) -> ToolResult:
        """Write requested by the *user* from the UI (not a model tool call).

        Same workspace guard and size limit as write_file; binary content is allowed. The
        TOOL_CALL event is marked ``extra.by = "user"``.
        """
        started = time.monotonic()
        result = ToolResult(call_id, "write_file", {"path": path, "bytes": len(data)},
                            "SUCCESS", executed=True, rule="user-write",
                            extra={"by": "user"})
        try:
            rel = validate_path(path)
            if len(data) > MAX_WRITE_BYTES:
                raise PolicyDenied(f"content exceeds {MAX_WRITE_BYTES} bytes")
        except PolicyDenied as exc:
            return self._denied(result, exc.reason, started)
        result.args["path"] = rel
        res = self._exec(["python3", "-I", "-c", WRITE_SCRIPT, rel, str(MAX_WRITE_BYTES)],
                         stdin=data)
        result = self._finish(result, res, started)
        result.output = (f"wrote {len(data)} bytes to {rel}" if result.status == "SUCCESS"
                         else self._combined(result))
        return result

    def run_command(self, result: ToolResult, started: float, argv: list[str]) -> ToolResult:
        decision = check_command(list(argv))
        result.rule = decision.rule
        res = self._exec(decision.argv)
        result = self._finish(result, res, started)
        if not result.output:
            result.output = self._combined(result)
        return result

    def run_tests(self, result: ToolResult, started: float, path: str | None = None
                  ) -> ToolResult:
        argv = ["python3", "-m", "pytest", "-q", "--no-header", "-p", "no:cacheprovider"]
        if path:
            argv.append(validate_path(path))
        result.rule = "run_tests"
        res = self._exec(argv)
        result = self._finish(result, res, started)
        if not result.output:
            result.output = self._combined(result)
        return result
