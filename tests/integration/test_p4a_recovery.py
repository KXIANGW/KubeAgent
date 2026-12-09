"""P4a acceptance on the real cluster: paired recovery points in PostgreSQL + RustFS, and
resume of an interrupted task from its last committed boundary in a clean gVisor Pod."""

from __future__ import annotations

import hashlib
import io
import secrets
import tarfile

import pytest

from kubeagent.agent.models import FIXED_CALC, model_factory
from kubeagent.agent.runner import AgentRunner
from kubeagent.checkpoint.manager import CheckpointManager, ObjectStore
from kubeagent.db.database import Database
from kubeagent.runtime.controller import RuntimeController
from kubeagent.runtime.kube_exec import kubectl_exec
from kubeagent.runtime.pods import RealKube, wait_pod_gone
from tests.conftest import project_test_settings
from tests.integration.k8s import CONTEXT, REPO, SANDBOX_NS
from tests.runtime.helpers import wait_for

pytestmark = [pytest.mark.integration, pytest.mark.db]


@pytest.fixture
def stack(pg_url):
    settings = project_test_settings(actor_count=2, sandbox_slots=2,
                             s3_bucket=f"kubeagent-t-{secrets.token_hex(4)}")
    db = Database(pg_url, max_size=20)
    store = ObjectStore(settings)
    store.ensure_bucket()
    mgr = CheckpointManager(settings, db, store, seed_dir=REPO / settings.seed_project)
    kube = RealKube(settings)
    ctl = RuntimeController(settings, db, kube, AgentRunner(model_factory(settings),
                                                           recovery=mgr),
                            mgr, loop_interval=0.1)
    ctl.bootstrap()
    ctl.create_actor("user1", "User 1", "x")
    ctl.create_actor("user2", "User 2", "x")
    yield ctl, mgr, store, kube
    # Suspend while the controller runs (the checkpoint is a brain job), so no Pod is
    # left in the shared sandbox namespace; then stop.
    for user in ("user1", "user2"):
        actor = ctl.actor_for_user(user)
        if actor["status"] == "IDLE":
            ctl.suspend_actor(actor["actor_id"])
    ctl.stop()
    mgr.close()
    db.close()
    objects = store.client.list_objects_v2(Bucket=store.bucket).get("Contents", [])
    for obj in objects:
        store.client.delete_object(Bucket=store.bucket, Key=obj["Key"])
    store.client.delete_bucket(Bucket=store.bucket)


def rows(ctl, sql, *args):
    with ctl.db.tx() as conn:
        return conn.execute(sql, args).fetchall()


def archive_files(data: bytes) -> dict[str, bytes]:
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
        return {m.name: tar.extractfile(m).read() for m in tar.getmembers() if m.isfile()}


def test_every_tool_step_commits_paired_recovery_point(stack):
    ctl, mgr, store, _ = stack
    ctl.start()
    task_id = ctl.submit_task("user1", "Fix the failing tests in this project.")["task_id"]
    wait_for(lambda: ctl.get_task(task_id)["status"] in ("SUCCEEDED", "FAILED"), timeout=240)
    assert ctl.get_task(task_id)["status"] == "SUCCEEDED"
    rps = rows(ctl, "SELECT * FROM recovery_points WHERE task_id=%s ORDER BY rp_id", task_id)
    assert [(r["phase"], r["step_id"]) for r in rps] == [
        ("tool_done", 1), ("tool_done", 2), ("tool_done", 3), ("tool_done", 4),
        ("tool_done", 5), ("task_done", 6)]
    actor = ctl.actor_for_user("user1")
    assert actor["current_recovery_point_id"] == rps[-1]["rp_id"]
    for rp in rps:
        # Workflow half: the exact checkpoint exists and holds that step's state.
        tup = mgr.saver.get_tuple({"configurable": {
            "thread_id": rp["graph_thread_id"], "checkpoint_ns": rp["graph_checkpoint_ns"],
            "checkpoint_id": rp["graph_checkpoint_id"]}})
        assert tup is not None and tup.checkpoint["channel_values"]["steps"] == rp["step_id"]
        # Workspace half: immutable object in RustFS with the recorded checksum.
        data = store.get(rp["workspace_key"], 50 * 1024 * 1024)
        assert hashlib.sha256(data).hexdigest() == rp["workspace_sha256"]
        assert rp["workspace_key"].startswith("workspaces/actor-user1/")
    fixed = hashlib.sha256(FIXED_CALC.encode()).hexdigest()

    def calc_sha(rp):
        files = archive_files(store.get(rp["workspace_key"], 50 * 1024 * 1024))
        return hashlib.sha256(files["calc.py"]).hexdigest()
    # Steps 1-3 precede write_file: buggy calc.py; from step 4 on: fixed version.
    assert [calc_sha(r) == fixed for r in rps] == [False, False, False, True, True, True]
    events = [e["payload"] for e in ctl.list_events(task_id=task_id)
              if e["event_type"] == "RECOVERY_POINT_COMMITTED"]
    assert len(events) == 6 and all(e["total_seconds"] > 0 for e in events)


def test_interrupted_task_resumes_from_last_committed_step(stack):
    ctl, mgr, store, kube = stack
    killed: dict[str, str] = {}
    original_commit = mgr.commit

    def commit_then_kill(ctx, tools, cfg, step_id, phase):
        rp_id = original_commit(ctx, tools, cfg, step_id, phase)
        if phase == "tool_done" and step_id == 3 and not killed:
            # Sandbox loss right after the step-3 recovery point was committed.
            killed.update(pod=ctx.pod_name, uid=ctx.pod_uid, rp=str(rp_id))
            kube.delete_pod(ctx.pod_name, ctx.pod_uid)
            assert wait_pod_gone(kube, ctx.pod_name, ctx.pod_uid, 60)
        return rp_id

    mgr.commit = commit_then_kill  # type: ignore[method-assign]
    ctl.start()
    task_id = ctl.submit_task("user1", "Fix the failing tests in this project.")["task_id"]
    wait_for(lambda: ctl.get_task(task_id)["status"] in ("SUCCEEDED", "FAILED"), timeout=300)
    task = ctl.get_task(task_id)
    assert task["status"] == "SUCCEEDED", task
    assert task["result"]["last_test_status"] == "SUCCESS"
    events = ctl.list_events(actor_id="actor-user1", limit=500)
    calls = [(e["payload"]["call_id"], e["epoch"]) for e in events
             if e["event_type"] == "TOOL_CALL"]
    first_epoch = calls[0][1]
    # Steps 1-3 ran once in the lost Pod; steps 4-5 ran once after recovery (no replay).
    assert [c for c, _ in calls] == ["call_1", "call_2", "call_3", "call_4", "call_5"]
    assert {e for c, e in calls[:3]} == {first_epoch}
    actor = ctl.actor_for_user("user1")
    # Fencing bumps the epoch, and the recovery assignment gets its own newer epoch.
    assert {e for c, e in calls[3:]} == {actor["lease_epoch"]}
    assert actor["lease_epoch"] > first_epoch
    restored = [e["payload"] for e in events if e["event_type"] == "WORKSPACE_RESTORED"]
    assert restored[-1]["source"] == "recovery_point"
    assert str(restored[-1]["rp_id"]) == killed["rp"]
    resumed = [e["payload"] for e in events if e["event_type"] == "WORKFLOW_RESUMED"]
    assert resumed and resumed[-1]["step"] == 3 and str(resumed[-1]["rp_id"]) == killed["rp"]
    assert actor["pod_name"] != killed["pod"]
    res = kubectl_exec(context=CONTEXT, namespace=SANDBOX_NS, pod=actor["pod_name"],
                       command=["sha256sum", "/workspace/calc.py"], timeout=30)
    assert res.stdout.split()[0].decode() == hashlib.sha256(FIXED_CALC.encode()).hexdigest()
    lost = [e for e in events if e["event_type"] == "ACTOR_FENCED"]
    assert lost, "sandbox loss must fence the old epoch"
