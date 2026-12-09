"""Shared experiment harness: an isolated KubeAgent stack on the project kind cluster.

Each run uses a temporary PostgreSQL database and RustFS bucket (dropped afterwards), the
real RuntimeController, gVisor sandbox Pods and the deterministic scripted agent, so
results do not depend on an external LLM. Timestamps come from PostgreSQL
``clock_timestamp()`` (durable event log); ``time.perf_counter`` is only used within one
process for local durations.
"""

from __future__ import annotations

import contextlib
import json
import platform
import secrets
import subprocess
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import psycopg

from kubeagent.agent.models import model_factory
from kubeagent.agent.runner import AgentRunner, SeedLifecycle
from kubeagent.checkpoint.manager import CheckpointManager, ObjectStore
from kubeagent.config import Settings, project_settings
from kubeagent.db.database import Database
from kubeagent.runtime.controller import RuntimeController
from kubeagent.runtime.pods import RealKube

REPO = Path(__file__).resolve().parents[1]
RESULTS = REPO / "experiments/results"
CONTEXT = "kind-kubeagent"
# The configured sandbox namespace (the demo's by default): do not run experiments while
# the demo is up, the startup reconcile deletes Pods it does not know there.
SANDBOX_NS = project_settings().sandbox_namespace


def base_settings(**overrides: Any) -> Settings:
    """Project config (YAML + .env) with the deterministic scripted agent."""
    return project_settings(**{"llm_provider": "scripted", **overrides})


@contextlib.contextmanager
def temp_database(settings: Settings):
    admin = settings.database_url.get_secret_value()
    name = f"kubeagent_x_{secrets.token_hex(4)}"
    with psycopg.connect(admin, autocommit=True) as conn:
        conn.execute(f'CREATE DATABASE "{name}"')
    try:
        yield admin.rpartition("/")[0] + "/" + name
    finally:
        with psycopg.connect(admin, autocommit=True) as conn:
            conn.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


@contextlib.contextmanager
def stack(users: int = 3, *, recovery: bool = True, **overrides: Any):
    """Yield a started RuntimeController with ``users`` demo actors (user1..userN)."""
    settings = base_settings(actor_count=users,
                             s3_bucket=f"kubeagent-x-{secrets.token_hex(4)}", **overrides)
    with temp_database(settings) as url:
        db = Database(url, max_size=20)
        store = ObjectStore(settings)
        store.ensure_bucket()
        mgr = CheckpointManager(settings, db, store, seed_dir=REPO / settings.seed_project)
        if recovery:
            runner = AgentRunner(model_factory(settings), recovery=mgr)
            lifecycle: Any = mgr
        else:  # baseline: no recovery points, a lost task restarts from the seed
            runner = AgentRunner(model_factory(settings))
            lifecycle = SeedLifecycle(REPO / settings.seed_project)
        ctl = RuntimeController(settings, db, RealKube(settings), runner, lifecycle,
                                loop_interval=0.1)
        ctl.bootstrap()
        for i in range(1, users + 1):
            ctl.create_actor(f"user{i}", f"User {i}", "x")
        ctl.start()
        try:
            yield ctl, mgr
        finally:
            for actor in ctl.snapshot()["actors"]:  # suspend needs the running controller
                if actor["status"] == "IDLE":
                    ctl.suspend_actor(actor["actor_id"])
            ctl.stop()
            snap = ctl.snapshot()
            leftover = {p for p in [a["pod_name"] for a in snap["actors"]]
                        + [s["pod_name"] for s in snap["slots"]] if p}  # incl. standby Pods
            for pod in sorted(leftover):
                kubectl("-n", settings.sandbox_namespace, "delete", "pod", pod,
                        "--ignore-not-found")
            mgr.close()
            db.close()
            for obj in store.client.list_objects_v2(Bucket=store.bucket).get("Contents", []):
                store.client.delete_object(Bucket=store.bucket, Key=obj["Key"])
            store.client.delete_bucket(Bucket=store.bucket)


def kubectl(*args: str, check: bool = False) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["kubectl", "--context", CONTEXT, *args], capture_output=True,
                          text=True, timeout=120, check=check)


def wait(predicate: Any, timeout: float, interval: float = 0.2) -> Any:
    deadline = time.monotonic() + timeout
    while True:
        value = predicate()
        if value:
            return value
        if time.monotonic() > deadline:
            raise TimeoutError("condition not met")
        time.sleep(interval)


def wait_task(ctl: RuntimeController, task_id: str, timeout: float = 300) -> dict[str, Any]:
    wait(lambda: ctl.get_task(task_id)["status"] in ("SUCCEEDED", "FAILED"), timeout, 0.25)
    return ctl.get_task(task_id)


def db_now(ctl: RuntimeController) -> datetime:
    with ctl.db.tx() as conn:
        return conn.execute("SELECT clock_timestamp() AS t").fetchone()["t"]


def events(ctl: RuntimeController, **kw: Any) -> list[dict[str, Any]]:
    return ctl.list_events(limit=5000, **kw)


def environment() -> dict[str, Any]:
    def out(*cmd: str) -> str:
        try:
            return subprocess.run(list(cmd), capture_output=True, text=True, timeout=30,
                                  check=False).stdout.strip()
        except OSError:
            return "NA"
    return {
        "host_os": platform.platform(), "python": platform.python_version(),
        "cpu_count": __import__("os").cpu_count(),
        "kind": out("kind", "version"),
        "kubectl_server": out("kubectl", "--context", CONTEXT, "version", "-o", "json"),
        "docker": out("docker", "version", "--format", "{{.Server.Version}}"),
    }


def save(name: str, payload: dict[str, Any]) -> Path:
    RESULTS.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    payload = {"experiment": name, "recorded_at_utc": stamp,
               "environment": environment(), **payload}
    path = RESULTS / f"{name}.json"
    path.write_text(json.dumps(payload, indent=1, default=str))
    return path


def stats(values: list[float]) -> dict[str, Any]:
    if not values:
        return {"n": 0}
    ordered = sorted(values)
    mid = len(ordered) // 2
    median = ordered[mid] if len(ordered) % 2 else (ordered[mid - 1] + ordered[mid]) / 2
    return {"n": len(values), "min": round(ordered[0], 3), "median": round(median, 3),
            "max": round(ordered[-1], 3), "mean": round(sum(values) / len(values), 3),
            "values": [round(v, 3) for v in values]}
