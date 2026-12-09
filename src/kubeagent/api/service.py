"""Application service shared by the REST API and the Gradio page.

Every read/write is scoped to the authenticated user's own Actor (ownership check);
other users' tasks/events are reported as "not found" so their existence is not leaked.
"""

from __future__ import annotations

import base64
import hashlib
import posixpath
from datetime import datetime
from typing import Any

from kubeagent.agent.policy import PolicyDenied, validate_path
from kubeagent.agent.tools import MAX_WRITE_BYTES
from kubeagent.api.auth import SessionStore
from kubeagent.checkpoint.archive import read_members
from kubeagent.runtime.controller import ActorBusy, RuntimeController, WorkspaceChanged

MAX_PROMPT_CHARS = 8000
MAX_FILES_PER_SAVE = 20

# Events shown as security / fault-handling events (all from the durable event log).
SECURITY_EVENTS = {
    "CHECKPOINT_REJECTED", "RECOVERY_POINT_INVALID", "STALE_RESULT_REJECTED",
    "STALE_COMMIT_REJECTED", "STALE_ALLOCATION", "ACTOR_FENCED", "SANDBOX_LOST_DETECTED",
    "SUSPEND_CHECKPOINT_FAILED", "SLOT_QUARANTINED", "CHECKPOINT_FAILED",
}


class AuthError(Exception):
    pass


class NotFound(Exception):
    pass


class BadRequest(Exception):
    pass


def _iso(value: Any) -> Any:
    return value.isoformat() if isinstance(value, datetime) else value


def public_event(e: dict[str, Any]) -> dict[str, Any]:
    return {"event_id": e["event_id"], "type": e["event_type"], "task_id": e["task_id"],
            "epoch": e["epoch"], "created_at": _iso(e["created_at"]), "payload": e["payload"]}


def public_task(t: dict[str, Any]) -> dict[str, Any]:
    return {"task_id": t["task_id"], "kind": t.get("kind") or "agent",
            "status": t["status"], "prompt": t["prompt"],
            "attempt": t["attempt"], "result": t["result"], "error": t["error"],
            "created_at": _iso(t["created_at"]), "started_at": _iso(t["started_at"]),
            "completed_at": _iso(t["completed_at"])}


class KubeAgentService:
    def __init__(self, controller: RuntimeController, sessions: SessionStore,
                 workspace: Any = None) -> None:
        self.ctl = controller
        self.sessions = sessions
        self.workspace_store = workspace  # CheckpointManager: committed workspaces

    # ---- auth

    def login(self, username: str, password: str) -> str:
        token = self.sessions.login(username.strip(), password)
        if token is None:
            raise AuthError("invalid username or password")
        return token

    def user(self, token: str | None) -> str:
        user_id = self.sessions.resolve(token)
        if user_id is None:
            raise AuthError("not authenticated")
        return user_id

    # ---- actor

    def actor_status(self, user_id: str) -> dict[str, Any]:
        actor = self.ctl.actor_for_user(user_id)
        actor_id = actor["actor_id"]
        with self.ctl.db.tx() as conn:
            task = conn.execute(
                "SELECT * FROM tasks WHERE actor_id=%s ORDER BY created_at DESC LIMIT 1",
                (actor_id,)).fetchone()
            position = conn.execute(
                "SELECT pos FROM (SELECT actor_id, row_number() OVER "
                "(ORDER BY enqueued_at, queue_id) AS pos FROM allocation_queue "
                "WHERE status='WAITING') q WHERE actor_id=%s", (actor_id,)).fetchone()
            idle = conn.execute(
                "SELECT EXTRACT(EPOCH FROM clock_timestamp() - idle_since) AS s "
                "FROM actors WHERE actor_id=%s AND idle_since IS NOT NULL",
                (actor_id,)).fetchone()
            pool = conn.execute(
                "SELECT count(*) FILTER (WHERE state='WARMING') AS warming, "
                "count(*) FILTER (WHERE state='STANDBY') AS standby FROM worker_slots"
            ).fetchone()
        idle_seconds = float(idle["s"]) if idle else None
        return {
            "actor_id": actor_id,
            "status": actor["status"],
            "lease_epoch": actor["lease_epoch"],
            "pod_name": actor["pod_name"],
            "node_name": actor["node_name"],
            "idle_seconds": round(idle_seconds, 1) if idle_seconds is not None else None,
            "idle_timeout_seconds": self.ctl.settings.idle_timeout_seconds,
            "idle_reclaim_when_queued": self.ctl.settings.idle_reclaim_when_queued,
            "queue_position": position["pos"] if position else None,
            "pool": pool,
            "recovery_attempts": actor["recovery_attempts"],
            "current_recovery_point_id": actor["current_recovery_point_id"],
            "latest_task": public_task(task) if task else None,
        }

    def actor_events(self, user_id: str, after: int = 0, limit: int = 500,
                     latest: bool = False) -> list[dict[str, Any]]:
        actor_id = self.ctl.actor_for_user(user_id)["actor_id"]
        return [public_event(e) for e in
                self.ctl.list_events(actor_id=actor_id, after=after, limit=min(limit, 1000),
                                     latest=latest)]

    def tasks(self, user_id: str, limit: int = 20) -> list[dict[str, Any]]:
        """The user's newest tasks, oldest first (the conversation view)."""
        actor_id = self.ctl.actor_for_user(user_id)["actor_id"]
        return [public_task(t) for t in self.ctl.list_tasks(actor_id, min(limit, 100))]

    # ---- tasks

    def submit(self, user_id: str, prompt: str) -> dict[str, Any]:
        prompt = (prompt or "").strip()
        if not prompt:
            raise BadRequest("prompt is empty")
        if len(prompt) > MAX_PROMPT_CHARS:
            raise BadRequest(f"prompt longer than {MAX_PROMPT_CHARS} characters")
        return self.ctl.submit_task(user_id, prompt)  # raises ActorBusy (409)

    def _owned_task(self, user_id: str, task_id: str) -> dict[str, Any]:
        actor_id = self.ctl.actor_for_user(user_id)["actor_id"]
        task = self.ctl.get_task(task_id)
        if task is None or task["actor_id"] != actor_id:
            raise NotFound("task not found")
        return task

    def task(self, user_id: str, task_id: str) -> dict[str, Any]:
        return public_task(self._owned_task(user_id, task_id))

    def task_events(self, user_id: str, task_id: str, after: int = 0, limit: int = 500
                    ) -> list[dict[str, Any]]:
        task = self._owned_task(user_id, task_id)
        return [public_event(e) for e in
                self.ctl.list_events(actor_id=task["actor_id"], task_id=task_id,
                                     after=after, limit=min(limit, 1000))]

    # ---- workspace files (committed state; edits run as Actor tasks of kind "files")

    def _committed(self, user_id: str) -> tuple[dict[str, Any], Any, dict[str, bytes],
                                                set[str]]:
        if self.workspace_store is None:
            raise BadRequest("workspace files are not available in this deployment")
        actor = self.ctl.actor_for_user(user_id)
        rp, archive = self.workspace_store.committed_workspace(actor["actor_id"])
        files, dirs = read_members(archive.data)
        return actor, rp, files, dirs | {"."}

    def workspace(self, user_id: str) -> dict[str, Any]:
        """Listing of the user's last committed workspace (no sandbox needed)."""
        actor, rp, files, _dirs = self._committed(user_id)
        return {
            "recovery_point": rp["rp_id"] if rp else None,
            "task_id": rp["task_id"] if rp else None,
            "phase": rp["phase"] if rp else "seed",
            "editable": actor["status"] not in ("RUNNING",) and not self._active_task(actor),
            "files": [{"path": path, "size": len(data)} for path, data in sorted(files.items())],
        }

    def _active_task(self, actor: dict[str, Any]) -> bool:
        return any(t["status"] in ("PENDING", "RUNNING")
                   for t in self.ctl.list_tasks(actor["actor_id"], 1))

    def read_workspace_file(self, user_id: str, path: str) -> bytes:
        _actor, _rp, files, _dirs = self._committed(user_id)
        try:
            rel = validate_path(path)
        except PolicyDenied as exc:
            raise BadRequest(exc.reason) from exc
        if rel not in files:
            raise NotFound(f"no file {rel!r} in the workspace")
        return files[rel]

    @staticmethod
    def file_sha256(data: bytes) -> str:
        return hashlib.sha256(data).hexdigest()

    def workspace_archive(self, user_id: str) -> tuple[str, bytes]:
        """The committed workspace as the stored canonical tar.gz."""
        if self.workspace_store is None:
            raise BadRequest("workspace files are not available in this deployment")
        actor = self.ctl.actor_for_user(user_id)
        rp, archive = self.workspace_store.committed_workspace(actor["actor_id"])
        name = f"workspace-{actor['user_id']}-" + (f"rp{rp['rp_id']}" if rp else "seed")
        return f"{name}.tar.gz", archive.data

    def save_workspace_files(self, user_id: str, files: list[tuple[str, bytes]],
                             base: dict[str, str | None] | None = None,
                             action: str = "Save") -> dict[str, Any]:
        """Write files into the user's workspace through their Actor.

        ``base`` maps a path to the sha256 of the version the user opened (``None``: the
        file did not exist). If that file has been committed differently since (e.g. by the
        agent), the save is refused instead of overwriting newer work. Paths not in
        ``base`` (uploads) overwrite whatever is there.
        """
        if not files:
            raise BadRequest("no files to save")
        if len(files) > MAX_FILES_PER_SAVE:
            raise BadRequest(f"at most {MAX_FILES_PER_SAVE} files at a time")
        _actor, rp, current, dirs = self._committed(user_id)
        for path, expected in (base or {}).items():
            try:
                path = validate_path(path)  # noqa: PLW2901
            except PolicyDenied as exc:
                raise BadRequest(f"{path}: {exc.reason}") from exc
            data = current.get(path)
            if (self.file_sha256(data) if data is not None else None) != expected:
                raise WorkspaceChangedError(f"{path} changed since you opened it; reload it")
        sizes = {p: len(d) for p, d in current.items()}
        items, seen = [], set()
        for path, data in files:
            try:
                rel = validate_path(path)
            except PolicyDenied as exc:
                raise BadRequest(f"{path}: {exc.reason}") from exc
            if rel in seen:
                raise BadRequest(f"{rel}: given twice")
            seen.add(rel)
            if len(data) > MAX_WRITE_BYTES:
                raise BadRequest(f"{rel}: larger than {MAX_WRITE_BYTES // 1024} KiB")
            if rel in dirs:
                raise BadRequest(f"{rel}: is a directory")
            parent = posixpath.dirname(rel)
            while parent:
                if parent in current:
                    raise BadRequest(f"{rel}: {parent} is a file")
                parent = posixpath.dirname(parent)
            sizes[rel] = len(data)
            items.append({"path": rel, "content_b64": base64.b64encode(data).decode()})
        settings = self.ctl.settings
        if sum(sizes.values()) > settings.workspace_limit_bytes:
            raise BadRequest("the workspace would exceed its size limit")
        if len(sizes) > settings.workspace_max_files:
            raise BadRequest("the workspace would exceed its file count limit")
        names = ", ".join(i["path"] for i in items)
        try:
            # The checks above used this committed state: refuse if it moved meanwhile.
            return self.ctl.submit_task(user_id, f"{action}: {names}"[:MAX_PROMPT_CHARS],
                                        kind="files", payload={"files": items},
                                        expect_rp=rp["rp_id"] if rp else None)
        except WorkspaceChanged as exc:
            raise WorkspaceChangedError("the workspace changed since you opened it; "
                                        "reload") from exc


class WorkspaceChangedError(BadRequest):
    """A file edit based on an older committed workspace (HTTP 409)."""


__all__ = ["ActorBusy", "AuthError", "BadRequest", "KubeAgentService", "NotFound",
           "SECURITY_EVENTS", "WorkspaceChangedError"]
