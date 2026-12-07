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
"""

from __future__ import annotations

import logging
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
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
    LABEL_ASSIGNMENT,
    KubeClient,
    KubeUnavailable,
    PodAlreadyExists,
    PodFailed,
    PodRef,
    build_sandbox_pod,
    sandbox_pod_name,
    wait_pod_gone,
    wait_pod_ready,
)
from kubeagent.runtime.runner import (
    NoopLifecycle,
    SandboxLost,
    StaleAssignment,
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
        self._inflight: set[str] = set()
        self._inflight_lock = threading.Lock()
        self._pod_check = threading.Event()  # set by the Pod watch to force a relist
        self._last_relist = 0.0
        self._api_down = False
        self._lost_pending: set[tuple[str, int]] = set()
        self._watch_thread: threading.Thread | None = None
        self.excluded_nodes: set[str] = set()  # suspect/failed nodes: no new placements
        from kubeagent.runtime.health import NodeHealthMonitor

        self.health = NodeHealthMonitor(self)
        self.tick_hooks: list[Any] = []  # extra periodic work (idle monitor, failure detector)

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
                dispatch = (actor_id, task_id, actor["lease_epoch"])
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
            self._submit_job(dispatch[0], self._run_task, *dispatch)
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

    def stop(self, wait: bool = True) -> None:
        self._stop.set()
        self._wake.set()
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
        self.scheduler_tick()
        self.quarantine_tick()
        self.pod_monitor_tick()
        self.idle_tick()
        for hook in self.tick_hooks:
            hook()

    def _submit_job(self, actor_id: str, fn: Any, *args: Any) -> None:
        with self._inflight_lock:
            self._inflight.add(actor_id)

        def job() -> None:
            try:
                fn(*args)
            except Exception:
                log.exception("job for %s failed", actor_id)
            finally:
                with self._inflight_lock:
                    self._inflight.discard(actor_id)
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
        if not actors:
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
        lost = []
        for actor in actors:
            key = (actor["actor_id"], actor["lease_epoch"])
            if key in self._lost_pending:
                continue
            pod = pods.get(actor["pod_name"])
            gone = False
            if pod is None or pod.uid != actor["pod_uid"]:
                try:  # confirm with a direct read before declaring the Pod gone
                    current = self.kube.get_pod(actor["pod_name"])
                except KubeUnavailable:
                    continue
                if current is not None and current.uid == actor["pod_uid"]:
                    pod = current
                else:
                    gone = True
            reason = None
            if gone:
                reason = "pod deleted"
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
                "SELECT actor_id, EXTRACT(EPOCH FROM clock_timestamp() - idle_since) AS idle "
                "FROM actors WHERE status='IDLE' AND idle_since <= clock_timestamp() - "
                "make_interval(secs => %s) ORDER BY idle_since",
                (self.settings.idle_timeout_seconds,)).fetchall()
        due = [r for r in rows if r["actor_id"] not in busy]
        for row in due:
            self.emit(row["actor_id"], None, None, "IDLE_TIMEOUT",
                      {"idle_seconds": round(float(row["idle"]), 3),
                       "timeout_seconds": self.settings.idle_timeout_seconds})
            self._submit_job(row["actor_id"], self.suspend_actor, row["actor_id"],
                             "idle timeout")
        return [r["actor_id"] for r in due]

    def busy_actors(self) -> set[str]:
        with self._inflight_lock:
            return set(self._inflight)

    # ------------------------------------------------------------------ scheduling

    def scheduler_tick(self) -> list[Allocation]:
        allocations = []
        while (alloc := self._reserve_next()) is not None:
            allocations.append(alloc)
            self._submit_job(alloc.actor_id, self._provision_and_run, alloc)
        return allocations

    def _reserve_next(self) -> Allocation | None:
        with self.db.tx() as conn:
            head = conn.execute(
                "SELECT * FROM allocation_queue WHERE status='WAITING' "
                "ORDER BY enqueued_at, queue_id LIMIT 1 FOR UPDATE SKIP LOCKED").fetchone()
            if head is None:
                return None
            try:
                actor = conn.execute(
                    "SELECT * FROM actors WHERE actor_id=%s FOR UPDATE NOWAIT",
                    (head["actor_id"],)).fetchone()
            except pg_errors.LockNotAvailable:
                return None  # strict FIFO: retry the same head on the next tick
            slot = conn.execute(
                "SELECT * FROM worker_slots WHERE state='FREE' ORDER BY slot_id "
                "LIMIT 1 FOR UPDATE SKIP LOCKED").fetchone()
            if slot is None:
                return None
            epoch = actor["lease_epoch"] + 1
            assignment_id = uuid.uuid4().hex[:16]
            pod_name = sandbox_pod_name(actor["actor_id"], epoch)
            conn.execute(
                "UPDATE worker_slots SET state='RESERVED', actor_id=%s, assignment_id=%s, "
                "lease_epoch=%s, pod_name=%s, pod_uid=NULL, node_name=NULL, note=NULL, "
                "updated_at=now() WHERE slot_id=%s",
                (actor["actor_id"], assignment_id, epoch, pod_name, slot["slot_id"]))
            self._set_status(conn, actor, A.RESTORING, f"reserved slot {slot['slot_id']}",
                             lease_epoch=epoch, assignment_id=assignment_id, pod_name=pod_name,
                             pod_uid=None, node_name=None)
            conn.execute(
                "UPDATE allocation_queue SET status='ALLOCATING', attempt=attempt+1, "
                "updated_at=clock_timestamp() WHERE queue_id=%s", (head["queue_id"],))
            waited = conn.execute("SELECT extract(epoch FROM clock_timestamp() - %s) AS s",
                                  (head["enqueued_at"],)).fetchone()["s"]
            append_event(conn, "ALLOCATION_RESERVED", actor_id=actor["actor_id"],
                         task_id=head["task_id"], epoch=epoch,
                         payload={"slot_id": slot["slot_id"], "pod_name": pod_name,
                                  "reason": head["reason"], "attempt": head["attempt"] + 1,
                                  "queue_wait_seconds": float(waited)})
            return Allocation(head["queue_id"], actor["actor_id"], slot["slot_id"], epoch,
                              assignment_id, pod_name, head["reason"], head["attempt"] + 1,
                              head["task_id"])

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

    def _provision_and_run(self, alloc: Allocation) -> None:
        started = time.monotonic()
        pod: PodRef | None = None
        try:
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

        with self.db.tx() as conn:
            actor = self._lock_actor(conn, alloc.actor_id)
            if actor["lease_epoch"] != alloc.epoch or actor["status"] != A.RESTORING:
                append_event(conn, "STALE_ALLOCATION", actor_id=alloc.actor_id,
                             epoch=alloc.epoch, payload={"pod": pod.name})
                stale = True
            else:
                stale = False
                conn.execute(
                    "UPDATE worker_slots SET pod_uid=%s, node_name=%s WHERE slot_id=%s "
                    "AND assignment_id=%s", (pod.uid, pod.node, alloc.slot_id,
                                             alloc.assignment_id))
                conn.execute("UPDATE actors SET pod_uid=%s, node_name=%s WHERE actor_id=%s",
                             (pod.uid, pod.node, alloc.actor_id))
                actor.update(pod_uid=pod.uid, node_name=pod.node)
                append_event(conn, "POD_READY", actor_id=alloc.actor_id, epoch=alloc.epoch,
                             payload={"pod": pod.name, "pod_uid": pod.uid, "node": pod.node,
                                      "slot_id": alloc.slot_id,
                                      "ready_seconds": round(ready_seconds, 3)})
        if stale:
            self._delete_and_confirm(pod.name, pod.uid)
            return

        # Restore committed workspace/workflow into the clean Pod (P4; no-op before).
        try:
            restore_started = time.monotonic()
            self.lifecycle.restore(self._context(actor, None))
            restore_seconds = time.monotonic() - restore_started
        except StaleAssignment:
            return
        except Exception as exc:  # restore failure: never run on a partially restored pod
            log.exception("restore failed for %s", alloc.actor_id)
            self._allocation_failed(alloc, pod, f"restore failed: {exc}")
            return

        task = None
        with self.db.tx() as conn:
            actor = self._lock_actor(conn, alloc.actor_id)
            if actor["lease_epoch"] != alloc.epoch or actor["status"] != A.RESTORING:
                append_event(conn, "STALE_ALLOCATION", actor_id=alloc.actor_id,
                             epoch=alloc.epoch, payload={"pod": pod.name})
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
            else:
                self._set_status(conn, actor, A.IDLE, "worker ready, no pending task")
        if task:
            self._run_task(alloc.actor_id, task["task_id"], alloc.epoch)

    def _allocation_failed(self, alloc: Allocation, pod: PodRef | None, reason: str, *,
                           confirmed_absent: bool | None = None) -> None:
        if confirmed_absent is None:
            confirmed_absent = self._delete_and_confirm(alloc.pod_name, pod.uid if pod else None)
        with self.db.tx() as conn:
            actor = self._lock_actor(conn, alloc.actor_id)
            slot = conn.execute("SELECT * FROM worker_slots WHERE slot_id=%s FOR UPDATE",
                                (alloc.slot_id,)).fetchone()
            if slot["assignment_id"] == alloc.assignment_id:
                if confirmed_absent:
                    self._free_slot(conn, alloc.slot_id, f"allocation failed: {reason}"[:200])
                else:
                    self._quarantine_slot(conn, alloc.slot_id,
                                          f"pod state unknown: {reason}"[:200])
            append_event(conn, "ALLOCATION_FAILED", actor_id=alloc.actor_id,
                         task_id=alloc.task_id, epoch=alloc.epoch,
                         payload={"reason": reason[:500], "attempt": alloc.attempt,
                                  "pod_cleanup_confirmed": confirmed_absent})
            if actor["lease_epoch"] != alloc.epoch or actor["status"] != A.RESTORING:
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
                            timeout: float | None = None) -> bool:
        try:
            self.kube.delete_pod(name, uid)
        except KubeUnavailable:
            return False
        return wait_pod_gone(self.kube, name, uid,
                             self.delete_confirm_timeout if timeout is None else timeout)

    def exclude_node(self, node: str) -> None:
        self.excluded_nodes.add(node)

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

    def _run_task(self, actor_id: str, task_id: str, epoch: int) -> None:
        with self.db.tx() as conn:
            actor = conn.execute("SELECT * FROM actors WHERE actor_id=%s",
                                 (actor_id,)).fetchone()
            task = conn.execute("SELECT * FROM tasks WHERE task_id=%s", (task_id,)).fetchone()
            append_event(conn, "TASK_STARTED", actor_id=actor_id, task_id=task_id, epoch=epoch,
                         payload={"pod": actor["pod_name"], "node": actor["node_name"],
                                  "attempt": task["attempt"]})
        if actor["lease_epoch"] != epoch:
            return
        ctx = self._context(actor, task)
        try:
            outcome = self.runner.run(ctx)
        except StaleAssignment:
            self.emit(actor_id, task_id, epoch, "STALE_RESULT_REJECTED",
                      {"stage": "runner fenced"})
            return
        except SandboxLost as exc:
            self.on_sandbox_lost(actor_id, epoch, f"sandbox lost during task: {exc}")
            return
        except Exception as exc:
            log.exception("runner crashed for %s", actor_id)
            outcome = TaskOutcome(False, {}, f"runner error: {type(exc).__name__}: {exc}")
        self._finish_task(actor_id, task_id, epoch, outcome)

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

    def suspend_actor(self, actor_id: str, reason: str = "explicit release") -> bool:
        """IDLE -> CHECKPOINTING -> SUSPENDED; deletes the Pod and frees the slot.

        Returns False if the actor is not idle (e.g. a new task won the race).
        """
        with self.db.tx() as conn:
            actor = self._lock_actor(conn, actor_id)
            active = conn.execute(
                "SELECT 1 FROM tasks WHERE actor_id=%s AND status IN ('PENDING','RUNNING')",
                (actor_id,)).fetchone()
            if actor["status"] != A.IDLE or active:
                return False
            epoch = actor["lease_epoch"]
            started = time.monotonic()
            self._set_status(conn, actor, A.CHECKPOINTING, reason)
            conn.execute("UPDATE worker_slots SET state='RELEASING', updated_at=now() "
                         "WHERE actor_id=%s", (actor_id,))
        try:
            self.lifecycle.before_suspend(self._context(actor, None))
        except Exception as exc:
            log.exception("checkpoint before suspend failed for %s", actor_id)
            self.emit(actor_id, None, epoch, "SUSPEND_CHECKPOINT_FAILED",
                      {"reason": f"{type(exc).__name__}: {exc}"[:500]})
            self.on_sandbox_lost(actor_id, epoch, f"checkpoint failed before suspend: {exc}",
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
            # Fence first: new epoch, old worker can no longer commit.
            self._set_status(conn, actor, A.RECOVERING, reason[:200],
                             lease_epoch=epoch + 1, assignment_id=None)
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
                                                              confirm_timeout))
        requeue = False
        with self.db.tx() as conn:
            if slot:
                if confirmed:
                    self._free_slot(conn, slot["slot_id"], "released after failure")
                else:
                    self._quarantine_slot(conn, slot["slot_id"],
                                          f"old pod {pod_name} not confirmed stopped")
            actor = self._lock_actor(conn, actor_id)
            if actor["status"] != A.RECOVERING or actor["lease_epoch"] != epoch + 1:
                return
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
                gone = pod is None or (uid is not None and pod.uid != uid)
                if not gone and not pod.deleting:  # type: ignore[union-attr]
                    try:
                        self.kube.delete_pod(name, uid)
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
            if slot["pod_name"]:
                pod = pods.get(slot["pod_name"])
                confirmed = pod is None or self._delete_and_confirm(pod.name, pod.uid)
                stats["pods_deleted"] += int(pod is not None)
            with self.db.tx() as conn:
                if confirmed:
                    self._free_slot(conn, slot["slot_id"], "startup reconcile")
                else:
                    self._quarantine_slot(conn, slot["slot_id"], "startup: pod not confirmed")
                    stats["slots_quarantined"] += 1
        for name, pod in pods.items():
            if name in known:
                continue
            stats["pods_deleted"] += 1
            if not self._delete_and_confirm(name, pod.uid):
                with self.db.tx() as conn:
                    free = conn.execute("SELECT slot_id FROM worker_slots WHERE state='FREE' "
                                        "ORDER BY slot_id DESC LIMIT 1 FOR UPDATE").fetchone()
                    if free:
                        conn.execute("UPDATE worker_slots SET state='QUARANTINED', pod_name=%s,"
                                     " pod_uid=%s, note='unknown pod at startup' "
                                     "WHERE slot_id=%s", (name, pod.uid, free["slot_id"]))
                        stats["slots_quarantined"] += 1
        with self.db.tx() as conn:
            append_event(conn, "CONTROLLER_STARTED", payload=stats)
        return stats


class _Sql:
    def __init__(self, sql: str) -> None:
        self.sql = sql


def _now_sql() -> _Sql:
    return _Sql("clock_timestamp()")
