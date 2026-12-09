"""P4b acceptance on the real cluster with the production 60 s idle timeout."""

from __future__ import annotations

import secrets
import subprocess

import pytest

from kubeagent.agent.models import model_factory
from kubeagent.agent.runner import AgentRunner
from kubeagent.checkpoint.manager import CheckpointManager, ObjectStore
from kubeagent.db.database import Database
from kubeagent.runtime.controller import RuntimeController
from kubeagent.runtime.pods import RealKube
from tests.conftest import project_test_settings
from tests.integration.k8s import CONTEXT, REPO, SANDBOX_NS
from tests.runtime.helpers import wait_for

pytestmark = [pytest.mark.integration, pytest.mark.db]


@pytest.fixture
def stack(pg_url):
    # The spec value, explicitly: config/kubeagent.yaml may hold a shorter demo setting.
    settings = project_test_settings(actor_count=2, sandbox_slots=2,
                             tool_timeout_seconds=150, idle_timeout_seconds=60,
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
    for user in ("user1", "user2"):  # suspend needs the running controller
        if ctl.actor_for_user(user)["status"] == "IDLE":
            ctl.suspend_actor(f"actor-{user}")
    ctl.stop()
    mgr.close()
    db.close()
    for obj in store.client.list_objects_v2(Bucket=store.bucket).get("Contents", []):
        store.client.delete_object(Bucket=store.bucket, Key=obj["Key"])
    store.client.delete_bucket(Bucket=store.bucket)


def pod_exists(name: str) -> bool:
    proc = subprocess.run(["kubectl", "--context", CONTEXT, "-n", SANDBOX_NS, "get", "pod",
                           name, "-o", "name"], capture_output=True, text=True, check=False)
    return proc.returncode == 0


def db_seconds(ctl, sql, *args):
    with ctl.db.tx() as conn:
        return float(conn.execute(sql, args).fetchone()["s"])


def test_real_60s_idle_suspend_and_resume(stack):
    ctl, mgr = stack
    t1 = ctl.submit_task("user1", "Fix the failing tests in this project.")["task_id"]
    t2 = ctl.submit_task("user2", "[trace:long-run] long computation")["task_id"]
    wait_for(lambda: ctl.get_task(t1)["status"] == "SUCCEEDED", timeout=180)
    first = ctl.actor_for_user("user1")
    assert first["status"] == "IDLE"
    wait_for(lambda: ctl.actor_for_user("user1")["status"] == "SUSPENDED", timeout=150,
             interval=0.5)

    events = ctl.list_events(actor_id="actor-user1", limit=500)
    timeout_ev = next(e for e in events if e["event_type"] == "IDLE_TIMEOUT")
    suspended = next(e for e in events if e["event_type"] == "ACTOR_SUSPENDED")
    idle_to_suspend = db_seconds(
        ctl, "SELECT EXTRACT(EPOCH FROM %s::timestamptz - %s::timestamptz) AS s",
        suspended["created_at"], first["idle_since"])
    assert 60.0 <= idle_to_suspend <= 75.0, idle_to_suspend
    assert timeout_ev["payload"]["idle_seconds"] >= 60.0
    assert suspended["payload"]["pod_deleted_confirmed"] is True
    assert not pod_exists(first["pod_name"])  # sandbox actually reclaimed
    after = ctl.actor_for_user("user1")
    assert after["pod_name"] is None and after["thread_id"] == first["thread_id"]
    rp = mgr.current_rp("actor-user1")
    assert rp["phase"] == "task_done" and rp["task_id"] == t1  # state kept in PG + RustFS
    slot_holders = {s["actor_id"] for s in ctl.snapshot()["slots"]}
    assert "actor-user1" not in slot_holders

    # Meanwhile actor 2 has been RUNNING a single >60 s tool: never treated as idle.
    actor2 = ctl.actor_for_user("user2")
    assert actor2["status"] == "RUNNING", actor2["status"]
    assert not [e for e in ctl.list_events(actor_id="actor-user2", limit=500)
                if e["event_type"] == "IDLE_TIMEOUT"]
    wait_for(lambda: ctl.get_task(t2)["status"] == "SUCCEEDED", timeout=150, interval=0.5)
    long_call = next(e["payload"] for e in ctl.list_events(task_id=t2)
                     if e["event_type"] == "TOOL_CALL")
    assert long_call["status"] == "SUCCESS" and long_call["duration_ms"] >= 89_000

    # New request: Suspended -> Queue -> new Pod -> restore committed RP -> Running.
    t3 = ctl.submit_task("user1", "[trace:run-tests] check the tests again")
    assert t3["mode"] == "queued"
    wait_for(lambda: ctl.get_task(t3["task_id"])["status"] == "SUCCEEDED", timeout=180)
    task3 = ctl.get_task(t3["task_id"])
    assert task3["result"]["last_test_status"] == "SUCCESS"  # the fix survived suspend
    resumed = ctl.actor_for_user("user1")
    assert resumed["pod_uid"] != first["pod_uid"]
    events = ctl.list_events(actor_id="actor-user1", limit=500)
    queued = [e["payload"]["reason"] for e in events if e["event_type"] == "ACTOR_QUEUED"]
    assert queued[-1] == "RESUME"
    restore = [e["payload"] for e in events if e["event_type"] == "WORKSPACE_RESTORED"][-1]
    assert restore["source"] == "recovery_point" and restore["rp_id"] == rp["rp_id"]
    # Conversation continuity: the committed workflow holds both user requests.
    final = mgr.current_rp("actor-user1")
    tup = mgr.saver.get_tuple({"configurable": {
        "thread_id": final["graph_thread_id"], "checkpoint_ns": "",
        "checkpoint_id": final["graph_checkpoint_id"]}})
    assigned = [e["payload"] for e in events if e["event_type"] == "WORKER_ASSIGNED"][-1]
    print(f"\nP4B_METRICS idle_to_suspend_s={idle_to_suspend:.3f} "
          f"suspend_s={suspended['payload']['suspend_seconds']} "
          f"long_tool_ms={long_call['duration_ms']} "
          f"resume_restore_s={assigned['restore_seconds']} "
          f"resume_total_s={assigned['total_seconds']}")
    humans = [m.content for m in tup.checkpoint["channel_values"]["messages"]
              if m.type == "human"]
    assert humans == ["Fix the failing tests in this project.",
                      "[trace:run-tests] check the tests again"]
