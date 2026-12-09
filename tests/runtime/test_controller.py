"""P2 acceptance (deterministic): Actor/Worker separation, FIFO, capacity, fencing, hold."""

from __future__ import annotations

import psycopg
import pytest

from kubeagent.actor.models import IllegalTransition, check_transition
from kubeagent.config import load_settings
from kubeagent.db.database import Database
from kubeagent.runtime.controller import ActorBusy, CapacityError, RuntimeController
from kubeagent.runtime.pods import FakeKube, KubeUnavailable, PodFailed
from kubeagent.runtime.runner import TaskOutcome
from tests.runtime.helpers import GatedRunner, wait_for

pytestmark = pytest.mark.db


@pytest.fixture
def make_controller(pg_url):
    made = []

    def factory(actors=3, slots=2, kube=None, runner=None, start=True, **kw):
        settings = load_settings(actor_count=actors, sandbox_slots=slots,
                                 allocation_timeout_seconds=5, idle_reclaim_when_queued=False)
        db = Database(pg_url, max_size=20)
        ctl = RuntimeController(settings, db, kube or FakeKube(), runner or GatedRunner(),
                                delete_confirm_timeout=1.0, loop_interval=0.05, **kw)
        ctl.bootstrap()
        for i in range(actors):
            ctl.create_actor(f"user{i + 1}", f"User {i + 1}", "x")
        if start:
            ctl.start()
        made.append(ctl)
        return ctl

    yield factory
    for ctl in made:
        for gate in ctl.runner.gates.values() if isinstance(ctl.runner, GatedRunner) else []:
            gate.set()
        ctl.stop()
        ctl.db.close()


def actor(ctl, n):
    return ctl.actor_for_user(f"user{n}")


def statuses(ctl):
    return {a["actor_id"]: a["status"] for a in ctl.snapshot()["actors"]}


def test_lifecycle_transition_table():
    check_transition("a", "CREATED", "QUEUED")
    check_transition("a", "IDLE", "RUNNING")
    with pytest.raises(IllegalTransition):
        check_transition("a", "SUSPENDED", "RUNNING")  # must go through the queue
    with pytest.raises(IllegalTransition):
        check_transition("a", "IDLE", "QUEUED")  # holding a worker: never re-enqueue


def test_three_actors_two_slots(make_controller):
    ctl = make_controller()
    kube, runner = ctl.kube, ctl.runner
    for n in (1, 2, 3):
        assert ctl.submit_task(f"user{n}", f"task {n}")["mode"] == "queued"
    wait_for(lambda: len(runner.running()) == 2)
    snap = ctl.snapshot()
    assert sorted(s["state"] for s in snap["slots"]) == ["ASSIGNED", "ASSIGNED"]
    assert statuses(ctl) == {"actor-user1": "RUNNING", "actor-user2": "RUNNING",
                             "actor-user3": "QUEUED"}
    assert [q["actor_id"] for q in snap["queue"]] == ["actor-user3"]
    assert len(kube.pods) == 2  # no Pod exists for the waiting actor
    assert actor(ctl, 3)["pod_name"] is None

    # Task completion -> IDLE keeps the worker (60s idle hold); queue still waits.
    runner.release("actor-user1")
    wait_for(lambda: statuses(ctl)["actor-user1"] == "IDLE")
    assert statuses(ctl)["actor-user3"] == "QUEUED" and len(kube.pods) == 2

    # Releasing the idle worker lets the FIFO head get a clean, new Pod.
    old_pod = actor(ctl, 1)["pod_name"]
    assert ctl.suspend_actor("actor-user1")
    wait_for(lambda: statuses(ctl)["actor-user3"] == "RUNNING")
    a3 = actor(ctl, 3)
    assert a3["pod_name"] not in (old_pod, actor(ctl, 2)["pod_name"])
    assert old_pod in kube.deleted and old_pod not in kube.pods
    assert len(kube.pods) == 2  # never above logical capacity
    assert statuses(ctl)["actor-user1"] == "SUSPENDED"


def test_fifo_order_with_single_slot(make_controller):
    ctl = make_controller(actors=3, slots=1)
    order = []
    ctl.runner.on_run = lambda c: order.append(c.actor_id)
    for n in (2, 3, 1):
        ctl.submit_task(f"user{n}", "t")
    for expected in ("actor-user2", "actor-user3", "actor-user1"):
        wait_for(lambda e=expected: order and order[-1] == e)
        ctl.runner.release(expected)
        wait_for(lambda e=expected: statuses(ctl)[e] == "IDLE")
        ctl.suspend_actor(expected)
    assert order == ["actor-user2", "actor-user3", "actor-user1"]


def test_idle_actor_reuses_worker_without_requeue(make_controller):
    ctl = make_controller()
    ctl.submit_task("user1", "first")
    wait_for(lambda: "actor-user1" in ctl.runner.running())
    ctl.runner.release("actor-user1")
    wait_for(lambda: statuses(ctl)["actor-user1"] == "IDLE")
    pod_before = actor(ctl, 1)["pod_uid"]
    result = ctl.submit_task("user1", "second")
    assert result["mode"] == "direct"
    wait_for(lambda: len(ctl.runner.contexts) == 2)
    assert ctl.runner.contexts[1].pod_uid == pod_before
    with ctl.db.tx() as conn:
        n = conn.execute("SELECT count(*) AS n FROM allocation_queue WHERE actor_id=%s",
                         ("actor-user1",)).fetchone()["n"]
    assert n == 1  # only the first allocation; no re-enqueue while holding the worker
    assert len(ctl.kube.created) == 1


def test_busy_actor_rejects_second_task(make_controller):
    ctl = make_controller()
    ctl.submit_task("user1", "first")
    with pytest.raises(ActorBusy):
        ctl.submit_task("user1", "second")
    wait_for(lambda: "actor-user1" in ctl.runner.running())
    with pytest.raises(ActorBusy):
        ctl.submit_task("user1", "third")


def test_db_constraints_enforce_invariants(make_controller):
    ctl = make_controller(start=False)
    ctl.submit_task("user1", "t")
    with ctl.db.tx() as conn, pytest.raises(psycopg.errors.UniqueViolation):
        conn.execute("INSERT INTO tasks (task_id, actor_id, prompt) VALUES ('x','actor-user1','p')")
    with ctl.db.tx() as conn, pytest.raises(psycopg.errors.UniqueViolation):
        conn.execute("INSERT INTO allocation_queue (actor_id, reason) "
                     "VALUES ('actor-user1','RESUME')")
    with ctl.db.tx() as conn, pytest.raises(psycopg.errors.CheckViolation):
        conn.execute("UPDATE worker_slots SET state='ASSIGNED' WHERE slot_id=1")
    with ctl.db.tx() as conn:
        conn.execute("UPDATE worker_slots SET state='RESERVED', actor_id='actor-user1', "
                     "assignment_id='a1', pod_name='p' WHERE slot_id=1")
        with pytest.raises(psycopg.errors.UniqueViolation):
            conn.execute("UPDATE worker_slots SET state='RESERVED', actor_id='actor-user1', "
                         "assignment_id='a2', pod_name='q' WHERE slot_id=2")


def test_capacity_limits(make_controller, pg_url):
    ctl = make_controller(actors=3, start=False)
    with pytest.raises(CapacityError):
        ctl.create_actor("user4", "User 4", "x")
    big = make_controller(actors=5, slots=3, start=False)
    assert len(big.snapshot()["slots"]) == 3
    with pytest.raises(Exception):  # noqa: B017 - pydantic ValidationError
        load_settings(actor_count=6)
    with pytest.raises(Exception):  # noqa: B017
        load_settings(sandbox_slots=4)


def test_five_actors_three_slots_respects_capacity(make_controller):
    ctl = make_controller(actors=5, slots=3)
    for n in range(1, 6):
        ctl.submit_task(f"user{n}", "t")
    wait_for(lambda: len(ctl.runner.running()) == 3)
    assert len(ctl.kube.pods) == 3
    assert sum(1 for s in statuses(ctl).values() if s == "QUEUED") == 2


def test_create_failure_releases_slot_and_retries(make_controller):
    kube = FakeKube()
    kube.fail_create = [PodFailed("injected")]
    ctl = make_controller(kube=kube)
    ctl.submit_task("user1", "t")
    wait_for(lambda: "actor-user1" in ctl.runner.running())
    events = [e["event_type"] for e in ctl.list_events(actor_id="actor-user1")]
    assert "ALLOCATION_FAILED" in events
    assert len(kube.pods) == 1


def test_allocation_attempts_exhausted_marks_failed(make_controller):
    kube = FakeKube()
    kube.fail_create = [PodFailed("x"), PodFailed("y"), PodFailed("z")]
    ctl = make_controller(kube=kube)
    task = ctl.submit_task("user1", "t")
    wait_for(lambda: statuses(ctl)["actor-user1"] == "FAILED")
    assert ctl.get_task(task["task_id"])["status"] == "FAILED"
    assert all(s["state"] == "FREE" for s in ctl.snapshot()["slots"])
    # A new task on a failed actor goes back through the queue.
    assert ctl.submit_task("user1", "again")["mode"] == "queued"
    wait_for(lambda: "actor-user1" in ctl.runner.running())


def test_lost_create_response_does_not_duplicate_pod(make_controller):
    kube = FakeKube()
    lost = KubeUnavailable("response lost")
    lost.created = True  # the API server created the Pod but the client saw an error
    kube.fail_create = [lost]
    ctl = make_controller(kube=kube)
    ctl.submit_task("user1", "t")
    wait_for(lambda: "actor-user1" in ctl.runner.running())
    assert kube.created == [actor(ctl, 1)["pod_name"]]  # exactly one Pod


def test_unknown_create_outcome_holds_slot(make_controller):
    kube = FakeKube()
    ctl = make_controller(kube=kube, actors=2, slots=2)

    real_get = kube.get_pod
    calls = {"n": 0}

    def flaky_get(name):
        if name.startswith("ka-actor-user1-e1"):
            calls["n"] += 1
            raise KubeUnavailable("api flaking")
        return real_get(name)

    kube.get_pod = flaky_get
    kube.fail_create = [KubeUnavailable("timeout")]
    ctl.submit_task("user1", "t")
    wait_for(lambda: any(s["state"] == "QUARANTINED" for s in ctl.snapshot()["slots"]))
    # The actor is retried on the remaining free slot; capacity never exceeded.
    wait_for(lambda: "actor-user1" in ctl.runner.running())
    states = sorted(s["state"] for s in ctl.snapshot()["slots"])
    assert states == ["ASSIGNED", "QUARANTINED"]
    assert actor(ctl, 1)["pod_name"] == "ka-actor-user1-e2"
    # user2 must wait: the quarantined slot is not reusable until confirmed clean.
    ctl.submit_task("user2", "t")
    wait_for(lambda: statuses(ctl)["actor-user2"] == "QUEUED")
    kube.get_pod = real_get  # API recovers: quarantine check confirms the pod is absent
    wait_for(lambda: "actor-user2" in ctl.runner.running())


def test_fencing_rejects_stale_result(make_controller):
    ctl = make_controller()
    ctl.submit_task("user1", "t")
    wait_for(lambda: "actor-user1" in ctl.runner.running())
    old = actor(ctl, 1)
    ctl.on_sandbox_lost("actor-user1", old["lease_epoch"], "injected failure")
    new = actor(ctl, 1)
    assert new["lease_epoch"] == old["lease_epoch"] + 1
    assert not ctl.epoch_is_current("actor-user1", old["lease_epoch"])
    # Old worker finishes late: its result must be rejected.
    ctl.runner.release("actor-user1")
    wait_for(lambda: any(e["event_type"] == "STALE_RESULT_REJECTED"
                         for e in ctl.list_events(actor_id="actor-user1")))
    # The task is recovered on a new clean Pod (different name/uid, higher epoch).
    wait_for(lambda: len(ctl.runner.contexts) == 2)
    ctx2 = ctl.runner.contexts[1]
    assert ctx2.epoch == old["lease_epoch"] + 2 and ctx2.pod_uid != old["pod_uid"]
    ctl.runner.release("actor-user1")
    wait_for(lambda: statuses(ctl)["actor-user1"] == "IDLE")


def test_recovery_retry_limit(make_controller):
    ctl = make_controller()
    task = ctl.submit_task("user1", "t")
    for _ in range(3):  # initial attempt + 2 recovery retries
        wait_for(lambda: actor(ctl, 1)["status"] == "RUNNING")
        a = actor(ctl, 1)
        ctl.on_sandbox_lost("actor-user1", a["lease_epoch"], "injected")
    wait_for(lambda: statuses(ctl)["actor-user1"] == "FAILED")
    assert ctl.get_task(task["task_id"])["status"] == "FAILED"


def test_suspend_with_unconfirmed_delete_quarantines(make_controller):
    kube = FakeKube()
    ctl = make_controller(kube=kube, actors=2, slots=1)
    ctl.submit_task("user1", "t")
    wait_for(lambda: "actor-user1" in ctl.runner.running())
    ctl.runner.release("actor-user1")
    wait_for(lambda: statuses(ctl)["actor-user1"] == "IDLE")
    pod = actor(ctl, 1)["pod_name"]
    kube.stuck_deletes.add(pod)
    ctl.submit_task("user2", "t")
    assert ctl.suspend_actor("actor-user1")
    assert ctl.snapshot()["slots"][0]["state"] == "QUARANTINED"
    assert statuses(ctl)["actor-user2"] == "QUEUED"  # held: no capacity overrun
    kube.kill(pod)  # the old pod finally disappears
    wait_for(lambda: "actor-user2" in ctl.runner.running())


def test_new_task_during_checkpointing_is_not_lost(make_controller):
    kube = FakeKube()
    ctl = make_controller(kube=kube)
    ctl.submit_task("user1", "t")
    wait_for(lambda: "actor-user1" in ctl.runner.running())
    ctl.runner.release("actor-user1")
    wait_for(lambda: statuses(ctl)["actor-user1"] == "IDLE")

    class SlowLifecycle:
        def restore(self, ctx):
            return None

        def before_suspend(self, ctx):
            # a request arrives while the actor is CHECKPOINTING
            assert ctl.submit_task("user1", "during suspend")["mode"] == "deferred"

    ctl.lifecycle = SlowLifecycle()
    assert ctl.suspend_actor("actor-user1")
    wait_for(lambda: len(ctl.runner.contexts) == 2)
    assert ctl.runner.contexts[1].prompt == "during suspend"


def test_actor_identity_survives_pod_changes(make_controller):
    ctl = make_controller()
    ctl.submit_task("user1", "t")
    wait_for(lambda: "actor-user1" in ctl.runner.running())
    first = actor(ctl, 1)
    ctl.runner.release("actor-user1")
    wait_for(lambda: statuses(ctl)["actor-user1"] == "IDLE")
    ctl.suspend_actor("actor-user1")
    assert actor(ctl, 1)["pod_uid"] is None  # no dedicated Pod while suspended
    ctl.submit_task("user1", "t2")
    wait_for(lambda: actor(ctl, 1)["status"] == "RUNNING")
    second = actor(ctl, 1)
    assert (second["actor_id"], second["thread_id"]) == (first["actor_id"], first["thread_id"])
    assert second["pod_uid"] != first["pod_uid"]
    assert second["lease_epoch"] > first["lease_epoch"]


def test_startup_reconcile_fails_closed(make_controller, pg_url):
    kube = FakeKube()
    ctl = make_controller(kube=kube)
    ctl.submit_task("user1", "t")
    wait_for(lambda: "actor-user1" in ctl.runner.running())
    for g in ctl.runner.gates.values():
        g.set()
    ctl.stop()
    ctl.runner = GatedRunner()  # old runner's late result must not count
    # Simulate a crash: actor RUNNING in DB with a live Pod, plus an unknown managed Pod.
    with ctl.db.tx() as conn:
        conn.execute("UPDATE actors SET status='RUNNING', idle_since=NULL "
                     "WHERE actor_id='actor-user1'")
        conn.execute("UPDATE tasks SET status='RUNNING', completed_at=NULL "
                     "WHERE actor_id='actor-user1'")
    kube._add("ka-orphan-e9", {"metadata": {"labels": {}}})
    ctl2 = RuntimeController(ctl.settings, ctl.db, kube, GatedRunner(),
                             delete_confirm_timeout=1.0, loop_interval=0.05)
    stats = ctl2.startup_reconcile()
    assert stats["actors_recovered"] == 1 and stats["pods_deleted"] == 2
    assert kube.pods == {}
    assert statuses(ctl2)["actor-user1"] == "QUEUED"
    assert all(s["state"] == "FREE" for s in ctl2.snapshot()["slots"])
    ctl2.start()
    wait_for(lambda: "actor-user1" in ctl2.runner.running())
    for g in ctl2.runner.gates.values():
        g.set()
    ctl2.stop()


def test_task_failure_keeps_actor_idle(make_controller):
    ctl = make_controller()
    ctl.runner.outcomes["actor-user1"] = TaskOutcome(False, {}, "tests failed")
    task = ctl.submit_task("user1", "t")
    wait_for(lambda: "actor-user1" in ctl.runner.running())
    ctl.runner.release("actor-user1")
    wait_for(lambda: statuses(ctl)["actor-user1"] == "IDLE")
    assert ctl.get_task(task["task_id"])["status"] == "FAILED"
