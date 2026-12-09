import pytest
from pydantic import ValidationError

from kubeagent.config import (
    HARD_MAX_ACTORS,
    HARD_MAX_SANDBOX_SLOTS,
    Settings,
    load_settings,
    parse_cpu_millicores,
    parse_memory_bytes,
)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    import os

    for key in list(os.environ):
        if key.startswith("KUBEAGENT_"):
            monkeypatch.delenv(key)


def test_spec_defaults():
    s = load_settings()
    assert s.actor_count == 3
    assert s.sandbox_slots == 2
    assert s.standby_min == 0
    assert s.idle_reclaim_when_queued
    assert s.idle_timeout_seconds == 60
    assert s.max_concurrent_tasks_per_actor == 1
    assert s.tool_timeout_seconds == 60
    assert s.recovery_retry_limit == 2
    assert (s.probe_period_seconds, s.probe_timeout_seconds, s.probe_failure_threshold) == (5, 2, 3)
    assert s.node_lease_stale_seconds == 30
    assert s.workspace_limit_bytes == 50 * 1024**2
    assert s.workspace_max_files == 2000
    assert s.sandbox_runtime == "gvisor"
    assert (s.sandbox_cpu_request, s.sandbox_cpu_limit) == ("250m", "1")
    assert (s.sandbox_memory_request, s.sandbox_memory_limit) == ("256Mi", "512Mi")
    assert s.kube_context == "kind-kubeagent"


def test_upper_limits_accepted():
    s = load_settings(actor_count=HARD_MAX_ACTORS, sandbox_slots=HARD_MAX_SANDBOX_SLOTS)
    assert (s.actor_count, s.sandbox_slots) == (5, 3)


@pytest.mark.parametrize(
    "overrides",
    [
        {"actor_count": 6},
        {"actor_count": 0},
        {"sandbox_slots": 4},
        {"sandbox_slots": 0},
        {"standby_min": -1},
        {"standby_min": 4},
        {"standby_min": 2, "sandbox_slots": 1},
        {"max_concurrent_tasks_per_actor": 2},
        {"idle_timeout_seconds": 0},
        {"idle_timeout_seconds": -5},
        {"tool_timeout_seconds": 0},
        {"recovery_retry_limit": -1},
        {"sandbox_runtime": "kata"},
        {"sandbox_cpu_request": "two"},
        {"sandbox_memory_limit": "512MB"},
        {"sandbox_cpu_request": "2", "sandbox_cpu_limit": "1"},
        {"sandbox_memory_request": "1Gi", "sandbox_memory_limit": "512Mi"},
        {"probe_timeout_seconds": 5, "probe_period_seconds": 5},
        {"kube_context": "minikube"},
        {"sandbox_namespace": "Bad_Namespace"},
        {"sandbox_namespace": "kubeagent-system"},
        {"workspace_max_files": 0},
    ],
)
def test_invalid_values_rejected(overrides):
    with pytest.raises(ValidationError):
        load_settings(**overrides)


def test_env_overrides_and_validation(monkeypatch):
    monkeypatch.setenv("KUBEAGENT_ACTOR_COUNT", "5")
    monkeypatch.setenv("KUBEAGENT_IDLE_TIMEOUT_SECONDS", "2")
    s = Settings()
    assert s.actor_count == 5
    assert s.idle_timeout_seconds == 2
    monkeypatch.setenv("KUBEAGENT_SANDBOX_SLOTS", "4")
    with pytest.raises(ValidationError):
        Settings()


def test_settings_are_immutable():
    s = load_settings()
    with pytest.raises(ValidationError):
        s.actor_count = 5  # type: ignore[misc]


def test_quantity_parsers():
    assert parse_cpu_millicores("250m") == 250
    assert parse_cpu_millicores("1") == 1000
    assert parse_cpu_millicores("0.5") == 500
    assert parse_memory_bytes("256Mi") == 256 * 1024**2
    with pytest.raises(ValueError):
        parse_memory_bytes("1G")


def test_secrets_are_masked(tmp_path):
    env = tmp_path / "k.env"
    env.write_text("KUBEAGENT_DATABASE_URL=postgresql://u:topsecret@h/db\n"
                   "KUBEAGENT_S3_SECRET_KEY=s3secretvalue\n")
    s = load_settings(env_file=str(env))
    assert s.database_url is not None
    assert s.database_url.get_secret_value().endswith("@h/db")
    dumped = repr(s) + str(s.model_dump())
    assert "topsecret" not in dumped and "s3secretvalue" not in dumped
