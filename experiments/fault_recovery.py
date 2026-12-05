"""Experiment 3 - Pod fault: restart whole task vs committed-recovery-point recovery.

Scenario A: ``slow-bugfix`` trace (list, test, read, write fix, 20 s step, test); fault
3 s after write_file finished, i.e. during the first expensive step.
Scenario B: ``two-phase`` trace (... write fix, 15 s step, 15 s step, test); fault 3 s
after the first 15 s step finished, i.e. after expensive work was committed.
Fault = ``kubectl delete pod`` of the Actor's sandbox. Both modes use the same controller
detection and fencing;
they differ only in what is restored:
  restart  : no recovery points; the task restarts from the seed project
  recovery : KubeAgent paired workflow/workspace recovery point
3 repetitions each. Times are PostgreSQL timestamps relative to the fault injection.

    uv run python -m experiments.fault_recovery
"""

from __future__ import annotations

import time
from collections import Counter
from typing import Any

from experiments.harness import SANDBOX_NS, db_now, events, kubectl, save, stack, stats, wait

REPS = 3
SCENARIOS = {"A": ("[trace:slow-bugfix] fix the tests and benchmark", "call_4"),
             "B": ("[trace:two-phase] fix the tests and benchmark twice", "call_slow")}


def one_run(ctl: Any, prompt: str, trigger: str) -> dict[str, Any]:
    task_id = ctl.submit_task("user1", prompt)["task_id"]

    def write_done() -> bool:
        return any(e["event_type"] == "TOOL_CALL" and e["payload"]["call_id"] == trigger
                   for e in events(ctl, task_id=task_id))
    wait(write_done, 120)
    time.sleep(3)
    victim = ctl.actor_for_user("user1")
    t_kill = db_now(ctl)
    kubectl("-n", SANDBOX_NS, "delete", "pod", victim["pod_name"], "--wait=false", check=True)
    wait(lambda: ctl.get_task(task_id)["status"] in ("SUCCEEDED", "FAILED"), 300, 0.25)
    task = ctl.get_task(task_id)
    evs = events(ctl, actor_id="actor-user1")
    after = [e for e in evs if e["created_at"] > t_kill]

    def first(kind: str) -> float | None:
        hit = [e for e in after if e["event_type"] == kind]
        return (hit[0]["created_at"] - t_kill).total_seconds() if hit else None
    calls = [e["payload"]["call_id"] for e in evs if e["event_type"] == "TOOL_CALL"
             and e["task_id"] == task_id and e["payload"]["status"] != "POLICY_DENIED"]
    counts = Counter(calls)
    done = [e for e in after if e["event_type"] in ("TASK_SUCCEEDED", "TASK_FAILED")][-1]
    started = [e for e in evs if e["event_type"] == "TASK_ACCEPTED"
               and e["task_id"] == task_id][0]["created_at"]
    result = {
        "status": task["status"], "last_test_status": (task["result"] or {}).get(
            "last_test_status"),
        "detect_s": first("SANDBOX_LOST_DETECTED"), "fenced_s": first("ACTOR_FENCED"),
        "new_worker_s": first("WORKER_ASSIGNED"),
        "after_fault_to_done_s": (done["created_at"] - t_kill).total_seconds(),
        "total_task_s": (done["created_at"] - started).total_seconds(),
        "tool_executions": len(calls),
        "repeated_tool_executions": sum(n - 1 for n in counts.values()),
        "repeated_calls": sorted(c for c, n in counts.items() if n > 1),
    }
    # Leave the Actor clean for the next repetition.
    if ctl.actor_for_user("user1")["status"] == "IDLE":
        ctl.suspend_actor("actor-user1")
    return result


def run_mode(mode: str, scenario: str) -> dict[str, Any]:
    prompt, trigger = SCENARIOS[scenario]
    rows = []
    with stack(1, recovery=(mode == "recovery"), sandbox_slots=1,
               idle_timeout_seconds=3600) as (ctl, _mgr):
        for _ in range(REPS):
            rows.append(one_run(ctl, prompt, trigger))
    keys = ("detect_s", "new_worker_s", "after_fault_to_done_s", "total_task_s",
            "repeated_tool_executions")
    return {"scenario": scenario, "prompt": prompt, "fault_after": trigger, "mode": mode,
            "reps": REPS, "runs": rows,
            "summary": {k: stats([r[k] for r in rows if r[k] is not None]) for k in keys}
            | {"all_succeeded": all(r["status"] == "SUCCEEDED" for r in rows)}}


def main() -> None:
    results = [run_mode(mode, sc) for sc in ("A", "B") for mode in ("restart", "recovery")]
    path = save("fault_recovery", {"results": results})
    for r in results:
        s = r["summary"]
        print(f"{r['scenario']} {r['mode']:>8}: detect {s['detect_s']['median']} s | new worker "
              f"{s['new_worker_s']['median']} s | fault->done "
              f"{s['after_fault_to_done_s']['median']} s | total {s['total_task_s']['median']}"
              f" s | repeated tools {s['repeated_tool_executions']['values']} | ok "
              f"{s['all_succeeded']}")
    print(f"raw results: {path}")


if __name__ == "__main__":
    main()
