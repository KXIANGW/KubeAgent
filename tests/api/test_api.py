"""P6a: REST API auth, ownership, busy handling, queue status and UI wiring (FakeKube)."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from kubeagent.api.app import create_app
from kubeagent.api.auth import SessionStore, hash_password, verify_password
from kubeagent.api.service import KubeAgentService
from kubeagent.config import load_settings
from kubeagent.db.database import Database
from kubeagent.runtime.controller import RuntimeController
from kubeagent.runtime.pods import FakeKube
from kubeagent.ui.page import lifecycle_rows, security_rows, tool_rows
from tests.runtime.helpers import GatedRunner, wait_for

pytestmark = pytest.mark.db


@pytest.fixture
def api(pg_url):
    settings = load_settings(actor_count=3, sandbox_slots=2, allocation_timeout_seconds=5,
                             idle_reclaim_when_queued=False)
    db = Database(pg_url, max_size=20)
    ctl = RuntimeController(settings, db, FakeKube(), GatedRunner(),
                            delete_confirm_timeout=1.0, loop_interval=0.05)
    ctl.bootstrap()
    for i in (1, 2, 3):
        ctl.create_actor(f"user{i}", f"User {i}", hash_password(f"pw-{i}-secret"))
    ctl.start()
    client = TestClient(create_app(KubeAgentService(ctl, SessionStore(db))))
    yield client, ctl
    for gate in ctl.runner.gates.values():
        gate.set()
    ctl.stop()
    db.close()


def login(client, n):
    r = client.post("/auth/login", json={"username": f"user{n}", "password": f"pw-{n}-secret"})
    assert r.status_code == 200
    return {"Authorization": f"Bearer {r.json()['token']}"}


def test_password_hashing():
    stored = hash_password("correct horse")
    assert stored.startswith("scrypt$") and "correct horse" not in stored
    assert verify_password("correct horse", stored)
    assert not verify_password("wrong", stored)
    assert not verify_password("x", "garbage")


def test_login_and_authentication_required(api):
    client, _ = api
    assert client.post("/auth/login", json={"username": "user1",
                                            "password": "wrong"}).status_code == 401
    assert client.post("/auth/login", json={"username": "nobody",
                                            "password": "x"}).status_code == 401
    assert client.get("/actor/me").status_code == 401
    assert client.get("/actor/me", headers={"Authorization": "Bearer forged"}).status_code == 401
    # A client cannot claim an identity by naming an actor id.
    assert client.post("/actor/tasks", json={"prompt": "x", "actor_id": "actor-user1"}
                       ).status_code == 401
    me = client.get("/actor/me", headers=login(client, 1)).json()
    assert me["actor_id"] == "actor-user1" and me["status"] == "CREATED"


def test_submit_busy_and_ownership(api):
    client, ctl = api
    h1, h2 = login(client, 1), login(client, 2)
    r = client.post("/actor/tasks", json={"prompt": "do work"}, headers=h1)
    assert r.status_code == 202
    task_id = r.json()["task_id"]
    busy = client.post("/actor/tasks", json={"prompt": "again"}, headers=h1)
    assert busy.status_code == 409
    assert busy.json()["detail"]["error"] == "actor_busy"
    assert busy.json()["detail"]["task_id"] == task_id
    # user2 can neither read user1's task nor its events (indistinguishable from absent).
    assert client.get(f"/tasks/{task_id}", headers=h2).status_code == 404
    assert client.get(f"/tasks/{task_id}/events", headers=h2).status_code == 404
    assert client.get("/tasks/does-not-exist", headers=h2).status_code == 404
    assert client.get(f"/tasks/{task_id}", headers=h1).json()["status"] in (
        "PENDING", "RUNNING")
    ctl.runner.release("actor-user1")
    wait_for(lambda: client.get(f"/tasks/{task_id}", headers=h1).json()["status"]
             == "SUCCEEDED")
    events = client.get(f"/tasks/{task_id}/events", headers=h1).json()
    types = [e["type"] for e in events]
    assert "TASK_ACCEPTED" in types and "TASK_SUCCEEDED" in types
    cursor = events[1]["event_id"]
    later = client.get(f"/tasks/{task_id}/events", params={"after": cursor}, headers=h1).json()
    assert [e["event_id"] for e in later] == [e["event_id"] for e in events[2:]]
    mine = client.get("/actor/me/events", headers=h2).json()
    assert all(e["type"] != "TASK_ACCEPTED" for e in mine)  # nothing of user1 leaks


def test_third_user_is_queued_and_status_matches_db(api):
    client, ctl = api
    headers = [login(client, n) for n in (1, 2, 3)]
    for h in headers[:2]:
        assert client.post("/actor/tasks", json={"prompt": "t"}, headers=h).status_code == 202
    wait_for(lambda: all(client.get("/actor/me", headers=h).json()["status"] == "RUNNING"
                         for h in headers[:2]))
    r = client.post("/actor/tasks", json={"prompt": "t"}, headers=headers[2])
    assert r.status_code == 202 and r.json()["mode"] == "queued"
    me3 = client.get("/actor/me", headers=headers[2]).json()
    assert me3["status"] == "QUEUED" and me3["queue_position"] == 1
    db_status = {a["actor_id"]: a["status"] for a in ctl.snapshot()["actors"]}
    for n, h in zip((1, 2, 3), headers, strict=True):
        assert client.get("/actor/me", headers=h).json()["status"] == db_status[f"actor-user{n}"]
    pods = {a["pod_name"] for a in ctl.snapshot()["actors"] if a["pod_name"]}
    assert pods == set(ctl.kube.pods)  # UI/DB view matches the (fake) cluster
    ctl.runner.release("actor-user3")
    ctl.runner.release("actor-user1")
    wait_for(lambda: client.get("/actor/me", headers=headers[0]).json()["status"] == "IDLE")
    # IDLE still holds its worker (until the idle timeout): user3 keeps waiting.
    assert client.get("/actor/me", headers=headers[2]).json()["status"] == "QUEUED"
    assert ctl.suspend_actor("actor-user1")  # what the idle monitor does after 60 s
    wait_for(lambda: client.get("/actor/me", headers=headers[2]).json()["status"]
             in ("RUNNING", "IDLE"), timeout=10)


def test_health_and_validation(api):
    client, _ = api
    health = client.get("/health").json()
    assert health == {"status": "ok", "database": True}
    h = login(client, 1)
    assert client.post("/actor/tasks", json={"prompt": ""}, headers=h).status_code == 422
    assert client.post("/actor/tasks", json={"prompt": "x" * 9000},
                       headers=h).status_code == 422
    assert client.get("/ui/").status_code == 200  # single-page UI is mounted
    assert client.get("/docs").status_code == 404


def test_ui_rows_distinguish_policy_denial_from_execution():
    events = [
        {"type": "TOOL_CALL", "created_at": "2026-12-06T10:00:01", "payload": {
            "tool": "run_command", "args": {"argv": ["rm", "-rf", "/"]},
            "status": "POLICY_DENIED", "executed": False, "exit_code": None,
            "duration_ms": 0, "stderr": "path outside workspace: '/'"}},
        {"type": "TOOL_CALL", "created_at": "2026-12-06T10:00:02", "payload": {
            "tool": "run_command", "args": {"argv": ["python3", "-c", "open('/usr/x','w')"]},
            "status": "EXECUTION_ERROR", "executed": True, "exit_code": 1,
            "duration_ms": 120, "stdout": "", "stderr": "PermissionError"}},
    ]
    rows = tool_rows(events)
    assert rows[0][3:6] == ["POLICY_DENIED", "NO", ""]
    assert rows[1][3:6] == ["EXECUTION_ERROR", "yes", 1]
    sec = security_rows(events, [{"type": "ACTOR_FENCED", "created_at": "2026-12-06T10:00:03",
                                  "payload": {"old_epoch": 1}}])
    assert [r[1] for r in sec] == ["POLICY_DENIED (not executed)", "ACTOR_FENCED"]
    life = lifecycle_rows([{"type": "ACTOR_STATUS", "created_at": "2026-12-06T10:00:00",
                            "payload": {"from": "IDLE", "to": "CHECKPOINTING",
                                        "reason": "idle timeout"}}])
    assert "IDLE → CHECKPOINTING" in life[0][2]
