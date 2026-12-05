"""Experiment 4 - sandbox overhead: runc (baseline) vs gVisor (runsc).

Identical Pod spec from the Runtime Controller (same image, securityContext, limits,
nodeSelector), differing only in ``runtimeClassName``. Per runtime, 3 Pods alternating
between the two worker nodes. Measured (trusted side, ``time.perf_counter`` in this
process): create->Ready, trusted exec round trip of ``python3 -c pass`` (5x), CPU-bound
Python (3x), syscall/file-heavy Python (3x), and pytest on the demo project (3x).
runc is a development/measurement baseline only, not the final sandbox.

    uv run python -m experiments.sandbox_overhead
"""

from __future__ import annotations

import secrets
import time
from typing import Any

from experiments.harness import CONTEXT, REPO, SANDBOX_NS, base_settings, save, stats
from kubeagent.agent.runner import RESTORE_ARGV, build_seed_archive
from kubeagent.runtime.kube_exec import kubectl_exec
from kubeagent.runtime.pods import RealKube, build_sandbox_pod, wait_pod_gone, wait_pod_ready

PODS = 3
CPU = "s=0\nfor i in range(3_000_000): s+=i*i\nprint(s)"
FILES = ("import os\nfor i in range(500):\n  p=f'/workspace/b{i}.txt'\n"
         "  open(p,'w').write('x'*512)\n  open(p).read()\n  os.remove(p)\nprint('ok')")
PYTEST = ["python3", "-m", "pytest", "-q", "--no-header", "-p", "no:cacheprovider"]


def timed_exec(pod: str, argv: list[str], stdin: bytes | None = None) -> float:
    started = time.perf_counter()
    res = kubectl_exec(context=CONTEXT, namespace=SANDBOX_NS, pod=pod, command=argv,
                       stdin=stdin, timeout=120)
    elapsed = time.perf_counter() - started
    if res.exit_code not in (0, 1):  # pytest on the seed exits 1 (2 failing tests)
        raise RuntimeError(f"{argv[:3]} failed: {res.exit_code} {res.stderr[:200]!r}")
    return elapsed


def measure(runtime: str) -> dict[str, Any]:
    settings = base_settings(sandbox_runtime=runtime)
    kube = RealKube(settings)
    seed = build_seed_archive(REPO / settings.seed_project)
    rows = []
    for i in range(PODS):
        name = f"bench-{runtime}-{i}-{secrets.token_hex(3)}"
        manifest = build_sandbox_pod(settings, name=name, actor_id="bench", assignment_id="bench",
                                     epoch=0, slot_id=0)
        manifest["spec"]["nodeName"] = ("kubeagent-worker", "kubeagent-worker2")[i % 2]
        started = time.perf_counter()
        pod = kube.create_pod(manifest)
        try:
            wait_pod_ready(kube, name, 120, poll=0.1)
            ready = time.perf_counter() - started
            timed_exec(name, RESTORE_ARGV, seed.data)
            rows.append({
                "pod": name, "node": manifest["spec"]["nodeName"], "ready_s": ready,
                "exec_noop_s": stats([timed_exec(name, ["python3", "-c", "pass"])
                                      for _ in range(5)])["median"],
                "cpu_s": stats([timed_exec(name, ["python3", "-c", CPU])
                                for _ in range(3)])["median"],
                "file_io_s": stats([timed_exec(name, ["python3", "-c", FILES])
                                    for _ in range(3)])["median"],
                "pytest_s": stats([timed_exec(name, PYTEST) for _ in range(3)])["median"],
            })
        finally:
            kube.delete_pod(name, pod.uid)
            wait_pod_gone(kube, name, pod.uid, 60)
    keys = ("ready_s", "exec_noop_s", "cpu_s", "file_io_s", "pytest_s")
    return {"runtime": runtime, "pods": rows,
            "summary": {k: stats([r[k] for r in rows]) for k in keys}}


def main() -> None:
    results = [measure("runc"), measure("gvisor")]
    path = save("sandbox_overhead", {"results": results})
    for r in results:
        s = r["summary"]
        print(f"{r['runtime']:>6}: ready {s['ready_s']['median']} s | exec noop "
              f"{s['exec_noop_s']['median']} s | cpu {s['cpu_s']['median']} s | file io "
              f"{s['file_io_s']['median']} s | pytest {s['pytest_s']['median']} s")
    print(f"raw results: {path}")


if __name__ == "__main__":
    main()
