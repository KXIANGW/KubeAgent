"""Workspace edits and uploads from the UI, run by the Actor as a task of kind ``files``.

They go through the same path as an agent task: the Actor must own a worker (a suspended
Actor is resumed first), every write is a fenced trusted exec into its own sandbox, and the
result is committed as a paired recovery point. The workflow (conversation) checkpoint is
left as it was; only the workspace half changes. The model is not involved.

payload: {"files": [{"path": "<relative path>", "content_b64": "<base64>"}, ...]}
"""

from __future__ import annotations

import base64
from typing import Any

from kubeagent.agent.tools import SandboxTools
from kubeagent.runtime.runner import SandboxLost, TaskContext, TaskOutcome


class WorkspaceFileOps:
    def __init__(self, recovery: Any = None, *, secrets: list[str] | None = None) -> None:
        self.recovery = recovery  # CheckpointManager (None: no recovery points, tests only)
        self.secrets = secrets or []

    def run(self, ctx: TaskContext) -> TaskOutcome:
        files = list((ctx.payload or {}).get("files") or [])
        if not files:
            return TaskOutcome(False, {"reply": "Nothing to save."}, "no files in request")
        tools = SandboxTools(ctx, secrets=self.secrets)
        written: list[str] = []
        for index, item in enumerate(files):
            data = base64.b64decode(item["content_b64"])
            result = tools.write_bytes(str(item["path"]), data, f"user-{index + 1}")
            if result.status != "SUCCESS":
                if written:
                    # Part of the edit is already in the sandbox: drop this sandbox and
                    # restore the last committed workspace instead of committing half.
                    raise SandboxLost(f"workspace edit failed after {len(written)} file(s): "
                                      f"{result.output[:200]}")
                return TaskOutcome(False, {"reply": f"Could not save `{item['path']}`: "
                                                    f"{result.output[:300]}",
                                           "files_written": []},
                                   f"write {item['path']}: {result.status}")
            written.append(result.args["path"])
        rp_id = None
        if self.recovery is not None:
            config, rp = self.recovery.graph_config(ctx)
            if rp is None:
                config = self.recovery.start_workflow(config)
            rp_id = self.recovery.commit(ctx, tools, config, rp["step_id"] if rp else 0,
                                         "task_done")
        names = ", ".join(f"`{p}`" for p in written)
        return TaskOutcome(True, {"reply": f"Saved {names} to the workspace."
                                           + (f" (recovery point #{rp_id})" if rp_id else ""),
                                  "files_written": written, "recovery_point": rp_id})
