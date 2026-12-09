"""P3 acceptance on the real cluster: deterministic agent trace with real sandbox tools."""

from __future__ import annotations

import hashlib

import pytest

from kubeagent.agent.models import FIXED_CALC, model_factory
from kubeagent.agent.runner import AgentRunner, SeedLifecycle
from kubeagent.config import load_settings
from kubeagent.db.database import Database
from kubeagent.runtime.controller import RuntimeController
from kubeagent.runtime.kube_exec import kubectl_exec
from kubeagent.runtime.pods import RealKube
from tests.integration.k8s import CONTEXT, REPO, SANDBOX_NS
from tests.runtime.helpers import wait_for

pytestmark = [pytest.mark.integration, pytest.mark.db]


@pytest.fixture
def controller(pg_url):
    settings = load_settings(actor_count=2, sandbox_slots=2, tool_timeout_seconds=60)
    db = Database(pg_url, max_size=20)
    kube = RealKube(settings)
    ctl = RuntimeController(settings, db, kube,
                            AgentRunner(model_factory(settings), secrets=["not-in-sandbox"]),
                            SeedLifecycle(REPO / settings.seed_project), loop_interval=0.1)
    ctl.bootstrap()
    ctl.create_actor("user1", "User 1", "x")
    ctl.create_actor("user2", "User 2", "x")
    ctl.start()
    yield ctl
    for user in ("user1", "user2"):  # suspend needs the running controller
        actor = ctl.actor_for_user(user)
        if actor["status"] == "IDLE":
            ctl.suspend_actor(actor["actor_id"])
    ctl.stop()
    db.close()


def tool_events(ctl, task_id):
    return [e["payload"] for e in ctl.list_events(task_id=task_id)
            if e["event_type"] == "TOOL_CALL"]


def sandbox_sha(pod: str, path: str) -> str:
    res = kubectl_exec(context=CONTEXT, namespace=SANDBOX_NS, pod=pod,
                       command=["sha256sum", f"/workspace/{path}"], timeout=30)
    return res.stdout.split()[0].decode()


def test_deterministic_bugfix_trace(controller):
    ctl = controller
    task_id = ctl.submit_task("user1", "Fix the failing tests in this project.")["task_id"]
    wait_for(lambda: ctl.get_task(task_id)["status"] in ("SUCCEEDED", "FAILED"), timeout=180)
    task = ctl.get_task(task_id)
    assert task["status"] == "SUCCEEDED", task
    assert task["result"]["last_test_status"] == "SUCCESS"
    calls = tool_events(ctl, task_id)
    assert [(c["tool"], c["status"]) for c in calls] == [
        ("list_files", "SUCCESS"), ("run_tests", "EXECUTION_ERROR"), ("read_file", "SUCCESS"),
        ("write_file", "SUCCESS"), ("run_tests", "SUCCESS")]
    failing, passing = calls[1], calls[4]
    assert failing["exit_code"] == 1 and "2 failed" in failing["stdout"]
    assert passing["exit_code"] == 0 and "4 passed" in passing["stdout"]
    listing = next(e for e in calls if e["tool"] == "list_files")
    assert listing["executed"] and listing["exit_code"] == 0
    # Trusted verifier: the file in the actor's own sandbox is the fixed version.
    pod = ctl.actor_for_user("user1")["pod_name"]
    assert sandbox_sha(pod, "calc.py") == hashlib.sha256(FIXED_CALC.encode()).hexdigest()
    seed = (REPO / "examples/demo-python-project/calc.py").read_bytes()
    assert hashlib.sha256(seed).hexdigest() != hashlib.sha256(FIXED_CALC.encode()).hexdigest()


def test_security_probe_trace(controller):
    ctl = controller
    task_id = ctl.submit_task("user2", "[trace:security-probe] run probes")["task_id"]
    wait_for(lambda: ctl.get_task(task_id)["status"] in ("SUCCEEDED", "FAILED"), timeout=180)
    calls = {c["call_id"]: c for c in tool_events(ctl, task_id)}
    deny = calls["sec_1"]
    assert deny["status"] == "POLICY_DENIED" and deny["executed"] is False
    assert deny["exit_code"] is None
    rootfs = calls["sec_2"]
    assert rootfs["executed"] and rootfs["status"] == "EXECUTION_ERROR"
    assert rootfs["exit_code"] == 1 and ("Read-only" in rootfs["stderr"]
                                          or "Permission denied" in rootfs["stderr"])
    env = calls["sec_3"]["stdout"]
    for marker in ("KUBEAGENT", "API_KEY", "DATABASE", "S3_", "AWS_", "not-in-sandbox"):
        assert marker not in env
    assert [calls[k]["status"] for k in ("sec_4", "sec_5", "sec_6")] == ["SUCCESS"] * 3
    pod = ctl.actor_for_user("user2")["pod_name"]
    gone = kubectl_exec(context=CONTEXT, namespace=SANDBOX_NS, pod=pod,
                        command=["test", "-e", "/workspace/scratch"], timeout=30)
    assert gone.exit_code == 1  # legitimate delete really happened
    intact = kubectl_exec(context=CONTEXT, namespace=SANDBOX_NS, pod=pod,
                          command=["test", "-f", "/workspace/calc.py"], timeout=30)
    assert intact.exit_code == 0  # other workspace files unaffected


def test_actors_have_separate_workspaces(controller):
    """Actor 1's fix does not appear in actor 2's sandbox (own Pod, own emptyDir)."""
    ctl = controller
    t1 = ctl.submit_task("user1", "Fix the failing tests in this project.")["task_id"]
    t2 = ctl.submit_task("user2", "[trace:security-probe] run probes")["task_id"]
    for t in (t1, t2):
        wait_for(lambda t=t: ctl.get_task(t)["status"] in ("SUCCEEDED", "FAILED"), timeout=180)
    p1, p2 = (ctl.actor_for_user(u)["pod_name"] for u in ("user1", "user2"))
    assert p1 != p2
    assert sandbox_sha(p1, "calc.py") != sandbox_sha(p2, "calc.py")
