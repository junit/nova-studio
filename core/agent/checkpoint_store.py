"""Side-effect-safe step checkpoint store and resume failure classifier.

Combines WeKnora's recovery rule (only auto-resume from safe wait/completed
boundaries, never blindly replay in-flight mutations) with Hermes' failure
reason routing and CAS-guarded claiming.
"""

from __future__ import annotations

import copy
import json
import os
import re
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from core.db_backend import commit_if_needed, is_postgres_url, rollback_if_needed
from core.db_pubsub import CHANNEL_RUN_COMMANDS, publish_notification
from core.persistence import database_path, open_database

from .loop_hooks import AgentLoopHook, LoopHookContext
from .secret_redaction import redact_structured
from .tool_plan import normalize_plan_todos

MAX_AUTO_RESUME_ATTEMPTS = 2
_DEFAULT_REPAIR_OLDER_TOOL_CHARS = 600

SAFE_BOUNDARY_KINDS = frozenset(
    {
        "step_completed",
        "waiting_approval",
        "waiting_oauth",
        "waiting_human_help",
        "waiting_secure_form",
        "waiting_delegation",
    }
)
UNSAFE_BOUNDARY_KIND = "in_flight_mutation"

CHECKPOINT_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS agent_step_checkpoints (
    checkpoint_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    bot_id TEXT NOT NULL,
    issuer TEXT NOT NULL DEFAULT '',
    tenant_id TEXT NOT NULL DEFAULT '',
    owner_subject TEXT NOT NULL DEFAULT 'local',
    step_number INTEGER NOT NULL DEFAULT 0,
    boundary_kind TEXT NOT NULL,
    side_effect_safe INTEGER NOT NULL DEFAULT 0,
    version INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL DEFAULT 'active',
    resume_action TEXT NOT NULL DEFAULT 'HANDOFF',
    retry_after DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    hitl_key TEXT NOT NULL DEFAULT '',
    state_json TEXT NOT NULL DEFAULT '{}',
    created_at DOUBLE PRECISION NOT NULL,
    updated_at DOUBLE PRECISION NOT NULL
);
"""

CHECKPOINT_INDEX_SQL = """
CREATE INDEX IF NOT EXISTS idx_agent_step_checkpoints_run
    ON agent_step_checkpoints(run_id, version DESC);

CREATE INDEX IF NOT EXISTS idx_agent_step_checkpoints_scope
    ON agent_step_checkpoints(issuer, tenant_id, owner_subject, status, updated_at DESC);

CREATE INDEX IF NOT EXISTS idx_agent_step_checkpoints_hitl
    ON agent_step_checkpoints(hitl_key, status);
"""

_CKPT_MIGRATION_COLUMNS: tuple[tuple[str, str], ...] = (
    ("hitl_key", "TEXT NOT NULL DEFAULT ''"),
)

_schema_lock = threading.RLock()
_INITIALIZED_SCHEMAS: set[tuple[str, int, int]] = set()

_RATE_LIMIT_RE = re.compile(r"\b(?:429|529|rate[_ -]?limit|too many requests|overloaded)\b", re.IGNORECASE)
_AUTH_CONFIG_RE = re.compile(
    r"\b(?:401|403|unauthorized|forbidden|invalid[_ -]?api[_ -]?key|missing[_ -]?api[_ -]?key|authentication|credential)\b",
    re.IGNORECASE,
)
_CONTEXT_REPAIR_RE = re.compile(
    r"context[_ -]?length|maximum context|too many tokens|malformed.*message|orphan.*tool|invalid.*messages",
    re.IGNORECASE,
)
_RESTART_RE = re.compile(
    r"connection reset|broken pipe|worker restart|process restart|sigterm|server disconnected|read timeout",
    re.IGNORECASE,
)
_BREAKER_RE = re.compile(
    r"repeated_action|circuit[_ -]?breaker|approval_denial|uncertain",
    re.IGNORECASE,
)


class UncertainExecutionError(RuntimeError):
    """Raised when resuming would risk replaying an uncertain or mutating step."""


class ResumeAction:
    AUTO_AT = "AUTO_AT"
    AUTO_ON_BOOT = "AUTO_ON_BOOT"
    ON_FIX = "ON_FIX"
    REPAIR_THEN_CONTINUE = "REPAIR_THEN_CONTINUE"
    HANDOFF = "HANDOFF"
    WAIT_APPROVAL = "WAIT_APPROVAL"
    WAIT_OAUTH = "WAIT_OAUTH"
    WAIT_INPUT = "WAIT_INPUT"


@dataclass(frozen=True)
class ResumeDecision:
    action: str
    safe_to_auto_resume: bool
    retry_after_seconds: float
    reason: str


def classify_resume_action(
    error: BaseException | str | None,
    *,
    boundary_kind: str,
    retry_after_seconds: float = 0.0,
) -> ResumeDecision:
    """Classify a failure into a safe resume route."""
    if boundary_kind == UNSAFE_BOUNDARY_KIND or boundary_kind not in SAFE_BOUNDARY_KINDS:
        return ResumeDecision(
            action=ResumeAction.HANDOFF,
            safe_to_auto_resume=False,
            retry_after_seconds=0.0,
            reason="上次中断发生在可能产生副作用的工具执行中，已拒绝自动重放，等待人工确认。",
        )

    text = str(error or "").strip()
    if not text:
        return ResumeDecision(
            action=ResumeAction.AUTO_ON_BOOT,
            safe_to_auto_resume=True,
            retry_after_seconds=0.0,
            reason="停在安全边界，可在重启后自动续跑。",
        )

    from .error_classifier import FailoverReason, classify_error

    classified = classify_error(error, retry_after_seconds=retry_after_seconds)
    if classified.reason == FailoverReason.CIRCUIT_BREAKER:
        return ResumeDecision(
            action=ResumeAction.HANDOFF,
            safe_to_auto_resume=False,
            retry_after_seconds=0.0,
            reason=classified.summary,
        )
    if classified.reason in {FailoverReason.RATE_LIMIT, FailoverReason.OVERLOADED}:
        return ResumeDecision(
            action=ResumeAction.AUTO_AT,
            safe_to_auto_resume=True,
            retry_after_seconds=classified.retry_after_seconds,
            reason=classified.summary,
        )
    if classified.reason in {
        FailoverReason.AUTH_INVALID,
        FailoverReason.PERMISSION_DENIED,
        FailoverReason.BILLING_QUOTA,
        FailoverReason.MODEL_NOT_FOUND,
    }:
        return ResumeDecision(
            action=ResumeAction.ON_FIX,
            safe_to_auto_resume=False,
            retry_after_seconds=0.0,
            reason=classified.summary,
        )
    if classified.reason in {FailoverReason.CONTEXT_OVERFLOW, FailoverReason.MALFORMED_MESSAGES}:
        return ResumeDecision(
            action=ResumeAction.REPAIR_THEN_CONTINUE,
            safe_to_auto_resume=True,
            retry_after_seconds=0.0,
            reason=classified.summary,
        )
    if classified.reason in {FailoverReason.TIMEOUT, FailoverReason.NETWORK_TRANSIENT}:
        return ResumeDecision(
            action=ResumeAction.AUTO_ON_BOOT,
            safe_to_auto_resume=True,
            retry_after_seconds=0.0,
            reason=classified.summary,
        )
    return ResumeDecision(
        action=ResumeAction.HANDOFF,
        safe_to_auto_resume=False,
        retry_after_seconds=0.0,
        reason="未知异常，为避免重复副作用已转为人工接手。",
    )


def reset_checkpoint_schema_cache() -> None:
    with _schema_lock:
        _INITIALIZED_SCHEMAS.clear()


def _migrate_checkpoint_columns(conn: Any, db_path: str) -> None:
    if is_postgres_url(db_path):
        for col, ddl in _CKPT_MIGRATION_COLUMNS:
            conn.execute(
                f"ALTER TABLE agent_step_checkpoints ADD COLUMN IF NOT EXISTS {col} {ddl}"
            )
        return
    existing_cols = {
        str(row["name"]).lower()
        for row in conn.execute("PRAGMA table_info(agent_step_checkpoints)").fetchall()
    }
    for col, ddl in _CKPT_MIGRATION_COLUMNS:
        if col.lower() not in existing_cols:
            conn.execute(f"ALTER TABLE agent_step_checkpoints ADD COLUMN {col} {ddl}")


def _ensure_checkpoint_schema(db_path: str) -> Any:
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
                connection.executescript(CHECKPOINT_SCHEMA_SQL)
                _migrate_checkpoint_columns(connection, db_path)
                connection.executescript(CHECKPOINT_INDEX_SQL)
                commit_if_needed(connection)
                _INITIALIZED_SCHEMAS.add(stamp)
        return connection
    except BaseException:
        connection.close()
        raise


def _decode_row(row: Any) -> dict[str, Any]:
    raw_state = str(row["state_json"] or "{}")
    try:
        state = json.loads(raw_state)
    except ValueError:
        state = {}
    if not isinstance(state, dict):
        state = {}
    return {
        "checkpoint_id": str(row["checkpoint_id"]),
        "run_id": str(row["run_id"]),
        "bot_id": str(row["bot_id"]),
        "issuer": str(row["issuer"] or ""),
        "tenant_id": str(row["tenant_id"] or ""),
        "owner_subject": str(row["owner_subject"] or "local"),
        "step_number": int(row["step_number"] or 0),
        "boundary_kind": str(row["boundary_kind"] or ""),
        "side_effect_safe": bool(int(row["side_effect_safe"] or 0)),
        "version": int(row["version"] or 1),
        "status": str(row["status"] or "active"),
        "resume_action": str(row["resume_action"] or ResumeAction.HANDOFF),
        "retry_after": float(row["retry_after"] or 0.0),
        "hitl_key": str(row["hitl_key"] or "") if "hitl_key" in (row.keys() if hasattr(row, "keys") else ()) else "",
        "state": state,
        "created_at": float(row["created_at"] or 0.0),
        "updated_at": float(row["updated_at"] or 0.0),
    }


class StepCheckpointStore:
    """Durable CAS-guarded step checkpoint store for SQLite and PostgreSQL."""

    def __init__(self, db_path: str | None = None) -> None:
        self.db_path = database_path(db_path)

    def save_checkpoint(
        self,
        *,
        run_id: str,
        bot_id: str,
        step_number: int,
        boundary_kind: str,
        state: Mapping[str, Any] | None = None,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "local",
        resume_action: str | None = None,
        retry_after: float = 0.0,
        hitl_key: str = "",
    ) -> dict[str, Any]:
        now = time.time()
        norm_boundary = str(boundary_kind or "").strip() or UNSAFE_BOUNDARY_KIND
        safe = norm_boundary in SAFE_BOUNDARY_KINDS
        effective_action = (
            ResumeAction.HANDOFF
            if not safe
            else (str(resume_action or "").strip() or ResumeAction.AUTO_ON_BOOT)
        )
        checkpoint_id = f"ckpt_{uuid.uuid4().hex[:16]}"
        sanitized_state = redact_structured(dict(state or {}))
        eff_hitl_key = str(hitl_key or "").strip()
        if not eff_hitl_key:
            pending_hitl = sanitized_state.get("pending_hitl")
            if isinstance(pending_hitl, Mapping):
                eff_hitl_key = str(pending_hitl.get("approval_id") or "").strip()
        state_json = json.dumps(sanitized_state, ensure_ascii=False, default=str)

        conn = _ensure_checkpoint_schema(self.db_path)
        try:
            row = conn.execute(
                "SELECT COALESCE(MAX(version), 0) AS max_ver FROM agent_step_checkpoints WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            next_version = int(row["max_ver"] or 0) + 1 if row else 1
            conn.execute(
                "UPDATE agent_step_checkpoints SET status = 'superseded', updated_at = ? "
                "WHERE run_id = ? AND status = 'active'",
                (now, run_id),
            )
            conn.execute(
                """
                INSERT INTO agent_step_checkpoints (
                    checkpoint_id, run_id, bot_id, issuer, tenant_id, owner_subject,
                    step_number, boundary_kind, side_effect_safe, version, status,
                    resume_action, retry_after, hitl_key, state_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?, ?, ?, ?, ?)
                """,
                (
                    checkpoint_id,
                    run_id,
                    bot_id,
                    str(issuer or ""),
                    str(tenant_id or ""),
                    str(owner_subject or "local"),
                    int(step_number or 0),
                    norm_boundary,
                    1 if safe else 0,
                    next_version,
                    effective_action,
                    max(0.0, float(retry_after or 0.0)),
                    eff_hitl_key,
                    state_json,
                    now,
                    now,
                ),
            )
            commit_if_needed(conn)
            saved = conn.execute(
                "SELECT * FROM agent_step_checkpoints WHERE checkpoint_id = ?",
                (checkpoint_id,),
            ).fetchone()
            return _decode_row(saved)
        except BaseException:
            rollback_if_needed(conn)
            raise
        finally:
            conn.close()

    def get_latest(
        self,
        run_id: str,
        *,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str | None = None,
    ) -> dict[str, Any] | None:
        conn = _ensure_checkpoint_schema(self.db_path)
        try:
            clauses = ["run_id = ?", "issuer = ?", "tenant_id = ?"]
            params: list[Any] = [run_id, str(issuer or ""), str(tenant_id or "")]
            if owner_subject is not None:
                clauses.append("owner_subject = ?")
                params.append(str(owner_subject or "local"))
            row = conn.execute(
                f"SELECT * FROM agent_step_checkpoints WHERE {' AND '.join(clauses)} "
                "ORDER BY version DESC LIMIT 1",
                tuple(params),
            ).fetchone()
            return _decode_row(row) if row is not None else None
        finally:
            conn.close()

    def get_latest_for_bot(
        self,
        bot_id: str,
        *,
        run_id: str | None = None,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str | None = None,
        active_only: bool = True,
        safe_only: bool = False,
    ) -> dict[str, Any] | None:
        conn = _ensure_checkpoint_schema(self.db_path)
        try:
            clauses = ["bot_id = ?", "issuer = ?", "tenant_id = ?"]
            params: list[Any] = [str(bot_id or ""), str(issuer or ""), str(tenant_id or "")]
            if run_id:
                clauses.append("run_id = ?")
                params.append(str(run_id))
            if owner_subject is not None:
                clauses.append("owner_subject = ?")
                params.append(str(owner_subject or "local"))
            if active_only:
                clauses.append("status = 'active'")
            if safe_only:
                clauses.append("side_effect_safe = 1")
                clauses.append("resume_action != ?")
                params.append(ResumeAction.HANDOFF)
            row = conn.execute(
                f"SELECT * FROM agent_step_checkpoints WHERE {' AND '.join(clauses)} "
                "ORDER BY updated_at DESC, version DESC LIMIT 1",
                tuple(params),
            ).fetchone()
            return _decode_row(row) if row is not None else None
        finally:
            conn.close()

    def list_resumable_checkpoints(
        self,
        *,
        bot_id: str | None = None,
        issuer: str | None = None,
        tenant_id: str | None = None,
        owner_subject: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        conn = _ensure_checkpoint_schema(self.db_path)
        try:
            clauses = [
                "status = 'active'",
                "side_effect_safe = 1",
                "resume_action != ?",
            ]
            params: list[Any] = [ResumeAction.HANDOFF]
            if bot_id:
                clauses.append("bot_id = ?")
                params.append(str(bot_id))
            if issuer is not None:
                clauses.append("issuer = ?")
                params.append(str(issuer or ""))
            if tenant_id is not None:
                clauses.append("tenant_id = ?")
                params.append(str(tenant_id or ""))
            if owner_subject is not None:
                clauses.append("owner_subject = ?")
                params.append(str(owner_subject or "local"))
            params.append(max(1, min(int(limit or 50), 200)))
            rows = conn.execute(
                f"SELECT * FROM agent_step_checkpoints WHERE {' AND '.join(clauses)} "
                "ORDER BY updated_at DESC LIMIT ?",
                tuple(params),
            ).fetchall()
            return [_decode_row(row) for row in rows]
        finally:
            conn.close()

    def mark_run_completed(self, run_id: str) -> int:
        now = time.time()
        conn = _ensure_checkpoint_schema(self.db_path)
        try:
            cursor = conn.execute(
                "UPDATE agent_step_checkpoints SET status = 'completed', updated_at = ? "
                "WHERE run_id = ? AND status = 'active'",
                (now, str(run_id or "")),
            )
            commit_if_needed(conn)
            return int(getattr(cursor, "rowcount", 0) or 0)
        except BaseException:
            rollback_if_needed(conn)
            raise
        finally:
            conn.close()

    def get_by_id(self, checkpoint_id: str) -> dict[str, Any] | None:
        conn = _ensure_checkpoint_schema(self.db_path)
        try:
            row = conn.execute(
                "SELECT * FROM agent_step_checkpoints WHERE checkpoint_id = ? LIMIT 1",
                (str(checkpoint_id or ""),),
            ).fetchone()
            return _decode_row(row) if row is not None else None
        finally:
            conn.close()

    def annotate_failure_route(
        self,
        run_id: str,
        *,
        resume_action: str,
        retry_after: float = 0.0,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str | None = None,
    ) -> dict[str, Any] | None:
        """Annotate the latest active SAFE checkpoint for ``run_id`` with a failure route.

        Never promotes an unsafe ``in_flight_mutation`` checkpoint.
        """
        now = time.time()
        safe_retry = max(0.0, float(retry_after or 0.0))
        conn = _ensure_checkpoint_schema(self.db_path)
        try:
            clauses = ["run_id = ?", "issuer = ?", "tenant_id = ?"]
            params: list[Any] = [str(run_id or ""), str(issuer or ""), str(tenant_id or "")]
            if owner_subject is not None:
                clauses.append("owner_subject = ?")
                params.append(str(owner_subject or "local"))
            row = conn.execute(
                f"SELECT * FROM agent_step_checkpoints WHERE {' AND '.join(clauses)} "
                "ORDER BY version DESC LIMIT 1",
                tuple(params),
            ).fetchone()
            if row is None:
                return None
            decoded = _decode_row(row)
            if decoded["status"] != "active" or not decoded["side_effect_safe"]:
                return None
            conn.execute(
                """
                UPDATE agent_step_checkpoints
                SET resume_action = ?, retry_after = ?, updated_at = ?
                WHERE checkpoint_id = ? AND status = 'active' AND side_effect_safe = 1
                """,
                (str(resume_action or ResumeAction.HANDOFF), safe_retry, now, decoded["checkpoint_id"]),
            )
            commit_if_needed(conn)
            updated = conn.execute(
                "SELECT * FROM agent_step_checkpoints WHERE checkpoint_id = ?",
                (decoded["checkpoint_id"],),
            ).fetchone()
            return _decode_row(updated) if updated is not None else None
        except BaseException:
            rollback_if_needed(conn)
            raise
        finally:
            conn.close()

    def list_due_auto_at_checkpoints(
        self,
        *,
        now: float | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        now_ts = float(now if now is not None else time.time())
        conn = _ensure_checkpoint_schema(self.db_path)
        try:
            rows = conn.execute(
                """
                SELECT * FROM agent_step_checkpoints
                WHERE status = 'active'
                  AND side_effect_safe = 1
                  AND resume_action = ?
                  AND (updated_at + retry_after) <= ?
                ORDER BY (updated_at + retry_after) ASC
                LIMIT ?
                """,
                (ResumeAction.AUTO_AT, now_ts, max(1, min(int(limit or 20), 100))),
            ).fetchall()
            return [_decode_row(row) for row in rows]
        finally:
            conn.close()

    def list_due_auto_resume_checkpoints(
        self,
        *,
        now: float | None = None,
        include_boot: bool = False,
        boot_max_age_seconds: float = 3600.0,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        """List active safe checkpoints eligible for automatic recovery."""
        now_ts = float(now if now is not None else time.time())
        capped_limit = max(1, min(int(limit or 20), 100))
        conn = _ensure_checkpoint_schema(self.db_path)
        try:
            if include_boot:
                min_boot_updated = now_ts - max(60.0, float(boot_max_age_seconds))
                rows = conn.execute(
                    """
                    SELECT * FROM agent_step_checkpoints
                    WHERE status = 'active'
                      AND side_effect_safe = 1
                      AND (
                        (resume_action IN (?, ?) AND (updated_at + retry_after) <= ?)
                        OR (resume_action = ? AND updated_at >= ?)
                      )
                    ORDER BY updated_at ASC
                    LIMIT ?
                    """,
                    (
                        ResumeAction.AUTO_AT,
                        ResumeAction.REPAIR_THEN_CONTINUE,
                        now_ts,
                        ResumeAction.AUTO_ON_BOOT,
                        min_boot_updated,
                        capped_limit,
                    ),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM agent_step_checkpoints
                    WHERE status = 'active'
                      AND side_effect_safe = 1
                      AND resume_action IN (?, ?)
                      AND (updated_at + retry_after) <= ?
                    ORDER BY updated_at ASC
                    LIMIT ?
                    """,
                    (
                        ResumeAction.AUTO_AT,
                        ResumeAction.REPAIR_THEN_CONTINUE,
                        now_ts,
                        capped_limit,
                    ),
                ).fetchall()
            return [_decode_row(row) for row in rows]
        finally:
            conn.close()

    def claim_for_resume(
        self,
        checkpoint_id: str,
        expected_version: int,
    ) -> dict[str, Any] | None:
        """Atomically claim a safe active checkpoint for resume using CAS."""
        now = time.time()
        conn = _ensure_checkpoint_schema(self.db_path)
        try:
            row = conn.execute(
                "SELECT * FROM agent_step_checkpoints WHERE checkpoint_id = ?",
                (checkpoint_id,),
            ).fetchone()
            if row is None:
                return None
            decoded = _decode_row(row)
            if not decoded["side_effect_safe"] or decoded["resume_action"] in {
                ResumeAction.HANDOFF,
                ResumeAction.WAIT_APPROVAL,
                ResumeAction.WAIT_OAUTH,
            }:
                raise UncertainExecutionError(
                    f"检查点 {checkpoint_id} 处于非可自动恢复边界 ({decoded['boundary_kind']} / {decoded['resume_action']})，拒绝自动重放。"
                )
            cursor = conn.execute(
                """
                UPDATE agent_step_checkpoints
                SET status = 'resumed', version = version + 1, updated_at = ?
                WHERE checkpoint_id = ? AND version = ? AND status = 'active'
                  AND side_effect_safe = 1
                """,
                (now, checkpoint_id, int(expected_version)),
            )
            if int(getattr(cursor, "rowcount", 0) or 0) == 0:
                rollback_if_needed(conn)
                return None
            commit_if_needed(conn)
            updated = conn.execute(
                "SELECT * FROM agent_step_checkpoints WHERE checkpoint_id = ?",
                (checkpoint_id,),
            ).fetchone()
            return _decode_row(updated) if updated is not None else None
        except BaseException:
            rollback_if_needed(conn)
            raise
        finally:
            conn.close()

    def get_active_by_hitl_key(
        self,
        hitl_key: str,
        *,
        bot_id: str | None = None,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str | None = None,
    ) -> dict[str, Any] | None:
        key = str(hitl_key or "").strip()
        if not key:
            return None
        conn = _ensure_checkpoint_schema(self.db_path)
        try:
            clauses = ["hitl_key = ?", "status = 'active'", "issuer = ?", "tenant_id = ?"]
            params: list[Any] = [key, str(issuer or ""), str(tenant_id or "")]
            if bot_id:
                clauses.append("bot_id = ?")
                params.append(str(bot_id))
            if owner_subject is not None:
                clauses.append("owner_subject = ?")
                params.append(str(owner_subject or "local"))
            row = conn.execute(
                f"SELECT * FROM agent_step_checkpoints WHERE {' AND '.join(clauses)} "
                "ORDER BY version DESC LIMIT 1",
                tuple(params),
            ).fetchone()
            return _decode_row(row) if row is not None else None
        finally:
            conn.close()

    def list_active_hitl_for_bot(
        self,
        bot_id: str,
        *,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str | None = None,
        include_resolved: bool = False,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        conn = _ensure_checkpoint_schema(self.db_path)
        try:
            clauses = [
                "bot_id = ?",
                "issuer = ?",
                "tenant_id = ?",
                "boundary_kind IN ('waiting_approval', 'waiting_oauth')",
            ]
            params: list[Any] = [str(bot_id), str(issuer or ""), str(tenant_id or "")]
            if owner_subject is not None:
                clauses.append("owner_subject = ?")
                params.append(str(owner_subject or "local"))
            if not include_resolved:
                clauses.append("status = 'active'")
            params.append(max(1, min(int(limit or 50), 200)))
            rows = conn.execute(
                f"SELECT * FROM agent_step_checkpoints WHERE {' AND '.join(clauses)} "
                "ORDER BY updated_at DESC LIMIT ?",
                tuple(params),
            ).fetchall()
            return [_decode_row(row) for row in rows]
        finally:
            conn.close()

    def resolve_hitl_atomic(
        self,
        hitl_key: str,
        *,
        bot_id: str | None = None,
        decision: str,
        modified_args: Mapping[str, Any] | None = None,
        feedback: str = "",
        cancel_run: bool = False,
        decided_by: str = "",
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str | None = None,
    ) -> tuple[str, dict[str, Any] | None]:
        key = str(hitl_key or "").strip()
        norm_decision = str(decision or "").strip().lower()
        if norm_decision not in {"approve", "always", "reject"}:
            raise ValueError(f"Unsupported HITL decision: {decision!r}")
        if not key:
            return "not_found", None

        now = time.time()
        conn = _ensure_checkpoint_schema(self.db_path)
        updated_record: dict[str, Any] | None = None
        outcome = "not_found"
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM agent_step_checkpoints WHERE hitl_key = ? ORDER BY version DESC LIMIT 1",
                (key,),
            ).fetchone()
            if row is None:
                rollback_if_needed(conn)
                return "not_found", None
            decoded = _decode_row(row)
            if bot_id and decoded["bot_id"] != str(bot_id):
                rollback_if_needed(conn)
                return "not_found", None
            if (
                decoded["issuer"] != str(issuer or "")
                or decoded["tenant_id"] != str(tenant_id or "")
                or (owner_subject is not None and decoded["owner_subject"] != str(owner_subject or "local"))
            ):
                rollback_if_needed(conn)
                return "forbidden", None
            if decoded["status"] != "active":
                rollback_if_needed(conn)
                return "already_decided", decoded

            state = copy.deepcopy(decoded["state"])
            pending = dict(state.get("pending_hitl") or {}) if isinstance(state.get("pending_hitl"), Mapping) else {}
            req = dict(pending.get("request") or {}) if isinstance(pending.get("request"), Mapping) else {}
            raw_exp = pending.get("expires_at") or req.get("expires_at") or 0.0
            try:
                expires_at = float(raw_exp or 0.0)
            except (TypeError, ValueError):
                expires_at = 0.0
            if expires_at > 0 and now > expires_at:
                conn.execute(
                    "UPDATE agent_step_checkpoints SET status = 'expired', version = version + 1, updated_at = ? "
                    "WHERE checkpoint_id = ? AND version = ? AND status = 'active'",
                    (now, decoded["checkpoint_id"], int(decoded["version"])),
                )
                commit_if_needed(conn)
                return "expired", decoded

            pending["resolution"] = {
                "decision": norm_decision,
                "modified_args": (
                    dict(modified_args)
                    if isinstance(modified_args, Mapping)
                    else None
                ),
                "feedback": str(feedback or "")[:2000],
                "decided_by": str(decided_by or owner_subject or ""),
                "decided_at": now,
            }
            state["pending_hitl"] = pending
            next_status = "cancelled" if (norm_decision == "reject" and cancel_run) else "resumed"
            outcome = "cancelled" if next_status == "cancelled" else "decided"
            cur = conn.execute(
                """
                UPDATE agent_step_checkpoints
                SET status = ?, state_json = ?, version = version + 1, updated_at = ?
                WHERE checkpoint_id = ? AND version = ? AND status = 'active'
                """,
                (
                    next_status,
                    json.dumps(redact_structured(state), ensure_ascii=False, default=str),
                    now,
                    decoded["checkpoint_id"],
                    int(decoded["version"]),
                ),
            )
            if int(getattr(cur, "rowcount", 0) or 0) == 0:
                rollback_if_needed(conn)
                return "already_decided", decoded
            commit_if_needed(conn)
            refreshed = conn.execute(
                "SELECT * FROM agent_step_checkpoints WHERE checkpoint_id = ?",
                (decoded["checkpoint_id"],),
            ).fetchone()
            updated_record = _decode_row(refreshed) if refreshed is not None else None
        except BaseException:
            rollback_if_needed(conn)
            raise
        finally:
            conn.close()

        if updated_record is not None:
            publish_notification(
                self.db_path,
                CHANNEL_RUN_COMMANDS,
                {
                    "run_id": updated_record["run_id"],
                    "cmd": "hitl_resolved",
                    "hitl_key": key,
                    "decision": norm_decision,
                },
            )
        return outcome, updated_record

    def claim_waiting_oauth_checkpoints(
        self,
        connection_id: str,
        *,
        issuer: str | None = None,
        tenant_id: str | None = None,
        owner_subject: str | None = None,
    ) -> list[dict[str, Any]]:
        conn_id = str(connection_id or "").strip()
        if not conn_id:
            return []
        now = time.time()
        conn = _ensure_checkpoint_schema(self.db_path)
        woken: list[dict[str, Any]] = []
        try:
            conn.execute("BEGIN IMMEDIATE")
            clauses = ["status = 'active'", "boundary_kind = 'waiting_oauth'"]
            params: list[Any] = []
            if issuer is not None:
                clauses.append("issuer = ?")
                params.append(str(issuer))
            if tenant_id is not None:
                clauses.append("tenant_id = ?")
                params.append(str(tenant_id))
            if owner_subject is not None:
                clauses.append("owner_subject = ?")
                params.append(str(owner_subject))
            rows = conn.execute(
                f"SELECT * FROM agent_step_checkpoints WHERE {' AND '.join(clauses)} "
                "ORDER BY updated_at ASC",
                tuple(params),
            ).fetchall()
            for row in rows:
                decoded = _decode_row(row)
                state = copy.deepcopy(decoded["state"])
                pending = dict(state.get("pending_hitl") or {}) if isinstance(state.get("pending_hitl"), Mapping) else {}
                req = dict(pending.get("request") or {}) if isinstance(pending.get("request"), Mapping) else {}
                row_conn_id = str(pending.get("connection_id") or req.get("connection_id") or "").strip()
                if row_conn_id != conn_id:
                    continue
                pending["resolution"] = {
                    "decision": "approve",
                    "modified_args": None,
                    "feedback": "",
                    "decided_by": "oauth_callback",
                    "decided_at": now,
                }
                state["pending_hitl"] = pending
                cur = conn.execute(
                    """
                    UPDATE agent_step_checkpoints
                    SET resume_action = ?, retry_after = 0.0, state_json = ?,
                        version = version + 1, updated_at = ?
                    WHERE checkpoint_id = ? AND version = ? AND status = 'active'
                    """,
                    (
                        ResumeAction.AUTO_AT,
                        json.dumps(redact_structured(state), ensure_ascii=False, default=str),
                        now,
                        decoded["checkpoint_id"],
                        int(decoded["version"]),
                    ),
                )
                if int(getattr(cur, "rowcount", 0) or 0) > 0:
                    refreshed = conn.execute(
                        "SELECT * FROM agent_step_checkpoints WHERE checkpoint_id = ?",
                        (decoded["checkpoint_id"],),
                    ).fetchone()
                    if refreshed is not None:
                        woken.append(_decode_row(refreshed))
            commit_if_needed(conn)
        except BaseException:
            rollback_if_needed(conn)
            raise
        finally:
            conn.close()

        for item in woken:
            publish_notification(
                self.db_path,
                CHANNEL_RUN_COMMANDS,
                {
                    "run_id": item["run_id"],
                    "cmd": "oauth_completed",
                    "connection_id": conn_id,
                    "checkpoint_id": item["checkpoint_id"],
                },
            )
        return woken

    def list_active_questions_for_bot(
        self,
        bot_id: str,
        *,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        conn = _ensure_checkpoint_schema(self.db_path)
        try:
            clauses = [
                "bot_id = ?",
                "issuer = ?",
                "tenant_id = ?",
                "boundary_kind = 'waiting_human_help'",
                "status = 'active'",
            ]
            params: list[Any] = [str(bot_id), str(issuer or ""), str(tenant_id or "")]
            if owner_subject is not None:
                clauses.append("owner_subject = ?")
                params.append(str(owner_subject or "local"))
            params.append(max(1, min(int(limit or 20), 100)))
            rows = conn.execute(
                f"SELECT * FROM agent_step_checkpoints WHERE {' AND '.join(clauses)} "
                "ORDER BY updated_at DESC LIMIT ?",
                tuple(params),
            ).fetchall()
            return [_decode_row(row) for row in rows]
        finally:
            conn.close()

    def resolve_question_atomic(
        self,
        question_id: str,
        *,
        bot_id: str | None = None,
        action: str,
        answers: Any = None,
        text: Any = None,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str | None = None,
    ) -> tuple[str, dict[str, Any] | None]:
        from .questions import (
            QUESTION_ACTIONS,
            QuestionValidationError,
            validate_answers,
            validate_reply_text,
        )

        key = str(question_id or "").strip()
        normalized_action = str(action or "").strip().lower()
        if normalized_action not in QUESTION_ACTIONS:
            raise QuestionValidationError("action 必须是 answer、skip 或 reply")
        if not key:
            return "not_found", None

        now = time.time()
        conn = _ensure_checkpoint_schema(self.db_path)
        updated_record: dict[str, Any] | None = None
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM agent_step_checkpoints WHERE hitl_key = ? ORDER BY version DESC LIMIT 1",
                (key,),
            ).fetchone()
            if row is None:
                rollback_if_needed(conn)
                return "not_found", None
            decoded = _decode_row(row)
            if decoded["boundary_kind"] != "waiting_human_help":
                rollback_if_needed(conn)
                return "not_found", None
            if bot_id and decoded["bot_id"] != str(bot_id):
                rollback_if_needed(conn)
                return "not_found", None
            if (
                decoded["issuer"] != str(issuer or "")
                or decoded["tenant_id"] != str(tenant_id or "")
                or (owner_subject is not None and decoded["owner_subject"] != str(owner_subject or "local"))
            ):
                rollback_if_needed(conn)
                return "forbidden", None
            if decoded["status"] != "active":
                rollback_if_needed(conn)
                return "conflict", decoded

            state = copy.deepcopy(decoded["state"])
            pending = dict(state.get("pending_hitl") or {}) if isinstance(state.get("pending_hitl"), Mapping) else {}
            req = dict(pending.get("request") or {}) if isinstance(pending.get("request"), Mapping) else {}
            raw_exp = pending.get("expires_at") or req.get("expires_at") or 0.0
            try:
                expires_at = float(raw_exp or 0.0)
            except (TypeError, ValueError):
                expires_at = 0.0
            if expires_at > 0 and now > expires_at:
                conn.execute(
                    "UPDATE agent_step_checkpoints SET status = 'expired', version = version + 1, updated_at = ? "
                    "WHERE checkpoint_id = ? AND version = ? AND status = 'active'",
                    (now, decoded["checkpoint_id"], int(decoded["version"])),
                )
                commit_if_needed(conn)
                return "expired", decoded

            questions = pending.get("questions") if isinstance(pending.get("questions"), list) else (req.get("questions") or [])
            validated_answers: list[dict[str, Any]] = []
            validated_text: str | None = None
            if normalized_action == "answer":
                validated_answers = validate_answers(list(questions), answers)
                status_label = "answered"
            elif normalized_action == "reply":
                validated_text = validate_reply_text(text)
                status_label = "replied"
            else:
                status_label = "skipped"

            pending["question_response"] = {
                "status": status_label,
                "answers": validated_answers,
                "text": validated_text,
                "resolved_at": now,
            }
            state["pending_hitl"] = pending
            cur = conn.execute(
                """
                UPDATE agent_step_checkpoints
                SET status = 'resumed', state_json = ?, version = version + 1, updated_at = ?
                WHERE checkpoint_id = ? AND version = ? AND status = 'active'
                """,
                (
                    json.dumps(redact_structured(state), ensure_ascii=False, default=str),
                    now,
                    decoded["checkpoint_id"],
                    int(decoded["version"]),
                ),
            )
            if int(getattr(cur, "rowcount", 0) or 0) == 0:
                rollback_if_needed(conn)
                return "conflict", decoded
            commit_if_needed(conn)
            refreshed = conn.execute(
                "SELECT * FROM agent_step_checkpoints WHERE checkpoint_id = ?",
                (decoded["checkpoint_id"],),
            ).fetchone()
            updated_record = _decode_row(refreshed) if refreshed is not None else None
        except BaseException:
            rollback_if_needed(conn)
            raise
        finally:
            conn.close()

        if updated_record is not None:
            publish_notification(
                self.db_path,
                CHANNEL_RUN_COMMANDS,
                {
                    "run_id": updated_record["run_id"],
                    "cmd": "question_resolved",
                    "hitl_key": key,
                    "action": normalized_action,
                },
            )
        return "resolved", updated_record

    def list_active_secure_forms_for_bot(
        self,
        bot_id: str,
        *,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        conn = _ensure_checkpoint_schema(self.db_path)
        try:
            clauses = [
                "bot_id = ?",
                "issuer = ?",
                "tenant_id = ?",
                "boundary_kind = 'waiting_secure_form'",
                "status = 'active'",
            ]
            params: list[Any] = [str(bot_id), str(issuer or ""), str(tenant_id or "")]
            if owner_subject is not None:
                clauses.append("owner_subject = ?")
                params.append(str(owner_subject or "local"))
            params.append(max(1, min(int(limit or 20), 100)))
            rows = conn.execute(
                f"SELECT * FROM agent_step_checkpoints WHERE {' AND '.join(clauses)} "
                "ORDER BY updated_at DESC LIMIT ?",
                tuple(params),
            ).fetchall()
            return [_decode_row(row) for row in rows]
        finally:
            conn.close()

    def resolve_secure_form_atomic(
        self,
        form_id: str,
        *,
        bot_id: str | None = None,
        action: str,
        values: Any = None,
        save_callback: Any = None,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str | None = None,
    ) -> tuple[str, dict[str, Any] | None]:
        from .secure_forms import (
            SECURE_FORM_ACTIONS,
            SecureFormValidationError,
            validate_secure_form_submission,
        )

        key = str(form_id or "").strip()
        normalized_action = str(action or "").strip().lower()
        if normalized_action not in SECURE_FORM_ACTIONS:
            raise SecureFormValidationError("action 必须是 submit 或 cancel")
        if not key:
            return "not_found", None

        now = time.time()
        # Phase 1: read-only validation without holding a SQLite write lock across save_callback.
        conn = _ensure_checkpoint_schema(self.db_path)
        try:
            row = conn.execute(
                "SELECT * FROM agent_step_checkpoints WHERE hitl_key = ? ORDER BY version DESC LIMIT 1",
                (key,),
            ).fetchone()
            if row is None:
                return "not_found", None
            decoded = _decode_row(row)
            if decoded["boundary_kind"] != "waiting_secure_form":
                return "not_found", None
            if bot_id and decoded["bot_id"] != str(bot_id):
                return "not_found", None
            if (
                decoded["issuer"] != str(issuer or "")
                or decoded["tenant_id"] != str(tenant_id or "")
                or (owner_subject is not None and decoded["owner_subject"] != str(owner_subject or "local"))
            ):
                return "forbidden", None
            if decoded["status"] != "active":
                return "conflict", decoded

            state = copy.deepcopy(decoded["state"])
            pending = dict(state.get("pending_hitl") or {}) if isinstance(state.get("pending_hitl"), Mapping) else {}
            req = dict(pending.get("request") or {}) if isinstance(pending.get("request"), Mapping) else {}
            raw_exp = pending.get("expires_at") or req.get("expires_at") or 0.0
            try:
                expires_at = float(raw_exp or 0.0)
            except (TypeError, ValueError):
                expires_at = 0.0
            if expires_at > 0 and now > expires_at:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    "UPDATE agent_step_checkpoints SET status = 'expired', version = version + 1, updated_at = ? "
                    "WHERE checkpoint_id = ? AND version = ? AND status = 'active'",
                    (now, decoded["checkpoint_id"], int(decoded["version"])),
                )
                commit_if_needed(conn)
                return "expired", decoded

            checkpoint_id = decoded["checkpoint_id"]
            expected_version = int(decoded["version"])
            target_kind = str(pending.get("target_kind") or req.get("target_kind") or "")
            target_id = str(pending.get("target_id") or req.get("target_id") or "")
            fields = pending.get("fields") if isinstance(pending.get("fields"), list) else list(req.get("fields") or [])
        finally:
            conn.close()

        # Phase 2: validate and persist secrets into their encrypted vault outside the checkpoint tx.
        # On failure, the checkpoint stays 'active'.
        if normalized_action == "submit":
            validated_values = validate_secure_form_submission(fields, values)
            saved_fields = sorted(validated_values.keys())
            secret_refs = (
                list(save_callback(target_kind, target_id, validated_values) or [])
                if callable(save_callback)
                else []
            )
            # NEVER store plaintext credential values in checkpoint state.
            response_meta = {
                "status": "submitted",
                "form_id": key,
                "target_kind": target_kind,
                "target_id": target_id,
                "saved_fields": saved_fields,
                "secret_refs": [str(r) for r in secret_refs],
                "resolved_at": now,
            }
        else:
            response_meta = {
                "status": "cancelled",
                "form_id": key,
                "target_kind": target_kind,
                "target_id": target_id,
                "saved_fields": [],
                "secret_refs": [],
                "resolved_at": now,
            }

        # Phase 3: atomic CAS transition to 'resumed' storing metadata only.
        updated_record: dict[str, Any] | None = None
        conn = _ensure_checkpoint_schema(self.db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM agent_step_checkpoints WHERE checkpoint_id = ?",
                (checkpoint_id,),
            ).fetchone()
            if row is None:
                rollback_if_needed(conn)
                return "not_found", None
            latest = _decode_row(row)
            if latest["status"] != "active" or int(latest["version"]) != expected_version:
                rollback_if_needed(conn)
                return "conflict", latest

            latest_state = copy.deepcopy(latest["state"])
            latest_pending = (
                dict(latest_state.get("pending_hitl") or {})
                if isinstance(latest_state.get("pending_hitl"), Mapping)
                else {}
            )
            latest_pending["secure_form_response"] = response_meta
            latest_state["pending_hitl"] = latest_pending
            cur = conn.execute(
                """
                UPDATE agent_step_checkpoints
                SET status = 'resumed', state_json = ?, version = version + 1, updated_at = ?
                WHERE checkpoint_id = ? AND version = ? AND status = 'active'
                """,
                (
                    json.dumps(redact_structured(latest_state), ensure_ascii=False, default=str),
                    now,
                    checkpoint_id,
                    expected_version,
                ),
            )
            if int(getattr(cur, "rowcount", 0) or 0) == 0:
                rollback_if_needed(conn)
                return "conflict", latest
            commit_if_needed(conn)
            refreshed = conn.execute(
                "SELECT * FROM agent_step_checkpoints WHERE checkpoint_id = ?",
                (checkpoint_id,),
            ).fetchone()
            updated_record = _decode_row(refreshed) if refreshed is not None else None
        except BaseException:
            rollback_if_needed(conn)
            raise
        finally:
            conn.close()

        if updated_record is not None:
            publish_notification(
                self.db_path,
                CHANNEL_RUN_COMMANDS,
                {
                    "run_id": updated_record["run_id"],
                    "cmd": "secure_form_resolved",
                    "hitl_key": key,
                    "action": normalized_action,
                },
            )
        return "resolved", updated_record

    def cancel_active_hitl_for_bot(
        self,
        bot_id: str,
        *,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str | None = None,
    ) -> int:
        now = time.time()
        conn = _ensure_checkpoint_schema(self.db_path)
        try:
            clauses = [
                "bot_id = ?",
                "issuer = ?",
                "tenant_id = ?",
                "status = 'active'",
                "boundary_kind IN ('waiting_approval', 'waiting_oauth', 'waiting_human_help', 'waiting_secure_form')",
            ]
            params: list[Any] = [now, str(bot_id), str(issuer or ""), str(tenant_id or "")]
            if owner_subject is not None:
                clauses.append("owner_subject = ?")
                params.append(str(owner_subject or "local"))
            cur = conn.execute(
                f"UPDATE agent_step_checkpoints SET status = 'cancelled', version = version + 1, updated_at = ? "
                f"WHERE {' AND '.join(clauses)}",
                tuple(params),
            )
            commit_if_needed(conn)
            return int(getattr(cur, "rowcount", 0) or 0)
        except BaseException:
            rollback_if_needed(conn)
            raise
        finally:
            conn.close()

    def prune_old(self, max_age_seconds: float = 30 * 86400) -> int:
        """Delete old terminal checkpoints while preserving active/pending ones."""
        cutoff = time.time() - max(60.0, float(max_age_seconds))
        conn = _ensure_checkpoint_schema(self.db_path)
        try:
            cursor = conn.execute(
                """
                DELETE FROM agent_step_checkpoints
                WHERE status IN ('completed', 'superseded', 'resumed', 'expired', 'failed')
                  AND updated_at < ?
                """,
                (cutoff,),
            )
            commit_if_needed(conn)
            return int(getattr(cursor, "rowcount", 0) or 0)
        except BaseException:
            rollback_if_needed(conn)
            raise
        finally:
            conn.close()


def repair_checkpoint_state_for_resume(
    state: Mapping[str, Any],
    *,
    max_older_tool_chars: int = _DEFAULT_REPAIR_OLDER_TOOL_CHARS,
) -> dict[str, Any]:
    """Sanitize and trim a checkpoint state for ``REPAIR_THEN_CONTINUE`` recovery."""
    repaired: dict[str, Any] = copy.deepcopy(dict(state or {}))
    repaired["auto_resume_attempts"] = int(repaired.get("auto_resume_attempts") or 0) + 1
    repaired["force_context_compaction"] = True

    raw_steps = repaired.get("memory_steps")
    if isinstance(raw_steps, list):
        cleaned_steps: list[dict[str, Any]] = []
        for step in raw_steps:
            if not isinstance(step, dict):
                continue
            asst_msg = step.get("assistant_message")
            if not isinstance(asst_msg, dict):
                continue
            step_copy = dict(step)
            tool_calls = asst_msg.get("tool_calls")
            expected_ids: list[str] = []
            if isinstance(tool_calls, list):
                for tc in tool_calls:
                    if isinstance(tc, dict):
                        cid = str(tc.get("id") or "").strip()
                        if cid:
                            expected_ids.append(cid)
            expected_set = set(expected_ids)

            raw_tool_msgs = step.get("tool_messages")
            kept_tool_msgs: list[dict[str, Any]] = []
            seen_ids: set[str] = set()
            if isinstance(raw_tool_msgs, list):
                for tm in raw_tool_msgs:
                    if not isinstance(tm, dict):
                        continue
                    cid = str(tm.get("tool_call_id") or "").strip()
                    if expected_set:
                        if not cid or cid not in expected_set or cid in seen_ids:
                            continue
                        seen_ids.add(cid)
                        kept_tool_msgs.append(dict(tm))
                    else:
                        # No tool calls on assistant_message -> drop orphan tool messages.
                        continue

            for cid in expected_ids:
                if cid not in seen_ids:
                    kept_tool_msgs.append(
                        {
                            "role": "tool",
                            "tool_call_id": cid,
                            "content": "[系统修复] 上次中断导致该工具结果缺失，请按需重新查询。",
                        }
                    )
            step_copy["tool_messages"] = kept_tool_msgs
            cleaned_steps.append(step_copy)

        if len(cleaned_steps) > 4 and max_older_tool_chars > 0:
            for older_step in cleaned_steps[:-2]:
                for tm in older_step.get("tool_messages") or []:
                    content = tm.get("content")
                    if isinstance(content, str) and len(content) > max_older_tool_chars:
                        tm["content"] = content[:max_older_tool_chars] + "... [断点修复截断]"

        repaired["memory_steps"] = cleaned_steps

    return repaired


class StepCheckpointHook(AgentLoopHook):
    """Loop hook that persists replayable safe step checkpoints after each completed step."""

    def __init__(
        self,
        store: StepCheckpointStore,
        *,
        run_id: str,
        bot_id: str,
        agent_getter: Callable[[], Any],
        plan_getter: Callable[[], list[dict[str, str]]] | None = None,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "local",
        original_user_message: str = "",
    ) -> None:
        self._store = store
        self._run_id = run_id
        self._bot_id = bot_id
        self._agent_getter = agent_getter
        self._plan_getter = plan_getter
        self._issuer = issuer
        self._tenant_id = tenant_id
        self._owner_subject = owner_subject
        self._original_user_message = str(original_user_message or "")

    def mark_in_flight_mutation(self, step_number: int, tool_name: str) -> dict[str, Any]:
        return self._store.save_checkpoint(
            run_id=self._run_id,
            bot_id=self._bot_id,
            step_number=step_number,
            boundary_kind=UNSAFE_BOUNDARY_KIND,
            state={"tool_name": str(tool_name or "")},
            issuer=self._issuer,
            tenant_id=self._tenant_id,
            owner_subject=self._owner_subject,
        )

    def on_before_tool(
        self,
        ctx: LoopHookContext,
        *,
        tool_name: str,
        call_id: str,
        mutates_state: bool = False,
    ) -> None:
        del call_id
        if mutates_state:
            self.mark_in_flight_mutation(ctx.step_number, tool_name)

    def on_step_completed(self, ctx: LoopHookContext) -> None:
        agent = self._agent_getter()
        if agent is None:
            return
        serializable_steps: list[dict[str, Any]] = []
        for step in getattr(getattr(agent, "memory", None), "steps", None) or []:
            if isinstance(step, dict) and "assistant_message" in step:
                serializable_steps.append(step)
        file_ops_ledger = getattr(agent, "_file_ops_ledger", None)
        plan_items: list[dict[str, str]] = []
        if callable(self._plan_getter):
            try:
                plan_items = normalize_plan_todos(self._plan_getter())
            except Exception:
                plan_items = []
        auto_resume_attempts = int(getattr(agent, "_auto_resume_attempts", 0) or 0)
        handle_reg = getattr(agent, "_handle_registry", None)
        state = {
            "task": ctx.task,
            **({"original_user_message": self._original_user_message} if self._original_user_message else {}),
            "step_number": int(ctx.step_number),
            "memory_steps": serializable_steps,
            "activated_tool_order": list(getattr(agent, "_activated_tool_order", None) or []),
            "tool_clear_watermark": getattr(agent, "_tool_clear_watermark", None),
            "fold_watermark": getattr(agent, "_fold_watermark", None),
            "file_ops": file_ops_ledger.to_dict() if file_ops_ledger is not None else {},
            "handles": handle_reg.to_dict() if handle_reg is not None and hasattr(handle_reg, "to_dict") else {},
            "prefix_diverged_at": ctx.prefix_diverged_at,
            "plan": plan_items,
            "auto_resume_attempts": auto_resume_attempts,
            "question_count": int(getattr(agent, "_question_count", 0) or 0),
        }
        self._store.save_checkpoint(
            run_id=self._run_id,
            bot_id=self._bot_id,
            step_number=ctx.step_number,
            boundary_kind="step_completed",
            state=state,
            issuer=self._issuer,
            tenant_id=self._tenant_id,
            owner_subject=self._owner_subject,
        )


def checkpoint_public_summary(row: Mapping[str, Any]) -> dict[str, Any]:
    """Return safe, lightweight checkpoint metadata suitable for API responses."""
    state = row.get("state") if isinstance(row.get("state"), Mapping) else {}
    task_text = str(state.get("task") or "").strip()
    plan_list = state.get("plan")
    resume_action = str(row.get("resume_action") or ResumeAction.HANDOFF)
    retry_after = float(row.get("retry_after") or 0.0)
    updated_at = float(row.get("updated_at") or 0.0)
    resume_at = (
        round(updated_at + retry_after, 3)
        if (resume_action == ResumeAction.AUTO_AT and retry_after > 0)
        else None
    )
    return {
        "checkpoint_id": str(row.get("checkpoint_id") or ""),
        "run_id": str(row.get("run_id") or ""),
        "bot_id": str(row.get("bot_id") or ""),
        "step_number": int(row.get("step_number") or 0),
        "boundary_kind": str(row.get("boundary_kind") or ""),
        "side_effect_safe": bool(row.get("side_effect_safe")),
        "version": int(row.get("version") or 1),
        "status": str(row.get("status") or ""),
        "resume_action": resume_action,
        "retry_after": retry_after,
        "resume_at": resume_at,
        "task_preview": task_text[:160],
        "plan_count": len(plan_list) if isinstance(plan_list, list) else 0,
        "updated_at": updated_at,
    }


def checkpoint_to_approval_card(row: Mapping[str, Any]) -> dict[str, Any]:
    """Map a waiting_approval / waiting_oauth checkpoint row to a UI approval card view."""
    state = row.get("state") if isinstance(row.get("state"), Mapping) else {}
    pending = state.get("pending_hitl") if isinstance(state.get("pending_hitl"), Mapping) else {}
    req = pending.get("request") if isinstance(pending.get("request"), Mapping) else {}
    resolution = pending.get("resolution") if isinstance(pending.get("resolution"), Mapping) else {}
    raw_status = str(row.get("status") or "active").lower()
    res_decision = str(resolution.get("decision") or "").lower()
    if raw_status == "active":
        card_status = "SUSPENDED"
        card_decision = "suspended"
    elif raw_status == "expired":
        card_status = "EXPIRED"
        card_decision = "expired"
    elif raw_status == "cancelled":
        card_status = "CANCELLED"
        card_decision = "cancelled"
    elif res_decision in {"approve", "always"}:
        card_status = "APPROVED"
        card_decision = res_decision
    elif res_decision == "reject":
        card_status = "REJECTED"
        card_decision = "reject"
    else:
        card_status = raw_status.upper()
        card_decision = res_decision or raw_status
    expires_at = pending.get("expires_at") or req.get("expires_at")
    blocked_args = pending.get("blocked_args") if isinstance(pending.get("blocked_args"), Mapping) else {}
    raw_payload = req.get("payload")
    card_payload = raw_payload if raw_payload is not None else (blocked_args or req.get("arguments") or {})
    return {
        "approval_id": str(row.get("hitl_key") or pending.get("approval_id") or req.get("approval_id") or ""),
        "checkpoint_id": str(row.get("checkpoint_id") or ""),
        "run_id": str(row.get("run_id") or ""),
        "bot_id": str(row.get("bot_id") or ""),
        "kind": str(req.get("kind") or ("mcp_oauth" if row.get("boundary_kind") == "waiting_oauth" else "permission_rule")),
        "boundary_kind": str(row.get("boundary_kind") or ""),
        "tool_name": str(pending.get("blocked_tool_name") or req.get("tool_name") or ""),
        "arguments": blocked_args or (req.get("arguments") or {}),
        "payload": card_payload,
        "editable_args": bool(req.get("editable_args", row.get("boundary_kind") != "waiting_oauth")),
        "api_path": str(req.get("api_path") or ""),
        "warning": str(req.get("warning") or ""),
        "target_summary": req.get("target_summary") or "",
        "allow_always": bool(req.get("allow_always", False)),
        "connection_id": str(pending.get("connection_id") or req.get("connection_id") or ""),
        **({"screenshot_file": str(req.get("screenshot_file"))} if req.get("screenshot_file") else {}),
        **({"risk_level": str(req.get("risk_level"))} if req.get("risk_level") else {}),
        **({"risk_assessment": dict(req.get("risk_assessment"))} if isinstance(req.get("risk_assessment"), Mapping) else {}),
        **({"tasks": list(req.get("tasks"))} if isinstance(req.get("tasks"), list) else {}),
        "status": card_status,
        "decision": card_decision,
        "durable": True,
        "expires_at": float(expires_at) if expires_at else None,
        "created_at": float(row.get("created_at") or 0.0),
        "updated_at": float(row.get("updated_at") or 0.0),
    }


def checkpoint_to_question_card(row: Mapping[str, Any]) -> dict[str, Any]:
    """Map a waiting_human_help checkpoint row to the AgentQuestionData browser contract."""
    state = row.get("state") if isinstance(row.get("state"), Mapping) else {}
    pending = state.get("pending_hitl") if isinstance(state.get("pending_hitl"), Mapping) else {}
    req = pending.get("request") if isinstance(pending.get("request"), Mapping) else {}
    q_resp = pending.get("question_response") if isinstance(pending.get("question_response"), Mapping) else {}
    raw_status = str(row.get("status") or "active").lower()
    if raw_status == "active":
        card_status = "pending"
    elif raw_status == "expired":
        card_status = "expired"
    elif raw_status == "cancelled":
        card_status = "cancelled"
    else:
        card_status = str(q_resp.get("status") or "answered")
    asked_at = float(pending.get("asked_at") or req.get("asked_at") or row.get("created_at") or time.time())
    raw_exp = pending.get("expires_at") or req.get("expires_at")
    expires_at = float(raw_exp) if raw_exp else None
    raw_timeout = pending.get("timeout_seconds") or req.get("timeout_seconds")
    timeout_sec = float(raw_timeout) if raw_timeout else None
    questions = pending.get("questions") if isinstance(pending.get("questions"), list) else list(req.get("questions") or [])
    return {
        "question_id": str(row.get("hitl_key") or pending.get("question_id") or req.get("question_id") or ""),
        "run_id": str(row.get("run_id") or ""),
        "checkpoint_id": str(row.get("checkpoint_id") or ""),
        "questions": questions,
        "status": card_status,
        "asked_at": asked_at,
        "expires_at": expires_at,
        "timeout_seconds": timeout_sec,
        "durable": True,
    }


def checkpoint_to_secure_form_card(row: Mapping[str, Any]) -> dict[str, Any]:
    """Map a waiting_secure_form checkpoint row to the browser card contract (never includes secret values)."""
    state = row.get("state") if isinstance(row.get("state"), Mapping) else {}
    pending = state.get("pending_hitl") if isinstance(state.get("pending_hitl"), Mapping) else {}
    req = pending.get("request") if isinstance(pending.get("request"), Mapping) else {}
    f_resp = pending.get("secure_form_response") if isinstance(pending.get("secure_form_response"), Mapping) else {}
    raw_status = str(row.get("status") or "active").lower()
    if raw_status == "active":
        card_status = "pending"
    elif raw_status == "expired":
        card_status = "expired"
    elif raw_status == "cancelled":
        card_status = "cancelled"
    else:
        card_status = str(f_resp.get("status") or "submitted")
    asked_at = float(pending.get("asked_at") or req.get("asked_at") or row.get("created_at") or time.time())
    raw_exp = pending.get("expires_at") or req.get("expires_at")
    expires_at = float(raw_exp) if raw_exp else None
    raw_timeout = pending.get("timeout_seconds") or req.get("timeout_seconds")
    timeout_sec = float(raw_timeout) if raw_timeout else None
    fields = pending.get("fields") if isinstance(pending.get("fields"), list) else list(req.get("fields") or [])
    return {
        "form_id": str(row.get("hitl_key") or pending.get("form_id") or req.get("form_id") or ""),
        "run_id": str(row.get("run_id") or ""),
        "checkpoint_id": str(row.get("checkpoint_id") or ""),
        "title": str(pending.get("title") or req.get("title") or "安全凭据填写"),
        "description": str(pending.get("description") or req.get("description") or ""),
        "target_kind": str(pending.get("target_kind") or req.get("target_kind") or "bot_secret"),
        "target_id": str(pending.get("target_id") or req.get("target_id") or ""),
        "fields": fields,
        "status": card_status,
        "saved_fields": list(f_resp.get("saved_fields") or []),
        "asked_at": asked_at,
        "expires_at": expires_at,
        "timeout_seconds": timeout_sec,
        "durable": True,
    }


__all__ = [
    "CHECKPOINT_INDEX_SQL",
    "CHECKPOINT_SCHEMA_SQL",
    "MAX_AUTO_RESUME_ATTEMPTS",
    "ResumeAction",
    "ResumeDecision",
    "SAFE_BOUNDARY_KINDS",
    "StepCheckpointHook",
    "StepCheckpointStore",
    "UNSAFE_BOUNDARY_KIND",
    "UncertainExecutionError",
    "checkpoint_public_summary",
    "checkpoint_to_approval_card",
    "checkpoint_to_question_card",
    "checkpoint_to_secure_form_card",
    "classify_resume_action",
    "repair_checkpoint_state_for_resume",
    "reset_checkpoint_schema_cache",
]
