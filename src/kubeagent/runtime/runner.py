"""Task runner interface between the runtime controller and the (agent) workload."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

from kubeagent.config import Settings
from kubeagent.runtime.kube_exec import ExecResult, kubectl_exec


class SandboxLost(Exception):  # noqa: N818
    """The assigned sandbox is gone or in an unknown state; the task must be recovered."""


class StaleAssignment(Exception):  # noqa: N818
    """This worker's lease epoch was revoked (fenced); stop and discard results."""


@dataclass(frozen=True)
class TaskContext:
    settings: Settings
    actor_id: str
    task_id: str
    prompt: str
    epoch: int
    pod_name: str
    pod_uid: str
    node_name: str | None
    is_current: Callable[[], bool]
    emit: Callable[[str, dict[str, Any]], None] = field(default=lambda _t, _p: None)
    kind: str = "agent"  # agent | files (workspace edit/upload from the UI)
    payload: dict[str, Any] | None = None

    def ensure_current(self) -> None:
        if not self.is_current():
            raise StaleAssignment(f"{self.actor_id} epoch {self.epoch} revoked")

    def exec(self, command: list[str], *, stdin: bytes | None = None,
             timeout: float | None = None, max_stdout: int | None = None,
             **kw: Any) -> ExecResult:
        """Run a fixed argv in *this actor's own* sandbox after a fencing check."""
        self.ensure_current()
        limit = max_stdout or self.settings.tool_output_limit_bytes
        return kubectl_exec(
            context=self.settings.kubectl_context(),
            namespace=self.settings.sandbox_namespace,
            pod=self.pod_name,
            command=command,
            stdin=stdin,
            timeout=timeout or self.settings.tool_timeout_seconds,
            max_stdout=limit,
            max_stderr=self.settings.tool_output_limit_bytes,
            **kw,
        )


@dataclass(frozen=True)
class TaskOutcome:
    success: bool
    result: dict[str, Any] = field(default_factory=dict)
    error: str | None = None


class TaskRunner(Protocol):
    def run(self, ctx: TaskContext) -> TaskOutcome: ...


class WorkspaceLifecycle(Protocol):
    """Hooks implemented by the checkpoint manager (P4); no-ops before that."""

    def restore(self, ctx: TaskContext) -> None:
        """Populate a fresh sandbox from the actor's committed recovery point."""
        ...

    def before_suspend(self, ctx: TaskContext) -> None:
        """Ensure the latest complete recovery point is committed (raise if not)."""
        ...


class NoopLifecycle:
    def restore(self, ctx: TaskContext) -> None:
        return None

    def before_suspend(self, ctx: TaskContext) -> None:
        return None


_SLEEP = re.compile(r"sleep=(\d+(?:\.\d+)?)")


class FixtureRunner:
    """Deterministic, LLM-free workload: runs a fixed Python program in the sandbox.

    ``sleep=N`` in the prompt makes the sandbox program sleep N seconds (bounded by the
    tool timeout); the result records the sandbox hostname, which equals the Pod name.
    """

    def run(self, ctx: TaskContext) -> TaskOutcome:
        match = _SLEEP.search(ctx.prompt)
        seconds = min(float(match.group(1)), ctx.settings.tool_timeout_seconds - 1) if match else 0
        code = (
            "import socket,time,sys\n"
            f"time.sleep({seconds})\n"
            "print(socket.gethostname())\n"
        )
        res = ctx.exec(["python3", "-c", code], timeout=seconds + 30)
        if res.timed_out or res.transport_error:
            raise SandboxLost(res.transport_error or "fixture exec timed out")
        ok = res.exit_code == 0
        return TaskOutcome(
            success=ok,
            result={"hostname": res.stdout.decode().strip(), "exit_code": res.exit_code,
                    "slept": seconds},
            error=None if ok else res.stderr.decode(errors="replace"),
        )
