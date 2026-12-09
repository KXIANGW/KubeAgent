"""P5b (deterministic): active probes + Node Lease correlation, exclusion, hold, cleanup."""

from __future__ import annotations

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

    def factory(slots=2, stale=1.0):
        settings = load_settings(actor_count=2, sandbox_slots=slots,
                                 node_lease_stale_seconds=stale, allocation_timeout_seconds=5)
        db = Database(pg_url, max_size=20)
        ctl = RuntimeController(settings, db, FakeKube(), GatedRunner(),
                                delete_confirm_timeout=1.0, loop_interval=0.05)
        ctl.bootstrap()
        ctl.create_actor("user1", "User 1", "x")
        ctl.create_actor("user2", "User 2", "x")
        ctl.start()  # FakeKube has no watch: the health monitor is driven by tick()
        made.append(ctl)
        return ctl

    yield factory
    for ctl in made:
        for gate in ctl.runner.gates.values():
            gate.set()
        ctl.stop()
        ctl.db.close()


def actor(ctl):
    return ctl.actor_for_user("user1")


def events(ctl, kind):
    return [e for e in ctl.list_events(limit=1000) if e["event_type"] == kind]


def running(ctl):
    task = ctl.submit_task("user1", "t")["task_id"]
    wait_for(lambda: actor(ctl)["status"] == "RUNNING" and actor(ctl)["pod_uid"])
    wait_for(lambda: "actor-user1" in ctl.runner.running())
    return task


def ticks(ctl, n):
    for _ in range(n):
        ctl.health.tick()


def test_paused_node_is_confirmed_and_actor_moves_to_healthy_node(make):
    ctl = make(slots=2)
    task = running(ctl)
    old = actor(ctl)
    ctl.kube.pause_node(old["node_name"])
    ticks(ctl, 2)
    assert not events(ctl, "SANDBOX_SUSPECT")  # below the 3-failure threshold
    ticks(ctl, 1)
    suspect = events(ctl, "SANDBOX_SUSPECT")[0]["payload"]
    assert suspect["probe_failures"] == 3 and suspect["api_reachable"] is True
    confirmed = events(ctl, "NODE_FAILURE_CONFIRMED")[0]["payload"]
    assert confirmed["node"] == old["node_name"] and confirmed["actors"] == ["actor-user1"]
    wait_for(lambda: actor(ctl)["pod_uid"] not in (None, old["pod_uid"]), timeout=10)
    new = actor(ctl)
    assert new["node_name"] != old["node_name"]  # excluded node not used
    assert new["lease_epoch"] > old["lease_epoch"]
    slots = {s["slot_id"]: s for s in ctl.snapshot()["slots"]}
    held = [s for s in slots.values() if s["state"] == "QUARANTINED"]
    assert len(held) == 1 and held[0]["pod_name"] == old["pod_name"]  # old Pod not confirmed
    # The fenced run still waits on the same gate; release once the new run waits too.
    wait_for(lambda: [c.epoch for c in ctl.runner.contexts] == [old["lease_epoch"],
                                                                new["lease_epoch"]])
    ctl.runner.release("actor-user1")
    wait_for(lambda: ctl.get_task(task)["status"] == "SUCCEEDED"
             or ctl.runner.release("actor-user1"), timeout=10)
    # Node comes back: deletion completes, quarantine clears, node is re-admitted.
    ctl.kube.unpause_node(old["node_name"])
    wait_for(lambda: all(s["state"] != "QUARANTINED" for s in ctl.snapshot()["slots"]),
             timeout=10)
    ticks(ctl, 1)
    assert events(ctl, "NODE_RECOVERED")[0]["payload"]["node"] == old["node_name"]
    assert ctl.excluded_nodes == set()


def test_full_capacity_holds_instead_of_overcommitting(make):
    ctl = make(slots=1)
    running(ctl)
    old = actor(ctl)
    ctl.kube.pause_node(old["node_name"])
    ticks(ctl, 3)
    assert events(ctl, "NODE_FAILURE_CONFIRMED")
    wait_for(lambda: actor(ctl)["status"] == "QUEUED", timeout=10)
    ticks(ctl, 2)
    assert ctl.snapshot()["slots"][0]["state"] == "QUARANTINED"
    assert len(ctl.kube.created) == 1  # no second sandbox while the old one may still run
    ctl.kube.unpause_node(old["node_name"])
    wait_for(lambda: actor(ctl)["status"] == "RUNNING" and len(ctl.kube.created) == 2,
             timeout=10)


def test_api_outage_never_confirms(make):
    ctl = make(slots=2)
    running(ctl)
    ctl.kube.pause_node(actor(ctl)["node_name"])
    ctl.kube.unavailable = True  # control plane unreachable at the same time
    ticks(ctl, 4)
    suspects = events(ctl, "SANDBOX_SUSPECT")
    assert suspects and suspects[0]["payload"]["api_reachable"] is False
    assert not events(ctl, "NODE_FAILURE_CONFIRMED")
    assert actor(ctl)["status"] == "RUNNING"


def test_slow_probe_with_fresh_lease_is_only_suspect(make):
    ctl = make(slots=2, stale=600.0)  # lease never considered stale
    running(ctl)
    node = actor(ctl)["node_name"]
    ctl.kube.pause_node(node)
    ticks(ctl, 4)
    assert events(ctl, "SANDBOX_SUSPECT") and not events(ctl, "NODE_FAILURE_CONFIRMED")
    ctl.kube.unpause_node(node)
    ticks(ctl, 1)
    assert events(ctl, "SANDBOX_SUSPECT_CLEARED")
    assert actor(ctl)["status"] == "RUNNING"  # never fenced on suspicion alone


def test_stale_lease_ends_the_wait_when_the_brain_saw_the_loss_first(make):
    """The brain's tool call fails before the probes do: the Actor is fenced and waits for
    an old-Pod deletion that a paused node cannot complete. The stale Node Lease confirms
    the node failure, so recovery proceeds now (slot quarantined) instead of at timeout."""
    ctl = make(slots=2)
    running(ctl)
    old = actor(ctl)
    ctl.kube.pause_node(old["node_name"])
    ctl.submit_lost("actor-user1", old["lease_epoch"], "sandbox lost during task",
                    gone=False, confirm_timeout=60.0)
    wait_for(lambda: actor(ctl)["status"] == "RECOVERING")
    ticks(ctl, 1)  # the Actor is no longer probed; its fenced slot's node is checked
    confirmed = events(ctl, "NODE_FAILURE_CONFIRMED")[0]["payload"]
    assert confirmed["node"] == old["node_name"]
    assert confirmed["evidence"].startswith("fenced Pod not confirmed stopped")
    wait_for(lambda: actor(ctl)["pod_uid"] not in (None, old["pod_uid"]), timeout=10)
    assert actor(ctl)["node_name"] != old["node_name"]
    held = [s for s in ctl.snapshot()["slots"] if s["state"] == "QUARANTINED"]
    assert len(held) == 1 and held[0]["pod_name"] == old["pod_name"]
    for gate in ctl.runner.gates.values():
        gate.set()
