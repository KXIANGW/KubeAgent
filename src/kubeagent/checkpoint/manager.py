"""Checkpoint Manager: paired workflow + workspace recovery points (PROJECT_SPEC 8.2-8.3).

Commit protocol at every step boundary (after a tool executed and the graph paused):
  1. fencing check (lease epoch still current)
  2. quiesce the sandbox (no leftover processes / background writers)
  3. trusted exec ``tar -czf -`` (fixed argv, bounded) -> validate -> canonical archive
  4. upload immutable, content-addressed object to RustFS and verify size/sha256
  5. LangGraph checkpoint is already durable (``durability="sync"``); take its exact ID
  6. ONE PostgreSQL transaction: re-check epoch, insert recovery point, move the actor's
     ``current_recovery_point_id`` pointer, append RECOVERY_POINT_COMMITTED event.
Any failure before step 6 leaves the previous committed pointer untouched; orphaned
objects or graph checkpoints are never treated as committed.

Restore never uses "latest": it reads the committed pointer, verifies the object's
sha256, re-validates the archive, and falls back to older committed points if the
newest one is invalid.
"""

from __future__ import annotations

import hashlib
import io
import logging
import threading
import time
import uuid
from collections import OrderedDict
from typing import Any

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from kubeagent.agent.runner import build_seed_archive, restore_archive
from kubeagent.agent.tools import SandboxTools
from kubeagent.checkpoint.archive import (
    ArchiveLimits,
    ArchiveRejected,
    CanonicalArchive,
    canonicalize_archive,
)
from kubeagent.config import Settings
from kubeagent.db.database import Database, append_event, jsonb
from kubeagent.runtime.runner import SandboxLost, StaleAssignment, TaskContext

log = logging.getLogger(__name__)
WORKFLOW_SCHEMA_VERSION = 1
BACKUP_ARGV = ["tar", "-czf", "-", "-C", "/workspace", "."]


class CheckpointFailed(Exception):
    pass


class ObjectStore:
    """Immutable, content-addressed workspace archives in RustFS (S3 API)."""

    def __init__(self, settings: Settings) -> None:
        if not (settings.s3_endpoint and settings.s3_access_key and settings.s3_secret_key):
            raise ValueError("S3 settings missing")
        self.bucket = settings.s3_bucket
        self.client = boto3.client(
            "s3",
            endpoint_url=settings.s3_endpoint,
            aws_access_key_id=settings.s3_access_key.get_secret_value(),
            aws_secret_access_key=settings.s3_secret_key.get_secret_value(),
            region_name="us-east-1",
            config=Config(s3={"addressing_style": "path"}, connect_timeout=5, read_timeout=30,
                          retries={"max_attempts": 3}),
        )

    def ensure_bucket(self) -> None:
        names = [b["Name"] for b in self.client.list_buckets().get("Buckets", [])]
        if self.bucket not in names:
            self.client.create_bucket(Bucket=self.bucket)

    @staticmethod
    def key_for(actor_id: str, sha256: str) -> str:
        return f"workspaces/{actor_id}/{sha256}.tar.gz"

    def put(self, key: str, archive: CanonicalArchive) -> None:
        try:
            head = self.client.head_object(Bucket=self.bucket, Key=key)
            if head.get("Metadata", {}).get("sha256") == archive.sha256:
                return  # identical immutable object already stored
        except ClientError:
            pass
        self.client.put_object(Bucket=self.bucket, Key=key, Body=archive.data,
                               Metadata={"sha256": archive.sha256})
        head = self.client.head_object(Bucket=self.bucket, Key=key)
        if head["ContentLength"] != len(archive.data):
            raise CheckpointFailed("uploaded object size mismatch")

    def get(self, key: str, max_bytes: int) -> bytes:
        body = self.client.get_object(Bucket=self.bucket, Key=key)["Body"]
        data = body.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise ArchiveRejected("COMPRESSED_TOO_LARGE", key)
        return data


class CheckpointManager:
    """Implements both WorkspaceLifecycle (restore/before_suspend) and WorkflowRecovery."""

    def __init__(self, settings: Settings, db: Database, store: ObjectStore, *,
                 seed_dir: Any) -> None:
        self.settings = settings
        self.db = db
        self.store = store
        self.limits = ArchiveLimits(
            max_compressed_bytes=settings.workspace_limit_bytes,
            max_uncompressed_bytes=settings.workspace_limit_bytes,
            max_members=settings.workspace_max_files,
        )
        self.seed = build_seed_archive(seed_dir)
        # LangGraph PostgresSaver needs autocommit + dict rows + no prepared statements.
        url = db.url
        self.saver_pool = ConnectionPool(
            url, min_size=1, max_size=8, open=True,
            kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row})
        from langgraph.checkpoint.postgres import PostgresSaver

        self.saver = PostgresSaver(self.saver_pool)  # type: ignore[arg-type]
        self.saver.setup()
        self.fail_next: str | None = None  # fault injection hook for tests: upload|commit
        self._archives: OrderedDict[str, CanonicalArchive] = OrderedDict()  # sha256 -> archive
        self._archives_lock = threading.Lock()

    def close(self) -> None:
        self.saver_pool.close()

    # ------------------------------------------------------------------ queries

    def current_rp(self, actor_id: str) -> dict[str, Any] | None:
        with self.db.tx() as conn:
            return conn.execute(
                "SELECT rp.* FROM recovery_points rp JOIN actors a "
                "ON a.current_recovery_point_id = rp.rp_id WHERE a.actor_id=%s",
                (actor_id,)).fetchone()

    def committed_workspace(self, actor_id: str
                            ) -> tuple[dict[str, Any] | None, CanonicalArchive]:
        """The Actor's committed workspace: (recovery point, archive), or (None, seed).

        Read-only view for the file panel; the archive is checksum-verified and
        re-validated like a restore, and cached by its sha256 (objects are immutable).
        """
        rp = self.current_rp(actor_id)
        if rp is None:
            return None, self.seed
        with self._archives_lock:
            cached = self._archives.get(rp["workspace_sha256"])
            if cached is not None:
                self._archives.move_to_end(rp["workspace_sha256"])
                return rp, cached
        archive = self._load_archive(rp)
        with self._archives_lock:
            self._archives[archive.sha256] = archive
            while len(self._archives) > 16:
                self._archives.popitem(last=False)
        return rp, archive

    # ------------------------------------------------------------------ WorkflowRecovery

    def start_workflow(self, config: dict[str, Any]) -> dict[str, Any]:
        """Store an empty workflow checkpoint on ``config``'s thread and return its exact
        config: a workspace edit before the first agent task still needs a checkpoint ID
        to pair with. The next agent task starts its conversation from it."""
        from langgraph.checkpoint.base import empty_checkpoint

        conf = config["configurable"]
        return self.saver.put(
            {"configurable": {"thread_id": conf["thread_id"],
                              "checkpoint_ns": conf.get("checkpoint_ns", "")}},
            empty_checkpoint(), {"source": "input", "step": -1, "parents": {}}, {})

    def graph_config(self, ctx: TaskContext) -> tuple[dict[str, Any], dict[str, Any] | None]:
        """Config for the agent graph: committed thread + exact checkpoint ID, never latest."""
        rp = self.current_rp(ctx.actor_id)
        if rp is None:
            # No committed workflow yet: use a fresh thread so an uncommitted earlier
            # attempt on another thread can never leak in.
            thread = f"{ctx.actor_id}:{uuid.uuid4().hex[:12]}"
            return {"configurable": {"thread_id": thread, "checkpoint_ns": ""}}, None
        return {"configurable": {"thread_id": rp["graph_thread_id"],
                                 "checkpoint_ns": rp["graph_checkpoint_ns"],
                                 "checkpoint_id": rp["graph_checkpoint_id"]}}, rp

    def commit(self, ctx: TaskContext, tools: SandboxTools, snapshot_config: dict[str, Any],
               step_id: int, phase: str) -> int:
        """Commit a paired recovery point for the graph checkpoint in ``snapshot_config``."""
        started = time.monotonic()
        ctx.ensure_current()
        reaped = tools.quiesce()  # no background writer may survive into the snapshot
        sink = io.BytesIO()
        res = ctx.exec(BACKUP_ARGV, timeout=120, max_stdout=self.limits.max_compressed_bytes,
                       stdout_sink=sink, kill_on_output_limit=True)
        if res.transport_error or res.timed_out:
            raise SandboxLost(f"workspace backup failed: {res.transport_error or 'timeout'}")
        if res.output_limit_exceeded:
            raise self._reject(ctx, ArchiveRejected("COMPRESSED_TOO_LARGE", "backup stream"))
        if res.exit_code != 0:
            raise SandboxLost(f"tar exited {res.exit_code}: {res.stderr[:200]!r}")
        try:
            archive = canonicalize_archive(sink.getvalue(), self.limits)
        except ArchiveRejected as exc:
            raise self._reject(ctx, exc) from exc
        snapshot_seconds = time.monotonic() - started

        key = self.store.key_for(ctx.actor_id, archive.sha256)
        try:
            if self.fail_next == "upload":
                self.fail_next = None
                raise CheckpointFailed("injected upload failure")
            self.store.put(key, archive)
        except (CheckpointFailed, BotoCoreError, ClientError) as exc:
            ctx.emit("CHECKPOINT_FAILED", {"stage": "upload", "error": str(exc)[:300]})
            raise SandboxLost(f"checkpoint upload failed: {exc}") from exc
        upload_seconds = time.monotonic() - started - snapshot_seconds

        conf = snapshot_config["configurable"]
        with self.db.tx() as conn:
            actor = conn.execute("SELECT lease_epoch, status FROM actors WHERE actor_id=%s "
                                 "FOR UPDATE", (ctx.actor_id,)).fetchone()
            if actor["lease_epoch"] != ctx.epoch:
                append_event(conn, "STALE_COMMIT_REJECTED", actor_id=ctx.actor_id,
                             task_id=ctx.task_id, epoch=ctx.epoch,
                             payload={"current_epoch": actor["lease_epoch"], "phase": phase})
                stale = True
            else:
                stale = False
                if self.fail_next == "commit":
                    self.fail_next = None
                    raise CheckpointFailed("injected commit failure")
                rp_id = conn.execute(
                    "INSERT INTO recovery_points (actor_id, task_id, phase, graph_thread_id, "
                    "graph_checkpoint_ns, graph_checkpoint_id, workflow_state, "
                    "workflow_schema_version, step_id, workspace_key, workspace_sha256, "
                    "workspace_bytes, workspace_files, image_version, epoch) VALUES "
                    "(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING rp_id",
                    (ctx.actor_id, ctx.task_id or None, phase, conf["thread_id"],
                     conf.get("checkpoint_ns", ""), conf["checkpoint_id"],
                     jsonb({"phase": phase, "task_id": ctx.task_id, "steps": step_id}),
                     WORKFLOW_SCHEMA_VERSION, step_id, key, archive.sha256, archive.total_bytes,
                     archive.file_count, self.settings.sandbox_image, ctx.epoch),
                ).fetchone()["rp_id"]
                conn.execute("UPDATE actors SET current_recovery_point_id=%s WHERE actor_id=%s",
                             (rp_id, ctx.actor_id))
                append_event(conn, "RECOVERY_POINT_COMMITTED", actor_id=ctx.actor_id,
                             task_id=ctx.task_id or None, epoch=ctx.epoch, payload={
                                 "rp_id": rp_id, "phase": phase, "step": step_id,
                                 "checkpoint_id": conf["checkpoint_id"],
                                 "workspace_sha256": archive.sha256,
                                 "workspace_bytes": archive.total_bytes,
                                 "archive_bytes": len(archive.data),
                                 "files": archive.file_count,
                                 "reaped_processes": reaped,
                                 "snapshot_seconds": round(snapshot_seconds, 3),
                                 "upload_seconds": round(upload_seconds, 3),
                                 "total_seconds": round(time.monotonic() - started, 3)})
        if stale:
            raise StaleAssignment(f"{ctx.actor_id}: commit with revoked epoch {ctx.epoch}")
        return rp_id

    def _reject(self, ctx: TaskContext, exc: ArchiveRejected) -> SandboxLost:
        ctx.emit("CHECKPOINT_REJECTED", {"code": exc.code, "detail": exc.detail[:300]})
        return SandboxLost(f"workspace archive rejected: {exc.code}")

    # ------------------------------------------------------------------ WorkspaceLifecycle

    def restore(self, ctx: TaskContext) -> None:
        """Restore the newest *valid* committed recovery point (or the seed) into a clean Pod."""
        started = time.monotonic()
        with self.db.tx() as conn:
            candidates = conn.execute(
                "SELECT rp.* FROM recovery_points rp JOIN actors a ON a.actor_id = rp.actor_id "
                "WHERE rp.actor_id=%s AND rp.invalid_reason IS NULL "
                "AND rp.rp_id <= COALESCE(a.current_recovery_point_id, 0) "
                "ORDER BY rp.rp_id DESC LIMIT 5", (ctx.actor_id,)).fetchall()
            pointer = conn.execute("SELECT current_recovery_point_id FROM actors "
                                   "WHERE actor_id=%s", (ctx.actor_id,)).fetchone()
        for rp in candidates:
            try:
                archive = self._load_archive(rp)
            except (ClientError, BotoCoreError) as exc:
                code = (getattr(exc, "response", None) or {}).get("Error", {}).get("Code")
                if code not in ("NoSuchKey", "404"):
                    # RustFS unreachable or failing: not evidence that the archive is bad.
                    # Fail this restore (the allocation is retried) instead of discarding it.
                    raise CheckpointFailed(f"workspace store unavailable: {exc}") from exc
                self._invalidate(ctx, rp, code, exc)
                continue
            except ArchiveRejected as exc:
                self._invalidate(ctx, rp, exc.code, exc)
                continue
            restore_archive(ctx, archive)
            with self.db.tx() as conn:
                actor = conn.execute("SELECT lease_epoch, current_recovery_point_id FROM actors "
                                     "WHERE actor_id=%s FOR UPDATE", (ctx.actor_id,)).fetchone()
                if actor["lease_epoch"] != ctx.epoch:
                    raise StaleAssignment("epoch changed during restore")
                if actor["current_recovery_point_id"] != rp["rp_id"]:
                    conn.execute("UPDATE actors SET current_recovery_point_id=%s "
                                 "WHERE actor_id=%s", (rp["rp_id"], ctx.actor_id))
                append_event(conn, "WORKSPACE_RESTORED", actor_id=ctx.actor_id,
                             epoch=ctx.epoch, payload={
                                 "source": "recovery_point", "rp_id": rp["rp_id"],
                                 "phase": rp["phase"], "sha256": archive.sha256,
                                 "files": archive.file_count,
                                 "restore_seconds": round(time.monotonic() - started, 3)})
            return
        if candidates or (pointer and pointer["current_recovery_point_id"] is not None):
            # Committed state existed but none could be validated (now or in an earlier
            # attempt): never silently reseed under an existing workflow checkpoint.
            raise CheckpointFailed("no valid committed recovery point could be restored")
        restore_archive(ctx, self.seed)
        ctx.emit("WORKSPACE_RESTORED", {"source": "seed", "sha256": self.seed.sha256,
                                        "files": self.seed.file_count,
                                        "restore_seconds": round(time.monotonic() - started, 3)})

    def _invalidate(self, ctx: TaskContext, rp: dict[str, Any], reason: Any,
                    exc: Exception) -> None:
        with self.db.tx() as conn:
            actor = conn.execute("SELECT lease_epoch FROM actors WHERE actor_id=%s FOR UPDATE",
                                 (ctx.actor_id,)).fetchone()
            if actor is None or actor["lease_epoch"] != ctx.epoch:
                raise StaleAssignment("epoch changed during restore")
            conn.execute("UPDATE recovery_points SET invalid_reason=%s WHERE rp_id=%s",
                         (str(reason or type(exc).__name__)[:200], rp["rp_id"]))
            append_event(conn, "RECOVERY_POINT_INVALID", actor_id=ctx.actor_id,
                         epoch=ctx.epoch, payload={"rp_id": rp["rp_id"],
                                                   "reason": str(exc)[:300]})

    def _load_archive(self, rp: dict[str, Any]) -> CanonicalArchive:
        if rp["image_version"] != self.settings.sandbox_image:
            raise ArchiveRejected("IMAGE_MISMATCH", f"{rp['image_version']}")
        if rp["workflow_schema_version"] != WORKFLOW_SCHEMA_VERSION:
            raise ArchiveRejected("SCHEMA_MISMATCH", str(rp["workflow_schema_version"]))
        data = self.store.get(rp["workspace_key"], self.limits.max_compressed_bytes)
        if hashlib.sha256(data).hexdigest() != rp["workspace_sha256"]:
            raise ArchiveRejected("CHECKSUM_MISMATCH", rp["workspace_key"])
        archive = canonicalize_archive(data, self.limits)  # defence in depth
        if archive.sha256 != rp["workspace_sha256"]:
            raise ArchiveRejected("NOT_CANONICAL", rp["workspace_key"])
        return archive

    def before_suspend(self, ctx: TaskContext) -> None:
        """Suspend only with committed state: the last task's final RP (or the seed)."""
        with self.db.tx() as conn:
            last_task = conn.execute(
                "SELECT task_id, status FROM tasks WHERE actor_id=%s "
                "ORDER BY created_at DESC LIMIT 1", (ctx.actor_id,)).fetchone()
        rp = self.current_rp(ctx.actor_id)
        detail = {"rp_id": rp["rp_id"] if rp else None, "phase": rp["phase"] if rp else "seed"}
        if last_task and last_task["status"] == "SUCCEEDED" and (
                rp is None or rp["task_id"] != last_task["task_id"]
                or rp["phase"] != "task_done"):
            raise CheckpointFailed("last successful task has no committed final recovery point")
        ctx.emit("SUSPEND_CHECKPOINT_VERIFIED", detail)
