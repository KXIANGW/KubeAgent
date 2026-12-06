"""Agent task runner: drives the LangGraph workflow for one task of one Actor."""

from __future__ import annotations

import io
import tarfile
from pathlib import Path
from typing import Any, Protocol

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.checkpoint.memory import InMemorySaver

from kubeagent.agent.graph import build_graph, final_text
from kubeagent.agent.tools import SandboxTools, ToolResult
from kubeagent.checkpoint.archive import CanonicalArchive, canonicalize_archive
from kubeagent.runtime.runner import SandboxLost, StaleAssignment, TaskContext, TaskOutcome

RESTORE_ARGV = ["tar", "-xzf", "-", "-C", "/workspace", "--no-same-owner",
                "--no-same-permissions"]
EMPTY_CHECK = ["python3", "-c", "import os,sys; sys.exit(1 if os.listdir('/workspace') else 0)"]


class WorkflowRecovery(Protocol):
    """Paired recovery points (P4a, implemented by CheckpointManager)."""

    saver: Any  # LangGraph checkpointer holding the exact checkpoints

    def graph_config(self, ctx: TaskContext) -> tuple[dict[str, Any], dict[str, Any] | None]:
        """Committed graph config (thread + exact checkpoint ID) and its recovery point."""

    def commit(self, ctx: TaskContext, tools: SandboxTools, checkpoint_config: dict[str, Any],
               step_id: int, phase: str) -> int: ...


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


def _last_test_status(messages: list[Any]) -> str | None:
    """Status of the last run_tests call of the current task (from durable messages)."""
    last_human = max((i for i, m in enumerate(messages) if m.type == "human"), default=-1)
    names: dict[str, str] = {}
    status = None
    for message in messages[last_human + 1:]:
        if isinstance(message, AIMessage):
            names.update({c["id"]: c["name"] for c in message.tool_calls})
        elif isinstance(message, ToolMessage) and names.get(message.tool_call_id) == "run_tests":
            artifact = message.artifact if isinstance(message.artifact, dict) else {}
            status = artifact.get("status")
    return status


def _stream_last(graph: Any, graph_input: Any, config: dict[str, Any]) -> dict[str, Any]:
    """Run until the next interrupt/end; return the exact checkpoint this run produced."""
    last = None
    for event in graph.stream(graph_input, config, stream_mode="checkpoints",
                              durability="sync"):
        last = event
    if last is None:
        raise RuntimeError("graph produced no checkpoint")
    return last


class AgentRunner:
    def __init__(self, model_factory: Any, *, recovery: WorkflowRecovery | None = None,
                 secrets: list[str] | None = None) -> None:
        self.model_factory = model_factory  # (TaskContext) -> BaseChatModel
        self.recovery = recovery
        self.secrets = secrets or []

    def run(self, ctx: TaskContext) -> TaskOutcome:
        system_prompt = ctx.settings.agent_system_prompt()  # re-read per task
        model: BaseChatModel = self.model_factory(ctx)
        tools = SandboxTools(ctx, secrets=self.secrets)
        dirty = {"value": False}  # a tool ran since the last committed recovery point

        def on_tool(_result: ToolResult) -> None:
            dirty["value"] = True

        if self.recovery:
            checkpointer = self.recovery.saver
            config, rp = self.recovery.graph_config(ctx)
        else:
            checkpointer = InMemorySaver()
            config = {"configurable": {"thread_id": f"{ctx.actor_id}:{ctx.task_id}"}}
            rp = None
        graph = build_graph(model, tools, system_prompt=system_prompt,
                            max_steps=ctx.settings.agent_max_steps,
                            checkpointer=checkpointer, on_tool_result=on_tool)
        try:
            return self._drive(ctx, graph, tools, config, rp, dirty)
        except (SandboxLost, StaleAssignment):
            raise
        except Exception as exc:
            if dirty["value"]:
                # The workspace may have changed after the last committed point: discard
                # this sandbox and recover the paired workflow/workspace state.
                raise SandboxLost(f"error with uncommitted changes: "
                                  f"{type(exc).__name__}: {exc}") from exc
            raise

    def _drive(self, ctx: TaskContext, graph: Any, tools: SandboxTools,
               config: dict[str, Any], rp: dict[str, Any] | None,
               dirty: dict[str, bool]) -> TaskOutcome:
        same_task = bool(rp and ctx.task_id and rp["task_id"] == ctx.task_id)
        run_cfg = {**config, "recursion_limit": 10}
        if same_task and rp["phase"] == "task_done":
            # Completed and committed before the controller recorded it: do not re-run.
            values = dict(graph.get_state(config).values)
            ctx.emit("WORKFLOW_RESUMED", {"rp_id": rp["rp_id"], "phase": "task_done",
                                          "checkpoint_id": rp["graph_checkpoint_id"]})
            return self._outcome(values)
        if same_task:
            ctx.emit("WORKFLOW_RESUMED", {"rp_id": rp["rp_id"], "phase": rp["phase"],
                                          "step": rp["step_id"],
                                          "checkpoint_id": rp["graph_checkpoint_id"]})
            last = _stream_last(graph, None, run_cfg)
        else:
            last = _stream_last(graph, {"messages": [HumanMessage(content=ctx.prompt)],
                                        "steps": 0}, run_cfg)
        while last["next"]:
            ctx.ensure_current()
            if self.recovery:
                self.recovery.commit(ctx, tools, last["config"], last["values"]["steps"],
                                     "tool_done")
            dirty["value"] = False
            next_cfg = {"configurable": dict(last["config"]["configurable"]),
                        "recursion_limit": 10}
            last = _stream_last(graph, None, next_cfg)
        values = dict(last["values"])
        if self.recovery:
            self.recovery.commit(ctx, tools, last["config"], values.get("steps", 0),
                                 "task_done")
        dirty["value"] = False
        return self._outcome(values)

    @staticmethod
    def _outcome(values: dict[str, Any]) -> TaskOutcome:
        messages = values["messages"]
        reply = final_text(messages)
        exhausted = reply.startswith("Stopped: step budget")
        return TaskOutcome(
            success=not exhausted,
            result={"reply": reply, "llm_steps": values.get("steps", 0),
                    "last_test_status": _last_test_status(messages)},
            error="step budget exhausted" if exhausted else None,
        )
