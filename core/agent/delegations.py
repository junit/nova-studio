"""Persistent multi-bot delegation tree state machine (PostgreSQL & SQLite)."""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
import uuid
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass
from typing import Any

from core.db_backend import is_postgres_url
from core.persistence import database_path, open_database

from .constants import DEFAULT_SUBTASK_MAX_STEPS
from .secret_redaction import redact_secrets

DEFAULT_MAX_DELEGATION_DEPTH = 4
DEFAULT_MAX_TREE_NODES = 12
DEFAULT_MAX_TREE_STEPS = 180
DEFAULT_MAX_DUPLICATE_DISPATCHES = 2
MAX_RESULT_PREVIEW_CHARS = 800
MAX_TASK_PREVIEW_CHARS = 500
MAX_ERROR_CHARS = 600

TERMINAL_STATUSES = frozenset(
    {"completed", "failed", "cancelled", "interrupted", "refused"}
)

DELEGATION_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS agent_delegations (
    delegation_id TEXT PRIMARY KEY,
    root_run_id TEXT NOT NULL,
    parent_delegation_id TEXT NOT NULL DEFAULT '',
    issuer TEXT NOT NULL DEFAULT '',
    tenant_id TEXT NOT NULL DEFAULT '',
    owner_subject TEXT NOT NULL DEFAULT 'local',
    caller_bot_id TEXT NOT NULL,
    target_bot_id TEXT NOT NULL,
    depth INTEGER NOT NULL DEFAULT 1,
    chain_json TEXT NOT NULL DEFAULT '[]',
    task_fingerprint TEXT NOT NULL,
    task_preview TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    outcome TEXT NOT NULL DEFAULT '',
    step_budget INTEGER NOT NULL DEFAULT 15,
    steps_used INTEGER NOT NULL DEFAULT 0,
    result_preview TEXT NOT NULL DEFAULT '',
    error_message TEXT NOT NULL DEFAULT '',
    worker_id TEXT NOT NULL DEFAULT '',
    created_at DOUBLE PRECISION NOT NULL,
    started_at DOUBLE PRECISION,
    finished_at DOUBLE PRECISION,
    updated_at DOUBLE PRECISION NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_agent_delegations_root
    ON agent_delegations(root_run_id, created_at);

CREATE INDEX IF NOT EXISTS idx_agent_delegations_scope
    ON agent_delegations(issuer, tenant_id, owner_subject, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_agent_delegations_status
    ON agent_delegations(status, updated_at);
"""

_schema_lock = threading.RLock()
_INITIALIZED_SCHEMAS: set[tuple[str, int, int]] = set()
_PROCESS_WORKER_ID = f"worker-{os.getpid()}-{uuid.uuid4().hex[:8]}"


def reset_delegation_schema_cache() -> None:
    """Clear schema initialization cache (useful for isolated tests)."""
    with _schema_lock:
        _INITIALIZED_SCHEMAS.clear()


def _ensure_delegation_schema(db_path: str) -> Any:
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
                connection.executescript(DELEGATION_SCHEMA_SQL)
                if getattr(connection, "in_transaction", False):
                    connection.commit()
                _INITIALIZED_SCHEMAS.add(stamp)
        return connection
    except BaseException:
        connection.close()
        raise


@dataclass(frozen=True)
class DelegationLimits:
    """Hard resource & anti-loop bounds enforced per delegation tree."""

    max_depth: int = DEFAULT_MAX_DELEGATION_DEPTH
    max_tree_nodes: int = DEFAULT_MAX_TREE_NODES
    max_tree_steps: int = DEFAULT_MAX_TREE_STEPS
    max_duplicate_dispatches: int = DEFAULT_MAX_DUPLICATE_DISPATCHES
    default_child_steps: int = DEFAULT_SUBTASK_MAX_STEPS


@dataclass(frozen=True)
class DelegationAdmission:
    """Outcome of admitting one child-bot delegation node into the tree."""

    admitted: bool
    delegation_id: str
    root_run_id: str
    parent_delegation_id: str
    depth: int
    allocated_steps: int
    outcome: str
    message: str


def _parse_bounded_int_env(name: str, default: int, *, minimum: int, maximum: int) -> int:
    raw = str(os.getenv(name, "") or "").strip()
    if not raw:
        return default
    try:
        val = int(raw)
    except ValueError:
        return default
    return max(minimum, min(maximum, val))


def load_delegation_limits() -> DelegationLimits:
    """Read optional environment overrides for delegation safety bounds."""
    return DelegationLimits(
        max_depth=_parse_bounded_int_env(
            "NOVA_STUDIO_DELEGATION_MAX_DEPTH",
            DEFAULT_MAX_DELEGATION_DEPTH,
            minimum=1,
            maximum=10,
        ),
        max_tree_nodes=_parse_bounded_int_env(
            "NOVA_STUDIO_DELEGATION_MAX_NODES",
            DEFAULT_MAX_TREE_NODES,
            minimum=1,
            maximum=100,
        ),
        max_tree_steps=_parse_bounded_int_env(
            "NOVA_STUDIO_DELEGATION_MAX_STEPS",
            DEFAULT_MAX_TREE_STEPS,
            minimum=1,
            maximum=500,
        ),
        max_duplicate_dispatches=DEFAULT_MAX_DUPLICATE_DISPATCHES,
        default_child_steps=DEFAULT_SUBTASK_MAX_STEPS,
    )


def compute_task_fingerprint(
    caller_bot_id: str,
    target_bot_id: str,
    task: str,
) -> str:
    """Return a stable SHA-256 fingerprint for deduplication & anti-replay."""
    collapsed_task = re.sub(r"\s+", " ", str(task or "").strip()).lower()
    raw = json.dumps(
        [
            str(caller_bot_id or "").strip(),
            str(target_bot_id or "").strip(),
            collapsed_task,
        ],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _row_to_delegation(row: Any) -> dict[str, Any]:
    raw_chain = row["chain_json"]
    try:
        chain = json.loads(raw_chain) if raw_chain else []
    except (TypeError, json.JSONDecodeError):
        chain = []
    if not isinstance(chain, list):
        chain = []
    return {
        "delegation_id": str(row["delegation_id"]),
        "root_run_id": str(row["root_run_id"]),
        "parent_delegation_id": str(row["parent_delegation_id"] or ""),
        "issuer": str(row["issuer"] or ""),
        "tenant_id": str(row["tenant_id"] or ""),
        "owner_subject": str(row["owner_subject"] or "local"),
        "caller_bot_id": str(row["caller_bot_id"]),
        "target_bot_id": str(row["target_bot_id"]),
        "depth": int(row["depth"] or 1),
        "chain": chain,
        "task_fingerprint": str(row["task_fingerprint"] or ""),
        "task_preview": str(row["task_preview"] or ""),
        "status": str(row["status"]),
        "outcome": str(row["outcome"] or ""),
        "step_budget": int(row["step_budget"] or 0),
        "steps_used": int(row["steps_used"] or 0),
        "result_preview": str(row["result_preview"] or ""),
        "error_message": str(row["error_message"] or ""),
        "worker_id": str(row["worker_id"] or ""),
        "created_at": float(row["created_at"]),
        "started_at": float(row["started_at"]) if row["started_at"] is not None else None,
        "finished_at": float(row["finished_at"]) if row["finished_at"] is not None else None,
        "updated_at": float(row["updated_at"]),
    }


def _summarize_tree(root_run_id: str, nodes: list[dict[str, Any]]) -> dict[str, Any]:
    active = 0
    completed = 0
    failed = 0
    refused = 0
    interrupted = 0
    cancelled = 0
    max_depth = 0
    total_steps = 0
    latest_updated = 0.0
    for n in nodes:
        st = n["status"]
        if st in {"queued", "running"}:
            active += 1
        elif st == "completed":
            completed += 1
        elif st == "failed":
            failed += 1
        elif st == "refused":
            refused += 1
        elif st == "interrupted":
            interrupted += 1
        elif st == "cancelled":
            cancelled += 1
        max_depth = max(max_depth, int(n.get("depth") or 0))
        total_steps += int(n.get("steps_used") or 0)
        latest_updated = max(latest_updated, float(n.get("updated_at") or 0.0))

    if active > 0:
        tree_status = "running"
    elif interrupted > 0:
        tree_status = "interrupted"
    elif failed > 0:
        tree_status = "failed"
    elif cancelled > 0 and completed == 0:
        tree_status = "cancelled"
    elif completed > 0:
        tree_status = "completed"
    elif refused > 0:
        tree_status = "refused"
    else:
        tree_status = "empty"

    return {
        "root_run_id": root_run_id,
        "nodes": nodes,
        "summary": {
            "total_nodes": len(nodes),
            "active_nodes": active,
            "completed_nodes": completed,
            "failed_nodes": failed,
            "refused_nodes": refused,
            "interrupted_nodes": interrupted,
            "cancelled_nodes": cancelled,
            "max_depth": max_depth,
            "total_steps_used": total_steps,
            "status": tree_status,
            "updated_at": latest_updated,
        },
    }


class DelegationStore:
    """Persistent store and admission state machine for multi-bot delegation trees."""

    def __init__(self, path: str | None = None, *, worker_id: str | None = None) -> None:
        self.path = database_path(path)
        self.worker_id = str(worker_id or _PROCESS_WORKER_ID)

    def _insert_refusal(
        self,
        connection: Any,
        *,
        delegation_id: str,
        root_run_id: str,
        parent_delegation_id: str,
        issuer: str,
        tenant_id: str,
        owner_subject: str,
        caller_bot_id: str,
        target_bot_id: str,
        depth: int,
        full_chain: list[str],
        fingerprint: str,
        task_preview: str,
        outcome: str,
        reason: str,
        now: float,
    ) -> DelegationAdmission:
        connection.execute(
            """
            INSERT INTO agent_delegations (
                delegation_id, root_run_id, parent_delegation_id,
                issuer, tenant_id, owner_subject,
                caller_bot_id, target_bot_id, depth, chain_json,
                task_fingerprint, task_preview, status, outcome,
                step_budget, steps_used, result_preview, error_message,
                worker_id, created_at, started_at, finished_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'refused', ?, 0, 0, '', ?, ?, ?, NULL, ?, ?)
            """,
            (
                delegation_id,
                root_run_id,
                parent_delegation_id,
                issuer,
                tenant_id,
                owner_subject,
                caller_bot_id,
                target_bot_id,
                depth,
                json.dumps(full_chain, ensure_ascii=False),
                fingerprint,
                task_preview,
                outcome,
                reason[:MAX_ERROR_CHARS],
                self.worker_id,
                now,
                now,
                now,
            ),
        )
        return DelegationAdmission(
            admitted=False,
            delegation_id=delegation_id,
            root_run_id=root_run_id,
            parent_delegation_id=parent_delegation_id,
            depth=depth,
            allocated_steps=0,
            outcome=outcome,
            message=reason,
        )

    def admit_delegation(
        self,
        *,
        root_run_id: str,
        parent_delegation_id: str = "",
        caller_bot_id: str,
        target_bot_id: str,
        chain: Sequence[str],
        task: str,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "local",
        limits: DelegationLimits | None = None,
        allow_replay: bool = False,
    ) -> DelegationAdmission:
        """Validate cycle/depth/anti-replay/budgets atomically and persist the node."""
        eff_limits = limits or load_delegation_limits()
        clean_root = str(root_run_id or f"delegate_{uuid.uuid4().hex}").strip()
        clean_parent = str(parent_delegation_id or "").strip()
        clean_issuer = str(issuer or "")
        clean_tenant = str(tenant_id or "")
        clean_owner = str(owner_subject or "local")
        norm_chain = tuple(str(x) for x in (chain or (caller_bot_id,)))
        full_chain = list(norm_chain) + [str(target_bot_id)]
        depth = len(norm_chain)
        fingerprint = compute_task_fingerprint(caller_bot_id, target_bot_id, task)
        safe_preview = redact_secrets(str(task or "").strip())[:MAX_TASK_PREVIEW_CHARS]
        delegation_id = f"del_{uuid.uuid4().hex[:16]}"
        now = time.time()

        connection = _ensure_delegation_schema(self.path)
        try:
            connection.execute("BEGIN IMMEDIATE")

            # 1. Cycle check
            if str(target_bot_id) in norm_chain:
                msg = f"⚠️ 检测到循环协同调用（{' -> '.join(norm_chain)} -> {target_bot_id}），已自动阻断以避免死锁。"
                admission = self._insert_refusal(
                    connection,
                    delegation_id=delegation_id,
                    root_run_id=clean_root,
                    parent_delegation_id=clean_parent,
                    issuer=clean_issuer,
                    tenant_id=clean_tenant,
                    owner_subject=clean_owner,
                    caller_bot_id=str(caller_bot_id),
                    target_bot_id=str(target_bot_id),
                    depth=depth,
                    full_chain=full_chain,
                    fingerprint=fingerprint,
                    task_preview=safe_preview,
                    outcome="cycle_detected",
                    reason=msg,
                    now=now,
                )
                connection.commit()
                return admission

            # 2. Depth check (depth == len(norm_chain), default max_depth=4 matches len(chain) >= 5)
            if depth > eff_limits.max_depth:
                msg = f"⚠️ 检测到协同调用深度超过安全限制（{' -> '.join(norm_chain)}），已自动阻断以避免级联递归。"
                admission = self._insert_refusal(
                    connection,
                    delegation_id=delegation_id,
                    root_run_id=clean_root,
                    parent_delegation_id=clean_parent,
                    issuer=clean_issuer,
                    tenant_id=clean_tenant,
                    owner_subject=clean_owner,
                    caller_bot_id=str(caller_bot_id),
                    target_bot_id=str(target_bot_id),
                    depth=depth,
                    full_chain=full_chain,
                    fingerprint=fingerprint,
                    task_preview=safe_preview,
                    outcome="depth_limit",
                    reason=msg,
                    now=now,
                )
                connection.commit()
                return admission

            # 3. Crash anti-replay & duplicate task guard within this root tree
            same_rows = connection.execute(
                """
                SELECT status FROM agent_delegations
                WHERE root_run_id = ? AND task_fingerprint = ?
                """,
                (clean_root, fingerprint),
            ).fetchall()
            same_statuses = [str(r["status"]) for r in same_rows]
            if not allow_replay and "interrupted" in same_statuses:
                msg = (
                    "⚠️ 检测到相同的协同子任务此前因进程崩溃或重启已中断（interrupted），"
                    "为防止重复执行副作用已阻止自动重放。"
                )
                admission = self._insert_refusal(
                    connection,
                    delegation_id=delegation_id,
                    root_run_id=clean_root,
                    parent_delegation_id=clean_parent,
                    issuer=clean_issuer,
                    tenant_id=clean_tenant,
                    owner_subject=clean_owner,
                    caller_bot_id=str(caller_bot_id),
                    target_bot_id=str(target_bot_id),
                    depth=depth,
                    full_chain=full_chain,
                    fingerprint=fingerprint,
                    task_preview=safe_preview,
                    outcome="crash_replay_blocked",
                    reason=msg,
                    now=now,
                )
                connection.commit()
                return admission

            if any(st in {"queued", "running"} for st in same_statuses):
                msg = f"⚠️ 相同协同子任务正在由智能体 '{target_bot_id}' 执行中，已拦截并发重复派发。"
                admission = self._insert_refusal(
                    connection,
                    delegation_id=delegation_id,
                    root_run_id=clean_root,
                    parent_delegation_id=clean_parent,
                    issuer=clean_issuer,
                    tenant_id=clean_tenant,
                    owner_subject=clean_owner,
                    caller_bot_id=str(caller_bot_id),
                    target_bot_id=str(target_bot_id),
                    depth=depth,
                    full_chain=full_chain,
                    fingerprint=fingerprint,
                    task_preview=safe_preview,
                    outcome="duplicate_blocked",
                    reason=msg,
                    now=now,
                )
                connection.commit()
                return admission

            completed_dups = sum(1 for st in same_statuses if st == "completed")
            if completed_dups >= eff_limits.max_duplicate_dispatches:
                msg = (
                    f"⚠️ 同一任务链内已对智能体 '{target_bot_id}' 重复派发相同子任务 "
                    f"{completed_dups} 次，已自动阻断冗余调用。"
                )
                admission = self._insert_refusal(
                    connection,
                    delegation_id=delegation_id,
                    root_run_id=clean_root,
                    parent_delegation_id=clean_parent,
                    issuer=clean_issuer,
                    tenant_id=clean_tenant,
                    owner_subject=clean_owner,
                    caller_bot_id=str(caller_bot_id),
                    target_bot_id=str(target_bot_id),
                    depth=depth,
                    full_chain=full_chain,
                    fingerprint=fingerprint,
                    task_preview=safe_preview,
                    outcome="duplicate_blocked",
                    reason=msg,
                    now=now,
                )
                connection.commit()
                return admission

            # 4. Tree node budget check (exclude previously refused attempts)
            agg_row = connection.execute(
                """
                SELECT
                    COUNT(*) AS node_count,
                    COALESCE(SUM(CASE WHEN status IN ('queued', 'running') THEN step_budget ELSE steps_used END), 0) AS used_steps
                FROM agent_delegations
                WHERE root_run_id = ? AND status != 'refused'
                """,
                (clean_root,),
            ).fetchone()
            node_count = int(agg_row["node_count"] if agg_row else 0)
            used_or_reserved_steps = int(agg_row["used_steps"] if agg_row else 0)

            if node_count >= eff_limits.max_tree_nodes:
                msg = (
                    f"⚠️ 本次协同任务树已达到节点上限（{node_count}/{eff_limits.max_tree_nodes}），"
                    "已停止继续派生子任务。"
                )
                admission = self._insert_refusal(
                    connection,
                    delegation_id=delegation_id,
                    root_run_id=clean_root,
                    parent_delegation_id=clean_parent,
                    issuer=clean_issuer,
                    tenant_id=clean_tenant,
                    owner_subject=clean_owner,
                    caller_bot_id=str(caller_bot_id),
                    target_bot_id=str(target_bot_id),
                    depth=depth,
                    full_chain=full_chain,
                    fingerprint=fingerprint,
                    task_preview=safe_preview,
                    outcome="tree_node_budget",
                    reason=msg,
                    now=now,
                )
                connection.commit()
                return admission

            # 5. Tree step budget check
            remaining_steps = eff_limits.max_tree_steps - used_or_reserved_steps
            if remaining_steps <= 0:
                msg = (
                    f"⚠️ 本次协同任务树步数预算已耗尽（已使用/预留 {used_or_reserved_steps}/{eff_limits.max_tree_steps}，"
                    "含执行中子任务的预留上限），已阻止继续派发子任务，请直接汇总当前已有结果。"
                )
                admission = self._insert_refusal(
                    connection,
                    delegation_id=delegation_id,
                    root_run_id=clean_root,
                    parent_delegation_id=clean_parent,
                    issuer=clean_issuer,
                    tenant_id=clean_tenant,
                    owner_subject=clean_owner,
                    caller_bot_id=str(caller_bot_id),
                    target_bot_id=str(target_bot_id),
                    depth=depth,
                    full_chain=full_chain,
                    fingerprint=fingerprint,
                    task_preview=safe_preview,
                    outcome="tree_step_budget",
                    reason=msg,
                    now=now,
                )
                connection.commit()
                return admission

            # 6. Admit running node
            allocated_steps = max(1, min(int(eff_limits.default_child_steps), int(remaining_steps)))
            connection.execute(
                """
                INSERT INTO agent_delegations (
                    delegation_id, root_run_id, parent_delegation_id,
                    issuer, tenant_id, owner_subject,
                    caller_bot_id, target_bot_id, depth, chain_json,
                    task_fingerprint, task_preview, status, outcome,
                    step_budget, steps_used, result_preview, error_message,
                    worker_id, created_at, started_at, finished_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'running', '', ?, 0, '', '', ?, ?, ?, NULL, ?)
                """,
                (
                    delegation_id,
                    clean_root,
                    clean_parent,
                    clean_issuer,
                    clean_tenant,
                    clean_owner,
                    str(caller_bot_id),
                    str(target_bot_id),
                    depth,
                    json.dumps(full_chain, ensure_ascii=False),
                    fingerprint,
                    safe_preview,
                    allocated_steps,
                    self.worker_id,
                    now,
                    now,
                    now,
                ),
            )
            connection.commit()
            return DelegationAdmission(
                admitted=True,
                delegation_id=delegation_id,
                root_run_id=clean_root,
                parent_delegation_id=clean_parent,
                depth=depth,
                allocated_steps=allocated_steps,
                outcome="running",
                message="",
            )
        except BaseException:
            with suppress(Exception):
                if getattr(connection, "in_transaction", False):
                    connection.rollback()
            raise
        finally:
            connection.close()

    def settle_delegation(
        self,
        delegation_id: str,
        *,
        status: str,
        outcome: str = "",
        steps_used: int = 0,
        result_preview: str = "",
        error_message: str = "",
    ) -> dict[str, Any] | None:
        """Transition an active delegation node into a terminal state idempotently."""
        clean_status = str(status or "").strip()
        if clean_status not in TERMINAL_STATUSES:
            raise ValueError(f"非法委派终态: {status}")

        now = time.time()
        safe_result = redact_secrets(str(result_preview or "").strip())[:MAX_RESULT_PREVIEW_CHARS]
        safe_error = redact_secrets(str(error_message or "").strip())[:MAX_ERROR_CHARS]
        clean_steps = max(0, int(steps_used or 0))

        connection = _ensure_delegation_schema(self.path)
        try:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                UPDATE agent_delegations
                SET status = ?,
                    outcome = ?,
                    steps_used = ?,
                    result_preview = ?,
                    error_message = ?,
                    finished_at = ?,
                    updated_at = ?
                WHERE delegation_id = ?
                  AND status IN ('queued', 'running')
                """,
                (
                    clean_status,
                    str(outcome or clean_status),
                    clean_steps,
                    safe_result,
                    safe_error,
                    now,
                    now,
                    str(delegation_id),
                ),
            )
            row = connection.execute(
                "SELECT * FROM agent_delegations WHERE delegation_id = ?",
                (str(delegation_id),),
            ).fetchone()
            connection.commit()
            return _row_to_delegation(row) if row is not None else None
        except BaseException:
            with suppress(Exception):
                if getattr(connection, "in_transaction", False):
                    connection.rollback()
            raise
        finally:
            connection.close()

    def get(self, delegation_id: str) -> dict[str, Any] | None:
        connection = _ensure_delegation_schema(self.path)
        try:
            row = connection.execute(
                "SELECT * FROM agent_delegations WHERE delegation_id = ?",
                (str(delegation_id),),
            ).fetchone()
            return _row_to_delegation(row) if row is not None else None
        finally:
            connection.close()

    def get_tree(
        self,
        root_run_id: str,
        *,
        issuer: str | None = None,
        tenant_id: str | None = None,
        owner_subject: str | None = None,
    ) -> dict[str, Any] | None:
        """Return all delegation nodes and aggregated summary for a root_run_id."""
        clauses = ["root_run_id = ?"]
        params: list[Any] = [str(root_run_id)]
        if issuer is not None:
            clauses.append("issuer = ?")
            params.append(str(issuer))
        if tenant_id is not None:
            clauses.append("tenant_id = ?")
            params.append(str(tenant_id))
        if owner_subject is not None:
            clauses.append("owner_subject = ?")
            params.append(str(owner_subject))

        connection = _ensure_delegation_schema(self.path)
        try:
            rows = connection.execute(
                f"""
                SELECT * FROM agent_delegations
                WHERE {' AND '.join(clauses)}
                ORDER BY created_at ASC, depth ASC
                """,
                tuple(params),
            ).fetchall()
            if not rows:
                return None
            nodes = [_row_to_delegation(r) for r in rows]
            return _summarize_tree(str(root_run_id), nodes)
        finally:
            connection.close()

    def list_delegations(
        self,
        *,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str | None = None,
        root_run_id: str | None = None,
        bot_id: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        clamped = max(1, min(200, int(limit or 50)))
        clauses = ["issuer = ?", "tenant_id = ?"]
        params: list[Any] = [str(issuer or ""), str(tenant_id or "")]
        if owner_subject is not None:
            clauses.append("owner_subject = ?")
            params.append(str(owner_subject))
        if root_run_id:
            clauses.append("root_run_id = ?")
            params.append(str(root_run_id))
        if bot_id:
            clauses.append("(caller_bot_id = ? OR target_bot_id = ?)")
            params.extend([str(bot_id), str(bot_id)])
        params.append(clamped)

        connection = _ensure_delegation_schema(self.path)
        try:
            rows = connection.execute(
                f"""
                SELECT * FROM agent_delegations
                WHERE {' AND '.join(clauses)}
                ORDER BY created_at DESC
                LIMIT ?
                """,
                tuple(params),
            ).fetchall()
            return [_row_to_delegation(r) for r in rows]
        finally:
            connection.close()

    def list_recent_trees(
        self,
        *,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        """Return recent delegation trees grouped by root_run_id within tenant scope."""
        clamped = max(1, min(50, int(limit or 20)))
        recent_nodes = self.list_delegations(
            issuer=issuer,
            tenant_id=tenant_id,
            owner_subject=owner_subject,
            limit=max(50, clamped * 10),
        )
        ordered_roots: list[str] = []
        grouped: dict[str, list[dict[str, Any]]] = {}
        for node in recent_nodes:
            rid = node["root_run_id"]
            if rid not in grouped:
                grouped[rid] = []
                ordered_roots.append(rid)
            grouped[rid].append(node)

        trees: list[dict[str, Any]] = []
        for rid in ordered_roots[:clamped]:
            nodes_asc = sorted(grouped[rid], key=lambda item: (item["created_at"], item["depth"]))
            trees.append(_summarize_tree(rid, nodes_asc))
        return trees

    def reconcile_orphaned_on_startup(
        self,
        *,
        current_worker_id: str | None = None,
        stale_seconds: float | None = None,
    ) -> int:
        """Mark leftover non-terminal delegations interrupted (deepest-first, anti-replay)."""
        now = time.time()
        clauses = ["status IN ('queued', 'running')"]
        params: list[Any] = []
        if current_worker_id:
            clauses.append("worker_id != ?")
            params.append(str(current_worker_id))
        if stale_seconds is not None:
            clauses.append("updated_at < ?")
            params.append(now - max(1.0, float(stale_seconds)))

        connection = _ensure_delegation_schema(self.path)
        updated = 0
        try:
            connection.execute("BEGIN IMMEDIATE")
            rows = connection.execute(
                f"""
                SELECT delegation_id FROM agent_delegations
                WHERE {' AND '.join(clauses)}
                ORDER BY depth DESC, created_at ASC
                """,
                tuple(params),
            ).fetchall()
            reason = "进程重启或执行节点失联，委派子任务已标记中断且不再自动重放"
            for row in rows:
                cur = connection.execute(
                    """
                    UPDATE agent_delegations
                    SET status = 'interrupted',
                        outcome = 'crash_interrupted',
                        error_message = ?,
                        finished_at = ?,
                        updated_at = ?
                    WHERE delegation_id = ?
                      AND status IN ('queued', 'running')
                    """,
                    (reason, now, now, row["delegation_id"]),
                )
                if getattr(cur, "rowcount", 0) > 0:
                    updated += 1
            connection.commit()
            return updated
        except BaseException:
            with suppress(Exception):
                if getattr(connection, "in_transaction", False):
                    connection.rollback()
            raise
        finally:
            connection.close()

    def prune_old_delegations(self, *, ttl_seconds: float = 30 * 86400) -> int:
        """Delete terminal delegation records older than ttl_seconds."""
        cutoff = time.time() - max(60.0, float(ttl_seconds))
        connection = _ensure_delegation_schema(self.path)
        try:
            connection.execute("BEGIN IMMEDIATE")
            cur = connection.execute(
                """
                DELETE FROM agent_delegations
                WHERE status IN ('completed', 'failed', 'cancelled', 'interrupted', 'refused')
                  AND updated_at < ?
                """,
                (cutoff,),
            )
            deleted = int(getattr(cur, "rowcount", 0) or 0)
            connection.commit()
            return deleted
        except BaseException:
            with suppress(Exception):
                if getattr(connection, "in_transaction", False):
                    connection.rollback()
            raise
        finally:
            connection.close()


__all__ = [
    "DEFAULT_MAX_DELEGATION_DEPTH",
    "DEFAULT_MAX_DUPLICATE_DISPATCHES",
    "DEFAULT_MAX_TREE_NODES",
    "DEFAULT_MAX_TREE_STEPS",
    "DelegationAdmission",
    "DelegationLimits",
    "DelegationStore",
    "TERMINAL_STATUSES",
    "compute_task_fingerprint",
    "load_delegation_limits",
    "reset_delegation_schema_cache",
]
