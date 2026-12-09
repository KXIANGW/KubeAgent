"""P4b (deterministic): Idle Monitor suspend/resume with a short timeout and FakeKube."""

from __future__ import annotations

import time

import pytest

from kubeagent.config import load_settings
from kubeagent.db.database import Database
from kubeagent.runtime.controller import RuntimeController
from kubeagent.runtime.pods import FakeKube
from tests.runtime.helpers import GatedRunner, wait_for

pytestmark = pytest.mark.db


@pytest.fixture
def make(pg_url):
    made = []

    def factory(actors=3, slots=2, idle=1.0, lifecycle=None, early_reclaim=True):
        settings = load_settings(actor_count=actors, sandbox_slots=slots,
                                 idle_timeout_seconds=idle, allocation_timeout_seconds=5,
                                 idle_reclaim_when_queued=early_reclaim)
        db = Database(pg_url, max_size=20)
        kw = {"lifecycle": lifecycle} if lifecycle else {}
        ctl = RuntimeController(settings, db, FakeKube(), GatedRunner(),
                                delete_confirm_timeout=1.0, loop_interval=0.05, **kw)
        ctl.bootstrap()
        for i in range(actors):
            ctl.create_actor(f"user{i + 1}", f"User {i + 1}", "x")
        ctl.start()
        made.append(ctl)
        return ctl

    yield factory
    for ctl in made:
        for gate in ctl.runner.gates.values():
            gate.set()
        ctl.stop()
        ctl.db.close()


def status(ctl, n):
    return ctl.actor_for_user(f"user{n}")["status"]


def events(ctl, event_type, actor_id=None):
    return [e for e in ctl.list_events(actor_id=actor_id, limit=500)
            if e["event_type"] == event_type]


def run_to_idle(ctl, n):
    ctl.runner.release(f"actor-user{n}")
    task = ctl.submit_task(f"user{n}", "t")["task_id"]
    wait_for(lambda: ctl.get_task(task)["status"] == "SUCCEEDED")
    return task


def test_idle_actor_is_suspended_after_timeout(make):
    ctl = make(idle=1.0)
    run_to_idle(ctl, 1)
    assert status(ctl, 1) == "IDLE"
    pod = ctl.actor_for_user("user1")["pod_name"]
    idle_at = time.monotonic()
    wait_for(lambda: status(ctl, 1) == "SUSPENDED", timeout=10)
    assert time.monotonic() - idle_at >= 0.9  # not before the timeout
    assert pod in ctl.kube.deleted and pod not in ctl.kube.pods
    timeout_event = events(ctl, "IDLE_TIMEOUT", "actor-user1")[0]["payload"]
    assert timeout_event["idle_seconds"] >= 1.0
    suspended = events(ctl, "ACTOR_SUSPENDED", "actor-user1")[0]["payload"]
    assert suspended["pod_deleted_confirmed"] and suspended["reason"] == "idle timeout"
    slots = ctl.snapshot()["slots"]
    assert all(s["actor_id"] is None and s["state"] == "FREE" for s in slots)


def test_running_actor_is_never_idle_suspended(make):
    ctl = make(idle=0.5)
    ctl.submit_task("user1", "long")  # gate not released: stays RUNNING (LLM/tool wait)
    wait_for(lambda: "actor-user1" in ctl.runner.running())
    time.sleep(2.0)  # four idle timeouts
    assert status(ctl, 1) == "RUNNING"
    assert not events(ctl, "IDLE_TIMEOUT", "actor-user1")
    ctl.runner.release("actor-user1")
    wait_for(lambda: status(ctl, 1) == "SUSPENDED", timeout=10)  # idle clock starts now


def test_waiting_actor_runs_after_idle_release(make):
    ctl = make(actors=3, slots=2, idle=1.0, early_reclaim=False)
    run_to_idle(ctl, 1)
    run_to_idle(ctl, 2)
    ctl.runner.release("actor-user3")
    t3 = ctl.submit_task("user3", "t")
    assert t3["mode"] == "queued"
    assert status(ctl, 3) == "QUEUED"  # both slots held by IDLE actors
    wait_for(lambda: ctl.get_task(t3["task_id"])["status"] == "SUCCEEDED", timeout=15)
    released = {e["actor_id"] for e in events(ctl, "ACTOR_SUSPENDED")}
    assert released & {"actor-user1", "actor-user2"}
    held = [s for s in ctl.snapshot()["slots"] if s["actor_id"]]
    assert len(held) <= 2  # never above configured capacity


def test_resume_after_suspend_uses_new_pod(make):
    ctl = make(idle=0.5)
    run_to_idle(ctl, 1)
    first = ctl.actor_for_user("user1")
    wait_for(lambda: status(ctl, 1) == "SUSPENDED", timeout=10)
    ctl.runner.release("actor-user1")
    result = ctl.submit_task("user1", "again")
    assert result["mode"] == "queued"
    wait_for(lambda: ctl.get_task(result["task_id"])["status"] == "SUCCEEDED", timeout=10)
    queued = events(ctl, "ACTOR_QUEUED", "actor-user1")
    assert queued[-1]["payload"]["reason"] == "RESUME"
    assert ctl.runner.contexts[-1].pod_uid != first["pod_uid"]


def test_snapshot_failure_is_not_reported_as_suspended(make):
    class FailingLifecycle:
        def restore(self, ctx):
            return None

        def before_suspend(self, ctx):
            raise RuntimeError("archive upload failed")

    ctl = make(idle=0.5, lifecycle=FailingLifecycle())
    run_to_idle(ctl, 1)
    wait_for(lambda: events(ctl, "SUSPEND_CHECKPOINT_FAILED", "actor-user1"), timeout=10)
    assert not events(ctl, "ACTOR_SUSPENDED", "actor-user1")
    # Handled by the recovery path (a separate transaction right after the failure).
    wait_for(lambda: events(ctl, "ACTOR_FENCED", "actor-user1"), timeout=10)
    wait_for(lambda: status(ctl, 1) in ("SUSPENDED", "QUEUED", "RECOVERING"), timeout=10)
