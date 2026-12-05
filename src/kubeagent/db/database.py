"""PostgreSQL access: connection pool, schema migration and transactions."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from importlib import resources
from typing import Any

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

SCHEMA_VERSION = 1


class Database:
    def __init__(self, url: str, *, min_size: int = 1, max_size: int = 10) -> None:
        self.url = url
        self.pool = ConnectionPool(
            url,
            min_size=min_size,
            max_size=max_size,
            kwargs={"row_factory": dict_row, "autocommit": False},
            open=True,
        )

    def close(self) -> None:
        self.pool.close()

    @contextmanager
    def tx(self) -> Iterator[psycopg.Connection[dict[str, Any]]]:
        """One transaction: commit on success, rollback on any exception."""
        with self.pool.connection() as conn, conn.transaction():
            yield conn

    def migrate(self) -> None:
        sql = resources.files("kubeagent.db").joinpath("schema.sql").read_text()
        with self.tx() as conn:
            # Serialise concurrent migrations of the same database.
            conn.execute("SELECT pg_advisory_xact_lock(4242001)")
            conn.execute(sql)  # type: ignore[arg-type]
            conn.execute(
                "INSERT INTO schema_version (version) VALUES (%s) ON CONFLICT DO NOTHING",
                (SCHEMA_VERSION,),
            )


def jsonb(value: Any) -> Jsonb:
    return Jsonb(value)


def append_event(
    conn: psycopg.Connection[Any],
    event_type: str,
    *,
    actor_id: str | None = None,
    task_id: str | None = None,
    epoch: int | None = None,
    payload: dict[str, Any] | None = None,
) -> int:
    row = conn.execute(
        "INSERT INTO events (actor_id, task_id, event_type, payload, epoch) "
        "VALUES (%s, %s, %s, %s, %s) RETURNING event_id",
        (actor_id, task_id, event_type, Jsonb(payload or {}), epoch),
    ).fetchone()
    return int(row["event_id"])  # type: ignore[index,call-overload]
