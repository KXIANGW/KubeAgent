"""Sandbox Pool acceptance with FakeKube and a disposable PostgreSQL database."""

from __future__ import annotations

import re
import threading
from concurrent.futures import ThreadPoolExecutor

import psycopg
import pytest

from kubeagent.agent.runner import SeedLifecycle
from kubeagent.api.auth import SessionStore
from kubeagent.api.service import KubeAgentService
from kubeagent.db.database import Database
from kubeagent.runtime.controller import RuntimeController
from kubeagent.runtime.pods import (
    LABEL_ACTOR,
    LABEL_ASSIGNMENT,
    LABEL_EPOCH,
    LABEL_POOL,
    LABEL_SLOT,
    FakeKube,
    KubeUnavailable,
    build_sandbox_pod,
)
from kubeagent.runtime.runner import TaskContext
from kubeagent.ui.page import status_markdown
from tests.conftest import project_test_settings
from tests.runtime.helpers import GatedRunner, wait_for
from tests.runtime.test_checkpoint_manager import FakeSandbox

pytestmark = pytest.mark.db


class CountingKube(FakeKube):
    peak_pods = 0

    def _add(self, name, manifest):
        pod = super()._add(name, manifest)
        # create_pod holds the fake's lock, so even transient overshoots are recorded.
        self.peak_pods = max(self.peak_pods, len(self.pods))
        return pod


@pytest.fixture
def make_pool(pg_url):
    controllers = []

    def make(kube=None, **overrides):
        # Early reclaim explicitly on (the code default): the project YAML may turn it off.
        settings = project_test_settings(**{
            "standby_min": 1, "sandbox_slots": 2, "actor_count": 3,
            "idle_timeout_seconds": 3600, "allocation_timeout_seconds": 5,
            "idle_reclaim_when_queued": True, **overrides})
        db = Database(pg_url)
        ctl = RuntimeController(settings, db, kube or CountingKube(), GatedRunner(),
                                delete_confirm_timeout=0, loop_interval=0.05)
        controllers.append(ctl)
        ctl.bootstrap()
        for user in ("a", "b", "c"):
            ctl.create_actor(user, user, "x")
        return ctl

    yield make
    for ctl in controllers:
        for user in ("a", "b", "c"):
            ctl.runner.release(f"actor-{user}")
        ctl.stop()
        ctl.db.close()


def slots(ctl, state):
    return [s for s in ctl.snapshot()["slots"] if s["state"] == state]


def warm(ctl):
    ctl.pool_tick()
    return wait_for(lambda: slots(ctl, "STANDBY"))[0]


def events(ctl, kind):
    return [e for e in ctl.list_events() if e["event_type"] == kind]


def queue_task(ctl, user):
    ctl.runner.release(f"actor-{user}")
    return ctl.submit_task(user, "test")["task_id"]


def test_single_use_standby_and_replenish(make_pool):
    ctl = make_pool()
    first = warm(ctl)
    assert all(first[key] is None for key in ("actor_id", "assignment_id", "lease_epoch"))
    name = first["pod_name"]
    assert re.fullmatch(r"ka-standby-s1-[0-9a-f]{8}", name)
    manifest = ctl.kube.manifests[name]
    labels = manifest["metadata"]["labels"]
    assert labels[LABEL_SLOT] == "1" and labels[LABEL_POOL] == "standby"
    assert {LABEL_ACTOR, LABEL_ASSIGNMENT, LABEL_EPOCH}.isdisjoint(labels)
    leased = build_sandbox_pod(ctl.settings, name="leased", actor_id="actor-a",
                               assignment_id="test", epoch=1, slot_id=1)
    assert manifest["spec"] == leased["spec"]

    status = KubeAgentService(ctl, SessionStore(ctl.db)).actor_status("a")
    assert status["pool"] == {"standby": 1, "warming": 0}
    assert "1 standby, 0 warming" in status_markdown(status)

    ctl.start()
    task = queue_task(ctl, "a")
    wait_for(lambda: ctl.get_task(task)["status"] == "SUCCEEDED")
    actor = ctl.actor_for_user("a")
    assert actor["pod_uid"] == first["pod_uid"] == ctl.runner.contexts[0].pod_uid
    assert events(ctl, "ALLOCATION_RESERVED")[0]["payload"]["source"] == "standby"
    assert events(ctl, "POD_READY")[0]["payload"]["ready_seconds"] < 0.1
    labels = ctl.kube.get_pod(name).labels
    assert labels[LABEL_POOL] == "leased" and labels[LABEL_ACTOR] == actor["actor_id"]
    assert labels[LABEL_ASSIGNMENT] == actor["assignment_id"]
    assert labels[LABEL_EPOCH] == str(actor["lease_epoch"])
    refill = wait_for(lambda: slots(ctl, "STANDBY"))[0]
    assert refill["slot_id"] == 2 and refill["pod_uid"] != first["pod_uid"]
    assert ctl.suspend_actor("actor-a")
    assert ctl.kube.get_pod(name) is None
    assert ctl.kube.peak_pods == 2


def test_disabled_pool_returns_to_zero(make_pool):
    ctl = make_pool(standby_min=0)
    ctl.tick()
    assert not ctl.kube.created
    task = queue_task(ctl, "a")
    ctl.scheduler_tick()
    wait_for(lambda: ctl.get_task(task)["status"] == "SUCCEEDED")
    assert events(ctl, "ALLOCATION_RESERVED")[0]["payload"]["source"] == "on_demand"
    assert ctl.suspend_actor("actor-a")
    ctl.tick()
    assert len(slots(ctl, "FREE")) == 2 and not ctl.kube.pods


def test_queue_priority_fifo_and_capacity(make_pool):
    ctl = make_pool()
    first = warm(ctl)
    for user in ("c", "a", "b"):
        ctl.submit_task(user, "test")
    allocated = ctl.scheduler_tick()
    assert [a.actor_id for a in allocated] == ["actor-c", "actor-a"]
    assert allocated[0].standby_uid == first["pod_uid"]
    wait_for(lambda: len(ctl.runner.running()) == 2)
    ctl.runner.release("actor-c")
    wait_for(lambda: ctl.actor_for_user("c")["status"] == "IDLE")
    assert ctl.suspend_actor("actor-c")
    ctl.pool_tick()
    assert len(slots(ctl, "FREE")) == 1 and len(ctl.kube.created) == 2
    assert [a.actor_id for a in ctl.scheduler_tick()] == ["actor-b"]
    wait_for(lambda: "actor-b" in ctl.runner.running())
    assert [e["payload"]["source"] for e in events(ctl, "ALLOCATION_RESERVED")] == [
        "standby", "on_demand", "on_demand"]
    assert len(ctl.kube.created) == 3 and ctl.kube.peak_pods == 2


def test_contended_fifo_head_keeps_standby_for_first_actor(make_pool):
    ctl = make_pool()
    first = warm(ctl)
    queue_task(ctl, "a")
    queue_task(ctl, "b")
    with ctl.db.tx() as conn:
        conn.execute("SELECT 1 FROM allocation_queue WHERE actor_id='actor-a' FOR UPDATE")
        assert not ctl.scheduler_tick()
        ctl.pool_tick()
        assert slots(ctl, "FREE") and len(ctl.kube.created) == 1
    first_lease, second_lease = ctl.scheduler_tick()
    assert first_lease.actor_id == "actor-a" and first_lease.standby_uid == first["pod_uid"]
    assert second_lease.actor_id == "actor-b" and second_lease.standby_uid is None


@pytest.mark.parametrize("failure", ["deleted", "terminal", "excluded"])
def test_lost_standby_is_removed_and_rebuilt(make_pool, failure):
    ctl = make_pool()
    old = warm(ctl)
    name = old["pod_name"]
    if failure == "excluded":
        ctl.exclude_node(old["node_name"])
    else:
        if failure == "deleted":
            ctl.kube.kill(name)
        else:
            ctl.kube.set_state(name, phase="Failed", ready=False)
        ctl.pod_monitor_tick(force=True)
    wait_for(lambda: len(slots(ctl, "FREE")) == 2)
    assert ctl.kube.get_pod(name) is None
    fresh = warm(ctl)
    assert fresh["pod_uid"] != old["pod_uid"]
    if failure == "excluded":
        assert fresh["node_name"] != old["node_name"]
        affinity = ctl.kube.manifests[fresh["pod_name"]]["spec"]["affinity"]["nodeAffinity"]
        terms = affinity["requiredDuringSchedulingIgnoredDuringExecution"]["nodeSelectorTerms"]
        assert terms[0]["matchExpressions"] == [
            {"key": "kubernetes.io/hostname", "operator": "NotIn", "values": [old["node_name"]]}]


@pytest.mark.parametrize("replaced", [True, False])
def test_unknown_standby_keeps_capacity_until_gone(make_pool, replaced):
    ctl = make_pool(sandbox_slots=1)
    old = warm(ctl)
    name = old["pod_name"]
    if replaced:
        ctl.kube.set_state(name, uid="unknown-replacement")
    else:
        ctl.kube.stuck_deletes.add(name)
        ctl.kube.set_state(name, deleting=True)
    ctl.pod_monitor_tick(force=True)
    wait_for(lambda: slots(ctl, "QUARANTINED"))
    ctl.quarantine_tick()
    ctl.pool_tick()
    assert len(ctl.kube.created) == 1 and ctl.kube.get_pod(name)
    ctl.kube.kill(name)
    ctl.quarantine_tick()
    assert warm(ctl)["pod_uid"] != old["pod_uid"]


def test_standby_lost_between_reserve_and_verify_retries(make_pool):
    ctl = make_pool(sandbox_slots=1)
    old = warm(ctl)
    task = queue_task(ctl, "a")
    alloc = ctl._reserve_next()
    assert alloc.standby_uid == old["pod_uid"] == ctl.actor_for_user("a")["pod_uid"]
    ctl.kube.kill(alloc.pod_name)
    ctl._provision_and_run(alloc)
    assert ctl.actor_for_user("a")["status"] == "QUEUED"
    assert events(ctl, "ALLOCATION_FAILED")[0]["payload"]["pod_cleanup_confirmed"]
    ctl.tick()
    wait_for(lambda: ctl.get_task(task)["status"] == "SUCCEEDED")
    assert ctl.runner.contexts[0].pod_uid != old["pod_uid"]
    assert ctl.runner.contexts[0].epoch > alloc.epoch


def test_node_failure_fences_reserved_standby_and_retries_once(make_pool):
    ctl = make_pool(sandbox_slots=1)
    old = warm(ctl)
    task = queue_task(ctl, "a")
    lease = ctl._reserve_next()
    ctl.health.confirm_node_failure(old["node_name"], 60)
    wait_for(lambda: ctl.actor_for_user("a")["status"] == "QUEUED")
    ctl.scheduler_tick()
    wait_for(lambda: ctl.get_task(task)["status"] == "SUCCEEDED")
    ctl._provision_and_run(lease)  # late callback on the fenced assignment
    actor = ctl.actor_for_user("a")
    assert actor["node_name"] != old["node_name"] and actor["lease_epoch"] > lease.epoch
    assert actor["status"] == "IDLE" and actor["pod_uid"] == slots(ctl, "ASSIGNED")[0]["pod_uid"]
    assert len(ctl.runner.contexts) == 1 and ctl.kube.peak_pods == 1


def test_failed_label_patch_is_observable_and_lease_still_runs(make_pool, monkeypatch):
    ctl = make_pool()
    old = warm(ctl)

    def fail_patch(name, uid, labels):
        raise KubeUnavailable("patch denied")

    monkeypatch.setattr(ctl.kube, "patch_pod_labels", fail_patch)
    task = queue_task(ctl, "a")
    ctl.scheduler_tick()
    wait_for(lambda: ctl.get_task(task)["status"] == "SUCCEEDED")
    assert events(ctl, "POD_LABEL_PATCH_FAILED")[0]["payload"]["pod_uid"] == old["pod_uid"]
    assert ctl.runner.contexts[0].pod_uid == old["pod_uid"]
    assert ctl.kube.get_pod(old["pod_name"]).labels[LABEL_POOL] == "standby"
    assert not slots(ctl, "STANDBY")


def test_dirty_standby_fails_empty_check_before_task_runs(make_pool, monkeypatch, tmp_path):
    ctl = make_pool(sandbox_slots=1)
    dirty = warm(ctl)
    (tmp_path / "seed.py").write_text("print(42)")
    ctl.lifecycle = SeedLifecycle(tmp_path)
    workspaces = {}

    def fake_exec(ctx, argv, **kwargs):
        if ctx.pod_uid not in workspaces:
            sandbox = FakeSandbox(ctx.settings, ctx.actor_id, ctx.epoch)
            if ctx.pod_uid == dirty["pod_uid"]:
                sandbox.files["unexpected"] = b"dirty"
            workspaces[ctx.pod_uid] = sandbox
        return workspaces[ctx.pod_uid].exec(argv, **kwargs)

    monkeypatch.setattr(TaskContext, "exec", fake_exec)
    task = queue_task(ctl, "a")
    ctl.scheduler_tick()
    wait_for(lambda: events(ctl, "ALLOCATION_FAILED"))
    assert ctl.kube.get_pod(dirty["pod_name"]) is None
    assert not ctl.runner.contexts
    ctl.scheduler_tick()
    wait_for(lambda: ctl.get_task(task)["status"] == "SUCCEEDED")
    fresh, = ctl.runner.contexts
    assert fresh.pod_uid != dirty["pod_uid"]
    assert workspaces[fresh.pod_uid].files == {"seed.py": b"print(42)"}


@pytest.mark.parametrize("enabled", [True, False])
def test_early_reclaim_under_queue_pressure(make_pool, enabled):
    ctl = make_pool(sandbox_slots=1, standby_min=0, idle_reclaim_when_queued=enabled)
    first = queue_task(ctl, "a")
    ctl.scheduler_tick()
    wait_for(lambda: ctl.get_task(first)["status"] == "SUCCEEDED" and not ctl.busy_actors())
    second = queue_task(ctl, "b")
    if enabled:
        ctl.start()
        wait_for(lambda: ctl.get_task(second)["status"] == "SUCCEEDED")
        assert ctl.actor_for_user("a")["status"] == "SUSPENDED"
        event, = events(ctl, "IDLE_RECLAIM_EARLY")
        assert event["actor_id"] == "actor-a"
        assert event["payload"]["waiting"] == 1 and event["payload"]["idle_seconds"] < 10
    else:
        ctl.tick()
        assert ctl.actor_for_user("a")["status"] == "IDLE"
        assert ctl.actor_for_user("b")["status"] == "QUEUED"
        assert not events(ctl, "IDLE_RECLAIM_EARLY")


def test_concurrent_pool_ticks_count_warming_reservations(make_pool, monkeypatch):
    ctl = make_pool(sandbox_slots=3, standby_min=2)
    create = ctl.kube.create_pod
    gate = threading.Event()

    def delayed_create(manifest):
        assert gate.wait(5)
        return create(manifest)

    monkeypatch.setattr(ctl.kube, "create_pod", delayed_create)
    try:
        with ThreadPoolExecutor(4) as executor:
            list(executor.map(lambda _: ctl.pool_tick(), range(8)))
        ctl.pool_tick()
        assert len(slots(ctl, "WARMING")) == 2 and len(slots(ctl, "FREE")) == 1
    finally:
        gate.set()
    wait_for(lambda: len(slots(ctl, "STANDBY")) == 2)
    assert ctl.kube.peak_pods == 2


@pytest.mark.parametrize("stuck", [False, True])
def test_warming_timeout_requires_confirmed_cleanup(make_pool, monkeypatch, stuck):
    kube = CountingKube(ready_delay=60)
    ctl = make_pool(kube, sandbox_slots=1, allocation_timeout_seconds=0.05)
    create = kube.create_pod

    def create_pending(manifest):
        pod = create(manifest)
        if stuck:
            kube.stuck_deletes.add(pod.name)
        return pod

    monkeypatch.setattr(kube, "create_pod", create_pending)
    ctl.pool_tick()
    wait_for(lambda: kube.deleted)
    if stuck:
        assert wait_for(lambda: slots(ctl, "QUARANTINED"))[0]["pod_uid"] is not None
        ctl.pool_tick()
        assert len(kube.created) == 1
        kube.kill(kube.created[0])
        ctl.quarantine_tick()
    assert wait_for(lambda: slots(ctl, "FREE"))
    kube.ready_delay = 0
    assert warm(ctl)["pod_name"] != kube.created[0]
    assert kube.peak_pods == 1


def test_early_reclaim_only_suspends_oldest_while_checkpointing(make_pool, monkeypatch):
    ctl = make_pool(standby_min=0)
    for user in ("a", "b"):
        task = queue_task(ctl, user)
        ctl.scheduler_tick()
        wait_for(lambda task=task: ctl.get_task(task)["status"] == "SUCCEEDED"
                 and not ctl.busy_actors())
    gate = threading.Event()
    monkeypatch.setattr(ctl.lifecycle, "before_suspend", lambda _: gate.wait(5))
    queue_task(ctl, "c")
    try:
        assert ctl.idle_tick() == ["actor-a"]
        wait_for(lambda: ctl.actor_for_user("a")["status"] == "CHECKPOINTING")
        assert not ctl.idle_tick()
        assert ctl.actor_for_user("b")["status"] == "IDLE"
    finally:
        gate.set()
    wait_for(lambda: ctl.actor_for_user("a")["status"] == "SUSPENDED")
    ctl.tick()
    wait_for(lambda: "actor-c" in ctl.runner.running())
    assert [e["actor_id"] for e in events(ctl, "IDLE_RECLAIM_EARLY")] == ["actor-a"]


def test_warming_slot_prevents_early_reclaim(make_pool, monkeypatch):
    ctl = make_pool()
    first = queue_task(ctl, "a")
    ctl.scheduler_tick()
    wait_for(lambda: ctl.get_task(first)["status"] == "SUCCEEDED" and not ctl.busy_actors())
    create = ctl.kube.create_pod
    gate = threading.Event()

    def delay(manifest):
        assert gate.wait(5)
        return create(manifest)

    monkeypatch.setattr(ctl.kube, "create_pod", delay)
    try:
        ctl.pool_tick()
        queue_task(ctl, "b")
        ctl.tick()
        assert slots(ctl, "WARMING") and not events(ctl, "IDLE_RECLAIM_EARLY")
        assert ctl.actor_for_user("a")["status"] == "IDLE"
    finally:
        gate.set()
    wait_for(lambda: slots(ctl, "STANDBY"))
    assert ctl.scheduler_tick()[0].standby_uid is not None


@pytest.mark.parametrize("state", ["STANDBY", "WARMING"])
def test_startup_discards_old_pool_and_rebuilds(make_pool, state):
    ctl = make_pool()
    old = warm(ctl)
    if state == "WARMING":
        # Crash after create and before recording the Ready UID.
        with ctl.db.tx() as conn:
            conn.execute("UPDATE worker_slots SET state='WARMING', pod_uid=NULL, node_name=NULL "
                         "WHERE slot_id=%s", (old["slot_id"],))
    stats = ctl.startup_reconcile()
    assert stats["pods_deleted"] == 1 and stats["actors_recovered"] == 0
    assert len(slots(ctl, "FREE")) == 2 and not ctl.kube.pods
    assert warm(ctl)["pod_uid"] != old["pod_uid"]


def test_migration_replaces_legacy_state_check_idempotently(make_pool):
    ctl = make_pool()
    with ctl.db.tx() as conn:
        conn.execute("ALTER TABLE worker_slots DROP CONSTRAINT worker_slots_state_check")
        conn.execute("ALTER TABLE worker_slots ADD CONSTRAINT worker_slots_state_check "
                     "CHECK (state IN ('FREE','RESERVED','ASSIGNED','RELEASING','QUARANTINED'))")
    with pytest.raises(psycopg.errors.CheckViolation), ctl.db.tx() as conn:
        conn.execute("UPDATE worker_slots SET state='STANDBY', pod_name='pod', "
                     "pod_uid='uid', node_name='node' WHERE slot_id=1")
    ctl.db.migrate()
    first = warm(ctl)
    ctl.db.migrate()
    assert slots(ctl, "STANDBY") == [first]
    with pytest.raises(psycopg.errors.CheckViolation), ctl.db.tx() as conn:
        conn.execute("UPDATE worker_slots SET actor_id='actor-a' WHERE state='STANDBY'")
