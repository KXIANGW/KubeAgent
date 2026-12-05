"""P5a (deterministic): Pod failure detection, fencing, recovery, fail-closed slots."""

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

    def factory(actors=2, slots=2, kube=None):
        settings = load_settings(actor_count=actors, sandbox_slots=slots,
                                 pod_relist_seconds=0.2, allocation_timeout_seconds=5)
        db = Database(pg_url, max_size=20)
        ctl = RuntimeController(settings, db, kube or FakeKube(), GatedRunner(),
                                delete_confirm_timeout=1.0, loop_interval=0.05)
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


def actor(ctl, n=1):
    return ctl.actor_for_user(f"user{n}")


def events(ctl, event_type, actor_id="actor-user1"):
    return [e for e in ctl.list_events(actor_id=actor_id, limit=500)
            if e["event_type"] == event_type]


def start_running(ctl, n=1):
    task = ctl.submit_task(f"user{n}", "t")["task_id"]
    wait_for(lambda: actor(ctl, n)["status"] == "RUNNING" and actor(ctl, n)["pod_uid"])
    wait_for(lambda: f"actor-user{n}" in ctl.runner.running())
    return task


def test_deleted_pod_of_running_actor_is_recovered_on_new_pod(make):
    ctl = make()
    task = start_running(ctl)
    old = actor(ctl)
    ctl.kube.kill(old["pod_name"])
    wait_for(lambda: events(ctl, "SANDBOX_LOST_DETECTED"))
    detected = events(ctl, "SANDBOX_LOST_DETECTED")[0]["payload"]
    assert detected["reason"] == "pod deleted" and detected["pod_uid"] == old["pod_uid"]
    wait_for(lambda: len(ctl.runner.contexts) == 2, timeout=10)  # task re-dispatched
    new_ctx = ctl.runner.contexts[-1]
    assert new_ctx.task_id == task and new_ctx.pod_uid != old["pod_uid"]
    assert new_ctx.epoch > old["lease_epoch"]
    # The old worker is fenced: its context is no longer current.
    assert ctl.runner.contexts[0].is_current() is False
    ctl.runner.release("actor-user1")
    wait_for(lambda: ctl.get_task(task)["status"] == "SUCCEEDED")
    assert len(events(ctl, "SANDBOX_LOST_DETECTED")) == 1  # detected once
    queued = [e["payload"] for e in events(ctl, "ACTOR_QUEUED")]
    assert queued[-1]["reason"] == "RECOVERY"


@pytest.mark.parametrize("change", [
    {"phase": "Failed", "reason": "Error", "ready": False},
    {"reason": "OOMKilled", "ready": False},
])
def test_terminal_pod_is_detected(make, change):
    ctl = make()
    start_running(ctl)
    old = actor(ctl)
    ctl.kube.set_state(old["pod_name"], **change)
    wait_for(lambda: events(ctl, "SANDBOX_LOST_DETECTED"))
    wait_for(lambda: actor(ctl)["pod_uid"] not in (None, old["pod_uid"]), timeout=10)
    assert old["pod_name"] in ctl.kube.deleted  # terminal Pod deleted before slot reuse


def test_idle_actor_pod_loss_suspends_without_task(make):
    ctl = make()
    ctl.runner.release("actor-user1")
    task = ctl.submit_task("user1", "t")["task_id"]
    wait_for(lambda: ctl.get_task(task)["status"] == "SUCCEEDED")
    pod = actor(ctl)["pod_name"]
    ctl.kube.kill(pod)
    wait_for(lambda: actor(ctl)["status"] == "SUSPENDED")
    assert actor(ctl)["pod_uid"] is None
    assert all(s["state"] == "FREE" for s in ctl.snapshot()["slots"])


def test_api_unavailable_is_not_a_worker_failure(make):
    ctl = make()
    start_running(ctl)
    ctl.kube.unavailable = True
    time.sleep(1.0)  # several relist periods
    assert actor(ctl)["status"] == "RUNNING"
    assert not events(ctl, "SANDBOX_LOST_DETECTED")
    system = [e for e in ctl.list_events(limit=500) if e["event_type"] == "KUBE_API_UNAVAILABLE"]
    assert len(system) == 1
    ctl.kube.unavailable = False
    wait_for(lambda: [e for e in ctl.list_events(limit=500)
                      if e["event_type"] == "KUBE_API_AVAILABLE"])
    assert actor(ctl)["status"] == "RUNNING"


def test_unconfirmed_old_pod_keeps_slot_quarantined(make):
    """Pod deleted externally but never confirmed stopped: its slot is not reused."""
    kube = FakeKube()
    ctl = make(actors=1, slots=1, kube=kube)
    start_running(ctl)
    old = actor(ctl)
    kube.stuck_deletes.add(old["pod_name"])
    kube.set_state(old["pod_name"], deleting=True)  # someone else started deleting it
    wait_for(lambda: events(ctl, "SANDBOX_LOST_DETECTED"))
    wait_for(lambda: ctl.snapshot()["slots"][0]["state"] == "QUARANTINED", timeout=10)
    time.sleep(0.5)
    assert actor(ctl)["status"] == "QUEUED"  # waits: the only slot is quarantined
    assert len(kube.created) == 1  # no second Pod over capacity
    kube.stuck_deletes.discard(old["pod_name"])
    kube.kill(old["pod_name"])  # finally confirmed gone
    wait_for(lambda: actor(ctl)["status"] == "RUNNING" and len(kube.created) == 2,
             timeout=10)


def test_recovery_retry_limit_marks_failed(make):
    ctl = make()
    task = start_running(ctl)
    for _ in range(3):  # initial attempt + 2 recovery retries all lose their Pod
        pod = actor(ctl)
        ctl.kube.kill(pod["pod_name"])
        wait_for(lambda pod=pod: actor(ctl)["pod_uid"] != pod["pod_uid"]
                 or actor(ctl)["status"] == "FAILED", timeout=10)
        if actor(ctl)["status"] == "FAILED":
            break
        wait_for(lambda: actor(ctl)["status"] == "RUNNING", timeout=10)
    wait_for(lambda: actor(ctl)["status"] == "FAILED", timeout=10)
    assert ctl.get_task(task)["status"] == "FAILED"
    assert "retry limit" in ctl.get_task(task)["error"]
