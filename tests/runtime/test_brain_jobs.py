"""T2: Coordinator / Agent brain split over the brain_jobs table (PROJECT_SPEC 15.3)."""

from __future__ import annotations

import threading
import time
from collections import Counter

import pytest

from kubeagent.brain.worker import BrainWorker
from kubeagent.config import load_settings
from kubeagent.db.database import Database
from kubeagent.runtime.controller import RuntimeController
from kubeagent.runtime.pods import FakeKube
from kubeagent.runtime.runner import NoopLifecycle, TaskContext, TaskOutcome
from tests.runtime.helpers import GatedRunner, wait_for

pytestmark = pytest.mark.db


class QuickRunner:
    """Finishes at once; records which brain ran which task."""

    def __init__(self, name: str = "quick") -> None:
        self.name = name
        self.contexts: list[TaskContext] = []
        self.lock = threading.Lock()

    def run(self, ctx: TaskContext) -> TaskOutcome:
        with self.lock:
            self.contexts.append(ctx)
        return TaskOutcome(True, {"brain": self.name, "pod": ctx.pod_name})


def settings(**kw):
    base = {"actor_count": 4, "sandbox_slots": 3, "allocation_timeout_seconds": 5,
            "idle_reclaim_when_queued": False, "idle_timeout_seconds": 3600}
    return load_settings(**{**base, **kw})


@pytest.fixture
def env(pg_url):
    made: list[object] = []

    def make(*, embedded=True, runner=None, actors=4, **kw):
        s = settings(actor_count=actors, **kw)
        db = Database(pg_url, max_size=30)
        ctl = RuntimeController(s, db, FakeKube(), runner or QuickRunner(),
                                delete_confirm_timeout=1.0, loop_interval=0.05,
                                embedded_brain=embedded)
        ctl.bootstrap()
        for i in range(1, actors + 1):
            ctl.create_actor(f"user{i}", f"User {i}", "x")
        made.append(ctl)
        return ctl

    def brain(ctl, runner, name, **kw):
        s = settings(actor_count=ctl.settings.actor_count, **kw)
        worker = BrainWorker(s, ctl.db, runner, NoopLifecycle(), worker_id=name)
        stop = threading.Event()
        worker.start(stop)
        made.append((worker, stop))
        return worker

    yield make, brain
    for item in reversed(made):
        if isinstance(item, tuple):
            worker, stop = item
            stop.set()
            worker.stop(grace_seconds=1)
        else:
            for gate in getattr(item.runner, "gates", {}).values():
                gate.set()
            item.stop()
            item.db.close()


def jobs(ctl):
    with ctl.db.tx() as conn:
        return conn.execute("SELECT * FROM brain_jobs ORDER BY job_id").fetchall()


def events(ctl, kind, actor_id=None):
    return [e for e in ctl.list_events(actor_id=actor_id, limit=1000)
            if e["event_type"] == kind]


def test_task_runs_through_restore_and_run_jobs(env):
    make, _ = env
    ctl = make()
    ctl.start()
    task = ctl.submit_task("user1", "hello")["task_id"]
    wait_for(lambda: ctl.get_task(task)["status"] == "SUCCEEDED")
    rows = jobs(ctl)
    assert [(r["kind"], r["status"], r["outcome"]) for r in rows] == [
        ("restore", "DONE", "ok"), ("run_task", "DONE", "ok")]
    wait_for(lambda: all(r["processed_at"] for r in jobs(ctl)))
    assert ctl.get_task(task)["result"]["brain"] == "quick"
    order = [e["event_type"] for e in ctl.list_events(actor_id="actor-user1", limit=200)
             if e["event_type"] in ("POD_READY", "WORKER_ASSIGNED", "TASK_STARTED",
                                    "TASK_SUCCEEDED")]
    assert order == ["POD_READY", "WORKER_ASSIGNED", "TASK_STARTED", "TASK_SUCCEEDED"]
    # direct dispatch on the idle worker is a run_task job too, no new restore
    again = ctl.submit_task("user1", "again")["task_id"]
    wait_for(lambda: ctl.get_task(again)["status"] == "SUCCEEDED")
    assert [r["kind"] for r in jobs(ctl)] == ["restore", "run_task", "run_task"]


def test_two_brains_claim_every_job_exactly_once(env):
    make, brain = env
    # 4 Actors on 3 slots: the fourth waits until an idle Actor is reclaimed early,
    # so checkpoint and restore jobs are spread over both brains as well.
    ctl = make(embedded=False, actors=4, sandbox_slots=3, idle_reclaim_when_queued=True)
    a, b = QuickRunner("a"), QuickRunner("b")
    brain(ctl, a, "brain-a")
    brain(ctl, b, "brain-b")
    ctl.start()
    tasks = []
    for round_ in range(3):
        batch = [ctl.submit_task(f"user{i}", f"t{round_}")["task_id"] for i in range(1, 5)]
        wait_for(lambda batch=batch: all(ctl.get_task(t)["status"] == "SUCCEEDED"
                                         for t in batch), timeout=20)
        tasks += batch
    rows = jobs(ctl)
    assert all(r["status"] == "DONE" and r["outcome"] == "ok" for r in rows)
    assert {r["claimed_by"] for r in rows} <= {"brain-a", "brain-b"}
    run_ids = [c.task_id for c in a.contexts + b.contexts]
    assert sorted(run_ids) == sorted(tasks)  # each task executed exactly once
    assert len(Counter(run_ids)) == len(tasks)
    assert {r["kind"] for r in rows} == {"restore", "run_task", "checkpoint"}


def test_dead_brain_lease_expires_and_task_resumes_on_new_pod(env):
    make, brain = env
    ctl = make(embedded=False, actors=1, sandbox_slots=2,
               job_lease_seconds=2, job_heartbeat_seconds=0.5)
    stuck = GatedRunner()
    dead = brain(ctl, stuck, "brain-dead", job_lease_seconds=2, job_heartbeat_seconds=0.5)
    ctl.start()
    task = ctl.submit_task("user1", "long task")["task_id"]
    wait_for(lambda: stuck.running())
    old = ctl.actor_for_user("user1")
    dead._stopping.set()  # the process hangs: no new claims,
    dead._abandon.set()   # no more heartbeats, no write-back
    wait_for(lambda: events(ctl, "BRAIN_LEASE_EXPIRED"), timeout=10)
    wait_for(lambda: ctl.actor_for_user("user1")["lease_epoch"] > old["lease_epoch"])
    healthy = QuickRunner("healthy")
    brain(ctl, healthy, "brain-healthy", job_lease_seconds=2, job_heartbeat_seconds=0.5)
    wait_for(lambda: ctl.get_task(task)["status"] == "SUCCEEDED", timeout=15)
    new = ctl.actor_for_user("user1")
    assert new["pod_uid"] != old["pod_uid"]  # never re-run on the same Pod
    assert healthy.contexts[0].pod_uid == new["pod_uid"]
    assert healthy.contexts[0].epoch == new["lease_epoch"]
    assert ctl.get_task(task)["result"]["brain"] == "healthy"
    fenced = events(ctl, "ACTOR_FENCED", "actor-user1")[0]["payload"]
    assert fenced["reason"] == "brain lease expired"
    # the hung brain wakes up later: its result is refused
    stuck.release("actor-user1")
    wait_for(lambda: events(ctl, "STALE_RESULT_REJECTED", "actor-user1"))
    assert ctl.get_task(task)["result"]["brain"] == "healthy"


def test_stale_ready_job_is_closed_and_never_runs(env):
    make, _ = env
    runner = QuickRunner()
    ctl = make(runner=runner)
    ctl.start()
    task = ctl.submit_task("user1", "first")["task_id"]
    wait_for(lambda: ctl.get_task(task)["status"] == "SUCCEEDED")
    wait_for(lambda: ctl.actor_for_user("user1")["status"] == "IDLE")
    epoch = ctl.actor_for_user("user1")["lease_epoch"]
    with ctl.db.tx() as conn:  # a job left behind by an older assignment
        conn.execute("INSERT INTO brain_jobs (actor_id, task_id, epoch, kind) "
                     "VALUES ('actor-user1', %s, %s, 'run_task')", (task, epoch - 1))
    wait_for(lambda: jobs(ctl)[-1]["outcome"] == "stale")
    time.sleep(0.3)
    assert len(runner.contexts) == 1
    assert jobs(ctl)[-1]["claimed_by"] is None


def test_checkpoint_failure_recovers_instead_of_suspending(env):
    make, _ = env
    ctl = make()

    class FailingCheckpoint(NoopLifecycle):
        def before_suspend(self, ctx):
            raise RuntimeError("upload failed")

    ctl.lifecycle = FailingCheckpoint()
    ctl.start()
    task = ctl.submit_task("user1", "t")["task_id"]
    wait_for(lambda: ctl.get_task(task)["status"] == "SUCCEEDED")
    wait_for(lambda: ctl.actor_for_user("user1")["status"] == "IDLE")
    assert not ctl.suspend_actor("actor-user1")
    failed = events(ctl, "SUSPEND_CHECKPOINT_FAILED", "actor-user1")[0]["payload"]
    assert "upload failed" in failed["reason"]
    assert not events(ctl, "ACTOR_SUSPENDED", "actor-user1")
    wait_for(lambda: ctl.actor_for_user("user1")["status"] == "SUSPENDED")
    assert ctl.actor_for_user("user1")["pod_uid"] is None


def test_coordinator_restart_closes_claimed_jobs_and_recovers(env, pg_url):
    make, brain = env
    ctl = make(embedded=False, actors=1, sandbox_slots=2)
    stuck = GatedRunner()
    brain(ctl, stuck, "brain-1")
    ctl.start()
    task = ctl.submit_task("user1", "t")["task_id"]
    wait_for(lambda: stuck.running())
    old = ctl.actor_for_user("user1")
    ctl.stop()  # coordinator process ends; the brain keeps running its job
    restarted = RuntimeController(ctl.settings, Database(pg_url, max_size=20), ctl.kube,
                                  None, delete_confirm_timeout=1.0, loop_interval=0.05,
                                  embedded_brain=False)
    try:
        restarted.bootstrap()
        assert all(r["processed_at"] for r in jobs(restarted))
        claimed = [r for r in jobs(restarted) if r["kind"] == "run_task"][0]
        assert claimed["outcome"] == "stale"
        restarted.start()
        # the surviving brain picks up the recovery on a new Pod; both runs wait on the gate
        wait_for(lambda: len(stuck.contexts) == 2, timeout=15)
        new = restarted.actor_for_user("user1")
        assert new["lease_epoch"] > old["lease_epoch"] and new["pod_uid"] != old["pod_uid"]
        assert stuck.contexts[1].pod_uid == new["pod_uid"]
        stuck.release("actor-user1")  # wakes both: the fenced run is refused
        wait_for(lambda: restarted.get_task(task)["status"] == "SUCCEEDED", timeout=15)
        wait_for(lambda: events(restarted, "STALE_RESULT_REJECTED", "actor-user1"))
        assert restarted.get_task(task)["result"]["pod"] == new["pod_name"]
    finally:
        restarted.stop()
        restarted.db.close()


def test_suspend_after_stop_is_refused_and_leaves_the_actor_untouched(env):
    """A stopped controller cannot await the checkpoint job: suspend must not half-run
    (CHECKPOINTING with a live Pod and an orphan job); suspend first, then stop."""
    make, _ = env
    ctl = make(actors=1)
    ctl.start()
    task = ctl.submit_task("user1", "t")["task_id"]
    wait_for(lambda: ctl.get_task(task)["status"] == "SUCCEEDED")
    wait_for(lambda: ctl.actor_for_user("user1")["status"] == "IDLE")
    pod = ctl.actor_for_user("user1")["pod_name"]
    ctl.stop()
    assert ctl.suspend_actor("actor-user1") is False
    actor = ctl.actor_for_user("user1")
    assert actor["status"] == "IDLE" and actor["pod_name"] == pod
    assert ctl.kube.get_pod(pod) is not None  # kept for the next startup reconcile
    assert not [j for j in jobs(ctl) if j["kind"] == "checkpoint"]
