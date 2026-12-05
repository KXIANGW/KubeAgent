from __future__ import annotations

import threading
import time
from collections.abc import Callable
from typing import Any

from kubeagent.runtime.runner import TaskContext, TaskOutcome


def wait_for(predicate: Callable[[], Any], timeout: float = 10.0, interval: float = 0.05):
    deadline = time.monotonic() + timeout
    while True:
        value = predicate()
        if value:
            return value
        if time.monotonic() > deadline:
            raise AssertionError("condition not met within timeout")
        time.sleep(interval)


class GatedRunner:
    """Blocks each task until released; records contexts."""

    def __init__(self) -> None:
        self.contexts: list[TaskContext] = []
        self.gates: dict[str, threading.Event] = {}
        self.on_run: Callable[[TaskContext], None] | None = None
        self.lock = threading.Lock()
        self.outcomes: dict[str, TaskOutcome] = {}

    def gate(self, actor_id: str) -> threading.Event:
        with self.lock:
            return self.gates.setdefault(actor_id, threading.Event())

    def release(self, actor_id: str) -> None:
        self.gate(actor_id).set()

    def run(self, ctx: TaskContext) -> TaskOutcome:
        with self.lock:
            self.contexts.append(ctx)
        if self.on_run:
            self.on_run(ctx)
        gate = self.gate(ctx.actor_id)
        if not gate.wait(30):
            raise RuntimeError("gate never released")
        gate.clear()
        return self.outcomes.get(ctx.actor_id, TaskOutcome(True, {"pod": ctx.pod_name}))

    def running(self) -> set[str]:
        with self.lock:
            return {c.actor_id for c in self.contexts}
