"""KubeAgent trusted application entry point.

    uv run python -m kubeagent.app init-users   # create demo accounts (random passwords)
    uv run python -m kubeagent.app serve        # API + UI on http://127.0.0.1:8000/ui

The process holds platform credentials (PostgreSQL, RustFS, LLM key, kube context); none
of them is ever passed to a sandbox Pod.
"""

from __future__ import annotations

import argparse
import logging
import os
import secrets
import stat
import sys
from contextlib import asynccontextmanager
from pathlib import Path

from kubeagent.config import Settings, load_settings

REPO = Path(__file__).resolve().parents[2]
SECRETS_ENV = REPO / ".local/secrets/kubeagent.env"
DEMO_USERS_FILE = REPO / ".local/secrets/demo-users.txt"
DEMO_USERS = [("user1", "Demo User 1"), ("user2", "Demo User 2"), ("user3", "Demo User 3"),
              ("user4", "Demo User 4"), ("user5", "Demo User 5")]


def app_settings(**overrides: object) -> Settings:
    files = tuple(str(p) for p in (REPO / ".env", SECRETS_ENV) if p.exists())
    return load_settings(env_file=files or None, **overrides)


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


def build_runtime(settings: Settings):
    from kubeagent.agent.models import model_factory
    from kubeagent.agent.runner import AgentRunner
    from kubeagent.api.auth import SessionStore
    from kubeagent.api.service import KubeAgentService
    from kubeagent.checkpoint.manager import CheckpointManager, ObjectStore
    from kubeagent.db.database import Database
    from kubeagent.runtime.controller import RuntimeController
    from kubeagent.runtime.pods import RealKube

    db = Database(settings.database_url.get_secret_value(), max_size=20)
    store = ObjectStore(settings)
    store.ensure_bucket()
    mgr = CheckpointManager(settings, db, store, seed_dir=REPO / settings.seed_project)
    secret_values = [s.get_secret_value() for s in (
        settings.database_url, settings.s3_access_key, settings.s3_secret_key,
        settings.llm_api_key) if s is not None]
    runner = AgentRunner(model_factory(settings), recovery=mgr, secrets=secret_values)
    ctl = RuntimeController(settings, db, RealKube(settings), runner, mgr)
    ctl.bootstrap()
    with db.tx() as conn:
        users = conn.execute("SELECT count(*) AS n FROM users").fetchone()["n"]
    if users == 0:
        raise SystemExit("no demo users: run `uv run python -m kubeagent.app init-users`")
    service = KubeAgentService(ctl, SessionStore(db))
    return ctl, mgr, service


def serve(settings: Settings, host: str, port: int) -> None:
    import uvicorn

    from kubeagent.api.app import create_app

    ctl, mgr, service = build_runtime(settings)

    @asynccontextmanager
    async def lifespan(_app):
        ctl.start()
        try:
            yield
        finally:
            ctl.stop()
            mgr.close()

    app = create_app(service, lifespan=lifespan)
    logging.getLogger(__name__).info("KubeAgent UI on http://%s:%s/ui", host, port)
    uvicorn.run(app, host=host, port=port, log_level="info")


def main(argv: list[str] | None = None) -> int:
    os.environ.setdefault("GRADIO_ANALYTICS_ENABLED", "False")
    parser = argparse.ArgumentParser(prog="kubeagent")
    sub = parser.add_subparsers(dest="cmd", required=True)
    init = sub.add_parser("init-users")
    init.add_argument("--reset", action="store_true")
    srv = sub.add_parser("serve")
    srv.add_argument("--host", default="127.0.0.1")
    srv.add_argument("--port", type=int, default=8000)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    settings = app_settings()
    if settings.database_url is None:
        print("KUBEAGENT_DATABASE_URL missing (run scripts/deploy_storage.sh)", file=sys.stderr)
        return 2
    if args.cmd == "init-users":
        init_users(settings, reset=args.reset)
    else:
        serve(settings, args.host, args.port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
