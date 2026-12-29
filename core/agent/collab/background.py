"""Async background subagent job store and manager (multi-node PG + SQLite).

Allows long-running delegations (registered or ephemeral) to run detached from
the parent turn's short-lived cancellation token, survive tool-call return,
be polled/waited/cancelled/steered across nodes via PostgreSQL LISTEN/NOTIFY +
durable command queues, maintain worker leases/heartbeats so rolling restarts
never kill healthy remote jobs, pass through HITL approvals, and push concise
completion notices / wake waiting parent checkpoints when finished.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Mapping
from contextlib import suppress
import contextvars
from dataclasses import dataclass, field
import inspect
import json
import logging
import os
import socket
import threading
import time
from typing import Any
import uuid

from core.db_backend import commit_if_needed, is_postgres_url, rollback_if_needed
from core.db_pubsub import (
    CHANNEL_RUN_COMMANDS,
    CHANNEL_SUBAGENT_COMMANDS,
    CHANNEL_SUBAGENT_EVENTS,
    get_notification_hub,
    publish_notification,
)
from core.persistence import database_path, open_database
from core.runtime_context import capability_cancellation

from ..command_lanes import LANE_SUBAGENT, command_lane_scheduler
from ..model_streaming import check_model_cancellation
from ..native_events import HITLSuspendException
from ..secret_redaction import redact_structured
from .runtime import _GLOBAL_LIMITER

logger = logging.getLogger("tim.agent.background_subagents")

_TERMINAL_STATUSES = frozenset({"completed", "failed", "cancelled", "interrupted"})
SUBAGENT_HEARTBEAT_INTERVAL_SECONDS = 5.0
SUBAGENT_HEARTBEAT_TTL_SECONDS = 45.0

BACKGROUND_SUBAGENT_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS agent_background_subagents (
    job_id TEXT PRIMARY KEY,
    parent_bot_id TEXT NOT NULL,
    parent_run_id TEXT NOT NULL DEFAULT '',
    target_bot_id TEXT NOT NULL,
    role_name TEXT NOT NULL DEFAULT '',
    is_ephemeral INTEGER NOT NULL DEFAULT 0,
    task TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued',
    child_status TEXT NOT NULL DEFAULT '',
    delegation_id TEXT NOT NULL DEFAULT '',
    result_text TEXT NOT NULL DEFAULT '',
    parsed_output_json TEXT NOT NULL DEFAULT '',
    artifacts_json TEXT NOT NULL DEFAULT '[]',
    token_usage_json TEXT NOT NULL DEFAULT '{}',
    error_message TEXT NOT NULL DEFAULT '',
    worker_id TEXT NOT NULL DEFAULT '',
    heartbeat_at DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    issuer TEXT NOT NULL DEFAULT '',
    tenant_id TEXT NOT NULL DEFAULT '',
    owner_subject TEXT NOT NULL DEFAULT 'local',
    created_at DOUBLE PRECISION NOT NULL,
    started_at DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    finished_at DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    updated_at DOUBLE PRECISION NOT NULL
);

CREATE TABLE IF NOT EXISTS agent_background_subagent_commands (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL,
    parent_bot_id TEXT NOT NULL DEFAULT '',
    issuer TEXT NOT NULL DEFAULT '',
    tenant_id TEXT NOT NULL DEFAULT '',
    owner_subject TEXT NOT NULL DEFAULT 'local',
    command_type TEXT NOT NULL,
    payload_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'pending',
    created_at DOUBLE PRECISION NOT NULL,
    applied_at DOUBLE PRECISION
);
"""

BACKGROUND_SUBAGENT_INDEX_SQL = """
CREATE INDEX IF NOT EXISTS idx_agent_bg_subagents_scope
    ON agent_background_subagents(issuer, tenant_id, owner_subject, parent_bot_id, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_agent_bg_subagents_parent_run
    ON agent_background_subagents(parent_run_id, status);

CREATE INDEX IF NOT EXISTS idx_agent_bg_subagents_status_hb
    ON agent_background_subagents(status, heartbeat_at);

CREATE INDEX IF NOT EXISTS idx_agent_bg_subagent_cmds_pending
    ON agent_background_subagent_commands(job_id, status, id);
"""

_BG_MIGRATION_COLUMNS: tuple[tuple[str, str], ...] = (
    ("worker_id", "TEXT NOT NULL DEFAULT ''"),
    ("heartbeat_at", "DOUBLE PRECISION NOT NULL DEFAULT 0.0"),
)

_schema_lock = threading.RLock()
_INITIALIZED_SCHEMAS: set[tuple[str, int, int]] = set()


def reset_background_subagent_schema_cache() -> None:
    with _schema_lock:
        _INITIALIZED_SCHEMAS.clear()


def _migrate_bg_columns(conn: Any, db_path: str) -> None:
    if is_postgres_url(db_path):
        for col, ddl in _BG_MIGRATION_COLUMNS:
            conn.execute(
                f"ALTER TABLE agent_background_subagents ADD COLUMN IF NOT EXISTS {col} {ddl}"
            )
        return
    existing_cols = {
        str(row["name"]).lower()
        for row in conn.execute("PRAGMA table_info(agent_background_subagents)").fetchall()
    }
    for col, ddl in _BG_MIGRATION_COLUMNS:
        if col.lower() not in existing_cols:
            conn.execute(f"ALTER TABLE agent_background_subagents ADD COLUMN {col} {ddl}")


def _ensure_bg_schema(db_path: str) -> Any:
    connection = open_database(db_path)
    try:
        if is_postgres_url(db_path):
            stamp: tuple[str, int, int] = (f"pg::{db_path}", 0, 0)
        else:
            resolved = os.path.abspath(db_path)
            st = os.stat(resolved)
            stamp = (resolved, st.st_dev, st.st_ino)
        with _schema_lock:
            if stamp not in _INITIALIZED_SCHEMAS:
                connection.executescript(BACKGROUND_SUBAGENT_SCHEMA_SQL)
                _migrate_bg_columns(connection, db_path)
                connection.executescript(BACKGROUND_SUBAGENT_INDEX_SQL)
                commit_if_needed(connection)
                _INITIALIZED_SCHEMAS.add(stamp)
        return connection
    except BaseException:
        connection.close()
        raise


def _load_json(raw: str, default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except ValueError:
        return default


def _decode_job_row(row: Any) -> dict[str, Any]:
    parsed_raw = str(row["parsed_output_json"] or "")
    keys = row.keys() if hasattr(row, "keys") else ()
    worker_id = str(row["worker_id"] or "") if "worker_id" in keys else ""
    heartbeat_at = float(row["heartbeat_at"] or 0.0) if "heartbeat_at" in keys else 0.0
    return {
        "job_id": str(row["job_id"]),
        "parent_bot_id": str(row["parent_bot_id"]),
        "parent_run_id": str(row["parent_run_id"] or ""),
        "target_bot_id": str(row["target_bot_id"] or ""),
        "role_name": str(row["role_name"] or ""),
        "is_ephemeral": bool(int(row["is_ephemeral"] or 0)),
        "task": str(row["task"] or ""),
        "status": str(row["status"] or "queued"),
        "child_status": str(row["child_status"] or ""),
        "delegation_id": str(row["delegation_id"] or ""),
        "result_text": str(row["result_text"] or ""),
        "parsed_output": _load_json(parsed_raw, None) if parsed_raw else None,
        "artifacts": _load_json(str(row["artifacts_json"] or "[]"), []),
        "token_usage": _load_json(str(row["token_usage_json"] or "{}"), {}),
        "error_message": str(row["error_message"] or ""),
        "worker_id": worker_id,
        "heartbeat_at": heartbeat_at,
        "issuer": str(row["issuer"] or ""),
        "tenant_id": str(row["tenant_id"] or ""),
        "owner_subject": str(row["owner_subject"] or "local"),
        "created_at": float(row["created_at"] or 0.0),
        "started_at": float(row["started_at"] or 0.0),
        "finished_at": float(row["finished_at"] or 0.0),
        "updated_at": float(row["updated_at"] or 0.0),
    }


def _accepts_kwarg(fn: Any, kwarg_name: str) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    if kwarg_name in sig.parameters:
        return True
    return any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())


class BackgroundSubagentStore:
    """Durable SQLite/PostgreSQL store for background subagent jobs and commands."""

    def __init__(self, db_path: str | None = None) -> None:
        self.db_path = database_path(db_path)

    def create_job(
        self,
        *,
        parent_bot_id: str,
        target_bot_id: str,
        role_name: str,
        task: str,
        is_ephemeral: bool = False,
        parent_run_id: str = "",
        worker_id: str = "",
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "local",
    ) -> dict[str, Any]:
        job_id = f"bgsub_{uuid.uuid4().hex[:16]}"
        now = time.time()
        conn = _ensure_bg_schema(self.db_path)
        try:
            conn.execute(
                """
                INSERT INTO agent_background_subagents (
                    job_id, parent_bot_id, parent_run_id, target_bot_id, role_name,
                    is_ephemeral, task, status, worker_id, heartbeat_at,
                    issuer, tenant_id, owner_subject, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    job_id,
                    str(parent_bot_id),
                    str(parent_run_id or ""),
                    str(target_bot_id or ""),
                    str(role_name or "")[:80],
                    1 if is_ephemeral else 0,
                    str(task or "")[:16_000],
                    str(worker_id or ""),
                    now,
                    str(issuer or ""),
                    str(tenant_id or ""),
                    str(owner_subject or "local"),
                    now,
                    now,
                ),
            )
            commit_if_needed(conn)
            saved = conn.execute(
                "SELECT * FROM agent_background_subagents WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            return _decode_job_row(saved)
        except BaseException:
            rollback_if_needed(conn)
            raise
        finally:
            conn.close()

    def mark_running(self, job_id: str, *, worker_id: str | None = None) -> bool:
        now = time.time()
        conn = _ensure_bg_schema(self.db_path)
        updated = False
        try:
            if worker_id is not None:
                cur = conn.execute(
                    """
                    UPDATE agent_background_subagents
                    SET status = 'running', worker_id = ?, started_at = ?, heartbeat_at = ?, updated_at = ?
                    WHERE job_id = ? AND status = 'queued'
                    """,
                    (str(worker_id or ""), now, now, now, str(job_id)),
                )
            else:
                cur = conn.execute(
                    """
                    UPDATE agent_background_subagents
                    SET status = 'running', started_at = ?, heartbeat_at = ?, updated_at = ?
                    WHERE job_id = ? AND status = 'queued'
                    """,
                    (now, now, now, str(job_id)),
                )
            commit_if_needed(conn)
            updated = int(getattr(cur, "rowcount", 0) or 0) > 0
        except BaseException:
            rollback_if_needed(conn)
            raise
        finally:
            conn.close()
        if updated:
            publish_notification(
                self.db_path,
                CHANNEL_SUBAGENT_EVENTS,
                {"job_id": str(job_id), "status": "running", "terminal": False},
            )
        return updated

    def touch_heartbeat(self, job_id: str, *, worker_id: str = "") -> bool:
        now = time.time()
        conn = _ensure_bg_schema(self.db_path)
        try:
            if worker_id:
                cur = conn.execute(
                    """
                    UPDATE agent_background_subagents
                    SET heartbeat_at = ?, updated_at = ?
                    WHERE job_id = ? AND worker_id = ? AND status IN ('queued', 'running')
                    """,
                    (now, now, str(job_id), str(worker_id)),
                )
            else:
                cur = conn.execute(
                    """
                    UPDATE agent_background_subagents
                    SET heartbeat_at = ?, updated_at = ?
                    WHERE job_id = ? AND status IN ('queued', 'running')
                    """,
                    (now, now, str(job_id)),
                )
            commit_if_needed(conn)
            return int(getattr(cur, "rowcount", 0) or 0) > 0
        except BaseException:
            rollback_if_needed(conn)
            raise
        finally:
            conn.close()

    def mark_child_status(
        self,
        job_id: str,
        child_status: str,
        *,
        approval_id: str = "",
    ) -> bool:
        now = time.time()
        conn = _ensure_bg_schema(self.db_path)
        updated = False
        try:
            cur = conn.execute(
                """
                UPDATE agent_background_subagents
                SET child_status = ?, heartbeat_at = ?, updated_at = ?
                WHERE job_id = ? AND status IN ('queued', 'running')
                """,
                (str(child_status or "")[:40], now, now, str(job_id)),
            )
            commit_if_needed(conn)
            updated = int(getattr(cur, "rowcount", 0) or 0) > 0
        except BaseException:
            rollback_if_needed(conn)
            raise
        finally:
            conn.close()
        if updated:
            payload: dict[str, Any] = {
                "job_id": str(job_id),
                "child_status": str(child_status or "")[:40],
                "terminal": False,
            }
            if approval_id:
                payload["approval_id"] = str(approval_id)
            publish_notification(self.db_path, CHANNEL_SUBAGENT_EVENTS, payload)
        return updated

    def mark_completed(
        self,
        job_id: str,
        *,
        result_text: str,
        child_status: str = "completed",
        delegation_id: str = "",
        parsed_output: Any = None,
        artifacts: list[Any] | None = None,
        token_usage: dict[str, Any] | None = None,
    ) -> bool:
        now = time.time()
        safe_parsed = (
            json.dumps(redact_structured(parsed_output), ensure_ascii=False, default=str)
            if parsed_output is not None
            else ""
        )
        safe_artifacts = json.dumps(redact_structured(list(artifacts or [])), ensure_ascii=False, default=str)
        safe_usage = json.dumps(dict(token_usage or {}), ensure_ascii=False, default=str)
        conn = _ensure_bg_schema(self.db_path)
        updated = False
        try:
            cur = conn.execute(
                """
                UPDATE agent_background_subagents
                SET status = 'completed',
                    child_status = ?,
                    delegation_id = ?,
                    result_text = ?,
                    parsed_output_json = ?,
                    artifacts_json = ?,
                    token_usage_json = ?,
                    heartbeat_at = ?,
                    finished_at = ?,
                    updated_at = ?
                WHERE job_id = ? AND status IN ('queued', 'running')
                """,
                (
                    str(child_status or "completed")[:40],
                    str(delegation_id or "")[:120],
                    str(result_text or "")[:64_000],
                    safe_parsed,
                    safe_artifacts,
                    safe_usage,
                    now,
                    now,
                    now,
                    str(job_id),
                ),
            )
            commit_if_needed(conn)
            updated = int(getattr(cur, "rowcount", 0) or 0) > 0
        except BaseException:
            rollback_if_needed(conn)
            raise
        finally:
            conn.close()
        if updated:
            publish_notification(
                self.db_path,
                CHANNEL_SUBAGENT_EVENTS,
                {"job_id": str(job_id), "status": "completed", "terminal": True},
            )
        return updated

    def mark_failed(self, job_id: str, error_message: str) -> bool:
        now = time.time()
        conn = _ensure_bg_schema(self.db_path)
        updated = False
        try:
            cur = conn.execute(
                """
                UPDATE agent_background_subagents
                SET status = 'failed', error_message = ?, heartbeat_at = ?, finished_at = ?, updated_at = ?
                WHERE job_id = ? AND status IN ('queued', 'running')
                """,
                (str(error_message or "")[:4000], now, now, now, str(job_id)),
            )
            commit_if_needed(conn)
            updated = int(getattr(cur, "rowcount", 0) or 0) > 0
        except BaseException:
            rollback_if_needed(conn)
            raise
        finally:
            conn.close()
        if updated:
            publish_notification(
                self.db_path,
                CHANNEL_SUBAGENT_EVENTS,
                {"job_id": str(job_id), "status": "failed", "terminal": True},
            )
        return updated

    def mark_cancelled(self, job_id: str, reason: str = "已取消后台子任务") -> bool:
        now = time.time()
        conn = _ensure_bg_schema(self.db_path)
        updated = False
        try:
            cur = conn.execute(
                """
                UPDATE agent_background_subagents
                SET status = 'cancelled', error_message = ?, heartbeat_at = ?, finished_at = ?, updated_at = ?
                WHERE job_id = ? AND status IN ('queued', 'running')
                """,
                (str(reason or "已取消后台子任务")[:4000], now, now, now, str(job_id)),
            )
            commit_if_needed(conn)
            updated = int(getattr(cur, "rowcount", 0) or 0) > 0
        except BaseException:
            rollback_if_needed(conn)
            raise
        finally:
            conn.close()
        if updated:
            publish_notification(
                self.db_path,
                CHANNEL_SUBAGENT_EVENTS,
                {"job_id": str(job_id), "status": "cancelled", "terminal": True},
            )
        return updated

    def get_job(
        self,
        job_id: str,
        *,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str | None = None,
    ) -> dict[str, Any] | None:
        conn = _ensure_bg_schema(self.db_path)
        try:
            clauses = ["job_id = ?", "issuer = ?", "tenant_id = ?"]
            params: list[Any] = [str(job_id), str(issuer or ""), str(tenant_id or "")]
            if owner_subject is not None:
                clauses.append("owner_subject = ?")
                params.append(str(owner_subject or "local"))
            row = conn.execute(
                f"SELECT * FROM agent_background_subagents WHERE {' AND '.join(clauses)} LIMIT 1",
                tuple(params),
            ).fetchone()
            return _decode_job_row(row) if row is not None else None
        finally:
            conn.close()

    def list_jobs(
        self,
        *,
        parent_bot_id: str | None = None,
        status: str | None = None,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str | None = None,
        limit: int = 30,
    ) -> list[dict[str, Any]]:
        conn = _ensure_bg_schema(self.db_path)
        try:
            clauses = ["issuer = ?", "tenant_id = ?"]
            params: list[Any] = [str(issuer or ""), str(tenant_id or "")]
            if owner_subject is not None:
                clauses.append("owner_subject = ?")
                params.append(str(owner_subject or "local"))
            if parent_bot_id:
                clauses.append("parent_bot_id = ?")
                params.append(str(parent_bot_id))
            if status:
                clauses.append("status = ?")
                params.append(str(status).strip().lower())
            params.append(max(1, min(int(limit or 30), 100)))
            rows = conn.execute(
                f"SELECT * FROM agent_background_subagents WHERE {' AND '.join(clauses)} "
                "ORDER BY created_at DESC LIMIT ?",
                tuple(params),
            ).fetchall()
            return [_decode_job_row(row) for row in rows]
        finally:
            conn.close()

    def list_active_for_parent_run(
        self,
        parent_run_id: str,
        *,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str | None = None,
    ) -> list[dict[str, Any]]:
        rid = str(parent_run_id or "").strip()
        if not rid:
            return []
        conn = _ensure_bg_schema(self.db_path)
        try:
            clauses = [
                "parent_run_id = ?",
                "status IN ('queued', 'running')",
                "issuer = ?",
                "tenant_id = ?",
            ]
            params: list[Any] = [rid, str(issuer or ""), str(tenant_id or "")]
            if owner_subject is not None:
                clauses.append("owner_subject = ?")
                params.append(str(owner_subject or "local"))
            rows = conn.execute(
                f"SELECT * FROM agent_background_subagents WHERE {' AND '.join(clauses)} "
                "ORDER BY created_at ASC",
                tuple(params),
            ).fetchall()
            return [_decode_job_row(row) for row in rows]
        finally:
            conn.close()

    def count_active_for_parent_run(
        self,
        parent_run_id: str,
        *,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str | None = None,
    ) -> int:
        rid = str(parent_run_id or "").strip()
        if not rid:
            return 0
        conn = _ensure_bg_schema(self.db_path)
        try:
            clauses = [
                "parent_run_id = ?",
                "status IN ('queued', 'running')",
                "issuer = ?",
                "tenant_id = ?",
            ]
            params: list[Any] = [rid, str(issuer or ""), str(tenant_id or "")]
            if owner_subject is not None:
                clauses.append("owner_subject = ?")
                params.append(str(owner_subject or "local"))
            row = conn.execute(
                f"SELECT COUNT(1) AS cnt FROM agent_background_subagents WHERE {' AND '.join(clauses)}",
                tuple(params),
            ).fetchone()
            return int(row["cnt"] or 0) if row is not None else 0
        finally:
            conn.close()

    def enqueue_command(
        self,
        job_id: str,
        *,
        command_type: str,
        payload: dict[str, Any] | None = None,
        parent_bot_id: str = "",
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "local",
    ) -> int:
        now = time.time()
        clean_job = str(job_id)
        clean_cmd = str(command_type or "").strip().lower()
        conn = _ensure_bg_schema(self.db_path)
        cmd_id = 0
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                INSERT INTO agent_background_subagent_commands (
                    job_id, parent_bot_id, issuer, tenant_id, owner_subject,
                    command_type, payload_json, status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?)
                """,
                (
                    clean_job,
                    str(parent_bot_id or ""),
                    str(issuer or ""),
                    str(tenant_id or ""),
                    str(owner_subject or "local"),
                    clean_cmd,
                    json.dumps(payload or {}, ensure_ascii=False),
                    now,
                ),
            )
            row = conn.execute(
                "SELECT id FROM agent_background_subagent_commands WHERE job_id = ? ORDER BY id DESC LIMIT 1",
                (clean_job,),
            ).fetchone()
            if row is not None:
                cmd_id = int(row["id"])
            commit_if_needed(conn)
        except BaseException:
            rollback_if_needed(conn)
            raise
        finally:
            conn.close()

        publish_notification(
            self.db_path,
            CHANNEL_SUBAGENT_COMMANDS,
            {"job_id": clean_job, "cmd": clean_cmd, "command_id": cmd_id},
        )
        return cmd_id

    def claim_pending_commands(self, job_id: str) -> list[dict[str, Any]]:
        now = time.time()
        clean_job = str(job_id)
        conn = _ensure_bg_schema(self.db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(
                """
                SELECT id, command_type, payload_json, owner_subject, created_at
                FROM agent_background_subagent_commands
                WHERE job_id = ? AND status = 'pending'
                ORDER BY id ASC
                """,
                (clean_job,),
            ).fetchall()
            if not rows:
                rollback_if_needed(conn)
                return []
            ids = [int(r["id"]) for r in rows]
            placeholders = ",".join("?" for _ in ids)
            conn.execute(
                f"UPDATE agent_background_subagent_commands SET status = 'applied', applied_at = ? "
                f"WHERE id IN ({placeholders})",
                (now, *ids),
            )
            commit_if_needed(conn)
            commands: list[dict[str, Any]] = []
            for r in rows:
                raw_payload = str(r["payload_json"] or "{}")
                try:
                    parsed = json.loads(raw_payload)
                except ValueError:
                    parsed = {}
                commands.append(
                    {
                        "id": int(r["id"]),
                        "command_type": str(r["command_type"] or ""),
                        "payload": parsed if isinstance(parsed, dict) else {},
                        "owner_subject": str(r["owner_subject"] or "local"),
                        "created_at": float(r["created_at"] or 0.0),
                    }
                )
            return commands
        except BaseException:
            rollback_if_needed(conn)
            raise
        finally:
            conn.close()

    def _reconcile_interrupted(
        self,
        *,
        reason: str,
        current_worker_id: str | None,
        stale_seconds: float | None,
    ) -> int:
        now = time.time()
        clauses = ["status IN ('queued', 'running')"]
        params: list[Any] = []
        if current_worker_id:
            clauses.append("worker_id != ?")
            params.append(str(current_worker_id))
        if stale_seconds is not None:
            cutoff = now - max(1.0, float(stale_seconds))
            clauses.append(
                "((heartbeat_at > 0 AND heartbeat_at < ?) OR (heartbeat_at <= 0 AND updated_at < ?))"
            )
            params.extend([cutoff, cutoff])

        conn = _ensure_bg_schema(self.db_path)
        reconciled_ids: list[str] = []
        try:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(
                f"SELECT job_id FROM agent_background_subagents WHERE {' AND '.join(clauses)}",
                tuple(params),
            ).fetchall()
            safe_reason = str(reason or "服务进程已重启，未完成的后台子任务已中断")[:4000]
            for row in rows:
                jid = str(row["job_id"])
                cur = conn.execute(
                    """
                    UPDATE agent_background_subagents
                    SET status = 'interrupted', error_message = ?, finished_at = ?, updated_at = ?
                    WHERE job_id = ? AND status IN ('queued', 'running')
                    """,
                    (safe_reason, now, now, jid),
                )
                if int(getattr(cur, "rowcount", 0) or 0) > 0:
                    reconciled_ids.append(jid)
            commit_if_needed(conn)
        except BaseException:
            rollback_if_needed(conn)
            raise
        finally:
            conn.close()

        for jid in reconciled_ids:
            publish_notification(
                self.db_path,
                CHANNEL_SUBAGENT_EVENTS,
                {"job_id": jid, "status": "interrupted", "terminal": True},
            )
        return len(reconciled_ids)

    def reconcile_orphaned_on_startup(
        self,
        *,
        reason: str = "服务进程已重启，未完成的后台子任务已中断",
        current_worker_id: str | None = None,
        stale_seconds: float | None = None,
    ) -> int:
        """Mark stale orphaned queued/running jobs interrupted without killing live remote peers."""
        if stale_seconds is not None:
            effective_stale: float | None = max(1.0, float(stale_seconds))
        elif is_postgres_url(self.db_path):
            effective_stale = SUBAGENT_HEARTBEAT_TTL_SECONDS
        else:
            effective_stale = None
        return self._reconcile_interrupted(
            reason=reason,
            current_worker_id=current_worker_id,
            stale_seconds=effective_stale,
        )

    def reconcile_stale_jobs(
        self,
        *,
        stale_seconds: float = SUBAGENT_HEARTBEAT_TTL_SECONDS,
        reason: str = "后台子任务所属节点失联，已标记中断",
    ) -> int:
        """Always lease-sweep expired queued/running jobs regardless of DB backend."""
        return self._reconcile_interrupted(
            reason=reason,
            current_worker_id=None,
            stale_seconds=max(1.0, float(stale_seconds)),
        )

    def prune_old(self, max_age_seconds: float = 7 * 86400) -> int:
        cutoff = time.time() - max(60.0, float(max_age_seconds))
        conn = _ensure_bg_schema(self.db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(
                """
                SELECT job_id FROM agent_background_subagents
                WHERE status IN ('completed', 'failed', 'cancelled', 'interrupted')
                  AND updated_at < ?
                LIMIT 500
                """,
                (cutoff,),
            ).fetchall()
            job_ids = [str(r["job_id"]) for r in rows]
            if not job_ids:
                rollback_if_needed(conn)
                return 0
            placeholders = ",".join("?" for _ in job_ids)
            conn.execute(
                f"DELETE FROM agent_background_subagent_commands WHERE job_id IN ({placeholders})",
                tuple(job_ids),
            )
            cur = conn.execute(
                f"DELETE FROM agent_background_subagents WHERE job_id IN ({placeholders})",
                tuple(job_ids),
            )
            commit_if_needed(conn)
            return int(getattr(cur, "rowcount", 0) or 0)
        except BaseException:
            rollback_if_needed(conn)
            raise
        finally:
            conn.close()


@dataclass
class _LiveBackgroundJob:
    cancel_event: threading.Event = field(default_factory=threading.Event)
    done_event: threading.Event = field(default_factory=threading.Event)
    term_lock: threading.Lock = field(default_factory=threading.Lock)
    terminators: list[Callable[[], None]] = field(default_factory=list)
    steer_lock: threading.Lock = field(default_factory=threading.Lock)
    steer_queue: deque[str] = field(default_factory=deque)

    def enqueue_steer(self, message: str) -> bool:
        text = str(message or "").strip()[:4000]
        if not text:
            return False
        with self.steer_lock:
            self.steer_queue.append(text)
        return True

    def drain_steers(self) -> list[str]:
        with self.steer_lock:
            items = list(self.steer_queue)
            self.steer_queue.clear()
        return items

    def trigger_cancel(self) -> None:
        self.cancel_event.set()
        with self.term_lock:
            callbacks = list(self.terminators)
        for fn in callbacks:
            with suppress(Exception):
                fn()


def _maybe_wake_waiting_parent_checkpoint(
    db_path: str,
    parent_run_id: str,
    *,
    issuer: str = "",
    tenant_id: str = "",
    owner_subject: str = "local",
) -> bool:
    rid = str(parent_run_id or "").strip()
    if not rid:
        return False
    store = BackgroundSubagentStore(db_path)
    from ..checkpoint_store import ResumeAction, StepCheckpointStore

    ckpt_store = StepCheckpointStore(db_path)
    max_attempts = 5
    updated: dict[str, Any] | None = None
    for attempt in range(max_attempts):
        try:
            if store.count_active_for_parent_run(
                rid,
                issuer=issuer,
                tenant_id=tenant_id,
                owner_subject=owner_subject,
            ) > 0:
                return False
            latest = ckpt_store.get_latest(
                rid,
                issuer=issuer,
                tenant_id=tenant_id,
                owner_subject=owner_subject,
            )
            if (
                not isinstance(latest, Mapping)
                or str(latest.get("status") or "") != "active"
                or str(latest.get("boundary_kind") or "") != "waiting_delegation"
                or str(latest.get("resume_action") or "") == ResumeAction.AUTO_AT
            ):
                return False
            updated = ckpt_store.annotate_failure_route(
                rid,
                resume_action=ResumeAction.AUTO_AT,
                retry_after=0.0,
                issuer=issuer,
                tenant_id=tenant_id,
                owner_subject=owner_subject,
            )
            break
        except Exception as exc:
            if attempt < max_attempts - 1:
                logger.debug(
                    "Retrying waiting parent checkpoint wake for %s (attempt %d/%d): %s",
                    rid,
                    attempt + 1,
                    max_attempts,
                    exc,
                )
                time.sleep(0.02 * (attempt + 1))
                continue
            logger.warning(
                "Failed to wake waiting parent checkpoint for %s after %d attempts: %s",
                rid,
                max_attempts,
                exc,
            )
            return False

    if updated is None:
        return False
    try:
        publish_notification(
            db_path,
            CHANNEL_RUN_COMMANDS,
            {"run_id": rid, "cmd": "subagents_completed"},
        )
    except Exception as exc:
        logger.debug("Failed to publish subagents_completed notification for %s: %s", rid, exc)
    try:
        from ..auto_resume_scheduler import auto_resume_scheduler
        from ..bot_manager import bot_manager as _bm
        from ..engine import agent_engine as _eng
        from ..run_manager import agent_run_manager as _rm

        auto_resume_scheduler.schedule_for_checkpoint(
            db_path,
            updated,
            bot_manager=_bm,
            engine=_eng,
            run_manager=_rm,
        )
    except Exception as exc:
        logger.debug("Failed to schedule auto-resume for woken checkpoint %s: %s", rid, exc)
    return True


def _ensure_parent_checkpoint_woken_for_job(
    db_path: str,
    job: Mapping[str, Any] | None,
) -> bool:
    """Idempotently wake a job's waiting parent checkpoint once the job is terminal."""
    if not isinstance(job, Mapping):
        return False
    if str(job.get("status") or "") not in _TERMINAL_STATUSES:
        return False
    parent_run_id = str(job.get("parent_run_id") or "").strip()
    if not parent_run_id:
        return False
    try:
        return _maybe_wake_waiting_parent_checkpoint(
            db_path,
            parent_run_id,
            issuer=str(job.get("issuer") or ""),
            tenant_id=str(job.get("tenant_id") or ""),
            owner_subject=str(job.get("owner_subject") or "local"),
        )
    except Exception as exc:
        logger.debug(
            "Failed to ensure waiting parent checkpoint wake for run %s: %s",
            parent_run_id,
            exc,
        )
        return False


def build_pending_background_subagents_check(
    db_path: str,
    run_id: str,
    *,
    issuer: str = "",
    tenant_id: str = "",
    owner_subject: str = "local",
    bot_id: str = "",
    task_prompt: str = "",
    max_holds: int = 2,
    allow_without_step_scan: bool = False,
) -> Callable[..., bool]:
    """Build a ``final_answer_checks`` guard preventing guessed answers while subagents run."""
    hold_state = {"count": 0}
    rid = str(run_id or "").strip()

    def _memory_spawned_background(memory: Any) -> bool:
        steps = getattr(memory, "steps", None) or []
        for step in steps:
            if not isinstance(step, Mapping):
                continue
            a_msg = step.get("assistant_message")
            if not isinstance(a_msg, Mapping):
                continue
            for tc in a_msg.get("tool_calls") or ():
                if not isinstance(tc, Mapping):
                    continue
                fn = tc.get("function")
                name = (
                    str(fn.get("name") or "")
                    if isinstance(fn, Mapping)
                    else str(tc.get("name") or "")
                )
                if name == "spawn_subagent":
                    return True
        return False

    def require_background_subagents_completed(
        _candidate: str,
        memory: Any,
        agent: Any = None,
    ) -> bool:
        if not db_path or not rid:
            return True
        if not allow_without_step_scan and not _memory_spawned_background(memory):
            return True
        active = BackgroundSubagentStore(db_path).list_active_for_parent_run(
            rid,
            issuer=issuer,
            tenant_id=tenant_id,
            owner_subject=owner_subject,
        )
        if not active:
            return True
        pending_desc = ", ".join(
            f"{j['role_name'] or j['target_bot_id']} (job_id={j['job_id']}, status={j['status']})"
            for j in active[:8]
        )
        hold_state["count"] += 1
        if hold_state["count"] <= max(0, int(max_holds)):
            raise ValueError(
                f"仍有后台子智能体任务未完成（{pending_desc}）。"
                "请勿在子任务完成前猜测或编造结果；请调用 "
                "`check_subagent(action='wait', job_id='...')` 等待完成后再给出最终答复。"
            )
        with suppress(Exception):
            from ..checkpoint_store import ResumeAction, StepCheckpointStore

            step_num = int(getattr(agent, "_current_step_number", 0) or 0)
            StepCheckpointStore(db_path).save_checkpoint(
                run_id=rid,
                bot_id=str(bot_id or ""),
                step_number=step_num,
                boundary_kind="waiting_delegation",
                resume_action=ResumeAction.HANDOFF,
                issuer=issuer,
                tenant_id=tenant_id,
                owner_subject=owner_subject,
                state={
                    "task_prompt": str(task_prompt or "")[:4000],
                    "pending_job_ids": [j["job_id"] for j in active],
                    "pending_roles": [j["role_name"] or j["target_bot_id"] for j in active],
                    "reason": "等待后台子智能体完成",
                },
            )
        return True

    return require_background_subagents_completed


class BackgroundSubagentManager:
    """Multi-node thread runner paired with ``BackgroundSubagentStore`` and PG pubsub."""

    def __init__(
        self,
        *,
        worker_id: str | None = None,
        heartbeat_interval_seconds: float = SUBAGENT_HEARTBEAT_INTERVAL_SECONDS,
        heartbeat_ttl_seconds: float = SUBAGENT_HEARTBEAT_TTL_SECONDS,
    ) -> None:
        self.worker_id = (
            str(worker_id).strip()
            if worker_id
            else f"node-{socket.gethostname()}-{os.getpid()}-{uuid.uuid4().hex[:8]}"
        )
        self.heartbeat_interval_seconds = max(0.05, float(heartbeat_interval_seconds))
        self.heartbeat_ttl_seconds = max(0.5, float(heartbeat_ttl_seconds))
        self._lock = threading.Lock()
        self._live_jobs: dict[str, _LiveBackgroundJob] = {}
        self._last_stale_reconcile_ts = 0.0

    def _maybe_reconcile_stale_jobs(self, db_path: str) -> None:
        now_mono = time.monotonic()
        with self._lock:
            if now_mono - self._last_stale_reconcile_ts < 10.0:
                return
            self._last_stale_reconcile_ts = now_mono
        with suppress(Exception):
            BackgroundSubagentStore(db_path).reconcile_stale_jobs(
                stale_seconds=self.heartbeat_ttl_seconds
            )

    def _start_job_control_watcher(
        self,
        store: BackgroundSubagentStore,
        job_id: str,
        live: _LiveBackgroundJob,
    ) -> Callable[[], None]:
        stop_evt = threading.Event()
        wake_evt = threading.Event()
        unsub = get_notification_hub(store.db_path).subscribe(
            CHANNEL_SUBAGENT_COMMANDS,
            job_id,
            lambda _payload: wake_evt.set(),
        )

        def _apply_pending() -> None:
            with suppress(Exception):
                commands = store.claim_pending_commands(job_id)
                for cmd in commands:
                    ctype = str(cmd.get("command_type") or "").strip().lower()
                    payload = cmd.get("payload") or {}
                    if ctype == "cancel":
                        live.trigger_cancel()
                    elif ctype == "steer":
                        live.enqueue_steer(str(payload.get("message") or ""))

        def _watch_loop() -> None:
            last_hb = time.monotonic()
            try:
                _apply_pending()
                while not stop_evt.is_set() and not live.done_event.is_set():
                    signaled = wake_evt.wait(timeout=min(0.5, self.heartbeat_interval_seconds))
                    if stop_evt.is_set() or live.done_event.is_set():
                        break
                    if signaled:
                        wake_evt.clear()
                    _apply_pending()
                    now_mono = time.monotonic()
                    if now_mono - last_hb >= self.heartbeat_interval_seconds:
                        last_hb = now_mono
                        with suppress(Exception):
                            store.touch_heartbeat(job_id, worker_id=self.worker_id)
            finally:
                unsub()

        watcher = threading.Thread(
            target=_watch_loop,
            daemon=True,
            name=f"BgSubagentWatch-{job_id}",
        )
        watcher.start()

        def _stop() -> None:
            stop_evt.set()
            wake_evt.set()
            unsub()

        return _stop

    def _persist_suspended_approval(
        self,
        db_path: str,
        *,
        job_id: str,
        parent_bot_id: str,
        parent_run_id: str,
        issuer: str,
        tenant_id: str,
        owner_subject: str,
        request: Mapping[str, Any],
    ) -> str:
        from ..checkpoint_store import ResumeAction, StepCheckpointStore

        approval_id = str(request.get("approval_id") or f"appr_{uuid.uuid4().hex}")
        enriched_req = dict(request or {})
        enriched_req["approval_id"] = approval_id
        enriched_req.setdefault("background_job_id", job_id)
        enriched_req.setdefault("parent_run_id", parent_run_id)
        raw_kind = str(enriched_req.get("kind") or "permission_rule").strip().lower()
        boundary_kind = "waiting_oauth" if raw_kind == "mcp_oauth" else "waiting_approval"
        resume_action = (
            ResumeAction.WAIT_OAUTH
            if boundary_kind == "waiting_oauth"
            else ResumeAction.WAIT_APPROVAL
        )
        raw_target = str(enriched_req.get("target_bot_id") or "").strip()
        ckpt_bot_id = (
            parent_bot_id if (not raw_target or raw_target == "ephemeral") else raw_target
        )
        StepCheckpointStore(db_path).save_checkpoint(
            run_id=str(parent_run_id or f"bg_{job_id}"),
            bot_id=ckpt_bot_id,
            step_number=0,
            boundary_kind=boundary_kind,
            resume_action=resume_action,
            hitl_key=approval_id,
            issuer=issuer,
            tenant_id=tenant_id,
            owner_subject=owner_subject,
            state={
                "task": str(enriched_req.get("warning") or "后台子任务挂起等待审批"),
                "pending_hitl": {
                    "approval_id": approval_id,
                    "boundary_kind": boundary_kind,
                    "background_job_id": job_id,
                    "connection_id": str(enriched_req.get("connection_id") or ""),
                    "blocked_tool_name": str(enriched_req.get("tool_name") or enriched_req.get("action") or ""),
                    "blocked_args": dict(enriched_req.get("arguments") or {}) if isinstance(enriched_req.get("arguments"), Mapping) else {},
                    "request": enriched_req,
                },
            },
        )
        return "suspended"

    def spawn(
        self,
        *,
        db_path: str,
        engine: Any,
        caller_bot_id: str,
        task: str,
        target_bot_id: str = "",
        ephemeral_spec: Mapping[str, Any] | None = None,
        call_chain: list[str] | None = None,
        capability_snapshot: Any = None,
        output_schema: dict[str, Any] | None = None,
        token_budget: int = 0,
        notify_on_complete: bool = True,
        approval_requester: Callable[[dict[str, Any]], Any] | None = None,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "local",
        parent_run_id: str = "",
        run_manager: Any = None,
    ) -> dict[str, Any]:
        is_ephemeral = ephemeral_spec is not None
        clean_target = str(target_bot_id or "").strip()
        if not is_ephemeral and not clean_target:
            raise ValueError("后台子智能体必须指定 target_bot_id 或 ephemeral_spec")

        if is_ephemeral:
            role_name = str(
                (ephemeral_spec or {}).get("role_name")
                or (ephemeral_spec or {}).get("name")
                or "临时子助手"
            ).strip()[:80]
            stored_target = "ephemeral"
        else:
            bot_obj = engine.manager.get_bot(clean_target) if getattr(engine, "manager", None) else None
            role_name = str(getattr(bot_obj, "name", "") or clean_target)[:80]
            stored_target = clean_target

        store = BackgroundSubagentStore(db_path)
        job = store.create_job(
            parent_bot_id=caller_bot_id,
            target_bot_id=stored_target,
            role_name=role_name,
            task=task,
            is_ephemeral=is_ephemeral,
            parent_run_id=parent_run_id,
            worker_id=self.worker_id,
            issuer=issuer,
            tenant_id=tenant_id,
            owner_subject=owner_subject,
        )
        job_id = str(job["job_id"])
        live = _LiveBackgroundJob()
        with self._lock:
            self._live_jobs[job_id] = live

        spec_copy = dict(ephemeral_spec) if is_ephemeral and ephemeral_spec is not None else None
        chain_copy = list(call_chain) if call_chain else [caller_bot_id]
        ctx = contextvars.copy_context()

        def _notify_parent(summary: str) -> None:
            if not notify_on_complete:
                return
            with suppress(Exception):
                rm = run_manager
                if rm is None:
                    from ..run_manager import agent_run_manager as _arm

                    rm = _arm
                parent_run = rm.get_active_run(caller_bot_id, owner_subject, issuer, tenant_id)
                if parent_run is not None and callable(getattr(parent_run, "enqueue_follow_up", None)):
                    parent_run.enqueue_follow_up(summary)
                    return
                if parent_run_id:
                    from ..run_state_store import AgentRunStateStore

                    rs = AgentRunStateStore(db_path)
                    row = rs.get_run_row(parent_run_id)
                    if isinstance(row, Mapping) and str(row.get("status") or "") == "running":
                        rs.enqueue_command(
                            run_id=parent_run_id,
                            bot_id=str(row.get("bot_id") or caller_bot_id),
                            issuer=str(row.get("issuer") or issuer),
                            tenant_id=str(row.get("tenant_id") or tenant_id),
                            user_id=str(row.get("user_id") or owner_subject),
                            command_type="follow_up",
                            payload={"message": summary},
                        )
                        return
                follow_fn = getattr(rm, "follow_up_run", None)
                if callable(follow_fn):
                    follow_fn(
                        caller_bot_id,
                        summary,
                        user_id=owner_subject,
                        issuer=issuer,
                        tenant_id=tenant_id,
                    )

        bg_approval_requester: Callable[[dict[str, Any]], Any] | None = None
        if callable(approval_requester):

            def _bg_approval_requester(req: dict[str, Any]) -> Any:
                enriched = dict(req or {})
                enriched.setdefault("background_job_id", job_id)
                enriched.setdefault("parent_run_id", parent_run_id)
                enriched.setdefault("subagent_role", role_name)
                store.mark_child_status(
                    job_id,
                    "waiting_approval",
                    approval_id=str(enriched.get("approval_id") or ""),
                )
                try:
                    owner_obj = getattr(approval_requester, "__self__", None)
                    if (
                        owner_obj is not None
                        and hasattr(owner_obj, "status")
                        and hasattr(owner_obj, "request_approval")
                        and str(getattr(owner_obj, "status", "")) != "running"
                    ):
                        return self._persist_suspended_approval(
                            db_path,
                            job_id=job_id,
                            parent_bot_id=caller_bot_id,
                            parent_run_id=parent_run_id,
                            issuer=issuer,
                            tenant_id=tenant_id,
                            owner_subject=owner_subject,
                            request=enriched,
                        )
                    try:
                        return approval_requester(enriched)
                    except HITLSuspendException as susp_exc:
                        merged_req = dict(enriched)
                        if isinstance(susp_exc.request, Mapping):
                            merged_req.update(susp_exc.request)
                        merged_req.setdefault("background_job_id", job_id)
                        merged_req.setdefault("parent_run_id", parent_run_id)
                        merged_req.setdefault("subagent_role", role_name)
                        if enriched.get("target_bot_id"):
                            merged_req.setdefault("target_bot_id", enriched["target_bot_id"])
                        return self._persist_suspended_approval(
                            db_path,
                            job_id=job_id,
                            parent_bot_id=caller_bot_id,
                            parent_run_id=parent_run_id,
                            issuer=issuer,
                            tenant_id=tenant_id,
                            owner_subject=owner_subject,
                            request=merged_req,
                        )
                finally:
                    with suppress(Exception):
                        store.mark_child_status(job_id, "")

            bg_approval_requester = _bg_approval_requester

        def _worker() -> None:
            from .. import engine as _engine_mod

            stop_watcher = self._start_job_control_watcher(store, job_id, live)
            term_token = _engine_mod._active_child_terminators_var.set(
                (live.term_lock, live.terminators, live.cancel_event)
            )
            guard_token = _engine_mod._active_commit_guard_var.set(None)
            try:
                with capability_cancellation(live.cancel_event.is_set):
                    with command_lane_scheduler.acquire(
                        LANE_SUBAGENT,
                        cancel_checker=live.cancel_event.is_set,
                    ):
                        with _GLOBAL_LIMITER.acquire():
                            if live.cancel_event.is_set():
                                store.mark_cancelled(job_id)
                                return
                            if live.cancel_event.is_set() or not store.mark_running(job_id, worker_id=self.worker_id):
                                if live.cancel_event.is_set():
                                    store.mark_cancelled(job_id)
                                return
                            subtask_kwargs: dict[str, Any] = {
                                "caller_bot_id": caller_bot_id,
                                "target_bot_id": stored_target,
                                "task": task,
                                "call_chain": chain_copy,
                                "approval_requester": bg_approval_requester,
                                "capability_snapshot": capability_snapshot,
                                "isolated_session": True,
                                "output_schema": output_schema,
                                "token_budget": token_budget,
                                "ephemeral_spec": spec_copy,
                                "return_meta": True,
                            }
                            if _accepts_kwarg(engine.execute_subtask, "steer_drainer"):
                                subtask_kwargs["steer_drainer"] = live.drain_steers
                            meta = engine.execute_subtask(**subtask_kwargs)
                            if live.cancel_event.is_set():
                                store.mark_cancelled(job_id)
                                return
                            if isinstance(meta, Mapping):
                                result_text = str(meta.get("result") or "")
                                store.mark_completed(
                                    job_id,
                                    result_text=result_text,
                                    child_status=str(meta.get("child_status") or "completed"),
                                    delegation_id=str(meta.get("delegation_id") or ""),
                                    parsed_output=meta.get("parsed_output"),
                                    artifacts=list(meta.get("artifacts") or []),
                                    token_usage=dict(meta.get("token_usage") or {}),
                                )
                            else:
                                result_text = str(meta or "")
                                store.mark_completed(job_id, result_text=result_text)
                            preview = result_text.strip().replace("\n", " ")[:240]
                            _notify_parent(
                                f"【后台子任务完成】{role_name}（job_id={job_id}）：{preview or '已完成'}"
                            )
            except Exception as exc:
                if live.cancel_event.is_set() or "已取消" in str(exc):
                    store.mark_cancelled(job_id)
                else:
                    logger.warning("Background subagent %s failed: %s", job_id, exc)
                    store.mark_failed(job_id, str(exc))
                    _notify_parent(
                        f"【后台子任务失败】{role_name}（job_id={job_id}）：{str(exc)[:180]}"
                    )
            finally:
                _engine_mod._active_commit_guard_var.reset(guard_token)
                _engine_mod._active_child_terminators_var.reset(term_token)
                if parent_run_id:
                    _maybe_wake_waiting_parent_checkpoint(
                        db_path,
                        parent_run_id,
                        issuer=issuer,
                        tenant_id=tenant_id,
                        owner_subject=owner_subject,
                    )
                live.done_event.set()
                stop_watcher()
                with self._lock:
                    self._live_jobs.pop(job_id, None)

        thread = threading.Thread(
            target=ctx.run,
            args=(_worker,),
            daemon=True,
            name=f"BgSubagent-{job_id}",
        )
        thread.start()
        return job

    def get_job(
        self,
        db_path: str,
        job_id: str,
        *,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str | None = None,
    ) -> dict[str, Any] | None:
        return BackgroundSubagentStore(db_path).get_job(
            job_id,
            issuer=issuer,
            tenant_id=tenant_id,
            owner_subject=owner_subject,
        )

    def list_jobs(
        self,
        db_path: str,
        *,
        parent_bot_id: str | None = None,
        status: str | None = None,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str | None = None,
        limit: int = 30,
    ) -> list[dict[str, Any]]:
        return BackgroundSubagentStore(db_path).list_jobs(
            parent_bot_id=parent_bot_id,
            status=status,
            issuer=issuer,
            tenant_id=tenant_id,
            owner_subject=owner_subject,
            limit=limit,
        )

    def wait_for_job(
        self,
        db_path: str,
        job_id: str,
        *,
        timeout_seconds: float = 30.0,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str | None = "local",
    ) -> dict[str, Any] | None:
        store = BackgroundSubagentStore(db_path)
        job = store.get_job(
            job_id,
            issuer=issuer,
            tenant_id=tenant_id,
            owner_subject=owner_subject,
        )
        if job is None:
            return None
        deadline = time.monotonic() + max(0.05, float(timeout_seconds))
        with self._lock:
            live = self._live_jobs.get(job_id)
        if live is not None:
            while not live.done_event.is_set():
                check_model_cancellation()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                live.done_event.wait(timeout=min(0.05, remaining))
            latest_job = store.get_job(
                job_id,
                issuer=issuer,
                tenant_id=tenant_id,
                owner_subject=owner_subject,
            )
            _ensure_parent_checkpoint_woken_for_job(db_path, latest_job)
            return latest_job
        if job["status"] in _TERMINAL_STATUSES:
            _ensure_parent_checkpoint_woken_for_job(db_path, job)
            return job

        wake_evt = threading.Event()
        unsub = get_notification_hub(store.db_path).subscribe(
            CHANNEL_SUBAGENT_EVENTS,
            job_id,
            lambda payload: wake_evt.set() if payload.get("terminal") else None,
        )
        try:
            while True:
                check_model_cancellation()
                job = store.get_job(
                    job_id,
                    issuer=issuer,
                    tenant_id=tenant_id,
                    owner_subject=owner_subject,
                )
                if job is None or job["status"] in _TERMINAL_STATUSES:
                    _ensure_parent_checkpoint_woken_for_job(db_path, job)
                    return job
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    _ensure_parent_checkpoint_woken_for_job(db_path, job)
                    return job
                self._maybe_reconcile_stale_jobs(store.db_path)
                wake_evt.wait(timeout=min(0.25, remaining))
                wake_evt.clear()
        finally:
            unsub()

    def steer_job(
        self,
        db_path: str,
        job_id: str,
        message: str,
        *,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str | None = "local",
    ) -> bool:
        text = str(message or "").strip()[:4000]
        if not text:
            return False
        store = BackgroundSubagentStore(db_path)
        job = store.get_job(
            job_id,
            issuer=issuer,
            tenant_id=tenant_id,
            owner_subject=owner_subject,
        )
        if job is None or job["status"] in _TERMINAL_STATUSES:
            return False
        with self._lock:
            live = self._live_jobs.get(job_id)
        if live is not None:
            return live.enqueue_steer(text)
        store.enqueue_command(
            job_id,
            command_type="steer",
            payload={"message": text},
            parent_bot_id=str(job.get("parent_bot_id") or ""),
            issuer=issuer,
            tenant_id=tenant_id,
            owner_subject=str(job.get("owner_subject") or owner_subject or "local"),
        )
        return True

    def cancel_job(
        self,
        db_path: str,
        job_id: str,
        *,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str | None = "local",
    ) -> bool:
        store = BackgroundSubagentStore(db_path)
        job = store.get_job(
            job_id,
            issuer=issuer,
            tenant_id=tenant_id,
            owner_subject=owner_subject,
        )
        if job is None or job["status"] in _TERMINAL_STATUSES:
            return False
        store.mark_cancelled(job_id)
        parent_run_id = str(job.get("parent_run_id") or "").strip()
        if parent_run_id:
            _maybe_wake_waiting_parent_checkpoint(
                db_path,
                parent_run_id,
                issuer=str(job.get("issuer") or ""),
                tenant_id=str(job.get("tenant_id") or ""),
                owner_subject=str(job.get("owner_subject") or "local"),
            )
        with self._lock:
            live = self._live_jobs.get(job_id)
        if live is not None:
            live.trigger_cancel()
        else:
            store.enqueue_command(
                job_id,
                command_type="cancel",
                parent_bot_id=str(job.get("parent_bot_id") or ""),
                issuer=issuer,
                tenant_id=tenant_id,
                owner_subject=str(job.get("owner_subject") or owner_subject or "local"),
            )
        return True


background_subagent_manager = BackgroundSubagentManager()

__all__ = [
    "BACKGROUND_SUBAGENT_SCHEMA_SQL",
    "SUBAGENT_HEARTBEAT_INTERVAL_SECONDS",
    "SUBAGENT_HEARTBEAT_TTL_SECONDS",
    "BackgroundSubagentManager",
    "BackgroundSubagentStore",
    "background_subagent_manager",
    "build_pending_background_subagents_check",
    "reset_background_subagent_schema_cache",
]
