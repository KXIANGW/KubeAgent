"""P5b acceptance: controlled ``docker pause`` of the project kind worker hosting the
Actor's sandbox. Detection is the product's own (exec probes + Node Lease); the test
only injects the fault and observes. The node is always unpaused in ``finally``.
A paused node is frozen, not dead: its old sandbox is only treated as stopped after the
node returns and the Pod deletion completes."""

from __future__ import annotations

import json
import secrets
import subprocess
import time

import pytest

from kubeagent.agent.models import FIXED_CALC, model_factory
from kubeagent.agent.runner import AgentRunner
from kubeagent.checkpoint.manager import CheckpointManager, ObjectStore
from kubeagent.config import load_settings
from kubeagent.db.database import Database
from kubeagent.runtime.controller import RuntimeController
from kubeagent.runtime.kube_exec import kubectl_exec
from kubeagent.runtime.pods import RealKube
from tests.conftest import ENV_FILE
from tests.integration.k8s import CONTEXT, REPO, SANDBOX_NS, kjson
from tests.runtime.helpers import wait_for

pytestmark = [pytest.mark.integration, pytest.mark.db]


def docker(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["docker", *args], capture_output=True, text=True, timeout=60,
                          check=check)


def verify_project_worker(node: str) -> None:
    """Refuse to pause anything but a worker container of the kind cluster 'kubeagent'."""
    info = json.loads(docker("inspect", node).stdout)[0]
    labels = info["Config"]["Labels"]
    if labels.get("io.x-k8s.kind.cluster") != "kubeagent" or \
            labels.get("io.x-k8s.kind.role") != "worker":
        raise RuntimeError(f"{node} is not a kubeagent kind worker: {labels}")
    node_obj = kjson("get", "node", node)
    if node_obj["metadata"]["labels"].get("kubeagent.io/role") != "sandbox":
        raise RuntimeError(f"{node} is not a sandbox node")


def node_ready(node: str) -> bool:
    conds = kjson("get", "node", node)["status"]["conditions"]
    return any(c["type"] == "Ready" and c["status"] == "True" for c in conds)


@pytest.fixture
def stack(pg_url):
    settings = load_settings(env_file=str(ENV_FILE), actor_count=1, sandbox_slots=2,
                             s3_bucket=f"kubeagent-t-{secrets.token_hex(4)}")
    db = Database(pg_url, max_size=20)
    store = ObjectStore(settings)
    store.ensure_bucket()
    mgr = CheckpointManager(settings, db, store, seed_dir=REPO / settings.seed_project)
    ctl = RuntimeController(settings, db, RealKube(settings),
                            AgentRunner(model_factory(settings), recovery=mgr), mgr,
                            loop_interval=0.2)
    ctl.bootstrap()
    ctl.create_actor("user1", "User 1", "x")
    ctl.start()
    yield ctl, settings
    ctl.stop()
    if ctl.actor_for_user("user1")["status"] == "IDLE":
        ctl.suspend_actor("actor-user1")
    mgr.close()
    db.close()
    for obj in store.client.list_objects_v2(Bucket=store.bucket).get("Contents", []):
        store.client.delete_object(Bucket=store.bucket, Key=obj["Key"])
    store.client.delete_bucket(Bucket=store.bucket)


def test_worker_node_pause_recovers_on_healthy_node(stack):
    ctl, settings = stack
    task_id = ctl.submit_task("user1", "[trace:slow-bugfix] fix and benchmark")["task_id"]
    wait_for(lambda: any(e["event_type"] == "TOOL_CALL" and e["payload"]["call_id"] == "call_4"
                         for e in ctl.list_events(task_id=task_id, limit=500)),
             timeout=120, interval=0.2)
    victim = ctl.actor_for_user("user1")
    node = victim["node_name"]
    other = ({"kubeagent-worker", "kubeagent-worker2"} - {node}).pop()
    verify_project_worker(node)
    assert node_ready(other)  # a healthy node exists
    assert sum(s["state"] == "FREE" for s in ctl.snapshot()["slots"]) == 1  # spare slot
    time.sleep(3)  # inside the 20 s step

    with ctl.db.tx() as conn:
        t_pause = conn.execute("SELECT clock_timestamp() AS t").fetchone()["t"]
    docker("pause", node)
    try:
        wait_for(lambda: ctl.get_task(task_id)["status"] in ("SUCCEEDED", "FAILED"),
                 timeout=300, interval=0.5)
        # While the node is still paused: the old slot is held, not reused.
        held = [s for s in ctl.snapshot()["slots"] if s["state"] == "QUARANTINED"]
        assert len(held) == 1 and held[0]["pod_name"] == victim["pod_name"]
        with ctl.db.tx() as conn:
            t_task_done_paused = conn.execute("SELECT clock_timestamp() AS t").fetchone()["t"]
    finally:
        docker("unpause", node, check=False)
        with ctl.db.tx() as conn:
            t_unpause = conn.execute("SELECT clock_timestamp() AS t").fetchone()["t"]

    wait_for(lambda: node_ready(node), timeout=180, interval=2)
    task = ctl.get_task(task_id)
    assert task["status"] == "SUCCEEDED", task
    assert task["result"]["last_test_status"] == "SUCCESS"
    actor = ctl.actor_for_user("user1")
    assert actor["node_name"] == other and actor["pod_uid"] != victim["pod_uid"]
    res = kubectl_exec(context=CONTEXT, namespace=SANDBOX_NS, pod=actor["pod_name"],
                       command=["sha256sum", "/workspace/calc.py"], timeout=30)
    import hashlib

    assert res.stdout.split()[0].decode() == hashlib.sha256(FIXED_CALC.encode()).hexdigest()

    # After unpause: old Pod deletion completes, quarantine clears, node re-admitted.
    wait_for(lambda: all(s["state"] != "QUARANTINED" for s in ctl.snapshot()["slots"]),
             timeout=180, interval=1)
    gone = subprocess.run(["kubectl", "--context", CONTEXT, "-n", SANDBOX_NS, "get", "pod",
                           victim["pod_name"]], capture_output=True, text=True, check=False)
    assert gone.returncode != 0  # NotFound
    wait_for(lambda: node not in ctl.excluded_nodes, timeout=60, interval=1)
    pods = kjson("-n", SANDBOX_NS, "get", "pods")["items"]
    assert [p["metadata"]["name"] for p in pods] == [actor["pod_name"]]  # mapping consistent

    evs = ctl.list_events(limit=2000)

    def at(kind: str, after=t_pause) -> float | None:
        hit = [e for e in evs if e["event_type"] == kind and e["created_at"] > after]
        return round((hit[0]["created_at"] - t_pause).total_seconds(), 3) if hit else None
    confirmed = next(e for e in evs if e["event_type"] == "NODE_FAILURE_CONFIRMED")
    assert confirmed["payload"]["node"] == node
    assert confirmed["payload"]["node_lease_age_s"] > settings.node_lease_stale_seconds
    suspect = next(e for e in evs if e["event_type"] == "SANDBOX_SUSPECT")
    assert suspect["payload"]["probe_failures"] >= settings.probe_failure_threshold
    calls = [e["payload"]["call_id"] for e in evs if e["event_type"] == "TOOL_CALL"
             and e["payload"]["status"] == "SUCCESS"]
    assert calls.count("call_4") == 1  # committed write_file not redone
    resumed = [e for e in evs if e["event_type"] == "WORKFLOW_RESUMED"][-1]
    assert resumed["payload"]["step"] == 4
    print("\nP5B_METRICS " + json.dumps({
        "node": node, "suspect_s": at("SANDBOX_SUSPECT"),
        "confirmed_s": at("NODE_FAILURE_CONFIRMED"),
        "lease_age_at_confirm_s": confirmed["payload"]["node_lease_age_s"],
        "new_worker_ready_s": at("WORKER_ASSIGNED"), "resumed_s": at("WORKFLOW_RESUMED"),
        "task_done_s": at("TASK_SUCCEEDED"),
        "observed_done_while_paused_s": round((t_task_done_paused - t_pause)
                                              .total_seconds(), 3),
        "paused_for_s": round((t_unpause - t_pause).total_seconds(), 3),
        "quarantine_released_after_unpause_s": (
            lambda e: round((e["created_at"] - t_unpause).total_seconds(), 3) if e else None)(
            next((e for e in evs if e["event_type"] == "SLOT_RELEASED"
                  and e["payload"].get("after") == "quarantine"), None)),
        "node_recovered_after_unpause_s": (
            lambda e: round((e["created_at"] - t_unpause).total_seconds(), 3) if e else None)(
            next((e for e in evs if e["event_type"] == "NODE_RECOVERED"), None)),
    }))
