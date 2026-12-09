"""Actor-aware runtime controller: FIFO allocation of clean sandbox Pods to Actors.

Design rules (PROJECT_SPEC sections 5, 6, 9):
- PostgreSQL is the source of truth. Slot reservation is an atomic DB transaction; the
  Kubernetes API call happens afterwards (no DB lock held across network I/O) and its
  result is applied only if the lease epoch / assignment are still current (fencing).
- Lock order is actor -> slot everywhere (the scheduler takes the queue row first and
  the actor with NOWAIT, so it never waits while holding a queue row).
- A slot is released only after its Pod is confirmed absent; otherwise it is
  QUARANTINED and keeps counting against capacity until a later check confirms cleanup.
- An Actor that holds a worker (RUNNING / IDLE) never re-enters the allocation queue.
- Brain work (restore, run a task, checkpoint before suspend) is a ``brain_jobs`` row
  executed by an Agent brain (PROJECT_SPEC 15.3). The brain only reports an outcome; every
  Actor/slot transition and every Kubernetes call stays here. ``restore`` and
  ``checkpoint`` are awaited by the thread that created them; ``run_task`` results are
  applied by ``jobs_tick``. A brain lease that expires is treated as an untrustworthy
  sandbox: fence and recover on a new Pod, never re-run on the same Pod.
"""

from __future__ import annotations

import logging
import threading
import time
import uuid
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import psycopg
from psycopg import errors as pg_errors

from kubeagent.actor.models import (
    HOLDS_WORKER,
    ActorStatus,
    QueueReason,
    SlotState,
    TaskStatus,
    check_transition,
)
from kubeagent.config import Settings
from kubeagent.db.database import Database, append_event, jsonb
from kubeagent.runtime.pods import (
    LABEL_ACTOR,
    LABEL_ASSIGNMENT,
    LABEL_EPOCH,
    LABEL_POOL,
    LABEL_SLOT,
    MANAGED_BY,
    KubeClient,
    KubeUnavailable,
    PodAlreadyExists,
    PodFailed,
    PodRef,
    build_sandbox_pod,
    lease_labels,
    sandbox_pod_name,
    wait_pod_gone,
    wait_pod_ready,
)
from kubeagent.runtime.runner import (
    NoopLifecycle,
    TaskContext,
    TaskOutcome,
    TaskRunner,
    WorkspaceLifecycle,
)

log = logging.getLogger(__name__)
A = ActorStatus


class ActorBusy(Exception):  # noqa: N818
    def __init__(self, actor_id: str, task_id: str | None, status: str) -> None:
        super().__init__(f"actor {actor_id} is busy (status={status}, task={task_id})")
        self.actor_id = actor_id
        self.task_id = task_id
        self.status = status


class UnknownUser(Exception):  # noqa: N818
    pass


class WorkspaceChanged(Exception):  # noqa: N818
    """The committed workspace moved on since the user loaded it (stale file edit)."""

    def __init__(self, actor_id: str, rp_id: int | None) -> None:
        super().__init__(f"workspace of {actor_id} changed (now recovery point {rp_id})")
        self.rp_id = rp_id


ANY_RP = object()  # submit_task: no expectation about the committed recovery point


class CapacityError(Exception):
    pass


class UnknownPodState(Exception):  # noqa: N818
    """Pod creation outcome could not be determined; hold the slot."""


@dataclass(frozen=True)
class Allocation:
    queue_id: int
    actor_id: str
    slot_id: int
    epoch: int
    assignment_id: str
    pod_name: str
    reason: str
    attempt: int
    task_id: str | None
    standby_uid: str | None = None

    def is_restoring(self, actor: dict[str, Any]) -> bool:
        return (actor["status"] == A.RESTORING and actor["lease_epoch"] == self.epoch
                and actor["assignment_id"] == self.assignment_id)


class RuntimeController:
    def __init__(
        self,
        settings: Settings,
        db: Database,
        kube: KubeClient,
        runner: TaskRunner,
        lifecycle: WorkspaceLifecycle | None = None,
        *,
        max_allocation_attempts: int = 3,
        delete_confirm_timeout: float = 60.0,
        loop_interval: float = 0.2,
        embedded_brain: bool = True,
    ) -> None:
        self.settings = settings
        self.db = db
        self.kube = kube
        self.runner = runner
        self.lifecycle = lifecycle or NoopLifecycle()
        self.max_allocation_attempts = max_allocation_attempts
        self.delete_confirm_timeout = delete_confirm_timeout
        self.loop_interval = loop_interval
        self.executor = ThreadPoolExecutor(
            max_workers=settings.actor_count + settings.sandbox_slots + 2,
            thread_name_prefix="kubeagent-worker",
        )
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None
        self._inflight: Counter[str] = Counter()
        self._inflight_lock = threading.Lock()
        self._early_reclaim = threading.Lock()
        self._pod_check = threading.Event()  # set by the Pod watch to force a relist
        self._last_relist = 0.0
        self._api_down = False
        self._lost_pending: set[tuple[str, int]] = set()
        self._watch_thread: threading.Thread | None = None
        self.excluded_nodes: set[str] = set()  # suspect/failed nodes: no new placements
        from kubeagent.runtime.health import NodeHealthMonitor

        self.health = NodeHealthMonitor(self)
        self.tick_hooks: list[Any] = []  # extra periodic work (idle monitor, failure detector)
        # In-process brain for `serve` and tests; `coordinator` runs without one and the
        # jobs are executed by separate brain processes.
        self.brain: Any = None
        if embedded_brain and runner is not None:
            from kubeagent.brain.worker import BrainWorker

            self.brain = BrainWorker(settings, db, runner, self.lifecycle,
                                     worker_id=f"embedded-{uuid.uuid4().hex[:8]}")

    # The embedded brain executes with whatever runner/lifecycle the controller holds
    # (tests and `serve` may swap them after construction).
    @property
    def runner(self) -> TaskRunner:
        return self._runner

    @runner.setter
    def runner(self, value: TaskRunner) -> None:
        self._runner = value
        if getattr(self, "brain", None) is not None:
            self.brain.runner = value

    @property
    def lifecycle(self) -> WorkspaceLifecycle:
        return self._lifecycle

    @lifecycle.setter
    def lifecycle(self, value: WorkspaceLifecycle) -> None:
        self._lifecycle = value
        if getattr(self, "brain", None) is not None:
            self.brain.lifecycle = value

    # ------------------------------------------------------------------ bootstrap

    def bootstrap(self, *, reconcile: bool = True) -> None:
        self.db.migrate()
        self.ensure_slots()
        if reconcile:
            self.startup_reconcile()

    def ensure_slots(self) -> None:
        n = self.settings.sandbox_slots
        with self.db.tx() as conn:
            conn.execute("LOCK TABLE worker_slots IN EXCLUSIVE MODE")
            rows = conn.execute("SELECT slot_id, state FROM worker_slots").fetchall()
            existing = {r["slot_id"]: r["state"] for r in rows}
            for slot_id in range(1, n + 1):
                if slot_id not in existing:
                    conn.execute("INSERT INTO worker_slots (slot_id) VALUES (%s)", (slot_id,))
            for slot_id, state in existing.items():
                if slot_id > n:
                    if state != SlotState.FREE:
                        raise CapacityError(
                            f"cannot shrink to {n} slots: slot {slot_id} is {state}")
                    conn.execute("DELETE FROM worker_slots WHERE slot_id=%s", (slot_id,))

    def create_actor(self, user_id: str, display_name: str, credential_hash: str) -> str:
        actor_id = f"actor-{user_id}"
        with self.db.tx() as conn:
            conn.execute("SELECT pg_advisory_xact_lock(4242002)")
            count = conn.execute("SELECT count(*) AS n FROM actors").fetchone()["n"]
            exists = conn.execute("SELECT 1 FROM users WHERE user_id=%s", (user_id,)).fetchone()
            if exists:
                return actor_id
            if count >= self.settings.actor_count:
                raise CapacityError(
                    f"actor limit {self.settings.actor_count} reached (hard max 5)")
            conn.execute(
                "INSERT INTO users (user_id, display_name, credential_hash) VALUES (%s,%s,%s)",
                (user_id, display_name, credential_hash),
            )
            conn.execute(
                "INSERT INTO actors (actor_id, user_id, thread_id) VALUES (%s,%s,%s)",
                (actor_id, user_id, f"thread-{user_id}"),
            )
            append_event(conn, "ACTOR_CREATED", actor_id=actor_id, payload={"user_id": user_id})
        return actor_id

    # ------------------------------------------------------------------ helpers

    @staticmethod
    def _lock_actor(conn: psycopg.Connection[Any], actor_id: str) -> dict[str, Any]:
        row = conn.execute("SELECT * FROM actors WHERE actor_id=%s FOR UPDATE",
                           (actor_id,)).fetchone()
        if row is None:
            raise KeyError(actor_id)
        return row

    @staticmethod
    def _set_status(conn: psycopg.Connection[Any], actor: dict[str, Any], target: ActorStatus,
                    reason: str = "", **fields: Any) -> None:
        check_transition(actor["actor_id"], actor["status"], target)
        if target == A.IDLE:
            fields.setdefault("idle_since", _now_sql())
        elif actor["status"] == A.IDLE:
            fields.setdefault("idle_since", None)
        sets = ["status=%s", "status_reason=%s", "updated_at=now()"]
        values: list[Any] = [target.value, reason or None]
        for key, value in fields.items():
            if isinstance(value, _Sql):
                sets.append(f"{key}={value.sql}")
            else:
                sets.append(f"{key}=%s")
                values.append(value)
        values.append(actor["actor_id"])
        conn.execute(f"UPDATE actors SET {', '.join(sets)} WHERE actor_id=%s",  # noqa: S608
                     values)
        append_event(conn, "ACTOR_STATUS", actor_id=actor["actor_id"],
                     epoch=fields.get("lease_epoch", actor["lease_epoch"]),
                     payload={"from": actor["status"], "to": target.value, "reason": reason})
        actor["status"] = target.value

    @staticmethod
    def _free_slot(conn: psycopg.Connection[Any], slot_id: int, note: str = "") -> None:
        conn.execute(
            "UPDATE worker_slots SET state='FREE', actor_id=NULL, assignment_id=NULL, "
            "lease_epoch=NULL, pod_name=NULL, pod_uid=NULL, node_name=NULL, probe_state=NULL, "
            "note=%s, updated_at=now() WHERE slot_id=%s", (note or None, slot_id))

    @staticmethod
    def _quarantine_slot(conn: psycopg.Connection[Any], slot_id: int, note: str) -> None:
        # Keep pod identity for the later cleanup check; detach the actor so it can be
        # recovered elsewhere. The slot still counts against capacity.
        conn.execute(
            "UPDATE worker_slots SET state='QUARANTINED', actor_id=NULL, note=%s, "
            "updated_at=now() WHERE slot_id=%s", (note, slot_id))
        append_event(conn, "SLOT_QUARANTINED", payload={"slot_id": slot_id, "note": note})
        log.warning("SLOT_QUARANTINED slot %s: %s", slot_id, note)

    def epoch_is_current(self, actor_id: str, epoch: int) -> bool:
        with self.db.tx() as conn:
            row = conn.execute("SELECT lease_epoch, status FROM actors WHERE actor_id=%s",
                               (actor_id,)).fetchone()
        return bool(row and row["lease_epoch"] == epoch and row["status"] in HOLDS_WORKER)

    def emit(self, actor_id: str, task_id: str | None, epoch: int | None, event_type: str,
             payload: dict[str, Any]) -> None:
        with self.db.tx() as conn:
            append_event(conn, event_type, actor_id=actor_id, task_id=task_id, epoch=epoch,
                         payload=payload)

    def _context(self, actor: dict[str, Any], task: dict[str, Any] | None) -> TaskContext:
        actor_id, epoch = actor["actor_id"], actor["lease_epoch"]
        task_id = task["task_id"] if task else ""
        return TaskContext(
            settings=self.settings,
            actor_id=actor_id,
            task_id=task_id,
            prompt=task["prompt"] if task else "",
            epoch=epoch,
            pod_name=actor["pod_name"],
            pod_uid=actor["pod_uid"],
            node_name=actor["node_name"],
            is_current=lambda: self.epoch_is_current(actor_id, epoch),
            emit=lambda t, p: self.emit(actor_id, task_id or None, epoch, t, p),
            kind=(task or {}).get("kind") or "agent",
            payload=(task or {}).get("payload"),
        )

    # ------------------------------------------------------------------ public API

    def actor_for_user(self, user_id: str) -> dict[str, Any]:
        with self.db.tx() as conn:
            row = conn.execute("SELECT * FROM actors WHERE user_id=%s", (user_id,)).fetchone()
        if row is None:
            raise UnknownUser(user_id)
        return row

    def submit_task(self, user_id: str, prompt: str, *, kind: str = "agent",
                    payload: dict[str, Any] | None = None,
                    expect_rp: int | None | object = ANY_RP) -> dict[str, Any]:
        """Accept one task for the user's Actor or raise ActorBusy (HTTP 409).

        ``expect_rp``: refuse with WorkspaceChanged unless the Actor's committed recovery
        point is still this one (a file edit based on what the user saw).
        """
        dispatch = None
        with self.db.tx() as conn:
            row = conn.execute("SELECT actor_id FROM actors WHERE user_id=%s",
                               (user_id,)).fetchone()
            if row is None:
                raise UnknownUser(user_id)
            actor = self._lock_actor(conn, row["actor_id"])
            actor_id = actor["actor_id"]
            active = conn.execute(
                "SELECT task_id FROM tasks WHERE actor_id=%s AND status IN ('PENDING','RUNNING')",
                (actor_id,)).fetchone()
            status = A(actor["status"])
            if active or status == A.RUNNING:
                raise ActorBusy(actor_id, active["task_id"] if active else None, status)
            if expect_rp is not ANY_RP and actor["current_recovery_point_id"] != expect_rp:
                raise WorkspaceChanged(actor_id, actor["current_recovery_point_id"])
            task_id = uuid.uuid4().hex
            data = jsonb(payload) if payload is not None else None
            if status == A.IDLE:
                # Actor still holds its worker: run directly, never re-enter the queue.
                conn.execute(
                    "INSERT INTO tasks (task_id, actor_id, prompt, kind, payload, status, "
                    "attempt, started_at) VALUES (%s,%s,%s,%s,%s,'RUNNING',1,clock_timestamp())",
                    (task_id, actor_id, prompt, kind, data))
                self._set_status(conn, actor, A.RUNNING, "new task on idle worker")
                dispatch = self._insert_job(conn, actor_id, task_id, actor["lease_epoch"],
                                            "run_task")
                mode = "direct"
            else:
                conn.execute(
                    "INSERT INTO tasks (task_id, actor_id, prompt, kind, payload) "
                    "VALUES (%s,%s,%s,%s,%s)", (task_id, actor_id, prompt, kind, data))
                if status in (A.CREATED, A.SUSPENDED, A.FAILED):
                    reason = QueueReason.FIRST_RUN if status == A.CREATED else QueueReason.RESUME
                    self._enqueue(conn, actor, task_id, reason)
                    mode = "queued"
                else:
                    # QUEUED / RESTORING / RECOVERING / CHECKPOINTING: picked up when the
                    # in-flight transition completes.
                    mode = "deferred"
            append_event(conn, "TASK_ACCEPTED", actor_id=actor_id, task_id=task_id,
                         epoch=actor["lease_epoch"], payload={"mode": mode, "kind": kind})
        if dispatch:
            self._kick(dispatch)
        self._wake.set()
        return {"task_id": task_id, "actor_id": actor_id, "mode": mode}

    def _enqueue(self, conn: psycopg.Connection[Any], actor: dict[str, Any],
                 task_id: str | None, reason: QueueReason) -> None:
        extra = {"recovery_attempts": 0} if actor["status"] == A.FAILED else {}
        self._set_status(conn, actor, A.QUEUED, f"enqueue {reason.value}", **extra)
        conn.execute(
            "INSERT INTO allocation_queue (actor_id, task_id, reason) VALUES (%s,%s,%s)",
            (actor["actor_id"], task_id, reason.value))
        append_event(conn, "ACTOR_QUEUED", actor_id=actor["actor_id"], task_id=task_id,
                     payload={"reason": reason.value})

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        with self.db.tx() as conn:
            return conn.execute("SELECT * FROM tasks WHERE task_id=%s", (task_id,)).fetchone()

    def list_events(self, *, actor_id: str | None = None, task_id: str | None = None,
                    after: int = 0, limit: int = 200, latest: bool = False
                    ) -> list[dict[str, Any]]:
        """Events in order; ``latest`` returns the newest ``limit`` instead of the oldest."""
        clauses, values = ["event_id > %s"], [after]
        if actor_id:
            clauses.append("actor_id=%s")
            values.append(actor_id)
        if task_id:
            clauses.append("task_id=%s")
            values.append(task_id)
        values.append(limit)
        order = "DESC" if latest else "ASC"
        with self.db.tx() as conn:
            rows = conn.execute(
                f"SELECT * FROM events WHERE {' AND '.join(clauses)} "  # noqa: S608
                f"ORDER BY event_id {order} LIMIT %s", values).fetchall()
        return rows[::-1] if latest else rows

    def list_tasks(self, actor_id: str, limit: int = 20) -> list[dict[str, Any]]:
        """The Actor's newest ``limit`` tasks, oldest first."""
        with self.db.tx() as conn:
            rows = conn.execute("SELECT * FROM tasks WHERE actor_id=%s "
                                "ORDER BY created_at DESC LIMIT %s", (actor_id, limit)).fetchall()
        return rows[::-1]

    def snapshot(self) -> dict[str, Any]:
        with self.db.tx() as conn:
            return {
                "actors": conn.execute("SELECT * FROM actors ORDER BY actor_id").fetchall(),
                "slots": conn.execute("SELECT * FROM worker_slots ORDER BY slot_id").fetchall(),
                "queue": conn.execute(
                    "SELECT * FROM allocation_queue WHERE status IN ('WAITING','ALLOCATING') "
                    "ORDER BY enqueued_at, queue_id").fetchall(),
            }

    # ------------------------------------------------------------------ loop

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="kubeagent-control",
                                        daemon=True)
        self._thread.start()
        watch = getattr(self.kube, "watch_pods", None)
        if watch is not None and (self._watch_thread is None
                                  or not self._watch_thread.is_alive()):
            self._watch_thread = threading.Thread(
                target=watch, args=(self._on_pod_event, self._stop),
                name="kubeagent-pod-watch", daemon=True)
            self._watch_thread.start()
            self.health.start(self._stop)
        if self.brain is not None and not self.brain.running:
            self.brain.start(self._stop)

    def stop(self, wait: bool = True) -> None:
        self._stop.set()
        self._wake.set()
        if self.brain is not None and self.brain.running:
            self.brain.stop(grace_seconds=5.0 if wait else 0.0)
        if self._thread and wait:
            self._thread.join(timeout=10)
        self.executor.shutdown(wait=wait, cancel_futures=not wait)

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception:  # keep the control loop alive; errors are logged
                log.exception("control loop tick failed")
            self._wake.wait(self.loop_interval)
            self._wake.clear()

    def tick(self) -> None:
        self.jobs_tick()
        self.scheduler_tick()
        self.quarantine_tick()
        self.pod_monitor_tick()
        self.idle_tick()
        self.pool_tick()
        for hook in self.tick_hooks:
            hook()

    def _submit_job(self, actor_id: str | None, fn: Any, *args: Any) -> None:
        if actor_id is not None:
            with self._inflight_lock:
                self._inflight[actor_id] += 1

        def job() -> None:
            try:
                fn(*args)
            except Exception:
                log.exception("%s failed for %s", fn.__name__, actor_id or "sandbox pool")
            finally:
                if actor_id is not None:
                    with self._inflight_lock:
                        self._inflight[actor_id] -= 1
                        if not self._inflight[actor_id]:
                            del self._inflight[actor_id]
                    self._wake.set()

        self.executor.submit(job)

    def _on_pod_event(self, event_type: str, pod: PodRef) -> None:
        if event_type in ("DELETED", "MODIFIED") and (
                event_type == "DELETED" or pod.deleting or pod.phase in ("Failed", "Succeeded")):
            self._pod_check.set()
            self._wake.set()

    def pod_monitor_tick(self, *, force: bool = False) -> list[str]:
        """Detect lost sandbox Pods of Actors holding a worker (watch-triggered relist).

        Lost = Pod absent / replaced (UID differs), deleted by someone else, terminal
        phase or terminated container. An API failure is *not* a worker failure: nothing
        is fenced while the API is unavailable.
        """
        now = time.monotonic()
        triggered = self._pod_check.is_set()
        if not (force or triggered or now - self._last_relist >= self.settings.pod_relist_seconds):
            return []
        self._pod_check.clear()
        self._last_relist = now
        with self.db.tx() as conn:
            actors = conn.execute(
                "SELECT actor_id, lease_epoch, status, pod_name, pod_uid FROM actors "
                "WHERE status IN ('RUNNING','IDLE') AND pod_uid IS NOT NULL").fetchall()
            standby = conn.execute(
                "SELECT * FROM worker_slots WHERE state='STANDBY'").fetchall()
        if not actors and not standby:
            return []
        try:
            pods = {p.name: p for p in self.kube.list_managed_pods()}
        except KubeUnavailable as exc:
            if not self._api_down:
                self._api_down = True
                self.emit_system("KUBE_API_UNAVAILABLE", {"error": str(exc)[:300]})
            return []
        if self._api_down:
            self._api_down = False
            self.emit_system("KUBE_API_AVAILABLE", {})
        for slot in standby:
            pod = pods.get(slot["pod_name"])
            if pod is None or pod.uid != slot["pod_uid"]:
                try:
                    pod = self.kube.get_pod(slot["pod_name"])
                except KubeUnavailable:
                    continue
            if (pod is None or pod.uid != slot["pod_uid"] or pod.deleting
                    or pod.phase in ("Failed", "Succeeded") or pod.node in self.excluded_nodes
                    or pod.reason in ("Terminated", "Error", "OOMKilled", "Completed",
                                      "ContainerCannotRun")):
                self._retire_standby(slot)
        lost = []
        for actor in actors:
            key = (actor["actor_id"], actor["lease_epoch"])
            if key in self._lost_pending:
                continue
            pod = pods.get(actor["pod_name"])
            gone = False
            replaced = False
            if pod is None or pod.uid != actor["pod_uid"]:
                try:  # confirm with a direct read before declaring the Pod gone
                    current = self.kube.get_pod(actor["pod_name"])
                except KubeUnavailable:
                    continue
                if current is not None and current.uid == actor["pod_uid"]:
                    pod = current
                elif current is None:
                    gone = True
                else:
                    replaced = True
            reason = None
            if gone:
                reason = "pod deleted"
            elif replaced:
                reason = "pod UID replaced"
            elif pod.deleting:
                reason = "pod terminating (not initiated by the controller)"
            elif pod.phase in ("Failed", "Succeeded"):
                reason = f"pod {pod.phase}: {pod.reason or 'unknown'}"
            elif pod.reason in ("Terminated", "Error", "OOMKilled", "Completed",
                                "ContainerCannotRun"):
                reason = f"container terminated: {pod.reason}"
            if reason is None:
                continue
            self._lost_pending.add(key)
            lost.append(actor["actor_id"])
            self.emit(actor["actor_id"], None, actor["lease_epoch"], "SANDBOX_LOST_DETECTED",
                      {"pod": actor["pod_name"], "pod_uid": actor["pod_uid"],
                       "status": actor["status"], "reason": reason,
                       "trigger": "watch" if triggered else "relist"})
            self._submit_job(actor["actor_id"], self._handle_lost, actor["actor_id"],
                             actor["lease_epoch"], reason, gone)
        return lost

    def _handle_lost(self, actor_id: str, epoch: int, reason: str, gone: bool,
                     confirm_timeout: float | None = None) -> None:
        try:
            self.on_sandbox_lost(actor_id, epoch, reason, pod_confirmed_gone=gone,
                                 confirm_timeout=confirm_timeout)
        finally:
            self._lost_pending.discard((actor_id, epoch))

    def emit_system(self, event_type: str, payload: dict[str, Any]) -> None:
        with self.db.tx() as conn:
            append_event(conn, event_type, payload=payload)
        # Node/slot events belong to no Actor, so no user's UI shows them: log for the operator.
        log.info("%s %s", event_type, payload)

    def idle_tick(self) -> list[str]:
        """Idle Monitor: suspend Actors idle for ``idle_timeout_seconds`` (DB clock).

        ``idle_since`` is only set while IDLE (schema CHECK), i.e. the task finished and
        nothing is pending; RUNNING (waiting for the LLM or a long tool) is never idle.
        The suspend itself re-checks status and pending tasks under the Actor row lock.
        """
        busy = self.busy_actors()
        with self.db.tx() as conn:
            rows = conn.execute(
                "SELECT actor_id, idle_since, EXTRACT(EPOCH FROM clock_timestamp() - idle_since) "
                "AS idle FROM actors WHERE status='IDLE' ORDER BY idle_since, actor_id").fetchall()
            available = [r for r in rows if r["actor_id"] not in busy]
            pressure = (available and self.settings.idle_reclaim_when_queued
                        and self._waiting_without_capacity(conn))
        if pressure:
            if not self._early_reclaim.acquire(blocking=False):
                return []
            oldest = available[0]
            self._submit_job(oldest["actor_id"], self._reclaim_idle, oldest)
            return [oldest["actor_id"]]
        due = [r for r in available if r["idle"] >= self.settings.idle_timeout_seconds]
        for row in due:
            self.emit(row["actor_id"], None, None, "IDLE_TIMEOUT",
                      {"idle_seconds": round(float(row["idle"]), 3),
                       "timeout_seconds": self.settings.idle_timeout_seconds})
            self._submit_job(row["actor_id"], self.suspend_actor, row["actor_id"],
                             "idle timeout")
        return [r["actor_id"] for r in due]

    @staticmethod
    def _waiting_without_capacity(conn: psycopg.Connection[Any]) -> int:
        return conn.execute(
            "SELECT count(*) AS waiting FROM allocation_queue WHERE status='WAITING' "
            "AND NOT EXISTS (SELECT 1 FROM worker_slots WHERE state IN "
            "('FREE','WARMING','STANDBY'))").fetchone()["waiting"]

    def _reclaim_idle(self, row: dict[str, Any]) -> None:
        try:
            self.suspend_actor(row["actor_id"], "waiting allocation", idle_since=row["idle_since"])
        finally:
            self._early_reclaim.release()

    def busy_actors(self) -> set[str]:
        """Actors with coordinator work in flight or a brain job not yet applied."""
        with self._inflight_lock:
            busy = set(self._inflight)
        with self.db.tx() as conn:
            busy.update(r["actor_id"] for r in conn.execute(
                "SELECT DISTINCT actor_id FROM brain_jobs WHERE processed_at IS NULL"))
        return busy

    # ------------------------------------------------------------------ scheduling

    def pool_tick(self) -> None:
        """Reserve unused capacity for never-leased Pods, behind all waiting requests."""
        for _ in range(self.settings.standby_min):
            with self.db.tx() as conn:
                # Serialize reservations with queue writers. Yield immediately if the
                # scheduler or an arriving task is already changing the queue.
                try:
                    conn.execute("LOCK TABLE allocation_queue IN SHARE ROW EXCLUSIVE MODE NOWAIT")
                except pg_errors.LockNotAvailable:
                    return
                slot = conn.execute(
                    "SELECT slot_id FROM worker_slots WHERE state='FREE' AND "
                    "(SELECT count(*) FROM worker_slots WHERE state IN ('WARMING','STANDBY')) "
                    "< %s AND NOT EXISTS (SELECT 1 FROM allocation_queue WHERE status='WAITING') "
                    "ORDER BY slot_id LIMIT 1 FOR UPDATE SKIP LOCKED",
                    (self.settings.standby_min,)).fetchone()
                if slot is None:
                    return
                slot_id = slot["slot_id"]
                name = f"ka-standby-s{slot_id}-{uuid.uuid4().hex[:8]}"
                conn.execute("UPDATE worker_slots SET state='WARMING', pod_name=%s, "
                             "updated_at=now() WHERE slot_id=%s", (name, slot_id))
            self._submit_job(None, self._warm_slot, slot_id, name)

    def _warm_slot(self, slot_id: int, name: str) -> None:
        uid = None
        try:
            manifest = build_sandbox_pod(self.settings, name=name, slot_id=slot_id,
                                         exclude_nodes=tuple(self.excluded_nodes))
            uid = self.kube.create_pod(manifest).uid
            pod = wait_pod_ready(self.kube, name, self.settings.allocation_timeout_seconds)
            if pod.uid != uid or pod.node is None or pod.node in self.excluded_nodes:
                raise PodFailed("standby Pod replaced or on an ineligible node")
            with self.db.tx() as conn:
                published = conn.execute(
                    "UPDATE worker_slots SET state='STANDBY', pod_uid=%s, node_name=%s, "
                    "updated_at=now() WHERE slot_id=%s AND state='WARMING' AND pod_name=%s",
                    (uid, pod.node, slot_id, name)).rowcount
            if published:
                self._pod_check.set()
                self._wake.set()
            else:
                self._delete_and_confirm(name, uid)
            return
        except (PodFailed, PodAlreadyExists, KubeUnavailable, TimeoutError) as exc:
            log.warning("standby creation failed for %s: %s", name, exc)
        self._clean_pool_slot(slot_id, name, uid, SlotState.WARMING)

    def _retire_standby(self, slot: dict[str, Any]) -> None:
        # Claim cleanup before any Kubernetes I/O so a scheduler cannot lease the Pod.
        with self.db.tx() as conn:
            claimed = conn.execute(
                "UPDATE worker_slots SET state='RELEASING', updated_at=now() WHERE slot_id=%s "
                "AND state='STANDBY' AND pod_name=%s AND pod_uid=%s",
                (slot["slot_id"], slot["pod_name"], slot["pod_uid"])).rowcount
        if claimed:
            self._submit_job(None, self._clean_pool_slot, slot["slot_id"], slot["pod_name"],
                             slot["pod_uid"], SlotState.RELEASING)

    def _delete_pool_pod(self, slot_id: int, name: str, uid: str | None) -> bool:
        """A same-name replacement occupies capacity but is not ours to delete."""
        try:
            pod = self.kube.get_pod(name)
            if pod is None:
                return True
            if uid is None:  # ambiguous create: verify the reservation before deleting
                if not self._matches_standby(pod, slot_id):
                    return False
            elif pod.uid != uid:
                return False
            return self._delete_and_confirm(name, pod.uid)
        except KubeUnavailable:
            return False

    @staticmethod
    def _matches_standby(pod: PodRef, slot_id: int) -> bool:
        return (pod.labels.get(LABEL_POOL) == "standby"
                and pod.labels.get(LABEL_SLOT) == str(slot_id)
                and {LABEL_ACTOR, LABEL_EPOCH, LABEL_ASSIGNMENT}.isdisjoint(pod.labels)
                and pod.labels.get("app.kubernetes.io/managed-by") == MANAGED_BY)

    def _clean_pool_slot(self, slot_id: int, name: str, uid: str | None,
                         state: SlotState) -> None:
        gone = self._delete_pool_pod(slot_id, name, uid)
        with self.db.tx() as conn:
            current = conn.execute(
                "SELECT 1 FROM worker_slots WHERE slot_id=%s AND state=%s AND pod_name=%s "
                "FOR UPDATE", (slot_id, state, name)).fetchone()
            if current:
                if gone:
                    self._free_slot(conn, slot_id)
                else:
                    conn.execute("UPDATE worker_slots SET pod_uid=%s WHERE slot_id=%s",
                                 (uid, slot_id))
                    self._quarantine_slot(conn, slot_id, "standby deletion unconfirmed")
        if state == SlotState.RELEASING:
            self._wake.set()

    def scheduler_tick(self) -> list[Allocation]:
        allocations = []
        while (alloc := self._reserve_next()) is not None:
            allocations.append(alloc)
            self._submit_job(alloc.actor_id, self._provision_and_run, alloc)
        return allocations

    def _reserve_next(self) -> Allocation | None:
        with self.db.tx() as conn:
            try:
                head = conn.execute(
                    "SELECT * FROM allocation_queue WHERE status='WAITING' "
                    "ORDER BY enqueued_at, queue_id LIMIT 1 FOR UPDATE NOWAIT").fetchone()
                if head is None:
                    return None
                actor = conn.execute(
                    "SELECT * FROM actors WHERE actor_id=%s FOR UPDATE NOWAIT",
                    (head["actor_id"],)).fetchone()
            except pg_errors.LockNotAvailable:
                return None  # strict FIFO: retry the same head on the next tick
            slot = conn.execute(
                "SELECT * FROM worker_slots WHERE state IN ('STANDBY','FREE') "
                "ORDER BY (state='STANDBY') DESC, slot_id "
                "LIMIT 1 FOR UPDATE SKIP LOCKED").fetchone()
            if slot is None:
                return None
            epoch = actor["lease_epoch"] + 1
            assignment_id = uuid.uuid4().hex[:16]
            standby = slot["state"] == SlotState.STANDBY
            pod_name = slot["pod_name"] if standby else sandbox_pod_name(actor["actor_id"], epoch)
            pod_uid = slot["pod_uid"] if standby else None
            node_name = slot["node_name"] if standby else None
            conn.execute(
                "UPDATE worker_slots SET state='RESERVED', actor_id=%s, assignment_id=%s, "
                "lease_epoch=%s, pod_name=%s, pod_uid=%s, node_name=%s, note=NULL, "
                "updated_at=now() WHERE slot_id=%s",
                (actor["actor_id"], assignment_id, epoch, pod_name, pod_uid, node_name,
                 slot["slot_id"]))
            self._set_status(conn, actor, A.RESTORING, f"reserved slot {slot['slot_id']}",
                             lease_epoch=epoch, assignment_id=assignment_id, pod_name=pod_name,
                             pod_uid=pod_uid, node_name=node_name)
            conn.execute(
                "UPDATE allocation_queue SET status='ALLOCATING', attempt=attempt+1, "
                "updated_at=clock_timestamp() WHERE queue_id=%s", (head["queue_id"],))
            waited = conn.execute("SELECT extract(epoch FROM clock_timestamp() - %s) AS s",
                                  (head["enqueued_at"],)).fetchone()["s"]
            append_event(conn, "ALLOCATION_RESERVED", actor_id=actor["actor_id"],
                         task_id=head["task_id"], epoch=epoch,
                         payload={"slot_id": slot["slot_id"], "pod_name": pod_name,
                                  "reason": head["reason"], "attempt": head["attempt"] + 1,
                                  "queue_wait_seconds": float(waited),
                                  "source": "standby" if standby else "on_demand"})
            return Allocation(head["queue_id"], actor["actor_id"], slot["slot_id"], epoch,
                              assignment_id, pod_name, head["reason"], head["attempt"] + 1,
                              head["task_id"], pod_uid)

    def _create_pod(self, alloc: Allocation) -> PodRef:
        manifest = build_sandbox_pod(self.settings, name=alloc.pod_name,
                                     actor_id=alloc.actor_id, assignment_id=alloc.assignment_id,
                                     epoch=alloc.epoch, slot_id=alloc.slot_id,
                                     exclude_nodes=tuple(sorted(self.excluded_nodes)))
        try:
            return self.kube.create_pod(manifest)
        except PodAlreadyExists:
            existing = self.kube.get_pod(alloc.pod_name)
        except KubeUnavailable:
            # Outcome unknown: look the deterministic name up instead of re-creating.
            existing = self._lookup_with_retry(alloc.pod_name)
            if existing is None:
                raise PodFailed("create failed and pod confirmed absent") from None
        if existing is None:
            raise PodFailed("pod vanished after AlreadyExists")
        if existing.labels.get(LABEL_ASSIGNMENT) != alloc.assignment_id:
            raise UnknownPodState(f"pod {alloc.pod_name} belongs to another assignment")
        return existing

    def _lookup_with_retry(self, name: str, attempts: int = 5) -> PodRef | None:
        for i in range(attempts):
            try:
                return self.kube.get_pod(name)
            except KubeUnavailable:
                time.sleep(min(2.0, 0.2 * 2**i))
        raise UnknownPodState(f"cannot determine state of pod {name}")

    def _lock_reservation(self, conn: psycopg.Connection[Any],
                          alloc: Allocation) -> dict[str, Any] | None:
        actor = self._lock_actor(conn, alloc.actor_id)
        if alloc.is_restoring(actor) and conn.execute(
                "SELECT 1 FROM worker_slots WHERE slot_id=%s AND state='RESERVED' "
                "AND actor_id=%s AND assignment_id=%s AND lease_epoch=%s AND pod_name=%s "
                "FOR UPDATE", (alloc.slot_id, alloc.actor_id, alloc.assignment_id, alloc.epoch,
                               alloc.pod_name)).fetchone():
            return actor
        append_event(conn, "STALE_ALLOCATION", actor_id=alloc.actor_id, epoch=alloc.epoch,
                     payload={"pod": alloc.pod_name})
        return None

    def _provision_and_run(self, alloc: Allocation) -> None:
        started = time.monotonic()
        pod: PodRef | None = None
        try:
            if alloc.standby_uid is not None:
                self._wake.set()
                pod = self.kube.get_pod(alloc.pod_name)
                if (pod is None or pod.uid != alloc.standby_uid or not pod.ready
                        or pod.phase != "Running" or pod.deleting or pod.node is None
                        or pod.node in self.excluded_nodes):
                    raise PodFailed("standby Pod failed lease verification")
            else:
                pod = self._create_pod(alloc)
                pod = wait_pod_ready(self.kube, alloc.pod_name,
                                     self.settings.allocation_timeout_seconds)
        except UnknownPodState as exc:
            self._allocation_failed(alloc, None, str(exc), confirmed_absent=False)
            return
        except (PodFailed, TimeoutError, KubeUnavailable) as exc:
            self._allocation_failed(alloc, pod, f"{type(exc).__name__}: {exc}")
            return
        ready_seconds = time.monotonic() - started
        if alloc.standby_uid is not None:
            try:
                self.kube.patch_pod_labels(
                    pod.name, pod.uid, lease_labels(alloc.actor_id, alloc.assignment_id,
                                                    alloc.epoch))
            except Exception as exc:  # labels are observational; the DB owns the lease
                log.warning("lease label patch failed for %s: %s", pod.name, exc)
                self.emit(alloc.actor_id, alloc.task_id, alloc.epoch, "POD_LABEL_PATCH_FAILED",
                          {"pod": pod.name, "pod_uid": pod.uid, "reason": str(exc)[:300]})

        with self.db.tx() as conn:
            actor = self._lock_reservation(conn, alloc)
            if actor is not None:
                conn.execute(
                    "UPDATE worker_slots SET pod_uid=%s, node_name=%s WHERE slot_id=%s "
                    "AND assignment_id=%s", (pod.uid, pod.node, alloc.slot_id,
                                             alloc.assignment_id))
                conn.execute("UPDATE actors SET pod_uid=%s, node_name=%s WHERE actor_id=%s",
                             (pod.uid, pod.node, alloc.actor_id))
                actor.update(pod_uid=pod.uid, node_name=pod.node)
                append_event(conn, "POD_READY", actor_id=alloc.actor_id, task_id=alloc.task_id,
                             epoch=alloc.epoch,
                             payload={"pod": pod.name, "pod_uid": pod.uid, "node": pod.node,
                                      "slot_id": alloc.slot_id,
                                      "ready_seconds": round(ready_seconds, 3)})
                # The brain restores the committed workspace/workflow into the clean Pod.
                restore_job = self._insert_job(conn, alloc.actor_id, None, alloc.epoch,
                                               "restore")
        if actor is None:
            if alloc.standby_uid is None:  # a late on-demand create may need cleanup
                self._delete_and_confirm(pod.name, pod.uid)
            return

        done = self._await_job(restore_job)
        if done is None or done["outcome"] == "stale":
            return
        if done["outcome"] != "ok":  # never run on a partially restored pod
            self._allocation_failed(alloc, pod,
                                    f"restore failed ({done['outcome']}): {done['error']}")
            return
        restore_seconds = float((done["result"] or {}).get("restore_seconds", 0.0))

        run_job = None
        with self.db.tx() as conn:
            actor = self._lock_reservation(conn, alloc)
            if actor is None:
                return
            conn.execute(
                "UPDATE worker_slots SET state='ASSIGNED', updated_at=now() "
                "WHERE slot_id=%s AND assignment_id=%s", (alloc.slot_id, alloc.assignment_id))
            conn.execute("UPDATE allocation_queue SET status='DONE', "
                         "updated_at=clock_timestamp() WHERE queue_id=%s", (alloc.queue_id,))
            append_event(conn, "WORKER_ASSIGNED", actor_id=alloc.actor_id, epoch=alloc.epoch,
                         payload={"pod": pod.name, "pod_uid": pod.uid, "node": pod.node,
                                  "slot_id": alloc.slot_id, "reason": alloc.reason,
                                  "restore_seconds": round(restore_seconds, 3),
                                  "total_seconds": round(time.monotonic() - started, 3)})
            task = conn.execute(
                "SELECT * FROM tasks WHERE actor_id=%s AND status='PENDING' FOR UPDATE",
                (alloc.actor_id,)).fetchone()
            if task:
                conn.execute(
                    "UPDATE tasks SET status='RUNNING', attempt=attempt+1, "
                    "started_at=COALESCE(started_at, clock_timestamp()) WHERE task_id=%s",
                    (task["task_id"],))
                self._set_status(conn, actor, A.RUNNING, "worker ready")
                run_job = self._insert_job(conn, alloc.actor_id, task["task_id"], alloc.epoch,
                                           "run_task")
            else:
                self._set_status(conn, actor, A.IDLE, "worker ready, no pending task")
        if run_job:
            self._kick(run_job)

    def _allocation_failed(self, alloc: Allocation, pod: PodRef | None, reason: str, *,
                           confirmed_absent: bool | None = None) -> None:
        if confirmed_absent is None:
            if alloc.standby_uid is not None:
                confirmed_absent = self._delete_pool_pod(alloc.slot_id, alloc.pod_name,
                                                         alloc.standby_uid)
            else:
                confirmed_absent = self._delete_and_confirm(alloc.pod_name,
                                                            pod.uid if pod else None)
        with self.db.tx() as conn:
            actor = self._lock_actor(conn, alloc.actor_id)
            slot = conn.execute("SELECT * FROM worker_slots WHERE slot_id=%s FOR UPDATE",
                                (alloc.slot_id,)).fetchone()
            if (slot["assignment_id"] == alloc.assignment_id and slot["lease_epoch"] == alloc.epoch
                    and slot["state"] == SlotState.RESERVED):
                if confirmed_absent:
                    self._free_slot(conn, alloc.slot_id, f"allocation failed: {reason}"[:200])
                else:
                    self._quarantine_slot(conn, alloc.slot_id,
                                          f"pod state unknown: {reason}"[:200])
            append_event(conn, "ALLOCATION_FAILED", actor_id=alloc.actor_id,
                         task_id=alloc.task_id, epoch=alloc.epoch,
                         payload={"reason": reason[:500], "attempt": alloc.attempt,
                                  "pod_cleanup_confirmed": confirmed_absent})
            if not alloc.is_restoring(actor):
                return
            self._set_status(conn, actor, A.RECOVERING, "allocation failed",
                             assignment_id=None, pod_name=None, pod_uid=None, node_name=None)
            if alloc.attempt < self.max_allocation_attempts:
                conn.execute("UPDATE allocation_queue SET status='WAITING', "
                             "updated_at=clock_timestamp() WHERE queue_id=%s", (alloc.queue_id,))
                self._set_status(conn, actor, A.QUEUED, "retry allocation")
            else:
                conn.execute("UPDATE allocation_queue SET status='FAILED', "
                             "updated_at=clock_timestamp() WHERE queue_id=%s", (alloc.queue_id,))
                conn.execute(
                    "UPDATE tasks SET status='FAILED', error=%s, completed_at=clock_timestamp() "
                    "WHERE actor_id=%s AND status IN ('PENDING','RUNNING')",
                    (f"allocation failed: {reason}"[:1000], alloc.actor_id))
                self._set_status(conn, actor, A.FAILED, "allocation attempts exhausted")

    def _delete_and_confirm(self, name: str, uid: str | None,
                            timeout: float | None = None, node: str | None = None) -> bool:
        try:
            self.kube.delete_pod(name, uid)
        except KubeUnavailable:
            return False
        # A same-name replacement still consumes physical capacity. If the Pod's Node is
        # confirmed failed meanwhile, stop waiting: unconfirmed, so the slot is quarantined.
        return wait_pod_gone(self.kube, name, None,
                             self.delete_confirm_timeout if timeout is None else timeout,
                             give_up=(lambda: node in self.excluded_nodes) if node else None)

    def exclude_node(self, node: str) -> None:
        self.excluded_nodes.add(node)
        with self.db.tx() as conn:
            slots = conn.execute("SELECT * FROM worker_slots WHERE state='STANDBY' "
                                 "AND node_name=%s", (node,)).fetchall()
        for slot in slots:
            self._retire_standby(slot)

    def include_node(self, node: str) -> None:
        self.excluded_nodes.discard(node)

    def submit_lost(self, actor_id: str, epoch: int, reason: str, *, gone: bool,
                    confirm_timeout: float | None = None) -> None:
        key = (actor_id, epoch)
        if key in self._lost_pending:
            return
        self._lost_pending.add(key)
        self._submit_job(actor_id, self._handle_lost, actor_id, epoch, reason, gone,
                         confirm_timeout)

    # ------------------------------------------------------------------ task execution

    @staticmethod
    def _insert_job(conn: psycopg.Connection[Any], actor_id: str, task_id: str | None,
                    epoch: int, kind: str) -> int:
        """Queue brain work inside the caller's transaction (published on commit)."""
        job_id = conn.execute(
            "INSERT INTO brain_jobs (actor_id, task_id, epoch, kind) VALUES (%s,%s,%s,%s) "
            "RETURNING job_id", (actor_id, task_id, epoch, kind)).fetchone()["job_id"]
        conn.execute("NOTIFY kubeagent_jobs")
        return job_id

    @staticmethod
    def _retire_jobs(conn: psycopg.Connection[Any], actor_id: str, below_epoch: int) -> None:
        """Fencing: jobs of older epochs are closed; a late brain write-back finds no row."""
        conn.execute(
            "UPDATE brain_jobs SET status='DONE', outcome=COALESCE(outcome, 'stale'), "
            "error=COALESCE(error, 'assignment fenced'), "
            "finished_at=COALESCE(finished_at, clock_timestamp()), "
            "processed_at=clock_timestamp() "
            "WHERE actor_id=%s AND processed_at IS NULL AND epoch < %s",
            (actor_id, below_epoch))

    def _brain_inline(self) -> bool:
        return self.brain is not None and not self.brain.running

    def _kick(self, job_id: int) -> None:
        """Embedded brain not started (tests driving ticks): execute and apply now."""
        if not self._brain_inline():
            return
        with self.db.tx() as conn:
            actor_id = conn.execute("SELECT actor_id FROM brain_jobs WHERE job_id=%s",
                                    (job_id,)).fetchone()["actor_id"]

        def run() -> None:
            self.brain.run_job(job_id)
            self.jobs_tick()

        self._submit_job(actor_id, run)

    def _claim_result(self, job_id: int) -> dict[str, Any] | None:
        """Take responsibility for applying a finished job (exactly once)."""
        with self.db.tx() as conn:
            return conn.execute(
                "UPDATE brain_jobs SET processed_at=clock_timestamp() WHERE job_id=%s "
                "AND status='DONE' AND processed_at IS NULL RETURNING *", (job_id,)).fetchone()

    def _await_job(self, job_id: int, poll: float = 0.05) -> dict[str, Any] | None:
        """Wait for a restore/checkpoint job and claim its result.

        Returns the finished row, a ``stale`` row if the assignment was fenced meanwhile,
        or None when the controller stops.
        """
        if self._brain_inline():
            self.brain.run_job(job_id)
        while not self._stop.is_set():
            with self.db.tx() as conn:
                row = conn.execute(
                    "SELECT j.*, a.lease_epoch AS actor_epoch FROM brain_jobs j "
                    "JOIN actors a USING (actor_id) WHERE j.job_id=%s", (job_id,)).fetchone()
            if row["status"] == "DONE":
                claimed = self._claim_result(job_id)
                return claimed if claimed is not None else {**row, "outcome": "stale"}
            if row["status"] == "READY" and row["actor_epoch"] != row["epoch"]:
                with self.db.tx() as conn:
                    self._retire_jobs(conn, row["actor_id"], row["actor_epoch"])
                return {**row, "outcome": "stale"}
            self._stop.wait(poll)
        return None

    def jobs_tick(self) -> None:
        """Apply finished run_task jobs; expire brain leases; close stale READY jobs."""
        with self.db.tx() as conn:
            expired = conn.execute(
                "UPDATE brain_jobs SET status='DONE', outcome='lease_expired', "
                "error='brain lease expired', finished_at=clock_timestamp(), "
                "processed_at=CASE WHEN kind='run_task' THEN clock_timestamp() END "
                "WHERE status='CLAIMED' AND lease_expires_at < clock_timestamp() "
                "RETURNING *").fetchall()
            for row in expired:
                append_event(conn, "BRAIN_LEASE_EXPIRED", actor_id=row["actor_id"],
                             task_id=row["task_id"], epoch=row["epoch"],
                             payload={"job_id": row["job_id"], "kind": row["kind"],
                                      "brain": row["claimed_by"]})
            conn.execute(
                "UPDATE brain_jobs j SET status='DONE', outcome='stale', "
                "error='assignment fenced', finished_at=clock_timestamp(), "
                "processed_at=CASE WHEN j.kind='run_task' THEN clock_timestamp() END "
                "FROM actors a WHERE a.actor_id=j.actor_id AND j.status='READY' "
                "AND a.lease_epoch <> j.epoch")
            done = conn.execute(
                "UPDATE brain_jobs SET processed_at=clock_timestamp() WHERE kind='run_task' "
                "AND status='DONE' AND processed_at IS NULL RETURNING *").fetchall()
        for row in expired:
            if row["kind"] == "run_task":
                self._submit_job(row["actor_id"], self._apply_run_task, row)
        for row in done:
            self._submit_job(row["actor_id"], self._apply_run_task, row)

    def _apply_run_task(self, row: dict[str, Any]) -> None:
        actor_id, task_id, epoch = row["actor_id"], row["task_id"], row["epoch"]
        outcome, result, error = row["outcome"], row["result"] or {}, row["error"]
        if outcome in ("ok", "failed"):
            self._finish_task(actor_id, task_id, epoch, TaskOutcome(
                bool(result.get("success")), result.get("result") or {}, result.get("error")))
        elif outcome == "sandbox_lost":
            self.on_sandbox_lost(actor_id, epoch, f"sandbox lost during task: {error}")
        elif outcome == "lease_expired":
            self.on_sandbox_lost(actor_id, epoch, "brain lease expired")
        elif outcome == "stale":
            self.emit(actor_id, task_id, epoch, "STALE_RESULT_REJECTED",
                      {"stage": "runner fenced"})
        else:
            self._finish_task(actor_id, task_id, epoch,
                              TaskOutcome(False, {}, f"runner error: {error}"))

    def _finish_task(self, actor_id: str, task_id: str, epoch: int,
                     outcome: TaskOutcome) -> None:
        with self.db.tx() as conn:
            actor = self._lock_actor(conn, actor_id)
            if actor["lease_epoch"] != epoch or actor["status"] != A.RUNNING:
                append_event(conn, "STALE_RESULT_REJECTED", actor_id=actor_id, task_id=task_id,
                             epoch=epoch, payload={"current_epoch": actor["lease_epoch"],
                                                   "status": actor["status"]})
                return
            status = TaskStatus.SUCCEEDED if outcome.success else TaskStatus.FAILED
            # File contents of a workspace edit are not kept once it has finished.
            conn.execute(
                "UPDATE tasks SET status=%s, result=%s, error=%s, completed_at=clock_timestamp(),"
                " payload=CASE WHEN kind='files' THEN NULL ELSE payload END"
                " WHERE task_id=%s AND status='RUNNING'",
                (status.value, jsonb(outcome.result), outcome.error, task_id))
            append_event(conn, f"TASK_{status.value}", actor_id=actor_id, task_id=task_id,
                         epoch=epoch, payload={"error": (outcome.error or "")[:500]})
            self._set_status(conn, actor, A.IDLE, "task complete", recovery_attempts=0)

    # ------------------------------------------------------------------ suspend / release

    def suspend_actor(self, actor_id: str, reason: str = "explicit release", *,
                      idle_since: datetime | None = None) -> bool:
        """IDLE -> CHECKPOINTING -> SUSPENDED; deletes the Pod and frees the slot.

        Returns False if the actor is not idle (e.g. a new task won the race), or if the
        controller is stopped: the checkpoint job would never be awaited, so the Actor is
        left untouched (IDLE, Pod kept) for the next startup reconcile.
        """
        if self._stop.is_set():
            log.warning("suspend of %s refused: controller stopped", actor_id)
            return False
        with self.db.tx() as conn:
            actor = self._lock_actor(conn, actor_id)
            active = conn.execute(
                "SELECT 1 FROM tasks WHERE actor_id=%s AND status IN ('PENDING','RUNNING')",
                (actor_id,)).fetchone()
            if actor["status"] != A.IDLE or active:
                return False
            epoch = actor["lease_epoch"]
            if idle_since is not None:
                waiting = self._waiting_without_capacity(conn)
                if not waiting or actor["idle_since"] != idle_since:
                    return False
                elapsed = conn.execute("SELECT EXTRACT(EPOCH FROM clock_timestamp() - "
                                       "%s::timestamptz) AS s", (idle_since,)).fetchone()["s"]
                append_event(conn, "IDLE_RECLAIM_EARLY", actor_id=actor_id, epoch=epoch,
                             payload={"waiting": waiting, "idle_seconds": round(float(elapsed), 3)})
            started = time.monotonic()
            self._set_status(conn, actor, A.CHECKPOINTING, reason)
            conn.execute("UPDATE worker_slots SET state='RELEASING', updated_at=now() "
                         "WHERE actor_id=%s", (actor_id,))
            checkpoint_job = self._insert_job(conn, actor_id, None, epoch, "checkpoint")
        done = self._await_job(checkpoint_job)
        if done is None or done["outcome"] == "stale":
            return False
        if done["outcome"] != "ok":
            error = done["error"] or done["outcome"]
            log.warning("checkpoint before suspend failed for %s: %s", actor_id, error)
            self.emit(actor_id, None, epoch, "SUSPEND_CHECKPOINT_FAILED",
                      {"reason": f"{done['outcome']}: {error}"[:500]})
            self.on_sandbox_lost(actor_id, epoch, f"checkpoint failed before suspend: {error}",
                                 from_checkpointing=True)
            return False
        confirmed = self._delete_and_confirm(actor["pod_name"], actor["pod_uid"])
        requeue = False
        with self.db.tx() as conn:
            actor = self._lock_actor(conn, actor_id)
            if actor["lease_epoch"] != epoch or actor["status"] != A.CHECKPOINTING:
                return False
            slot = conn.execute("SELECT slot_id FROM worker_slots WHERE actor_id=%s FOR UPDATE",
                                (actor_id,)).fetchone()
            if slot:
                if confirmed:
                    self._free_slot(conn, slot["slot_id"])
                else:
                    self._quarantine_slot(conn, slot["slot_id"],
                                          f"suspend: deletion of {actor['pod_name']} unconfirmed")
            self._set_status(conn, actor, A.SUSPENDED, reason, assignment_id=None,
                             pod_name=None, pod_uid=None, node_name=None)
            append_event(conn, "ACTOR_SUSPENDED", actor_id=actor_id, epoch=epoch,
                         payload={"pod_deleted_confirmed": confirmed, "reason": reason,
                                  "pod": actor["pod_name"], "pod_uid": actor["pod_uid"],
                                  "suspend_seconds": round(time.monotonic() - started, 3)})
            pending = conn.execute(
                "SELECT task_id FROM tasks WHERE actor_id=%s AND status='PENDING'",
                (actor_id,)).fetchone()
            if pending:  # request arrived while checkpointing: resume it now
                self._enqueue(conn, actor, pending["task_id"], QueueReason.RESUME)
                requeue = True
        if requeue:
            self._wake.set()
        return True

    # ------------------------------------------------------------------ failures

    def on_sandbox_lost(self, actor_id: str, epoch: int, reason: str, *,
                        from_checkpointing: bool = False, pod_confirmed_gone: bool = False,
                        confirm_timeout: float | None = None) -> None:
        """Fence the old assignment and recover from the last committed state.

        Increments the lease epoch so any late result/commit from the old worker is
        rejected. The old slot is freed only if the old Pod is confirmed gone.
        """
        with self.db.tx() as conn:
            actor = self._lock_actor(conn, actor_id)
            if actor["lease_epoch"] != epoch or actor["status"] not in HOLDS_WORKER:
                return
            pod_name, pod_uid = actor["pod_name"], actor["pod_uid"]
            node_name = actor["node_name"]
            assignment_id = actor["assignment_id"]
            if actor["status"] == A.RESTORING:
                conn.execute("UPDATE allocation_queue SET status='CANCELLED', "
                             "updated_at=clock_timestamp() WHERE actor_id=%s "
                             "AND status='ALLOCATING'", (actor_id,))
            # Fence first: new epoch, old worker can no longer commit.
            self._set_status(conn, actor, A.RECOVERING, reason[:200],
                             lease_epoch=epoch + 1, assignment_id=None)
            self._retire_jobs(conn, actor_id, epoch + 1)
            append_event(conn, "ACTOR_FENCED", actor_id=actor_id, epoch=epoch + 1,
                         payload={"old_epoch": epoch, "pod": pod_name, "reason": reason[:500]})
            slot = conn.execute("SELECT slot_id FROM worker_slots WHERE actor_id=%s FOR UPDATE",
                                (actor_id,)).fetchone()
            if slot:
                conn.execute("UPDATE worker_slots SET state='RELEASING', actor_id=NULL, "
                             "note=%s, updated_at=now() WHERE slot_id=%s",
                             (f"fenced: {reason}"[:200], slot["slot_id"]))
        confirmed = pod_confirmed_gone or (
            pod_name is not None and self._delete_and_confirm(pod_name, pod_uid,
                                                              confirm_timeout, node_name))
        requeue = False
        with self.db.tx() as conn:
            actor = self._lock_actor(conn, actor_id)
            if actor["status"] != A.RECOVERING or actor["lease_epoch"] != epoch + 1:
                return
            if slot and conn.execute(
                    "SELECT 1 FROM worker_slots WHERE slot_id=%s AND state='RELEASING' "
                    "AND lease_epoch=%s AND assignment_id=%s FOR UPDATE",
                    (slot["slot_id"], epoch, assignment_id)).fetchone():
                if confirmed:
                    self._free_slot(conn, slot["slot_id"], "released after failure")
                else:
                    self._quarantine_slot(conn, slot["slot_id"],
                                          f"old pod {pod_name} not confirmed stopped")
            active = conn.execute(
                "SELECT task_id FROM tasks WHERE actor_id=%s AND status IN ('PENDING','RUNNING')"
                " FOR UPDATE", (actor_id,)).fetchone()
            attempts = actor["recovery_attempts"]
            if active and attempts >= self.settings.recovery_retry_limit:
                conn.execute(
                    "UPDATE tasks SET status='FAILED', error=%s, completed_at=clock_timestamp()"
                    " WHERE task_id=%s", ("recovery retry limit reached", active["task_id"]))
                self._set_status(conn, actor, A.FAILED, "recovery retry limit reached",
                                 pod_name=None, pod_uid=None, node_name=None)
            elif active:
                conn.execute("UPDATE tasks SET status='PENDING' WHERE task_id=%s",
                             (active["task_id"],))
                actor["recovery_attempts"] = attempts + 1
                conn.execute("UPDATE actors SET recovery_attempts=%s, pod_name=NULL, "
                             "pod_uid=NULL, node_name=NULL WHERE actor_id=%s",
                             (attempts + 1, actor_id))
                self._set_status(conn, actor, A.QUEUED, "recovery")
                conn.execute(
                    "INSERT INTO allocation_queue (actor_id, task_id, reason) "
                    "VALUES (%s,%s,'RECOVERY')", (actor_id, active["task_id"]))
                append_event(conn, "ACTOR_QUEUED", actor_id=actor_id,
                             task_id=active["task_id"],
                             payload={"reason": "RECOVERY", "recovery_attempt": attempts + 1})
                requeue = True
            else:
                self._set_status(conn, actor, A.SUSPENDED, "no active task; released",
                                 pod_name=None, pod_uid=None, node_name=None)
        if requeue:
            self._wake.set()

    def quarantine_tick(self) -> None:
        """Re-check quarantined slots; free them only once the old Pod is confirmed gone."""
        with self.db.tx() as conn:
            rows = conn.execute("SELECT slot_id, pod_name, pod_uid FROM worker_slots "
                                "WHERE state='QUARANTINED'").fetchall()
        for row in rows:
            name, uid = row["pod_name"], row["pod_uid"]
            if name is None:
                gone = True
            else:
                try:
                    pod = self.kube.get_pod(name)
                except KubeUnavailable:
                    continue
                gone = pod is None
                if pod and not pod.deleting and (uid == pod.uid or uid is None):
                    if (uid is None and name.startswith("ka-standby-")
                            and not self._matches_standby(pod, row["slot_id"])):
                        continue
                    try:
                        self.kube.delete_pod(name, pod.uid)
                    except KubeUnavailable:
                        pass
            if gone:
                released = False
                with self.db.tx() as conn:
                    cur = conn.execute("SELECT state, pod_name FROM worker_slots WHERE "
                                       "slot_id=%s FOR UPDATE", (row["slot_id"],)).fetchone()
                    if cur["state"] == SlotState.QUARANTINED and cur["pod_name"] == name:
                        self._free_slot(conn, row["slot_id"], "quarantine cleared")
                        append_event(conn, "SLOT_RELEASED", payload={
                            "slot_id": row["slot_id"], "pod": name, "after": "quarantine"})
                        released = True
                if released:
                    log.info("SLOT_RELEASED slot %s: old pod %s is gone", row["slot_id"], name)
                self._wake.set()

    # ------------------------------------------------------------------ startup

    def startup_reconcile(self) -> dict[str, int]:
        """Minimal fail-closed start-up check (full restart reconciliation is deferred).

        In-memory work does not survive a controller restart, so every Pod still owned by a
        slot is deleted and its Actor is recovered from committed state. Unknown managed Pods
        are deleted; if their removal cannot be confirmed, a free slot is quarantined so the
        physical sandbox count never exceeds the configured capacity.
        """
        stats = {"pods_deleted": 0, "actors_recovered": 0, "slots_quarantined": 0}
        pods = {p.name: p for p in self.kube.list_managed_pods()}  # raises -> refuse start
        with self.db.tx() as conn:
            slots = conn.execute("SELECT * FROM worker_slots ORDER BY slot_id").fetchall()
            actors = conn.execute("SELECT * FROM actors").fetchall()
            conn.execute("UPDATE allocation_queue SET status='WAITING' "
                         "WHERE status='ALLOCATING'")
            # Continuations of unapplied brain jobs lived in the previous process; their
            # Actors are fenced and recovered below, so the jobs are closed as stale.
            conn.execute(
                "UPDATE brain_jobs SET status='DONE', outcome=COALESCE(outcome, 'stale'), "
                "error=COALESCE(error, 'coordinator restart'), "
                "finished_at=COALESCE(finished_at, clock_timestamp()), "
                "processed_at=clock_timestamp() WHERE processed_at IS NULL")
        known = {s["pod_name"] for s in slots if s["pod_name"]}
        for actor in actors:
            if actor["status"] in HOLDS_WORKER or actor["status"] == A.RECOVERING:
                with self.db.tx() as conn:
                    a = self._lock_actor(conn, actor["actor_id"])
                    conn.execute("UPDATE actors SET lease_epoch=lease_epoch+1 "
                                 "WHERE actor_id=%s", (a["actor_id"],))
                    a["lease_epoch"] += 1
                    if a["status"] != A.RECOVERING:
                        self._set_status(conn, a, A.RECOVERING, "controller restart")
                    active = conn.execute(
                        "SELECT task_id FROM tasks WHERE actor_id=%s AND status IN "
                        "('PENDING','RUNNING')", (a["actor_id"],)).fetchone()
                    conn.execute("UPDATE worker_slots SET state='RELEASING', actor_id=NULL "
                                 "WHERE actor_id=%s", (a["actor_id"],))
                    if active:
                        conn.execute("UPDATE tasks SET status='PENDING' WHERE task_id=%s",
                                     (active["task_id"],))
                        self._set_status(conn, a, A.QUEUED, "restart recovery",
                                         pod_name=None, pod_uid=None, node_name=None,
                                         assignment_id=None)
                        conn.execute(
                            "INSERT INTO allocation_queue (actor_id, task_id, reason) "
                            "VALUES (%s,%s,'RECOVERY') ON CONFLICT DO NOTHING",
                            (a["actor_id"], active["task_id"]))
                    else:
                        self._set_status(conn, a, A.SUSPENDED, "restart; no active task",
                                         pod_name=None, pod_uid=None, node_name=None,
                                         assignment_id=None)
                stats["actors_recovered"] += 1
        for slot in slots:
            if slot["state"] == SlotState.FREE:
                continue
            confirmed = True
            pod = None
            if slot["pod_name"]:
                pod = pods.get(slot["pod_name"])
                if pod is not None:
                    # Startup also removes unknown managed Pods (including replacements).
                    confirmed = self._delete_and_confirm(pod.name, pod.uid)
                    stats["pods_deleted"] += int(confirmed)
                else:
                    # A label selector can miss a Pod. Only a direct 404 confirms absence.
                    confirmed = wait_pod_gone(self.kube, slot["pod_name"], None, timeout=0)
            with self.db.tx() as conn:
                if confirmed:
                    self._free_slot(conn, slot["slot_id"], "startup reconcile")
                else:
                    if pod is not None:
                        conn.execute("UPDATE worker_slots SET pod_uid=%s WHERE slot_id=%s",
                                     (pod.uid, slot["slot_id"]))
                    self._quarantine_slot(conn, slot["slot_id"], "startup: pod not confirmed")
                    stats["slots_quarantined"] += 1
        for name, pod in pods.items():
            if name in known:
                continue
            if self._delete_and_confirm(name, pod.uid):
                stats["pods_deleted"] += 1
            else:
                with self.db.tx() as conn:
                    free = conn.execute("SELECT slot_id FROM worker_slots WHERE state='FREE' "
                                        "ORDER BY slot_id DESC LIMIT 1 FOR UPDATE").fetchone()
                    if free:
                        conn.execute("UPDATE worker_slots SET state='QUARANTINED', pod_name=%s,"
                                     " pod_uid=%s, note='unknown pod at startup' "
                                     "WHERE slot_id=%s", (name, pod.uid, free["slot_id"]))
                        stats["slots_quarantined"] += 1
                    else:
                        raise CapacityError(f"no slot available to quarantine unknown pod {name}")
        with self.db.tx() as conn:
            append_event(conn, "CONTROLLER_STARTED", payload=stats)
        return stats


class _Sql:
    def __init__(self, sql: str) -> None:
        self.sql = sql


def _now_sql() -> _Sql:
    return _Sql("clock_timestamp()")
