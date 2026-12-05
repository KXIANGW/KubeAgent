"""P5a acceptance on the real cluster: external sandbox Pod deletion during a tool step is
detected by the Pod watch/relist, the old assignment is fenced and the task resumes from
the last committed recovery point in a new gVisor Pod."""

from __future__ import annotations

import hashlib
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
from tests.integration.k8s import CONTEXT, REPO, SANDBOX_NS
from tests.runtime.helpers import wait_for

pytestmark = [pytest.mark.integration, pytest.mark.db]


@pytest.fixture
def stack(pg_url):
    settings = load_settings(env_file=str(ENV_FILE), actor_count=2, sandbox_slots=2,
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
    ctl.create_actor("user2", "User 2", "x")
    ctl.start()
    yield ctl, mgr
    ctl.stop()
    for user in ("user1", "user2"):
        if ctl.actor_for_user(user)["status"] == "IDLE":
            ctl.suspend_actor(f"actor-{user}")
    mgr.close()
    db.close()
    for obj in store.client.list_objects_v2(Bucket=store.bucket).get("Contents", []):
        store.client.delete_object(Bucket=store.bucket, Key=obj["Key"])
    store.client.delete_bucket(Bucket=store.bucket)


def db_now(ctl):
    with ctl.db.tx() as conn:
        return conn.execute("SELECT clock_timestamp() AS t").fetchone()["t"]


def test_external_pod_deletion_recovers_from_committed_point(stack):
    ctl, mgr = stack
    task_id = ctl.submit_task("user1", "[trace:slow-bugfix] fix and benchmark")["task_id"]

    def step4_committed():
        return [e for e in ctl.list_events(task_id=task_id, limit=500)
                if e["event_type"] == "RECOVERY_POINT_COMMITTED"
                and e["payload"]["step"] == 4]
    wait_for(step4_committed, timeout=120, interval=0.2)
    victim = ctl.actor_for_user("user1")
    assert victim["status"] == "RUNNING"
    time.sleep(3)  # the slow 20 s tool is now executing in the sandbox
    t_kill = db_now(ctl)
    proc = subprocess.run(["kubectl", "--context", CONTEXT, "-n", SANDBOX_NS, "delete", "pod",
                           victim["pod_name"], "--wait=false"],
                          capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr

    wait_for(lambda: ctl.get_task(task_id)["status"] in ("SUCCEEDED", "FAILED"),
             timeout=240, interval=0.5)
    task = ctl.get_task(task_id)
    assert task["status"] == "SUCCEEDED", task
    assert task["result"]["last_test_status"] == "SUCCESS"

    events = ctl.list_events(actor_id="actor-user1", limit=1000)
    by_type: dict[str, list] = {}
    for e in events:
        by_type.setdefault(e["event_type"], []).append(e)
    detected = by_type["SANDBOX_LOST_DETECTED"]
    assert len(detected) == 1 and detected[0]["payload"]["pod_uid"] == victim["pod_uid"]
    fenced = [e for e in by_type["ACTOR_FENCED"] if e["created_at"] > t_kill][0]
    assigned = [e for e in by_type["WORKER_ASSIGNED"] if e["created_at"] > t_kill][0]
    resumed = by_type["WORKFLOW_RESUMED"][-1]
    done = [e for e in events if e["event_type"] == "TASK_SUCCEEDED"][-1]
    restored = [e for e in by_type["WORKSPACE_RESTORED"] if e["created_at"] > t_kill][0]
    assert restored["payload"]["source"] == "recovery_point"
    assert resumed["payload"]["step"] == 4  # last committed boundary before the fault

    calls = [(e["payload"]["call_id"], e["epoch"], e["payload"]["status"])
             for e in by_type["TOOL_CALL"]]
    new_epoch = ctl.actor_for_user("user1")["lease_epoch"]
    committed = [c for c in calls if c[0] in ("call_1", "call_2", "call_3", "call_4")]
    assert [c[0] for c in committed] == ["call_1", "call_2", "call_3", "call_4"]  # not redone
    assert all(c[1] == victim["lease_epoch"] for c in committed)
    after = [c for c in calls if c[1] == new_epoch]
    assert [(c[0], c[2]) for c in after] == [("call_slow", "SUCCESS"), ("call_5", "SUCCESS")]
    assert not [c for c in calls if c[0] == "call_slow" and c[1] == victim["lease_epoch"]
                and c[2] == "SUCCESS"]

    actor = ctl.actor_for_user("user1")
    assert actor["pod_uid"] != victim["pod_uid"] and new_epoch > victim["lease_epoch"]
    res = kubectl_exec(context=CONTEXT, namespace=SANDBOX_NS, pod=actor["pod_name"],
                       command=["sha256sum", "/workspace/calc.py"], timeout=30)
    assert res.stdout.split()[0].decode() == hashlib.sha256(FIXED_CALC.encode()).hexdigest()

    def since(e):
        return (e["created_at"] - t_kill).total_seconds()
    print(f"\nP5A_METRICS detect_s={since(detected[0]):.3f} "
          f"trigger={detected[0]['payload']['trigger']} fenced_s={since(fenced):.3f} "
          f"new_worker_ready_s={since(assigned):.3f} "
          f"restore_s={assigned['payload']['restore_seconds']} "
          f"resumed_s={since(resumed):.3f} task_done_s={since(done):.3f}")
