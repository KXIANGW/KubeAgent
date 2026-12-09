"""Workspace file panel (real PostgreSQL, fake sandbox): edits are committed as paired
recovery points without touching the conversation, and the service refuses unsafe or
stale saves."""

from __future__ import annotations

import base64
import hashlib

import pytest
from langchain_core.messages import HumanMessage

from kubeagent.agent.fileops import WorkspaceFileOps
from kubeagent.agent.graph import build_graph
from kubeagent.agent.models import ScriptedChatModel, demo_bugfix_trace
from kubeagent.agent.runner import _stream_last
from kubeagent.agent.tools import WRITE_SCRIPT
from kubeagent.api.auth import SessionStore
from kubeagent.api.service import BadRequest, KubeAgentService, WorkspaceChangedError
from kubeagent.checkpoint.archive import read_members
from kubeagent.runtime.controller import ActorBusy
from kubeagent.runtime.kube_exec import ExecResult
from kubeagent.ui.page import chat_messages, editor_text
from tests.runtime.test_checkpoint_manager import (  # noqa: F401 - env is a fixture
    FakeSandbox,
    FakeTools,
    env,
    epoch_of,
    pointer,
    run_steps,
)

pytestmark = pytest.mark.db


class WritableSandbox(FakeSandbox):
    """FakeSandbox that also implements the trusted write helper."""

    kind = "files"
    payload: dict | None = None

    def exec(self, argv, stdin=None, timeout=None, max_stdout=None, stdout_sink=None,
             kill_on_output_limit=False):
        if argv[:4] == ["python3", "-I", "-c", WRITE_SCRIPT]:
            self.files[argv[4]] = stdin
            return ExecResult(0, str(len(stdin)).encode(), b"", False, False, False, False,
                              0.01)
        return super().exec(argv, stdin, timeout, max_stdout, stdout_sink,
                            kill_on_output_limit)


def payload(*files: tuple[str, bytes]) -> dict:
    return {"files": [{"path": p, "content_b64": base64.b64encode(d).decode()}
                      for p, d in files]}


def test_edit_before_any_task_commits_with_an_empty_workflow(env):  # noqa: F811 - pytest fixture
    settings, db, mgr, store, actor_id = env
    sb = WritableSandbox(settings, actor_id, epoch_of(db, actor_id))
    mgr.restore(sb)  # seed project
    sb.payload = payload(("data/input.csv", b"a,b\n1,2\n"))
    outcome = WorkspaceFileOps(mgr).run(sb)
    assert outcome.success and outcome.result["files_written"] == ["data/input.csv"]
    rp = mgr.current_rp(actor_id)
    assert pointer(db, actor_id) == rp["rp_id"] and rp["phase"] == "task_done"
    _rp, archive = mgr.committed_workspace(actor_id)
    files, _dirs = read_members(archive.data)
    assert files["data/input.csv"] == b"a,b\n1,2\n" and "calc.py" in files
    events = [(t, p) for t, p in sb.events if t == "TOOL_CALL"]
    assert events[0][1]["extra"] == {"by": "user"}
    assert events[0][1]["args"] == {"path": "data/input.csv", "bytes": 8}
    # The next agent task starts its conversation from the empty workflow checkpoint.
    config, rp_now = mgr.graph_config(sb)
    graph = build_graph(ScriptedChatModel(turns=demo_bugfix_trace()), FakeTools(sb),
                        system_prompt="test", max_steps=20, checkpointer=mgr.saver)
    last = _stream_last(graph, {"messages": [HumanMessage("fix")], "steps": 0},
                        {**config, "recursion_limit": 10})
    assert [m.type for m in last["values"]["messages"]][:2] == ["human", "ai"]


def test_edit_after_agent_task_keeps_the_conversation_checkpoint(env):  # noqa: F811 - pytest fixture
    settings, db, mgr, store, actor_id = env
    sb = WritableSandbox(settings, actor_id, epoch_of(db, actor_id))
    run_steps(mgr, sb, FakeTools(sb), 2)
    before = mgr.current_rp(actor_id)
    sb.payload = payload(("call_1.txt", b"edited by the user"))
    assert WorkspaceFileOps(mgr).run(sb).success
    after = mgr.current_rp(actor_id)
    assert after["rp_id"] > before["rp_id"]
    assert after["graph_checkpoint_id"] == before["graph_checkpoint_id"]
    assert after["step_id"] == before["step_id"]
    files, _ = read_members(mgr.committed_workspace(actor_id)[1].data)
    assert files["call_1.txt"] == b"edited by the user"


def test_service_validates_and_refuses_stale_or_busy_saves(env):  # noqa: F811 - pytest fixture
    settings, db, mgr, store, actor_id = env
    from kubeagent.runtime.controller import RuntimeController
    from kubeagent.runtime.pods import FakeKube
    from tests.runtime.helpers import GatedRunner

    ctl = RuntimeController(settings, db, FakeKube(), GatedRunner())  # loop not started
    service = KubeAgentService(ctl, SessionStore(db), workspace=mgr)
    listing = service.workspace("user1")
    assert listing["recovery_point"] is None and listing["phase"] == "seed"
    calc = service.read_workspace_file("user1", "calc.py")
    sha = hashlib.sha256(calc).hexdigest()
    for bad in ("../etc/passwd", "/etc/passwd", ".", "tests"):
        with pytest.raises(BadRequest):
            service.save_workspace_files("user1", [(bad, b"x")])
    with pytest.raises(BadRequest):
        service.save_workspace_files("user1", [("calc.py/x", b"x")])  # parent is a file
    with pytest.raises(BadRequest):
        service.save_workspace_files("user1", [("big.bin", b"x" * (1024 * 1024 + 1))])
    with pytest.raises(WorkspaceChangedError):
        service.save_workspace_files("user1", [("calc.py", b"new")], {"calc.py": "0" * 64})
    with pytest.raises(WorkspaceChangedError):  # "new file" that already exists
        service.save_workspace_files("user1", [("calc.py", b"new")], {"calc.py": None})
    task = service.save_workspace_files("user1", [("calc.py", b"new")], {"calc.py": sha},
                                        "Edit")
    row = ctl.get_task(task["task_id"])
    assert row["kind"] == "files" and row["prompt"] == "Edit: calc.py"
    assert base64.b64decode(row["payload"]["files"][0]["content_b64"]) == b"new"
    with pytest.raises(ActorBusy):  # one operation per Actor
        service.save_workspace_files("user1", [("notes.md", b"x")])


def test_conversation_view_and_editor_helpers():
    tasks = [
        {"task_id": "t1", "kind": "agent", "status": "SUCCEEDED", "prompt": "fix it",
         "error": None, "result": {"reply": "Fixed.", "tools_executed": 1,
                                   "files_written": ["calc.py"], "file_commands": [],
                                   "denied_calls": ["rm -rf /"],
                                   "last_test_status": "EXECUTION_ERROR"}},
        {"task_id": "t2", "kind": "files", "status": "SUCCEEDED", "prompt": "Edit: calc.py",
         "error": None, "result": {"reply": "Saved `calc.py` to the workspace."}},
        {"task_id": "t3", "kind": "agent", "status": "PENDING", "prompt": "again",
         "error": None, "result": None},
    ]
    events = [{"type": "TOOL_CALL", "task_id": "t1", "payload": {
        "tool": "run_command", "args": {"argv": ["rm", "-rf", "/"]},
        "status": "POLICY_DENIED", "executed": False, "stderr": "path outside workspace"}}]
    chat = chat_messages(tasks, events, {"status": "QUEUED", "queue_position": 1})
    assert [m["role"] for m in chat] == ["user", "assistant", "assistant", "user",
                                         "assistant", "user", "assistant"]
    assert chat[1]["metadata"]["title"].startswith("⛔ run_command: rm -rf / — refused")
    assert "Refused by policy (not executed): `rm -rf /`" in chat[2]["content"]
    assert "Last test run: failed" in chat[2]["content"]
    assert chat[3]["content"] == "📁 Edit: calc.py"
    assert "queue position 1" in chat[6]["content"]
    assert editor_text(b"print('hi')\n") == "print('hi')\n"
    assert editor_text(b"\x00\x01binary") is None
    assert editor_text("é".encode("latin-1")) is None
