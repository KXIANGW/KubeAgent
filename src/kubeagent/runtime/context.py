"""Build a sandbox context from a snapshot of the Actor's PostgreSQL assignment."""

from typing import Any

from kubeagent.actor.models import HOLDS_WORKER
from kubeagent.config import Settings
from kubeagent.db.database import Database, append_event
from kubeagent.runtime.runner import TaskContext


def epoch_is_current(db: Database, actor_id: str, epoch: int) -> bool:
    with db.tx() as conn:
        row = conn.execute("SELECT lease_epoch, status FROM actors WHERE actor_id=%s",
                           (actor_id,)).fetchone()
    return bool(row and row["lease_epoch"] == epoch and row["status"] in HOLDS_WORKER)


def build_context(settings: Settings, db: Database, actor: dict[str, Any],
                  task: dict[str, Any] | None) -> TaskContext:
    actor_id, epoch = actor["actor_id"], actor["lease_epoch"]
    task_id = task["task_id"] if task else ""

    def emit(kind: str, payload: dict[str, Any]) -> None:
        with db.tx() as conn:
            append_event(conn, kind, actor_id=actor_id, task_id=task_id or None,
                         epoch=epoch, payload=payload)

    return TaskContext(settings=settings, actor_id=actor_id, task_id=task_id,
                       epoch=epoch, pod_name=actor["pod_name"], pod_uid=actor["pod_uid"],
                       node_name=actor["node_name"], prompt=task["prompt"] if task else "",
                       kind=task["kind"] if task else "agent", payload=task and task["payload"],
                       is_current=lambda: epoch_is_current(db, actor_id, epoch), emit=emit)
