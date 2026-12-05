"""Experiment 2 - warm vs suspended Actor, workspace sizes 1 MiB and 10 MiB.

Per size: one Actor, one slot. A trusted setup step writes ``data.bin`` (random bytes) to
the workspace; every task (fixed run-tests trace) commits a task_done recovery point that
includes it. Warm = Actor IDLE and still holding its Pod; suspended = after an explicit
suspend (the same code path the 60 s Idle Monitor uses; the real 60 s timer is verified
by tests/integration/test_p4b_suspend_resume.py). Hash, conversation and test parity are
checked by trusted verifiers after every resume. 3 repetitions per mode and size.

    uv run python -m experiments.suspend_resume
"""

from __future__ import annotations

import hashlib
import os
from typing import Any

from experiments.harness import CONTEXT, SANDBOX_NS, events, save, stack, stats, wait_task
from kubeagent.runtime.kube_exec import kubectl_exec

SIZES_MIB = [1, 10]
REPS = 3
WRITE = "import sys;open('/workspace/data.bin','wb').write(sys.stdin.buffer.read())"


def sha_in_pod(pod: str) -> str:
    res = kubectl_exec(context=CONTEXT, namespace=SANDBOX_NS, pod=pod,
                       command=["sha256sum", "/workspace/data.bin"], timeout=60)
    return res.stdout.split()[0].decode()


def by_type(evs: list[dict[str, Any]], kind: str) -> list[dict[str, Any]]:
    return [e for e in evs if e["event_type"] == kind]


def one_task(ctl: Any, mgr: Any, expected_sha: str, n_tasks: int) -> dict[str, Any]:
    task_id = ctl.submit_task("user1", "[trace:run-tests] check")["task_id"]
    task = wait_task(ctl, task_id)
    evs = events(ctl, task_id=task_id)
    accepted = by_type(evs, "TASK_ACCEPTED")[0]["created_at"]
    started = by_type(evs, "TASK_STARTED")[-1]["created_at"]
    commit = [e["payload"] for e in by_type(evs, "RECOVERY_POINT_COMMITTED")
              if e["payload"]["phase"] == "task_done"][0]
    actor = ctl.actor_for_user("user1")
    rp = mgr.current_rp(actor["actor_id"])
    tup = mgr.saver.get_tuple({"configurable": {"thread_id": rp["graph_thread_id"],
                                                "checkpoint_ns": "",
                                                "checkpoint_id": rp["graph_checkpoint_id"]}})
    humans = sum(m.type == "human" for m in tup.checkpoint["channel_values"]["messages"])
    return {
        "status": task["status"],
        "start_latency_s": (started - accepted).total_seconds(),
        "end_to_end_s": (task["completed_at"] - task["created_at"]).total_seconds(),
        "commit_total_s": commit["total_seconds"], "snapshot_s": commit["snapshot_seconds"],
        "upload_s": commit["upload_seconds"], "archive_bytes": commit["archive_bytes"],
        "hash_ok": sha_in_pod(actor["pod_name"]) == expected_sha,
        "conversation_ok": humans == n_tasks,
        "last_test_status": task["result"]["last_test_status"],
        "pod_uid": actor["pod_uid"],
    }


def run_size(mib: int) -> dict[str, Any]:
    data = os.urandom(mib * 1024 * 1024)
    expected = hashlib.sha256(data).hexdigest()
    with stack(1, sandbox_slots=1, idle_timeout_seconds=3600) as (ctl, mgr):
        wait_task(ctl, ctl.submit_task("user1", "[trace:run-tests] setup")["task_id"])
        pod = ctl.actor_for_user("user1")["pod_name"]
        res = kubectl_exec(context=CONTEXT, namespace=SANDBOX_NS, pod=pod,
                           command=["python3", "-c", WRITE], stdin=data, timeout=120)
        if res.exit_code != 0:
            raise RuntimeError(f"setup write failed: {res.stderr!r}")
        n_tasks = 1
        warm, suspended = [], []
        for _ in range(REPS):
            n_tasks += 1
            warm.append(one_task(ctl, mgr, expected, n_tasks))
        for _ in range(REPS):
            before = ctl.actor_for_user("user1")["pod_uid"]
            if not ctl.suspend_actor("actor-user1", "experiment suspend"):
                raise RuntimeError("suspend was refused")
            sus = by_type(events(ctl, actor_id="actor-user1"), "ACTOR_SUSPENDED")
            n_tasks += 1
            row = one_task(ctl, mgr, expected, n_tasks)
            assigned = by_type(events(ctl, actor_id="actor-user1"), "WORKER_ASSIGNED")[-1]
            ready = by_type(events(ctl, actor_id="actor-user1"), "POD_READY")[-1]
            row.update(suspend_s=sus[-1]["payload"]["suspend_seconds"],
                       pod_ready_s=ready["payload"]["ready_seconds"],
                       restore_s=assigned["payload"]["restore_seconds"],
                       allocation_total_s=assigned["payload"]["total_seconds"],
                       new_pod=row["pod_uid"] != before)
            suspended.append(row)

    def summary(rows: list[dict[str, Any]], key: str) -> dict[str, Any]:
        return stats([r[key] for r in rows if key in r])

    return {
        "workspace_mib": mib, "reps": REPS, "warm": warm, "suspended": suspended,
        "summary": {
            "warm_start_latency_s": summary(warm, "start_latency_s"),
            "suspended_start_latency_s": summary(suspended, "start_latency_s"),
            "warm_end_to_end_s": summary(warm, "end_to_end_s"),
            "suspended_end_to_end_s": summary(suspended, "end_to_end_s"),
            "checkpoint_commit_s": summary(warm + suspended, "commit_total_s"),
            "suspend_s": summary(suspended, "suspend_s"),
            "pod_ready_s": summary(suspended, "pod_ready_s"),
            "restore_s": summary(suspended, "restore_s"),
            "all_hash_ok": all(r["hash_ok"] for r in warm + suspended),
            "all_conversation_ok": all(r["conversation_ok"] for r in warm + suspended),
            "test_parity": len({r["last_test_status"] for r in warm + suspended}) == 1,
            "all_new_pod_after_resume": all(r["new_pod"] for r in suspended),
        },
    }


def main() -> None:
    results = [run_size(m) for m in SIZES_MIB]
    path = save("suspend_resume", {"results": results})
    for r in results:
        s = r["summary"]
        print(f"{r['workspace_mib']:>3} MiB: warm start {s['warm_start_latency_s']['median']} s"
              f" | suspended start {s['suspended_start_latency_s']['median']} s "
              f"(pod ready {s['pod_ready_s']['median']}, restore {s['restore_s']['median']})"
              f" | commit {s['checkpoint_commit_s']['median']} s | suspend "
              f"{s['suspend_s']['median']} s | hash {s['all_hash_ok']} conv "
              f"{s['all_conversation_ok']} tests {s['test_parity']} newpod "
              f"{s['all_new_pod_after_resume']}")
    print(f"raw results: {path}")


if __name__ == "__main__":
    main()
