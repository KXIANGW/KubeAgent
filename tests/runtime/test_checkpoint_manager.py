"""P4a (deterministic, real PostgreSQL): commit protocol, fencing, fallback, fail closed."""

from __future__ import annotations

import io
import tarfile
from pathlib import Path

import pytest
from langchain_core.messages import HumanMessage

from kubeagent.agent.graph import build_graph
from kubeagent.agent.models import ScriptedChatModel, demo_bugfix_trace
from kubeagent.agent.runner import RESTORE_ARGV, AgentRunner
from kubeagent.agent.tools import ToolResult
from kubeagent.checkpoint.manager import BACKUP_ARGV, CheckpointFailed, CheckpointManager
from kubeagent.config import load_settings
from kubeagent.db.database import Database
from kubeagent.runtime.controller import RuntimeController
from kubeagent.runtime.kube_exec import ExecResult
from kubeagent.runtime.pods import FakeKube
from kubeagent.runtime.runner import SandboxLost, StaleAssignment
from tests.runtime.helpers import GatedRunner

pytestmark = pytest.mark.db
REPO = Path(__file__).resolve().parents[2]


def ok(stdout=b"") -> ExecResult:
    return ExecResult(0, stdout, b"", False, False, False, False, 0.01)


class FakeStore:
    def __init__(self):
        self.objects: dict[str, bytes] = {}
        self.fail = False

    @staticmethod
    def key_for(actor_id, sha256):
        return f"workspaces/{actor_id}/{sha256}.tar.gz"

    def put(self, key, archive):
        if self.fail:
            raise CheckpointFailed("store down")
        self.objects[key] = archive.data

    def get(self, key, max_bytes):
        return self.objects[key]


class FakeSandbox:
    """Context whose /workspace is a dict; implements just the trusted exec argv used."""

    def __init__(self, settings, actor_id, epoch, task_id=""):
        self.settings, self.actor_id, self.epoch, self.task_id = settings, actor_id, epoch, task_id
        self.prompt = "fix"
        self.files: dict[str, bytes] = {}
        self.events: list[tuple[str, dict]] = []
        self.current = True

    def ensure_current(self):
        if not self.current:
            raise StaleAssignment("fenced")

    def emit(self, event_type, payload):
        self.events.append((event_type, payload))

    def exec(self, argv, stdin=None, timeout=None, max_stdout=None, stdout_sink=None,
             kill_on_output_limit=False):
        if argv == BACKUP_ARGV:
            raw = io.BytesIO()
            with tarfile.open(fileobj=raw, mode="w:gz") as tar:
                for name, data in sorted(self.files.items()):
                    info = tarfile.TarInfo(name)
                    info.size = len(data)
                    tar.addfile(info, io.BytesIO(data))
            stdout_sink.write(raw.getvalue())
            return ok()
        if argv == RESTORE_ARGV:
            with tarfile.open(fileobj=io.BytesIO(stdin), mode="r:gz") as tar:
                for member in tar.getmembers():
                    if member.isfile():
                        self.files[member.name] = tar.extractfile(member).read()
            return ok()
        if argv[:3] == ["python3", "-I", "-c"]:
            if "os.listdir('/workspace')" in argv[3]:  # empty check
                return ok() if not self.files else ExecResult(1, b"", b"", False, False,
                                                              False, False, 0.0)
            return ok(b"0")  # reaper: nothing left running
        raise AssertionError(f"unexpected exec {argv}")


class FakeTools:
    """Tools whose effect is a deterministic workspace change per call."""

    def __init__(self, sandbox):
        self.sandbox = sandbox
        self.calls: list[str] = []

    def call(self, name, args, call_id):
        self.calls.append(call_id)
        self.sandbox.files[f"{call_id}.txt"] = call_id.encode()
        return ToolResult(call_id, name, args, "SUCCESS", True, 0, output="ok")

    def quiesce(self):
        return 0


@pytest.fixture
def env(pg_url):
    settings = load_settings(actor_count=1, sandbox_slots=1)
    db = Database(pg_url, max_size=10)
    ctl = RuntimeController(settings, db, FakeKube(), GatedRunner())
    ctl.bootstrap()  # controller loop is not started: the test drives the manager directly
    actor_id = ctl.create_actor("user1", "User 1", "x")
    store = FakeStore()
    mgr = CheckpointManager(settings, db, store, seed_dir=REPO / settings.seed_project)
    yield settings, db, mgr, store, actor_id
    mgr.close()
    db.close()


def epoch_of(db, actor_id):
    with db.tx() as conn:
        return conn.execute("SELECT lease_epoch FROM actors WHERE actor_id=%s",
                            (actor_id,)).fetchone()["lease_epoch"]


def pointer(db, actor_id):
    with db.tx() as conn:
        return conn.execute("SELECT current_recovery_point_id FROM actors WHERE actor_id=%s",
                            (actor_id,)).fetchone()["current_recovery_point_id"]


def run_steps(mgr, sandbox, tools, n_commits):
    """Drive the real LangGraph graph, committing after each tool, stopping after n."""
    config, _ = mgr.graph_config(sandbox)
    graph = build_graph(ScriptedChatModel(turns=demo_bugfix_trace()), tools,
                        system_prompt="test", max_steps=20, checkpointer=mgr.saver)
    from kubeagent.agent.runner import _stream_last

    last = _stream_last(graph, {"messages": [HumanMessage("fix")], "steps": 0},
                        {**config, "recursion_limit": 10})
    ids = []
    for _ in range(n_commits):
        ids.append(mgr.commit(sandbox, tools, last["config"], last["values"]["steps"],
                              "tool_done"))
        last = _stream_last(graph, None, {"configurable": dict(last["config"]["configurable"])})
    return ids, last


def test_commit_pairs_exact_checkpoint_and_workspace(env):
    settings, db, mgr, store, actor_id = env
    sb = FakeSandbox(settings, actor_id, epoch_of(db, actor_id))
    tools = FakeTools(sb)
    ids, _ = run_steps(mgr, sb, tools, 3)
    assert pointer(db, actor_id) == ids[-1]
    rp = mgr.current_rp(actor_id)
    assert rp["step_id"] == 3 and rp["phase"] == "tool_done"
    # Exact checkpoint is addressable and is the step-3 boundary, not merely "latest".
    snap = mgr.saver.get_tuple({"configurable": {"thread_id": rp["graph_thread_id"],
                                                 "checkpoint_ns": "",
                                                 "checkpoint_id": rp["graph_checkpoint_id"]}})
    assert snap.checkpoint["channel_values"]["steps"] == 3
    # The paired object contains exactly the files written by steps 1..3.
    archive = store.objects[rp["workspace_key"]]
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as tar:
        assert sorted(m.name for m in tar.getmembers()) == [
            "call_1.txt", "call_2.txt", "call_3.txt"]
    kinds = [e for e, _ in sb.events]
    assert kinds.count("RECOVERY_POINT_COMMITTED") == 0  # committed events go to the DB
    with db.tx() as conn:
        n = conn.execute("SELECT count(*) AS n FROM events WHERE event_type="
                         "'RECOVERY_POINT_COMMITTED'").fetchone()["n"]
    assert n == 3


def test_stale_epoch_commit_rejected_and_pointer_unchanged(env):
    settings, db, mgr, store, actor_id = env
    sb = FakeSandbox(settings, actor_id, epoch_of(db, actor_id))
    tools = FakeTools(sb)
    ids, last = run_steps(mgr, sb, tools, 1)
    with db.tx() as conn:  # another controller decision revoked this lease
        conn.execute("UPDATE actors SET lease_epoch=lease_epoch+1 WHERE actor_id=%s",
                     (actor_id,))
    with pytest.raises(StaleAssignment):
        mgr.commit(sb, tools, last["config"], 2, "tool_done")
    assert pointer(db, actor_id) == ids[0]
    with db.tx() as conn:
        assert conn.execute("SELECT count(*) AS n FROM recovery_points").fetchone()["n"] == 1
        assert conn.execute("SELECT count(*) AS n FROM events WHERE event_type="
                            "'STALE_COMMIT_REJECTED'").fetchone()["n"] == 1


@pytest.mark.parametrize("failure", ["upload", "commit"])
def test_failed_checkpoint_keeps_previous_pointer(env, failure):
    settings, db, mgr, store, actor_id = env
    sb = FakeSandbox(settings, actor_id, epoch_of(db, actor_id))
    tools = FakeTools(sb)
    ids, last = run_steps(mgr, sb, tools, 1)
    mgr.fail_next = failure
    with pytest.raises((SandboxLost, CheckpointFailed)):
        mgr.commit(sb, tools, last["config"], 2, "tool_done")
    assert pointer(db, actor_id) == ids[0]
    config, rp = mgr.graph_config(sb)
    assert rp["rp_id"] == ids[0]
    assert config["configurable"]["checkpoint_id"] == rp["graph_checkpoint_id"]
    # The thread's latest checkpoint is newer (uncommitted) and must not be used.
    latest = mgr.saver.get_tuple({"configurable": {"thread_id": rp["graph_thread_id"],
                                                   "checkpoint_ns": ""}})
    assert latest.config["configurable"]["checkpoint_id"] != rp["graph_checkpoint_id"]


def test_restore_seed_then_committed_point(env):
    settings, db, mgr, store, actor_id = env
    fresh = FakeSandbox(settings, actor_id, epoch_of(db, actor_id))
    mgr.restore(fresh)
    assert "calc.py" in fresh.files and fresh.events[-1][1]["source"] == "seed"
    tools = FakeTools(fresh)
    run_steps(mgr, fresh, tools, 2)
    clean = FakeSandbox(settings, actor_id, epoch_of(db, actor_id))
    mgr.restore(clean)
    # Seed + committed steps 1-2; call_3 ran after the last commit and must not appear.
    assert "call_3.txt" in fresh.files
    assert set(clean.files) == set(fresh.files) - {"call_3.txt"}


def test_corrupt_latest_falls_back_to_previous_valid(env):
    settings, db, mgr, store, actor_id = env
    sb = FakeSandbox(settings, actor_id, epoch_of(db, actor_id))
    tools = FakeTools(sb)
    ids, _ = run_steps(mgr, sb, tools, 2)
    newest = mgr.current_rp(actor_id)
    store.objects[newest["workspace_key"]] = b"tampered"
    clean = FakeSandbox(settings, actor_id, epoch_of(db, actor_id))
    mgr.restore(clean)
    assert set(clean.files) == {"call_1.txt"}
    assert pointer(db, actor_id) == ids[0]
    with db.tx() as conn:
        bad = conn.execute("SELECT invalid_reason FROM recovery_points WHERE rp_id=%s",
                           (ids[1],)).fetchone()["invalid_reason"]
    assert bad == "CHECKSUM_MISMATCH"


def test_no_valid_point_fails_closed_instead_of_reseeding(env):
    settings, db, mgr, store, actor_id = env
    sb = FakeSandbox(settings, actor_id, epoch_of(db, actor_id))
    run_steps(mgr, sb, FakeTools(sb), 1)
    for key in store.objects:
        store.objects[key] = b"x"
    with pytest.raises(CheckpointFailed):
        mgr.restore(FakeSandbox(settings, actor_id, epoch_of(db, actor_id)))


def test_runner_resumes_from_committed_boundary(env):
    """AgentRunner with the manager: resume continues at the next step, no replay."""
    settings, db, mgr, store, actor_id = env
    with db.tx() as conn:
        conn.execute("INSERT INTO tasks (task_id, actor_id, prompt, status) "
                     "VALUES ('t1', %s, 'fix', 'RUNNING')", (actor_id,))
    sb = FakeSandbox(settings, actor_id, epoch_of(db, actor_id), task_id="t1")
    tools = FakeTools(sb)
    ids, _ = run_steps(mgr, sb, tools, 3)

    resumed = FakeSandbox(settings, actor_id, epoch_of(db, actor_id), task_id="t1")
    mgr.restore(resumed)
    runner = AgentRunner(lambda ctx: ScriptedChatModel(turns=demo_bugfix_trace()),
                         recovery=mgr)
    executed: list[str] = []

    class Tools(FakeTools):
        def call(self, name, args, call_id):
            executed.append(call_id)
            return super().call(name, args, call_id)

    import kubeagent.agent.runner as runner_mod

    original = runner_mod.SandboxTools
    runner_mod.SandboxTools = lambda ctx, secrets=None: Tools(ctx)  # type: ignore[assignment]
    try:
        outcome = runner.run(resumed)
    finally:
        runner_mod.SandboxTools = original
    assert outcome.success
    assert executed == ["call_4", "call_5"]  # steps 1-3 were not replayed
    resume_event = next(p for e, p in resumed.events if e == "WORKFLOW_RESUMED")
    assert resume_event["rp_id"] == ids[-1] and resume_event["step"] == 3
    rp = mgr.current_rp(actor_id)
    assert rp["phase"] == "task_done" and rp["task_id"] == "t1"
