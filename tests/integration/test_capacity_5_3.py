"""Hard-limit configuration on the real cluster: 5 Actors share 3 sandbox slots.

Short idle timeout (5 s) only to finish quickly; the 60 s default is covered by P4b.
"""

from __future__ import annotations

import secrets
import threading

import pytest

from kubeagent.agent.models import model_factory
from kubeagent.agent.runner import AgentRunner
from kubeagent.checkpoint.manager import CheckpointManager, ObjectStore
from kubeagent.db.database import Database
from kubeagent.runtime.controller import RuntimeController
from kubeagent.runtime.pods import RealKube
from tests.conftest import project_test_settings
from tests.integration.k8s import REPO
from tests.runtime.helpers import wait_for

pytestmark = [pytest.mark.integration, pytest.mark.db]


def test_five_actors_three_slots(pg_url):
    settings = project_test_settings(actor_count=5, sandbox_slots=3,
                             idle_timeout_seconds=5, idle_reclaim_when_queued=False,
                             s3_bucket=f"kubeagent-t-{secrets.token_hex(4)}")
    db = Database(pg_url, max_size=30)
    store = ObjectStore(settings)
    store.ensure_bucket()
    mgr = CheckpointManager(settings, db, store, seed_dir=REPO / settings.seed_project)
    ctl = RuntimeController(settings, db, RealKube(settings),
                            AgentRunner(model_factory(settings), recovery=mgr), mgr,
                            loop_interval=0.1)
    ctl.bootstrap()
    users = [f"user{i}" for i in range(1, 6)]
    for u in users:
        ctl.create_actor(u, u, "x")
    ctl.start()
    stop = threading.Event()
    max_pods = [0]

    def sample() -> None:
        while not stop.wait(0.5):
            pods = [p for p in ctl.kube.list_managed_pods() if not p.deleting]
            max_pods[0] = max(max_pods[0], len(pods))

    sampler = threading.Thread(target=sample, daemon=True)
    sampler.start()
    try:
        tasks = [ctl.submit_task(u, "Fix the failing tests in this project.")["task_id"]
                 for u in users]
        for t in tasks:
            wait_for(lambda t=t: ctl.get_task(t)["status"] in ("SUCCEEDED", "FAILED"),
                     timeout=300, interval=0.5)
        assert [ctl.get_task(t)["status"] for t in tasks] == ["SUCCEEDED"] * 5
        evs = ctl.list_events(limit=5000)
        order = [e["actor_id"] for e in evs if e["event_type"] == "ALLOCATION_RESERVED"]
        assert order == [f"actor-{u}" for u in users]  # strict FIFO by submission
        waits = {e["actor_id"]: e["payload"]["queue_wait_seconds"] for e in evs
                 if e["event_type"] == "ALLOCATION_RESERVED"}
        assert all(waits[f"actor-{u}"] < 2 for u in users[:3])
        assert all(waits[f"actor-{u}"] >= 5 for u in users[3:])  # waited for an idle release
        print(f"\nCAPACITY_5_3 max_pods={max_pods[0]} queue_wait_s="
              f"{ {k: round(v, 2) for k, v in waits.items()} }")
        assert max_pods[0] == 3
    finally:
        stop.set()
        sampler.join()
        for a in ctl.snapshot()["actors"]:  # suspend needs the running controller
            if a["status"] == "IDLE":
                ctl.suspend_actor(a["actor_id"])
        ctl.stop()
        mgr.close()
        db.close()
        for obj in store.client.list_objects_v2(Bucket=store.bucket).get("Contents", []):
            store.client.delete_object(Bucket=store.bucket, Key=obj["Key"])
        store.client.delete_bucket(Bucket=store.bucket)
