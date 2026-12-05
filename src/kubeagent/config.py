"""Centralised, validated KubeAgent configuration.

All runtime parameters live here (PROJECT_SPEC section 4). Values come from
``KUBEAGENT_*`` environment variables or explicit overrides; hard limits are
enforced in code so neither the API nor the controller can exceed them, and
there is deliberately no UI to change them.
"""

from __future__ import annotations

import re
from typing import Literal

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Hard limits from AGENTS.md / PROJECT_SPEC section 4. Not configurable.
HARD_MAX_ACTORS = 5
HARD_MAX_SANDBOX_SLOTS = 3
MAX_CONCURRENT_TASKS_PER_ACTOR = 1

_CPU_QUANTITY = re.compile(r"^(\d+(\.\d+)?|\d+m)$")
_MEM_QUANTITY = re.compile(r"^\d+(Ki|Mi|Gi)$")
_DNS_LABEL = re.compile(r"^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$")

_MEM_FACTORS = {"Ki": 1024, "Mi": 1024**2, "Gi": 1024**3}


def parse_cpu_millicores(quantity: str) -> int:
    """Convert a Kubernetes CPU quantity (``250m``, ``1``, ``0.5``) to millicores."""
    if not _CPU_QUANTITY.match(quantity):
        raise ValueError(f"invalid CPU quantity: {quantity!r}")
    if quantity.endswith("m"):
        return int(quantity[:-1])
    return int(float(quantity) * 1000)


def parse_memory_bytes(quantity: str) -> int:
    """Convert a Kubernetes binary memory quantity (``256Mi``) to bytes."""
    if not _MEM_QUANTITY.match(quantity):
        raise ValueError(f"invalid memory quantity: {quantity!r} (use Ki/Mi/Gi)")
    return int(quantity[:-2]) * _MEM_FACTORS[quantity[-2:]]


class Settings(BaseSettings):
    """KubeAgent deployment parameters with spec defaults."""

    model_config = SettingsConfigDict(
        env_prefix="KUBEAGENT_",
        extra="ignore",
        frozen=True,
        validate_default=True,
    )

    # --- Capacity (Actors are per-user identities; slots are execution capacity) ---
    actor_count: int = Field(default=3, ge=1, le=HARD_MAX_ACTORS)
    sandbox_slots: int = Field(default=2, ge=1, le=HARD_MAX_SANDBOX_SLOTS)
    max_concurrent_tasks_per_actor: int = Field(default=MAX_CONCURRENT_TASKS_PER_ACTOR)

    # --- Lifecycle timing ---
    idle_timeout_seconds: float = Field(default=60.0, gt=0, le=3600)
    tool_timeout_seconds: float = Field(default=60.0, gt=0, le=600)
    allocation_timeout_seconds: float = Field(default=120.0, gt=0, le=1800)
    recovery_retry_limit: int = Field(default=2, ge=0, le=5)

    # --- Failure detection (P5) ---
    pod_relist_seconds: float = Field(default=2.0, gt=0, le=60)
    probe_period_seconds: float = Field(default=5.0, gt=0, le=60)
    probe_timeout_seconds: float = Field(default=2.0, gt=0, le=60)
    probe_failure_threshold: int = Field(default=3, ge=1, le=10)
    node_lease_stale_seconds: float = Field(default=30.0, gt=0, le=600)

    # --- Sandbox resources and workspace limits ---
    sandbox_runtime: Literal["gvisor", "runc"] = "gvisor"
    sandbox_cpu_request: str = "250m"
    sandbox_cpu_limit: str = "1"
    sandbox_memory_request: str = "256Mi"
    sandbox_memory_limit: str = "512Mi"
    workspace_limit_bytes: int = Field(default=50 * 1024**2, gt=0, le=1024**3)
    workspace_max_files: int = Field(default=2000, ge=1, le=100_000)
    tool_output_limit_bytes: int = Field(default=64 * 1024, ge=1024, le=4 * 1024**2)
    agent_max_steps: int = Field(default=20, ge=1, le=200)

    # --- Cluster identity (project-scoped; never default to other contexts) ---
    cluster_name: str = "kubeagent"
    kube_context: str = "kind-kubeagent"
    system_namespace: str = "kubeagent-system"
    storage_namespace: str = "kubeagent-storage"
    sandbox_namespace: str = "kubeagent-sandbox"
    sandbox_image: str = "kubeagent-sandbox:0.1.0"

    # --- Trusted storage (credentials never reach the sandbox) ---
    database_url: SecretStr | None = None
    s3_endpoint: str | None = None
    s3_access_key: SecretStr | None = None
    s3_secret_key: SecretStr | None = None
    s3_bucket: str = "kubeagent-workspaces"

    # --- Agent / LLM (trusted service only; never passed to the sandbox) ---
    llm_provider: Literal["scripted", "anthropic"] = "scripted"
    llm_model: str = "claude-opus-5-5"
    llm_api_key: SecretStr | None = None
    llm_max_tokens: int = Field(default=16000, ge=256, le=128000)
    llm_timeout_seconds: float = Field(default=300.0, gt=0, le=1800)
    llm_trace: str = "demo-bugfix"  # scripted provider: deterministic trace name
    seed_project: str = "examples/demo-python-project"

    @field_validator("max_concurrent_tasks_per_actor")
    @classmethod
    def _single_task_per_actor(cls, value: int) -> int:
        if value != MAX_CONCURRENT_TASKS_PER_ACTOR:
            raise ValueError("each Actor processes exactly one task at a time")
        return value

    @field_validator("sandbox_cpu_request", "sandbox_cpu_limit")
    @classmethod
    def _valid_cpu(cls, value: str) -> str:
        if parse_cpu_millicores(value) <= 0:
            raise ValueError("CPU quantity must be positive")
        return value

    @field_validator("sandbox_memory_request", "sandbox_memory_limit")
    @classmethod
    def _valid_memory(cls, value: str) -> str:
        if parse_memory_bytes(value) <= 0:
            raise ValueError("memory quantity must be positive")
        return value

    @field_validator("system_namespace", "storage_namespace", "sandbox_namespace", "cluster_name")
    @classmethod
    def _dns_label(cls, value: str) -> str:
        if not _DNS_LABEL.match(value):
            raise ValueError(f"not a valid DNS-1123 label: {value!r}")
        return value

    @model_validator(mode="after")
    def _cross_field_checks(self) -> Settings:
        if parse_cpu_millicores(self.sandbox_cpu_request) > parse_cpu_millicores(
            self.sandbox_cpu_limit
        ):
            raise ValueError("sandbox CPU request exceeds limit")
        if parse_memory_bytes(self.sandbox_memory_request) > parse_memory_bytes(
            self.sandbox_memory_limit
        ):
            raise ValueError("sandbox memory request exceeds limit")
        if self.probe_timeout_seconds >= self.probe_period_seconds:
            raise ValueError("probe timeout must be shorter than the probe period")
        if self.kube_context != f"kind-{self.cluster_name}":
            raise ValueError(
                "kube_context must be the project kind context 'kind-<cluster_name>'"
            )
        namespaces = {self.system_namespace, self.storage_namespace, self.sandbox_namespace}
        if len(namespaces) != 3:
            raise ValueError("system, storage and sandbox namespaces must be distinct")
        return self


def load_settings(env_file: str | tuple[str, ...] | None = None,
                  **overrides: object) -> Settings:
    """Load settings from the environment (optionally an env file) plus explicit overrides."""
    return Settings(_env_file=env_file, **overrides)  # type: ignore[call-arg]
