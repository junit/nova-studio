"""Two-level concurrency limiter, isolated delegation session store,
and concurrent fan-out executor (inspired by WeKnora collaboration/runtime.go
and OpenMausBot agents-burst-tool.ts).
"""

from __future__ import annotations

import concurrent.futures
import contextvars
import json
import os
import threading
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from contextlib import contextmanager
from typing import Any

from core.db_backend import commit_if_needed, is_postgres_url, rollback_if_needed
from core.persistence import database_path, open_database

from ..model_streaming import check_model_cancellation
from ..secret_redaction import redact_structured
from .prefix_gate import PrefixCacheGate

DEFAULT_BATCH_CONCURRENCY = 4
MAX_BATCH_CONCURRENCY = 6
MAX_GLOBAL_CONCURRENT_SUBAGENTS = 12

DELEGATION_SESSION_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS agent_delegation_sessions (
    delegation_id TEXT PRIMARY KEY,
    root_run_id TEXT NOT NULL,
    caller_bot_id TEXT NOT NULL,
    target_bot_id TEXT NOT NULL,
    issuer TEXT NOT NULL DEFAULT '',
    tenant_id TEXT NOT NULL DEFAULT '',
    owner_subject TEXT NOT NULL DEFAULT 'local',
    messages_json TEXT NOT NULL DEFAULT '[]',
    output_schema_json TEXT NOT NULL DEFAULT '',
    updated_at DOUBLE PRECISION NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_agent_delegation_sessions_scope
    ON agent_delegation_sessions(issuer, tenant_id, owner_subject, updated_at DESC);
"""

_schema_lock = threading.RLock()
_INITIALIZED_SCHEMAS: set[tuple[str, int, int]] = set()


def reset_delegation_session_schema_cache() -> None:
    with _schema_lock:
        _INITIALIZED_SCHEMAS.clear()


def _ensure_session_schema(db_path: str) -> Any:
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
                connection.executescript(DELEGATION_SESSION_SCHEMA_SQL)
                commit_if_needed(connection)
                _INITIALIZED_SCHEMAS.add(stamp)
        return connection
    except BaseException:
        connection.close()
        raise


def _resolve_global_limit() -> int:
    raw = str(os.getenv("NOVA_STUDIO_MAX_CONCURRENT_SUBAGENTS", "") or "").strip()
    if raw:
        try:
            return max(1, min(64, int(raw)))
        except ValueError:
            pass
    return MAX_GLOBAL_CONCURRENT_SUBAGENTS


class CollaborationLimiter:
    """Two-level semaphore enforcing process-global and per-batch concurrency bounds."""

    def __init__(self, max_global: int | None = None) -> None:
        limit = max(1, int(max_global if max_global is not None else _resolve_global_limit()))
        self._max_global = limit
        self._global_sem = threading.BoundedSemaphore(limit)

    @property
    def max_global(self) -> int:
        return self._max_global

    @contextmanager
    def acquire(self, *, timeout_seconds: float = 120.0):
        deadline = time.monotonic() + max(0.05, float(timeout_seconds))
        acquired = False
        while not acquired:
            check_model_cancellation()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("协同并发队列等待超时")
            acquired = self._global_sem.acquire(timeout=min(0.05, remaining))
        try:
            yield
        finally:
            self._global_sem.release()


_GLOBAL_LIMITER = CollaborationLimiter()


class DelegationSessionStore:
    """Isolated conversation store for delegated subtasks (never pollutes target main chat)."""

    def __init__(self, db_path: str | None = None) -> None:
        self.db_path = database_path(db_path)

    def save_session(
        self,
        *,
        delegation_id: str,
        root_run_id: str,
        caller_bot_id: str,
        target_bot_id: str,
        messages: Sequence[Mapping[str, Any]],
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "local",
        output_schema: Mapping[str, Any] | None = None,
    ) -> None:
        now = time.time()
        safe_msgs = redact_structured([dict(m) for m in messages])
        msgs_json = json.dumps(safe_msgs, ensure_ascii=False, default=str)
        schema_json = json.dumps(dict(output_schema), ensure_ascii=False) if output_schema else ""

        conn = _ensure_session_schema(self.db_path)
        try:
            conn.execute(
                """
                INSERT INTO agent_delegation_sessions (
                    delegation_id, root_run_id, caller_bot_id, target_bot_id,
                    issuer, tenant_id, owner_subject, messages_json,
                    output_schema_json, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(delegation_id) DO UPDATE SET
                    messages_json = excluded.messages_json,
                    output_schema_json = excluded.output_schema_json,
                    updated_at = excluded.updated_at
                """,
                (
                    delegation_id,
                    root_run_id,
                    caller_bot_id,
                    target_bot_id,
                    str(issuer or ""),
                    str(tenant_id or ""),
                    str(owner_subject or "local"),
                    msgs_json,
                    schema_json,
                    now,
                ),
            )
            commit_if_needed(conn)
        except BaseException:
            rollback_if_needed(conn)
            raise
        finally:
            conn.close()

    def load_session(
        self,
        delegation_id: str,
        *,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str | None = None,
    ) -> dict[str, Any] | None:
        conn = _ensure_session_schema(self.db_path)
        try:
            clauses = ["delegation_id = ?", "issuer = ?", "tenant_id = ?"]
            params: list[Any] = [delegation_id, str(issuer or ""), str(tenant_id or "")]
            if owner_subject is not None:
                clauses.append("owner_subject = ?")
                params.append(str(owner_subject or "local"))
            row = conn.execute(
                f"SELECT * FROM agent_delegation_sessions WHERE {' AND '.join(clauses)} LIMIT 1",
                tuple(params),
            ).fetchone()
            if row is None:
                return None
            try:
                messages = json.loads(str(row["messages_json"] or "[]"))
            except ValueError:
                messages = []
            try:
                raw_schema = str(row["output_schema_json"] or "")
                output_schema = json.loads(raw_schema) if raw_schema else None
            except ValueError:
                output_schema = None
            return {
                "delegation_id": str(row["delegation_id"]),
                "root_run_id": str(row["root_run_id"]),
                "caller_bot_id": str(row["caller_bot_id"]),
                "target_bot_id": str(row["target_bot_id"]),
                "issuer": str(row["issuer"] or ""),
                "tenant_id": str(row["tenant_id"] or ""),
                "owner_subject": str(row["owner_subject"] or "local"),
                "messages": messages if isinstance(messages, list) else [],
                "output_schema": output_schema if isinstance(output_schema, dict) else None,
                "updated_at": float(row["updated_at"] or 0.0),
            }
        finally:
            conn.close()

    def append_turn(
        self,
        *,
        delegation_id: str,
        root_run_id: str,
        caller_bot_id: str,
        target_bot_id: str,
        user_message: str,
        assistant_message: str,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "local",
        output_schema: Mapping[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        existing = self.load_session(
            delegation_id,
            issuer=issuer,
            tenant_id=tenant_id,
            owner_subject=owner_subject,
        )
        history = list(existing["messages"]) if existing else []
        history.append({"role": "user", "content": str(user_message or "")})
        history.append({"role": "assistant", "content": str(assistant_message or "")})
        self.save_session(
            delegation_id=delegation_id,
            root_run_id=root_run_id,
            caller_bot_id=caller_bot_id,
            target_bot_id=target_bot_id,
            messages=history,
            issuer=issuer,
            tenant_id=tenant_id,
            owner_subject=owner_subject,
            output_schema=output_schema or (existing.get("output_schema") if existing else None),
        )
        return history


def run_delegation_batch(
    tasks: Sequence[Mapping[str, Any]],
    dispatch_one: Callable[[int, Mapping[str, Any], PrefixCacheGate], dict[str, Any]],
    *,
    max_concurrency: int = DEFAULT_BATCH_CONCURRENCY,
    prefix_gate: PrefixCacheGate | None = None,
    limiter: CollaborationLimiter | None = None,
    approval_requester: Callable[[dict[str, Any]], Any] | None = None,
    require_batch_approval: bool = False,
) -> list[dict[str, Any]]:
    """Fan out independent delegations concurrently while preserving input ordering."""
    if not tasks:
        return []

    if require_batch_approval and len(tasks) >= 3 and callable(approval_requester):
        batch_tasks = [
            {
                "agent_name": str(item.get("agent_name") or item.get("target_bot_id") or ""),
                "target_bot_id": str(item.get("target_bot_id") or ""),
                "task": str(item.get("task") or "")[:300],
            }
            for item in tasks
        ]
        summary_lines = [
            f"- {item['agent_name']}: {item['task'][:120]}"
            for item in batch_tasks
        ]
        decision = approval_requester(
            {
                "approval_id": f"batch_{uuid.uuid4().hex[:12]}",
                "kind": "batch_delegation",
                "api_path": f"delegate_batch({len(tasks)} tasks)",
                "action": f"并发委派 {len(tasks)} 个子助手任务",
                "target_summary": f"即将并发委派 {len(tasks)} 个子智能体任务",
                "summary": "\n".join(summary_lines),
                "warning": "本次将并行启动多个子智能体协同执行，可能产生较高的模型调用与工具执行开销，请确认后继续。",
                "payload": {"tasks": batch_tasks, "count": len(batch_tasks)},
                "tasks": batch_tasks,
            }
        )
        approved = decision is True or (
            isinstance(decision, str) and decision.strip().lower() in {"approve", "approved", "allow", "yes"}
        ) or (
            isinstance(decision, Mapping) and str(decision.get("decision") or "").strip().lower() in {"approve", "approved", "allow", "yes"}
        )
        if not approved:
            return [
                {
                    "index": idx,
                    "agent_name": str(item.get("agent_name") or item.get("target_bot_id") or ""),
                    "status": "cancelled",
                    "error": "批量并发委派未获用户批准，已取消执行。",
                }
                for idx, item in enumerate(tasks)
            ]

    gate = prefix_gate or PrefixCacheGate()
    eff_limiter = limiter or _GLOBAL_LIMITER
    workers = max(1, min(MAX_BATCH_CONCURRENCY, int(max_concurrency or DEFAULT_BATCH_CONCURRENCY), len(tasks)))
    results: dict[int, dict[str, Any]] = {}

    def _run_indexed(idx: int, item: Mapping[str, Any]) -> dict[str, Any]:
        t0 = time.monotonic()
        try:
            with eff_limiter.acquire():
                outcome = dispatch_one(idx, item, gate)
            elapsed = round(time.monotonic() - t0, 2)
            out = dict(outcome) if isinstance(outcome, Mapping) else {"result": str(outcome)}
            out.setdefault("index", idx)
            out.setdefault("status", "success")
            out.setdefault("elapsed_seconds", elapsed)
            return out
        except Exception as exc:
            check_model_cancellation()
            elapsed = round(time.monotonic() - t0, 2)
            return {
                "index": idx,
                "agent_name": str(item.get("agent_name") or item.get("target_bot_id") or ""),
                "status": "error",
                "error": str(exc),
                "elapsed_seconds": elapsed,
            }

    executor = concurrent.futures.ThreadPoolExecutor(max_workers=workers)
    future_to_idx: dict[concurrent.futures.Future[dict[str, Any]], int] = {}
    try:
        for idx, item in enumerate(tasks):
            ctx = contextvars.copy_context()
            fut = executor.submit(ctx.run, _run_indexed, idx, item)
            future_to_idx[fut] = idx

        pending = set(future_to_idx.keys())
        while pending:
            check_model_cancellation()
            done, pending = concurrent.futures.wait(pending, timeout=0.05)
            for fut in done:
                idx = future_to_idx[fut]
                results[idx] = fut.result()
    except BaseException:
        for fut in future_to_idx:
            fut.cancel()
        executor.shutdown(wait=False, cancel_futures=True)
        raise
    else:
        executor.shutdown(wait=True)

    return [results[idx] for idx in range(len(tasks))]


__all__ = [
    "CollaborationLimiter",
    "DEFAULT_BATCH_CONCURRENCY",
    "DELEGATION_SESSION_SCHEMA_SQL",
    "DelegationSessionStore",
    "MAX_BATCH_CONCURRENCY",
    "MAX_GLOBAL_CONCURRENT_SUBAGENTS",
    "reset_delegation_session_schema_cache",
    "run_delegation_batch",
]
