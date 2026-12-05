"""Experiment 1 - resource efficiency: always-on Actors vs dynamic multiplexing.

Same image, runtime (gVisor), limits and deterministic workload in both configurations:
  always-on : 3 actors / 3 slots, idle timeout 3600 s (sandbox never reclaimed)
  dynamic   : 3 actors / 2 slots, idle timeout 60 s (KubeAgent default)
Workload (seconds from start): t=0 user1,user2,user3 submit the bugfix trace;
t=20 user1 and t=100 user2 submit a follow-up run-tests task; observe until t=200.
Sandbox Pods are sampled from the Kubernetes API every second. Per-pod CPU/RAM is NA
(no metrics-server in the kind cluster; host docker stats are not used as a substitute).

    uv run python -m experiments.resource_efficiency
"""

from __future__ import annotations

import threading
import time
from typing import Any

from experiments.harness import events, save, stack, stats, wait_task

SCHEDULE = [(0, "user1", "Fix the failing tests in this project."),
            (0, "user2", "Fix the failing tests in this project."),
            (0, "user3", "Fix the failing tests in this project."),
            (20, "user1", "[trace:run-tests] check again"),
            (100, "user2", "[trace:run-tests] check again")]
WINDOW = 200.0


def run(config: str, slots: int, idle: float) -> dict[str, Any]:
    with stack(3, sandbox_slots=slots, idle_timeout_seconds=idle) as (ctl, _mgr):
        samples: list[tuple[float, int]] = []
        stop = threading.Event()
        start = time.monotonic()

        def sampler() -> None:
            while not stop.is_set():
                try:
                    pods = [p for p in ctl.kube.list_managed_pods() if not p.deleting]
                    samples.append((time.monotonic() - start, len(pods)))
                except Exception:  # noqa: BLE001 - record gaps, keep sampling
                    samples.append((time.monotonic() - start, -1))
                stop.wait(1.0)

        thread = threading.Thread(target=sampler, daemon=True)
        thread.start()
        submitted: list[tuple[str, float]] = []
        for at, user, prompt in SCHEDULE:
            delay = at - (time.monotonic() - start)
            if delay > 0:
                time.sleep(delay)
            submitted.append((ctl.submit_task(user, prompt)["task_id"], time.monotonic()))
        tasks = [wait_task(ctl, task_id, timeout=WINDOW + 120) for task_id, _ in submitted]
        remaining = WINDOW - (time.monotonic() - start)
        if remaining > 0:
            time.sleep(remaining)
        stop.set()
        thread.join()
        evs = events(ctl)

    valid = [(t, n) for t, n in samples if n >= 0]
    pod_seconds = sum(n * 1.0 for _, n in valid)
    waits = [e["payload"]["queue_wait_seconds"] for e in evs
             if e["event_type"] == "ALLOCATION_RESERVED"]
    latency = [(t["completed_at"] - t["created_at"]).total_seconds() for t in tasks]
    return {
        "config": config, "actors": 3, "slots": slots, "idle_timeout_s": idle,
        "window_s": WINDOW,
        "tasks_succeeded": sum(t["status"] == "SUCCEEDED" for t in tasks),
        "tasks_total": len(tasks),
        "pod_seconds": round(pod_seconds, 1),
        "max_pods": max(n for _, n in valid), "mean_pods": round(pod_seconds / len(valid), 3),
        "sample_gaps": len(samples) - len(valid),
        "allocations": len(waits),
        "suspends": sum(e["event_type"] == "ACTOR_SUSPENDED" for e in evs),
        "queue_wait_s": stats(waits),
        "task_latency_s": stats(latency),
        "pod_count_timeline": valid,
        "cpu_ram_per_pod": "NA (no metrics-server; not substituted by host docker stats)",
    }


def main() -> None:
    results = [run("always-on", 3, 3600.0), run("dynamic", 2, 60.0)]
    path = save("resource_efficiency", {"workload": SCHEDULE, "results": results})
    for r in results:
        print(f"{r['config']:>9}: pod_seconds={r['pod_seconds']} max_pods={r['max_pods']} "
              f"mean_pods={r['mean_pods']} succeeded={r['tasks_succeeded']}/{r['tasks_total']} "
              f"queue_wait_max={r['queue_wait_s'].get('max')} "
              f"latency_median={r['task_latency_s'].get('median')}")
    print(f"raw results: {path}")


if __name__ == "__main__":
    main()
