"""Async background subagent job store and manager (inspired by opencode/openclaw/deer-flow).

Allows long-running delegations (registered or ephemeral) to run detached from
the parent turn's short-lived cancellation token, survive tool-call return,
be polled/waited/cancelled cleanly, and push concise completion notices back
into an active parent run's ``follow_up`` queue.
"""

from __future__ import annotations

import contextvars
import json
import logging
import os
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Any

from core.db_backend import commit_if_needed, is_postgres_url, rollback_if_needed
from core.persistence import database_path, open_database
from core.runtime_context import capability_cancellation

from ..command_lanes import LANE_SUBAGENT, command_lane_scheduler
from ..model_streaming import check_model_cancellation
from ..secret_redaction import redact_structured
from .runtime import _GLOBAL_LIMITER

logger = logging.getLogger("tim.agent.background_subagents")

_TERMINAL_STATUSES = frozenset({"completed", "failed", "cancelled", "interrupted"})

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
    issuer TEXT NOT NULL DEFAULT '',
    tenant_id TEXT NOT NULL DEFAULT '',
    owner_subject TEXT NOT NULL DEFAULT 'local',
    created_at DOUBLE PRECISION NOT NULL,
    started_at DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    finished_at DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    updated_at DOUBLE PRECISION NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_agent_bg_subagents_scope
    ON agent_background_subagents(issuer, tenant_id, owner_subject, parent_bot_id, created_at DESC);
"""

_schema_lock = threading.RLock()
_INITIALIZED_SCHEMAS: set[tuple[str, int, int]] = set()


def reset_background_subagent_schema_cache() -> None:
    with _schema_lock:
        _INITIALIZED_SCHEMAS.clear()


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
        "issuer": str(row["issuer"] or ""),
        "tenant_id": str(row["tenant_id"] or ""),
        "owner_subject": str(row["owner_subject"] or "local"),
        "created_at": float(row["created_at"] or 0.0),
        "started_at": float(row["started_at"] or 0.0),
        "finished_at": float(row["finished_at"] or 0.0),
        "updated_at": float(row["updated_at"] or 0.0),
    }


class BackgroundSubagentStore:
    """Durable SQLite/PostgreSQL store for background subagent jobs."""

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
                    is_ephemeral, task, status, issuer, tenant_id, owner_subject,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?, ?, ?, ?)
                """,
                (
                    job_id,
                    str(parent_bot_id),
                    str(parent_run_id or ""),
                    str(target_bot_id or ""),
                    str(role_name or "")[:80],
                    1 if is_ephemeral else 0,
                    str(task or "")[:16_000],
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

    def mark_running(self, job_id: str) -> bool:
        now = time.time()
        conn = _ensure_bg_schema(self.db_path)
        try:
            cur = conn.execute(
                """
                UPDATE agent_background_subagents
                SET status = 'running', started_at = ?, updated_at = ?
                WHERE job_id = ? AND status = 'queued'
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
                    str(job_id),
                ),
            )
            commit_if_needed(conn)
            return int(getattr(cur, "rowcount", 0) or 0) > 0
        except BaseException:
            rollback_if_needed(conn)
            raise
        finally:
            conn.close()

    def mark_failed(self, job_id: str, error_message: str) -> bool:
        now = time.time()
        conn = _ensure_bg_schema(self.db_path)
        try:
            cur = conn.execute(
                """
                UPDATE agent_background_subagents
                SET status = 'failed', error_message = ?, finished_at = ?, updated_at = ?
                WHERE job_id = ? AND status IN ('queued', 'running')
                """,
                (str(error_message or "")[:4000], now, now, str(job_id)),
            )
            commit_if_needed(conn)
            return int(getattr(cur, "rowcount", 0) or 0) > 0
        except BaseException:
            rollback_if_needed(conn)
            raise
        finally:
            conn.close()

    def mark_cancelled(self, job_id: str, reason: str = "已取消后台子任务") -> bool:
        now = time.time()
        conn = _ensure_bg_schema(self.db_path)
        try:
            cur = conn.execute(
                """
                UPDATE agent_background_subagents
                SET status = 'cancelled', error_message = ?, finished_at = ?, updated_at = ?
                WHERE job_id = ? AND status IN ('queued', 'running')
                """,
                (str(reason or "已取消后台子任务")[:4000], now, now, str(job_id)),
            )
            commit_if_needed(conn)
            return int(getattr(cur, "rowcount", 0) or 0) > 0
        except BaseException:
            rollback_if_needed(conn)
            raise
        finally:
            conn.close()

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

    def reconcile_orphaned_on_startup(
        self,
        *,
        reason: str = "服务进程已重启，未完成的后台子任务已中断",
    ) -> int:
        """Mark in-flight queued/running background subagent jobs as interrupted after restart."""
        now = time.time()
        conn = _ensure_bg_schema(self.db_path)
        try:
            cur = conn.execute(
                """
                UPDATE agent_background_subagents
                SET status = 'interrupted', error_message = ?, finished_at = ?, updated_at = ?
                WHERE status IN ('queued', 'running')
                """,
                (str(reason or "服务进程已重启，未完成的后台子任务已中断")[:4000], now, now),
            )
            commit_if_needed(conn)
            return int(getattr(cur, "rowcount", 0) or 0)
        except BaseException:
            rollback_if_needed(conn)
            raise
        finally:
            conn.close()

    def prune_old(self, max_age_seconds: float = 7 * 86400) -> int:
        cutoff = time.time() - max(60.0, float(max_age_seconds))
        conn = _ensure_bg_schema(self.db_path)
        try:
            cur = conn.execute(
                """
                DELETE FROM agent_background_subagents
                WHERE status IN ('completed', 'failed', 'cancelled', 'interrupted')
                  AND updated_at < ?
                """,
                (cutoff,),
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


class BackgroundSubagentManager:
    """In-process thread runner paired with ``BackgroundSubagentStore``."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._live_jobs: dict[str, _LiveBackgroundJob] = {}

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
            role_name = str((ephemeral_spec or {}).get("role_name") or (ephemeral_spec or {}).get("name") or "临时子助手").strip()[:80]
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

        def _worker() -> None:
            from .. import engine as _engine_mod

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
                            store.mark_running(job_id)
                            meta = engine.execute_subtask(
                                caller_bot_id=caller_bot_id,
                                target_bot_id=stored_target,
                                task=task,
                                call_chain=chain_copy,
                                approval_requester=None,
                                capability_snapshot=capability_snapshot,
                                isolated_session=True,
                                output_schema=output_schema,
                                token_budget=token_budget,
                                ephemeral_spec=spec_copy,
                                return_meta=True,
                            )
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
                live.done_event.set()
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
        if job is None or job["status"] in _TERMINAL_STATUSES:
            return job
        with self._lock:
            live = self._live_jobs.get(job_id)
        if live is not None:
            deadline = time.monotonic() + max(0.05, float(timeout_seconds))
            while not live.done_event.is_set():
                check_model_cancellation()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                live.done_event.wait(timeout=min(0.05, remaining))
        return store.get_job(
            job_id,
            issuer=issuer,
            tenant_id=tenant_id,
            owner_subject=owner_subject,
        )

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
        with self._lock:
            live = self._live_jobs.get(job_id)
        if live is not None:
            live.cancel_event.set()
            with live.term_lock:
                callbacks = list(live.terminators)
            for fn in callbacks:
                with suppress(Exception):
                    fn()
        return True


background_subagent_manager = BackgroundSubagentManager()

__all__ = [
    "BACKGROUND_SUBAGENT_SCHEMA_SQL",
    "BackgroundSubagentManager",
    "BackgroundSubagentStore",
    "background_subagent_manager",
    "reset_background_subagent_schema_cache",
]
