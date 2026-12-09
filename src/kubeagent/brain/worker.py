"""Agent brain: claims brain jobs from PostgreSQL and executes them (PROJECT_SPEC 15.3).

A job is one piece of work in one sandbox: restore a workspace, run a task, or commit the
checkpoint before a suspend. The brain never changes Actor or slot state; it writes the
outcome to its job row and the Coordinator applies it. A claim is a lease renewed by a
heartbeat; if the lease runs out (the brain died or hung), the Coordinator fences the
assignment and recovers on a new Pod, and this brain's late result is discarded.
"""

from __future__ import annotations

import logging
import threading
import time
import uuid
from dataclasses import asdict
from typing import Any

import psycopg

from kubeagent.config import Settings
from kubeagent.db.database import Database, append_event, jsonb
from kubeagent.runtime.context import build_context
from kubeagent.runtime.runner import SandboxLost, StaleAssignment, TaskRunner, WorkspaceLifecycle

log = logging.getLogger(__name__)


class BrainWorker:
    def __init__(self, settings: Settings, db: Database, runner: TaskRunner,
                 lifecycle: WorkspaceLifecycle, *, worker_id: str | None = None,
                 concurrency: int | None = None) -> None:
        self.settings = settings
        self.db = db
        self.runner = runner
        self.lifecycle = lifecycle
        self.worker_id = worker_id or uuid.uuid4().hex
        self.concurrency = settings.brain_concurrency if concurrency is None else concurrency
        if self.concurrency < 1:
            raise ValueError("brain concurrency must be positive")
        self._stopping = threading.Event()
        self._external_stop = threading.Event()
        self._abandon = threading.Event()
        self._wake = threading.Condition()
        self._threads: list[threading.Thread] = []

    def start(self, stop_event: threading.Event) -> None:
        if self._threads:
            return
        self._external_stop = stop_event
        for target in [self._listen] + [self._work] * self.concurrency:
            thread = threading.Thread(target=target, daemon=True,
                                      name=f"brain-{self.worker_id}-{target.__name__}")
            self._threads.append(thread)
            thread.start()

    def stop(self, grace_seconds: float = 10.0) -> bool:
        """Stop claiming, drain within the grace period, then abandon outstanding leases."""
        self._stopping.set()
        with self._wake:
            self._wake.notify_all()
        deadline = time.monotonic() + grace_seconds
        for thread in self._threads:
            thread.join(max(0, deadline - time.monotonic()))
        self._abandon.set()
        return all(not thread.is_alive() for thread in self._threads)

    @property
    def running(self) -> bool:
        return bool(self._threads)

    def run_job(self, job_id: int) -> bool:
        """Claim and execute one specific READY job in the calling thread.

        Used by the in-process ("embedded") brain before its threads are started, e.g.
        when tests drive the Coordinator tick by tick. Same claim, lease and write-back.
        """
        job = self._claim(job_id)
        if job is None:
            return False
        self._run_claimed(job)
        return True

    def _stopped(self) -> bool:
        return self._stopping.is_set() or self._external_stop.is_set()

    def _listen(self) -> None:
        while not self._stopped():
            try:
                with psycopg.connect(self.db.url, autocommit=True, connect_timeout=3) as conn:
                    conn.execute("LISTEN kubeagent_jobs")
                    while not self._stopped():
                        for _ in conn.notifies(timeout=0.2, stop_after=1):
                            with self._wake:
                                self._wake.notify_all()
            except psycopg.Error:
                log.exception("job listener disconnected")
                self._stopping.wait(1)

    def _work(self) -> None:
        while not self._stopped():
            try:
                job = self._claim()
                if job:
                    self._run_claimed(job)
                    continue
            except Exception:
                # A claim with an uncertain outcome must expire, never be replayed here.
                log.exception("brain job delivery failed")
            with self._wake:
                if not self._stopped():
                    self._wake.wait(1)

    def _claim(self, job_id: int | None = None) -> dict[str, Any] | None:
        """Lease the oldest READY job whose epoch is still current (or ``job_id``)."""
        only = "AND j.job_id=%s " if job_id is not None else ""
        params: tuple[Any, ...] = (self.worker_id, self.settings.job_lease_seconds)
        if job_id is not None:
            params += (job_id,)
        with self.db.tx() as conn:
            return conn.execute(
                "UPDATE brain_jobs SET status='CLAIMED', claimed_by=%s, "  # noqa: S608
                "claimed_at=clock_timestamp(), "
                "lease_expires_at=clock_timestamp() + %s * interval '1 second' "
                "WHERE job_id=(SELECT j.job_id FROM brain_jobs j JOIN actors a "
                "ON a.actor_id=j.actor_id AND a.lease_epoch=j.epoch "
                f"WHERE j.status='READY' {only}ORDER BY j.job_id LIMIT 1 "
                "FOR UPDATE OF j SKIP LOCKED) RETURNING *", params).fetchone()

    def _heartbeat(self, job_id: int, done: threading.Event, lost: threading.Event) -> None:
        while not done.wait(self.settings.job_heartbeat_seconds) and not self._abandon.is_set():
            try:
                with self.db.tx() as conn:
                    renewed = conn.execute(
                        "UPDATE brain_jobs SET lease_expires_at=clock_timestamp() "
                        "+ %s * interval '1 second' WHERE job_id=%s AND claimed_by=%s "
                        "AND status='CLAIMED' AND lease_expires_at > clock_timestamp()",
                        (self.settings.job_lease_seconds, job_id, self.worker_id)).rowcount
                if not renewed:
                    lost.set()
                    return
            except psycopg.Error:
                log.exception("could not renew brain job %s", job_id)

    def _run_claimed(self, job: dict[str, Any]) -> None:
        done, lost = threading.Event(), threading.Event()
        heartbeat = threading.Thread(target=self._heartbeat, args=(job["job_id"], done, lost),
                                     daemon=True, name=f"heartbeat-{job['job_id']}")
        heartbeat.start()
        try:
            outcome, result, error = self._execute(job)
            accepted = (not lost.is_set() and not self._abandon.is_set()
                        and self._finish(job["job_id"], outcome, result, error))
            if not accepted:  # fenced or lease lost: the result is discarded, say so
                with self.db.tx() as conn:
                    append_event(conn, "STALE_RESULT_REJECTED", actor_id=job["actor_id"],
                                 task_id=job["task_id"], epoch=job["epoch"],
                                 payload={"stage": "brain write-back refused",
                                          "job_id": job["job_id"], "kind": job["kind"],
                                          "outcome": outcome})
        finally:
            done.set()
            heartbeat.join()

    def _execute(self, job: dict[str, Any]) -> tuple[str, dict[str, Any], str | None]:
        kind = job["kind"]
        with self.db.tx() as conn:
            actor = conn.execute("SELECT * FROM actors WHERE actor_id=%s",
                                 (job["actor_id"],)).fetchone()
            task = None
            if kind == "run_task":
                task = conn.execute("SELECT * FROM tasks WHERE task_id=%s AND actor_id=%s",
                                    (job["task_id"], job["actor_id"])).fetchone()
        if actor is None or actor["lease_epoch"] != job["epoch"]:
            return "stale", {}, "assignment revoked"
        ctx = build_context(self.settings, self.db, actor, task)
        try:
            ctx.ensure_current()
            result = {}
            outcome = "ok"
            if kind == "restore":
                started = time.monotonic()
                self.lifecycle.restore(ctx)
                result["restore_seconds"] = time.monotonic() - started
            elif kind == "checkpoint":
                self.lifecycle.before_suspend(ctx)
            else:
                ctx.emit("TASK_STARTED", {"pod": ctx.pod_name, "node": ctx.node_name,
                                          "attempt": task["attempt"]})
                value = self.runner.run(ctx)
                outcome = "ok" if value.success else "failed"
                result = asdict(value)
            ctx.ensure_current()
            return outcome, result, result.get("error")
        except StaleAssignment as exc:
            return "stale", {}, str(exc)
        except SandboxLost as exc:
            return "sandbox_lost", {}, str(exc)
        except Exception as exc:
            log.exception("brain job %s failed", job["job_id"])
            return "error", {}, f"{type(exc).__name__}: {exc}"

    def _finish(self, job_id: int, outcome: str, result: dict[str, Any], error: str | None) -> bool:
        with self.db.tx() as conn:
            return bool(conn.execute(
                "UPDATE brain_jobs SET status='DONE', outcome=%s, result=%s, error=%s, "
                "finished_at=clock_timestamp() WHERE job_id=%s AND claimed_by=%s "
                "AND status='CLAIMED' AND lease_expires_at > clock_timestamp()",
                (outcome, jsonb(result), error, job_id, self.worker_id)).rowcount)
