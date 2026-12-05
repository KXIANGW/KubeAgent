"""Shared fixtures: a fresh PostgreSQL database per test (on the project kind cluster)."""

from __future__ import annotations

import secrets
from pathlib import Path

import psycopg
import pytest

from kubeagent.config import load_settings

ENV_FILE = Path(__file__).resolve().parents[1] / ".local/secrets/kubeagent.env"


def _admin_url() -> str | None:
    if not ENV_FILE.exists():
        return None
    settings = load_settings(env_file=str(ENV_FILE))
    return settings.database_url.get_secret_value() if settings.database_url else None


@pytest.fixture
def pg_url():
    admin = _admin_url()
    if admin is None:
        pytest.skip("PostgreSQL not deployed (scripts/deploy_storage.sh)")
    try:
        conn = psycopg.connect(admin, autocommit=True, connect_timeout=3)
    except psycopg.OperationalError as exc:
        pytest.skip(f"PostgreSQL unreachable: {exc}")
    name = f"kubeagent_t_{secrets.token_hex(4)}"
    conn.execute(f'CREATE DATABASE "{name}"')
    base, _, _ = admin.rpartition("/")
    try:
        yield f"{base}/{name}"
    finally:
        conn.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        conn.close()
