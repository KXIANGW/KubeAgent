"""Sandbox Pod spec and Kubernetes API access for the runtime controller.

Each Pod name is reserved before creation. Pods are never reused across assignments.
"""

from __future__ import annotations

import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import Any, Protocol

from kubeagent.config import Settings

MANAGED_BY = "kubeagent"
SANDBOX_APP = "kubeagent-sandbox"
LABEL_ACTOR = "kubeagent.io/actor"
LABEL_ASSIGNMENT = "kubeagent.io/assignment"
LABEL_EPOCH = "kubeagent.io/epoch"
LABEL_SLOT = "kubeagent.io/slot"
LABEL_POOL = "kubeagent.io/pool"
CONTAINER = "sandbox"


class KubeUnavailable(Exception):  # noqa: N818
    """API call failed in a way that does not tell us the real Pod state."""


class PodAlreadyExists(Exception):  # noqa: N818
    pass


class PodFailed(Exception):  # noqa: N818
    """The Pod reached a terminal or unschedulable state before becoming Ready."""


@dataclass(frozen=True)
class PodRef:
    name: str
    uid: str
    node: str | None
    phase: str
    ready: bool
    labels: dict[str, str] = field(default_factory=dict)
    deleting: bool = False
    reason: str | None = None


def sandbox_pod_name(actor_id: str, epoch: int) -> str:
    return f"ka-{actor_id}-e{epoch}"


def lease_labels(actor_id: str, assignment_id: str, epoch: int) -> dict[str, str]:
    return {LABEL_ACTOR: actor_id, LABEL_ASSIGNMENT: assignment_id,
            LABEL_EPOCH: str(epoch), LABEL_POOL: "leased"}


def build_sandbox_pod(
    settings: Settings,
    *,
    name: str,
    actor_id: str | None = None,
    assignment_id: str | None = None,
    epoch: int | None = None,
    slot_id: int,
    exclude_nodes: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Hardened sandbox Pod manifest (PROJECT_SPEC section 10).

    ``exclude_nodes``: nodes the failure detector suspects/confirmed failed; the
    replacement sandbox must not be scheduled there (required node affinity).
    """
    if actor_id is None and assignment_id is None and epoch is None:
        labels = {LABEL_POOL: "standby"}
    elif actor_id is not None and assignment_id is not None and epoch is not None:
        labels = lease_labels(actor_id, assignment_id, epoch)
    else:
        raise ValueError("a leased Pod requires actor, assignment and epoch")
    spec: dict[str, Any] = {
        "automountServiceAccountToken": False,
        "enableServiceLinks": False,
        "hostNetwork": False,
        "hostPID": False,
        "hostIPC": False,
        "restartPolicy": "Never",
        "terminationGracePeriodSeconds": 5,
        "nodeSelector": {"kubeagent.io/role": "sandbox"},
        "securityContext": {
            "runAsNonRoot": True,
            "runAsUser": 10001,
            "runAsGroup": 10001,
            "fsGroup": 10001,
            "seccompProfile": {"type": "RuntimeDefault"},
        },
        "affinity": {
            "podAntiAffinity": {
                "preferredDuringSchedulingIgnoredDuringExecution": [
                    {
                        "weight": 50,
                        "podAffinityTerm": {
                            "topologyKey": "kubernetes.io/hostname",
                            "labelSelector": {
                                "matchLabels": {"app.kubernetes.io/name": SANDBOX_APP}
                            },
                        },
                    }
                ]
            }
        },
        "containers": [
            {
                "name": CONTAINER,
                "image": settings.sandbox_image,
                "imagePullPolicy": "IfNotPresent",
                "securityContext": {
                    "allowPrivilegeEscalation": False,
                    "readOnlyRootFilesystem": True,
                    "privileged": False,
                    "capabilities": {"drop": ["ALL"]},
                },
                "resources": {
                    "requests": {
                        "cpu": settings.sandbox_cpu_request,
                        "memory": settings.sandbox_memory_request,
                        "ephemeral-storage": "64Mi",
                    },
                    "limits": {
                        "cpu": settings.sandbox_cpu_limit,
                        "memory": settings.sandbox_memory_limit,
                        "ephemeral-storage": "160Mi",
                    },
                },
                "volumeMounts": [
                    {"name": "workspace", "mountPath": "/workspace"},
                    {"name": "tmp", "mountPath": "/tmp"},  # noqa: S108 - pod-local emptyDir
                ],
            }
        ],
        "volumes": [
            {"name": "workspace", "emptyDir": {"sizeLimit": "64Mi"}},
            {"name": "tmp", "emptyDir": {"sizeLimit": "64Mi"}},
        ],
    }
    if settings.sandbox_runtime == "gvisor":
        spec["runtimeClassName"] = "gvisor"
    if exclude_nodes:
        spec["affinity"]["nodeAffinity"] = {
            "requiredDuringSchedulingIgnoredDuringExecution": {"nodeSelectorTerms": [{
                "matchExpressions": [{"key": "kubernetes.io/hostname", "operator": "NotIn",
                                      "values": sorted(exclude_nodes)}]}]}}
    return {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {
            "name": name,
            "namespace": settings.sandbox_namespace,
            "labels": {
                "app.kubernetes.io/name": SANDBOX_APP,
                "app.kubernetes.io/managed-by": MANAGED_BY,
                **labels,
                LABEL_SLOT: str(slot_id),
            },
        },
        "spec": spec,
    }


class KubeClient(Protocol):
    def create_pod(self, manifest: dict[str, Any]) -> PodRef: ...

    def get_pod(self, name: str) -> PodRef | None:
        """``None`` means confirmed absent (HTTP 404). Raises KubeUnavailable otherwise."""
        ...

    def delete_pod(self, name: str, uid: str | None) -> None:
        """Delete with UID precondition. Absent Pod is not an error."""
        ...

    def list_managed_pods(self) -> list[PodRef]: ...

    def patch_pod_labels(self, name: str, uid: str, labels: dict[str, str]) -> None: ...


def wait_pod_ready(kube: KubeClient, name: str, timeout: float, poll: float = 0.25) -> PodRef:
    deadline = time.monotonic() + timeout
    while True:
        pod = kube.get_pod(name)
        if pod is None:
            raise PodFailed(f"pod {name} disappeared before becoming ready")
        if pod.phase in ("Failed", "Succeeded") or pod.deleting:
            raise PodFailed(f"pod {name} terminal: phase={pod.phase} reason={pod.reason}")
        if pod.ready and pod.phase == "Running":
            return pod
        if pod.reason in ("ErrImagePull", "ImagePullBackOff", "CreateContainerConfigError",
                          "CreateContainerError", "InvalidImageName"):
            raise PodFailed(f"pod {name} cannot start: {pod.reason}")
        if time.monotonic() >= deadline:
            raise TimeoutError(f"pod {name} not ready within {timeout}s")
        time.sleep(poll)


def wait_pod_gone(kube: KubeClient, name: str, uid: str | None, timeout: float,
                  poll: float = 0.25, give_up: Callable[[], bool] | None = None) -> bool:
    """True once the Pod with ``uid`` is confirmed absent. False on timeout / unknown,
    or as soon as ``give_up()`` is true (e.g. its Node was confirmed failed)."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            pod = kube.get_pod(name)
        except KubeUnavailable:
            pod = PodRef(name, uid or "?", None, "Unknown", False)
        if pod is None or (uid is not None and pod.uid != uid):
            return True
        if time.monotonic() >= deadline or (give_up is not None and give_up()):
            return False
        time.sleep(poll)


# --------------------------------------------------------------------------- real client


def _pod_ref(pod: Any) -> PodRef:
    status = pod.status
    ready = any(c.type == "Ready" and c.status == "True" for c in (status.conditions or []))
    reason = status.reason
    for cs in status.container_statuses or []:
        if cs.state and cs.state.waiting and cs.state.waiting.reason:
            reason = cs.state.waiting.reason
        elif cs.state and cs.state.terminated:
            reason = cs.state.terminated.reason or "Terminated"
    return PodRef(
        name=pod.metadata.name,
        uid=pod.metadata.uid,
        node=pod.spec.node_name,
        phase=status.phase or "Unknown",
        ready=ready,
        labels=dict(pod.metadata.labels or {}),
        deleting=pod.metadata.deletion_timestamp is not None,
        reason=reason,
    )


class RealKube:
    """Kubernetes API client scoped to the sandbox namespace of the project context."""

    def __init__(self, settings: Settings, *, in_cluster: bool = False,
                 request_timeout: float = 10.0) -> None:
        from kubernetes import client, config

        if in_cluster:
            config.load_incluster_config()
            api_client = client.ApiClient()
        else:
            api_client = config.new_client_from_config(context=settings.kube_context)
        self.api = client.CoreV1Api(api_client)
        self.context = None if in_cluster else settings.kube_context
        self.namespace = settings.sandbox_namespace
        self.system_namespace = settings.system_namespace
        self.timeout = request_timeout
        self._client = client

    def _is_404(self, exc: Exception) -> bool:
        return getattr(exc, "status", None) == 404

    def create_pod(self, manifest: dict[str, Any]) -> PodRef:
        from kubernetes.client.exceptions import ApiException

        try:
            pod = self.api.create_namespaced_pod(self.namespace, manifest,
                                                 _request_timeout=self.timeout)
        except ApiException as exc:
            if exc.status == 409:
                raise PodAlreadyExists(manifest["metadata"]["name"]) from exc
            if exc.status and 400 <= exc.status < 500 and exc.status not in (408, 429):
                raise PodFailed(f"create rejected: {exc.status} {exc.reason}") from exc
            raise KubeUnavailable(str(exc)) from exc
        except Exception as exc:  # urllib3 timeouts, connection errors: outcome unknown
            raise KubeUnavailable(str(exc)) from exc
        return _pod_ref(pod)

    def get_pod(self, name: str) -> PodRef | None:
        from kubernetes.client.exceptions import ApiException

        try:
            pod = self.api.read_namespaced_pod(name, self.namespace,
                                               _request_timeout=self.timeout)
        except ApiException as exc:
            if exc.status == 404:
                return None
            raise KubeUnavailable(str(exc)) from exc
        except Exception as exc:
            raise KubeUnavailable(str(exc)) from exc
        return _pod_ref(pod)

    def delete_pod(self, name: str, uid: str | None) -> None:
        from kubernetes.client.exceptions import ApiException

        body = self._client.V1DeleteOptions(
            grace_period_seconds=5,
            preconditions=self._client.V1Preconditions(uid=uid) if uid else None,
        )
        try:
            self.api.delete_namespaced_pod(name, self.namespace, body=body,
                                           _request_timeout=self.timeout)
        except ApiException as exc:
            if exc.status == 404:
                return
            if exc.status == 409 and uid:  # UID precondition failed: a different Pod
                return
            raise KubeUnavailable(str(exc)) from exc
        except Exception as exc:
            raise KubeUnavailable(str(exc)) from exc

    def list_managed_pods(self) -> list[PodRef]:
        try:
            pods = self.api.list_namespaced_pod(
                self.namespace,
                label_selector=f"app.kubernetes.io/managed-by={MANAGED_BY}",
                _request_timeout=self.timeout,
            )
        except Exception as exc:
            raise KubeUnavailable(str(exc)) from exc
        return [_pod_ref(p) for p in pods.items]

    def patch_pod_labels(self, name: str, uid: str, labels: dict[str, str]) -> None:
        # The immutable UID in a merge patch prevents modifying a same-name replacement.
        try:
            self.api.patch_namespaced_pod(
                name, self.namespace, {"metadata": {"uid": uid, "labels": labels}},
                _content_type="application/merge-patch+json", _request_timeout=self.timeout)
        except Exception as exc:
            raise KubeUnavailable(f"could not label pod {name}: {exc}") from exc

    def node_lease_ages(self) -> dict[str, float]:
        """Seconds since each Node Lease was renewed (kube-node-lease namespace)."""
        from datetime import UTC, datetime

        coordination = self._client.CoordinationV1Api(self.api.api_client)
        try:
            leases = coordination.list_namespaced_lease("kube-node-lease",
                                                        _request_timeout=self.timeout)
        except Exception as exc:
            raise KubeUnavailable(str(exc)) from exc
        now = datetime.now(UTC)
        return {lease.metadata.name: (now - lease.spec.renew_time).total_seconds()
                for lease in leases.items if lease.spec and lease.spec.renew_time}

    BRAIN_DEPLOYMENT = "kubeagent-brain"

    def brain_replicas(self) -> int:
        """Desired replicas of the brain Deployment (cluster mode, system namespace)."""
        apps = self._client.AppsV1Api(self.api.api_client)
        try:
            scale = apps.read_namespaced_deployment_scale(
                self.BRAIN_DEPLOYMENT, self.system_namespace, _request_timeout=self.timeout)
        except Exception as exc:
            raise KubeUnavailable(str(exc)) from exc
        return int(scale.spec.replicas or 0)

    def scale_brain(self, replicas: int) -> None:
        apps = self._client.AppsV1Api(self.api.api_client)
        try:
            apps.patch_namespaced_deployment_scale(
                self.BRAIN_DEPLOYMENT, self.system_namespace, {"spec": {"replicas": replicas}},
                _request_timeout=self.timeout)
        except Exception as exc:
            raise KubeUnavailable(str(exc)) from exc

    def probe_pod(self, name: str, timeout: float) -> bool:
        """Lightweight active probe: trusted exec of ``true`` within ``timeout``."""
        from kubeagent.runtime.kube_exec import kubectl_exec

        res = kubectl_exec(context=self.context, namespace=self.namespace, pod=name,
                           command=["true"], timeout=timeout)
        return res.exit_code == 0

    def watch_pods(self, on_event: Any, stop: Any) -> None:
        """Blocking Pod watch (run in a thread): calls ``on_event(type, PodRef)``.

        The watch only *triggers* a check; the controller decides from a fresh list, so a
        dropped or reordered watch event cannot cause a wrong decision (bounded relist).
        """
        from kubernetes import watch

        while not stop.is_set():
            watcher = watch.Watch()
            try:
                for event in watcher.stream(
                        self.api.list_namespaced_pod, self.namespace,
                        label_selector=f"app.kubernetes.io/managed-by={MANAGED_BY}",
                        timeout_seconds=30, _request_timeout=40):
                    if stop.is_set():
                        break
                    obj = event.get("object")
                    if obj is not None and getattr(obj, "metadata", None) is not None:
                        on_event(event.get("type"), _pod_ref(obj))
            except Exception:  # API restarts, timeouts: back off; relist still runs
                stop.wait(1.0)
            finally:
                watcher.stop()


# --------------------------------------------------------------------------- fake client


class FakeKube:
    """In-memory Kubernetes stand-in for deterministic controller tests."""

    def __init__(self, nodes: tuple[str, ...] = ("kubeagent-worker", "kubeagent-worker2"),
                 ready_delay: float = 0.0) -> None:
        self.pods: dict[str, PodRef] = {}
        self.created: list[str] = []
        self.deleted: list[str] = []
        self.nodes = nodes
        self.ready_delay = ready_delay
        self.fail_create: list[Exception] = []  # popped per create call
        self.unavailable = False
        self.stuck_deletes: set[str] = set()  # names whose deletion never completes
        self.paused_nodes: dict[str, float] = {}  # node -> monotonic pause time
        self.manifests: dict[str, dict[str, Any]] = {}
        self._lock = threading.Lock()
        self._created_at: dict[str, float] = {}

    def create_pod(self, manifest: dict[str, Any]) -> PodRef:
        name = manifest["metadata"]["name"]
        with self._lock:
            if self.fail_create:
                exc = self.fail_create.pop(0)
                if isinstance(exc, KubeUnavailable) and getattr(exc, "created", False):
                    self._add(name, manifest)  # response lost but Pod was created
                raise exc
            if name in self.pods:
                raise PodAlreadyExists(name)
            return self._add(name, manifest)

    def _add(self, name: str, manifest: dict[str, Any]) -> PodRef:
        excluded: set[str] = set()
        for term in (manifest.get("spec", {}).get("affinity", {}).get("nodeAffinity", {})
                     .get("requiredDuringSchedulingIgnoredDuringExecution", {})
                     .get("nodeSelectorTerms", [])):
            for expr in term["matchExpressions"]:
                excluded.update(expr["values"])
        candidates = [n for n in self.nodes if n not in excluded]
        node = candidates[len(self.created) % len(candidates)] if candidates else None
        self.manifests[name] = manifest
        ref = PodRef(name, str(uuid.uuid4()), node, "Pending", False,
                     dict(manifest["metadata"]["labels"]))
        self.pods[name] = ref
        self.created.append(name)
        self._created_at[name] = time.monotonic()
        return ref

    def get_pod(self, name: str) -> PodRef | None:
        with self._lock:
            if self.unavailable:
                raise KubeUnavailable("fake API unavailable")
            pod = self.pods.get(name)
            if pod is None:
                return None
            if (pod.node and not pod.ready and not pod.deleting and pod.phase == "Pending"
                    and time.monotonic() - self._created_at[name] >= self.ready_delay):
                pod = PodRef(pod.name, pod.uid, pod.node, "Running", True, pod.labels)
                self.pods[name] = pod
            return pod

    def delete_pod(self, name: str, uid: str | None) -> None:
        with self._lock:
            if self.unavailable:
                raise KubeUnavailable("fake API unavailable")
            pod = self.pods.get(name)
            if pod is None or (uid and pod.uid != uid):
                return
            self.deleted.append(name)
            if name in self.stuck_deletes:
                self.pods[name] = PodRef(pod.name, pod.uid, pod.node, pod.phase, False,
                                         pod.labels, deleting=True)
                return
            del self.pods[name]

    def list_managed_pods(self) -> list[PodRef]:
        with self._lock:
            if self.unavailable:
                raise KubeUnavailable("fake API unavailable")
            return list(self.pods.values())

    def patch_pod_labels(self, name: str, uid: str, labels: dict[str, str]) -> None:
        with self._lock:
            pod = self.pods.get(name)
            if self.unavailable or pod is None or pod.uid != uid:
                raise KubeUnavailable(f"could not label pod {name} with UID {uid}")
            self.pods[name] = replace(pod, labels={**pod.labels, **labels})

    # test helpers
    def kill(self, name: str) -> None:
        with self._lock:
            self.pods.pop(name, None)

    def node_lease_ages(self) -> dict[str, float]:
        with self._lock:
            if self.unavailable:
                raise KubeUnavailable("fake API unavailable")
            now = time.monotonic()
            return {n: (now - self.paused_nodes[n] + 5.0) if n in self.paused_nodes else 0.2
                    for n in self.nodes}

    def probe_pod(self, name: str, timeout: float) -> bool:
        with self._lock:
            pod = self.pods.get(name)
            return pod is not None and pod.node not in self.paused_nodes

    def pause_node(self, node: str) -> None:
        """Freeze a node: probes to its Pods fail, its lease stops renewing, and deletion
        of its Pods cannot complete until it is unpaused (like ``docker pause``)."""
        with self._lock:
            self.paused_nodes[node] = time.monotonic()
            for pod in self.pods.values():
                if pod.node == node:
                    self.stuck_deletes.add(pod.name)

    def unpause_node(self, node: str) -> None:
        with self._lock:
            self.paused_nodes.pop(node, None)
            for name, pod in list(self.pods.items()):
                if pod.node == node and pod.deleting:
                    del self.pods[name]  # kubelet finishes the pending deletion
                if pod.node == node:
                    self.stuck_deletes.discard(name)

    def set_state(self, name: str, **changes: Any) -> None:
        """Simulate a status change, e.g. phase='Failed', reason='Error', deleting=True."""
        import dataclasses

        with self._lock:
            pod = self.pods[name]
            self.pods[name] = dataclasses.replace(pod, **changes)
