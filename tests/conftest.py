"""Shared fixtures: a fresh PostgreSQL database per test (on the project kind cluster)."""

from __future__ import annotations

import os
import secrets
from typing import NoReturn

import psycopg
import pytest

from kubeagent.config import Settings, project_settings


def project_test_settings(**overrides: object) -> Settings:
    """This checkout's config (YAML + .env) with the deterministic scripted agent:
    tests never call a live LLM, whatever model config/kubeagent.yaml selects."""
    return project_settings(**{"llm_provider": "scripted", "standby_min": 0, **overrides})


def _admin_url() -> str | None:
    settings = project_test_settings()
    return settings.database_url.get_secret_value() if settings.database_url else None


def _db_unavailable(reason: str) -> NoReturn:
    """Skip locally; fail when KUBEAGENT_TEST_REQUIRE_DB=1 (CI), so that a missing
    database can never turn the runtime/API suite into a green run of skipped tests."""
    if os.environ.get("KUBEAGENT_TEST_REQUIRE_DB") == "1":
        pytest.fail(reason, pytrace=False)
    pytest.skip(reason)


@pytest.fixture
def pg_url():
    admin = _admin_url()
    if admin is None:
        _db_unavailable("PostgreSQL not deployed (scripts/deploy_storage.sh)")
    try:
        conn = psycopg.connect(admin, autocommit=True, connect_timeout=3)
    except psycopg.OperationalError as exc:
        _db_unavailable(f"PostgreSQL unreachable: {exc}")
    name = f"kubeagent_t_{secrets.token_hex(4)}"
    conn.execute(f'CREATE DATABASE "{name}"')
    base, _, _ = admin.rpartition("/")
    try:
        yield f"{base}/{name}"
    finally:
        conn.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        conn.close()
