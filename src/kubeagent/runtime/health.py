"""Node / sandbox failure detector (P5b): active exec probes + Node Lease correlation.

* Every ``probe_period_seconds`` each Pod held by a RUNNING/IDLE Actor gets a trusted
  ``true`` exec with ``probe_timeout_seconds``; ``probe_failure_threshold`` consecutive
  failures make the sandbox a **suspect** (event only: a slow probe is not a failure).
* A suspect is **confirmed** only when the API server is reachable *and* the Lease of
  the Pod's node has not been renewed for ``node_lease_stale_seconds`` (kubelet silent).
  If the API itself is unreachable nothing is decided (control-plane outage is not a
  worker crash).
* On confirmation the node is excluded from new placements and every Actor on it is
  fenced and re-queued without waiting for deletion: the old Pod cannot be confirmed
  stopped while its node is unreachable, so its slot stays QUARANTINED (hold) until the
  quarantine tick sees the Pod really gone. A replacement only starts if another slot is
  free - capacity is never exceeded.
* When the node's Lease is fresh again it is re-admitted (``NODE_RECOVERED``).
"""

from __future__ import annotations

import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING, Any

from kubeagent.runtime.pods import KubeUnavailable

if TYPE_CHECKING:
    from kubeagent.runtime.controller import RuntimeController

log = logging.getLogger(__name__)


class NodeHealthMonitor:
    def __init__(self, controller: RuntimeController) -> None:
        self.ctl = controller
        self.settings = controller.settings
        self.failures: dict[tuple[str, int], int] = {}
        self.suspects: set[tuple[str, int]] = set()
        self.failed_nodes: set[str] = set()
        self._pool = ThreadPoolExecutor(max_workers=6, thread_name_prefix="kubeagent-probe")
        self._thread: threading.Thread | None = None

    def start(self, stop: threading.Event) -> None:
        if not hasattr(self.ctl.kube, "probe_pod"):
            return
        self._thread = threading.Thread(target=self._run, args=(stop,), daemon=True,
                                        name="kubeagent-health")
        self._thread.start()

    def _run(self, stop: threading.Event) -> None:
        while not stop.wait(self.settings.probe_period_seconds):
            try:
                self.tick()
            except Exception:  # keep detecting; errors are logged
                log.exception("health tick failed")
        self._pool.shutdown(wait=False, cancel_futures=True)

    def _probe(self, pod: str) -> bool:
        try:
            return bool(self.ctl.kube.probe_pod(pod, self.settings.probe_timeout_seconds))
        except Exception:
            return False

    def tick(self) -> dict[str, Any]:
        with self.ctl.db.tx() as conn:
            actors = conn.execute(
                "SELECT actor_id, lease_epoch, pod_name, pod_uid, node_name FROM actors "
                "WHERE status IN ('RUNNING','IDLE') AND pod_uid IS NOT NULL").fetchall()
        results = dict(zip(
            [(a["actor_id"], a["lease_epoch"]) for a in actors],
            self._pool.map(self._probe, [a["pod_name"] for a in actors]), strict=True))
        live = set(results)
        for key in list(self.failures):
            if key not in live:
                self.failures.pop(key, None)
                self.suspects.discard(key)
        try:
            lease_age = self.ctl.kube.node_lease_ages()
            api_ok = True
        except KubeUnavailable:
            lease_age, api_ok = {}, False
        stale = self.settings.node_lease_stale_seconds

        for actor in actors:
            key = (actor["actor_id"], actor["lease_epoch"])
            node = actor["node_name"]
            if results[key]:
                if key in self.suspects:
                    self.ctl.emit(actor["actor_id"], None, actor["lease_epoch"],
                                  "SANDBOX_SUSPECT_CLEARED", {"node": node})
                self.failures.pop(key, None)
                self.suspects.discard(key)
                continue
            self.failures[key] = self.failures.get(key, 0) + 1
            if self.failures[key] < self.settings.probe_failure_threshold:
                continue
            age = lease_age.get(node)
            if key not in self.suspects:
                self.suspects.add(key)
                self.ctl.emit(actor["actor_id"], None, actor["lease_epoch"], "SANDBOX_SUSPECT",
                              {"pod": actor["pod_name"], "node": node,
                               "probe_failures": self.failures[key], "api_reachable": api_ok,
                               "node_lease_age_s": round(age, 1) if age is not None else None})
            if api_ok and age is not None and age > stale and node not in self.failed_nodes:
                self.confirm_node_failure(node, age)

        # A fenced Pod whose stop is still unconfirmed (the brain saw the sandbox fail
        # before the probes did): its Node's stale Lease confirms the Node failure, so the
        # recovery stops waiting for a deletion that cannot complete.
        if api_ok:
            with self.ctl.db.tx() as conn:
                # Only slots fenced after a failure (on_sandbox_lost notes them so); a
                # normal suspend also passes through RELEASING and is not evidence.
                releasing = conn.execute(
                    "SELECT DISTINCT node_name FROM worker_slots WHERE state='RELEASING' "
                    "AND note LIKE 'fenced:%%' AND node_name IS NOT NULL").fetchall()
            for row in releasing:
                node, age = row["node_name"], lease_age.get(row["node_name"])
                if age is not None and age > stale and node not in self.failed_nodes:
                    self.confirm_node_failure(node, age, evidence=(
                        "fenced Pod not confirmed stopped and Node Lease stale; "
                        "API reachable"))

        if api_ok:  # re-admit nodes whose kubelet renews its Lease again
            for node in list(self.failed_nodes):
                if lease_age.get(node, stale + 1) < stale:
                    self.failed_nodes.discard(node)
                    self.ctl.include_node(node)
                    self.ctl.emit_system("NODE_RECOVERED", {"node": node,
                                                            "lease_age_s": lease_age[node]})
        return {"probed": len(actors), "api_ok": api_ok, "suspects": len(self.suspects)}

    def confirm_node_failure(self, node: str, lease_age: float, evidence: str = (
            "probe failures >= threshold and Node Lease stale; API reachable")) -> None:
        self.failed_nodes.add(node)
        self.ctl.exclude_node(node)
        with self.ctl.db.tx() as conn:
            victims = conn.execute(
                "SELECT actor_id, lease_epoch, status FROM actors WHERE node_name=%s "
                "AND status IN ('RUNNING','IDLE','RESTORING','CHECKPOINTING')",
                (node,)).fetchall()
        self.ctl.emit_system("NODE_FAILURE_CONFIRMED", {
            "node": node, "node_lease_age_s": round(lease_age, 1),
            "actors": [v["actor_id"] for v in victims],
            "evidence": evidence})
        for v in victims:
            self.ctl.submit_lost(v["actor_id"], v["lease_epoch"],
                                 f"node {node} failure confirmed (lease {lease_age:.0f}s stale)",
                                 gone=False, confirm_timeout=0.0)
