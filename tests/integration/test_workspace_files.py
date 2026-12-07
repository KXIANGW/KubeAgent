"""Workspace file panel on the real cluster: uploads and edits are written into the
Actor's own gVisor sandbox, committed as recovery points, used by the next agent task and
kept across suspend/resume."""

from __future__ import annotations

import hashlib

import pytest

from kubeagent.agent.models import FIXED_CALC
from kubeagent.api.auth import SessionStore
from kubeagent.api.service import KubeAgentService
from kubeagent.runtime.kube_exec import kubectl_exec
from tests.integration.k8s import CONTEXT, SANDBOX_NS
from tests.integration.test_p4a_recovery import stack  # noqa: F401 - pytest fixture
from tests.runtime.helpers import wait_for

pytestmark = [pytest.mark.integration, pytest.mark.db]


def finish(ctl, task_id, timeout=240):
    wait_for(lambda: ctl.get_task(task_id)["status"] in ("SUCCEEDED", "FAILED"),
             timeout=timeout, interval=0.2)
    return ctl.get_task(task_id)


def sandbox_cat(ctl, path):
    pod = ctl.actor_for_user("user1")["pod_name"]
    res = kubectl_exec(context=CONTEXT, namespace=SANDBOX_NS, pod=pod,
                       command=["cat", f"/workspace/{path}"], timeout=30)
    assert res.exit_code == 0, res.stderr
    return res.stdout


def test_upload_and_edit_reach_the_sandbox_and_survive_suspend(stack):  # noqa: F811
    ctl, mgr, _store, _kube = stack
    service = KubeAgentService(ctl, SessionStore(ctl.db), workspace=mgr)
    ctl.start()

    # Upload while the Actor has never run: it is allocated a sandbox (seed + upload).
    assert service.workspace("user1")["phase"] == "seed"
    task = service.save_workspace_files("user1", [("data/notes.txt", b"hello\n")],
                                        action="Upload")
    row = finish(ctl, task["task_id"])
    assert row["status"] == "SUCCEEDED", row["error"]
    assert row["payload"] is None  # file contents are dropped once finished
    assert sandbox_cat(ctl, "data/notes.txt") == b"hello\n"
    listing = service.workspace("user1")
    assert listing["recovery_point"] == row["result"]["recovery_point"]
    assert {"data/notes.txt", "calc.py"} <= {f["path"] for f in listing["files"]}

    # The seed project's tests fail; the next agent task runs on the uploaded workspace.
    agent = finish(ctl, ctl.submit_task("user1", "[trace:run-tests] check")["task_id"])
    assert agent["result"]["last_test_status"] == "EXECUTION_ERROR"

    # Fix calc.py by hand from the file panel; the agent's next test run passes.
    calc = service.read_workspace_file("user1", "calc.py")
    edit = service.save_workspace_files(
        "user1", [("calc.py", FIXED_CALC.encode())],
        {"calc.py": hashlib.sha256(calc).hexdigest()}, "Edit")
    assert finish(ctl, edit["task_id"])["status"] == "SUCCEEDED"
    assert sandbox_cat(ctl, "calc.py") == FIXED_CALC.encode()
    agent = finish(ctl, ctl.submit_task("user1", "[trace:run-tests] again")["task_id"])
    assert agent["result"]["last_test_status"] == "SUCCESS"

    # Suspended: the files are still listed without a sandbox; an upload resumes the Actor
    # in a new Pod that holds both the earlier edits and the new file.
    actor = ctl.actor_for_user("user1")
    assert ctl.suspend_actor(actor["actor_id"])
    assert ctl.actor_for_user("user1")["pod_name"] is None
    assert service.read_workspace_file("user1", "data/notes.txt") == b"hello\n"
    up = service.save_workspace_files("user1", [("README2.md", b"# more\n")], None, "Upload")
    assert finish(ctl, up["task_id"])["status"] == "SUCCEEDED"
    resumed = ctl.actor_for_user("user1")
    assert resumed["pod_name"] != actor["pod_name"]
    assert sandbox_cat(ctl, "README2.md") == b"# more\n"
    assert sandbox_cat(ctl, "calc.py") == FIXED_CALC.encode()
    assert sandbox_cat(ctl, "data/notes.txt") == b"hello\n"
