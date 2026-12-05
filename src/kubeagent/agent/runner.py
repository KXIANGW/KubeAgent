"""Agent task runner: drives the LangGraph workflow for one task of one Actor."""

from __future__ import annotations

import io
import tarfile
from pathlib import Path
from typing import Any, Protocol

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import HumanMessage
from langgraph.checkpoint.memory import InMemorySaver

from kubeagent.agent.graph import build_graph, final_text
from kubeagent.agent.tools import SandboxTools, ToolResult
from kubeagent.checkpoint.archive import CanonicalArchive, canonicalize_archive
from kubeagent.runtime.runner import SandboxLost, TaskContext, TaskOutcome

RESTORE_ARGV = ["tar", "-xzf", "-", "-C", "/workspace", "--no-same-owner",
                "--no-same-permissions"]
EMPTY_CHECK = ["python3", "-c", "import os,sys; sys.exit(1 if os.listdir('/workspace') else 0)"]


class WorkflowRecovery(Protocol):
    """Checkpoint hooks (P4a). ``load`` returns committed workflow state or None."""

    def load(self, ctx: TaskContext) -> dict[str, Any] | None: ...

    def commit(self, ctx: TaskContext, tools: SandboxTools, state: dict[str, Any],
               phase: str) -> None: ...


def build_seed_archive(seed_dir: Path) -> CanonicalArchive:
    """Canonical tar.gz of the trusted seed project (skips caches)."""
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w:gz") as tar:
        for path in sorted(seed_dir.rglob("*")):
            rel = path.relative_to(seed_dir)
            if any(part in ("__pycache__", ".pytest_cache") for part in rel.parts):
                continue
            if path.is_file() and not path.is_symlink():
                tar.add(path, arcname=str(rel), recursive=False)
            elif path.is_dir() and not path.is_symlink():
                tar.add(path, arcname=str(rel), recursive=False)
    return canonicalize_archive(raw.getvalue())


def restore_archive(ctx: TaskContext, archive: CanonicalArchive) -> None:
    """Restore a validated canonical archive into a *clean* /workspace."""
    empty = ctx.exec(EMPTY_CHECK, timeout=30)
    if empty.exit_code != 0:
        raise SandboxLost("refusing to restore into a non-empty /workspace")
    res = ctx.exec(RESTORE_ARGV, stdin=archive.data, timeout=120)
    if res.exit_code != 0:
        raise SandboxLost(f"workspace restore failed: {res.stderr[:300]!r} "
                          f"{res.transport_error or ''}")


class SeedLifecycle:
    """P3 lifecycle: every new sandbox starts from the demo seed project."""

    def __init__(self, seed_dir: Path) -> None:
        self.seed = build_seed_archive(seed_dir)

    def restore(self, ctx: TaskContext) -> None:
        restore_archive(ctx, self.seed)
        ctx.emit("WORKSPACE_RESTORED", {"source": "seed", "sha256": self.seed.sha256,
                                        "files": self.seed.file_count})

    def before_suspend(self, ctx: TaskContext) -> None:
        return None


class AgentRunner:
    def __init__(self, model_factory: Any, *, recovery: WorkflowRecovery | None = None,
                 secrets: list[str] | None = None) -> None:
        self.model_factory = model_factory  # (TaskContext) -> BaseChatModel
        self.recovery = recovery
        self.secrets = secrets or []

    def run(self, ctx: TaskContext) -> TaskOutcome:
        model: BaseChatModel = self.model_factory(ctx)
        tools = SandboxTools(ctx, secrets=self.secrets)
        results: list[ToolResult] = []
        graph = build_graph(model, tools, max_steps=ctx.settings.agent_max_steps,
                            checkpointer=InMemorySaver(), on_tool_result=results.append)
        config = {"configurable": {"thread_id": f"{ctx.actor_id}:{ctx.task_id}:{ctx.epoch}"},
                  "recursion_limit": 10}
        committed = self.recovery.load(ctx) if self.recovery else None
        if committed and committed.get("task_id") == ctx.task_id and committed.get(
                "phase") == "tool_done":
            # Resume an interrupted task from its committed boundary (P4a/P5a).
            graph.update_state(config, committed["state"], as_node="tools")
            ctx.emit("WORKFLOW_RESUMED", {"step": committed["state"].get("steps"),
                                          "rp_id": committed.get("rp_id")})
            graph.invoke(None, config)
        else:
            history = committed["state"]["messages"] if committed else []
            graph.invoke({"messages": [*history, HumanMessage(content=ctx.prompt)],
                          "steps": 0}, config)
        while True:
            snapshot = graph.get_state(config)
            if not snapshot.next:
                break
            ctx.ensure_current()
            if self.recovery:
                self.recovery.commit(ctx, tools, dict(snapshot.values), "tool_done")
            graph.invoke(None, config)
        values = dict(graph.get_state(config).values)
        if self.recovery:
            self.recovery.commit(ctx, tools, values, "task_done")
        reply = final_text(values["messages"])
        exhausted = reply.startswith("Stopped: step budget")
        tests = [r for r in results if r.tool == "run_tests"]
        return TaskOutcome(
            success=not exhausted,
            result={"reply": reply, "llm_steps": values.get("steps", 0),
                    "tool_calls": len(results),
                    "last_test_status": tests[-1].status if tests else None},
            error="step budget exhausted" if exhausted else None,
        )
