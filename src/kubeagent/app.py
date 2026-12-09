"""KubeAgent trusted application entry point.

    python -m kubeagent.app init-users   # create demo accounts (random passwords)
    python -m kubeagent.app reset-demo --yes   # erase Actors/tasks/workspaces, new accounts
    python -m kubeagent.app serve        # all roles in one process; UI on :8000/ui
    python -m kubeagent.app coordinator  # scheduling, sandbox Pods, failure handling
    python -m kubeagent.app brain        # executes brain jobs (restore, tasks, checkpoints)
    python -m kubeagent.app api          # API + UI only

Roles (PROJECT_SPEC 15.1) hand work over through PostgreSQL (``brain_jobs``), so `serve`
and the separate processes run the same code path. Credentials per role: the coordinator
has PostgreSQL and Kubernetes; the brain has PostgreSQL, RustFS and the LLM key; the API
has PostgreSQL and RustFS (read-only use: the file panel reads committed archives). None
of them is ever passed to a sandbox Pod.
"""

from __future__ import annotations

import argparse
import logging
import os
import secrets
import signal
import stat
import sys
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path

from kubeagent.config import Settings, project_settings

REPO = Path(__file__).resolve().parents[2]
# Overridable so a test run against its own database never rewrites the demo's passwords.
DEMO_USERS_FILE = Path(os.environ.get("KUBEAGENT_DEMO_USERS_FILE",
                                      REPO / ".local/secrets/demo-users.txt"))
DEMO_USERS = [("user1", "Demo User 1"), ("user2", "Demo User 2"), ("user3", "Demo User 3"),
              ("user4", "Demo User 4"), ("user5", "Demo User 5")]


def app_settings(**overrides: object) -> Settings:
    """config/kubeagent.yaml + .env + KUBEAGENT_* environment (see kubeagent.config)."""
    return project_settings(**overrides)


def init_users(settings: Settings, *, reset: bool = False) -> None:
    from kubeagent.api.auth import hash_password
    from kubeagent.db.database import Database
    from kubeagent.runtime.controller import RuntimeController
    from kubeagent.runtime.pods import FakeKube
    from kubeagent.runtime.runner import FixtureRunner

    db = Database(settings.database_url.get_secret_value())
    ctl = RuntimeController(settings, db, FakeKube(), FixtureRunner())  # DB writes only
    db.migrate()
    lines = []
    with db.tx() as conn:
        existing = {r["user_id"] for r in conn.execute("SELECT user_id FROM users")}
    for user_id, name in DEMO_USERS[:settings.actor_count]:
        if user_id in existing and not reset:
            continue
        password = secrets.token_urlsafe(12)
        if user_id in existing:
            with db.tx() as conn:
                conn.execute("UPDATE users SET credential_hash=%s WHERE user_id=%s",
                             (hash_password(password), user_id))
                conn.execute("DELETE FROM sessions WHERE user_id=%s", (user_id,))
        else:
            ctl.create_actor(user_id, name, hash_password(password))
        lines.append(f"{user_id} {password}")
    db.close()
    if lines:
        DEMO_USERS_FILE.parent.mkdir(parents=True, exist_ok=True)
        mode = "w" if reset or not DEMO_USERS_FILE.exists() else "a"
        with DEMO_USERS_FILE.open(mode) as fh:
            fh.write("\n".join(lines) + "\n")
        os.chmod(DEMO_USERS_FILE, stat.S_IRUSR | stat.S_IWUSR)
        print(f"wrote {len(lines)} demo credential(s) to {DEMO_USERS_FILE}")
    else:
        print("demo users already exist (use --reset to issue new passwords)")


def coordinator_lock(settings: Settings, purpose: str = "coordinator"):
    """Hold the database's single-coordinator lock for the life of this process.

    Only one process may schedule, reconcile or reset a given database: a second
    ``serve``/``coordinator`` (host or in-cluster) would otherwise delete the first one's
    Pods and close its jobs at startup. The lock is a PostgreSQL session advisory lock
    (scoped to the database), released when the returned connection or process ends.
    """
    import psycopg

    conn = psycopg.connect(settings.database_url.get_secret_value(), autocommit=True)
    if not conn.execute("SELECT pg_try_advisory_lock(hashtext('kubeagent-coordinator'))"
                        ).fetchone()[0]:
        conn.close()
        raise SystemExit(f"{purpose}: another coordinator (`make serve`, `make coordinator` or "
                         f"the kubeagent-coordinator Deployment) is using database "
                         f"{settings.postgres_db}; stop it first")
    return conn


def server_running(host: str = "127.0.0.1", port: int = 8000) -> bool:
    import socket

    with socket.socket() as sock:
        sock.settimeout(0.5)
        return sock.connect_ex((host, port)) == 0


def reset_demo(settings: Settings) -> None:
    """Erase all demo state: sandbox Pods, database tables, workspace archives.

    Only the project's sandbox namespace, application database and bucket are touched;
    the cluster, storage deployment and .env stay. New demo accounts (new passwords) are
    created afterwards, so every Actor starts again from the seed project.
    """
    import time

    import psycopg

    from kubeagent.checkpoint.manager import ObjectStore
    from kubeagent.runtime.pods import RealKube

    if server_running():
        raise SystemExit("stop `make serve` first (something is listening on 127.0.0.1:8000)")
    lock = coordinator_lock(settings, "reset-demo")  # no coordinator may run meanwhile
    kube = RealKube(settings)
    pods = kube.list_managed_pods()
    for pod in pods:
        kube.delete_pod(pod.name, pod.uid)
    deadline = time.monotonic() + 120
    while kube.list_managed_pods():
        if time.monotonic() > deadline:
            raise SystemExit("sandbox Pods still terminating after 120 s; run reset-demo again")
        time.sleep(1)
    print(f"deleted {len(pods)} sandbox Pod(s) in {settings.sandbox_namespace}")
    with psycopg.connect(settings.database_url.get_secret_value(), autocommit=True) as conn:
        conn.execute("DROP SCHEMA public CASCADE")
        conn.execute("CREATE SCHEMA public")
    print(f"cleared database {settings.postgres_db}")
    store = ObjectStore(settings)
    store.ensure_bucket()
    removed = 0
    for page in store.client.get_paginator("list_objects_v2").paginate(Bucket=store.bucket):
        for obj in page.get("Contents", []):
            store.client.delete_object(Bucket=store.bucket, Key=obj["Key"])
            removed += 1
    print(f"deleted {removed} workspace archive(s) from bucket {store.bucket}")
    init_users(settings, reset=True)
    lock.close()


def build_runtime(settings: Settings):
    from kubeagent.agent.models import model_factory
    from kubeagent.agent.runner import AgentRunner
    from kubeagent.api.auth import SessionStore
    from kubeagent.api.service import KubeAgentService
    from kubeagent.checkpoint.manager import CheckpointManager, ObjectStore
    from kubeagent.db.database import Database
    from kubeagent.runtime.controller import RuntimeController
    from kubeagent.runtime.pods import RealKube

    lock = coordinator_lock(settings, "serve")
    db = Database(settings.database_url.get_secret_value(), max_size=20)
    store = ObjectStore(settings)
    store.ensure_bucket()
    mgr = CheckpointManager(settings, db, store, seed_dir=REPO / settings.seed_project)
    runner = AgentRunner(model_factory(settings), recovery=mgr,
                         secrets=settings.secret_values())
    ctl = RuntimeController(settings, db, RealKube(settings), runner, mgr)
    ctl.coordinator_lock = lock  # held for the life of the process
    ctl.bootstrap()
    with db.tx() as conn:
        users = conn.execute("SELECT count(*) AS n FROM users").fetchone()["n"]
    if users == 0:
        raise SystemExit("no demo users: run `make init-users`")
    service = KubeAgentService(ctl, SessionStore(db), workspace=mgr)
    return ctl, mgr, service


class _NoKube:
    """The API role has no Kubernetes access; any use is a programming error."""

    def __getattr__(self, name: str):
        from kubeagent.runtime.pods import KubeUnavailable

        def refuse(*_args: object, **_kwargs: object) -> None:
            raise KubeUnavailable(f"the api role has no Kubernetes access ({name})")

        return refuse


def _wait_for_signal(log: logging.Logger, on_stop) -> None:
    import threading

    stopped = threading.Event()

    def handler(signum: int, _frame: object) -> None:
        log.info("%s: stopping", signal.Signals(signum).name)
        stopped.set()

    signal.signal(signal.SIGINT, handler)
    signal.signal(signal.SIGTERM, handler)
    stopped.wait()
    on_stop()


def run_coordinator(settings: Settings) -> None:
    """Scheduler, Sandbox Pool, idle monitor, Pod/Node failure handling. No S3, no LLM."""
    import threading

    from kubeagent.db.database import Database
    from kubeagent.runtime.brain_scaler import BrainScaler
    from kubeagent.runtime.controller import RuntimeController
    from kubeagent.runtime.pods import RealKube

    log = logging.getLogger("kubeagent.coordinator")
    lock = coordinator_lock(settings)  # noqa: F841 - held for the life of the process
    db = Database(settings.database_url.get_secret_value(), max_size=20)
    kube = RealKube(settings, in_cluster=settings.kube_in_cluster)
    ctl = RuntimeController(settings, db, kube, None, embedded_brain=False)
    ctl.bootstrap()
    ctl.start()
    stop_scaling = threading.Event()
    if settings.kube_in_cluster:  # host mode runs one brain process; nothing to scale
        scaler = BrainScaler(settings, db, kube, ctl.emit_system)
        threading.Thread(target=scaler.run, args=(stop_scaling,), name="brain-scaler",
                         daemon=True).start()
    log.info("coordinator running (sandbox namespace %s)", settings.sandbox_namespace)

    def stop() -> None:
        stop_scaling.set()
        ctl.stop(wait=False)

    _wait_for_signal(log, stop)


def run_brain(settings: Settings, grace_seconds: float = 100.0) -> None:
    """Claim and execute brain jobs. No Kubernetes client (tools use trusted exec)."""
    import socket
    import threading
    import uuid

    from kubeagent.agent.models import model_factory
    from kubeagent.agent.runner import AgentRunner
    from kubeagent.brain.worker import BrainWorker
    from kubeagent.checkpoint.manager import CheckpointManager, ObjectStore
    from kubeagent.db.database import Database

    log = logging.getLogger("kubeagent.brain")
    db = Database(settings.database_url.get_secret_value(), max_size=20)
    db.migrate()
    store = ObjectStore(settings)
    store.ensure_bucket()
    mgr = CheckpointManager(settings, db, store, seed_dir=REPO / settings.seed_project)
    runner = AgentRunner(model_factory(settings), recovery=mgr,
                         secrets=settings.secret_values())
    # Host name first, so an operator can tell which brain Pod holds a job.
    worker = BrainWorker(settings, db, runner, mgr,
                         worker_id=f"{socket.gethostname()}-{uuid.uuid4().hex[:8]}")
    worker.start(threading.Event())
    log.info("brain %s running (%d concurrent jobs)", worker.worker_id, worker.concurrency)

    def stop() -> None:
        # Stop claiming; running jobs get the grace period, then their leases expire and
        # the coordinator recovers them on new Pods.
        drained = worker.stop(grace_seconds=grace_seconds)
        log.info("brain stopped (%s)", "drained" if drained else "jobs left to lease expiry")

    _wait_for_signal(log, stop)


def run_api(settings: Settings, host: str, port: int) -> None:
    """API + UI; reads and writes PostgreSQL, reads committed archives for the file panel."""
    import uvicorn

    from kubeagent.api.app import create_app
    from kubeagent.api.auth import SessionStore
    from kubeagent.api.service import KubeAgentService
    from kubeagent.checkpoint.manager import CheckpointManager, ObjectStore
    from kubeagent.db.database import Database
    from kubeagent.runtime.controller import RuntimeController

    db = Database(settings.database_url.get_secret_value(), max_size=20)
    db.migrate()
    mgr = CheckpointManager(settings, db, ObjectStore(settings),
                            seed_dir=REPO / settings.seed_project)
    # DB-only use of the controller (submit, status, events); its loop never starts.
    ctl = RuntimeController(settings, db, _NoKube(), None, embedded_brain=False)
    service = KubeAgentService(ctl, SessionStore(db), workspace=mgr)
    uvicorn.run(create_app(service), host=host, port=port, log_level="info")


def serve(settings: Settings, host: str, port: int) -> None:
    import uvicorn

    from kubeagent.api.app import create_app

    ctl, _mgr, service = build_runtime(settings)

    @asynccontextmanager
    async def lifespan(_app):
        ctl.start()
        yield

    class _Server(uvicorn.Server):
        @contextmanager
        def capture_signals(self):  # Ctrl+C / SIGTERM are handled by _exit_now
            yield

    log = logging.getLogger(__name__)

    def on_signal(signum: int, _frame: object) -> None:
        _exit_now(ctl, log, signal.Signals(signum).name)

    signal.signal(signal.SIGINT, on_signal)
    signal.signal(signal.SIGTERM, on_signal)
    app = create_app(service, lifespan=lifespan)
    log.info("KubeAgent UI on http://%s:%s/ui (Ctrl+C to stop)", host, port)
    _Server(uvicorn.Config(app, host=host, port=port, log_level="info")).run()


def _exit_now(ctl, log: logging.Logger, reason: str) -> None:
    """Stop immediately, without waiting for browser streams or running agent tasks.

    Nothing is lost that is needed to continue: every committed state is in PostgreSQL and
    RustFS. On the next start, startup_reconcile bumps the epoch of each Actor that held a
    worker, deletes its Pod and re-queues its task, which resumes from the last committed
    recovery point.
    """
    running = len(ctl.busy_actors())
    if running:
        log.info("%s: stopping with %d running task(s); they resume from their last "
                 "recovery point on the next start", reason, running)
    log.info("KubeAgent stopped")
    for handler in logging.getLogger().handlers:
        handler.flush()
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(0)


def main(argv: list[str] | None = None) -> int:
    os.environ.setdefault("GRADIO_ANALYTICS_ENABLED", "False")
    parser = argparse.ArgumentParser(prog="kubeagent")
    sub = parser.add_subparsers(dest="cmd", required=True)
    init = sub.add_parser("init-users")
    init.add_argument("--reset", action="store_true")
    reset = sub.add_parser("reset-demo", help="erase all Actors, tasks and workspaces")
    reset.add_argument("--yes", action="store_true", help="confirm")
    srv = sub.add_parser("serve", help="all roles in one process")
    srv.add_argument("--host", default="127.0.0.1")
    srv.add_argument("--port", type=int, default=8000)
    sub.add_parser("coordinator", help="scheduler and sandbox Pod control")
    sub.add_parser("brain", help="execute brain jobs")
    api = sub.add_parser("api", help="API + UI only")
    api.add_argument("--host", default="127.0.0.1")
    api.add_argument("--port", type=int, default=8000)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    settings = app_settings()
    if settings.database_url is None:
        print("KUBEAGENT_DATABASE_URL missing (run scripts/deploy_storage.sh)", file=sys.stderr)
        return 2
    if args.cmd == "init-users":
        init_users(settings, reset=args.reset)
    elif args.cmd == "reset-demo":
        if not args.yes:
            print("reset-demo deletes every Actor, task, conversation and workspace "
                  "and issues new passwords; re-run with --yes", file=sys.stderr)
            return 2
        reset_demo(settings)
    elif args.cmd == "coordinator":
        run_coordinator(settings)
    elif args.cmd == "brain":
        run_brain(settings)
    elif args.cmd == "api":
        run_api(settings, args.host, args.port)
    else:
        serve(settings, args.host, args.port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
