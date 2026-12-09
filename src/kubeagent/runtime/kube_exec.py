"""Trusted ``kubectl exec`` adapter for sandbox Pods.

Every call uses a fixed argv list (never a shell string), binary stdin/stdout, no TTY,
bounded output and a wall-clock timeout. The sandbox is untrusted: its output is data
only and is size-limited before it reaches memory.

A timeout or kill of the local ``kubectl`` process does NOT prove the remote process
stopped; callers must treat ``timed_out`` results as "sandbox state unknown" and recycle
the Pod before reusing its slot or committing its workspace (PROJECT_SPEC section 10).
"""

from __future__ import annotations

import re
import subprocess
import threading
import time
from collections.abc import Sequence
from dataclasses import dataclass
from typing import BinaryIO

_REMOTE_EXIT = re.compile(rb"command terminated with exit code (\d+)\s*$")
_CHUNK = 64 * 1024


class ExecTransportError(RuntimeError):
    """kubectl could not run the command in the Pod (not a remote non-zero exit)."""


@dataclass(frozen=True)
class ExecResult:
    exit_code: int | None  # remote exit code; None if unknown (timeout / transport error)
    stdout: bytes
    stderr: bytes
    stdout_truncated: bool
    stderr_truncated: bool
    timed_out: bool
    output_limit_exceeded: bool
    duration_seconds: float
    transport_error: str | None = None

    @property
    def completed(self) -> bool:
        """True only if the remote command is known to have exited."""
        return self.exit_code is not None


def build_exec_argv(
    *,
    context: str | None,
    namespace: str,
    pod: str,
    container: str,
    command: Sequence[str],
    stdin: bool,
) -> list[str]:
    if not command or not all(isinstance(part, str) and part for part in command):
        raise ValueError("command must be a non-empty list of non-empty strings")
    # No context in-cluster: kubectl then uses the Pod's ServiceAccount.
    argv = ["kubectl", *(("--context", context) if context else ()), "-n", namespace, "exec"]
    if stdin:
        argv.append("-i")
    argv += [pod, "-c", container, "--", *command]
    return argv


class _BoundedReader(threading.Thread):
    def __init__(self, stream: BinaryIO, limit: int, sink: BinaryIO | None) -> None:
        super().__init__(daemon=True)
        self.stream = stream
        self.limit = limit
        self.sink = sink
        self.buffer = bytearray()
        self.total = 0
        self.exceeded = threading.Event()

    def run(self) -> None:
        try:
            # bufsize=0 gives a raw stream: read(n) returns whatever is available.
            while chunk := self.stream.read(_CHUNK):
                self.total += len(chunk)
                room = self.limit - (self.total - len(chunk))
                if room > 0:
                    part = chunk[:room]
                    if self.sink is not None:
                        self.sink.write(part)
                    else:
                        self.buffer += part
                if self.total > self.limit:
                    self.exceeded.set()
                    # keep draining so the child is not blocked, but discard bytes
        except (OSError, ValueError):
            pass


def _feed_stdin(proc: subprocess.Popen[bytes], data: bytes | BinaryIO) -> None:
    if proc.stdin is None:
        return
    try:
        if isinstance(data, bytes | bytearray | memoryview):
            proc.stdin.write(bytes(data))
        else:
            while chunk := data.read(_CHUNK):
                proc.stdin.write(chunk)
    except (BrokenPipeError, OSError, ValueError):
        pass
    finally:
        try:
            proc.stdin.close()
        except OSError:
            pass


def kubectl_exec(
    *,
    context: str | None,
    namespace: str,
    pod: str,
    command: Sequence[str],
    container: str = "sandbox",
    stdin: bytes | BinaryIO | None = None,
    timeout: float = 60.0,
    max_stdout: int = 64 * 1024,
    max_stderr: int = 64 * 1024,
    stdout_sink: BinaryIO | None = None,
    kill_on_output_limit: bool = False,
) -> ExecResult:
    """Run ``command`` in ``pod`` via kubectl exec with fixed argv and bounded I/O.

    If ``stdout_sink`` is given, stdout bytes (up to ``max_stdout``) are streamed into it
    instead of being kept in memory (used for workspace archives).
    """
    argv = build_exec_argv(
        context=context,
        namespace=namespace,
        pod=pod,
        container=container,
        command=command,
        stdin=stdin is not None,
    )
    start = time.monotonic()
    proc = subprocess.Popen(
        argv,
        stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        bufsize=0,
    )
    if proc.stdout is None or proc.stderr is None:  # pragma: no cover - PIPE always set
        raise ExecTransportError("kubectl pipes unavailable")
    out = _BoundedReader(proc.stdout, max_stdout, stdout_sink)
    # stderr needs extra room for kubectl's own trailer line.
    err = _BoundedReader(proc.stderr, max_stderr + 256, None)
    out.start()
    err.start()
    feeder = None
    if stdin is not None:
        feeder = threading.Thread(target=_feed_stdin, args=(proc, stdin), daemon=True)
        feeder.start()

    timed_out = False
    killed_for_output = False
    deadline = start + timeout
    while True:
        try:
            proc.wait(timeout=0.05)
            break
        except subprocess.TimeoutExpired:
            pass
        if kill_on_output_limit and (out.exceeded.is_set() or err.exceeded.is_set()):
            killed_for_output = True
            proc.kill()
            proc.wait()
            break
        if time.monotonic() >= deadline:
            timed_out = True
            proc.kill()
            proc.wait()
            break
    out.join(timeout=5)
    err.join(timeout=5)
    if feeder is not None:
        feeder.join(timeout=5)
    duration = time.monotonic() - start

    stderr_bytes = bytes(err.buffer)
    exit_code: int | None
    transport_error: str | None = None
    if timed_out or killed_for_output:
        exit_code = None
    elif proc.returncode == 0:
        exit_code = 0
    else:
        match = _REMOTE_EXIT.search(stderr_bytes.rstrip())
        if match:
            exit_code = int(match.group(1))
            stderr_bytes = stderr_bytes[: match.start()].rstrip(b"\n")
        else:
            exit_code = None
            transport_error = stderr_bytes.decode("utf-8", "replace")[-500:] or (
                f"kubectl exited {proc.returncode}"
            )
    return ExecResult(
        exit_code=exit_code,
        stdout=bytes(out.buffer),
        stderr=stderr_bytes[:max_stderr],
        stdout_truncated=out.total > max_stdout,
        stderr_truncated=len(stderr_bytes) > max_stderr,
        timed_out=timed_out,
        output_limit_exceeded=out.exceeded.is_set() or err.exceeded.is_set(),
        duration_seconds=duration,
        transport_error=transport_error,
    )
