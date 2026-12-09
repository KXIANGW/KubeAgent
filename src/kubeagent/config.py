"""Centralised, validated KubeAgent configuration.

All runtime parameters live here (PROJECT_SPEC section 4). Sources, highest first:

1. explicit overrides (``load_settings(**overrides)``)
2. ``KUBEAGENT_*`` process environment variables
3. the per-developer ``.env`` file (git-ignored; secrets such as API keys and storage
   passwords; template: ``.env.example``)
4. the shared, committed ``config/kubeagent.yaml`` (non-secret project settings and the
   LLM model selection; ``KUBEAGENT_CONFIG_FILE`` may point to another YAML file)
5. code defaults

Hard limits are enforced in code so neither the API nor the controller can exceed them,
and there is deliberately no UI to change them.

    python -m kubeagent.config ensure-secrets   # create/complete .env storage secrets
    python -m kubeagent.config shell [--secrets] # shell assignments for scripts/
    python -m kubeagent.config show              # effective settings (secrets masked)
"""

from __future__ import annotations

import os
import re
import secrets as _secrets
import shlex
import sys
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Literal

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic.fields import FieldInfo
from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG_FILE = REPO_ROOT / "config" / "kubeagent.yaml"
DEFAULT_ENV_FILE = REPO_ROOT / ".env"
ENV_EXAMPLE_FILE = REPO_ROOT / ".env.example"
LEGACY_SECRETS_DIR = REPO_ROOT / ".local" / "secrets"
_YAML_PATH: ContextVar[Path | None] = ContextVar("kubeagent_yaml_path", default=None)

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
        env_ignore_empty=True,  # "KEY=" in .env means "not set"
        extra="ignore",
        frozen=True,
        validate_default=True,
    )

    # --- Capacity (Actors are per-user identities; slots are execution capacity) ---
    actor_count: int = Field(default=3, ge=1, le=HARD_MAX_ACTORS)
    sandbox_slots: int = Field(default=2, ge=1, le=HARD_MAX_SANDBOX_SLOTS)
    standby_min: int = Field(default=0, ge=0, le=HARD_MAX_SANDBOX_SLOTS)
    idle_reclaim_when_queued: bool = True
    max_concurrent_tasks_per_actor: int = Field(default=MAX_CONCURRENT_TASKS_PER_ACTOR)

    # --- Lifecycle timing ---
    idle_timeout_seconds: float = Field(default=60.0, gt=0, le=3600)
    tool_timeout_seconds: float = Field(default=60.0, gt=0, le=600)
    allocation_timeout_seconds: float = Field(default=120.0, gt=0, le=1800)
    recovery_retry_limit: int = Field(default=2, ge=0, le=5)

    # --- Brain job execution ---
    # A fenced job keeps its thread until the runner notices (next step), so leave room
    # for a recovery restore next to every live task.
    brain_concurrency: int = Field(
        default_factory=lambda data: data["actor_count"] + data["sandbox_slots"], ge=1)
    job_lease_seconds: float = Field(default=30, gt=0, allow_inf_nan=False)
    job_heartbeat_seconds: float = Field(default=10, gt=0, allow_inf_nan=False)
    # Brain replicas (cluster mode only; the coordinator scales the brain Deployment).
    brain_min_replicas: int = Field(default=1, ge=1, le=2)
    brain_max_replicas: int = Field(default=2, ge=1, le=2)
    brain_jobs_per_replica: int = Field(default=1, ge=1, le=10)
    brain_scale_down_seconds: float = Field(default=30, ge=0, le=3600)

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
    # System prompt text file; relative paths are resolved against the repository root.
    agent_system_prompt_file: str = "config/prompts/system.md"
    # Template for the per-task record appended to the system prompt ($placeholders).
    agent_task_status_prompt_file: str = "config/prompts/task_status.md"

    # --- Cluster identity (project-scoped; never default to other contexts) ---
    cluster_name: str = "kubeagent"
    kube_context: str = "kind-kubeagent"
    # Running inside the cluster (T3 Deployments): ServiceAccount credentials, no context.
    kube_in_cluster: bool = False
    system_namespace: str = "kubeagent-system"
    storage_namespace: str = "kubeagent-storage"
    sandbox_namespace: str = "kubeagent-sandbox"
    sandbox_image: str = "kubeagent-sandbox:0.1.0"

    # --- Trusted storage (credentials never reach the sandbox) ---
    # Host-side endpoints of the in-cluster PostgreSQL / RustFS (kind port mappings).
    postgres_host: str = "127.0.0.1"
    postgres_port: int = Field(default=15432, ge=1, le=65535)
    postgres_user: str = "kubeagent"
    postgres_db: str = "kubeagent"
    postgres_password: SecretStr | None = None
    database_url: SecretStr | None = None  # derived from postgres_* unless set explicitly
    s3_host: str = "127.0.0.1"
    s3_port: int = Field(default=19000, ge=1, le=65535)
    s3_endpoint: str | None = None  # derived from s3_host/s3_port unless set explicitly
    s3_access_key: SecretStr | None = None
    s3_secret_key: SecretStr | None = None
    s3_bucket: str = "kubeagent-workspaces"

    # --- Agent / LLM (trusted service only; never passed to the sandbox) ---
    llm_provider: Literal["scripted", "google", "anthropic"] = "scripted"
    llm_model: str = "gemini-3.5-flash-lite"
    google_api_key: SecretStr | None = None
    anthropic_api_key: SecretStr | None = None
    llm_max_tokens: int = Field(default=4096, ge=256, le=128000)
    llm_timeout_seconds: float = Field(default=120.0, gt=0, le=1800)
    llm_max_retries: int = Field(default=2, ge=0, le=10)
    # Client-side throttle shared by all Actors (free tiers limit requests per project).
    llm_requests_per_minute: float = Field(default=10.0, ge=0, le=10_000)  # 0 = off
    # ``[trace:<name>]`` prompts use the deterministic scripted model even when a live
    # provider is configured (security/fault demos); the AGENT_MODEL event records it.
    llm_scripted_traces: bool = True
    llm_trace: str = "demo-bugfix"  # scripted provider: deterministic trace name
    seed_project: str = "examples/demo-python-project"

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        return (init_settings, env_settings, dotenv_settings,
                _YamlSource(settings_cls, _YAML_PATH.get()), file_secret_settings)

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
        if self.job_heartbeat_seconds >= self.job_lease_seconds / 2:
            raise ValueError("job heartbeat must be shorter than half the lease")
        if self.brain_min_replicas > self.brain_max_replicas:
            raise ValueError("brain_min_replicas exceeds brain_max_replicas")
        if self.standby_min > self.sandbox_slots:
            raise ValueError("standby_min exceeds sandbox_slots")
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
        # Derived endpoints (frozen model: set once during validation).
        if self.database_url is None and self.postgres_password is not None:
            from urllib.parse import quote

            url = (f"postgresql://{quote(self.postgres_user, safe='')}:"
                   f"{quote(self.postgres_password.get_secret_value(), safe='')}@"
                   f"{self.postgres_host}:{self.postgres_port}/{self.postgres_db}")
            object.__setattr__(self, "database_url", SecretStr(url))
        if self.s3_endpoint is None:
            object.__setattr__(self, "s3_endpoint", f"http://{self.s3_host}:{self.s3_port}")
        return self

    def agent_system_prompt(self) -> str:
        """Read the system prompt file (each call reads the file again)."""
        return _read_prompt(self.agent_system_prompt_file)

    def agent_task_status_prompt(self) -> str:
        """Read the task record template (each call reads the file again)."""
        return _read_prompt(self.agent_task_status_prompt_file)

    def kubectl_context(self) -> str | None:
        """``--context`` for trusted ``kubectl exec``; None in-cluster (ServiceAccount)."""
        return None if self.kube_in_cluster else self.kube_context

    def llm_api_key(self) -> SecretStr | None:
        """API key of the selected provider (``KUBEAGENT_<PROVIDER>_API_KEY``)."""
        return {"google": self.google_api_key,
                "anthropic": self.anthropic_api_key}.get(self.llm_provider)

    def secret_values(self) -> list[str]:
        """Every configured secret, for output redaction."""
        return [s.get_secret_value() for s in (
            self.database_url, self.postgres_password, self.s3_access_key, self.s3_secret_key,
            self.google_api_key, self.anthropic_api_key) if s is not None]


def _read_prompt(name: str) -> str:
    """Read a prompt file; relative paths are resolved against the repository root."""
    path = Path(name).expanduser()
    if not path.is_absolute():
        path = REPO_ROOT / path
    try:
        text = path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise ValueError(f"cannot read prompt file {path}: {exc}") from exc
    if not text:
        raise ValueError(f"prompt file {path} is empty")
    return text


# ---------------------------------------------------------------------------- YAML source


def load_yaml_config(path: Path) -> dict[str, Any]:
    """Flatten the project YAML into ``Settings`` field names.

    ``group: {key: value}`` becomes ``group_key``; top-level scalars keep their name.
    The ``llm`` group selects one entry of ``llm.models`` with ``llm.use``; that entry's
    keys become ``llm_<key>``. Unknown keys are errors (typos must not pass silently).
    """
    import yaml

    raw = yaml.safe_load(path.read_text()) or {}
    if not isinstance(raw, dict):
        raise ValueError(f"{path}: top level must be a mapping")
    flat: dict[str, Any] = {}
    for group, value in raw.items():
        if not isinstance(value, dict):
            flat[group] = value
            continue
        value = dict(value)
        if group == "llm" and "models" in value:
            models = value.pop("models") or {}
            use = value.pop("use", None)
            if use not in models:
                raise ValueError(f"{path}: llm.use={use!r} is not one of llm.models "
                                 f"{sorted(models)}")
            value = {**value, **models[use]}
        for key, item in value.items():
            flat[f"{group}_{key}"] = item
    unknown = sorted(set(flat) - set(Settings.model_fields))
    if unknown:
        raise ValueError(f"{path}: unknown setting(s) {unknown}")
    secret = sorted(k for k in flat if k.endswith(("_api_key", "_password", "_secret_key",
                                                   "_access_key")) or k == "database_url")
    if secret:
        raise ValueError(f"{path}: secrets {secret} belong in .env, not in the shared YAML")
    return flat


class _YamlSource(PydanticBaseSettingsSource):
    def __init__(self, settings_cls: type[BaseSettings], path: Path | None) -> None:
        super().__init__(settings_cls)
        self.data = load_yaml_config(path) if path else {}

    def get_field_value(self, field: FieldInfo, field_name: str) -> tuple[Any, str, bool]:
        return self.data.get(field_name), field_name, False

    def __call__(self) -> dict[str, Any]:
        return dict(self.data)


def load_settings(env_file: str | Path | tuple[str, ...] | None = None,
                  config_file: str | Path | None = None,
                  **overrides: object) -> Settings:
    """Load settings: overrides > environment > ``env_file`` > ``config_file`` > defaults.

    Without files this reads only the environment (hermetic unit tests).
    """
    token = _YAML_PATH.set(Path(config_file) if config_file else None)
    try:
        return Settings(_env_file=env_file, **overrides)  # type: ignore[call-arg]
    finally:
        _YAML_PATH.reset(token)


def project_config_file() -> Path:
    return Path(os.environ.get("KUBEAGENT_CONFIG_FILE") or DEFAULT_CONFIG_FILE)


def project_settings(**overrides: object) -> Settings:
    """Settings for this checkout: ``config/kubeagent.yaml`` + ``.env`` + environment."""
    config = project_config_file()
    return load_settings(env_file=DEFAULT_ENV_FILE if DEFAULT_ENV_FILE.exists() else None,
                         config_file=config if config.exists() else None, **overrides)


# ---------------------------------------------------------------------------- .env secrets

STORAGE_SECRETS = {  # .env key -> (legacy .local/secrets file, generated length)
    "KUBEAGENT_POSTGRES_PASSWORD": ("postgres_password", 24),
    "KUBEAGENT_S3_ACCESS_KEY": ("s3_access_key", 12),
    "KUBEAGENT_S3_SECRET_KEY": ("s3_secret_key", 30),
}
_PLACEHOLDERS = {"", "changeme"}


def ensure_env_secrets(env_file: Path = DEFAULT_ENV_FILE,
                       legacy_dir: Path = LEGACY_SECRETS_DIR) -> list[str]:
    """Make sure ``.env`` holds the storage credentials; returns the keys it filled.

    A missing ``.env`` is created from ``.env.example``. Empty/placeholder values are
    taken from the legacy ``.local/secrets`` files when present (an existing host-backed
    PostgreSQL was initialised with them), otherwise generated randomly. Existing real
    values and comments are kept. The file is mode 0600.
    """
    if env_file.exists():
        lines = env_file.read_text().splitlines()
    elif ENV_EXAMPLE_FILE.exists():
        lines = ENV_EXAMPLE_FILE.read_text().splitlines()
    else:
        lines = []
    index = {}
    for i, line in enumerate(lines):
        key, sep, _ = line.partition("=")
        if sep and not line.lstrip().startswith("#"):
            index[key.strip()] = i
    filled = []
    for key, (legacy, length) in STORAGE_SECRETS.items():
        current = _env_value(lines[index[key]]) if key in index else ""
        if current not in _PLACEHOLDERS:
            continue
        old = legacy_dir / legacy
        value = old.read_text().strip() if old.is_file() else ""
        value = value or _secrets.token_urlsafe(length)
        if key in index:
            lines[index[key]] = f"{key}={value}"
        else:
            lines.append(f"{key}={value}")
        filled.append(key)
    if filled or not env_file.exists():
        old_umask = os.umask(0o077)
        try:
            env_file.write_text("\n".join(lines) + "\n")
        finally:
            os.umask(old_umask)
    os.chmod(env_file, 0o600)
    return filled


def _env_value(line: str) -> str:
    value = line.partition("=")[2].split(" #", 1)[0].strip()
    return value.strip("'\"")


def _shell(settings: Settings, include_secrets: bool, include_llm_keys: bool = False) -> str:
    values: dict[str, Any] = {
        "CLUSTER_NAME": settings.cluster_name,
        "PG_HOST_PORT": settings.postgres_port,
        "S3_HOST_PORT": settings.s3_port,
        "S3_BUCKET": settings.s3_bucket,
        "SANDBOX_IMAGE": settings.sandbox_image,
        "SANDBOX_NAMESPACE": settings.sandbox_namespace,
        "POSTGRES_DB": settings.postgres_db,
    }
    if include_secrets:
        for name, secret in (("POSTGRES_PASSWORD", settings.postgres_password),
                             ("S3_ACCESS_KEY", settings.s3_access_key),
                             ("S3_SECRET_KEY", settings.s3_secret_key)):
            if secret is None:
                raise SystemExit(f"{name} missing: run `python -m kubeagent.config "
                                 "ensure-secrets`")
            values[name] = secret.get_secret_value()
    if include_llm_keys:  # only scripts/deploy_app.sh, to build the brain's Secret
        for name, secret in (("GOOGLE_API_KEY", settings.google_api_key),
                             ("ANTHROPIC_API_KEY", settings.anthropic_api_key)):
            values[name] = secret.get_secret_value() if secret is not None else ""
    return "\n".join(f"{k}={shlex.quote(str(v))}" for k, v in values.items())


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    command = args[0] if args else "show"
    if command == "ensure-secrets":
        filled = ensure_env_secrets()
        print(f"{DEFAULT_ENV_FILE}: " + (f"filled {', '.join(filled)}" if filled
                                         else "storage secrets present"))
    elif command == "shell":
        print(_shell(project_settings(), "--secrets" in args, "--llm-keys" in args))
    elif command == "show":
        settings = project_settings()
        for name in Settings.model_fields:
            value = getattr(settings, name)
            print(f"{name}={'***' if isinstance(value, SecretStr) else value}")
    else:
        print(__doc__)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
