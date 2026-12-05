"""Application service shared by the REST API and the Gradio page.

Every read/write is scoped to the authenticated user's own Actor (ownership check);
other users' tasks/events are reported as "not found" so their existence is not leaked.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from kubeagent.api.auth import SessionStore
from kubeagent.runtime.controller import ActorBusy, RuntimeController

MAX_PROMPT_CHARS = 8000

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
    return {"task_id": t["task_id"], "status": t["status"], "prompt": t["prompt"],
            "attempt": t["attempt"], "result": t["result"], "error": t["error"],
            "created_at": _iso(t["created_at"]), "started_at": _iso(t["started_at"]),
            "completed_at": _iso(t["completed_at"])}


class KubeAgentService:
    def __init__(self, controller: RuntimeController, sessions: SessionStore) -> None:
        self.ctl = controller
        self.sessions = sessions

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
        idle_seconds = float(idle["s"]) if idle else None
        return {
            "actor_id": actor_id,
            "status": actor["status"],
            "lease_epoch": actor["lease_epoch"],
            "pod_name": actor["pod_name"],
            "node_name": actor["node_name"],
            "idle_seconds": round(idle_seconds, 1) if idle_seconds is not None else None,
            "idle_timeout_seconds": self.ctl.settings.idle_timeout_seconds,
            "queue_position": position["pos"] if position else None,
            "recovery_attempts": actor["recovery_attempts"],
            "current_recovery_point_id": actor["current_recovery_point_id"],
            "latest_task": public_task(task) if task else None,
        }

    def actor_events(self, user_id: str, after: int = 0, limit: int = 500
                     ) -> list[dict[str, Any]]:
        actor_id = self.ctl.actor_for_user(user_id)["actor_id"]
        return [public_event(e) for e in
                self.ctl.list_events(actor_id=actor_id, after=after, limit=min(limit, 1000))]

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


__all__ = ["ActorBusy", "AuthError", "BadRequest", "KubeAgentService", "NotFound",
           "SECURITY_EVENTS"]
