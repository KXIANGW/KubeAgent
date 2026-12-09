"""P2 acceptance on the real cluster: 3 actors / 2 slots with clean gVisor Pods."""

from __future__ import annotations

import time

import pytest

from kubeagent.config import load_settings
from kubeagent.db.database import Database
from kubeagent.runtime.controller import RuntimeController
from kubeagent.runtime.pods import RealKube
from kubeagent.runtime.runner import FixtureRunner
from tests.integration.k8s import SANDBOX_NS, kjson
from tests.runtime.helpers import wait_for

pytestmark = [pytest.mark.integration, pytest.mark.db]


def sandbox_pods():
    items = kjson("-n", SANDBOX_NS, "get", "pods", "-l",
                  "app.kubernetes.io/managed-by=kubeagent")["items"]
    return [p for p in items if p["metadata"].get("deletionTimestamp") is None]


def test_three_actors_two_slots_on_kind(pg_url):
    settings = load_settings(actor_count=3, sandbox_slots=2, allocation_timeout_seconds=120,
                             idle_reclaim_when_queued=False)
    db = Database(pg_url, max_size=20)
    kube = RealKube(settings)
    ctl = RuntimeController(settings, db, kube, FixtureRunner(), loop_interval=0.1)
    ctl.bootstrap()
    for n in (1, 2, 3):
        ctl.create_actor(f"user{n}", f"User {n}", "x")
    ctl.start()
    max_pods = 0
    try:
        t0 = time.monotonic()
        tasks = {n: ctl.submit_task(f"user{n}", "sleep=8")["task_id"] for n in (1, 2, 3)}

        def status(n):
            return ctl.actor_for_user(f"user{n}")["status"]

        wait_for(lambda: [status(n) for n in (1, 2)] == ["RUNNING", "RUNNING"], timeout=120)
        assert status(3) == "QUEUED"
        pods = sandbox_pods()
        max_pods = max(max_pods, len(pods))
        assert len(pods) == 2
        assert all(p["spec"]["runtimeClassName"] == "gvisor" for p in pods)
        assert {p["metadata"]["labels"]["kubeagent.io/actor"] for p in pods} == {
            "actor-user1", "actor-user2"}

        # Tasks finish -> IDLE (worker held); then release actor1 explicitly (P4b automates).
        wait_for(lambda: status(1) == "IDLE", timeout=60)
        first_uid = ctl.actor_for_user("user1")["pod_uid"]
        assert ctl.suspend_actor("actor-user1")
        wait_for(lambda: status(3) in ("RUNNING", "IDLE"), timeout=120)
        a3 = ctl.actor_for_user("user3")
        assert a3["pod_uid"] != first_uid
        for _ in range(20):
            max_pods = max(max_pods, len(sandbox_pods()))
            time.sleep(0.2)
        wait_for(lambda: status(3) == "IDLE", timeout=60)
        for n in (1, 2, 3):
            task = ctl.get_task(tasks[n])
            assert task["status"] == "SUCCEEDED", task
        # The fixture prints the sandbox hostname == the Pod that ran the task.
        assert ctl.get_task(tasks[3])["result"]["hostname"] == a3["pod_name"]
        assert max_pods <= 2
        print(f"3 actors / 2 slots completed in {time.monotonic() - t0:.1f}s")
    finally:
        for a in ("actor-user2", "actor-user3"):  # suspend needs the running controller
            ctl.suspend_actor(a)
        ctl.stop()
        for name in [p["metadata"]["name"] for p in sandbox_pods()]:
            kube.delete_pod(name, None)
        db.close()
