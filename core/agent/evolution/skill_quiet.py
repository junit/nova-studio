"""Quiet/backoff gating and proposal persistence for low-noise skill evolution
(inspired by Alma afterturn/skill.go and skillquiet.go).
"""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from collections.abc import Mapping
from typing import Any

from core.db_backend import commit_if_needed, is_postgres_url, rollback_if_needed
from core.persistence import database_path, open_database

from ..secret_redaction import redact_structured

MIN_EVOLUTION_TOOL_CALLS = 5
BACKOFF_DAYS: tuple[int, ...] = (1, 3, 7, 14, 30)
SECONDS_PER_DAY = 86_400.0

EVOLUTION_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS agent_evolution_scope_state (
    issuer TEXT NOT NULL DEFAULT '',
    tenant_id TEXT NOT NULL DEFAULT '',
    owner_subject TEXT NOT NULL DEFAULT 'local',
    dismiss_streak INTEGER NOT NULL DEFAULT 0,
    quiet_until DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    accepted_count INTEGER NOT NULL DEFAULT 0,
    updated_at DOUBLE PRECISION NOT NULL,
    PRIMARY KEY (issuer, tenant_id, owner_subject)
);

CREATE TABLE IF NOT EXISTS agent_evolution_thread_state (
    issuer TEXT NOT NULL DEFAULT '',
    tenant_id TEXT NOT NULL DEFAULT '',
    owner_subject TEXT NOT NULL DEFAULT 'local',
    bot_id TEXT NOT NULL,
    topic_id TEXT NOT NULL DEFAULT '',
    silenced INTEGER NOT NULL DEFAULT 0,
    last_analyzed_tool_calls INTEGER NOT NULL DEFAULT 0,
    updated_at DOUBLE PRECISION NOT NULL,
    PRIMARY KEY (issuer, tenant_id, owner_subject, bot_id, topic_id)
);

CREATE TABLE IF NOT EXISTS agent_skill_proposals (
    proposal_id TEXT PRIMARY KEY,
    bot_id TEXT NOT NULL,
    topic_id TEXT NOT NULL DEFAULT '',
    issuer TEXT NOT NULL DEFAULT '',
    tenant_id TEXT NOT NULL DEFAULT '',
    owner_subject TEXT NOT NULL DEFAULT 'local',
    proposal_kind TEXT NOT NULL DEFAULT 'create',
    target_skill_name TEXT NOT NULL DEFAULT '',
    draft_json TEXT NOT NULL DEFAULT '{}',
    eval_gate_json TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'pending',
    created_at DOUBLE PRECISION NOT NULL,
    updated_at DOUBLE PRECISION NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_agent_skill_proposals_scope
    ON agent_skill_proposals(issuer, tenant_id, owner_subject, bot_id, status, updated_at DESC);
"""

_schema_lock = threading.RLock()
_INITIALIZED_SCHEMAS: set[tuple[str, int, int]] = set()


def reset_evolution_schema_cache() -> None:
    with _schema_lock:
        _INITIALIZED_SCHEMAS.clear()


def _ensure_evolution_schema(db_path: str) -> Any:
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
                connection.executescript(EVOLUTION_SCHEMA_SQL)
                commit_if_needed(connection)
                _INITIALIZED_SCHEMAS.add(stamp)
        return connection
    except BaseException:
        connection.close()
        raise


def _decode_proposal(row: Any) -> dict[str, Any]:
    try:
        draft = json.loads(str(row["draft_json"] or "{}"))
    except ValueError:
        draft = {}
    try:
        eval_gate = json.loads(str(row["eval_gate_json"] or "{}"))
    except ValueError:
        eval_gate = {}
    return {
        "proposal_id": str(row["proposal_id"]),
        "bot_id": str(row["bot_id"]),
        "topic_id": str(row["topic_id"] or ""),
        "issuer": str(row["issuer"] or ""),
        "tenant_id": str(row["tenant_id"] or ""),
        "owner_subject": str(row["owner_subject"] or "local"),
        "proposal_kind": str(row["proposal_kind"] or "create"),
        "target_skill_name": str(row["target_skill_name"] or ""),
        "draft": draft if isinstance(draft, dict) else {},
        "eval_gate": eval_gate if isinstance(eval_gate, dict) else {},
        "status": str(row["status"] or "pending"),
        "created_at": float(row["created_at"] or 0.0),
        "updated_at": float(row["updated_at"] or 0.0),
    }


class EvolutionStore:
    """Tenant/user-scoped store enforcing quiet backoff and doubling gates."""

    def __init__(self, db_path: str | None = None) -> None:
        self.db_path = database_path(db_path)

    def should_analyze_turn(
        self,
        bot_id: str,
        topic_id: str | None,
        *,
        total_tool_calls: int,
        incognito: bool = False,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "local",
        now: float | None = None,
    ) -> tuple[bool, str]:
        if incognito:
            return False, "incognito"
        if int(total_tool_calls or 0) < MIN_EVOLUTION_TOOL_CALLS:
            return False, "below_min_tool_calls"

        ts = float(time.time() if now is None else now)
        tid = str(topic_id or "")
        iss = str(issuer or "")
        ten = str(tenant_id or "")
        subj = str(owner_subject or "local")

        conn = _ensure_evolution_schema(self.db_path)
        try:
            thread_row = conn.execute(
                """
                SELECT silenced, last_analyzed_tool_calls
                FROM agent_evolution_thread_state
                WHERE issuer = ? AND tenant_id = ? AND owner_subject = ?
                  AND bot_id = ? AND topic_id = ?
                """,
                (iss, ten, subj, bot_id, tid),
            ).fetchone()
            if thread_row is not None and int(thread_row["silenced"] or 0):
                return False, "thread_silenced"

            scope_row = conn.execute(
                """
                SELECT quiet_until FROM agent_evolution_scope_state
                WHERE issuer = ? AND tenant_id = ? AND owner_subject = ?
                """,
                (iss, ten, subj),
            ).fetchone()
            if scope_row is not None and ts < float(scope_row["quiet_until"] or 0.0):
                return False, "backoff_active"

            last_calls = int(thread_row["last_analyzed_tool_calls"] or 0) if thread_row is not None else 0
            if last_calls > 0:
                fresh = int(total_tool_calls) - last_calls
                if fresh < max(MIN_EVOLUTION_TOOL_CALLS, last_calls):
                    return False, "below_doubling_threshold"

            return True, "eligible"
        finally:
            conn.close()

    def record_analyzed(
        self,
        bot_id: str,
        topic_id: str | None,
        *,
        total_tool_calls: int,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "local",
        now: float | None = None,
    ) -> None:
        ts = float(time.time() if now is None else now)
        tid = str(topic_id or "")
        iss = str(issuer or "")
        ten = str(tenant_id or "")
        subj = str(owner_subject or "local")

        conn = _ensure_evolution_schema(self.db_path)
        try:
            conn.execute(
                """
                INSERT INTO agent_evolution_thread_state (
                    issuer, tenant_id, owner_subject, bot_id, topic_id,
                    silenced, last_analyzed_tool_calls, updated_at
                ) VALUES (?, ?, ?, ?, ?, 0, ?, ?)
                ON CONFLICT(issuer, tenant_id, owner_subject, bot_id, topic_id) DO UPDATE SET
                    last_analyzed_tool_calls = excluded.last_analyzed_tool_calls,
                    updated_at = excluded.updated_at
                """,
                (iss, ten, subj, bot_id, tid, int(total_tool_calls or 0), ts),
            )
            commit_if_needed(conn)
        except BaseException:
            rollback_if_needed(conn)
            raise
        finally:
            conn.close()

    def save_proposal(
        self,
        *,
        bot_id: str,
        topic_id: str | None,
        proposal_kind: str,
        target_skill_name: str,
        draft: Mapping[str, Any],
        eval_gate: Mapping[str, Any],
        status: str = "pending",
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "local",
        now: float | None = None,
    ) -> dict[str, Any]:
        ts = float(time.time() if now is None else now)
        pid = f"prop_{uuid.uuid4().hex[:16]}"
        tid = str(topic_id or "")
        iss = str(issuer or "")
        ten = str(tenant_id or "")
        subj = str(owner_subject or "local")
        draft_json = json.dumps(redact_structured(dict(draft or {})), ensure_ascii=False, default=str)
        eval_json = json.dumps(redact_structured(dict(eval_gate or {})), ensure_ascii=False, default=str)

        conn = _ensure_evolution_schema(self.db_path)
        try:
            conn.execute(
                """
                INSERT INTO agent_skill_proposals (
                    proposal_id, bot_id, topic_id, issuer, tenant_id, owner_subject,
                    proposal_kind, target_skill_name, draft_json, eval_gate_json,
                    status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    pid,
                    bot_id,
                    tid,
                    iss,
                    ten,
                    subj,
                    "revise" if proposal_kind == "revise" else "create",
                    str(target_skill_name or ""),
                    draft_json,
                    eval_json,
                    str(status or "pending"),
                    ts,
                    ts,
                ),
            )
            commit_if_needed(conn)
            row = conn.execute(
                "SELECT * FROM agent_skill_proposals WHERE proposal_id = ?",
                (pid,),
            ).fetchone()
            return _decode_proposal(row)
        except BaseException:
            rollback_if_needed(conn)
            raise
        finally:
            conn.close()

    def get_proposal(
        self,
        proposal_id: str,
        *,
        bot_id: str | None = None,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str | None = None,
    ) -> dict[str, Any] | None:
        conn = _ensure_evolution_schema(self.db_path)
        try:
            clauses = ["proposal_id = ?", "issuer = ?", "tenant_id = ?"]
            params: list[Any] = [proposal_id, str(issuer or ""), str(tenant_id or "")]
            if bot_id is not None:
                clauses.append("bot_id = ?")
                params.append(bot_id)
            if owner_subject is not None:
                clauses.append("owner_subject = ?")
                params.append(str(owner_subject or "local"))
            row = conn.execute(
                f"SELECT * FROM agent_skill_proposals WHERE {' AND '.join(clauses)} LIMIT 1",
                tuple(params),
            ).fetchone()
            return _decode_proposal(row) if row is not None else None
        finally:
            conn.close()

    def list_proposals(
        self,
        *,
        bot_id: str,
        status: str | None = None,
        limit: int = 30,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "local",
    ) -> list[dict[str, Any]]:
        conn = _ensure_evolution_schema(self.db_path)
        try:
            clauses = ["bot_id = ?", "issuer = ?", "tenant_id = ?", "owner_subject = ?"]
            params: list[Any] = [bot_id, str(issuer or ""), str(tenant_id or ""), str(owner_subject or "local")]
            if status:
                clauses.append("status = ?")
                params.append(status)
            params.append(max(1, min(100, int(limit or 30))))
            rows = conn.execute(
                f"SELECT * FROM agent_skill_proposals WHERE {' AND '.join(clauses)} "
                "ORDER BY updated_at DESC LIMIT ?",
                tuple(params),
            ).fetchall()
            return [_decode_proposal(row) for row in rows]
        finally:
            conn.close()

    def get_scope_state(
        self,
        *,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "local",
    ) -> dict[str, Any]:
        conn = _ensure_evolution_schema(self.db_path)
        try:
            row = conn.execute(
                """
                SELECT dismiss_streak, quiet_until, accepted_count, updated_at
                FROM agent_evolution_scope_state
                WHERE issuer = ? AND tenant_id = ? AND owner_subject = ?
                """,
                (str(issuer or ""), str(tenant_id or ""), str(owner_subject or "local")),
            ).fetchone()
            if row is None:
                return {"dismiss_streak": 0, "quiet_until": 0.0, "accepted_count": 0, "updated_at": 0.0}
            return {
                "dismiss_streak": int(row["dismiss_streak"] or 0),
                "quiet_until": float(row["quiet_until"] or 0.0),
                "accepted_count": int(row["accepted_count"] or 0),
                "updated_at": float(row["updated_at"] or 0.0),
            }
        finally:
            conn.close()

    def dismiss_proposal(
        self,
        proposal_id: str,
        *,
        bot_id: str | None = None,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "local",
        now: float | None = None,
    ) -> dict[str, Any] | None:
        ts = float(time.time() if now is None else now)
        iss = str(issuer or "")
        ten = str(tenant_id or "")
        subj = str(owner_subject or "local")

        conn = _ensure_evolution_schema(self.db_path)
        try:
            clauses = ["proposal_id = ?", "issuer = ?", "tenant_id = ?", "owner_subject = ?"]
            params: list[Any] = [proposal_id, iss, ten, subj]
            if bot_id is not None:
                clauses.append("bot_id = ?")
                params.append(bot_id)
            row = conn.execute(
                f"SELECT * FROM agent_skill_proposals WHERE {' AND '.join(clauses)} LIMIT 1",
                tuple(params),
            ).fetchone()
            if row is None:
                return None
            prop = _decode_proposal(row)

            conn.execute(
                "UPDATE agent_skill_proposals SET status = 'dismissed', updated_at = ? WHERE proposal_id = ?",
                (ts, proposal_id),
            )
            conn.execute(
                """
                INSERT INTO agent_evolution_thread_state (
                    issuer, tenant_id, owner_subject, bot_id, topic_id,
                    silenced, last_analyzed_tool_calls, updated_at
                ) VALUES (?, ?, ?, ?, ?, 1, 0, ?)
                ON CONFLICT(issuer, tenant_id, owner_subject, bot_id, topic_id) DO UPDATE SET
                    silenced = 1,
                    updated_at = excluded.updated_at
                """,
                (iss, ten, subj, prop["bot_id"], prop["topic_id"], ts),
            )
            scope_row = conn.execute(
                """
                SELECT dismiss_streak, accepted_count FROM agent_evolution_scope_state
                WHERE issuer = ? AND tenant_id = ? AND owner_subject = ?
                """,
                (iss, ten, subj),
            ).fetchone()
            next_streak = (int(scope_row["dismiss_streak"] or 0) + 1) if scope_row else 1
            accepted_count = int(scope_row["accepted_count"] or 0) if scope_row else 0
            days = BACKOFF_DAYS[min(next_streak - 1, len(BACKOFF_DAYS) - 1)]
            quiet_until = ts + days * SECONDS_PER_DAY
            conn.execute(
                """
                INSERT INTO agent_evolution_scope_state (
                    issuer, tenant_id, owner_subject, dismiss_streak,
                    quiet_until, accepted_count, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(issuer, tenant_id, owner_subject) DO UPDATE SET
                    dismiss_streak = excluded.dismiss_streak,
                    quiet_until = excluded.quiet_until,
                    updated_at = excluded.updated_at
                """,
                (iss, ten, subj, next_streak, quiet_until, accepted_count, ts),
            )
            commit_if_needed(conn)
            updated = conn.execute(
                "SELECT * FROM agent_skill_proposals WHERE proposal_id = ?",
                (proposal_id,),
            ).fetchone()
            out = _decode_proposal(updated)
            out["backoff_days"] = days
            out["quiet_until"] = quiet_until
            out["dismiss_streak"] = next_streak
            return out
        except BaseException:
            rollback_if_needed(conn)
            raise
        finally:
            conn.close()

    def accept_proposal(
        self,
        proposal_id: str,
        *,
        bot_id: str | None = None,
        issuer: str = "",
        tenant_id: str = "",
        owner_subject: str = "local",
        now: float | None = None,
    ) -> dict[str, Any] | None:
        ts = float(time.time() if now is None else now)
        iss = str(issuer or "")
        ten = str(tenant_id or "")
        subj = str(owner_subject or "local")

        conn = _ensure_evolution_schema(self.db_path)
        try:
            clauses = ["proposal_id = ?", "issuer = ?", "tenant_id = ?", "owner_subject = ?"]
            params: list[Any] = [proposal_id, iss, ten, subj]
            if bot_id is not None:
                clauses.append("bot_id = ?")
                params.append(bot_id)
            row = conn.execute(
                f"SELECT * FROM agent_skill_proposals WHERE {' AND '.join(clauses)} LIMIT 1",
                tuple(params),
            ).fetchone()
            if row is None:
                return None
            conn.execute(
                "UPDATE agent_skill_proposals SET status = 'accepted', updated_at = ? WHERE proposal_id = ?",
                (ts, proposal_id),
            )
            scope_row = conn.execute(
                """
                SELECT accepted_count FROM agent_evolution_scope_state
                WHERE issuer = ? AND tenant_id = ? AND owner_subject = ?
                """,
                (iss, ten, subj),
            ).fetchone()
            next_accepted = (int(scope_row["accepted_count"] or 0) + 1) if scope_row else 1
            conn.execute(
                """
                INSERT INTO agent_evolution_scope_state (
                    issuer, tenant_id, owner_subject, dismiss_streak,
                    quiet_until, accepted_count, updated_at
                ) VALUES (?, ?, ?, 0, 0.0, ?, ?)
                ON CONFLICT(issuer, tenant_id, owner_subject) DO UPDATE SET
                    dismiss_streak = 0,
                    quiet_until = 0.0,
                    accepted_count = excluded.accepted_count,
                    updated_at = excluded.updated_at
                """,
                (iss, ten, subj, next_accepted, ts),
            )
            commit_if_needed(conn)
            updated = conn.execute(
                "SELECT * FROM agent_skill_proposals WHERE proposal_id = ?",
                (proposal_id,),
            ).fetchone()
            return _decode_proposal(updated)
        except BaseException:
            rollback_if_needed(conn)
            raise
        finally:
            conn.close()


__all__ = [
    "BACKOFF_DAYS",
    "EVOLUTION_SCHEMA_SQL",
    "EvolutionStore",
    "MIN_EVOLUTION_TOOL_CALLS",
    "reset_evolution_schema_cache",
]
