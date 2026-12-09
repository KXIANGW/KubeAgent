"""Cluster-mode pieces (T3): kubectl context handling, shell export, brain scaling."""

import pytest
from pydantic import ValidationError

from kubeagent.config import _shell, load_settings
from kubeagent.runtime.brain_scaler import BrainScaler
from kubeagent.runtime.kube_exec import build_exec_argv


def test_exec_argv_uses_context_on_host_and_service_account_in_cluster():
    host = load_settings()
    cluster = load_settings(kube_in_cluster=True)
    argv = dict(namespace="ns", pod="p", container="sandbox", command=["true"], stdin=False)
    assert build_exec_argv(context=host.kubectl_context(), **argv)[:3] == [
        "kubectl", "--context", "kind-kubeagent"]
    in_cluster = build_exec_argv(context=cluster.kubectl_context(), **argv)
    assert "--context" not in in_cluster
    assert in_cluster == ["kubectl", "-n", "ns", "exec", "p", "-c", "sandbox", "--", "true"]


def test_shell_exports_llm_keys_only_on_request():
    fake = {"postgres_password": "pw", "s3_access_key": "ak", "s3_secret_key": "sk",
            "google_api_key": "gk"}
    s = load_settings(sandbox_namespace="kubeagent-sandbox-t", postgres_db="kubeagent_t",
                      **fake)
    plain = _shell(s, include_secrets=True)
    assert "SANDBOX_NAMESPACE=kubeagent-sandbox-t" in plain
    assert "POSTGRES_DB=kubeagent_t" in plain
    assert "GOOGLE_API_KEY" not in plain
    keys = _shell(s, include_secrets=True, include_llm_keys=True).splitlines()
    assert "GOOGLE_API_KEY=gk" in keys
    assert "ANTHROPIC_API_KEY=''" in keys


def test_brain_replica_bounds_are_validated():
    with pytest.raises(ValidationError):
        load_settings(brain_min_replicas=2, brain_max_replicas=1)


class FakeScale:
    def __init__(self, replicas: int = 1) -> None:
        self.replicas = replicas

    def brain_replicas(self) -> int:
        return self.replicas

    def scale_brain(self, replicas: int) -> None:
        self.replicas = replicas


class Scaler(BrainScaler):
    active = 0

    def active_jobs(self) -> int:
        return self.active


def make(**overrides):
    overrides.setdefault("brain_jobs_per_replica", 2)
    now = [0.0]
    events = []
    kube = FakeScale()
    scaler = Scaler(load_settings(**overrides), None, kube,
                    lambda kind, payload: events.append((kind, payload)), clock=lambda: now[0])
    return scaler, kube, events, now


def test_scale_up_is_immediate_and_capped():
    scaler, kube, events, _ = make()
    scaler.active = 3
    assert scaler.tick() == 2 and kube.replicas == 2
    scaler.active = 9
    assert scaler.tick() is None and kube.replicas == 2  # brain_max_replicas
    assert events == [("BRAIN_SCALED", {"from": 1, "to": 2, "active_jobs": 3})]


def test_scale_down_waits_for_the_lower_target_to_hold():
    scaler, kube, events, now = make(brain_scale_down_seconds=30)
    scaler.active = 4
    scaler.tick()
    scaler.active = 1
    assert scaler.tick() is None
    now[0] = 20
    scaler.active = 3  # load came back: the timer restarts
    assert scaler.tick() is None
    scaler.active = 0
    now[0] = 25
    assert scaler.tick() is None
    now[0] = 54
    assert scaler.tick() is None and kube.replicas == 2
    now[0] = 55
    assert scaler.tick() == 1 and kube.replicas == 1  # never below brain_min_replicas
    assert [e[1]["to"] for e in events] == [2, 1]
